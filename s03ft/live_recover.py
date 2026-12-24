"""入场答复丢失后的自动处理（用户决定 2026-12-24）：v2.93 用于临场单（AgentLive），v2.95 起也用于交易计划（AgentPlan）。
只由这两个策略在自己的循环里调用，各用各的执行库（live_order / plan_execution，接口相同）。

freqtrade 先向交易所下单，收到答复后才写本地交易。答复丢失时，执行库有占用、本地没有交易，成交的仓位也就没有止损。
这里向交易所查清这张单，只做减少风险的事：没成交就撤单，已成交就用只减仓的市价单平掉。不会重新下单。

- 查询失败、多张单、数量或仓位对不上：抛异常，不动任何单，保留占用（监控按 unverified 告警）。
- 连续 MISSING_S 秒都查不到订单和仓位，才当作没有到达交易所。
- 每一步先记进执行库的 lost_entry 表（只追加），重启后接着处理。
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta

from s03ft import live_order, market

log = logging.getLogger(__name__)
EXCHANGES = ("okx",)          # 其他交易所仍只告警
MISSING_S = 300               # 示例值（用户同意 2026-12-24）：连续多久查不到才放弃
RETRY_S = 10                  # 示例值：同一份单两次处理之间的间隔
CLOCK_SKEW_S = 5              # 示例值：允许交易所时间比本机早多少
MAX_AGE = timedelta(days=6)   # OKX 的订单查询只保留 7 天，超过就由人工处理


def _same(a, b) -> bool:
    return math.isclose(market._number(a), market._number(b), rel_tol=1e-9)


def _orders(ex, pair, since) -> list[dict]:
    """占用以来这个合约的全部普通单。freqtrade 对 OKX 只查未完成和已成交的，已撤销的另外查。"""
    rows = list(ex.fetch_orders(pair, since))
    rows += [ex._order_contracts_to_amount(o)
             for o in ex._api.fetch_canceled_orders(pair, since=int(since.timestamp() * 1000))]
    return list({o["id"]: o for o in rows}.values())


class Recovery:
    """每个策略进程一个。计时只在内存里：重启后重新数满 MISSING_S，只会更保守。"""

    def __init__(self, ex, position, known, book=live_order):
        self.ex, self.position, self.known, self.book = ex, position, known, book
        self.tried: dict[str, datetime] = {}
        self.absent: dict[str, datetime] = {}

    def step(self, oid: str, now: datetime) -> str | None:
        """处理一步，返回这一步的结果；没到重试时间返回 None。"""
        last = self.tried.get(oid)
        if last is not None and 0 <= (now - last).total_seconds() < RETRY_S:
            return None
        self.tried[oid] = now
        try:
            return self._step(oid, now)
        except Exception:
            self.absent.pop(oid, None)                     # “连续查不到”要求中间没有查询失败
            raise

    def _absent_long(self, oid, now) -> bool:
        return (now - self.absent.setdefault(oid, now)).total_seconds() >= MISSING_S

    def _find(self, c, now) -> dict | None:
        side = "buy" if c["side"] > 0 else "sell"
        start = c["claimed"] - timedelta(seconds=CLOCK_SKEW_S)
        rows = [o for o in _orders(self.ex, c["pair"], start)
                if o["side"] == side and not o.get("reduceOnly") and o["timestamp"] >= start.timestamp() * 1000
                and not self.known(o["id"])]
        if not rows:
            return None
        if len(rows) > 1:
            raise ValueError("有多张可能的入场单")
        o, = rows
        if (o["symbol"] != c["pair"] or o["type"] != "limit"
                or not _same(o["amount"], self.ex.amount_to_contract_precision(c["pair"], c["amount"]))
                or not _same(o["price"], self.ex.price_to_precision(c["pair"], c["rate"]))):
            raise ValueError("交易所的入场单与占用请求不符")
        return o

    def _step(self, oid, now):
        c = self.book.lost_context(oid, now)
        if now - c["claimed"] > MAX_AGE:
            raise ValueError("占用太久，交易所记录可能已不完整")
        pair, events = c["pair"], c["events"]
        entry = next((e["order"] for e in events if e["event"] == "found"), None)
        if entry is None:
            o = self._find(c, now)
            if o is None:
                if self.position(pair) is not None:
                    raise ValueError("有仓位但找不到对应的入场单")
                if not self._absent_long(oid, now):
                    return "checking"
                self.book.lost_record(oid, "never_arrived", {}, now)
                return "never_arrived"
            self.absent.pop(oid, None)
            entry = o["id"]
            self.book.lost_record(oid, "found", {"order": entry, "amount": o["amount"], "price": o["price"]}, now)
        o = self.ex.fetch_order(entry, pair)
        if o["status"] == "open":
            try:
                self.ex.cancel_order(entry, pair)
            except Exception as exc:                       # noqa: BLE001 - 可能刚成交或答复丢失，以重新查询为准
                log.warning("答复丢失的入场撤单未确认，重新查询：%s %s", pair, type(exc).__name__)
            o = self.ex.fetch_order(entry, pair)
            if o["status"] == "open":
                return "cancelling"
        filled = market._number(o["filled"])
        if o["id"] != entry or filled < 0 or o["status"] not in live_order.CANCELLED | {"closed"}:
            raise ValueError("入场单状态无法确认")
        pos = self.position(pair)
        if filled == 0:
            if o["status"] == "closed" or pos is not None:
                raise ValueError("入场单零成交，但状态或仓位对不上")
            self.book.lost_record(oid, "unfilled", {"order": entry}, now)
            return "unfilled"
        closing = any(e["event"] == "closing" for e in events)
        if pos is not None:
            self.absent.pop(oid, None)
            size = market._number(pos.position)
            if pos.side != ("long" if c["side"] > 0 else "short") or size > filled * (1 + 1e-9) \
                    or not (closing or _same(size, filled)):
                raise ValueError("仓位方向或数量与入场单不符")
            self.book.lost_record(oid, "closing", {"amount": size}, now)      # 先记录再下单：答复再丢也不会漏记
            got = self.ex.create_order(pair=pair, ordertype="market", side="sell" if c["side"] > 0 else "buy",
                                       amount=size, rate=o.get("average") or o["price"],
                                       leverage=pos.leverage or 1.0, reduceOnly=True, initial_order=False)
            self.book.lost_record(oid, "close_sent", {"order": got["id"]}, now)
            return "closing"
        exits = [self.ex.fetch_order(e["order"], pair) for e in events if e["event"] == "close_sent"]
        done = bool(exits) and _same(sum(market._number(x["filled"]) for x in exits), filled)
        if not done and not self._absent_long(oid, now):   # 仓位查询可能滞后，或平仓答复丢失
            return "checking"
        result = "closed" if closing else "closed_elsewhere"
        self.book.lost_record(oid, result, _bill(c["side"], o, exits if done else []), now)
        return result


def _bill(side, entry, exits) -> dict:
    """这笔不进 freqtrade 交易库，单独记账。缺成交价或手续费时写 None，不估算。"""
    out = {"amount": entry["filled"], "entry_price": entry.get("average"), "exit_price": None, "gross_pnl": None, "fee": None}
    if exits and entry.get("average") and all(x.get("average") for x in exits if x["filled"]):
        value = sum(x["average"] * x["filled"] for x in exits if x["filled"])
        out["exit_price"] = value / entry["filled"]
        out["gross_pnl"] = side * (value - entry["average"] * entry["filled"])
        fees = [(x.get("fee") or {}) for x in (entry, *exits)]
        if all(f.get("cost") is not None and f.get("currency") == "USDT" for f in fees):
            out["fee"] = sum(f["cost"] for f in fees)
    return out
