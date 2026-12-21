"""换皮检测（v2.74）：候选因子与已知因子库（known.py）的最大相关。

做法：在样本里均匀取最多 MAX_DATES 个时间点，
- 截面口径：每个时间点先对两个因子分别做截面排名，再算两者的相关（近似 Spearman），对时间取平均；
- 时间序列口径：每个标的分别对时间排名后算相关，对标的取平均。
取 |平均相关| 最大的已知因子作为 dup_of；|相关| ≥ 阈值时 dup_flag = True。

阈值 0.7 是示例值（用户 2026-12-21 采纳推荐值），只作提示：相关高说明“和已知因子很像”，
不说明候选无效，也不能代替 IC 检验；反过来相关低也不说明它是新东西（可能是已知因子的非线性变换）。
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

DUP_THRESHOLD = 0.7     # 示例值
MAX_DATES = 500
MIN_ROWS = 20


def sample_rows(close: pd.DataFrame, min_assets: int, mode: str, max_dates: int = MAX_DATES) -> pd.Index:
    """取用来比较的时间点：截面口径只取 ≥ min_assets 个标的有价格的时刻。"""
    ok = close.notna().sum(axis=1) >= (min_assets if mode == "cross_section" else 1)
    idx = close.index[ok.to_numpy()]
    if len(idx) <= max_dates:
        return idx
    pos = np.linspace(0, len(idx) - 1, max_dates).round().astype(int)
    return idx[np.unique(pos)]


def prepare(fv: pd.DataFrame, rows: pd.Index, columns: pd.Index, mode: str) -> np.ndarray:
    """排名后的值（float32），NaN 保留。"""
    x = fv.reindex(index=rows, columns=columns).astype(float)
    x = x.rank(axis=1 if mode == "cross_section" else 0)
    return x.to_numpy(np.float32)


def similarity(a: np.ndarray, b: np.ndarray, mode: str, min_assets: int = 5, min_rows: int = MIN_ROWS) -> float | None:
    """平均相关；样本不够时返回 None。"""
    if mode != "cross_section":
        a, b = a.T, b.T      # 让“一行”= 一个标的的时间序列
        need_n, need_rows = min_rows, 1
    else:
        need_n, need_rows = min_assets, min_rows
    m = np.isfinite(a) & np.isfinite(b)
    n = m.sum(axis=1)
    use = n >= need_n
    if use.sum() < need_rows:
        return None
    a, b, m, n = a[use], b[use], m[use], n[use].astype(np.float64)
    a0, b0 = np.where(m, a, 0.0), np.where(m, b, 0.0)
    ma, mb = a0.sum(1) / n, b0.sum(1) / n
    da, db = np.where(m, a - ma[:, None], 0.0), np.where(m, b - mb[:, None], 0.0)
    den = np.sqrt((da * da).sum(1) * (db * db).sum(1))
    ok = den > 0
    if ok.sum() < need_rows:
        return None
    return float(((da * db).sum(1)[ok] / den[ok]).mean())


def check(cands: dict[str, np.ndarray], known: dict[str, np.ndarray], mode: str, min_assets: int = 5,
          threshold: float = DUP_THRESHOLD) -> dict[str, dict[str, Any]]:
    """每个候选的最相似已知因子（排除自己）。"""
    out = {}
    for cid, a in cands.items():
        best, best_id = None, None
        for kid, b in known.items():
            if kid == cid:
                continue
            s = similarity(a, b, mode, min_assets)
            if s is not None and (best is None or abs(s) > abs(best)):
                best, best_id = s, kid
        out[cid] = {"dup_of": best_id, "dup_corr": None if best is None else round(best, 3),
                    "dup_flag": bool(best is not None and abs(best) >= threshold)}
    return out
