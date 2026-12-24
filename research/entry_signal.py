"""v2.94 入场信号检验（research entry-signal）：取出策略的原始入场信号，和随机入场比较。

检验在 fwresearch/entry_signal.py（不依赖 freqtrade）；这里负责截断行情、用 freqtrade 算信号、写报告。
用法：s03ft research entry-signal --idea <id> [--start 20220101] [--horizons 1,3,7,14]

- 必须先登记样本外起点。先把行情截到起点之前、写进临时目录，策略只能读这个目录，样本外的 K 线根本不在里面。
- 信号由 freqtrade 的回测流程算出（含框架的方向、行情状态、选币过滤），不模拟成交，不受持仓名额限制。
- 每次运行记入想法登记簿：看过一组参数的结果就算一次尝试，之后同一组参数再回测不会重复计数。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType

import pandas as pd

if __name__ == "__main__":                                  # 子进程只取信号，不需要仓库里的其他模块
    E = _tf_minutes = _ymd = None
else:
    from fwresearch import entry_signal as E
    from prevalidate import _tf_minutes, _ymd

KEEP = ("date", "open", "enter_long", "enter_short")


def truncated_datadir(src: Path, dst: Path, tf: str, holdout_start: str) -> int:
    """把 src/futures 里不短于基础周期的行情和资金费率截到样本外起点之前。跨过起点的大周期 K 线整根去掉。返回文件数。"""
    cut, n = pd.Timestamp(holdout_start, tz="UTC"), 0
    (dst / "futures").mkdir(parents=True, exist_ok=True)
    for f in sorted((src / "futures").glob("*.feather")):
        try:
            _, otf, kind = f.stem.rsplit("-", 2)
            minutes = _tf_minutes(otf)
        except (ValueError, KeyError):
            continue
        if kind != "funding_rate" and minutes < _tf_minutes(tf):
            continue
        df = pd.read_feather(f)
        end = pd.to_datetime(df["date"], utc=True) + (pd.Timedelta(0) if kind == "funding_rate" else pd.Timedelta(minutes=minutes))
        df = df[end < cut if kind == "funding_rate" else end <= cut]
        if len(df):
            df.reset_index(drop=True).to_feather(dst / "futures" / f.name)
            n += 1
    return n


def collect(m: ModuleType, timerange: str, datadir: Path, out: Path) -> tuple[dict, str | None]:
    """另开进程用 freqtrade 算信号（环境变量与 base 方案的回测相同）。返回 ({交易对: 表}, 错误)。"""
    out.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(Path(__file__).resolve()), str(out), "backtesting", *m.config_args(), *m.strategy_args(),
           "--timerange", timerange, "--cache", "none", "--export", "none", "--datadir", str(datadir)]
    r = subprocess.run(cmd, env=m.research_env("base"), capture_output=True, text=True)
    if r.returncode != 0:
        return {}, r.stderr[-1500:]
    names = json.loads((out / "pairs.json").read_text("utf-8"))
    return {p: pd.read_feather(out / f) for p, f in names.items()}, None


def run(m: ModuleType, idea: str, start: str, horizons: list[int] | None = None, seed: int = 42) -> dict:
    from fwresearch.ideas import IdeaBook

    idea = m.check_idea(idea)
    it = IdeaBook(m.IDEAS).get(idea)
    if not it.holdout_start:
        raise SystemExit(f"想法 {idea} 还没有登记样本外起点：先 lab idea holdout --id {idea} --start <日期>（信号检验只用样本内）")
    if pd.Timestamp(start) >= pd.Timestamp(it.holdout_start):
        raise SystemExit(f"--start {start} 不早于样本外起点 {it.holdout_start}：信号检验不读样本外数据")
    horizons = horizons or list(E.HORIZONS)
    if any(h < 1 for h in horizons) or len(set(horizons)) != len(horizons):
        raise SystemExit("--horizons 要是不重复的正整数天数")
    fp, req = m.fingerprint(), m.strategy_requirements()
    exchange, _ = m.exchange_and_pairs()
    tf = req.get("timeframe") or "1h"
    src = Path("user_data/data") / exchange
    if not (src / "futures").exists():
        raise SystemExit(f"没有行情目录 {src}/futures")
    timerange = f"{_ymd(start)}-{_ymd(it.holdout_start)}"
    m.record_backtest(idea, "base", req, fp, source="entry-signal", timerange=timerange, horizons=horizons)
    with tempfile.TemporaryDirectory(prefix="entry-signal-") as d:
        truncated_datadir(src, Path(d) / exchange, tf, it.holdout_start)
        signals, err = collect(m, timerange, Path(d) / exchange, Path(d) / "out")
    if err is not None:
        raise SystemExit(f"取信号失败：{err}")
    res = {"kind": "entry_signal", "idea": idea, "strategy": req["strategy"], "fingerprint": fp["id"], "timeframe": tf,
           "timerange": timerange, "holdout_start": it.holdout_start,
           "result": E.entry_signal_test(signals, pd.Timedelta(minutes=_tf_minutes(tf)), horizons, seed=seed),
           "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    lab = Path("research/lab")
    lab.mkdir(parents=True, exist_ok=True)
    stem = f"entry-signal-{idea}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    jp, mp = lab / f"{stem}.json", lab / f"{stem}.md"
    jp.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), "utf-8")
    mp.write_text(E.entry_signal_md(res), "utf-8")
    IdeaBook(m.IDEAS).attach(idea, "entry_signal", str(jp), summary=f"入场信号检验：{res['result']['status']}（只报告）")
    res["paths"] = {"json": str(jp), "markdown": str(mp)}
    return res


def _dump(out: Path, argv: list[str]) -> None:
    """子进程：和 freqtrade 回测相同的步骤算到入场信号为止，不撮合。"""
    from freqtrade.commands.arguments import Arguments
    from freqtrade.commands.optimize_commands import setup_optimize_configuration
    from freqtrade.data.converter import trim_dataframe
    from freqtrade.enums import RunMode
    from freqtrade.optimize.backtesting import Backtesting

    bt = Backtesting(setup_optimize_configuration(Arguments(argv).get_parsed_arg(), RunMode.BACKTEST))
    data, timerange = bt.load_bt_data()
    strategy, = bt.strategylist
    bt._set_strategy(strategy)
    names = {}
    for i, (pair, df) in enumerate(strategy.advise_all_indicators(data).items()):
        df = trim_dataframe(strategy.advise_entry(df, {"pair": pair}), timerange, startup_candles=bt.required_startup)
        for c in ("enter_long", "enter_short"):
            df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).astype(int) if c in df else 0
        if not bt._can_short:
            df["enter_short"] = 0
        names[pair] = f"{i}.feather"
        df[list(KEEP)].reset_index(drop=True).to_feather(out / names[pair])
    (out / "pairs.json").write_text(json.dumps(names), "utf-8")


if __name__ == "__main__":
    _dump(Path(sys.argv[1]), sys.argv[2:])
