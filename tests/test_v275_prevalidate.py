"""v2.75 预验证：阈值文件、K 线打乱、参数平原、滚动前推、MCPT、框架的临时策略参数、编排与判定报告。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "research"))
sys.path.insert(0, str(ROOT / "user_data" / "strategies"))

import matrix  # noqa: E402
import MartinLukPullback as M  # noqa: E402
import prevalidate as PV  # noqa: E402

from fwresearch import prevalidate as P  # noqa: E402
from fwresearch.ideas import IdeaBook  # noqa: E402

TH = json.loads(json.dumps(P.EXAMPLE))


def bars(n=500, seed=0, start="2024-01-01", freq="1h"):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.r_[100.0, c[:-1]] * np.exp(rng.normal(0, 0.002, n))
    h = np.maximum(o, c) * np.exp(np.abs(rng.normal(0, 0.004, n)))
    lo = np.minimum(o, c) * np.exp(-np.abs(rng.normal(0, 0.004, n)))
    return pd.DataFrame({"date": pd.date_range(start, periods=n, freq=freq, tz="UTC"), "open": o, "high": h, "low": lo,
                         "close": c, "volume": rng.uniform(1, 10, n)})


# ------------------------------------------------------------------ 阈值
def test_thresholds_example_until_user_file(tmp_path):
    t = P.load_thresholds(tmp_path / "none.json")
    assert t["enforce"] is False and "示例值" in t["label"] and t["values"] == P.EXAMPLE
    f = tmp_path / "fw_prevalidate.json"
    f.write_text(json.dumps({**TH, "set_at": "2026-12-22"}), "utf-8")
    t = P.load_thresholds(f)
    assert t["enforce"] is True and "用户设定" in t["label"]
    for bad in ({**TH, "mcpt": {"n_perm": 5, "max_p": 0.05}}, {**TH, "plateau": {"step_pct": 0.2}},
                {**TH, "walk_forward": {"n_windows": 5, "min_positive_share": 2}}, {**TH, "mcpt": {"n_perm": True, "max_p": 0.05}}):
        f.write_text(json.dumps(bad), "utf-8")
        with pytest.raises(ValueError):
            P.load_thresholds(f)


# ------------------------------------------------------------------ K 线打乱
def test_permute_bars_keeps_distribution_and_breaks_order():
    df = bars()
    p = P.permute_bars(df, np.random.default_rng(1))
    assert p.iloc[0].equals(df.iloc[0])                                     # 起点不动
    assert np.isclose(p["close"].iloc[-1], df["close"].iloc[-1])            # 对数收益之和不变 → 终点相同
    body = lambda d: np.sort(np.log(d["close"] / d["open"]).to_numpy()[1:])  # noqa: E731
    assert np.allclose(body(p), body(df))                                   # K 线实体分布不变
    assert (p["high"] >= p[["open", "close"]].max(axis=1) - 1e-9).all() and (p["low"] <= p[["open", "close"]].min(axis=1) + 1e-9).all()
    assert sorted(p["volume"]) == sorted(df["volume"])
    r0, r1 = np.log(df["close"]).diff().dropna(), np.log(p["close"]).diff().dropna()
    assert not np.allclose(r0.to_numpy(), r1.to_numpy())                   # 顺序被打乱
    assert P.permute_bars(df, np.random.default_rng(1)).equals(p)          # 同一种子可复现


def test_resample_ohlcv():
    d = P.resample_ohlcv(bars(48), "1D")
    src = bars(48)
    assert len(d) == 2 and d["high"].iloc[0] == src["high"].iloc[:24].max() and d["close"].iloc[1] == src["close"].iloc[-1]


def test_permuted_datadir_cuts_holdout_and_rebuilds_higher_timeframes(tmp_path):
    src = tmp_path / "src" / "binance"
    (src / "futures").mkdir(parents=True)
    h = bars(24 * 60)
    h.to_feather(src / "futures" / "BTC_USDT_USDT-1h-futures.feather")
    P.resample_ohlcv(h, "1D").to_feather(src / "futures" / "BTC_USDT_USDT-1d-futures.feather")
    bars(12 * 24 * 60, freq="5min").to_feather(src / "futures" / "BTC_USDT_USDT-5m-futures.feather")
    h.iloc[::8].to_feather(src / "futures" / "BTC_USDT_USDT-8h-mark.feather")
    pd.DataFrame({"date": h["date"].iloc[::8], "open": 1e-4, "high": 1e-4, "low": 1e-4, "close": 1e-4, "volume": 0.0}) \
        .reset_index(drop=True).to_feather(src / "futures" / "BTC_USDT_USDT-8h-funding_rate.feather")
    dst = tmp_path / "dst" / "binance"
    notes = PV.permuted_datadir(src, dst, ["BTC/USDT:USDT", "XRP/USDT:USDT"], "1h", "2024-02-01", seed=3)
    assert any("XRP" in n for n in notes)
    files = {f.name for f in (dst / "futures").iterdir()}
    assert "BTC_USDT_USDT-5m-futures.feather" not in files                 # 更短周期不写
    one = pd.read_feather(dst / "futures" / "BTC_USDT_USDT-1h-futures.feather")
    day = pd.read_feather(dst / "futures" / "BTC_USDT_USDT-1d-futures.feather")
    fr = pd.read_feather(dst / "futures" / "BTC_USDT_USDT-8h-funding_rate.feather")
    cut = pd.Timestamp("2024-02-01", tz="UTC")
    for d in (one, day, fr, pd.read_feather(dst / "futures" / "BTC_USDT_USDT-8h-mark.feather")):
        assert pd.to_datetime(d["date"], utc=True).max() < cut               # 样本外的 K 线不进打乱目录
    assert np.isclose(day["close"].iloc[0], one["close"].iloc[23])          # 日线由打乱后的 1h 合成
    orig = h[h["date"] < cut]
    assert not np.allclose(one["close"].to_numpy(), orig["close"].to_numpy())


# ------------------------------------------------------------------ 三项判断
def test_mcpt_check():
    th = {"n_perm": 100, "max_p": 0.05}
    assert P.mcpt_check(50.0, list(np.linspace(-20, 20, 100)), th)["status"] == P.PASS
    r = P.mcpt_check(5.0, list(np.linspace(-20, 20, 100)), th)
    assert r["status"] == P.FAIL and r["p_value"] > 0.3
    assert P.mcpt_check(50.0, [1.0] * 40, th)["status"] == P.INSUFFICIENT
    assert P.mcpt_check(None, [1.0] * 100, th)["status"] == P.INSUFFICIENT


def test_plateau_points_for_default_strategy():
    spec = {k: {kk: (vv.__name__ if isinstance(vv, type) else vv) for kk, vv in d.items()}
            for k, d in M.MartinLukPullback.regime_params.items()}
    pts = P.plateau_points(spec, 0.2)
    assert pts[0] == {} and len(pts) == 9                                   # 中心 + 4 个数值参数 × 上下
    assert {"support_period": 16} in pts and {"support_period": 24} in pts and {"stop_period": 3} in pts
    assert {"target_r": 2.4} in pts and {"pullback_tol": 0.006} in pts
    assert not any("exit_mode" in p for p in pts)                           # 选项型参数不挪
    edge = P.plateau_points({"x": {"base": 5, "type": "int", "min": 5, "max": 100}}, 0.2)
    assert edge == [{}, {"x": 6}]                                           # 越界的一侧不要


def test_plateau_check():
    th = TH["plateau"]
    mk = lambda c, nb: [{"params": {}, "pnl": c, "status": "ok"}] + [{"params": {"a": i}, "pnl": v, "status": "ok"}  # noqa: E731
                                                                     for i, v in enumerate(nb)]
    assert P.plateau_check(mk(100, [80, 70, 90, 60]), th)["status"] == P.PASS
    r = P.plateau_check(mk(100, [80, 10, 90, 60]), th)                      # 孤峰：有邻居只剩 10%
    assert r["status"] == P.FAIL and r["worst"]["params"] == {"a": 1}
    assert P.plateau_check(mk(-5, [80, 70]), th)["status"] == P.FAIL
    assert P.plateau_check(mk(100, []), th)["status"] == P.INSUFFICIENT
    bad = mk(100, [80, 70])
    bad[1]["status"] = "error"
    assert P.plateau_check(bad, th)["status"] == P.INSUFFICIENT


def _trades(points):
    points = list(points)
    return pd.DataFrame({"time": pd.to_datetime([t for t, _ in points], utc=True), "pnl": [p for _, p in points]})


def test_walk_forward_check_selects_from_the_past_only():
    th = {"n_windows": 4, "min_positive_share": 0.6}
    start, end = pd.Timestamp("2024-01-01"), pd.Timestamp("2024-05-01")
    q = ["2024-01-15", "2024-02-15", "2024-03-15", "2024-04-15"]
    by = {"center": _trades(zip(q, [5, 5, 5, 5])), "a=1": _trades(zip(q, [10, -50, -50, -50]))}
    r = P.walk_forward_check(by, "center", start, end, th)
    # 第 2 段选的是第 1 段最好的 a=1（只看过去），亏 50；之后改回 center
    assert r["chosen"] == ["a=1", "center", "center"] and r["oos_windows"] == [-50, 5, 5] and r["status"] == P.FAIL
    one = P.walk_forward_check({"center": by["center"]}, "center", start, end, th)
    assert one["status"] == P.PASS and "分段一致性" in one["kind"]
    assert P.walk_forward_check({}, "center", start, end, th)["status"] == P.INSUFFICIENT


def test_overall_blocks_only_when_user_set():
    ch = {"mcpt": {"status": P.FAIL}, "plateau": {"status": P.PASS}, "walk_forward": {"status": P.PASS}}
    assert P.overall(ch, False)["blocks"] is False and P.overall(ch, True)["blocks"] is True
    ok = {k: {"status": P.PASS} for k in P.CHECKS}
    assert P.overall(ok, True) == {**P.overall(ok, True), "verdict": P.PASS, "blocks": False}
    assert P.overall({**ok, "mcpt": {"status": P.SKIPPED}}, True)["verdict"] == P.INSUFFICIENT


# ------------------------------------------------------------------ 框架：临时策略参数只在回测里生效
def _strat(runmode="backtest"):
    s = M.MartinLukPullback.__new__(M.MartinLukPullback)
    s.config = {}
    s.dp = SimpleNamespace(runmode=SimpleNamespace(value=runmode))
    return s


def test_strategy_params_apply_only_in_backtest(monkeypatch):
    monkeypatch.setenv("S03_STRATEGY_PARAMS", json.dumps({"support_period": 24, "target_r": 2.4}))
    s = _strat()
    assert s._apply_strategy_params() == {"support_period": 24, "target_r": 2.4}
    assert s.support_period == 24 and s.regime_params["support_period"]["base"] == 24 and s.target_r == 2.4
    assert M.MartinLukPullback.support_period == 20 and M.MartinLukPullback.regime_params["support_period"]["base"] == 20
    live = _strat("dry_run")
    assert live._apply_strategy_params() == {} and live.support_period == 20
    for bad in ({"exit_mode": "V1"}, {"stoploss": -0.1}, {"support_period": 2}, {"support_period": 20.5}):
        monkeypatch.setenv("S03_STRATEGY_PARAMS", json.dumps(bad))
        with pytest.raises(ValueError, match="S03_STRATEGY_PARAMS"):
            _strat()._apply_strategy_params()


def test_research_env_clears_leaked_strategy_params(monkeypatch):
    monkeypatch.setenv("S03_STRATEGY_PARAMS", '{"support_period": 30}')
    assert matrix.research_env("base")["S03_STRATEGY_PARAMS"] == ""
    assert json.loads(matrix.research_env("base", None, {"support_period": 24})["S03_STRATEGY_PARAMS"]) == {"support_period": 24}


def test_trial_key_counts_each_parameter_set():
    req = {"strategy": "S", "strategy_file_sha": "x", "research_params": {}}
    fp = {"config": "c"}
    k0 = matrix.trial_key("base", req, fp)
    assert matrix.trial_key("base", req, fp, None) == k0 == matrix.trial_key("base", req, fp, {})
    assert matrix.trial_key("base", req, fp, {"support_period": 24}) not in (k0, matrix.trial_key("base", req, fp, {"support_period": 16}))


# ------------------------------------------------------------------ 编排（不跑真 freqtrade）
def _fake_run(pnls: dict):
    def run_freqtrade(variant, timerange, pairs, outdir, strategy_params=None, datadir=None, detail=True):
        key = "center" if not strategy_params else ",".join(f"{k}={v}" for k, v in sorted(strategy_params.items()))
        if datadir:
            key = "perm"
        v = pnls.get(key, 1.0)
        if callable(v):
            v = v()
        dates = pd.date_range("2022-02-01", "2024-05-01", periods=40, tz="UTC")
        return {"status": "ok"}, pd.DataFrame({"close_date": dates, "profit_abs": np.full(40, v / 40)})
    return run_freqtrade


def _setup(monkeypatch, tmp_path, pnls, spec=None):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(matrix, "IDEAS", tmp_path / "ideas.jsonl")
    monkeypatch.setattr(matrix, "RES", tmp_path / "results")
    monkeypatch.setattr(matrix, "fingerprint", lambda: {"id": "fp1", "config": "c"})
    monkeypatch.setattr(matrix, "timeframe_detail", lambda: None)
    monkeypatch.setattr(matrix, "exchange_and_pairs", lambda: ("binance", ["BTC/USDT:USDT"]))
    monkeypatch.setattr(matrix, "strategy_requirements", lambda: {
        "strategy": "S", "strategy_file_sha": "x", "research_params": {}, "timeframe": "1h",
        "regime_params": spec if spec is not None else {"n": {"base": 20, "type": "int", "min": 5, "max": 100}}})
    monkeypatch.setattr(matrix, "run_freqtrade", _fake_run(pnls))
    book = IdeaBook(tmp_path / "ideas.jsonl")
    iid = book.add("测试想法", "假设写在这里", "机制写在这里", "证伪条件写在这里", "human").id
    return book, iid


def test_run_requires_registered_holdout(monkeypatch, tmp_path):
    _, iid = _setup(monkeypatch, tmp_path, {})
    with pytest.raises(SystemExit, match="样本外起点"):
        PV.run(matrix, iid, ["plateau"], "20220101")


def test_run_plateau_and_walk_forward_records_trials(monkeypatch, tmp_path):
    book, iid = _setup(monkeypatch, tmp_path, {"center": 100.0, "n=16": 80.0, "n=24": 70.0})
    book.set_holdout(iid, "2024-06-01")
    res = PV.run(matrix, iid, ["plateau", "walk_forward"], "20220101", thresholds_path=str(tmp_path / "none.json"))
    assert res["timerange"] == "20220101-20240601"
    assert res["checks"]["plateau"]["status"] == P.PASS and res["checks"]["walk_forward"]["status"] == P.PASS
    assert res["checks"]["mcpt"]["status"] == P.SKIPPED
    o = res["overall"]
    assert o["verdict"] == P.INSUFFICIENT and o["blocks"] is False and "仅报告" in o["mode"]
    it = IdeaBook(tmp_path / "ideas.jsonl").get(iid)
    assert it.n_configs() == 3                                              # 3 组参数 = 3 次尝试
    assert any(e["kind"] == "prevalidate" for e in it.evidence)
    assert (tmp_path / "results" / "prevalidate" / iid / "latest.json").exists()
    md = Path(res["paths"]["markdown"]).read_text("utf-8")
    assert "参数平原：通过" in md and "示例值" in md


def test_run_mcpt_blocks_when_user_thresholds_say_fail(monkeypatch, tmp_path):
    rng = np.random.default_rng(0)
    book, iid = _setup(monkeypatch, tmp_path, {"center": 1.0, "perm": lambda: float(rng.normal(5, 1))}, spec={})
    book.set_holdout(iid, "2024-06-01")
    src = tmp_path / "user_data" / "data" / "binance" / "futures"
    src.mkdir(parents=True)
    bars(24 * 30, start="2024-01-01").to_feather(src / "BTC_USDT_USDT-1h-futures.feather")
    th = tmp_path / "fw_prevalidate.json"
    th.write_text(json.dumps({**TH, "mcpt": {"n_perm": 10, "max_p": 0.1}}), "utf-8")
    res = PV.run(matrix, iid, ["mcpt"], "20220101", thresholds_path=str(th))
    m = res["checks"]["mcpt"]
    assert m["status"] == P.FAIL and m["n_perm"] == 10 and m["p_value"] == 1.0   # 打乱后都比真实好
    assert res["overall"]["blocks"] is True and "关卡" in res["overall"]["mode"]
    log = Path(m["log"])
    assert len(log.read_text("utf-8").splitlines()) == 10
    assert not list((tmp_path / "results" / "prevalidate" / iid).glob("mcpt-data-*"))   # 打乱目录用完即删
    it = IdeaBook(tmp_path / "ideas.jsonl").get(iid)
    assert it.n_configs() == 1                                              # 打乱回测不算新的参数组合
    # 再跑一次：接着已有的记录，不重复回测
    monkeypatch.setattr(matrix, "run_freqtrade", _fake_run({"center": 1.0, "perm": lambda: pytest.fail("不应重跑")}))
    res2 = PV.run(matrix, iid, ["mcpt"], "20220101", thresholds_path=str(th))
    assert res2["checks"]["mcpt"]["n_perm"] == 10


def test_n_perm_option_cannot_lower_the_threshold(monkeypatch, tmp_path):
    book, iid = _setup(monkeypatch, tmp_path, {"center": 1.0, "perm": 0.0}, spec={})
    book.set_holdout(iid, "2024-06-01")
    src = tmp_path / "user_data" / "data" / "binance" / "futures"
    src.mkdir(parents=True)
    bars(24 * 30).to_feather(src / "BTC_USDT_USDT-1h-futures.feather")
    th = tmp_path / "fw_prevalidate.json"
    th.write_text(json.dumps({**TH, "mcpt": {"n_perm": 12, "max_p": 0.1}}), "utf-8")
    res = PV.run(matrix, iid, ["mcpt"], "20220101", n_perm=5, thresholds_path=str(th))
    assert res["checks"]["mcpt"]["n_perm"] == 12


def test_unknown_check_rejected(monkeypatch, tmp_path):
    book, iid = _setup(monkeypatch, tmp_path, {})
    book.set_holdout(iid, "2024-06-01")
    with pytest.raises(SystemExit, match="未知的检查"):
        PV.run(matrix, iid, ["mcpt", "hyperopt"], "20220101")


# ------------------------------------------------------------------ 判定报告只显示
def test_verdict_shows_prevalidate_without_changing_it(tmp_path):
    from fwresearch.__main__ import prevalidate_summary
    from fwresearch.report import verdict_md  # noqa: F401  确认可导入

    assert prevalidate_summary(tmp_path / "none.json", "fp1")["verdict"] == "未运行"
    f = tmp_path / "latest.json"
    f.write_text(json.dumps({"fingerprint": "fp0", "overall": {"verdict": P.FAIL, "mode": "关卡"},
                             "checks": {"mcpt": {"status": P.FAIL}}}, ensure_ascii=False), "utf-8")
    s = prevalidate_summary(f, "fp1")
    assert s["verdict"] == P.FAIL and s["checks"] == {"mcpt": P.FAIL} and s["stale"] is True
