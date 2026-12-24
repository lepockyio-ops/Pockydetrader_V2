"""v2.100 国泰君安 191 与学术因子。防前视、无 ±inf 由 test_v274_known.py 对全部已知因子逐个检查，这里只测新增的部分。"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fwresearch.factors import academic, gtja191, known, zoo
from tests.test_fwresearch import panel

ASSETS = tuple(f"C{i}" for i in range(12))


def g(i: int, p) -> pd.DataFrame:
    return zoo.compute(known.KNOWN[f"gtja191_{i:03d}"], p)


def ac(name: str, p) -> pd.DataFrame:
    return zoo.compute(known.KNOWN[f"academic_{name}"], p)


def same(a: pd.DataFrame, b: pd.DataFrame, start: int = 0) -> None:
    np.testing.assert_allclose(a.iloc[start:].to_numpy(), b.iloc[start:].to_numpy(), rtol=1e-8, atol=1e-10)


@pytest.fixture(scope="module")
def p():
    return panel(420, assets=ASSETS, seed=5)


def test_every_number_is_included_or_explained():
    got = {int(k[-3:]) for k in known.KNOWN if k.startswith("gtja191_")}
    assert got | set(gtja191.SKIPPED) == set(range(1, 192)) and not got & set(gtja191.SKIPPED)
    names = {k.removeprefix("academic_") for k in known.KNOWN if k.startswith("academic_")}
    assert len(names) == 7 and len(names | set(academic.SKIPPED)) == 12
    assert gtja191.UNIT_DEPENDENT <= got


def test_sma_is_the_report_recursion(p):
    """SMA(A,n,m)：Y = (A·m + Y前·(n−m))/n；024 = SMA(DELTA(CLOSE,5),5,1)。"""
    x = p["close"]["C0"].diff(5).to_numpy()
    y, want = np.nan, []
    for v in x:
        y = v if np.isnan(y) else (v * 1 + y * (5 - 1)) / 5
        want.append(y)
    np.testing.assert_allclose(g(24, p)["C0"].to_numpy()[9:], want[9:], rtol=1e-10)


def test_wma_uses_point_nine_decay(p):
    c = p["close"]["C0"]
    x = ((c / c.shift(3) - 1) + (c / c.shift(6) - 1)) * 100
    w = 0.9 ** np.arange(11, -1, -1)
    assert g(27, p)["C0"].iloc[-1] == pytest.approx((x.iloc[-12:].to_numpy() * w).sum() / w.sum())


def test_days_since_extreme_counts_from_the_current_bar():
    idx = pd.date_range("2024-01-01", periods=20, tz="UTC")
    up = pd.DataFrame({"A": np.arange(1.0, 21.0), "B": np.arange(20.0, 0.0, -1.0)}, index=idx)
    q = {"open": up, "high": up + 0.5, "low": up - 0.5, "close": up, "volume": up * 0 + 1}
    assert g(177, q).iloc[-1].tolist() == [100.0, 5.0]        # A 刚创新高；B 的高点在 19 根之前
    assert g(103, q).iloc[-1].tolist() == [5.0, 100.0]
    assert g(133, q).iloc[-1].tolist() == [95.0, -95.0]


def test_conditional_factors(p):
    c, h, low, v = p["close"], p["high"], p["low"], p["volume"]
    pc = c.shift(1)
    # 003：上涨日减去 min(最低, 昨收)，下跌日减去 max(最高, 昨收)
    base = np.minimum(low, pc).where(c > pc, np.maximum(h, pc))
    same(g(3, p), (c - base).rolling(6).sum(), 6)
    same(g(40, p), v.where(c > pc, 0).rolling(26).sum() / v.where(c <= pc, 0).rolling(26).sum() * 100, 26)
    # 049 + 051 = 1，050 = 051 − 049
    same(g(49, p) + g(51, p), g(51, p) * 0 + 1, 13)
    same(g(50, p), g(51, p) - g(49, p), 13)


def test_159_weights_follow_the_report(p):
    c, pc = p["close"], p["close"].shift(1)
    lo, hi = np.minimum(p["low"], pc), np.maximum(p["high"], pc)

    def t(n):
        return (c - lo.rolling(n).sum()) / (hi - lo).rolling(n).sum()
    want = (t(6) * 288 + t(12) * 144 + t(24) * 144) * 100 / (72 + 144 + 288)
    same(g(159, p), want, 30)


def test_missing_bar_gives_nan_not_a_false_branch(p):
    q = {k: v.copy() for k, v in p.items()}
    for k in ("open", "high", "low", "close", "volume"):
        q[k].iloc[400, 0] = np.nan
    for i in (3, 4, 19, 38, 40, 43, 49, 53, 56, 69, 86, 93, 98, 101, 128, 144, 180, 187, 190):
        assert np.isnan(g(i, q).iloc[400, 0]), i


@pytest.mark.parametrize("i", sorted(set(range(1, 192)) - set(gtja191.SKIPPED)))
def test_unit_dependence_is_declared(p, i):
    """一半标的的价格乘以 1000、成交量除以 1000：截面排名变了，就必须在 UNIT_DEPENDENT 里，并写进 notes。"""
    s = pd.Series([1000.0 if n % 2 else 1.0 for n in range(len(ASSETS))], index=list(ASSETS))
    q = dict(p)
    for k in ("open", "high", "low", "close"):
        q[k] = p[k] * s
    q["volume"] = p["volume"] / s
    a, b = (g(i, x).rank(axis=1).to_numpy() for x in (p, q))
    both = np.isfinite(a) & np.isfinite(b)
    moved = np.isfinite(a).sum() != np.isfinite(b).sum() or np.mean(np.abs(a[both] - b[both]) > 1e-9) > 0.02
    assert moved == (i in gtja191.UNIT_DEPENDENT)
    assert (gtja191.UNIT_NOTE in known.KNOWN[f"gtja191_{i:03d}"].notes) == moved


def test_academic_definitions(p):
    c, v = p["close"], p["volume"]
    r = c.pct_change(fill_method=None)
    same(ac("carhart_mom", p), c.shift(21) / c.shift(252) - 1, 252)
    same(ac("high52w", p), c / c.rolling(252).max(), 252)
    same(ac("strev", p), -(c / c.shift(21) - 1), 21)
    same(ac("illiq", p), (r.abs() / (c * v)).rolling(21).mean(), 22)
    mkt = r.mean(axis=1)
    y, x = r["C3"].iloc[-252:], mkt.iloc[-252:]
    assert ac("bab", p)["C3"].iloc[-1] == pytest.approx(-np.polyfit(x, y, 1)[0])


def test_illiq_survives_large_dollar_volume(p):
    """日成交额上百亿时 |收益|/成交额 小于 1e-12，不能被当成 0 或 NaN。"""
    big = {**p, "volume": p["volume"] * 1e12}
    a, b = ac("illiq", p), ac("illiq", big)
    assert b.iloc[30:].notna().all().all()
    assert (a.iloc[30:].rank(axis=1) == b.iloc[30:].rank(axis=1)).all().all()


def test_corr_rewire_matches_pairwise_correlation(p):
    r = p["close"].pct_change(fill_method=None)
    d = (r.iloc[-20:].corr() - r.iloc[-140:-20].corr()).abs().to_numpy().copy()
    np.fill_diagonal(d, np.nan)
    np.testing.assert_allclose(ac("corr_rewire", p).iloc[-1].to_numpy(), -np.nanmean(d, axis=1), rtol=1e-9)
