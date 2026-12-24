"""统计检验：一条策略的回测结果，有多少是真实优势、有多少是运气和过度搜索。

输入是逐笔交易的 R（盈亏 ÷ 初始风险）。两个框架的回测都能给出它：
  hyper-trader：s03/research/replay.py 的 trades["R"]
  Pockydetrader ：research/matrix.py 保存的逐笔 R（按 stop_loss_abs 计算）

检验分三组（阈值全部是“示例值”，写在 DEFAULT_GATES，使用者可以改，改了要在研究记录里写明）：
  1. 这条策略有没有优势：      Bootstrap 期望 R 置信区间、符号翻转检验
  2. 优势稳不稳：              滚动分段一致性、Bootstrap Sharpe 区间、Monte Carlo 排列（路径）
  3. 是不是搜出来的运气：      Deflated Sharpe（按尝试次数折扣）、PBO（CSCV 过拟合概率）、BH 多重检验

移植自 Vibe-Trading（MIT）的 backtest/validation.py 与 src/quantlib/multipletesting.py，见 NOTICE.md。
正态分布用标准库 statistics.NormalDist，不依赖 scipy。
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from itertools import combinations
from statistics import NormalDist
from typing import Any, Sequence

import numpy as np
import pandas as pd

_N = NormalDist()
EULER_MASCHERONI = 0.5772156649015329
GAUSSIAN_KURTOSIS = 3.0          # 非超额峰度：正态分布为 3，不是 0
MIN_OBSERVATIONS = 30            # PSR / DSR 至少需要的样本数（上游同值）

# 判定阈值：全部为“示例值”，未经数据验证。
DEFAULT_GATES: dict[str, Any] = {
    "min_trades": 30,            # 少于此数 → 证据不足，不做检验
    "pass_min_trades": 100,      # 判“通过”至少需要的笔数（G1：≥ 100 笔；30–99 笔最多判“证据不足”）
    "holdout_min_trades": 10,    # 样本外段至少的笔数
    "holdout_min_frac": 0.2,     # 样本外段占回测区间的比例下限（G2：目标约 30%，允许 20%–50%，示例值；理由见 STRATEGY_TEMPLATE G2）
    "holdout_max_frac": 0.5,     # 上限：样本内（用来想出和调整策略的部分）至少留一半
    "block_freq": "W",           # 按时间块（周）汇总 R 再做 Bootstrap：同时持仓、行情聚集时比逐笔 Bootstrap 保守
    "confidence": 0.95,          # 置信水平
    "boot_lower_R": 0.0,         # 期望 R 的 Bootstrap 区间下限必须 > 此值
    "sign_flip_p": 0.05,         # 符号翻转检验 p 值必须 < 此值
    "wf_consistency": 0.6,       # 滚动分段中期望 R > 0 的窗口占比必须 ≥ 此值
    "dsr": 0.95,                 # Deflated Sharpe 必须 > 此值（尝试次数 ≥ 2 时才判）
    "pbo": 0.5,                  # 过拟合概率必须 < 此值（方案数 ≥ 2 时才判）
}


# ======================================================================== 基础
def _clean(x: Sequence[float] | np.ndarray | pd.Series) -> np.ndarray:
    a = np.asarray(x, dtype=float).ravel()
    return a[np.isfinite(a)]


def sharpe_ratio(returns, risk_free: float = 0.0, ddof: int = 1) -> float:
    """每笔（每期）Sharpe，不年化。DSR / PSR 必须用这个口径，年化后再配样本数会把显著性放大约 sqrt(252) 倍。"""
    v = _clean(returns)
    if v.size < 2:
        raise ValueError(f"sharpe_ratio 至少需要 2 个观测，实际 {v.size}")
    ex = v - risk_free
    sd = float(ex.std(ddof=ddof))
    if not np.isfinite(sd) or sd <= 0:
        return float("nan")
    return float(ex.mean() / sd)


def moments(returns) -> tuple[float, float]:
    """偏度与非超额峰度（正态 = 0 与 3）。"""
    v = _clean(returns)
    if v.size < 3:
        return 0.0, GAUSSIAN_KURTOSIS
    m, sd = v.mean(), v.std(ddof=0)
    if sd <= 0:
        return 0.0, GAUSSIAN_KURTOSIS
    z = (v - m) / sd
    return float((z ** 3).mean()), float((z ** 4).mean())


# ======================================================================== 1. 有没有优势
def bootstrap_mean_ci(r, n_boot: int = 5000, confidence: float = 0.95, seed: int = 42) -> dict[str, Any]:
    """期望 R 的 Bootstrap 置信区间（本框架新增：手册以期望 R 作为核心指标）。"""
    v = _clean(r)
    if v.size < 5:
        return {"error": "至少需要 5 笔交易"}
    rng = np.random.default_rng(seed)
    means = rng.choice(v, size=(n_boot, v.size), replace=True).mean(axis=1)
    a = (1 - confidence) / 2
    return {"mean_R": round(float(v.mean()), 4), "ci_lower": round(float(np.quantile(means, a)), 4),
            "ci_upper": round(float(np.quantile(means, 1 - a)), 4), "prob_positive": round(float((means > 0).mean()), 4),
            "n": int(v.size), "n_boot": n_boot, "confidence": confidence}


def sign_flip_test(r, n_perm: int = 10000, seed: int = 42) -> dict[str, Any]:
    """单侧检验 H0：期望 R ≤ 0。随机翻转每笔 R 的符号，看平均值达到实际值的比例（本框架新增）。
    与 Monte Carlo 排列不同：打乱交易顺序不改变平均值，所以排列检验检的是“路径”，这个检的是“优势”。"""
    v = _clean(r)
    if v.size < 5:
        return {"error": "至少需要 5 笔交易", "p_value": 1.0}
    rng = np.random.default_rng(seed)
    obs = v.mean()
    signs = rng.choice((-1.0, 1.0), size=(n_perm, v.size))
    sims = (signs * np.abs(v)).mean(axis=1)
    p = (1 + int((sims >= obs).sum())) / (n_perm + 1)
    return {"mean_R": round(float(obs), 4), "p_value": round(p, 5), "n": int(v.size), "n_perm": n_perm}


# ======================================================================== 2. 稳不稳（移植自 validation.py）
DEGENERATE_STD = 1e-12           # 离散度不超过此值视为 0（上游同值），Sharpe 记为 0，不再除以一个极小数


def _sharpe0(x: np.ndarray, periods_per_year: float) -> float:
    sd = float(x.std())
    return 0.0 if sd <= DEGENERATE_STD else float(x.mean() / sd * math.sqrt(periods_per_year))


def _path_metrics(pnls: np.ndarray, capital: float, periods_per_year: float) -> dict[str, float] | None:
    """权益曾经不为正时返回 None：此后的百分比收益没有意义（v2.89，上游 d5a0c475）。"""
    equity = np.concatenate(([capital], capital + np.cumsum(pnls)))
    if not np.isfinite(equity).all() or (equity <= 0).any():
        return None
    sharpe = _sharpe0(np.diff(equity) / equity[:-1], periods_per_year)
    peak = np.maximum.accumulate(equity)
    return {"sharpe": sharpe, "max_dd": float(((equity - peak) / peak).min())}


def monte_carlo_permutation(r, risk_fraction: float = 0.005, n_sim: int = 1000, seed: int = 42,
                            periods_per_year: float = 252) -> dict[str, Any]:
    """打乱逐笔顺序，看实际的 Sharpe / 最大回撤是否好于随机顺序（上游 monte_carlo_test）。
    盈亏单位：每笔 R × 单笔风险比例，初始资金 = 1。注意：它检验的是回撤路径，不检验平均优势。"""
    v = _clean(r)
    if v.size < 3:
        return {"error": "至少需要 3 笔交易"}
    pnls = v * risk_fraction
    if pnls.std() <= DEGENERATE_STD:                             # 本框架加的：上游只在权益收益率完全相同时才归零
        return {"error": "每笔结果相同，打乱顺序没有意义"}
    act = _path_metrics(pnls, 1.0, periods_per_year)
    if act is None:
        return {"error": "实际路径的权益曾经不为正，无法计算"}
    rng = np.random.default_rng(seed)
    sh, dd = [], []
    for _ in range(n_sim):
        m = _path_metrics(rng.permutation(pnls), 1.0, periods_per_year)
        if m is None:
            return {"error": "有随机路径的权益曾经不为正，无法计算"}
        sh.append(m["sharpe"])
        dd.append(m["max_dd"])
    sh_a, dd_a = np.array(sh), np.array(dd)
    return {"actual_sharpe": round(act["sharpe"], 4), "actual_max_dd": round(act["max_dd"], 4),
            "p_value_sharpe": round(float((sh_a >= act["sharpe"]).mean()), 4),
            "p_value_max_dd": round(float((dd_a >= act["max_dd"]).mean()), 4),
            "simulated_max_dd_p5": round(float(np.percentile(dd_a, 5)), 4),
            "simulated_max_dd_median": round(float(np.median(dd_a)), 4),
            "n_sim": n_sim, "n": int(v.size)}


def bootstrap_sharpe_ci(returns, n_boot: int = 2000, confidence: float = 0.95, periods_per_year: float = 1.0,
                        seed: int = 42) -> dict[str, Any]:
    """重抽样收益估计 Sharpe 区间（上游 bootstrap_sharpe_ci）。periods_per_year=1 时为每笔 Sharpe。"""
    v = _clean(returns)
    if v.size < 5:
        return {"error": "至少需要 5 个观测"}

    def sh(x):
        return _sharpe0(x, periods_per_year)

    rng = np.random.default_rng(seed)
    boots = np.array([sh(rng.choice(v, size=v.size, replace=True)) for _ in range(n_boot)])
    a = (1 - confidence) / 2
    return {"observed_sharpe": round(sh(v), 4), "ci_lower": round(float(np.percentile(boots, a * 100)), 4),
            "ci_upper": round(float(np.percentile(boots, (1 - a) * 100)), 4),
            "median_sharpe": round(float(np.median(boots)), 4), "prob_positive": round(float((boots > 0).mean()), 4),
            "confidence": confidence, "n_boot": n_boot}


def walk_forward(trades: pd.DataFrame, n_windows: int = 5, time_col: str = "time") -> dict[str, Any]:
    """分段一致性：把同一批结果按时间切成不重叠窗口，看每段的期望 R 是否一致为正。
    名字沿用上游 walk_forward_analysis，但它**不是**“训练 → 冻结参数 → 样本外测试”的滚动验证；
    样本外检验见 evaluate_trades 的 holdout_start（报告里叫“分段一致性”）。"""
    if n_windows < 1:
        return {"error": "n_windows 必须 ≥ 1"}
    df = trades.dropna(subset=["R"]).sort_values(time_col)
    if len(df) < n_windows * 2:
        return {"error": f"{n_windows} 个窗口至少需要 {n_windows * 2} 笔交易"}
    t = pd.to_datetime(df[time_col], utc=True)
    edges = pd.date_range(t.min(), t.max(), periods=n_windows + 1)
    wins = []
    for i in range(n_windows):
        lo, hi = edges[i], edges[i + 1]
        m = (t >= lo) & ((t < hi) if i < n_windows - 1 else (t <= hi))
        r = df.loc[m.values, "R"].to_numpy(float)
        wins.append({"window": i + 1, "start": f"{lo:%Y-%m-%d}", "end": f"{hi:%Y-%m-%d}", "trades": int(r.size),
                     "expectancy_R": round(float(r.mean()), 4) if r.size else None,
                     "sum_R": round(float(r.sum()), 3), "win_rate": round(float((r > 0).mean()), 3) if r.size else None})
    used = [w for w in wins if w["trades"] > 0]
    good = sum(1 for w in used if w["expectancy_R"] > 0)
    exps = [w["expectancy_R"] for w in used]
    return {"n_windows": n_windows, "windows": wins, "windows_with_trades": len(used), "profitable_windows": good,
            "consistency_rate": round(good / len(used), 4) if used else 0.0,
            "expectancy_mean": round(float(np.mean(exps)), 4) if exps else None,
            "expectancy_std": round(float(np.std(exps)), 4) if exps else None}


def block_bootstrap_mean_ci(trades: pd.DataFrame, time_col: str = "time", freq: str = "W", n_boot: int = 5000,
                            confidence: float = 0.95, seed: int = 42) -> dict[str, Any]:
    """按时间块汇总 R（默认每周，按平仓时间；没有交易的周记 0），再对“块”做 Bootstrap。
    多币同时持仓、行情阶段聚集时逐笔并不独立，逐笔 Bootstrap 的区间会偏窄；按块抽样更保守（本框架新增）。"""
    df = trades.dropna(subset=["R"])
    if len(df) < 5 or time_col not in df:
        return {"error": "至少需要 5 笔交易和时间列"}
    t = pd.to_datetime(df[time_col], utc=True)
    per = pd.Series(df["R"].to_numpy(float), index=t).resample(freq).sum()
    v = per.to_numpy(float)
    if v.size < 5:
        return {"error": f"按 {freq} 汇总后只有 {v.size} 个时间块"}
    rng = np.random.default_rng(seed)
    means = rng.choice(v, size=(n_boot, v.size), replace=True).mean(axis=1)
    a = (1 - confidence) / 2
    return {"freq": freq, "blocks": int(v.size), "mean_R_per_block": round(float(v.mean()), 4),
            "ci_lower": round(float(np.quantile(means, a)), 4), "ci_upper": round(float(np.quantile(means, 1 - a)), 4),
            "confidence": confidence, "n_boot": n_boot}


# ======================================================================== 3. 是不是搜出来的（移植自 multipletesting.py）
def probabilistic_sharpe_ratio(observed_sharpe: float, n_observations: int, benchmark_sharpe: float = 0.0,
                               skew: float = 0.0, kurtosis: float = GAUSSIAN_KURTOSIS) -> float:
    """真实 Sharpe 超过基准的置信度。Sharpe 必须是每期口径；峰度必须是非超额（正态为 3）。"""
    for name, val in (("observed_sharpe", observed_sharpe), ("n_observations", n_observations),
                      ("benchmark_sharpe", benchmark_sharpe), ("skew", skew), ("kurtosis", kurtosis)):
        if not np.isfinite(val):
            raise ValueError(f"{name} 必须是有限数，实际 {val}")
    if n_observations < MIN_OBSERVATIONS:
        raise ValueError(f"至少需要 {MIN_OBSERVATIONS} 个观测，实际 {n_observations}")
    if kurtosis < 1.0:
        raise ValueError(f"峰度必须是非超额峰度（≥ 1，正态为 3），实际 {kurtosis}；可能误传了超额峰度")
    var_term = 1.0 - skew * observed_sharpe + (kurtosis - 1.0) / 4.0 * observed_sharpe ** 2
    if var_term <= 0:
        raise ValueError(f"Sharpe 方差项为 {var_term:.4f}，偏度与峰度和该 Sharpe 互相矛盾")
    stat = (observed_sharpe - benchmark_sharpe) * math.sqrt(n_observations - 1) / math.sqrt(var_term)
    return float(_N.cdf(stat))


def expected_maximum_sharpe(n_trials: int, trial_sharpe_std: float) -> float:
    """只靠运气，n_trials 次尝试里最好的那个预期能达到的 Sharpe（每期口径）。"""
    if not (np.isfinite(n_trials) and np.isfinite(trial_sharpe_std)):
        raise ValueError("n_trials 与 trial_sharpe_std 必须是有限数")
    if n_trials < 1 or trial_sharpe_std < 0:
        raise ValueError("n_trials 必须 ≥ 1，trial_sharpe_std 必须 ≥ 0")
    if n_trials == 1 or trial_sharpe_std == 0:
        return 0.0
    qa = _N.inv_cdf(1.0 - 1.0 / n_trials)
    qb = _N.inv_cdf(1.0 - 1.0 / (n_trials * math.e))
    return float(trial_sharpe_std * ((1 - EULER_MASCHERONI) * qa + EULER_MASCHERONI * qb))


@dataclass(frozen=True)
class DeflatedSharpeResult:
    observed_sharpe: float
    expected_maximum_sharpe: float
    deflated_sharpe_ratio: float
    n_trials: int
    n_observations: int
    trial_sharpe_std: float
    skew: float
    kurtosis: float
    survives: bool
    confidence: float


def deflated_sharpe_ratio(observed_sharpe: float, n_trials: int, n_observations: int, trial_sharpe_std: float,
                          skew: float = 0.0, kurtosis: float = GAUSSIAN_KURTOSIS,
                          confidence: float = 0.95) -> DeflatedSharpeResult:
    """把基准抬高到“n_trials 次尝试中最好者的运气水平”后的 PSR。n_trials 必须如实记录。"""
    if not 0 < confidence < 1:
        raise ValueError("confidence 必须在 (0, 1)")
    bar = expected_maximum_sharpe(n_trials, trial_sharpe_std)
    dsr = probabilistic_sharpe_ratio(observed_sharpe, n_observations, bar, skew, kurtosis)
    return DeflatedSharpeResult(observed_sharpe, bar, dsr, n_trials, n_observations, trial_sharpe_std, skew, kurtosis,
                                dsr > confidence, confidence)


@dataclass(frozen=True)
class FDRResult:
    rejected: np.ndarray
    adjusted_p_values: np.ndarray
    n_rejected: int
    threshold: float
    fdr: float


def benjamini_hochberg(p_values, fdr: float = 0.1) -> FDRResult:
    """控制错误发现率：一次筛很多因子时，用它判断“哪些是真的”。"""
    if not 0 < fdr < 1:
        raise ValueError("fdr 必须在 (0, 1)")
    v = np.asarray(p_values, dtype=float).ravel()
    if v.size == 0 or not np.isfinite(v).all() or ((v < 0) | (v > 1)).any():
        raise ValueError("p 值必须非空、有限且在 [0, 1]")
    n = v.size
    order = np.argsort(v, kind="stable")
    sp = v[order]
    ranks = np.arange(1, n + 1)
    below = sp <= ranks / n * fdr
    cut = int(ranks[below].max()) if below.any() else 0
    thr = float(sp[cut - 1]) if cut else 0.0
    adj_sorted = np.clip(np.minimum.accumulate((n / ranks * sp)[::-1])[::-1], 0, 1)
    rej, adj = np.empty(n, bool), np.empty(n, float)
    rej[order], adj[order] = ranks <= cut, adj_sorted
    return FDRResult(rej, adj, int(rej.sum()), thr, fdr)


@dataclass(frozen=True)
class CSCVResult:
    pbo: float
    n_splits: int
    n_strategies: int
    n_observations: int
    dropped_observations: int
    performance_degradation: float


def probability_of_backtest_overfitting(performance: pd.DataFrame | np.ndarray, n_splits: int = 16,
                                        ddof: int = 1) -> CSCVResult:
    """CSCV：把样本切成 n_splits 段，每种“一半样本内 / 一半样本外”的组合里，样本内最好的方案
    在样本外排到中位数以下的比例。> 0.5 说明“挑最好的”这一步本身没有信息量。行 = 时间，列 = 方案。"""
    if n_splits < 4 or n_splits % 2:
        raise ValueError("n_splits 必须是 ≥ 4 的偶数")
    m = pd.DataFrame(performance).to_numpy(dtype=float)
    rows, k = m.shape
    if k < 2:
        raise ValueError("至少需要 2 个方案")
    size = rows // n_splits
    if size < 2:
        raise ValueError(f"{rows} 行切 {n_splits} 段，每段不足 2 行")
    used = size * n_splits
    subs = [m[i * size:(i + 1) * size] for i in range(n_splits)]
    logits, ins, outs = [], [], []
    allidx = set(range(n_splits))
    for chosen in combinations(range(n_splits), n_splits // 2):
        rest = sorted(allidx - set(chosen))
        a, b = np.vstack([subs[i] for i in chosen]), np.vstack([subs[i] for i in rest])
        si = np.array([_safe_sharpe(a[:, j], ddof) for j in range(k)])
        if not np.isfinite(si).any():
            continue
        best = int(np.nanargmax(np.where(np.isfinite(si), si, -np.inf)))
        so = np.array([_safe_sharpe(b[:, j], ddof) for j in range(k)])
        fin = np.isfinite(so)
        if not fin[best] or fin.sum() < 2:
            continue
        rk = pd.Series(np.where(fin, so, np.nan)).rank(method="average")
        w = min(max(float(rk.iloc[best] / (fin.sum() + 1)), 1e-12), 1 - 1e-12)
        logits.append(math.log(w / (1 - w)))
        ins.append(float(si[best]))
        outs.append(float(so[best]))
    if not logits:
        raise ValueError("没有任何一种切分得到可用的 Sharpe")
    ia, oa = np.array(ins), np.array(outs)
    deg = float(np.polyfit(ia, oa, 1)[0]) if ia.size >= 2 and ia.std() > 0 else float("nan")
    return CSCVResult(float((np.array(logits) <= 0).mean()), len(logits), k, used, rows - used, deg)


def _safe_sharpe(x, ddof):
    try:
        return sharpe_ratio(x, ddof=ddof)
    except ValueError:
        return float("nan")


# ======================================================================== 汇总判定
ENTRY_COLS = ("entry_time", "open_date", "open_time")


def _ts(x) -> pd.Timestamp | None:
    if x is None or x == "":
        return None
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def holdout_check(trades: pd.DataFrame, holdout_start: str | None, registered: bool, time_col: str,
                  g: dict, data_start=None, data_end=None) -> dict[str, Any]:
    """样本外段（v2.7）：按**入场时间**归属。切分日之前入场、之后平仓的跨边界持仓两边都不算，单独报告笔数。
    只有在想法登记簿里、回测之前登记的起点才算数（registered=True），否则判“无法判定”。
    区间（v2.8，外部审查 v2.7 P1-5）：起点必须严格落在回测区间 [data_start, data_end] 之内（没给区间时用交易的首尾时间），
    样本外段占区间的比例在 holdout_min_frac–holdout_max_frac 之间；v2.7 起点早于数据开始时比例 > 1 也能通过。"""
    if not holdout_start:
        return {"pass": None, "note": "未登记样本外段（idea holdout --id … --start …，必须在回测之前）"}
    ecol = next((c for c in ENTRY_COLS if c in trades), None)
    if ecol is None or time_col not in trades:
        return {"pass": None, "start": holdout_start, "error": "逐笔文件缺少入场时间列，无法按入场时间切分样本外段"}
    start = _ts(holdout_start)
    ent = pd.to_datetime(trades[ecol], utc=True)
    ext = pd.to_datetime(trades[time_col], utc=True)
    after = (ent >= start).to_numpy()
    straddle = ((ent < start) & (ext >= start)).to_numpy()
    ho = _clean(trades.loc[after, "R"])
    lo = _ts(data_start) or ent.min()
    hi = _ts(data_end) or ext.max()
    span = (hi - lo).total_seconds()
    frac = float((hi - start).total_seconds() / span) if span > 0 else 0.0
    out = {"start": holdout_start, "registered": registered, "n": int(ho.size), "n_straddle_excluded": int(straddle.sum()),
           "holdout_time_frac": round(frac, 3), "range": [str(lo), str(hi)]}
    if not registered:
        return {**out, "pass": None, "error": "样本外起点没有在想法登记簿里事先登记（或登记晚于回测）：只能作参考"}
    if not (lo < start < hi):
        return {**out, "pass": None, "error": f"样本外起点 {holdout_start} 不在回测区间 {lo:%Y-%m-%d}–{hi:%Y-%m-%d} 之内"}
    if frac < g["holdout_min_frac"]:
        return {**out, "pass": None, "error": f"样本外段只占回测区间的 {frac:.0%}，少于 {g['holdout_min_frac']:.0%}"}
    if frac > g.get("holdout_max_frac", 1.0):
        return {**out, "pass": None, "error": f"样本外段占回测区间的 {frac:.0%}，超过 {g['holdout_max_frac']:.0%}：样本内太短"}
    if ho.size < g["holdout_min_trades"]:
        return {**out, "pass": None, "error": f"样本外段只有 {ho.size} 笔 < {int(g['holdout_min_trades'])} 笔"}
    return {**out, "pass": float(ho.mean()) > 0, "mean_R": round(float(ho.mean()), 4)}


def risk_coverage(trades: pd.DataFrame, pnl_col: str = "pnl") -> dict[str, Any]:
    """逐笔 R 的证据清点（v2.11，外部审查 v2.10 P0）：总笔数、R 有效笔数、R 未知笔数与未知部分的净盈亏。
    R 未知（初始风险无法确认）的交易不能被静默排除：R 类检验只用得上有效 R，未知部分的亏损会消失。"""
    n = int(len(trades))
    r = pd.to_numeric(trades["R"], errors="coerce") if "R" in trades else pd.Series(np.nan, index=trades.index)
    unknown = ~np.isfinite(r.to_numpy(float)) if n else np.array([], bool)
    pnl = pd.to_numeric(trades[pnl_col], errors="coerce") if pnl_col in trades else None
    return {"n_total": n, "n_r_known": int(n - unknown.sum()), "n_r_unknown": int(unknown.sum()),
            "unknown_pnl": round(float(pnl[unknown].sum()), 4) if pnl is not None and n else None,
            "total_pnl": round(float(pnl.sum()), 4) if pnl is not None and n else None}


def _coverage_check(cov: dict) -> dict[str, Any]:
    if cov["n_r_unknown"]:
        return {"pass": None, **cov, "error": f"初始风险未知 {cov['n_r_unknown']} 笔（净盈亏 {cov['unknown_pnl']}）："
                                              "这些交易无法计入 R 类检验，不能证明结论包含了它们"}
    return {"pass": True, **cov}


def evaluate_trades(trades: pd.DataFrame, risk_fraction: float = 0.005, n_trials: int = 1,
                    trial_sharpe_std: float | None = None, gates: dict | None = None, time_col: str = "time",
                    seed: int = 42, holdout_start: str | None = None, holdout_registered: bool = False,
                    data_start=None, data_end=None) -> dict[str, Any]:
    """对一组逐笔交易（列 R、平仓时间 time_col、入场时间 entry_time）跑全部检验，给出“通过 / 不通过 / 证据不足”。
    判定：任一必需检验不通过 → 不通过；任一必需检验无法判定 → 证据不足；笔数 < pass_min_trades（100）→ 证据不足；其余 → 通过。
    必需检验：Bootstrap 期望 R、按时间块 Bootstrap、分段一致性、Deflated Sharpe、样本外段（按入场时间、须事先登记）。
    符号翻转检验只报告、不参与判定（v2.7）：它假设零假设下 R 关于 0 对称，止损截断在 −1R、盈利长尾时这个前提不成立。
    n_trials：为了得到这条策略总共试过多少种方案（含想法登记簿里回测过的想法）；只试过 1 种时 DSR 退化为 PSR。"""
    g = {**DEFAULT_GATES, **(gates or {})}
    r = _clean(trades["R"]) if "R" in trades else np.array([])
    cov = risk_coverage(trades)
    out: dict[str, Any] = {"n_trades": int(r.size), "coverage": cov, "gates": g, "gate_label": "示例值（未经数据验证）"}
    if r.size < g["min_trades"]:
        out.update(verdict="证据不足", reason=f"交易 {r.size} 笔 < {int(g['min_trades'])} 笔" +
                   (f"（另有初始风险未知 {cov['n_r_unknown']} 笔）" if cov["n_r_unknown"] else ""))
        if r.size >= 5:
            out["bootstrap_mean_R"] = bootstrap_mean_ci(r, confidence=g["confidence"], seed=seed)
        return out

    checks = {}
    bm = bootstrap_mean_ci(r, confidence=g["confidence"], seed=seed)
    checks["bootstrap_mean_R"] = {"pass": bm["ci_lower"] > g["boot_lower_R"], **bm}
    sf = sign_flip_test(r, seed=seed)
    out["reference"] = {"sign_flip": {**sf, "below_threshold": sf["p_value"] < g["sign_flip_p"],
                                      "note": "只报告、不参与判定：假设零假设下 R 关于 0 对称，止损截断、盈利长尾时不成立"}}
    bb = block_bootstrap_mean_ci(trades, time_col, g["block_freq"], confidence=g["confidence"], seed=seed) \
        if time_col in trades else {"error": f"缺少时间列 {time_col}"}
    checks["block_bootstrap"] = {"pass": (bb["ci_lower"] > 0) if "error" not in bb else None, **bb}
    wf = walk_forward(trades, 5, time_col) if time_col in trades else {"error": f"缺少时间列 {time_col}"}
    checks["segment_consistency"] = {"pass": (wf["consistency_rate"] >= g["wf_consistency"]) if "error" not in wf else None, **wf}

    sr = sharpe_ratio(r)
    sk, ku = moments(r)
    info = {"sharpe_per_trade": round(sr, 4), "skew": round(sk, 3), "kurtosis": round(ku, 3)}
    try:
        info["psr_vs_0"] = round(probabilistic_sharpe_ratio(sr, int(r.size), 0.0, sk, ku), 4)
    except ValueError as e:
        info["psr_error"] = str(e)
    if n_trials >= 2 and trial_sharpe_std is not None and np.isfinite(sr):
        try:
            d = deflated_sharpe_ratio(sr, int(n_trials), int(r.size), float(trial_sharpe_std), sk, ku, g["confidence"])
            checks["deflated_sharpe"] = {"pass": d.deflated_sharpe_ratio > g["dsr"],
                                         **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in asdict(d).items()}}
        except ValueError as e:
            checks["deflated_sharpe"] = {"pass": None, "error": str(e)}
    elif n_trials < 2 and "psr_vs_0" in info:
        checks["deflated_sharpe"] = {"pass": info["psr_vs_0"] > g["dsr"], "deflated_sharpe_ratio": info["psr_vs_0"],
                                     "n_trials": 1, "note": "只登记了 1 种方案：DSR 退化为 PSR（请如实登记尝试次数）"}
    else:
        checks["deflated_sharpe"] = {"pass": None, "note": "尝试 ≥ 2 次但缺各方案 Sharpe 离散度：无法折扣"}

    checks["holdout"] = holdout_check(trades, holdout_start, holdout_registered, time_col, g, data_start, data_end)
    checks["risk_known"] = _coverage_check(cov)              # 任何一笔初始风险未知 → 证据不足（不能填 0，也不能静默排除）

    out["sharpe"] = info
    out["bootstrap_sharpe"] = bootstrap_sharpe_ci(r, confidence=g["confidence"], seed=seed)
    out["monte_carlo_path"] = monte_carlo_permutation(r, risk_fraction, seed=seed)
    out["checks"] = checks
    out["failed"] = [k for k, c in checks.items() if c.get("pass") is False]
    out["undetermined"] = [k for k, c in checks.items() if c.get("pass") is None]
    if out["failed"]:
        out["verdict"] = "不通过"
    elif out["undetermined"]:
        out.update(verdict="证据不足", reason="无法判定：" + "、".join(out["undetermined"]))
    elif r.size < g["pass_min_trades"]:
        out.update(verdict="证据不足", reason=f"交易 {r.size} 笔 < {int(g['pass_min_trades'])} 笔（G1）")
    else:
        out["verdict"] = "通过"
    return out


STOP_EXITS = ("stop_loss", "stoploss_on_exchange", "trailing_stop_loss", "liquidation", "stop")
# 框架以 custom_exit 发出的止损类离场（v2.10，外部审查 v2.9 P1-2）：价格穿过止损时引擎还没采用止损、成交后止损无效。
# 它们同样是市价离场，必须一样扣止损滑点。
STOP_EXIT_PREFIXES = ("fw_stop_crossed", "fw_invalid_stop")


def is_stop_exit(reason) -> bool:
    r = str(reason or "").lower()
    return r in STOP_EXITS or r.startswith(STOP_EXIT_PREFIXES)


def stop_slip_trades(trades: pd.DataFrame, slip: float) -> pd.DataFrame | None:
    """止损滑点压力（事后近似，v2.7）：止损离场的交易，每笔再扣 slip × 入场名义价值，按初始风险折成 R。
    需要列 exit_reason、notional、risk；缺列返回 None（判“证据不足”）。部分止盈后的剩余仓位按全部名义价值扣，偏保守。"""
    need = {"R", "exit_reason", "notional", "risk"}
    if not need <= set(trades.columns):
        return None
    out = trades.copy()
    stop = out["exit_reason"].map(is_stop_exit).astype(bool)
    hit = stop & (out["risk"] > 0)
    out.loc[hit, "R"] = out.loc[hit, "R"] - slip * out.loc[hit, "notional"] / out.loc[hit, "risk"]
    out.loc[stop & ~(out["risk"] > 0), "R"] = np.nan        # 止损类离场但风险未知：扣不了滑点，记为未知（v2.11），不能按原 R 放行
    return out


def cluster_stop_trades(trades: pd.DataFrame, slip: float, window_min: float = 60, min_cluster: int = 3) -> pd.DataFrame | None:
    """集中止损压力（事后近似，Pockydetrader v2.29，审查中 4 的情景）：多笔持仓在同一段时间里一起止损时，深度被抽走，
    滑点比平时大。止损类离场中，前后 window_min 分钟内（含自己）有至少 min_cluster 笔止损的，每笔扣 2 × slip × 入场名义价值；
    其余止损类离场扣 1 × slip（与 stopslip 相同）。需要列 time（平仓时间）、exit_reason、notional、risk；缺列返回 None。
    窗口、笔数、倍数都是示例值。"""
    need = {"R", "exit_reason", "notional", "risk", "time"}
    if not need <= set(trades.columns):
        return None
    out = trades.copy()
    stop = out["exit_reason"].map(is_stop_exit).astype(bool)
    t = pd.to_datetime(out["time"], utc=True)
    st = np.sort(t[stop].dt.tz_convert(None).to_numpy(dtype="datetime64[ns]").astype("int64"))
    w = int(window_min * 60 * 1e9)
    mult = pd.Series(1.0, index=out.index)
    for i in out.index[stop]:
        x = np.datetime64(t[i].to_datetime64(), "ns").astype("int64")
        n = int(np.searchsorted(st, x + w, side="right") - np.searchsorted(st, x - w, side="left"))
        if n >= min_cluster:
            mult[i] = 2.0
    hit = stop & (out["risk"] > 0)
    out.loc[hit, "R"] = out.loc[hit, "R"] - mult[hit] * slip * out.loc[hit, "notional"] / out.loc[hit, "risk"]
    out.loc[stop & ~(out["risk"] > 0), "R"] = np.nan
    out["cluster_stop"] = stop & (mult > 1)
    return out


def stress_check(name: str, state: dict | None, base_n: int) -> dict[str, Any]:
    """一个必需压力方案的判定（v2.7）：没有这个任务 / 任务失败 → 无法判定；基准有交易而压力方案零交易 → 不通过；
    否则期望 R > 0 为通过（示例门槛）。state = {"status": ok|error|…, "trades": DataFrame|None}。"""
    if state is None:
        return {"variant": name, "pass": None, "state": "missing", "error": "没有运行这个压力方案"}
    if state.get("status") != "ok" or state.get("trades") is None:
        return {"variant": name, "pass": None, "state": "failed", "error": state.get("error") or f"状态 {state.get('status')}"}
    cov = risk_coverage(state["trades"])
    r = _clean(state["trades"]["R"]) if len(state["trades"]) else np.array([])
    if cov["n_r_unknown"]:
        return {"variant": name, "pass": None, "state": "risk_unknown", "n": int(r.size), "coverage": cov,
                "error": f"初始风险未知 {cov['n_r_unknown']} 笔（净盈亏 {cov['unknown_pnl']}）"}
    if r.size == 0:
        return {"variant": name, "pass": False if base_n > 0 else None, "state": "zero_trades", "n": 0,
                "error": "压力方案下没有任何交易"}
    return {"variant": name, "pass": float(r.mean()) > 0, "state": "ok", "n": int(r.size), "mean_R": round(float(r.mean()), 4),
            "coverage": cov}


def pbo_check(pbo: dict | None, g: dict) -> dict[str, Any]:
    """过拟合概率（v2.8）：pbo = evaluate_trials(...)["pbo"]。算不出来（方案少于 2 个、样本太短、研究矩阵属于旧版本）→ 无法判定。"""
    v = (pbo or {}).get("pbo")
    if v is None or not np.isfinite(v):
        return {"pass": None, "error": (pbo or {}).get("error") or (pbo or {}).get("note") or "没有可用的多方案结果，算不出 PBO"}
    return {"pass": float(v) < g["pbo"], "pbo": round(float(v), 4), "gate": g["pbo"],
            **{k: (pbo or {}).get(k) for k in ("n_strategies", "n_splits", "months", "source")}}


def final_verdict(base: pd.DataFrame, stresses: dict[str, dict | None], required: Sequence[str], *, holdout_start=None,
                  holdout_registered=False, n_trials: int = 1, trial_sharpe_std: float | None = None,
                  time_col: str = "time", risk_fraction: float = 0.005, pbo: dict | None = None,
                  data_start=None, data_end=None, gates: dict | None = None,
                  candidate_risk_unknown: dict | None = None) -> dict[str, Any]:
    """上线判定（v2.7 起）：组合回测的逐笔记录 + 策略声明的全部必需压力方案 + 过拟合概率（v2.8）。
    required 由策略声明（Pockydetrader：FrameworkStrategy.research_stress；hyper-trader：插件的 research_stress），
    在 plan / portfolio 时写进清单；缺任一方案、方案失败 → 证据不足；零交易 → 不通过。
    pbo 来自研究矩阵里的非压力方案（evaluate_trials）；算不出来 → 证据不足（v2.7 不检查 PBO，外部审查 v2.7 P1-2）。"""
    g = {**DEFAULT_GATES, **(gates or {})}
    base_eval = evaluate_trades(base, risk_fraction, n_trials, trial_sharpe_std, gates=g, time_col=time_col,
                                holdout_start=holdout_start, holdout_registered=holdout_registered,
                                data_start=data_start, data_end=data_end)
    st = {name: stress_check(name, stresses.get(name), base_eval["n_trades"]) for name in required}
    pc = pbo_check(pbo, g)
    # 候选方案的风险完整性（v2.12，外部审查 v2.11 P1）：独立一项，不受任何命令行参数影响
    cand = {"pass": None if candidate_risk_unknown else True, "risk_unknown": dict(candidate_risk_unknown or {})}
    if candidate_risk_unknown:
        cand["error"] = f"候选方案在开发区间有初始风险未知的交易 {dict(candidate_risk_unknown)}：候选比较（DSR、PBO）证据不完整"
    parts = {"base": base_eval["verdict"], **{f"stress:{k}": v["pass"] for k, v in st.items()}, "pbo": pc["pass"],
             "candidates_risk_known": cand["pass"]}
    verdict, failed, missing = combine_verdicts(parts)
    return {"verdict": verdict, "failed": failed, "missing": missing, "required_stress": list(required),
            "base": base_eval, "stress": st, "pbo": pc, "candidates_risk_known": cand, "n_trials": n_trials}


def combine_verdicts(parts: dict[str, str | bool | None]) -> tuple[str, list[str], list[str]]:
    """多个判定合成一个：任一“不通过”/False → 不通过；任一“证据不足”/None → 证据不足；否则通过。"""
    failed = [k for k, v in parts.items() if v is False or v == "不通过"]
    missing = [k for k, v in parts.items() if v is None or v == "证据不足"]
    return ("不通过" if failed else "证据不足" if missing else "通过"), failed, missing


def evaluate_trials(per_trial: dict[str, pd.DataFrame], time_col: str = "time", freq: str = "MS",
                    n_splits: int | None = None) -> dict[str, Any]:
    """多方案（研究矩阵里的各 variant）：每个方案的每笔 Sharpe、离散度（供 DSR），以及按月汇总 R 后的 PBO。"""
    rows, monthly = {}, {}
    for name, df in per_trial.items():
        r = _clean(df["R"]) if len(df) else np.array([])
        rows[name] = {"n_trades": int(r.size), "expectancy_R": round(float(r.mean()), 4) if r.size else None,
                      "sharpe_per_trade": round(_safe_sharpe(r, 1), 4) if r.size >= 2 else None}
        if len(df) and time_col in df:
            t = pd.to_datetime(df[time_col], utc=True)
            monthly[name] = pd.Series(df["R"].to_numpy(float), index=t).resample(freq).sum()
    sh = [v["sharpe_per_trade"] for v in rows.values() if v["sharpe_per_trade"] is not None and np.isfinite(v["sharpe_per_trade"])]
    out: dict[str, Any] = {"trials": rows, "n_trials": len(per_trial),
                           "trial_sharpe_std": round(float(np.std(sh, ddof=1)), 4) if len(sh) >= 2 else None}
    if len(monthly) >= 2:
        mat = pd.DataFrame(monthly).fillna(0.0)
        ns = n_splits or max(4, min(16, (len(mat) // 2) // 2 * 2))
        try:
            p = probability_of_backtest_overfitting(mat, ns)
            out["pbo"] = {**asdict(p), "months": len(mat)}
        except ValueError as e:
            out["pbo"] = {"error": str(e), "months": len(mat)}
    else:
        out["pbo"] = {"note": "方案少于 2 个，不计算 PBO"}
    return out


def portfolio_trials(per_trial: dict[str, pd.DataFrame], start=None, end=None, dev_end=None, freq: str = "W-MON",
                     pnl_col: str = "pnl", time_col: str = "time", entry_col: str = "entry_time") -> dict[str, Any]:
    """候选方案的 PBO 与 Sharpe 离散度（v2.10，外部审查 v2.9 P2-2）：数据来自**组合回测**（同一币池、同一连续区间、
    同一起始权益、同一执行规则的共享账户），不是单币 × 单年矩阵。
    - 只用开发区间：入场与平仓都在 dev_end（登记的样本外起点）之前的交易；样本外段不参与候选比较。
    - 每个候选按统一的周网格汇总已实现盈亏（按平仓时间，含手续费与资金费）；没有交易的周记 0（真实结果）。
      数据缺口不在这里补零：上线判定另有数据缺口检查，有缺口最多判“证据不足”。
    - 限制：freqtrade 回测导出只有已平仓交易，收益按平仓时间计，不含持仓期间的浮动盈亏。
    返回 {"pbo": {...}, "n_trials", "trial_sharpe_std", "trials", "dev_range"}。"""
    out: dict[str, Any] = {"n_trials": len(per_trial), "trials": {}, "trial_sharpe_std": None}
    lo = _ts(start)
    hi = _ts(dev_end) or _ts(end)
    cols, sharpes = {}, []
    for name, df in per_trial.items():
        d = df.copy()
        ct = pd.to_datetime(d[time_col], utc=True)
        et = pd.to_datetime(d[entry_col], utc=True) if entry_col in d else ct
        keep = pd.Series(True, index=d.index)
        if dev_end is not None:
            keep &= (et < _ts(dev_end)) & (ct < _ts(dev_end))
        d, ct = d[keep], ct[keep]
        r = _clean(d["R"]) if "R" in d and len(d) else np.array([])
        unknown_n = int(len(d) - r.size) if "R" in d else int(len(d))
        if unknown_n:
            out.setdefault("risk_unknown", {})[name] = unknown_n
        sh = _safe_sharpe(r, 1) if r.size >= 2 else float("nan")
        if np.isfinite(sh):
            sharpes.append(sh)
        out["trials"][name] = {"n_trades_dev": int(len(d)), "sharpe_per_trade": round(sh, 4) if np.isfinite(sh) else None,
                               "pnl_dev": round(float(d[pnl_col].sum()), 4) if len(d) else 0.0}
        cols[name] = pd.Series(d[pnl_col].to_numpy(float), index=ct)
    if len(sharpes) >= 2 and not out.get("risk_unknown"):      # 候选有未知 R 时离散度不可信 → DSR 无法判定
        out["trial_sharpe_std"] = round(float(np.std(sharpes, ddof=1)), 4)
    lo = lo or min((c.index.min() for c in cols.values() if len(c)), default=None)
    hi = hi or max((c.index.max() for c in cols.values() if len(c)), default=None)
    out["dev_range"] = [str(lo), str(hi)]
    if len(per_trial) < 2:
        out["pbo"] = {"error": f"组合回测的候选方案只有 {sorted(per_trial)}：PBO 至少需要 2 个"}
        return out
    if lo is None or hi is None or hi <= lo:
        out["pbo"] = {"error": "开发区间内没有交易，算不出 PBO"}
        return out
    # 周期边界（v2.11，外部审查 v2.10 P1-1）：第一个边界取开始日所在周的周一（向前取整），最后一个边界在结束时刻之后，
    # 左闭右开。v2.10 从开始日之后的第一个周一起算，开头不满一周的交易落不进任何一格、被丢掉。
    start_edge = (lo.normalize() - pd.Timedelta(days=lo.weekday())) if freq.startswith("W") else lo.normalize()
    edges = pd.date_range(start_edge, hi + pd.Timedelta("7D"), freq=freq, tz="UTC")
    if len(edges) < 3:
        out["pbo"] = {"error": "开发区间太短（不足 2 个周期）"}
        return out
    grid = edges[:-1]
    mat, mism = {}, []
    for k, v in cols.items():
        if not len(v):
            mat[k] = pd.Series(0.0, index=grid)
            continue
        bins = pd.cut(v.index, edges, right=False)
        agg = pd.Series(v.to_numpy(), index=bins).groupby(level=0, observed=False).sum()
        agg.index = edges[:-1][: len(agg)]
        mat[k] = agg.reindex(grid, fill_value=0.0)
        if abs(float(mat[k].sum()) - float(v.sum())) > 1e-6 * max(1.0, abs(float(v.sum()))) or bins.isna().any():
            mism.append(k)
    if mism:                                                  # 分箱前后盈亏必须守恒
        out["pbo"] = {"error": f"周网格汇总后盈亏不守恒：{mism}"}
        return out
    mat = pd.DataFrame(mat).fillna(0.0)
    ns = max(4, min(16, (len(mat) // 2) // 2 * 2))
    try:
        p = probability_of_backtest_overfitting(mat, ns)
        out["pbo"] = {**asdict(p), "periods": len(mat), "freq": freq,
                      "source": "组合回测（共享账户、只用开发区间、按平仓时间的已实现盈亏；不含浮动盈亏）"}
    except ValueError as e:
        out["pbo"] = {"error": str(e), "periods": len(mat)}
    return out
