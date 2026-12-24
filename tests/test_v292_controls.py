"""v2.92：同等持仓对照与样本外段重复使用提示。两者都只报告，不改变上线判定。"""
import json

import numpy as np
import pandas as pd
import pytest

from fwresearch import exposure, report
from fwresearch.ideas import IdeaBook
from tests.test_fwresearch import trades as r_trades
from tests.test_fwresearch import verdict_fixture

START, END = "2022-01-01", "2024-01-01"
DAYS = pd.date_range(START, END, freq="1D", tz="UTC")


def price(step):
    """每天涨跌 step（可以是数组）的开盘价。"""
    return pd.Series(100 * np.cumprod(1 + np.broadcast_to(step, len(DAYS))), index=DAYS)


def book_trades(px, spans, short=False, exposure_=10.0, cost=0.0):
    """按价格序列造交易：名义 ÷ 风险 = exposure_，R = 方向 × 暴露 × 涨跌 − cost。"""
    rows = []
    for a, b in spans:
        r = (-1 if short else 1) * exposure_ * (px.iloc[b] / px.iloc[a] - 1) - cost
        rows.append({"coin": "BTC", "entry_time": DAYS[a], "time": DAYS[b], "R": r, "notional": 1000 * exposure_,
                     "risk": 1000.0, "is_short": short})
    return pd.DataFrame(rows)


def noisy(seed=0, drift=0.002):
    return np.random.default_rng(seed).normal(drift, 0.02, len(DAYS))


def test_always_long_equals_the_control():
    """一直拿着多单：牛市里赚很多，但和对照几乎一样，不能算择时优势。"""
    px = price(noisy())
    got = exposure.exposure_control(book_trades(px, [(i, i + 7) for i in range(0, 721, 7)]), {"BTC": px}, None, START, END)
    assert got["strategy_R"] > 5 and got["status"] == exposure.UNCLEAR
    assert got["avg_exposure"]["BTC"] == pytest.approx(10 * 103 * 7 / 730, abs=1e-3)
    assert got["control_R"] == pytest.approx(got["strategy_R"], rel=0.1) and got["no_funding"] == ["BTC"]


@pytest.mark.parametrize("skill,expect", [(1, exposure.BETTER), (-1, exposure.WORSE)])
def test_timing_is_separated_from_exposure(skill, expect):
    """市场原地踏步，策略只在上涨周（或下跌周）持有多单。"""
    up = np.tile(np.r_[np.full(7, 0.01), np.full(7, 1 / 1.01 - 1)], 60)[:len(DAYS)]
    px = price(up)
    first = 13 if skill > 0 else 6                                     # 第 13 天起连涨 7 天，第 6 天起连跌 7 天
    spans = [(i, i + 7) for i in range(first, 700, 14)]
    got = exposure.exposure_control(book_trades(px, spans), {"BTC": px}, None, START, END)
    assert got["status"] == expect and got["avg_exposure"]["BTC"] > 0


def test_weekly_strategy_total_is_the_real_total_and_short_sign():
    px = price(noisy(1, -0.002))
    df = book_trades(px, [(3, 40), (50, 51), (60, 300), (400, 730)], short=True, cost=0.3)
    got = exposure.exposure_control(df, {"BTC": px}, None, START, END)
    assert got["strategy_R"] == pytest.approx(df["R"].sum(), abs=0.01)
    assert got["avg_exposure"]["BTC"] < 0 < got["control_R"]           # 熊市里一直做空，对照也赚钱


def test_control_pays_funding_and_starts_at_listing():
    px = price(0.0)
    late = px[px.index >= DAYS[300]]
    df = book_trades(px, [(300, 730)])
    fr = pd.Series(0.001, index=DAYS)
    got = exposure.exposure_control(df, {"BTC": late}, {"BTC": fr}, START, END)
    assert got["avg_exposure"]["BTC"] == 10.0                          # 只按上市后的时间平均
    assert got["control_R"] == pytest.approx(-0.001 * 430 * 10, abs=0.01) and got["no_funding"] == []


def test_not_computed_gives_a_reason():
    px = price(noisy())
    df = book_trades(px, [(i, i + 7) for i in range(0, 700, 7)])
    f = exposure.exposure_control
    assert "缺少列" in f(df.drop(columns="notional"), {"BTC": px})["error"]
    assert "没有日线" in f(df, {})["error"]
    assert "未知" in f(df.assign(risk=np.nan), {"BTC": px})["error"]
    assert "没有交易" in f(df.iloc[:0], {"BTC": px})["error"]
    assert "周" in f(df.iloc[:3], {"BTC": px}, None, START, "2022-02-01")["error"]
    assert "晚于第一笔" in f(df, {"BTC": px.iloc[30:]}, None, START, END)["error"]
    assert "没有计算" in "\n".join(report._exposure_md(exposure.report(df, "", [])))


def write_market(d, px):
    d.mkdir(parents=True)
    pd.DataFrame({"date": px.index, "open": px.to_numpy()}).to_feather(d / "BTC_USDT_USDT-1d-futures.feather")
    pd.DataFrame({"date": px.index, "open": 0.0001}).to_feather(d / "BTC_USDT_USDT-8h-funding_rate.feather")


def test_verdict_reports_both_without_changing_the_result(tmp_path):
    it, root, run, cli = verdict_fixture(tmp_path, [])
    base = r_trades(0.4, 300).assign(coin="BTC", notional=1000.0, risk=100.0, is_short=False)
    run("base", base)
    before = json.loads(cli().stdout)
    assert "没有给行情数据目录" in before["exposure_control"]["error"] and before["holdout_seen_by"] == []
    man = json.loads((root / "manifest.json").read_text("utf-8"))
    (root / "manifest.json").write_text(json.dumps({**man, "pairs": ["BTC/USDT:USDT"]}))
    days = pd.date_range("2021-12-01", "2024-08-01", freq="1D", tz="UTC")
    write_market(tmp_path / "data", pd.Series(100.0, index=days))
    r = cli("--data-dir", str(tmp_path / "data"))
    after = json.loads(r.stdout)
    assert after["verdict"] == before["verdict"] == "通过" and after["failed"] == [], r.stderr
    assert after["exposure_control"]["all"] == exposure.BETTER         # 价格不动：赚的全是择时
    md = max((tmp_path / "lab").glob("verdict-*.md")).read_text("utf-8")
    assert "同等持仓对照" in md and "样本外段：" in md and "没有其他想法用过" in md


# ------------------------------------------------------------------ 样本外段重复使用
def idea(book):
    return book.add("测试想法", "某因子预测收益", "资金拥挤", "样本外不显著", "human").id


@pytest.mark.parametrize("info,key", [
    ({"timerange": "20220101-20250101"}, "prior"), ({"timerange": "20220101-"}, "prior"), ({"job": "BTC-2024-base"}, "prior"),
    ({"timerange": "20220101-20240601"}, None), ({"job": "BTC-2023-base"}, None),       # 只用了开发段
    ({"variant": "base"}, "unknown"), ({"timerange": "坏-数据"}, "unknown"),
])
def test_reuse_by_a_rejected_idea_is_seen(tmp_path, info, key):
    book = IdeaBook(tmp_path / "i.jsonl")
    old, new = idea(book), idea(book)
    book.record_backtest(old, info)
    book.move(old, "rejected", "样本外不好")
    book.set_holdout(new, "2024-06-01")
    got = book.holdout_reuse(new)
    assert {k: got[k] for k in ("prior", "later", "unknown")} == {k: [old] if k == key else [] for k in ("prior", "later", "unknown")}


def test_later_use_and_own_runs(tmp_path):
    book = IdeaBook(tmp_path / "i.jsonl")
    a, b = idea(book), idea(book)
    assert "error" in book.holdout_reuse(a)
    book.set_holdout(a, "2024-06-01")
    for x in (a, b):
        book.record_backtest(x, {"timerange": "20220101-20250101"})
    got = book.holdout_reuse(a)
    assert got["prior"] == [] and got["later"] == [b]
    assert "多次尝试" in "\n".join(report._reuse_md(got))


def test_registering_a_seen_holdout_warns_but_is_accepted(tmp_path, capsys):
    from fwresearch.__main__ import main

    p = tmp_path / "i.jsonl"
    book = IdeaBook(p)
    old, new = idea(book), idea(book)
    book.record_backtest(old, {"timerange": "20220101-20250101"})
    assert main(["idea", "holdout", "--file", str(p), "--id", new, "--start", "2024-06-01"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert old in out["warning"] and out["holdout_start"] == "2024-06-01"
