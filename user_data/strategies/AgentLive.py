"""v2.79（第三阶段模块 A）：临场单执行策略，只跑在独立官方模拟盘实例 s03-freqtrade-live。

交易员的决定经影子账本核对、临场代理写进执行库（s03ft/live_order.py）后，本策略在下一根 1 分钟 K 线发出入场信号，
下单前复查授权、最新价和账户风险，占用一次再下限价单。仓位、杠杆、交易所止损、总开关、最长持有仍由框架执行。
没有止盈目标：离场靠止损、框架强制离场，以及 v2.80 的交易员收紧 / 减仓 / 平仓请求（只管本策略自己开的仓）。
开仓前还要过模块 B 的风控（s03ft.live_risk.allow_entry：当日亏损熔断、连续亏损冷却、单合约冷却）。
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from freqtrade.persistence import Order, Trade

import fw_ops
import fw_venue as venue
from framework_base import FrameworkStrategy, decode_plan, guarded_stop
from s03ft import live_account, live_order as book, live_recover, market

log = logging.getLogger(__name__)
try:                                     # 模块 B（v2.81）的风控接口
    from s03ft import live_risk
except Exception:                        # noqa: BLE001 - v2.88：不可用时拒绝开新仓；策略仍要加载，才能继续管理已有持仓
    live_risk = None
    log.exception("AgentLive 风控模块不可用：不开新仓，已有持仓照常管理")

ACCOUNT_RETRY_S = 60                     # 示例值：读账户 UID 失败后多久再试
# 第二步的风险分配文件。临场单读其中的 live 份额（三方份额由模块 B 实现）；没有这个键或没有文件 = 1
ALLOCATION = os.environ.get("S03_AGENT_ALLOCATION", "/var/lib/s03-ft/agent-allocation.json")


def _now():
    return datetime.now(timezone.utc)


def _oid(tag):
    plan = decode_plan(tag)
    if not plan or not re.fullmatch(r"al-[0-9a-f]{12}", plan["user"]):
        raise ValueError("缺少完整的临场单编号")
    return plan["user"][3:]


class AgentLive(FrameworkStrategy):
    timeframe = "1m"
    startup_candle_count = 1
    strict_plan_stop = True
    framework_params = {"better_fill_policy": "exit", "stop_min_mode": "skip"}

    def validate_settings(self):
        cfg = self.config
        orders = cfg.get("order_types") or {}
        kill = cfg.get("fw_kill_switch") or {}
        if (cfg.get("strategy") != book.STRATEGY or cfg.get("bot_name") != book.BOT
                or cfg.get("initial_state") != "paused" or cfg.get("force_entry_enable", False) is not False
                or cfg.get("fw_agent") or self.timeframe != "1m" or cfg.get("margin_mode") != "isolated"
                or cfg.get("trading_mode") != "futures" or cfg.get("position_adjustment_enable") is not True
                or cfg.get("max_entry_position_adjustment") != 0 or cfg.get("use_exit_signal") is not True
                or not self.use_custom_stoploss or self.trailing_stop or self.max_entry_position_adjustment != 0
                or orders.get("entry") != "limit" or orders.get("stoploss_on_exchange") is not True
                or self.order_types.get("entry") != "limit" or self.order_types.get("stoploss_on_exchange") is not True
                or self.entry_settings()["mode"] not in ("auto", "limit")
                or self.entry_settings()["limit_fallback"] != "skip"
                or kill.get("enabled") is not True or "daily_dd_pct" not in kill
                or kill.get("state_file", "fw_kill.json") != "fw_kill.json"
                or Path(cfg["user_data_dir"]).resolve() != book.ROOT / "user_data"
                or cfg.get("db_url") != "sqlite:///" + str(book.ROOT / "tradesv3.agent-live-testnet.sqlite")
                or not venue.agent_testnet_ok(cfg, self._runmode(), self.dp._exchange)):
            raise ValueError("AgentLive 仅允许隔离、暂停启动、具备保护的官方模拟盘")

    def _allocation(self) -> float:
        try:
            raw = open(ALLOCATION, encoding="utf-8").read()
        except FileNotFoundError:
            return 1.0
        d = json.loads(raw)
        if not isinstance(d, dict):
            raise ValueError("风险分配文件无效")
        v = d.get("live", 1.0)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < float(v) <= 1:
            raise ValueError("风险分配文件的 live 份额无效")
        return float(v)

    def entry_risk_scale(self, entry_tag) -> float:
        """交易员给的 risk_scale × 风险份额（v2.79）。读不到单据时返回 0（不入场）。"""
        try:
            d = book.waiting_order(_oid(entry_tag))
            return 0.0 if d is None else float(d["risk_scale"]) * self._allocation()
        except Exception:
            log.exception("AgentLive 读不到这一单的风险系数，不入场")
            return 0.0

    def _authorization(self, pair, now):
        self.validate_settings()
        b = book.policy(now)
        pool = {p for ps in b["pair_pool"].values() for p in ps}
        if (not getattr(self, "_fw_started", False) or fw_ops.kill_blocks_entry(self._kill_state())
                or b["exchange"] != self.config["exchange"]["name"]
                or pair not in pool or pair not in self.dp.current_whitelist()):
            raise ValueError("环境、交易所、合约池或总开关不允许执行")
        return b

    def _check_account(self):
        """v2.88：账户身份绑定。UID 每个进程只读一次（凭据在启动时固定），绑定文件每次重读。不通过抛 ValueError。"""
        name = self.config["exchange"]["name"]
        live_account.binding(name)
        uid = getattr(self, "_account_uid", None)
        if uid is None:
            if time.monotonic() < getattr(self, "_account_retry", 0):
                raise ValueError("读不到账户 UID，稍后重试")
            self._account_retry = time.monotonic() + ACCOUNT_RETRY_S
            try:
                uid = live_account.fetch_uid(self.dp._exchange._api)
            except Exception as exc:                     # noqa: BLE001 - 异常内容可能带账户信息，只留类型
                raise ValueError(f"读不到账户 UID：{type(exc).__name__}") from None
            self._account_uid = uid
        live_account.verify(name, uid)

    def _entry_authorization(self, pair, now):
        """开新仓比管理持仓多三项：账户身份、风控模块可用、今天没有自动平过答复丢失的入场（v2.93）。
        v2.97 起还要没有被自动锁定；挂着没成交的入场单也用它复查，所以锁定后会撤掉。"""
        b = self._authorization(pair, now)
        if live_risk is None:
            raise ValueError("风控模块不可用，不开新仓")
        if book.lost_halted(now):
            raise ValueError(book.LOST_HALT)
        from s03ft import live_guard                     # 放在这里：模块坏了只拒绝开新仓，不影响管理已有持仓
        stopped = live_guard.entry_problems(now)
        if stopped:
            raise ValueError("；".join(stopped))
        self._check_account()
        return b

    def populate_indicators(self, dataframe, metadata):
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_long"] = dataframe["exit_short"] = 0
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"] = dataframe["enter_short"] = 0
        dataframe["enter_tag"] = dataframe["fw_entry_mode"] = ""
        for col in ("fw_entry_price", "fw_entry_cap", "fw_stop"):
            dataframe[col] = float("nan")
        if dataframe.empty or not dataframe.index.is_unique:
            return dataframe
        try:
            now, pair = _now(), metadata["pair"]
            b = self._entry_authorization(pair, now)
            row = book.inspect(pair, now, b)
            if row:
                oid, d = row
                idx = dataframe.index[-1]
                dataframe.loc[idx, ["enter_tag", "fw_entry_mode"]] = [book.TAG + oid, "limit"]
                dataframe.loc[idx, ["fw_entry_price", "fw_entry_cap", "fw_stop"]] = [d["entry_price"], d["entry_price"], d["stop"]]
                dataframe.loc[idx, "enter_long" if d["side"] > 0 else "enter_short"] = 1
        except Exception as exc:
            log.warning("AgentLive 未生成入场信号：%s", str(exc)[:200] if type(exc) is ValueError else type(exc).__name__)
        return dataframe

    def entry_quote(self, pair, entry_tag):
        oid = _oid(entry_tag)
        self._entry_authorization(pair, _now())
        self.wallets.update(require_update=True)
        ticker = self.dp.ticker(pair)
        now = _now()
        b = self._entry_authorization(pair, now)
        price = book.quote(ticker, pair, now)
        if not book.inspect(pair, now, b, oid=oid, price=price):
            return None
        return ticker

    def _account(self, pair, now, new_risk):
        """实际仓位和本地交易逐一核对；已有临场单的止损风险只算一次。"""
        positions = self.wallets.get_all_positions()
        trades = Trade.get_trades_proxy(is_open=True)
        if (pair in positions or len(positions) != len(trades) or set(positions) != {t.pair for t in trades}):
            raise ValueError("独立账户存在未匹配的持仓或挂单")
        held = []
        equity = market._number(self.wallets.get_total_stake_amount())
        for t in trades:
            pos = positions[t.pair]
            oid = _oid(t.enter_tag)
            if (pos.symbol != t.pair or pos.side != ("short" if t.is_short else "long")
                    or not math.isclose(market._number(pos.position), market._number(t.amount), rel_tol=1e-9)
                    or self._entry_in_flight(t) or t.has_open_orders or t.get_custom_data("fw_invalid")
                    or t.exchange != self.config["exchange"]["name"]):
                raise ValueError("仓位方向、数量或订单状态不一致")
            if self._observe(t) not in ("protected", "reduced"):
                raise ValueError("持仓缺少交易所止损")
            held.append((oid, t.pair))
            equity += min(0, market._number(pos.unrealized_pnl))
        used = market._number(self._open_risk(trades))
        limit = equity * self.fw["max_open_risk"] * self.risk_scale(now)[0] * self._allocation()
        if not (0 < new_risk and 0 <= used and used + new_risk <= market._number(limit)):
            raise ValueError("临场单与账户已有风险合计超限")
        return held

    def reserve_entry(self, pair, order_type, amount, rate, entry_tag, side, current_time, quote):
        if not quote or order_type != "limit" or not all(math.isfinite(x) and x > 0 for x in (amount, rate)):
            return False
        oid = _oid(entry_tag)
        now = _now()
        b = self._entry_authorization(pair, now)
        row = book.inspect(pair, now, b, oid=oid)
        if not row:
            return False
        _, d = row
        plan = decode_plan(entry_tag)
        short = side == "short"
        requested = rate
        rate = self._round_price(pair, rate)
        equity = self.wallets.get_total_stake_amount()
        cap = self.custom_stake_amount(pair, now, rate, 0, None, equity, 1.0, entry_tag, side)
        if not math.isfinite(cap) or not 0 < amount * rate <= math.nextafter(cap, math.inf):
            return False
        if (short != (d["side"] < 0) or plan["mode"] != "limit" or plan["entry"] != d["entry_price"]
                or plan["cap"] != d["entry_price"] or plan["stop"] != d["stop"]
                or (rate < d["entry_price"] if short else rate > d["entry_price"])
                or guarded_stop(rate, d["stop"], self.fw_for(pair), short) != d["stop"]):
            return False
        held = self._account(pair, now, amount * abs(rate - d["stop"]))
        blocked = self.risk_gate(pair, "short" if short else "long", d["risk_scale"], now)
        if blocked:
            log.warning("AgentLive 风控拒绝开仓 %s：%s", pair, "；".join(blocked)[:300])
            return False
        now = _now()
        price = book.quote(quote, pair, now)
        return book.inspect(pair, now, b, oid=oid, price=price, claim=True, positions=held,
                            request=(entry_tag, amount, requested)) is not None

    def cancel_pending_plan(self, pair, trade, current_time):
        """IOC：第一次超时检查就撤（近似立即成交否则撤销）；限价单：到期、撤权、止损被越过时撤。"""
        oid = _oid(trade.enter_tag)
        try:
            d = book.order_for(oid, pair)
            if d["order_type"] == "ioc":
                return True
            now = _now()
            b = self._entry_authorization(pair, now)
            if not book.inspect(pair, now, b, oid=oid, pending=True):        # 到期或边界变更：记为撤单中
                return True
            ticker = self.dp.ticker(pair)
            now = _now()
            price = book.quote(ticker, pair, now)
            return not book.inspect(pair, now, b, oid=oid, price=price, pending=True)
        except Exception:
            log.exception("AgentLive 挂单复查失败，撤单：%s", pair)
            return True

    def _observe(self, trade):
        if trade.exchange != self.config["exchange"]["name"]:
            raise ValueError("交易所与独立实例不匹配")
        return book.observe(_oid(trade.enter_tag), decode_plan(trade.enter_tag), trade, _now(),
                            self.config["exchange"]["name"])

    def record_plan_fill(self, pair, trade, order, current_time):
        if getattr(order, "safe_filled", 0) and trade.pair == pair:
            self._observe(trade)

    def sync_plan_orders(self):
        # 不依赖新开仓授权，撤权后仍同步存量。先取证，再进执行库事务。
        self.validate_settings()
        active = book.active(_now())
        if not active:
            return
        trades = list(Trade.get_trades_proxy(is_open=True))
        seen = {_oid(t.enter_tag) for t in trades}
        if active.keys() - seen:
            since = min(market._utc(active[o][1]) for o in active.keys() - seen)
            trades.extend(Trade.get_trades_proxy(is_open=False, close_date=since))
        matches = {}
        for t in trades:
            oid = _oid(t.enter_tag)
            if oid in active:
                if oid in matches:
                    raise ValueError("同一临场单对应多笔交易")
                matches[oid] = t
        for oid, (pair, _, previous) in active.items():
            try:
                if oid in matches:
                    self._observe(matches[oid])
                elif (previous and previous["phase"] in ("pending", "verify_cancel")
                      and previous["exchange"] == self.config["exchange"]["name"]):
                    receipt = self.dp._exchange.fetch_order(previous["entry"], pair)
                    self.wallets.update(require_update=True)
                    if pair in self.wallets.get_all_positions():
                        raise ValueError("仍有同合约仓位")
                    book.confirm_empty(oid, previous, receipt, _now())
                elif previous is None and self.config["exchange"]["name"] in live_recover.EXCHANGES:
                    self._recover_lost(oid, pair)
                else:
                    log.error("AgentLive 缺少可核对的交易，保留占用：%s", pair)
            except Exception as exc:
                log.error("AgentLive 对账未确认，保留占用：%s %s", pair, type(exc).__name__)

    def _recover_lost(self, oid, pair):
        """v2.93：占用后没有本地交易，说明入场答复丢失或请求没发出。查清后撤单或平仓，撤权后也执行。"""
        self._check_account()                            # 账户不对时查不到单，不能当成没有下单
        if getattr(self, "_lost", None) is None:
            self._lost = live_recover.Recovery(self.dp._exchange, self._position,
                                               lambda order_id: Order.order_by_id(order_id) is not None)
        result = self._lost.step(oid, _now())
        if result:
            log.error("AgentLive 入场答复丢失，处理中：%s %s %s", pair, oid, result)

    def _position(self, pair):
        self.wallets.update(require_update=True)
        return self.wallets.get_all_positions().get(pair)

    def risk_gate(self, pair, side, risk_scale, now) -> list[str]:
        """模块 B 的开仓风控。v2.88 起模块不可用 = 拒绝（之前是放行）。"""
        if live_risk is None:
            return ["风控模块不可用"]
        return list(live_risk.allow_entry(pair, side, risk_scale, now))

    def take_profit_legs(self, trade):
        return []

    # ---------------------------------------------------------- v2.80 持仓管理
    def _pending(self, trade, kind):
        if getattr(trade, "strategy", book.STRATEGY) != book.STRATEGY:      # 只管本策略自己开的仓
            return None
        reqs = [r for r in book.pending_manage(_oid(trade.enter_tag)) if r["kind"] == kind]
        return reqs[-1] if reqs else None

    def _manage_allowed(self, trade, kind) -> bool:
        if live_risk is None:
            return True
        return not live_risk.allow_manage(trade.pair, kind, _now())

    def manage_plan_stop(self, trade, current_rate, current_time):
        """收紧止损：撤权后不再执行新请求，已生效的止损保留。"""
        req = self._pending(trade, "tighten")
        if req is None:
            return
        try:
            self._authorization(trade.pair, _now())
            reason = self.tighten_stop(trade, req["stop"], current_rate) if self._manage_allowed(trade, "tighten") \
                else "risk_refused"
            if reason == "not_tighter" and trade.get_custom_data("stop_px") == req["stop"]:
                reason = None                                # v2.102：上一轮已收紧、只是结果没写成功
        except ValueError:
            reason = "not_authorized"
        book.record_outcome(req["seq"], reason or "applied", _now())

    def adjust_trade_position(self, trade, current_time, current_rate, current_profit, min_stake, max_stake,
                              current_entry_rate, current_exit_rate, current_entry_profit, current_exit_profit, **kwargs):
        """减仓：按剩余仓位的比例下一笔离场单，每个请求只下一次（之后以订单证据为准）。减少风险，撤权后也执行。"""
        try:
            req = self._pending(trade, "reduce")
        except Exception:
            log.exception("AgentLive 读不到减仓请求")
            req = None
        if req is not None and not getattr(trade, "has_open_orders", False):
            if self._bind_stop(trade) is None or not self._manage_allowed(trade, "reduce"):
                book.record_outcome(req["seq"], "not_reducible", _now())
                return None
            book.record_outcome(req["seq"], "reduce_signalled", _now())
            return -float(trade.stake_amount) * float(req["fraction"]), "al_reduce"
        return super().adjust_trade_position(trade, current_time, current_rate, current_profit, min_stake, max_stake,
                                             current_entry_rate, current_exit_rate, current_entry_profit,
                                             current_exit_profit, **kwargs)

    def _agent_exit(self, trade) -> str | None:
        """交易员的平仓请求（al_agent_exit），或 v2.85 跟随影子平仓（al_shadow_exit）。发出后保持。"""
        req = self._pending(trade, "exit")
        if req is not None:
            trade.set_custom_data("al_agent_exit", req["seq"])
            book.record_outcome(req["seq"], "exit_signalled", _now())
            return "al_agent_exit"
        if getattr(trade, "strategy", book.STRATEGY) == book.STRATEGY:
            oid = _oid(trade.enter_tag)
            if book.follow_pending(oid):
                trade.set_custom_data("al_shadow_exit", 1)
                book.record_follow(oid, "exit_signalled", _now())
                return "al_shadow_exit"
        for key in ("al_agent_exit", "al_shadow_exit"):
            if trade.get_custom_data(key) is not None:
                return key
        return None

    def strategy_exit(self, pair, trade, current_time, current_rate, last_row):
        """平仓：交易员请求或影子已结束后，按框架的离场流程平掉这份临场单（减少风险，撤权后也执行）。"""
        try:
            return self._agent_exit(trade)
        except Exception:
            log.exception("AgentLive 平仓请求核对失败，保持止损保护")
        return None
