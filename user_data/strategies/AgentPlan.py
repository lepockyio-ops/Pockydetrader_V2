"""独立官方模拟盘。Agent 只提交意图，Freqtrade 和 FrameworkStrategy 负责执行。"""
from __future__ import annotations

import json
import logging
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
from freqtrade.persistence import Order, Trade

import fw_ops
import fw_venue as venue
from framework_base import FrameworkStrategy, decode_plan, guarded_stop
from s03ft import live_order, live_recover, market, plan_execution as book, plan_sync

log = logging.getLogger(__name__)
# v2.69：第二步的风险分配。默认代理在两边之间分份额，交易计划这边只读，乘到单笔与总在险风险上（只会更严）
ALLOCATION = os.environ.get("S03_AGENT_ALLOCATION", "/var/lib/s03-ft/agent-allocation.json")


def _now():
    return datetime.now(timezone.utc)


def _pid(tag):
    plan = decode_plan(tag)
    if not plan or not re.fullmatch(r"ap-[0-9a-f]{64}", plan["user"]):
        raise ValueError("缺少完整的 AgentPlan 编号")
    return plan["user"][3:]


class AgentPlan(FrameworkStrategy):
    timeframe = "15m"
    startup_candle_count = 1
    strict_plan_stop = True
    framework_params = {"better_fill_policy": "exit", "stop_min_mode": "skip"}

    def validate_settings(self):
        cfg = self.config
        orders = cfg.get("order_types") or {}
        kill = cfg.get("fw_kill_switch") or {}
        if (cfg.get("strategy") != "AgentPlan" or cfg.get("bot_name") != book.BOT
                or cfg.get("initial_state") != "paused" or cfg.get("force_entry_enable", False) is not False
                or cfg.get("fw_agent") or self.timeframe != "15m" or cfg.get("margin_mode") != "isolated"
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
                or cfg.get("db_url") != "sqlite:///" + str(book.ROOT / "tradesv3.agent-testnet.sqlite")
                or not venue.agent_testnet_ok(cfg, self._runmode(), self.dp._exchange)):
            raise ValueError("AgentPlan 仅允许隔离、暂停启动、具备保护的官方模拟盘")

    def _agent_risk_scale(self) -> float:
        """v2.69：交易计划的风险份额（第二步分配文件的 plan）。文件不存在 = 1（按 fw_limits）；无效或读不到 = 报错（拒绝入场）。
        AgentPlan 的配置不允许 fw_agent，所以这里只看分配文件。"""
        try:
            raw = open(ALLOCATION, encoding="utf-8").read()
        except FileNotFoundError:
            return 1.0
        d = json.loads(raw)
        v = d.get("plan") if isinstance(d, dict) else None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < float(v) <= 1:
            raise ValueError("风险分配文件的 plan 份额无效")
        return float(v)

    def _authorization(self, pair, now):
        self.validate_settings()
        cfg = book.policy(now)
        if (not getattr(self, "_fw_started", False) or fw_ops.kill_blocks_entry(self._kill_state())
                or cfg["exchange"] != self.config["exchange"]["name"]
                or pair not in cfg["pairs"] or pair not in self.dp.current_whitelist()):
            raise ValueError("环境、交易所、交易池或总开关不允许执行")
        return cfg

    def _entry_authorization(self, pair, now):
        """v2.95：开新仓多一项：今天没有自动平过答复丢失的入场。管理已有持仓不受影响。"""
        cfg = self._authorization(pair, now)
        if book.lost_halted(now):
            raise ValueError(live_order.LOST_HALT)
        return cfg

    def populate_indicators(self, dataframe, metadata):
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_long"] = dataframe["exit_short"] = 0
        return dataframe

    def plan_trigger(self, candles, decision):
        """未来策略可增加收盘确认条件，不能放宽最终价格和框架风控。"""
        return book.in_zone(decision, float(candles.iloc[-1]["close"]))

    def _confirmed(self, frame, pair, now, cfg, pid=None, pending=False):
        row = book.inspect_plan(pair, now, cfg, pid=pid, pending=pending)
        if not row or frame is None or frame.empty:
            return None
        pid, d, submitted = row
        end = pd.Timestamp(now).floor("15min")
        start = pd.Timestamp(submitted).floor("15min")
        dates = pd.to_datetime(frame["date"], utc=True, errors="raise")
        mask = (dates >= start) & (dates < end)
        bars = frame.loc[mask]
        if bars.empty or len(bars) != (end - start) // pd.Timedelta("15min"):
            return None
        if not (pd.DatetimeIndex(dates[mask]) == pd.date_range(start, end, freq="15min", inclusive="left")).all():
            return None
        # 首根按整根极值保守检查。检查所有已收盘 K 线，避免价格反弹使失效计划复活。
        for opening, high, low, close, volume in bars[["open", "high", "low", "close", "volume"]].itertuples(
                index=False, name=None):
            if not (0 < low <= close <= high and low <= opening <= high and math.isfinite(high)
                    and math.isfinite(volume) and volume > 0):
                return None
            price = low if d["view"] == "long" else high
            if book.invalid(d, price):
                book.inspect_plan(pair, now, cfg, pid=pid, price=price, pending=pending)
                return None
        if not pending and (not book.in_zone(d, float(bars.iloc[-1]["close"]))
                            or not self.plan_trigger(bars, d)):
            return None
        return pid, d, bars.index[-1], int(end.timestamp()) - 900

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"] = dataframe["enter_short"] = 0
        dataframe["enter_tag"] = dataframe["fw_entry_mode"] = ""
        for col in ("fw_entry_price", "fw_entry_cap", "fw_stop"):
            dataframe[col] = float("nan")
        if dataframe.empty:
            return dataframe
        try:
            now, pair = _now(), metadata["pair"]
            cfg = self._entry_authorization(pair, now)
            match = self._confirmed(dataframe, pair, now, cfg)
            if match:
                pid, d, idx, _ = match
                if idx == dataframe.index[-1] and dataframe.index.is_unique:
                    dataframe.loc[idx, ["enter_tag", "fw_entry_mode"]] = ["ap-" + pid, "limit"]
                    dataframe.loc[idx, ["fw_entry_price", "fw_entry_cap", "fw_stop"]] = [
                        d["entry_price"], d["entry_price"], d["stop"]]
                    dataframe.loc[idx, "enter_" + d["view"]] = 1
        except Exception as exc:
            log.warning("AgentPlan 未生成入场信号：%s", type(exc).__name__)
        return dataframe

    def entry_quote(self, pair, entry_tag):
        pid = _pid(entry_tag)
        self._entry_authorization(pair, _now())
        self.wallets.update(require_update=True)
        ticker = self.dp.ticker(pair)
        now = _now()
        cfg = self._entry_authorization(pair, now)
        price = book.quote(ticker, pair, now, cfg)
        if not book.inspect_plan(pair, now, cfg, pid=pid, price=price):
            return None
        return ticker

    def _account(self, pair, now, new_risk):
        """实际仓位和本地交易按合约一一核对。已成交计划不重复计提风险。"""
        positions = self.wallets.get_all_positions()
        trades = Trade.get_trades_proxy(is_open=True)
        if (pair in positions or len(positions) != len(trades)
                or set(positions) != {t.pair for t in trades}):
            raise ValueError("独立账户存在未匹配的持仓或挂单")
        held = []
        equity = market._number(self.wallets.get_total_stake_amount())
        for t in trades:
            pos = positions[t.pair]
            pid = _pid(t.enter_tag)
            if (pos.symbol != t.pair or pos.side != ("short" if t.is_short else "long")
                    or not math.isclose(market._number(pos.position), market._number(t.amount), rel_tol=1e-9)
                    or self._entry_in_flight(t) or t.has_open_orders or t.get_custom_data("fw_invalid")
                    or t.exchange != self.config["exchange"]["name"]):
                raise ValueError("仓位方向、数量或订单状态不一致")
            _, phase = self._observe(t)
            if phase not in ("protected", "reduced"):
                raise ValueError("持仓缺少交易所止损")
            held.append((pid, t.pair))
            equity += min(0, market._number(pos.unrealized_pnl))
        used = market._number(self._open_risk(trades))
        limit = equity * self.fw["max_open_risk"] * self.risk_scale(now)[0]
        if not (0 < new_risk and 0 <= used and used + new_risk <= market._number(limit)):
            raise ValueError("计划与账户已有风险合计超限")
        return held

    def reserve_entry(self, pair, order_type, amount, rate, entry_tag, side, current_time, quote):
        if not quote or order_type != "limit" or not all(math.isfinite(x) and x > 0 for x in (amount, rate)):
            return False
        pid = _pid(entry_tag)
        frame, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        now = _now()
        cfg = self._entry_authorization(pair, now)
        match = self._confirmed(frame, pair, now, cfg, pid)
        if not match:
            return False
        _, d, _, ts = match
        plan = decode_plan(entry_tag)
        short = side == "short"
        requested_rate = rate
        rate = self._round_price(pair, rate)
        # 按一倍杠杆复算名义上限，避免最小下单量或取整抬高风险。
        equity = self.wallets.get_total_stake_amount()
        cap = self.custom_stake_amount(pair, now, rate, 0, None, equity, 1.0, entry_tag, side)
        if not math.isfinite(cap) or not 0 < amount * rate <= math.nextafter(cap, math.inf):
            return False
        if (side != d["view"] or plan["t"] != ts or plan["mode"] != "limit"
                or plan["entry"] != d["entry_price"] or plan["cap"] != d["entry_price"]
                or plan["stop"] != d["stop"] or not book.in_zone(d, rate)
                or (rate < d["entry_price"] if short else rate > d["entry_price"])
                or guarded_stop(rate, d["stop"], self.fw_for(pair), short) != d["stop"]):
            return False
        held = self._account(pair, now, amount * abs(rate - d["stop"]))
        now = _now()
        if int(now.timestamp()) // 900 != ts // 900 + 1:
            return False
        price = book.quote(quote, pair, now, cfg)
        return book.inspect_plan(pair, now, cfg, pid=pid, price=price, claim=True, positions=held,
                                 request=(entry_tag, amount, requested_rate)) is not None

    def cancel_pending_plan(self, pair, trade, current_time):
        pid = _pid(trade.enter_tag)
        self._authorization(pair, _now())
        ticker = self.dp.ticker(pair)
        frame, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        now = _now()
        cfg = self._authorization(pair, now)
        price = book.quote(ticker, pair, now, cfg)
        return (not book.inspect_plan(pair, now, cfg, pid=pid, price=price, pending=True)
                or not self._confirmed(frame, pair, now, cfg, pid, pending=True))

    def _observe(self, trade):
        if trade.exchange != self.config["exchange"]["name"]:
            raise ValueError("交易所与独立实例不匹配")
        return plan_sync.observe(_pid(trade.enter_tag), decode_plan(trade.enter_tag), trade, _now())

    def record_plan_fill(self, pair, trade, order, current_time):
        if not getattr(order, "safe_filled", 0) or trade.pair != pair:
            return
        targets, _ = self._observe(trade)
        trade.set_custom_data("agent_targets", targets)

    def sync_plan_orders(self):
        # 不依赖新开仓授权，撤权后仍同步存量。先取证，再进执行库事务。
        self.validate_settings()
        active = plan_sync.active(_now())
        if not active:
            return
        trades = list(Trade.get_trades_proxy(is_open=True))
        seen = {_pid(t.enter_tag) for t in trades}
        if active.keys() - seen:
            since = min(market._utc(active[p][1]) for p in active.keys() - seen)
            trades.extend(Trade.get_trades_proxy(is_open=False, close_date=since))
        matches = {}
        for t in trades:
            pid = _pid(t.enter_tag)
            if pid in active:
                if pid in matches:
                    raise ValueError("同一计划对应多笔交易")
                matches[pid] = t
        for pid, (pair, _, previous) in active.items():
            try:
                if pid in matches:
                    self._observe(matches[pid])
                elif (previous and previous["phase"] in ("pending", "verify_cancel")
                      and previous["exchange"] == self.config["exchange"]["name"]):
                    receipt = self.dp._exchange.fetch_order(previous["entry"], pair)
                    self.wallets.update(require_update=True)
                    if pair in self.wallets.get_all_positions():
                        raise ValueError("仍有同合约仓位")
                    plan_sync.confirm_empty(pid, previous, receipt, _now())
                elif previous is None and self.config["exchange"]["name"] in live_recover.EXCHANGES:
                    self._recover_lost(pid, pair)
                else:
                    log.error("AgentPlan 缺少可核对的交易，保留占用：%s", pair)
            except Exception as exc:
                log.error("AgentPlan 对账未确认，保留占用：%s %s", pair, type(exc).__name__)

    def _recover_lost(self, pid, pair):
        """v2.95：占用后没有本地交易，说明入场答复丢失或请求没发出。查清后撤单或平仓，撤权后也执行。"""
        if getattr(self, "_lost", None) is None:
            self._lost = live_recover.Recovery(self.dp._exchange, self._position,
                                               lambda order_id: Order.order_by_id(order_id) is not None, book)
        result = self._lost.step(pid, _now())
        if result:
            log.error("AgentPlan 入场答复丢失，处理中：%s %s %s", pair, pid[:12], result)

    def _position(self, pair):
        self.wallets.update(require_update=True)
        return self.wallets.get_all_positions().get(pair)

    def _targets(self, trade):
        return trade.get_custom_data("agent_targets") or book.targets(_pid(trade.enter_tag), trade.pair)

    def manage_plan_stop(self, trade, current_rate, current_time):
        """v2.65：执行交易员经计划代理提交的收紧止损请求。撤权后不再执行新请求，已生效的止损保留。"""
        pid = _pid(trade.enter_tag)
        pending = [r for r in book.pending_manage(pid) if r["kind"] == "tighten"]
        if not pending:
            return
        req = pending[-1]
        try:
            self._authorization(trade.pair, _now())
            reason = self.tighten_stop(trade, req["stop"], current_rate)
            if reason == "not_tighter" and trade.get_custom_data("stop_px") == req["stop"]:
                reason = None                                # v2.102：上一轮已收紧、只是结果没写成功
        except ValueError:
            reason = "not_authorized"
        book.record_outcome(req["seq"], reason or "applied", _now())

    def _agent_exit(self, trade):
        pid = _pid(trade.enter_tag)
        req = next((r for r in book.pending_manage(pid) if r["kind"] == "exit"), None)
        if req is None:
            return trade.get_custom_data("ap_agent_exit") is not None
        trade.set_custom_data("ap_agent_exit", req["seq"])
        book.record_outcome(req["seq"], "exit_signalled", _now())
        return True

    def take_profit_legs(self, trade):
        # 目标按计划里的绝对价格换算，以入场时的止损为 1R；收紧止损后目标不变（v2.65）。
        # v2.102：和框架用同一个基准。成交价更优、止损被放宽到下限时 order_stop 和实际止损不同，以前目标价会跟着偏
        stop = self.entry_stop(trade)
        if stop is None or stop == trade.open_rate:
            return []
        try:
            unit = abs(trade.open_rate - stop)
            return [(abs(t["price"] - trade.open_rate) / unit, t["fraction"], f"ap_tp_{i}")
                    for i, t in enumerate(self._targets(trade)[:-1], 1)]
        except Exception:
            log.exception("AgentPlan 目标不可用，保留保护性离场")
            return []

    def strategy_exit(self, pair, trade, current_time, current_rate, last_row):
        try:
            if self._agent_exit(trade):
                return "ap_agent_exit"
        except Exception:
            log.exception("AgentPlan 平仓请求核对失败，按原计划管理")
        try:
            target = self._targets(trade)[-1]["price"]
        except Exception:
            log.exception("AgentPlan 无法核对最终目标，请人工核对")
            return None
        if (current_rate <= target if trade.is_short else current_rate >= target):
            return "ap_final"
        return None
