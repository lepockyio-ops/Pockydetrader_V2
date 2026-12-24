"""学术因子（v2.100），由 known.py 注册到已知因子库，id 为 academic_*。只用价格和成交量就能按论文思路计算的 7 个。

窗口按论文的美股交易日（252 日 ≈ 一年、21 日 ≈ 一个月）以 K 线根数计；加密货币全年交易，252 根日线约 8 个月。
Vibe-Trading 的学术库还做了截面标准化，截面 Rank IC 只看排序，这里省去。来源见 NOTICE.md。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from fwresearch.factors import ops as o

SKIPPED = {
    "mkt_rf": "市场因子是整个市场的收益，不能在标的之间排序（Vibe-Trading 用 21 日涨幅代替，与 strev 只差符号）",
    "smb": "需要市值",
    "hml": "需要账面市值比（财务数据）",
    "rmw": "需要营业利润（财务数据）",
    "cma": "需要总资产增长（财务数据）",
}


def _ret(p):
    return p["close"].astype(float).pct_change(fill_method=None)


def bab(p):
    r = _ret(p)
    mkt = pd.DataFrame({c: r.mean(axis=1) for c in r.columns})
    var = o.ts_std(mkt, 252) ** 2
    return -o.ts_cov(r, mkt, 252) / var.where(var > 0)


def _corr(w: np.ndarray, min_obs: int) -> np.ndarray:
    """一个窗口的相关矩阵；缺失的收益按 0 离差处理，有效根数不足的标的整行为 NaN。"""
    ok = np.isfinite(w)
    n = ok.sum(axis=0)
    x = np.where(ok, w, 0.0)
    x = np.where(ok, x - x.sum(axis=0) / np.maximum(n, 1), 0.0)
    s = np.sqrt((x * x).sum(axis=0))
    x = x / np.where((s > 0) & (n >= min_obs), s, np.nan)
    return x.T @ x


def corr_rewire(p, event: int = 20, calm: int = 120):
    r = _ret(p)
    a = r.to_numpy(float)
    out = np.full(a.shape, np.nan)
    for t in range(event + calm - 1, len(a)):
        use = np.isfinite(a[t])                                  # 只算当根有收益的标的，省时间
        if use.sum() < 3:
            continue
        w = a[t - event - calm + 1: t + 1, use]
        d = np.abs(_corr(w[calm:], int(np.ceil(0.9 * event))) - _corr(w[:calm], int(np.ceil(0.9 * calm))))
        np.fill_diagonal(d, np.nan)
        n = np.isfinite(d).sum(axis=1)
        out[t, use] = -np.nansum(d, axis=1) / np.where(n >= 2, n, np.nan)
    return pd.DataFrame(out, index=r.index, columns=r.columns)


def illiq(p):
    amt = p["close"].astype(float) * p["volume"].astype(float)
    return o.ts_mean(_ret(p).abs() / amt.where(amt > 0), 21)     # 不用 safe_div：成交额很大时比值本来就极小


def register(reg) -> None:
    """reg(name, theme, formula, fn, cols, notes)：由 known.py 传入。"""
    def c(p):
        return p["close"].astype(float)

    C = ("close",)
    reg("bab", "volatility", "-Cov(ret,mkt,252)/Var(mkt,252)", bab, C,
        "Frazzini & Pedersen (2014) 低贝塔；市场 = 载入的全部标的等权平均收益；原文相关和波动用不同窗口，这里统一 252 根")
    reg("carhart_mom", "momentum", "Ref(close,21)/Ref(close,252)-1", lambda p: o.ref(c(p), 21) / o.ref(c(p), 252) - 1, C,
        "Carhart (1997) 动量：过去 12 个月，跳过最近 1 个月")
    reg("corr_rewire", "volatility", "-Mean_j|Corr(ret_i,ret_j,最近 20)-Corr(ret_i,ret_j,此前 120)|", corr_rewire, C,
        "Vibe-Trading 的相关性重构因子，没有对应论文；对照标的 = 载入的全部标的")
    reg("high52w", "momentum", "close/Max(close,252)", lambda p: c(p) / o.ts_max(c(p), 252), C,
        "George & Hwang (2004) 52 周高点")
    reg("illiq", "liquidity", "Mean(|ret|/(close*volume),21)", illiq, ("close", "volume"), "Amihud (2002) 非流动性")
    reg("retskew", "statistical", "-Skew(ret,60)", lambda p: -o.ts_skew(_ret(p), 60), C, "Harvey & Siddique (2000) 收益偏度")
    reg("strev", "reversal", "-(close/Ref(close,21)-1)", lambda p: 1 - c(p) / o.ref(c(p), 21), C, "Jegadeesh (1990) 短期反转")
