"""AI 因子交易员（v2.106）。**只用于 OKX 本地模拟盘**，规格见 docs/AI_FACTOR.md。

每天日线收盘后 s03ft ai run 把 LLM 的决定写进 user_data/ai_factor/days/<日期>.json，本策略只照着执行：
开哪个、哪个方向、多大（单笔风险的 0.25 到 1 倍）、止损多远、平哪个。金额、风险上限、止损单、最长持有和总开关由框架执行。
回测模式只用来检查代码：重放已有的决定文件，结果不能当证据。
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from pandas import DataFrame

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from framework_base import FrameworkStrategy, decode_plan  # noqa: E402

logger = logging.getLogger(__name__)

PAIRS = ("pairs", "ai-factor.json")                            # 与附加配置里的 pairlist_url 一致
DAYS = ("ai_factor", "days")
BASE_PAIR = "BTC/USDT:USDT"                                     # 交易对列表不能为空；框架也用 BTC 判断行情状态
TAG = re.compile(r"ai-(\d{4})(\d{2})(\d{2})-.+")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class AgentFactor(FrameworkStrategy):
    timeframe = "1h"
    startup_candle_count = 1
    process_only_new_candles = False                            # 决定文件在整点之后才写出，每轮都看
    framework_params = {"stop_max_pct": 25.0}                   # LLM 可选的止损最远 20%，留出进场价偏差

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._cache: dict = {}
        f = self._file(*PAIRS)
        if self._is("dry_run") and not f.exists():              # RemotePairList 启动时要求文件已经存在
            f.write_text(json.dumps({"pairs": [BASE_PAIR]}), "utf-8")

    # ---------------------------------------------------------- 运行环境
    def _is(self, runmode: str) -> bool:
        c = self.config
        return (c.get("dry_run") is True and c.get("fw_sim_only") is True and (c.get("exchange") or {}).get("name") == "okx"
                and bool(c.get("user_data_dir")) and str(getattr(c.get("runmode"), "value", "")) == runmode)

    def validate_settings(self) -> None:
        if not self._is("dry_run") and not self._is("backtest"):
            raise ValueError("AgentFactor 只能用 OKX 本地模拟配置运行（sim dryrun），不支持实盘和官方模拟盘")

    def _file(self, *parts: str) -> Path:
        f = Path(self.config["user_data_dir"]).joinpath(*parts)
        f.parent.mkdir(parents=True, exist_ok=True)
        return f

    # ---------------------------------------------------------- 决定
    def _day(self, day: str) -> dict | None:
        """某一天的决定。文件写出后不再改，所以读到一次就缓存；读不懂时当作没有决定。"""
        if day not in self._cache:
            f = self._file(*DAYS, f"{day}.json")
            if not f.exists():
                return None
            try:
                d = json.loads(f.read_text("utf-8"))
                self._cache[day] = {**d, "as_of": datetime.fromisoformat(d["as_of"]), "until": datetime.fromisoformat(d["until"])}
            except (OSError, ValueError, KeyError, TypeError):
                logger.exception("决定文件读不懂，不按它交易：%s", f)
                return None
        return self._cache[day]

    def _signal(self, pair: str, now: datetime) -> dict | None:
        d = self._day(now.strftime("%Y-%m-%d"))
        if not d or not d["as_of"] <= now < d["until"]:
            return None
        return next((o for o in d["open"] if o["pair"] == pair), None)

    def _order(self, tag) -> dict | None:
        """入场标签 → 当初的开仓决定。"""
        user = (decode_plan(tag) or {}).get("user", "")
        m = TAG.fullmatch(user)
        d = self._day("-".join(m.groups())) if m else None
        return next((o for o in d["open"] if o["id"] == user), None) if d else None

    # ---------------------------------------------------------- 框架接口
    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["fw_stop"] = float("nan")
        for i, o in self._rows(dataframe, metadata["pair"]):
            stop = float(dataframe.at[i, "close"]) * (1 - o["side"] * o["stop_pct"] / 100)
            dataframe.loc[i, ["enter_long" if o["side"] > 0 else "enter_short", "enter_tag", "fw_entry_mode", "fw_stop", "fw_priority"]] = (
                1, o["id"], "taker", stop, float(o["priority"]))
        return dataframe

    def _rows(self, df: DataFrame, pair: str) -> list[tuple]:
        """[(信号写在哪一行, 开仓决定)]。模拟盘看最后一行；回测写在每天 00:00 那根，它收盘后（01:00）进场。"""
        if df.empty:
            return []
        if self._is("backtest"):
            at = ((i, self._signal(pair, t.to_pydatetime())) for i, t in df["date"].items() if t.hour == 0)
            return [(i, o) for i, o in at if o]
        o = self._signal(pair, _now())
        return [(df.index[-1], o)] if o else []

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        return dataframe

    def custom_entry_price(self, pair, trade, current_time, proposed_rate, entry_tag, side, **kwargs) -> float:
        """回测按开盘价成交，不取整：取整后可能落到 K 线外，变成没成交。"""
        if self._is("backtest"):
            return proposed_rate
        return super().custom_entry_price(pair, trade, current_time, proposed_rate, entry_tag, side, **kwargs)

    def entry_risk_scale(self, entry_tag) -> float:
        o = self._order(entry_tag)
        return float(o["size"]) if o else 0.0                   # 0 = 不入场

    def reserve_entry(self, pair, order_type, amount, rate, entry_tag, side, current_time, quote) -> bool:
        """同一个决定只做一次：当天止损离场后不再按它进场。"""
        from freqtrade.persistence import Trade

        o, mine = self._signal(pair, current_time if self._is("backtest") else _now()), (decode_plan(entry_tag) or {}).get("user")
        return (bool(o) and o["id"] == mine and (o["side"] > 0) == (side == "long")
                and not any((decode_plan(t.enter_tag) or {}).get("user") == mine for t in Trade.get_trades_proxy(pair=pair)))

    def strategy_exit(self, pair, trade, current_time, current_rate, last_row) -> str | None:
        """LLM 当天决定平仓的，立即平。只平在这个决定之前开的仓。"""
        d = self._day(current_time.strftime("%Y-%m-%d"))
        if d and trade.open_date_utc < d["as_of"] and any(c["pair"] == pair for c in d["close"]):
            return "ai_close"
        return None
