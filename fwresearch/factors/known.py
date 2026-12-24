"""已知因子库（v2.74，“因子真值表”）：把公开的经典因子按原公式重写，用来

1. 判断新候选是不是已有因子“换皮”（见 redundancy.py：与已知因子的最大相关）；
2. 作为普通候选参加筛选（`lab factors --library alpha158,alpha101,haa,gtja191,academic`）。

五个来源（都只复用公式，不复制代码；见 NOTICE.md）：
- alpha158_*：Microsoft Qlib Alpha158 的 158 个特征（Apache-2.0 的公式），窗口 5/10/20/30/60，与 Qlib 默认一致。
- alpha101_*：Kakushadze (2015) "101 Formulaic Alphas" 中不需要行业中性化（IndNeutralize）和市值（cap）的 82 个。
  论文的小数窗口按论文约定向下取整；adv{d} 为过去 d 根的平均成交额（vwap×volume）。
- haa_*：Hyper-Alpha-Arena（Apache-2.0）的 86 个内置因子中只用 OHLCV（和资金费率）就能算的 82 个
  （22 个注册表因子 + 64 个表达式因子；CVD、持仓量变化、主动买入比、盘口深度 4 个需要逐笔或盘口数据，没有收录，见 SKIPPED）。
- gtja191_*（v2.100）：国泰君安 191 因子中的 185 个，见 gtja191.py。
- academic_*（v2.100）：只用价格和成交量的 7 个学术因子，见 academic.py。

vwap：panel 有 "vwap" 列就用它，否则用典型价 (H+L+C)/3 近似（加密 K 线没有逐笔 VWAP）。用到 vwap 的因子在 notes 里注明（gtja191 见模块说明）。
原式里为防除零加的常数（如 +0.0001、+1e-12）照抄；分母为 0 时本框架统一给 NaN（ops.safe_div），不给 inf。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from fwresearch.factors import academic, gtja191
from fwresearch.factors import ops as o
from fwresearch.factors import ta
from fwresearch.factors.zoo import Factor, Panel

SOURCES = {
    "alpha158": "Microsoft Qlib Alpha158（Apache-2.0，公式重写）",
    "alpha101": "Kakushadze (2015) 101 Formulaic Alphas（公式重写）",
    "haa": "Hyper-Alpha-Arena 内置因子（Apache-2.0，公式重写；原实现基于 pandas_ta）",
    "gtja191": "国泰君安 (2017)《基于短周期价量特征的多因子选股体系》191 因子（公式重写）",
    "academic": "学术因子：低贝塔、动量、52 周高点、非流动性等（公式重写）",
}
SKIPPED = {
    "haa_cvd_ratio": "需要逐笔主动买卖量（CVD），K 线数据没有",
    "haa_oi_change_pct": "需要持仓量历史",
    "haa_taker_buy_ratio": "需要主动买入成交量",
    "haa_depth_ratio": "需要盘口深度快照",
    **{f"alpha101_{i:03d}": "需要行业中性化（IndNeutralize）或市值（cap）"
       for i in (48, 56, 58, 59, 63, 67, 69, 70, 76, 79, 80, 82, 87, 89, 90, 91, 93, 97, 100)},
    **{f"gtja191_{i:03d}": why for i, why in gtja191.SKIPPED.items()},
    **{f"academic_{k}": why for k, why in academic.SKIPPED.items()},
}
VWAP_NOTE = "vwap 缺省时用 (H+L+C)/3 近似"

KNOWN: dict[str, Factor] = {}


def _reg(lib: str, name: str, theme: str, formula: str, fn, cols=("open", "high", "low", "close", "volume"),
         notes: str = "") -> None:
    fid = f"{lib}_{name}".lower()
    if fid in KNOWN:
        raise ValueError(f"重复的因子 id：{fid}")
    KNOWN[fid] = Factor(fid, theme, formula, fn, tuple(cols), source=lib, notes=notes)


# ------------------------------------------------------------------ 公共小工具
def _ohlcv(p: Panel):
    return (p["open"].astype(float), p["high"].astype(float), p["low"].astype(float), p["close"].astype(float),
            p["volume"].astype(float))


def vwap(p: Panel) -> pd.DataFrame:
    if "vwap" in p:
        return p["vwap"].astype(float)
    return (p["high"] + p["low"] + p["close"]).astype(float) / 3


def returns(p: Panel) -> pd.DataFrame:
    return p["close"].astype(float).pct_change(fill_method=None)


def adv(p: Panel, d: int) -> pd.DataFrame:
    return o.ts_mean(vwap(p) * p["volume"].astype(float), d)


def _nan_any(*xs):
    m = None
    for x in xs:
        if isinstance(x, pd.DataFrame):
            m = x.isna() if m is None else (m | x.isna())
    return m


def lt(a, b):
    """a < b，结果 1.0 / 0.0；任一边 NaN 时为 NaN（不能把 NaN 比较当成 False）。"""
    out = (a < b).astype(float)
    m = _nan_any(a, b)
    return out.mask(m) if m is not None else out


def gt(a, b):
    return lt(b, a)


def where(cond, a, b):
    """cond 为 1.0 / 0.0 / NaN；NaN 传播。"""
    ref = cond if isinstance(cond, pd.DataFrame) else (a if isinstance(a, pd.DataFrame) else b)
    av = a if isinstance(a, pd.DataFrame) else pd.DataFrame(a, index=ref.index, columns=ref.columns)
    bv = b if isinstance(b, pd.DataFrame) else pd.DataFrame(b, index=ref.index, columns=ref.columns)
    return av.where(cond == 1, bv).mask(cond.isna())


def scale(df):
    """截面缩放：每个时刻 sum(|x|) = 1。"""
    s = df.abs().sum(axis=1, min_count=1)
    return df.div(s.where(s > 0), axis=0)


def emax(a, b):
    return a.where(a >= b, b).mask(a.isna() | b.isna())


def emin(a, b):
    return a.where(a <= b, b).mask(a.isna() | b.isna())


def spow(a, b):
    """SignedPower(a, b)，b 可以是表。"""
    with np.errstate(all="ignore"):
        return np.sign(a) * a.abs() ** b


R, TR, CORR, COV, DL = o.rank, o.ts_rank, o.ts_corr, o.ts_cov, o.decay_linear
SUM, MEAN, STD, TMAX, TMIN, D, REF = o.ts_sum, o.ts_mean, o.ts_std, o.ts_max, o.ts_min, o.delta, o.ref
EPS = 1e-12


def _div(a, b):
    return o.safe_div(a, b)


# ------------------------------------------------------------------ Alpha158
def _alpha158() -> None:
    L = "alpha158"
    oc = ("open", "high", "low", "close")
    kb = {
        "kmid": ("(close-open)/open", lambda p: (p["close"] - p["open"]) / p["open"]),
        "klen": ("(high-low)/open", lambda p: (p["high"] - p["low"]) / p["open"]),
        "kmid2": ("(close-open)/(high-low+1e-12)", lambda p: _div(p["close"] - p["open"], p["high"] - p["low"] + EPS)),
        "kup": ("(high-Greater(open,close))/open", lambda p: (p["high"] - emax(p["open"], p["close"])) / p["open"]),
        "kup2": ("(high-Greater(open,close))/(high-low+1e-12)",
                 lambda p: _div(p["high"] - emax(p["open"], p["close"]), p["high"] - p["low"] + EPS)),
        "klow": ("(Less(open,close)-low)/open", lambda p: (emin(p["open"], p["close"]) - p["low"]) / p["open"]),
        "klow2": ("(Less(open,close)-low)/(high-low+1e-12)",
                  lambda p: _div(emin(p["open"], p["close"]) - p["low"], p["high"] - p["low"] + EPS)),
        "ksft": ("(2*close-high-low)/open", lambda p: (2 * p["close"] - p["high"] - p["low"]) / p["open"]),
        "ksft2": ("(2*close-high-low)/(high-low+1e-12)",
                  lambda p: _div(2 * p["close"] - p["high"] - p["low"], p["high"] - p["low"] + EPS)),
    }
    for k, (fm, fn) in kb.items():
        _reg(L, k, "candle", fm, fn, oc)
    for k in ("open", "high", "low"):
        _reg(L, f"{k}0", "price", f"{k}/close", lambda p, k=k: p[k] / p["close"], (k, "close"))
    _reg(L, "vwap0", "price", "vwap/close", lambda p: vwap(p) / p["close"], ("high", "low", "close"), VWAP_NOTE)

    c = lambda p: p["close"].astype(float)  # noqa: E731
    v = lambda p: p["volume"].astype(float)  # noqa: E731
    dc = lambda p: D(c(p), 1)  # noqa: E731
    dv = lambda p: D(v(p), 1)  # noqa: E731
    C, CV, HLC = ("close",), ("close", "volume"), ("high", "low", "close")

    def cnt(x, n):  # Mean(cond, n)，cond 在 NaN 处保持 NaN
        return MEAN(x, n)

    for n in (5, 10, 20, 30, 60):
        r = [
            ("roc", "momentum", f"Ref(close,{n})/close", lambda p, n=n: REF(c(p), n) / c(p), C),
            ("ma", "trend", f"Mean(close,{n})/close", lambda p, n=n: MEAN(c(p), n) / c(p), C),
            ("std", "volatility", f"Std(close,{n})/close", lambda p, n=n: STD(c(p), n) / c(p), C),
            ("beta", "momentum", f"Slope(close,{n})/close", lambda p, n=n: o.ts_slope(c(p), n) / c(p), C),
            ("rsqr", "trend", f"Rsquare(close,{n})", lambda p, n=n: o.ts_rsquare(c(p), n), C),
            ("resi", "trend", f"Resi(close,{n})/close", lambda p, n=n: o.ts_resi(c(p), n) / c(p), C),
            ("max", "range", f"Max(high,{n})/close", lambda p, n=n: TMAX(p["high"], n) / c(p), ("high", "close")),
            ("min", "range", f"Min(low,{n})/close", lambda p, n=n: TMIN(p["low"], n) / c(p), ("low", "close")),
            ("qtlu", "range", f"Quantile(close,{n},0.8)/close", lambda p, n=n: o.ts_quantile(c(p), n, 0.8) / c(p), C),
            ("qtld", "range", f"Quantile(close,{n},0.2)/close", lambda p, n=n: o.ts_quantile(c(p), n, 0.2) / c(p), C),
            ("rank", "range", f"Rank(close,{n})", lambda p, n=n: TR(c(p), n), C),
            ("rsv", "range", f"(close-Min(low,{n}))/(Max(high,{n})-Min(low,{n})+1e-12)",
             lambda p, n=n: _div(c(p) - TMIN(p["low"], n), TMAX(p["high"], n) - TMIN(p["low"], n) + EPS), HLC),
            ("imax", "timing", f"IdxMax(high,{n})/{n}", lambda p, n=n: o.ts_argmax(p["high"], n) / n, ("high",)),
            ("imin", "timing", f"IdxMin(low,{n})/{n}", lambda p, n=n: o.ts_argmin(p["low"], n) / n, ("low",)),
            ("imxd", "timing", f"(IdxMax(high,{n})-IdxMin(low,{n}))/{n}",
             lambda p, n=n: (o.ts_argmax(p["high"], n) - o.ts_argmin(p["low"], n)) / n, ("high", "low")),
            ("corr", "volume", f"Corr(close,Log(volume+1),{n})",
             lambda p, n=n: CORR(c(p), np.log1p(v(p)), n), CV),
            ("cord", "volume", f"Corr(close/Ref(close,1),Log(volume/Ref(volume,1)+1),{n})",
             lambda p, n=n: CORR(c(p) / REF(c(p), 1), np.log(_div(v(p), REF(v(p), 1)) + 1), n), CV),
            ("cntp", "momentum", f"Mean(close>Ref(close,1),{n})", lambda p, n=n: cnt(gt(dc(p), 0), n), C),
            ("cntn", "momentum", f"Mean(close<Ref(close,1),{n})", lambda p, n=n: cnt(lt(dc(p), 0), n), C),
            ("cntd", "momentum", f"Mean(close>Ref(close,1),{n})-Mean(close<Ref(close,1),{n})",
             lambda p, n=n: cnt(gt(dc(p), 0), n) - cnt(lt(dc(p), 0), n), C),
            ("sump", "momentum", f"Sum(Greater(Δclose,0),{n})/(Sum(Abs(Δclose),{n})+1e-12)",
             lambda p, n=n: _div(SUM(dc(p).clip(lower=0), n), SUM(dc(p).abs(), n) + EPS), C),
            ("sumn", "momentum", f"Sum(Greater(-Δclose,0),{n})/(Sum(Abs(Δclose),{n})+1e-12)",
             lambda p, n=n: _div(SUM((-dc(p)).clip(lower=0), n), SUM(dc(p).abs(), n) + EPS), C),
            ("sumd", "momentum", f"(Sum(Greater(Δclose,0),{n})-Sum(Greater(-Δclose,0),{n}))/(Sum(Abs(Δclose),{n})+1e-12)",
             lambda p, n=n: _div(SUM(dc(p).clip(lower=0), n) - SUM((-dc(p)).clip(lower=0), n), SUM(dc(p).abs(), n) + EPS), C),
            ("vma", "volume", f"Mean(volume,{n})/(volume+1e-12)", lambda p, n=n: _div(MEAN(v(p), n), v(p) + EPS), ("volume",)),
            ("vstd", "volume", f"Std(volume,{n})/(volume+1e-12)", lambda p, n=n: _div(STD(v(p), n), v(p) + EPS), ("volume",)),
            ("wvma", "volume", f"Std(Abs(close/Ref(close,1)-1)*volume,{n})/(Mean(Abs(close/Ref(close,1)-1)*volume,{n})+1e-12)",
             lambda p, n=n: _div(STD((c(p) / REF(c(p), 1) - 1).abs() * v(p), n),
                                 MEAN((c(p) / REF(c(p), 1) - 1).abs() * v(p), n) + EPS), CV),
            ("vsump", "volume", f"Sum(Greater(Δvolume,0),{n})/(Sum(Abs(Δvolume),{n})+1e-12)",
             lambda p, n=n: _div(SUM(dv(p).clip(lower=0), n), SUM(dv(p).abs(), n) + EPS), ("volume",)),
            ("vsumn", "volume", f"Sum(Greater(-Δvolume,0),{n})/(Sum(Abs(Δvolume),{n})+1e-12)",
             lambda p, n=n: _div(SUM((-dv(p)).clip(lower=0), n), SUM(dv(p).abs(), n) + EPS), ("volume",)),
            ("vsumd", "volume", f"(Sum(Greater(Δvolume,0),{n})-Sum(Greater(-Δvolume,0),{n}))/(Sum(Abs(Δvolume),{n})+1e-12)",
             lambda p, n=n: _div(SUM(dv(p).clip(lower=0), n) - SUM((-dv(p)).clip(lower=0), n), SUM(dv(p).abs(), n) + EPS),
             ("volume",)),
        ]
        for k, th, fm, fn, cols in r:
            _reg(L, f"{k}{n}", th, fm, fn, cols)


# ------------------------------------------------------------------ Alpha101
def _alpha101() -> None:
    L = "alpha101"
    A: dict[int, tuple[str, str, object]] = {}

    def a(i, theme, formula, uses_vwap=False):
        def deco(fn):
            A[i] = (theme, formula, fn, uses_vwap)
            return fn
        return deco

    @a(1, "reversal", "rank(Ts_ArgMax(SignedPower((returns<0)?stddev(returns,20):close,2),5))-0.5")
    def _(p):
        r = returns(p)
        x = where(lt(r, 0), STD(r, 20), p["close"].astype(float))
        return R(o.ts_argmax(spow(x, 2.0), 5)) - 0.5

    @a(2, "volume", "-1*correlation(rank(delta(log(volume),2)),rank((close-open)/open),6)")
    def _(p):
        o_, h, l, c, v = _ohlcv(p)
        return -CORR(R(D(np.log(v.where(v > 0)), 2)), R((c - o_) / o_), 6)

    @a(3, "volume", "-1*correlation(rank(open),rank(volume),10)")
    def _(p):
        return -CORR(R(p["open"]), R(p["volume"]), 10)

    @a(4, "reversal", "-1*Ts_Rank(rank(low),9)")
    def _(p):
        return -TR(R(p["low"]), 9)

    @a(5, "vwap", "rank(open-sum(vwap,10)/10)*(-1*abs(rank(close-vwap)))", True)
    def _(p):
        w = vwap(p)
        return R(p["open"] - SUM(w, 10) / 10) * (-(R(p["close"] - w).abs()))

    @a(6, "volume", "-1*correlation(open,volume,10)")
    def _(p):
        return -CORR(p["open"], p["volume"], 10)

    @a(7, "momentum", "(adv20<volume)?(-1*ts_rank(abs(delta(close,7)),60))*sign(delta(close,7)):-1", True)
    def _(p):
        d7 = D(p["close"], 7)
        return where(lt(adv(p, 20), p["volume"] * vwap(p)), -TR(d7.abs(), 60) * np.sign(d7), -1.0)

    @a(8, "momentum", "-1*rank(sum(open,5)*sum(returns,5)-delay(sum(open,5)*sum(returns,5),10))")
    def _(p):
        x = SUM(p["open"], 5) * SUM(returns(p), 5)
        return -R(x - REF(x, 10))

    @a(9, "reversal", "(0<ts_min(Δclose,5))?Δclose:((ts_max(Δclose,5)<0)?Δclose:-Δclose)")
    def _(p):
        d = D(p["close"], 1)
        return where(gt(TMIN(d, 5), 0), d, where(lt(TMAX(d, 5), 0), d, -d))

    @a(10, "reversal", "rank((0<ts_min(Δclose,4))?Δclose:((ts_max(Δclose,4)<0)?Δclose:-Δclose))")
    def _(p):
        d = D(p["close"], 1)
        return R(where(gt(TMIN(d, 4), 0), d, where(lt(TMAX(d, 4), 0), d, -d)))

    @a(11, "vwap", "(rank(ts_max(vwap-close,3))+rank(ts_min(vwap-close,3)))*rank(delta(volume,3))", True)
    def _(p):
        x = vwap(p) - p["close"]
        return (R(TMAX(x, 3)) + R(TMIN(x, 3))) * R(D(p["volume"], 3))

    @a(12, "reversal", "sign(delta(volume,1))*(-1*delta(close,1))")
    def _(p):
        return np.sign(D(p["volume"], 1)) * (-D(p["close"], 1))

    @a(13, "volume", "-1*rank(covariance(rank(close),rank(volume),5))")
    def _(p):
        return -R(COV(R(p["close"]), R(p["volume"]), 5))

    @a(14, "volume", "(-1*rank(delta(returns,3)))*correlation(open,volume,10)")
    def _(p):
        return -R(D(returns(p), 3)) * CORR(p["open"], p["volume"], 10)

    @a(15, "volume", "-1*sum(rank(correlation(rank(high),rank(volume),3)),3)")
    def _(p):
        return -SUM(R(CORR(R(p["high"]), R(p["volume"]), 3)), 3)

    @a(16, "volume", "-1*rank(covariance(rank(high),rank(volume),5))")
    def _(p):
        return -R(COV(R(p["high"]), R(p["volume"]), 5))

    @a(17, "reversal", "((-1*rank(ts_rank(close,10)))*rank(delta(delta(close,1),1)))*rank(ts_rank(volume/adv20,5))", True)
    def _(p):
        c = p["close"]
        return -R(TR(c, 10)) * R(D(D(c, 1), 1)) * R(TR(_div(p["volume"] * vwap(p), adv(p, 20)), 5))

    @a(18, "reversal", "-1*rank(stddev(abs(close-open),5)+(close-open)+correlation(close,open,10))")
    def _(p):
        co = p["close"] - p["open"]
        return -R(STD(co.abs(), 5) + co + CORR(p["close"], p["open"], 10))

    @a(19, "momentum", "(-1*sign((close-delay(close,7))+delta(close,7)))*(1+rank(1+sum(returns,250)))")
    def _(p):
        c = p["close"]
        return -np.sign((c - REF(c, 7)) + D(c, 7)) * (1 + R(1 + SUM(returns(p), 250)))

    @a(20, "gap", "(-1*rank(open-delay(high,1)))*rank(open-delay(close,1))*rank(open-delay(low,1))")
    def _(p):
        op = p["open"]
        return -R(op - REF(p["high"], 1)) * R(op - REF(p["close"], 1)) * R(op - REF(p["low"], 1))

    @a(21, "trend", "((sum(close,8)/8+stddev(close,8))<sum(close,2)/2)?-1:((sum(close,2)/2<(sum(close,8)/8-stddev(close,8)))?1:"
               "((1<=volume/adv20)?1:-1))", True)
    def _(p):
        c = p["close"]
        m8, m2, s8 = MEAN(c, 8), MEAN(c, 2), STD(c, 8)
        vr = _div(p["volume"] * vwap(p), adv(p, 20))
        inner = where(1 - lt(vr, 1), 1.0, -1.0)
        return where(lt(m8 + s8, m2), -1.0, where(lt(m2, m8 - s8), 1.0, inner))

    @a(22, "volume", "-1*(delta(correlation(high,volume,5),5)*rank(stddev(close,20)))")
    def _(p):
        return -(D(CORR(p["high"], p["volume"], 5), 5) * R(STD(p["close"], 20)))

    @a(23, "reversal", "(sum(high,20)/20<high)?(-1*delta(high,2)):0")
    def _(p):
        h = p["high"]
        return where(lt(MEAN(h, 20), h), -D(h, 2), 0.0)

    @a(24, "reversal", "(delta(sum(close,100)/100,100)/delay(close,100)<=0.05)?(-1*(close-ts_min(close,100))):(-1*delta(close,3))")
    def _(p):
        c = p["close"]
        cond = 1 - gt(_div(D(MEAN(c, 100), 100), REF(c, 100)), 0.05)
        return where(cond, -(c - TMIN(c, 100)), -D(c, 3))

    @a(25, "vwap", "rank(((-1*returns)*adv20)*vwap*(high-close))", True)
    def _(p):
        return R(-returns(p) * adv(p, 20) * vwap(p) * (p["high"] - p["close"]))

    @a(26, "volume", "-1*ts_max(correlation(ts_rank(volume,5),ts_rank(high,5),5),3)")
    def _(p):
        return -TMAX(CORR(TR(p["volume"], 5), TR(p["high"], 5), 5), 3)

    @a(27, "vwap", "(0.5<rank(sum(correlation(rank(volume),rank(vwap),6),2)/2))?-1:1", True)
    def _(p):
        x = R(SUM(CORR(R(p["volume"]), R(vwap(p)), 6), 2) / 2)
        return where(lt(0.5 + 0 * x, x), -1.0, 1.0)

    @a(28, "volume", "scale(correlation(adv20,low,5)+(high+low)/2-close)", True)
    def _(p):
        return scale(CORR(adv(p, 20), p["low"], 5) + (p["high"] + p["low"]) / 2 - p["close"])

    @a(29, "reversal", "min(product(rank(rank(scale(log(sum(ts_min(rank(rank(-1*rank(delta(close-1,5)))),2),1))))),1),5)"
               "+ts_rank(delay(-1*returns,6),5)")
    def _(p):
        x = o.ts_min(R(R(-R(D(p["close"] - 1, 5)))), 2)
        x = R(R(scale(np.log(x))))
        return TMIN(x, 5) + TR(REF(-returns(p), 6), 5)

    @a(30, "volume", "((1-rank(sign(Δc)+sign(delay(Δc,1))+sign(delay(Δc,2))))*sum(volume,5))/sum(volume,20)")
    def _(p):
        d = D(p["close"], 1)
        return (1 - R(np.sign(d) + np.sign(REF(d, 1)) + np.sign(REF(d, 2)))) * _div(SUM(p["volume"], 5), SUM(p["volume"], 20))

    @a(31, "reversal", "rank(rank(rank(decay_linear(-1*rank(rank(delta(close,10))),10))))+rank(-1*delta(close,3))"
               "+sign(scale(correlation(adv20,low,12)))", True)
    def _(p):
        c = p["close"]
        return R(R(R(DL(-R(R(D(c, 10))), 10)))) + R(-D(c, 3)) + np.sign(scale(CORR(adv(p, 20), p["low"], 12)))

    @a(32, "vwap", "scale(sum(close,7)/7-close)+20*scale(correlation(vwap,delay(close,5),230))", True)
    def _(p):
        c = p["close"]
        return scale(MEAN(c, 7) - c) + 20 * scale(CORR(vwap(p), REF(c, 5), 230))

    @a(33, "candle", "rank(-1*(1-open/close))")
    def _(p):
        return R(-(1 - p["open"] / p["close"]))

    @a(34, "volatility", "rank((1-rank(stddev(returns,2)/stddev(returns,5)))+(1-rank(delta(close,1))))")
    def _(p):
        r = returns(p)
        return R((1 - R(_div(STD(r, 2), STD(r, 5)))) + (1 - R(D(p["close"], 1))))

    @a(35, "volume", "Ts_Rank(volume,32)*(1-Ts_Rank(close+high-low,16))*(1-Ts_Rank(returns,32))")
    def _(p):
        return TR(p["volume"], 32) * (1 - TR(p["close"] + p["high"] - p["low"], 16)) * (1 - TR(returns(p), 32))

    @a(36, "mixed", "2.21*rank(correlation(close-open,delay(volume,1),15))+0.7*rank(open-close)+0.73*rank(Ts_Rank(delay(-1*returns,6),5))"
               "+rank(abs(correlation(vwap,adv20,6)))+0.6*rank((sum(close,200)/200-open)*(close-open))", True)
    def _(p):
        op, c = p["open"], p["close"]
        return (2.21 * R(CORR(c - op, REF(p["volume"], 1), 15)) + 0.7 * R(op - c) + 0.73 * R(TR(REF(-returns(p), 6), 5))
                + R(CORR(vwap(p), adv(p, 20), 6).abs()) + 0.6 * R((MEAN(c, 200) - op) * (c - op)))

    @a(37, "candle", "rank(correlation(delay(open-close,1),close,200))+rank(open-close)")
    def _(p):
        oc = p["open"] - p["close"]
        return R(CORR(REF(oc, 1), p["close"], 200)) + R(oc)

    @a(38, "reversal", "(-1*rank(Ts_Rank(close,10)))*rank(close/open)")
    def _(p):
        return -R(TR(p["close"], 10)) * R(p["close"] / p["open"])

    @a(39, "momentum", "(-1*rank(delta(close,7)*(1-rank(decay_linear(volume/adv20,9)))))*(1+rank(sum(returns,250)))", True)
    def _(p):
        return (-R(D(p["close"], 7) * (1 - R(DL(_div(p["volume"] * vwap(p), adv(p, 20)), 9))))
                * (1 + R(SUM(returns(p), 250))))

    @a(40, "volume", "(-1*rank(stddev(high,10)))*correlation(high,volume,10)")
    def _(p):
        return -R(STD(p["high"], 10)) * CORR(p["high"], p["volume"], 10)

    @a(41, "vwap", "(high*low)^0.5-vwap", True)
    def _(p):
        return np.sqrt(p["high"] * p["low"]) - vwap(p)

    @a(42, "vwap", "rank(vwap-close)/rank(vwap+close)", True)
    def _(p):
        w = vwap(p)
        return _div(R(w - p["close"]), R(w + p["close"]))

    @a(43, "volume", "ts_rank(volume/adv20,20)*ts_rank(-1*delta(close,7),8)", True)
    def _(p):
        return TR(_div(p["volume"] * vwap(p), adv(p, 20)), 20) * TR(-D(p["close"], 7), 8)

    @a(44, "volume", "-1*correlation(high,rank(volume),5)")
    def _(p):
        return -CORR(p["high"], R(p["volume"]), 5)

    @a(45, "volume", "-1*(rank(sum(delay(close,5),20)/20)*correlation(close,volume,2))*rank(correlation(sum(close,5),sum(close,20),2))")
    def _(p):
        c = p["close"]
        return -(R(MEAN(REF(c, 5), 20)) * CORR(c, p["volume"], 2) * R(CORR(SUM(c, 5), SUM(c, 20), 2)))

    def _slope_diff(p):
        c = p["close"]
        return (REF(c, 20) - REF(c, 10)) / 10 - (REF(c, 10) - c) / 10

    @a(46, "reversal", "(0.25<inner)?-1:((inner<0)?1:(-1*(close-delay(close,1))))，inner=(delay(c,20)-delay(c,10))/10-(delay(c,10)-c)/10")
    def _(p):
        x = _slope_diff(p)
        return where(gt(x, 0.25), -1.0, where(lt(x, 0), 1.0, -D(p["close"], 1)))

    @a(47, "vwap", "((rank(1/close)*volume)/adv20)*((high*rank(high-close))/(sum(high,5)/5))-rank(vwap-delay(vwap,5))", True)
    def _(p):
        w, h, c = vwap(p), p["high"], p["close"]
        return (_div(R(1 / c) * p["volume"] * w, adv(p, 20)) * _div(h * R(h - c), MEAN(h, 5))) - R(w - REF(w, 5))

    @a(49, "reversal", "(inner<-0.1)?1:(-1*(close-delay(close,1)))")
    def _(p):
        return where(lt(_slope_diff(p), -0.1), 1.0, -D(p["close"], 1))

    @a(50, "vwap", "-1*ts_max(rank(correlation(rank(volume),rank(vwap),5)),5)", True)
    def _(p):
        return -TMAX(R(CORR(R(p["volume"]), R(vwap(p)), 5)), 5)

    @a(51, "reversal", "(inner<-0.05)?1:(-1*(close-delay(close,1)))")
    def _(p):
        return where(lt(_slope_diff(p), -0.05), 1.0, -D(p["close"], 1))

    @a(52, "momentum", "((-1*ts_min(low,5))+delay(ts_min(low,5),5))*rank((sum(returns,240)-sum(returns,20))/220)*ts_rank(volume,5)")
    def _(p):
        m = TMIN(p["low"], 5)
        r = returns(p)
        return (-m + REF(m, 5)) * R((SUM(r, 240) - SUM(r, 20)) / 220) * TR(p["volume"], 5)

    @a(53, "candle", "-1*delta(((close-low)-(high-close))/(close-low),9)")
    def _(p):
        o_, h, l, c, v = _ohlcv(p)
        return -D(_div((c - l) - (h - c), c - l), 9)

    @a(54, "candle", "(-1*((low-close)*(open^5)))/((low-high)*(close^5))")
    def _(p):
        o_, h, l, c, v = _ohlcv(p)
        return _div(-((l - c) * o_ ** 5), (l - h) * c ** 5)

    @a(55, "volume", "-1*correlation(rank((close-ts_min(low,12))/(ts_max(high,12)-ts_min(low,12))),rank(volume),6)")
    def _(p):
        lo = TMIN(p["low"], 12)
        return -CORR(R(_div(p["close"] - lo, TMAX(p["high"], 12) - lo)), R(p["volume"]), 6)

    @a(57, "vwap", "0-(1*((close-vwap)/decay_linear(rank(ts_argmax(close,30)),2)))", True)
    def _(p):
        return -_div(p["close"] - vwap(p), DL(R(o.ts_argmax(p["close"], 30)), 2))

    @a(60, "volume", "0-(1*((2*scale(rank((((close-low)-(high-close))/(high-low))*volume)))-scale(rank(ts_argmax(close,10)))))")
    def _(p):
        o_, h, l, c, v = _ohlcv(p)
        return -((2 * scale(R(_div((c - l) - (h - c), h - l) * v))) - scale(R(o.ts_argmax(c, 10))))

    @a(61, "vwap", "rank(vwap-ts_min(vwap,16))<rank(correlation(vwap,adv180,17))", True)
    def _(p):
        w = vwap(p)
        return lt(R(w - TMIN(w, 16)), R(CORR(w, adv(p, 180), 17)))

    @a(62, "vwap", "(rank(correlation(vwap,sum(adv20,22),9))<rank((rank(open)+rank(open))<(rank((high+low)/2)+rank(high))))*-1", True)
    def _(p):
        op = p["open"]
        inner = lt(R(op) + R(op), R((p["high"] + p["low"]) / 2) + R(p["high"]))
        return -lt(R(CORR(vwap(p), SUM(adv(p, 20), 22), 9)), R(inner))

    @a(64, "vwap", "(rank(correlation(sum(open*0.178404+low*(1-0.178404),12),sum(adv120,12),16))"
               "<rank(delta((high+low)/2*0.178404+vwap*(1-0.178404),3)))*-1", True)
    def _(p):
        w, k = vwap(p), 0.178404
        x = CORR(SUM(p["open"] * k + p["low"] * (1 - k), 12), SUM(adv(p, 120), 12), 16)
        return -lt(R(x), R(D((p["high"] + p["low"]) / 2 * k + w * (1 - k), 3)))

    @a(65, "vwap", "(rank(correlation(open*0.00817205+vwap*(1-0.00817205),sum(adv60,8),6))<rank(open-ts_min(open,13)))*-1", True)
    def _(p):
        k, op = 0.00817205, p["open"]
        return -lt(R(CORR(op * k + vwap(p) * (1 - k), SUM(adv(p, 60), 8), 6)), R(op - TMIN(op, 13)))

    @a(66, "vwap", "(rank(decay_linear(delta(vwap,3),7))+Ts_Rank(decay_linear((low*0.96633+low*(1-0.96633)-vwap)/(open-(high+low)/2),11),6))*-1",
       True)
    def _(p):
        w = vwap(p)
        x = _div(p["low"] - w, p["open"] - (p["high"] + p["low"]) / 2)
        return -(R(DL(D(w, 3), 7)) + TR(DL(x, 11), 6))

    @a(68, "volume", "(Ts_Rank(correlation(rank(high),rank(adv15),8),13)<rank(delta(close*0.518371+low*(1-0.518371),1)))*-1", True)
    def _(p):
        k = 0.518371
        return -lt(TR(CORR(R(p["high"]), R(adv(p, 15)), 8), 13), R(D(p["close"] * k + p["low"] * (1 - k), 1)))

    @a(71, "vwap", "max(Ts_Rank(decay_linear(correlation(Ts_Rank(close,3),Ts_Rank(adv180,12),18),4),15),"
               "Ts_Rank(decay_linear(rank((low+open)-(vwap+vwap))^2,16),4))", True)
    def _(p):
        a_ = TR(DL(CORR(TR(p["close"], 3), TR(adv(p, 180), 12), 18), 4), 15)
        b_ = TR(DL(R((p["low"] + p["open"]) - 2 * vwap(p)) ** 2, 16), 4)
        return emax(a_, b_)

    @a(72, "vwap", "rank(decay_linear(correlation((high+low)/2,adv40,8),10))/rank(decay_linear(correlation(Ts_Rank(vwap,3),Ts_Rank(volume,18),6),2))",
       True)
    def _(p):
        num = R(DL(CORR((p["high"] + p["low"]) / 2, adv(p, 40), 8), 10))
        return _div(num, R(DL(CORR(TR(vwap(p), 3), TR(p["volume"], 18), 6), 2)))

    @a(73, "vwap", "max(rank(decay_linear(delta(vwap,4),2)),Ts_Rank(decay_linear((delta(open*0.147155+low*(1-0.147155),2)"
               "/(open*0.147155+low*(1-0.147155)))*-1,3),16))*-1", True)
    def _(p):
        k = 0.147155
        x = p["open"] * k + p["low"] * (1 - k)
        return -emax(R(DL(D(vwap(p), 4), 2)), TR(DL(-(D(x, 2) / x), 3), 16))

    @a(74, "vwap", "(rank(correlation(close,sum(adv30,37),15))<rank(correlation(rank(high*0.0261661+vwap*(1-0.0261661)),rank(volume),11)))*-1",
       True)
    def _(p):
        k = 0.0261661
        return -lt(R(CORR(p["close"], SUM(adv(p, 30), 37), 15)),
                   R(CORR(R(p["high"] * k + vwap(p) * (1 - k)), R(p["volume"]), 11)))

    @a(75, "vwap", "rank(correlation(vwap,volume,4))<rank(correlation(rank(low),rank(adv50),12))", True)
    def _(p):
        return lt(R(CORR(vwap(p), p["volume"], 4)), R(CORR(R(p["low"]), R(adv(p, 50)), 12)))

    @a(77, "vwap", "min(rank(decay_linear(((high+low)/2+high)-(vwap+high),20)),rank(decay_linear(correlation((high+low)/2,adv40,3),5)))",
       True)
    def _(p):
        mid = (p["high"] + p["low"]) / 2
        return emin(R(DL(mid - vwap(p), 20)), R(DL(CORR(mid, adv(p, 40), 3), 5)))

    @a(78, "vwap", "rank(correlation(sum(low*0.352233+vwap*(1-0.352233),19),sum(adv40,19),6))^rank(correlation(rank(vwap),rank(volume),5))",
       True)
    def _(p):
        k, w = 0.352233, vwap(p)
        return R(CORR(SUM(p["low"] * k + w * (1 - k), 19), SUM(adv(p, 40), 19), 6)) ** R(CORR(R(w), R(p["volume"]), 5))

    @a(81, "vwap", "(rank(Log(product(rank(rank(correlation(vwap,sum(adv10,49),8))^4),14)))<rank(correlation(rank(vwap),rank(volume),5)))*-1",
       True)
    def _(p):
        w = vwap(p)
        x = np.log(o.ts_prod(R(R(CORR(w, SUM(adv(p, 10), 49), 8)) ** 4), 14))
        return -lt(R(x), R(CORR(R(w), R(p["volume"]), 5)))

    @a(83, "vwap", "(rank(delay((high-low)/(sum(close,5)/5),2))*rank(rank(volume)))/(((high-low)/(sum(close,5)/5))/(vwap-close))", True)
    def _(p):
        x = (p["high"] - p["low"]) / MEAN(p["close"], 5)
        return _div(R(REF(x, 2)) * R(R(p["volume"])), _div(x, vwap(p) - p["close"]))

    @a(84, "vwap", "SignedPower(Ts_Rank(vwap-ts_max(vwap,15),20),delta(close,4))", True)
    def _(p):
        w = vwap(p)
        return spow(TR(w - TMAX(w, 15), 20), D(p["close"], 4))

    @a(85, "volume", "rank(correlation(high*0.876703+close*(1-0.876703),adv30,9))^rank(correlation(Ts_Rank((high+low)/2,3),Ts_Rank(volume,10),7))",
       True)
    def _(p):
        k = 0.876703
        return (R(CORR(p["high"] * k + p["close"] * (1 - k), adv(p, 30), 9))
                ** R(CORR(TR((p["high"] + p["low"]) / 2, 3), TR(p["volume"], 10), 7)))

    @a(86, "vwap", "(Ts_Rank(correlation(close,sum(adv20,14),6),20)<rank((open+close)-(vwap+open)))*-1", True)
    def _(p):
        return -lt(TR(CORR(p["close"], SUM(adv(p, 20), 14), 6), 20), R(p["close"] - vwap(p)))

    @a(88, "volume", "min(rank(decay_linear((rank(open)+rank(low))-(rank(high)+rank(close)),8)),"
               "Ts_Rank(decay_linear(correlation(Ts_Rank(close,8),Ts_Rank(adv60,20),8),6),2))", True)
    def _(p):
        x = (R(p["open"]) + R(p["low"])) - (R(p["high"]) + R(p["close"]))
        return emin(R(DL(x, 8)), TR(DL(CORR(TR(p["close"], 8), TR(adv(p, 60), 20), 8), 6), 2))

    @a(92, "volume", "min(Ts_Rank(decay_linear(((high+low)/2+close)<(low+open),14),18),Ts_Rank(decay_linear(correlation(rank(low),rank(adv30),7),6),6))",
       True)
    def _(p):
        x = lt((p["high"] + p["low"]) / 2 + p["close"], p["low"] + p["open"])
        return emin(TR(DL(x, 14), 18), TR(DL(CORR(R(p["low"]), R(adv(p, 30)), 7), 6), 6))

    @a(94, "vwap", "(rank(vwap-ts_min(vwap,11))^Ts_Rank(correlation(Ts_Rank(vwap,19),Ts_Rank(adv60,4),18),2))*-1", True)
    def _(p):
        w = vwap(p)
        return -(R(w - TMIN(w, 11)) ** TR(CORR(TR(w, 19), TR(adv(p, 60), 4), 18), 2))

    @a(95, "volume", "rank(open-ts_min(open,12))<Ts_Rank(rank(correlation(sum((high+low)/2,19),sum(adv40,19),12))^5,11)", True)
    def _(p):
        op = p["open"]
        x = R(CORR(SUM((p["high"] + p["low"]) / 2, 19), SUM(adv(p, 40), 19), 12)) ** 5
        return lt(R(op - TMIN(op, 12)), TR(x, 11))

    @a(96, "vwap", "max(Ts_Rank(decay_linear(correlation(rank(vwap),rank(volume),3),4),8),"
               "Ts_Rank(decay_linear(Ts_ArgMax(correlation(Ts_Rank(close,7),Ts_Rank(adv60,4),3),12),14),13))*-1", True)
    def _(p):
        def corr0(x, y, n):                       # 常数窗口的相关记 0，否则几乎全为 NaN
            return CORR(x, y, n).fillna(0.0).where(SUM(x + y, n).notna())

        a_ = TR(DL(corr0(R(vwap(p)), R(p["volume"]), 3), 4), 8)
        b_ = TR(DL(o.ts_argmax(corr0(TR(p["close"], 7), TR(adv(p, 60), 4), 3), 12), 14), 13)
        return -emax(a_, b_)

    @a(98, "vwap", "rank(decay_linear(correlation(vwap,sum(adv5,26),4),7))-rank(decay_linear(Ts_Rank(Ts_ArgMin(correlation(rank(open),rank(adv15),20),8),6),8))",
       True)
    def _(p):
        a_ = R(DL(CORR(vwap(p), SUM(adv(p, 5), 26), 4), 7))
        b_ = R(DL(TR(o.ts_argmin(CORR(R(p["open"]), R(adv(p, 15)), 20), 8), 6), 8))
        return a_ - b_

    @a(99, "volume", "(rank(correlation(sum((high+low)/2,19),sum(adv60,19),8))<rank(correlation(low,volume,6)))*-1", True)
    def _(p):
        x = CORR(SUM((p["high"] + p["low"]) / 2, 19), SUM(adv(p, 60), 19), 8)
        return -lt(R(x), R(CORR(p["low"], p["volume"], 6)))

    @a(101, "candle", "(close-open)/((high-low)+0.001)")
    def _(p):
        return (p["close"] - p["open"]) / ((p["high"] - p["low"]) + 0.001)

    for i, (theme, formula, fn, uv) in sorted(A.items()):
        notes = []
        if uv:
            notes.append(VWAP_NOTE + "；adv = 平均成交额（vwap×volume）")
        if i == 96:
            notes.append("两处 3 根相关遇到常数窗口记 0（与常见实现一致），否则几乎全为 NaN")
        if i == 101:
            notes.append("原式分母 +0.001 针对股票价格量级；对低价币影响大（zoo 的 a101_101 改成了 0.001×close）")
        _reg(L, f"{i:03d}", theme, formula, fn, notes="；".join(notes))


# ------------------------------------------------------------------ Hyper-Alpha-Arena
def _haa() -> None:
    L = "haa"
    HLC, HLCV = ("high", "low", "close"), ("high", "low", "close", "volume")
    OHLC = ("open", "high", "low", "close")
    C, CV, V = ("close",), ("close", "volume"), ("volume",)

    def c(p):
        return p["close"].astype(float)

    def hlc(p):
        return p["high"].astype(float), p["low"].astype(float), c(p)

    def hlcv(p):
        return (*hlc(p), p["volume"].astype(float))

    LEVEL = "原式为价格 / 成交量的水平值（非比率），跨标的比较会受量级影响"
    rows = [
        # ---- 注册表 22 个中的 18 个
        ("rsi14", "momentum", "RSI(close,14)", lambda p: ta.rsi(c(p), 14), C, ""),
        ("rsi7", "momentum", "RSI(close,7)", lambda p: ta.rsi(c(p), 7), C, ""),
        ("stoch_k", "momentum", "STOCH_K(high,low,close,14,3,3)", lambda p: ta.stoch(*hlc(p))[0], HLC, ""),
        ("stoch_d", "momentum", "STOCH_D(high,low,close,14,3,3)", lambda p: ta.stoch(*hlc(p))[1], HLC, ""),
        ("roc10", "momentum", "ROC(close,10)", lambda p: ta.roc(c(p), 10), C, ""),
        ("roc20", "momentum", "ROC(close,20)", lambda p: ta.roc(c(p), 20), C, ""),
        ("ema20", "trend", "(close-EMA(close,20))/close", lambda p: (c(p) - ta.ema(c(p), 20)) / c(p), C,
         "原实现“价格偏离度”的分母未公开，这里按 close"),
        ("ema50", "trend", "(close-EMA(close,50))/close", lambda p: (c(p) - ta.ema(c(p), 50)) / c(p), C,
         "原实现“价格偏离度”的分母未公开，这里按 close"),
        ("sma20", "trend", "(close-SMA(close,20))/close", lambda p: (c(p) - ta.sma(c(p), 20)) / c(p), C,
         "原实现“价格偏离度”的分母未公开，这里按 close"),
        ("macd_hist", "trend", "MACD_HIST(close,12,26,9)", lambda p: ta.macd(c(p))[2], C, LEVEL),
        ("macd_signal", "trend", "MACD_SIGNAL(close,12,26,9)", lambda p: ta.macd(c(p))[1], C, LEVEL),
        ("atr14", "volatility", "ATR(high,low,close,14)", lambda p: ta.atr(*hlc(p), 14), HLC, LEVEL),
        ("boll_width", "volatility", "(BB_UPPER-BB_LOWER)/BB_MID(close,20)",
         lambda p: (lambda b: _div(b[2] - b[0], b[1]))(ta.bbands(c(p), 20)), C, ""),
        ("boll_position", "volatility", "(close-BB_LOWER)/(BB_UPPER-BB_LOWER)",
         lambda p: (lambda b: _div(c(p) - b[0], b[2] - b[0]))(ta.bbands(c(p), 20)), C, ""),
        ("obv", "volume", "OBV(close,volume)", lambda p: ta.obv(c(p), p["volume"]), CV, LEVEL + "；累积值从数据第一根开始"),
        ("vwap_dev", "volume", "(close-VWAP_D)/close", lambda p: (c(p) - ta.vwap_daily(*hlcv(p))) / c(p), HLCV,
         "VWAP 按 UTC 日锚定；日线上等于典型价"),
        ("volume_sma_ratio", "volume", "volume/SMA(volume,20)", lambda p: _div(p["volume"], ta.sma(p["volume"], 20)), V, ""),
        ("funding_rate", "funding", "funding", lambda p: p["funding"].astype(float), ("funding",), ""),
        # ---- 表达式 64 个：趋势
        ("ema_cross_7_21", "trend", "EMA(close,7)/EMA(close,21)-1", lambda p: ta.ema(c(p), 7) / ta.ema(c(p), 21) - 1, C, ""),
        ("ema_cross_12_26", "trend", "EMA(close,12)/EMA(close,26)-1", lambda p: ta.ema(c(p), 12) / ta.ema(c(p), 26) - 1, C, ""),
        ("sma_cross_10_30", "trend", "SMA(close,10)/SMA(close,30)-1", lambda p: ta.sma(c(p), 10) / ta.sma(c(p), 30) - 1, C, ""),
        ("dema20_dev", "trend", "(close-DEMA(close,20))/close", lambda p: (c(p) - ta.dema(c(p), 20)) / c(p), C, ""),
        ("hma20_dev", "trend", "(close-HMA(close,20))/close", lambda p: (c(p) - ta.hma(c(p), 20)) / c(p), C, ""),
        ("kama20_dev", "trend", "(close-KAMA(close,20))/close", lambda p: (c(p) - ta.kama(c(p), 20)) / c(p), C, ""),
        ("adx14", "trend", "ADX(high,low,close,14)", lambda p: ta.dmi(*hlc(p), 14)[0], HLC, ""),
        ("di_spread", "trend", "PLUS_DI(14)-MINUS_DI(14)", lambda p: (lambda d: d[1] - d[2])(ta.dmi(*hlc(p), 14)), HLC, ""),
        ("aroon_osc", "trend", "AROON_UP(high,low,25)-AROON_DOWN(high,low,25)",
         lambda p: (lambda a_: a_[0] - a_[1])(ta.aroon(p["high"], p["low"], 25)), ("high", "low"), ""),
        ("trend_intensity", "trend", "ADX(14)*SIGN(PLUS_DI(14)-MINUS_DI(14))",
         lambda p: (lambda d: d[0] * np.sign(d[1] - d[2]))(ta.dmi(*hlc(p), 14)), HLC, ""),
        # 动量
        ("cci20", "momentum", "CCI(high,low,close,20)", lambda p: ta.cci(*hlc(p), 20), HLC, ""),
        ("willr14", "momentum", "WILLR(high,low,close,14)", lambda p: ta.willr(*hlc(p), 14), HLC, ""),
        ("ppo_12_26", "momentum", "PPO(close,12,26)", lambda p: ta.ppo(c(p), 12, 26), C, "pandas_ta 的 PPO 默认用 SMA"),
        ("trix15", "momentum", "TRIX(close,15)", lambda p: ta.trix(c(p), 15), C, ""),
        ("mom10_norm", "momentum", "MOM(close,10)/close", lambda p: ta.mom(c(p), 10) / c(p), C, ""),
        ("roc5", "momentum", "ROC(close,5)", lambda p: ta.roc(c(p), 5), C, ""),
        ("rsi21", "momentum", "RSI(close,21)", lambda p: ta.rsi(c(p), 21), C, ""),
        ("mom_accel", "momentum", "ROC(close,3)-ROC(close,10)", lambda p: ta.roc(c(p), 3) - ta.roc(c(p), 10), C, ""),
        ("rsi_change", "momentum", "RSI(close,14)-DELAY(RSI(close,14),5)", lambda p: D(ta.rsi(c(p), 14), 5), C, ""),
        # 波动
        ("natr14", "volatility", "NATR(high,low,close,14)", lambda p: ta.natr(*hlc(p), 14), HLC, ""),
        ("atr_ratio", "volatility", "ATR(5)/ATR(20)", lambda p: _div(ta.atr(*hlc(p), 5), ta.atr(*hlc(p), 20)), HLC, ""),
        ("realized_vol", "volatility", "STDDEV(LOG_RETURN(close,1),20)", lambda p: STD(np.log(c(p) / REF(c(p), 1)), 20), C, ""),
        ("tr_pct", "volatility", "TRUE_RANGE(high,low,close)/close", lambda p: ta.true_range(*hlc(p)) / c(p), HLC, ""),
        ("close_range", "range", "(close-low)/(high-low+0.0001)", lambda p: _div(c(p) - p["low"], p["high"] - p["low"] + 0.0001),
         HLC, "+0.0001 是原式的绝对常数，对低价币影响大"),
        ("vol_expansion", "volatility", "STDDEV(close,5)/STDDEV(close,20)", lambda p: _div(STD(c(p), 5), STD(c(p), 20)), C, ""),
        ("boll_squeeze", "volatility", "(BB_UPPER(close,20)-BB_LOWER(close,20))/BB_MID(close,20)",
         lambda p: (lambda b: _div(b[2] - b[0], b[1]))(ta.bbands(c(p), 20)), C, "与 boll_width 同一公式（原库重复）"),
        ("high_low_pct", "volatility", "(high-low)/close", lambda p: (p["high"] - p["low"]) / c(p), HLC, ""),
        # 成交量
        ("cmf20", "volume", "CMF(high,low,close,volume,20)", lambda p: ta.cmf(*hlcv(p), 20), HLCV, ""),
        ("mfi14", "volume", "MFI(high,low,close,volume,14)", lambda p: ta.mfi(*hlcv(p), 14), HLCV, ""),
        ("ad_line", "volume", "AD(high,low,close,volume)", lambda p: ta.ad(*hlcv(p)), HLCV, LEVEL + "；累积值从数据第一根开始"),
        ("vol_ratio_5_20", "volume", "SMA(volume,5)/SMA(volume,20)", lambda p: _div(ta.sma(p["volume"], 5), ta.sma(p["volume"], 20)), V, ""),
        ("price_vol_corr", "volume", "TS_CORR(close,volume,20)", lambda p: CORR(c(p), p["volume"], 20), CV, ""),
        ("vol_trend", "volume", "EMA(volume,7)/EMA(volume,21)-1", lambda p: _div(ta.ema(p["volume"], 7), ta.ema(p["volume"], 21)) - 1, V, ""),
        # 统计
        ("norm_price", "statistical", "NORMALIZE(close,20)", lambda p: _div(c(p) - MEAN(c(p), 20), STD(c(p), 20) + 1e-10), C, ""),
        ("return_skew", "statistical", "TS_SKEW(close,20)", lambda p: o.ts_skew(c(p), 20), C, "原式对价格（不是收益）求偏度"),
        ("return_kurt", "statistical", "TS_KURT(close,20)", lambda p: o.ts_kurt(c(p), 20), C, "原式对价格（不是收益）求峰度"),
        ("price_pos_20", "statistical", "(close-TS_MIN(low,20))/(TS_MAX(high,20)-TS_MIN(low,20)+0.0001)",
         lambda p: _div(c(p) - TMIN(p["low"], 20), TMAX(p["high"], 20) - TMIN(p["low"], 20) + 0.0001), HLC, ""),
        ("bars_from_high", "statistical", "TS_ARGMAX(high,20)（距最高点的根数，0 = 当前）",
         lambda p: 20 - o.ts_argmax(p["high"], 20), ("high",), ""),
        ("bars_from_low", "statistical", "TS_ARGMIN(low,20)（距最低点的根数，0 = 当前）",
         lambda p: 20 - o.ts_argmin(p["low"], 20), ("low",), ""),
        ("decay_mom", "statistical", "DECAYLINEAR(ROC(close,1),10)", lambda p: DL(ta.roc(c(p), 1), 10), C, ""),
        ("log_return_1", "statistical", "LOG_RETURN(close,1)", lambda p: np.log(c(p) / REF(c(p), 1)), C, ""),
        ("norm_volume", "statistical", "NORMALIZE(volume,20)",
         lambda p: _div(p["volume"] - MEAN(p["volume"], 20), STD(p["volume"], 20) + 1e-10), V, ""),
        ("momentum_decay", "statistical", "DECAYLINEAR(close,20)/SMA(close,20)-1", lambda p: DL(c(p), 20) / ta.sma(c(p), 20) - 1, C, ""),
        # 组合
        ("ichimoku_conv_dev", "composite", "(close-(TS_MAX(high,9)+TS_MIN(low,9))/2)/close",
         lambda p: (c(p) - (TMAX(p["high"], 9) + TMIN(p["low"], 9)) / 2) / c(p), HLC, ""),
        ("ichimoku_base_dev", "composite", "(close-(TS_MAX(high,26)+TS_MIN(low,26))/2)/close",
         lambda p: (c(p) - (TMAX(p["high"], 26) + TMIN(p["low"], 26)) / 2) / c(p), HLC, ""),
        ("ichimoku_span", "composite", "((TS_MAX(high,9)+TS_MIN(low,9))/2-(TS_MAX(high,26)+TS_MIN(low,26))/2)/close",
         lambda p: ((TMAX(p["high"], 9) + TMIN(p["low"], 9)) / 2 - (TMAX(p["high"], 26) + TMIN(p["low"], 26)) / 2) / c(p), HLC, ""),
        ("donchian_pos", "composite", "(close-TS_MIN(low,20))/(TS_MAX(high,20)-TS_MIN(low,20)+0.0001)",
         lambda p: _div(c(p) - TMIN(p["low"], 20), TMAX(p["high"], 20) - TMIN(p["low"], 20) + 0.0001), HLC,
         "与 price_pos_20 同一公式（原库重复）"),
        ("keltner_pos", "composite", "(close-EMA(close,20))/(ATR(high,low,close,14)*2+0.0001)",
         lambda p: _div(c(p) - ta.ema(c(p), 20), ta.atr(*hlc(p), 14) * 2 + 0.0001), HLC, ""),
        ("pivot_dist", "composite", "(close-(high+low+close)/3)/close", lambda p: (c(p) - (p["high"] + p["low"] + c(p)) / 3) / c(p), HLC, ""),
        ("ema200_dev", "composite", "(close-EMA(close,200))/close", lambda p: (c(p) - ta.ema(c(p), 200)) / c(p), C, ""),
        ("sma50_dev", "composite", "(close-SMA(close,50))/close", lambda p: (c(p) - ta.sma(c(p), 50)) / c(p), C, ""),
        ("wma14_dev", "composite", "(close-WMA(close,14))/close", lambda p: (c(p) - ta.wma(c(p), 14)) / c(p), C, ""),
        ("tema20_dev", "composite", "(close-TEMA(close,20))/close", lambda p: (c(p) - ta.tema(c(p), 20)) / c(p), C, ""),
        ("rsi_zone", "composite", "ABS(RSI(close,14)-50)", lambda p: (ta.rsi(c(p), 14) - 50).abs(), C, ""),
        ("cci_norm", "composite", "CCI(high,low,close,20)/100", lambda p: ta.cci(*hlc(p), 20) / 100, HLC, "与 cci20 只差常数倍（原库重复）"),
        ("mfi_rsi_diff", "composite", "MFI(14)-RSI(close,14)", lambda p: ta.mfi(*hlcv(p), 14) - ta.rsi(c(p), 14), HLCV, ""),
        ("vol_price_div", "composite", "SIGN(ROC(close,5))*(-1)*ROC(volume,5)/100",
         lambda p: np.sign(ta.roc(c(p), 5)) * (-1) * ta.roc(p["volume"], 5) / 100, CV, ""),
        ("up_vol_ratio", "composite", "TS_SUM(IF(ROC(close,1)>0,volume,0),20)/TS_SUM(volume,20)",
         lambda p: _div(SUM(where(gt(ta.roc(c(p), 1), 0), p["volume"].astype(float), 0.0), 20), SUM(p["volume"], 20)), CV, ""),
        ("efficiency_ratio", "composite", "ABS(close-DELAY(close,10))/(TS_SUM(ABS(close-DELAY(close,1)),10)+0.0001)",
         lambda p: _div((c(p) - REF(c(p), 10)).abs(), SUM(D(c(p), 1).abs(), 10) + 0.0001), C, ""),
        ("amihud_illiq", "composite", "ABS(ROC(close,1))/(volume+0.0001)", lambda p: _div(ta.roc(c(p), 1).abs(), p["volume"] + 0.0001), CV,
         "成交量是币数而非金额，跨标的比较受币价影响"),
        ("intrabar_vol", "candle", "(high-low)/(ABS(close-open)+0.0001)",
         lambda p: _div(p["high"] - p["low"], (p["close"] - p["open"]).abs() + 0.0001), OHLC, ""),
        ("shadow_upper", "candle", "(high-MAX(open,close))/(high-low+0.0001)",
         lambda p: _div(p["high"] - emax(p["open"], p["close"]), p["high"] - p["low"] + 0.0001), OHLC, ""),
        ("body_ratio", "candle", "ABS(close-open)/(high-low+0.0001)",
         lambda p: _div((p["close"] - p["open"]).abs(), p["high"] - p["low"] + 0.0001), OHLC, ""),
        ("shadow_lower", "candle", "(MIN(open,close)-low)/(high-low+0.0001)",
         lambda p: _div(emin(p["open"], p["close"]) - p["low"], p["high"] - p["low"] + 0.0001), OHLC, ""),
    ]
    for k, th, fm, fn, cols, notes in rows:
        _reg(L, k, th, fm, fn, cols, notes)


_alpha158()
_alpha101()
_haa()
gtja191.register(lambda i, theme, formula, fn, notes: _reg("gtja191", f"{i:03d}", theme, formula, fn, notes=notes))
academic.register(lambda name, theme, formula, fn, cols, notes: _reg("academic", name, theme, formula, fn, cols, notes))

LIBRARIES = {lib: [f for f in KNOWN.values() if f.source == lib] for lib in SOURCES}


def library(names: list[str] | None) -> list[Factor]:
    """按库名取因子；all = 全部库。"""
    names = list(SOURCES) if not names or "all" in names else names
    bad = [n for n in names if n not in SOURCES]
    if bad:
        raise ValueError(f"未知的因子库：{', '.join(bad)}（可选 {', '.join(SOURCES)}、all）")
    return [f for n in names for f in LIBRARIES[n]]


def available(panel: Panel, names: list[str] | None = None, ids: list[str] | None = None) -> list[Factor]:
    return [f for f in library(names) if (not ids or f.id in ids) and all(c in panel for c in f.columns)]
