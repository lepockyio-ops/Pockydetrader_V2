"""独立官方模拟盘。Agent 只提交意图，Freqtrade 和 FrameworkStrategy 负责执行。"""
from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

import fw_venue as venue
from framework_base import FrameworkStrategy, decode_plan, guarded_stop
from s03ft import plan_execution as book

log = logging.getLogger(__name__)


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

    def _authorization(self, pair, now):
        self.validate_settings()
        cfg = book.policy(now)
        if (not getattr(self, "_fw_started", False) or self._kill_state().get("killed")
                or cfg["exchange"] != self.config["exchange"]["name"]
                or pair not in cfg["pairs"] or pair not in self.dp.current_whitelist()):
            raise ValueError("环境、交易所、交易池或总开关不允许执行")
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
            cfg = self._authorization(pair, now)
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
        self._authorization(pair, _now())
        ticker = self.dp.ticker(pair)
        now = _now()
        cfg = self._authorization(pair, now)
        price = book.quote(ticker, pair, now, cfg)
        if not book.inspect_plan(pair, now, cfg, pid=pid, price=price):
            return None
        return ticker

    def reserve_entry(self, pair, order_type, amount, rate, entry_tag, side, current_time, quote):
        if not quote or order_type != "limit" or not all(math.isfinite(x) and x > 0 for x in (amount, rate)):
            return False
        pid = _pid(entry_tag)
        frame, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        now = _now()
        cfg = self._authorization(pair, now)
        match = self._confirmed(frame, pair, now, cfg, pid)
        if not match:
            return False
        _, d, _, ts = match
        plan = decode_plan(entry_tag)
        short = side == "short"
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
        now = _now()
        if int(now.timestamp()) // 900 != ts // 900 + 1:
            return False
        price = book.quote(quote, pair, now, cfg)
        return book.inspect_plan(pair, now, cfg, pid=pid, price=price, claim=True) is not None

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

    def record_plan_fill(self, pair, trade, order, current_time):
        if not getattr(order, "safe_filled", 0) or (trade.is_open and order.ft_order_side != trade.entry_side):
            return
        targets = book.filled(_pid(trade.enter_tag), pair, _now(), closed=trade.is_open is False)
        trade.set_custom_data("agent_targets", targets)

    def _targets(self, trade):
        return trade.get_custom_data("agent_targets") or book.targets(_pid(trade.enter_tag), trade.pair)

    def take_profit_legs(self, trade):
        stop = trade.get_custom_data("stop_px")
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
            target = self._targets(trade)[-1]["price"]
        except Exception:
            log.exception("AgentPlan 无法核对最终目标，请人工核对")
            return None
        if (current_rate <= target if trade.is_short else current_rate >= target):
            return "ap_final"
        return None
