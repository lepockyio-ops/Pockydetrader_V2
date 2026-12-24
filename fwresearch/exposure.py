"""同等持仓暴露的对照（v2.92，用户决定 2026-12-24）：策略赚的钱，有多少只是因为“一直拿着多单（或空单）”。

对照组：每个交易对始终持有策略的**平均净暴露**（按时间平均的带方向名义 ÷ 初始风险），不择时。
策略与对照按周配对相减，再对周差值做 Bootstrap：区间下限 > 0 才说明入场、离场的时机本身有贡献。
牛市里只靠做多赚钱的策略，对照也会赚一样多，差值分不出高下。

单位是 R（盈亏 ÷ 初始风险），与其他检验一致，不受复利影响。只报告，不参与上线判定；阈值是示例值。
思路参考 claude-trading-skills（MIT）的 exposure-matched control，代码自写，见 NOTICE.md。

近似：持仓期间数量按开仓名义不变；价格取数据文件里不晚于该时刻的最近一根 K 线的开盘价，与真实盈亏的差额
（手续费、资金费、分批离场、日内价差）记在平仓那一周，所以策略合计等于真实的 R 合计。
对照计资金费，不计手续费和滑点（它几乎不交易），对策略偏严。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

MIN_WEEKS = 20                   # 示例值：少于这么多周不计算
COLS = ("coin", "entry_time", "time", "R", "notional", "risk", "is_short")
BETTER, WORSE, UNCLEAR = "优于对照", "差于对照", "分不出高下"


def _utc(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def load_market(data_dir: str | Path, pairs: list[str]) -> tuple[dict[str, pd.Series], dict[str, pd.Series]]:
    """freqtrade 数据目录（…/<交易所>/futures）→ 各币的日线开盘价与资金费率。没有的币不出现在结果里。"""
    prices, funding = {}, {}
    for p in pairs:
        coin, base = p.split("/")[0], p.replace("/", "_").replace(":", "_")
        f = Path(data_dir) / f"{base}-1d-futures.feather"
        if f.exists():
            prices[coin] = _series(pd.read_feather(f), "open")
        fr = sorted(Path(data_dir).glob(f"{base}-*-funding_rate.feather"))
        if fr:
            raw = pd.read_feather(fr[0])
            funding[coin] = _series(raw, "funding_rate" if "funding_rate" in raw else "open")   # 新旧版列名不同
    return prices, funding


def _series(df: pd.DataFrame, col: str) -> pd.Series:
    s = pd.Series(df[col].to_numpy(float), index=pd.to_datetime(df["date"], utc=True)).dropna().sort_index()
    return s[~s.index.duplicated()]


def exposure_control(trades: pd.DataFrame, prices: dict[str, pd.Series], funding: dict[str, pd.Series] | None = None,
                     start=None, end=None, n_boot: int = 5000, confidence: float = 0.95, seed: int = 42) -> dict[str, Any]:
    missing = [c for c in COLS if c not in trades]
    if missing:
        return {"error": f"逐笔文件缺少列 {missing}"}
    df = trades.copy()
    if not len(df):
        return {"error": "没有交易"}
    for c in ("R", "notional", "risk"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    if not np.isfinite(df[["R", "notional", "risk"]].to_numpy(float)).all() or (df[["notional", "risk"]] <= 0).any().any():
        return {"error": "有交易的名义价值或初始风险未知"}
    df["entry_time"], df["time"] = (pd.to_datetime(df[c], utc=True) for c in ("entry_time", "time"))
    coins = sorted(df["coin"].unique())
    lack = [c for c in coins if c not in prices or prices[c].empty]
    if lack:
        return {"error": f"没有日线数据：{lack}"}
    lo = _utc(start) if start else df["entry_time"].min()
    hi = max(prices[c].index[-1] for c in coins)
    hi = max(min(hi, _utc(end)) if end else hi, df["time"].max())
    n = int((hi - lo) / pd.Timedelta("7D"))
    if n < MIN_WEEKS:
        return {"error": f"只有 {n} 周 < {MIN_WEEKS} 周"}
    edges = pd.DatetimeIndex([lo + pd.Timedelta("7D") * i for i in range(n)] + [hi])   # 末尾不足一周的并进最后一周
    late = [c for c in coins if df.loc[df["coin"] == c, "entry_time"].min() < prices[c].index[0]]
    if late:
        return {"error": f"日线数据晚于第一笔交易：{late}"}
    strat, ctrl, weights, no_funding = np.zeros(n), np.zeros(n), {}, []
    for c in coins:
        g, px = df[df["coin"] == c], prices[c]
        expo = np.where(g["is_short"].astype(bool), -1.0, 1.0) * g["notional"].to_numpy() / g["risk"].to_numpy()
        held = (g["time"] - g["entry_time"]).dt.total_seconds().to_numpy()
        listed = max(lo, px.index[0])                                        # 上市前没有对照仓位
        w = float((expo * held).sum() / (hi - listed).total_seconds())
        weights[c] = round(w, 4)
        at = px.asof(edges).to_numpy(float)
        begin = np.where(np.isnan(at[:-1]), px.iloc[0], at[:-1])             # 周中上市：从第一个价格算起
        ctrl += w * np.nan_to_num(at[1:] / begin - 1)
        fr = (funding or {}).get(c)
        if fr is None or fr.empty:
            no_funding.append(c)
        else:
            fr = fr[(fr.index > listed) & (fr.index <= hi)]
            k = np.clip(edges.searchsorted(fr.index, side="left") - 1, 0, n - 1)
            ctrl -= w * np.bincount(k, weights=fr.to_numpy(), minlength=n)
        for e, t0, t1, r in zip(expo, g["entry_time"], g["time"], g["R"]):
            a, b = (int(np.clip(edges.searchsorted(t, side="right") - 1, 0, n - 1)) for t in (t0, t1))
            marks = np.concatenate(([px.asof(t0)], at[a + 1:b + 1], [px.asof(t1)]))
            strat[a:b + 1] += e * np.diff(marks) / marks[0]
            strat[b] += r - e * (marks[-1] / marks[0] - 1)
    diff = strat - ctrl
    means = np.random.default_rng(seed).choice(diff, size=(n_boot, n), replace=True).mean(axis=1)
    q = (1 - confidence) / 2
    lower, upper = float(np.quantile(means, q)), float(np.quantile(means, 1 - q))
    return {"status": BETTER if lower > 0 else WORSE if upper < 0 else UNCLEAR, "weeks": n, "n_trades": int(len(df)),
            "strategy_R": round(float(strat.sum()), 2), "control_R": round(float(ctrl.sum()), 2),
            "diff_R_per_week": round(float(diff.mean()), 4), "ci_lower": round(lower, 4), "ci_upper": round(upper, 4),
            "confidence": confidence, "avg_exposure": weights, "no_funding": no_funding, "range": [str(lo), str(hi)]}


def report(trades: pd.DataFrame, data_dir: str, pairs: list[str], start=None, end=None, holdout_start=None) -> dict[str, Any]:
    """上线判定用：整段与样本外段各算一次（样本外按入场时间归属，和 holdout_check 相同）。任何问题都写成原因，不影响判定。"""
    if not data_dir:
        return {"error": "没有给行情数据目录（用 s03ft research verdict 会自动带上）"}
    try:
        prices, funding = load_market(data_dir, pairs)
        out = {"all": exposure_control(trades, prices, funding, start, end)}
        if holdout_start and "entry_time" in trades:
            ent = pd.to_datetime(trades["entry_time"], utc=True)
            out["holdout"] = exposure_control(trades[ent >= _utc(holdout_start)], prices, funding, holdout_start, end)
        return out
    except Exception as e:                                                # noqa: BLE001 只报告的一节，不能让判定命令失败
        return {"error": f"{type(e).__name__}: {str(e)[:200]}"}
