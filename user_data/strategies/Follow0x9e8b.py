"""0x9e8b 首仓跟随（v2.104）。**只用于本地模拟盘和回测**，规格见 docs/FOLLOW_0X9E8B.md，信号规则见 fw_follow.py。

他的一段持仓第一次达到 5 万美元后，下一个整点同方向进场，24 小时后平仓；不加仓，也不看他什么时候平仓。
检验过的规则没有止损。框架要求必须有，这里用一个很宽的止损，只防极端行情。
回测（v2.105）重放存下来的历史成交，用 s03ft follow backtest 运行；那段成交已经看过，只能核对代码。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from pandas import DataFrame

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fw_follow as FF  # noqa: E402
from framework_base import FrameworkStrategy, decode_plan  # noqa: E402

logger = logging.getLogger(__name__)

ADDRESS = "0x9e8b1e51c642f4c8b87c6ba11c53d516a218afc4"
HOLD_S = 24 * 3600
LATE_S = 300                    # 整点后 5 分钟内没能进场就放弃这一次
POLL_S, RETRY_S = 60, 15        # 看他成交的间隔；出错后的重试间隔（秒）
STOP_PCT = 20.0                 # 止损距离（%，用户选择）
PAIRS = ("pairs", "follow-0x9e8b.json")                       # 与附加配置里的 pairlist_url 一致
BASE_PAIR = "BTC/USDC:USDC"     # 交易对列表不能为空
FILLS = ("follow_0x9e8b", "fills.jsonl.gz")                   # 回测用的历史成交


def pair_of(coin: str) -> str:
    """Hyperliquid 的标的名 → freqtrade 交易对：kPEPE → KPEPE/USDC:USDC，xyz:GOLD → XYZ-GOLD/USDC:USDC。"""
    return f"{coin.replace(':', '-').upper()}/USDC:USDC"


def _now() -> float:
    return datetime.now(timezone.utc).timestamp()


class Follow0x9e8b(FrameworkStrategy):
    timeframe = "1h"
    startup_candle_count = 1
    process_only_new_candles = False    # 信号来自他的成交，可能比 K 线晚到几秒，所以每轮都看
    framework_params = {"stop_max_pct": STOP_PCT * 1.25}          # 收盘价和进场价会差一点，留出余量

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._tracker, self._next_poll, self._polled = FF.Tracker(), 0.0, 0.0
        if self._is_sim() and not self._file(*PAIRS).exists():    # RemotePairList 启动时要求文件已经存在
            self._write_pairs([])

    # ---------------------------------------------------------- 运行环境
    def _is_sim(self, runmode: str = "dry_run") -> bool:
        c = self.config
        return (c.get("dry_run") is True and c.get("fw_sim_only") is True
                and (c.get("exchange") or {}).get("name") == "hyperliquid" and bool(c.get("user_data_dir"))
                and str(getattr(c.get("runmode"), "value", "")) == runmode)

    def validate_settings(self) -> None:
        if self._is_sim("backtest"):
            f = self._file(*FILLS)
            if not f.exists():
                raise ValueError(f"回测需要他的历史成交 {f}：先运行 s03ft follow data")
            self._tracker = FF.replay(f)
            logger.info("0x9e8b 回测：重放历史成交，%d 个信号，成交记录断档 %d 处", len(self._tracker.sig), self._tracker.gaps)
        elif not self._is_sim():
            raise ValueError("Follow0x9e8b 只能用 Hyperliquid 本地模拟配置运行（sim dryrun 或 follow backtest），不支持实盘和官方模拟盘")

    def strategy_files(self) -> list:
        return [*super().strategy_files(), FF.__file__]

    def _file(self, *parts: str) -> Path:
        f = Path(self.config["user_data_dir"]).joinpath(*parts)
        f.parent.mkdir(parents=True, exist_ok=True)
        return f

    def _write_pairs(self, pairs: list[str]) -> None:
        """只订阅他最近在做的标的：Hyperliquid 限频，全市场的 K 线一小时内的头几分钟读不完。"""
        f, text = self._file(*PAIRS), json.dumps({"pairs": sorted({BASE_PAIR, *pairs})})
        if not f.exists() or f.read_text("utf-8") != text:
            tmp = f.with_suffix(".tmp")
            tmp.write_text(text, "utf-8")
            tmp.replace(f)

    # ---------------------------------------------------------- 信号
    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        super().bot_loop_start(current_time, **kwargs)
        if self._is_sim("backtest"):                              # 回测不联网，信号在启动时已经重放好
            return
        now = _now()
        new_hour = now // 3600 != self._polled // 3600            # 整点后第一轮必须先补齐上一小时的成交
        if now < self._next_poll and not new_hour:
            return
        try:
            FF.poll(self._tracker, ADDRESS, now)
        except Exception as e:                                    # noqa: BLE001  网络问题：这一轮没有新信号，稍后重试
            self._next_poll = now + RETRY_S
            logger.warning("读不到 0x9e8b 的成交，%d 秒后重试：%s", RETRY_S, e)
            return
        self._polled, self._next_poll = now, now + POLL_S
        self._write_pairs([pair_of(c) for c in self._tracker.coins(now)])
        self._record(now)

    def _record(self, now: float) -> None:
        """每个信号记一行（包括没做成的），用来核对漏了哪些。第一行是开始时间，之前的信号不记。"""
        f = self._file("follow_0x9e8b", "signals.jsonl")
        rows = [json.loads(x) for x in f.read_text("utf-8").splitlines()] if f.exists() else []
        out = [] if rows else [{"start": now}]
        start, have = (rows or out)[0]["start"], {r.get("id") for r in rows}
        for s in self._tracker.sig:
            if s["entry"] >= start - LATE_S and self._id(s) not in have:
                out.append({"id": self._id(s), "pair": pair_of(s["coin"]), **s, "seen": now,
                            "late": now > s["entry"] + LATE_S})
                logger.info("0x9e8b 新信号：%s", out[-1])
        if out:
            with f.open("a", encoding="utf-8") as h:
                h.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in out)

    @staticmethod
    def _id(s: dict) -> str:
        return f"e8b-{s['coin']}-{'L' if s['side'] > 0 else 'S'}-{s['entry']}"

    def _signal(self, pair: str, now: float) -> dict | None:
        """这个交易对现在该进场的信号。看不清是不是新仓位（blind）的不做。"""
        return next((s for s in reversed(self._tracker.sig)
                     if pair_of(s["coin"]) == pair and 0 <= now - s["entry"] < LATE_S and not s["blind"]), None)

    # ---------------------------------------------------------- 框架接口
    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["fw_stop"] = float("nan")
        for i, s in self._rows(dataframe, metadata["pair"]):
            side = "enter_long" if s["side"] > 0 else "enter_short"
            stop = float(dataframe.at[i, "close"]) * (1 - s["side"] * STOP_PCT / 100)
            dataframe.loc[i, [side, "enter_tag", "fw_entry_mode", "fw_stop"]] = (1, self._id(s), "taker", stop)
        return dataframe

    def _rows(self, df: DataFrame, pair: str) -> list[tuple]:
        """[(信号写在哪一行, 信号)]。模拟盘只看最后一行；回测写在进场整点的前一根（那根收盘时进场），与模拟盘同一时刻。"""
        if df.empty:
            return []
        if not self._is_sim("backtest"):
            s = self._signal(pair, _now())
            return [(df.index[-1], s)] if s else []
        at = {int(t.timestamp()) + FF.HOUR: i for i, t in df["date"].items()}
        rows = {at[s["entry"]]: s for s in self._tracker.sig if pair_of(s["coin"]) == pair and s["entry"] in at}
        return list(rows.items())

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        return dataframe

    def custom_entry_price(self, pair, trade, current_time, proposed_rate, entry_tag, side, **kwargs) -> float:
        """回测按整点开盘价成交。不取整：开盘价正好是那根最高或最低价时，取整后会落到 K 线外，变成没成交。"""
        if self._is_sim("backtest"):
            return proposed_rate
        return super().custom_entry_price(pair, trade, current_time, proposed_rate, entry_tag, side, **kwargs)

    def reserve_entry(self, pair, order_type, amount, rate, entry_tag, side, current_time, quote) -> bool:
        """同一个信号只做一次：止损离场后，5 分钟内不再按同一个信号进场。"""
        from freqtrade.persistence import Trade

        me = (decode_plan(entry_tag) or {}).get("user")
        s = self._signal(pair, current_time.timestamp() if self._is_sim("backtest") else _now())
        if not s or self._id(s) != me:
            return False
        return not any((decode_plan(t.enter_tag) or {}).get("user") == me for t in Trade.get_trades_proxy(pair=pair))

    def strategy_exit(self, pair, trade, current_time, current_rate, last_row) -> str | None:
        """从信号的整点算起满 24 小时平仓。停机期间到点的，恢复运行后第一轮就平。"""
        user = (decode_plan(trade.enter_tag) or {}).get("user", "")
        start = int(user.rsplit("-", 1)[1]) if user.startswith("e8b-") else trade.open_date_utc.timestamp()
        return "follow_24h" if current_time.timestamp() >= start + HOLD_S else None
