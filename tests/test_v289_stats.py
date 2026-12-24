"""v2.89：统计检验跟进上游修复（无法计算时只给原因，离散度为 0 时 Sharpe 记为 0）。"""
import numpy as np
import pandas as pd
import pytest

from fwresearch import report, stats


@pytest.mark.parametrize("r", [[0.5] * 10, [-0.3] * 10, [0.0] * 10])
def test_identical_results_have_no_sharpe(r):
    b = stats.bootstrap_sharpe_ci(r)
    assert b["observed_sharpe"] == b["ci_lower"] == b["ci_upper"] == 0
    assert set(stats.monte_carlo_permutation(r)) == {"error"}


@pytest.mark.parametrize("r", [[1, 1], [-200, 1, 2], [-300, 1, 1, 1], [150, -120, -90, 100]])
def test_undefined_path_returns_only_an_error(r):
    assert set(stats.monte_carlo_permutation(r)) == {"error"}


def test_only_a_shuffled_path_breaks():
    """实际顺序没有跌破零，但某些随机顺序会：同样不给 p 值。"""
    got = stats.monte_carlo_permutation([150, 100, -120, -90, 5])
    assert "随机路径" in got["error"]


def test_normal_input_matches_plain_formula():
    r = np.random.default_rng(1).normal(0.2, 1, 80)
    assert stats.bootstrap_sharpe_ci(r)["observed_sharpe"] == round(float(r.mean() / r.std()), 4)
    m = stats.monte_carlo_permutation(r, n_sim=100)
    eq = np.concatenate(([1.0], 1 + np.cumsum(r * 0.005)))
    x = np.diff(eq) / eq[:-1]
    assert m["actual_sharpe"] == pytest.approx(x.mean() / x.std() * 252 ** 0.5, abs=1e-4)
    assert 0 <= m["p_value_sharpe"] <= 1


def test_report_says_why_it_was_not_computed():
    t = pd.date_range("2023-01-01", periods=60, freq="7D", tz="UTC")
    res = stats.evaluate_trades(pd.DataFrame({"R": [0.5] * 60, "time": t}))
    assert "Monte Carlo 排列：没有计算（每笔结果相同" in report.stats_md(res)
