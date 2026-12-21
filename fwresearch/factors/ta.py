"""常见技术指标（v2.74）：按教科书 / pandas_ta 的定义重写，供 known.py 的 Hyper-Alpha-Arena 因子使用。

输入输出都是宽表（index 时间，columns 标的）。只用当前及以前的数据。
与 pandas_ta 的差异：EMA 从第一根有效值开始递推（pandas_ta 默认用前 n 根的 SMA 做起点），
所以开头若干根的值略有不同，之后收敛到一致；tests/test_v274_known.py 用 pandas_ta 做了对照。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from fwresearch.factors import ops as o


def _f(df):
    return df.astype(float)


def sma(df, n):
    return o.ts_mean(df, n)


def ema(df, n):
    return _f(df).ewm(span=n, adjust=False, min_periods=n).mean()


def rma(df, n):
    """Wilder 平滑（RSI / ATR / ADX 用）。"""
    return _f(df).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def wma(df, n):
    w = np.arange(1, n + 1, dtype=float)
    w /= w.sum()
    return o._apply_win(df, n, lambda a: a @ w)


def dema(df, n):
    e = ema(df, n)
    return 2 * e - ema(e, n)


def tema(df, n):
    e1 = ema(df, n)
    e2 = ema(e1, n)
    return 3 * (e1 - e2) + ema(e2, n)


def hma(df, n):
    half, root = int(n / 2), int(np.sqrt(n))
    return wma(2 * wma(df, half) - wma(df, n), root)


def kama(df, n, fast: int = 2, slow: int = 30):
    """Kaufman 自适应均线。"""
    d = _f(df)
    change = (d - d.shift(n)).abs()
    vol = d.diff().abs().rolling(n, min_periods=n).sum()
    er = o.safe_div(change, vol)
    fsc, ssc = 2.0 / (fast + 1), 2.0 / (slow + 1)
    sc = ((er * (fsc - ssc) + ssc) ** 2).to_numpy(float)
    x = d.to_numpy(float)
    out = np.full(x.shape, np.nan)
    for j in range(x.shape[1]):
        prev = np.nan
        for i in range(x.shape[0]):
            if np.isnan(x[i, j]):
                prev = np.nan
                continue
            if np.isnan(prev):
                prev = x[i, j] if not np.isnan(sc[i, j]) else np.nan
                out[i, j] = prev
                continue
            if np.isnan(sc[i, j]):
                out[i, j] = prev
                continue
            prev = prev + sc[i, j] * (x[i, j] - prev)
            out[i, j] = prev
    return pd.DataFrame(out, index=d.index, columns=d.columns)


def roc(df, n):
    """百分比变动率（×100，与 pandas_ta 一致）。"""
    return 100 * (_f(df) / o.ref(df, n) - 1)


def mom(df, n):
    return o.delta(df, n)


def rsi(df, n):
    d = o.delta(df, 1)
    up, dn = rma(d.clip(lower=0), n), rma((-d).clip(lower=0), n)
    return 100 * o.safe_div(up, up + dn)


def true_range(h, l, c):
    pc = o.ref(c, 1)
    a = np.fmax(np.fmax((h - l).to_numpy(float), (h - pc).abs().to_numpy(float)), (l - pc).abs().to_numpy(float))
    a[(pc.isna() | h.isna() | l.isna()).to_numpy()] = np.nan
    return pd.DataFrame(a, index=c.index, columns=c.columns)


def atr(h, l, c, n):
    return rma(true_range(h, l, c), n)


def natr(h, l, c, n):
    return 100 * atr(h, l, c, n) / _f(c)


def dmi(h, l, c, n):
    """返回 (ADX, +DI, -DI)。"""
    up, dn = o.delta(h, 1), -o.delta(l, 1)
    pdm = up.where((up > dn) & (up > 0), 0.0).where(up.notna() & dn.notna())
    mdm = dn.where((dn > up) & (dn > 0), 0.0).where(up.notna() & dn.notna())
    a = atr(h, l, c, n)
    pdi = 100 * o.safe_div(rma(pdm, n), a)
    mdi = 100 * o.safe_div(rma(mdm, n), a)
    dx = 100 * o.safe_div((pdi - mdi).abs(), pdi + mdi)
    return rma(dx, n), pdi, mdi


def aroon(h, l, n):
    """返回 (Aroon Up, Aroon Down)，窗口 n+1 根，“距最近一次最高 / 最低的根数”。"""
    since_hi = o._apply_win(h, n + 1, lambda w: np.argmax(w[..., ::-1], axis=-1).astype(float))
    since_lo = o._apply_win(l, n + 1, lambda w: np.argmin(w[..., ::-1], axis=-1).astype(float))
    return 100 * (1 - since_hi / n), 100 * (1 - since_lo / n)


def cci(h, l, c, n):
    tp = (h + l + c) / 3
    m = sma(tp, n)
    mad = o._apply_win(tp, n, lambda w: np.abs(w - w.mean(axis=-1, keepdims=True)).mean(axis=-1))
    return o.safe_div(tp - m, 0.015 * mad)


def willr(h, l, c, n):
    hh, ll = o.ts_max(h, n), o.ts_min(l, n)
    return 100 * (o.safe_div(c - ll, hh - ll) - 1)


def ppo(df, fast=12, slow=26):
    """pandas_ta 默认用 SMA。"""
    s = sma(df, slow)
    return 100 * o.safe_div(sma(df, fast) - s, s)


def trix(df, n):
    e3 = ema(ema(ema(df, n), n), n)
    return 100 * (e3 / o.ref(e3, 1) - 1)


def macd(df, fast=12, slow=26, signal=9):
    """返回 (MACD, signal, hist)。"""
    m = ema(df, fast) - ema(df, slow)
    s = ema(m, signal)
    return m, s, m - s


def stoch(h, l, c, k=14, d=3, smooth_k=3):
    """返回 (%K, %D)。"""
    hh, ll = o.ts_max(h, k), o.ts_min(l, k)
    raw = 100 * o.safe_div(c - ll, hh - ll)
    kk = sma(raw, smooth_k)
    return kk, sma(kk, d)


def bbands(df, n=20, std=2.0):
    """返回 (lower, mid, upper)；标准差用总体口径（ddof=0），与 pandas_ta 一致。"""
    mid = sma(df, n)
    sd = _f(df).rolling(n, min_periods=n).std(ddof=0)
    return mid - std * sd, mid, mid + std * sd


def _clv(h, l, c):
    rng = h - l
    return (((c - l) - (h - c)) / rng.where(rng != 0)).fillna(0.0).where(c.notna() & rng.notna())


def ad(h, l, c, v):
    """累积派发线（水平值，非平稳；截面比较受成交量量级影响）。"""
    return (_clv(h, l, c) * v).cumsum()


def cmf(h, l, c, v, n=20):
    return o.safe_div(o.ts_sum(_clv(h, l, c) * v, n), o.ts_sum(v, n))


def mfi(h, l, c, v, n=14):
    tp = (h + l + c) / 3
    mf = tp * v
    dtp = o.delta(tp, 1)
    pos = mf.where(dtp > 0, 0.0).where(dtp.notna())
    neg = mf.where(dtp < 0, 0.0).where(dtp.notna())
    ps, ns = o.ts_sum(pos, n), o.ts_sum(neg, n)
    return 100 * o.safe_div(ps, ps + ns)


def obv(c, v):
    """能量潮（水平值，非平稳）。"""
    return (np.sign(o.delta(c, 1)).fillna(1.0) * _f(v)).where(_f(c).notna()).cumsum()   # 第一根记 +volume，同 pandas_ta


def vwap_daily(h, l, c, v):
    """按 UTC 自然日锚定的 VWAP（pandas_ta 默认 anchor='D'）；日线上等于典型价 (H+L+C)/3。"""
    tp = (h + l + c) / 3
    day = c.index.floor("D") if isinstance(c.index, pd.DatetimeIndex) else np.zeros(len(c))
    num = (tp * v).groupby(day).cumsum()
    den = _f(v).groupby(day).cumsum()
    return o.safe_div(num, den)
