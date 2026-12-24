"""v2.94 入场信号检验：误报率、检出能力、样本外截断、登记与报告。合成数据，不联网、不跑回测。"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "research"))
import entry_signal as ES  # noqa: E402
import matrix  # noqa: E402

from fwresearch import entry_signal as E  # noqa: E402
from fwresearch.ideas import IdeaBook  # noqa: E402


def market(seed, kind="rand", edge=0.0, n=6 * 500, pairs=3, drift=0.0004):
    """4 小时线、强相关的几个币。edge：信号之后 3 天内额外上涨的比例。"""
    rng = np.random.default_rng(seed)
    common, when = rng.normal(drift, 0.01, n), rng.random(n) < 0.012
    out = {}
    for p in range(pairs):
        r = common + rng.normal(0, 0.006, n)
        c = pd.Series(np.cumsum(r))
        s = {"rand": when, "breakout": (c >= c.rolling(60).max().shift(1)).to_numpy(),
             "dip": (c <= c.rolling(60).min().shift(1)).to_numpy()}[kind].copy()
        for i in np.flatnonzero(s) if edge else ():
            r[i + 1:i + 19] += edge / 18
        px = 100 * np.exp(np.r_[0, np.cumsum(r)[:-1]])               # 第 i+1 根开盘含第 i 根涨跌
        out[f"C{p}"] = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC"), "open": px,
                                     "enter_long": s.astype(int), "enter_short": 0})
    return out


def test_breakout_and_dip_signals_on_random_walk_are_not_flagged():
    """只和同月比时，这两类信号在随机游走上几乎必然被误判；整段对照不会。"""
    for kind in ("breakout", "dip"):
        got = [E.entry_signal_test(market(s, kind), "4h", n_perm=200, seed=s)["status"] for s in range(40)]
        assert sum(g != E.UNCLEAR for g in got) <= 6, (kind, got)


def test_real_edge_is_found_and_reverse_edge_is_worse():
    good = E.entry_signal_test(market(1, edge=0.05), "4h", n_perm=500)
    assert good["status"] == E.BETTER and good["horizons"]["3"]["status"] == E.BETTER
    assert good["horizons"]["3"]["excess_pct"] == pytest.approx(5, abs=1.5)
    assert E.entry_signal_test(market(1, edge=-0.05), "4h", n_perm=500)["status"] == E.WORSE


def test_market_drift_alone_is_not_an_edge():
    r = E.entry_signal_test(market(3, drift=0.001), "4h", n_perm=500)
    assert r["horizons"]["14"]["mean_return_pct"] > 3 and r["status"] == E.UNCLEAR


def test_entry_is_next_open_runs_collapse_and_conflicts_drop():
    n = 24 * 400
    px = np.full(n, 100.0)
    px[11:] = 110.0                                                   # 信号在第 10 根，入场价是第 11 根开盘
    d = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC"), "open": px, "enter_long": 0,
                      "enter_short": 0})
    d.loc[10:14, "enter_long"] = 1                                    # 连续 5 根 = 1 次
    d.loc[100, ["enter_long", "enter_short"]] = 1                     # 同时多空：不算
    d.loc[200, "enter_short"] = 1
    r = E.entry_signal_test({"A": d}, "1h", n_perm=50)
    assert (r["n_long"], r["n_short"]) == (1, 1) and r["status"] == E.INSUFFICIENT and "2 次入场" in r["reason"]
    assert r["horizons"]["1"]["mean_return_pct"] == 0                 # 没有吃到信号 K 线自己的涨幅


def test_short_history_pairs_are_excluded_and_named():
    m = market(1, edge=0.05)
    m["NEW"] = m["C0"].tail(6 * 60).reset_index(drop=True)
    r = E.entry_signal_test(m, "4h", n_perm=200)
    assert r["short_history"] == ["NEW"] and r["n_pairs"] == 3
    assert E.entry_signal_test({}, "4h")["status"] == E.INSUFFICIENT


# ------------------------------------------------------------------ 编排
def bars(freq, n, start="2024-05-20"):
    return pd.DataFrame({"date": pd.date_range(start, periods=n, freq=freq, tz="UTC"), "open": 1.0, "high": 1.0, "low": 1.0,
                         "close": 1.0, "volume": 1.0})


def test_truncated_datadir_holds_nothing_from_holdout(tmp_path):
    src = tmp_path / "src"
    (src / "futures").mkdir(parents=True)
    for name, freq in (("1h-futures", "1h"), ("1h-mark", "1h"), ("1d-futures", "1D"), ("1w-futures", "7D"), ("5m-futures", "5min"),
                       ("1h-funding_rate", "8h")):
        bars(freq, 600).to_feather(src / "futures" / f"BTC_USDT_USDT-{name}.feather")
    assert ES.truncated_datadir(src, tmp_path / "dst", "1h", "2024-06-01") == 5
    cut = pd.Timestamp("2024-06-01", tz="UTC")
    last = {f.stem.split("-", 1)[1]: pd.read_feather(f)["date"].max() for f in (tmp_path / "dst" / "futures").iterdir()}
    assert "5m-futures" not in last                                    # 比基础周期短的不需要
    assert last["1h-futures"] == cut - pd.Timedelta("1h") and last["1d-futures"] == cut - pd.Timedelta("1D")
    assert last["1w-futures"] == pd.Timestamp("2024-05-20", tz="UTC")  # 05-27 那根周线跨过起点，整根去掉
    assert last["1h-funding_rate"] < cut


@pytest.fixture
def lab(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    book = IdeaBook(tmp_path / "ideas.jsonl")
    iid = book.add("入场信号测试", "突破之后继续上涨的概率更高", "追涨资金推动价格延续", "和随机入场没有差别就放弃", "agent").id
    src = tmp_path / "user_data/data/okx/futures"
    src.mkdir(parents=True)
    bars("1h", 24 * 30).to_feather(src / "BTC_USDT_USDT-1h-futures.feather")
    monkeypatch.setattr(matrix, "IDEAS", tmp_path / "ideas.jsonl")
    monkeypatch.setattr(matrix, "fingerprint", lambda: {"id": "fp1"})
    monkeypatch.setattr(matrix, "strategy_requirements", lambda: {"strategy": "S", "timeframe": "1h", "risk_params": {}})
    monkeypatch.setattr(matrix, "trial_key", lambda *a, **k: "k1")
    monkeypatch.setattr(matrix, "exchange_and_pairs", lambda: ("okx", ["BTC/USDT:USDT"]))
    return book, iid


def test_run_refuses_without_holdout_or_inside_it(lab, monkeypatch):
    book, iid = lab
    monkeypatch.setattr(ES, "collect", lambda *a: pytest.fail("不应取信号"))
    with pytest.raises(SystemExit, match="样本外起点"):
        ES.run(matrix, iid, "20220101")
    book.set_holdout(iid, "2024-06-01")
    with pytest.raises(SystemExit, match="不早于"):
        ES.run(matrix, iid, "20240601")
    assert not book.get(iid).backtests


def test_run_reads_only_truncated_data_records_trial_and_reports(lab, monkeypatch):
    book, iid = lab
    book.set_holdout(iid, "2024-06-01")
    seen = {}

    def collect(m, timerange, datadir, out):
        df = pd.read_feather(datadir / "futures" / "BTC_USDT_USDT-1h-futures.feather")
        seen.update(timerange=timerange, last=df["date"].max(), dir=datadir)
        return market(1, edge=0.05), None
    monkeypatch.setattr(ES, "collect", collect)
    monkeypatch.setattr(ES, "_tf_minutes", lambda tf: 240 if tf == "1h" else 60)     # 合成信号是 4 小时线
    res = ES.run(matrix, iid, "20220101")
    assert seen["timerange"] == "20220101-20240601" and seen["last"] < pd.Timestamp("2024-06-01", tz="UTC")
    assert not seen["dir"].exists()                                                 # 临时行情用完即删
    it = book.get(iid)
    assert it.n_configs() == 1 and it.backtests[0]["source"] == "entry-signal"
    ev, = [e for e in it.evidence if e["kind"] == "entry_signal"]
    assert ev["verdict"] is None                                                    # 只报告
    assert json.loads(Path(res["paths"]["json"]).read_text("utf-8"))["result"]["status"] == E.BETTER
    md = Path(res["paths"]["markdown"]).read_text("utf-8")
    assert "只报告" in md and "示例值" in md and "没有扣手续费" in md


def test_child_uses_base_environment_and_given_datadir(monkeypatch, tmp_path):
    calls = []

    def fake(cmd, env, **kw):
        calls.append((cmd, env))
        return type("R", (), {"returncode": 1, "stderr": "boom"})()
    monkeypatch.setenv("S03_STRATEGY_PARAMS", "leak")
    monkeypatch.setattr(ES.subprocess, "run", fake)
    monkeypatch.setattr(matrix, "config_args", lambda: ["-c", "x.json"])
    monkeypatch.setattr(matrix, "strategy_args", lambda: ["--strategy", "S"])
    assert ES.collect(matrix, "20220101-20240601", tmp_path / "d", tmp_path / "o") == ({}, "boom")
    cmd, envv = calls[0]
    assert cmd[cmd.index("--datadir") + 1] == str(tmp_path / "d") and envv["S03_STRATEGY_PARAMS"] == ""
