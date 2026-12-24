"""v2.74 因子真值表：Alpha158 / Alpha101 / Hyper-Alpha-Arena 已知因子库、技术指标、换皮检测、CLI。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from fwresearch.factors import evaluate, known, redundancy, ta, zoo
from tests.test_fwresearch import _write_hl_csv, panel

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------ 库的组成
def test_library_sizes_and_ids():
    assert {k: len(v) for k, v in known.LIBRARIES.items()} == {"alpha158": 158, "alpha101": 82, "haa": 82,
                                                                 "gtja191": 185, "academic": 7}
    assert len(known.KNOWN) == 514 and not set(known.KNOWN) & set(zoo.REGISTRY)
    # 没收录的都写明了原因：HAA 4 个缺数据，Alpha101 19 个需要行业或市值
    assert sum(k.startswith("haa_") for k in known.SKIPPED) == 4
    assert sum(k.startswith("alpha101_") for k in known.SKIPPED) == 19
    assert not set(known.SKIPPED) & set(known.KNOWN)
    assert 82 + 19 == 101 and 82 + 4 == 86
    with pytest.raises(ValueError, match="未知的因子库"):
        known.library(["alpha191"])


@pytest.mark.parametrize("fid", sorted(known.KNOWN))
def test_every_known_factor_is_lookahead_free(fid):
    p = panel(320, assets=("BTC", "ETH", "SOL", "BNB", "HYPE", "XRP"))
    f = known.KNOWN[fid]
    assert evaluate.truncation_safe(f, p, 260), f"{fid} 看到了未来数据"
    v = zoo.compute(f, p)
    assert v.shape == p["close"].shape and not np.isinf(v.to_numpy()).any()
    if f.id != "alpha101_084":                                    # SignedPower 的指数在小样本里常为 0 → 允许常数
        assert v.notna().to_numpy().sum() > 0, f"{fid} 全是 NaN"


def test_known_matches_existing_definitions():
    p = panel(200)
    same = {"alpha158_roc5": "q158_roc5", "alpha158_rsv20": "q158_rsv20", "alpha158_kmid": "q158_kmid",
            "alpha101_012": "a101_012", "alpha101_006": "a101_006", "alpha101_009": "a101_009"}
    for k, z in same.items():
        a, b = zoo.compute(known.KNOWN[k], p), zoo.compute(zoo.REGISTRY[z], p)
        assert np.allclose(a.to_numpy(), b.to_numpy(), equal_nan=True, atol=1e-6), k
    # Qlib 的 IdxMax 从 1 计数；HAA 的 TS_ARGMAX 是“距最高点几根”，0 = 当前
    h = known.KNOWN["haa_bars_from_high"].compute(p)
    assert h.min().min() >= 0 and h.max().max() <= 19


def test_nan_comparisons_stay_nan():
    a = pd.DataFrame({"x": [1.0, np.nan, 3.0]})
    b = pd.DataFrame({"x": [2.0, 2.0, np.nan]})
    assert known.lt(a, b)["x"].tolist()[0] == 1.0 and known.lt(a, b)["x"].isna().tolist() == [False, True, True]


# ------------------------------------------------------------------ 技术指标对照 pandas_ta
def test_ta_matches_pandas_ta():
    pta = pytest.importorskip("pandas_ta")
    p = panel(400, assets=("BTC",))
    h, l, c, v = (p[k]["BTC"] for k in ("high", "low", "close", "volume"))
    H, L, C, V = (p[k][["BTC"]] for k in ("high", "low", "close", "volume"))
    tail = slice(250, None)                                         # 跳过初值差异（EMA / RMA 起点不同）

    def eq(ours, theirs, tol=1e-4):
        theirs = theirs.reindex(ours.index)                         # pandas_ta 的部分指标会去掉开头的 NaN 行
        a, b = ours["BTC"].iloc[tail].to_numpy(float), theirs.iloc[tail].to_numpy(float)
        assert np.allclose(a, b, rtol=tol, atol=tol, equal_nan=True), (a[:3], b[:3])

    eq(ta.rsi(C, 14), pta.rsi(c, 14))
    eq(ta.atr(H, L, C, 14), pta.atr(h, l, c, 14))
    adx, pdi, mdi = ta.dmi(H, L, C, 14)
    ref = pta.adx(h, l, c, 14)
    eq(pdi, ref.iloc[:, 1], 1e-4)
    eq(mdi, ref.iloc[:, 2], 1e-4)
    eq(adx, ref.iloc[:, 0], 1e-3)
    eq(ta.cci(H, L, C, 20), pta.cci(h, l, c, 20))
    eq(ta.willr(H, L, C, 14), pta.willr(h, l, c, 14))
    eq(ta.mfi(H, L, C, V, 14), pta.mfi(h, l, c, v, 14))
    eq(ta.cmf(H, L, C, V, 20), pta.cmf(h, l, c, v, length=20))
    eq(ta.ppo(C, 12, 26), pta.ppo(c, 12, 26).iloc[:, 0])
    eq(ta.trix(C, 15), pta.trix(c, 15).iloc[:, 0], 1e-4)
    lo, mid, up = ta.bbands(C, 20)
    bb = pta.bbands(c, 20)
    eq(lo, bb.iloc[:, 0])
    eq(up, bb.iloc[:, 2])
    k, d = ta.stoch(H, L, C)
    st = pta.stoch(h, l, c)
    eq(k, st.iloc[:, 0])
    eq(d, st.iloc[:, 1])
    au, ad_ = ta.aroon(H, L, 25)
    ar = pta.aroon(h, l, 25)
    eq(au, ar.iloc[:, 1])
    eq(ad_, ar.iloc[:, 0])
    eq(ta.wma(C, 14), pta.wma(c, 14))
    eq(ta.hma(C, 20), pta.hma(c, 20), 1e-4)
    eq(ta.ema(C, 20), pta.ema(c, 20), 1e-4)
    eq(ta.tema(C, 20), pta.tema(c, 20), 1e-4)
    eq(ta.dema(C, 20), pta.dema(c, 20), 1e-4)
    eq(ta.kama(C, 20), pta.kama(c, 20), 1e-3)
    eq(ta.natr(H, L, C, 14), pta.natr(h, l, c, 14))
    eq(ta.obv(C, V), pta.obv(c, v))
    eq(ta.ad(H, L, C, V), pta.ad(h, l, c, v))
    eq(ta.true_range(H, L, C), pta.true_range(h, l, c))
    eq(ta.roc(C, 5), pta.roc(c, 5))
    m, s, hist = ta.macd(C)
    mc = pta.macd(c)
    eq(hist, mc.iloc[:, 1])
    eq(s, mc.iloc[:, 2])


# ------------------------------------------------------------------ 换皮检测
def _cs_panel(n=300, k=12, seed=1):
    return panel(n, assets=tuple(f"C{i}" for i in range(k)), seed=seed)


def test_redundancy_flags_a_reskinned_factor_and_passes_noise():
    p = _cs_panel()
    rng = np.random.default_rng(3)
    roc = known.KNOWN["alpha158_roc5"].compute(p)
    reskin = zoo.Factor("my_reskin", "x", "3*Ref(close,5)/close+噪声", lambda q: 3 * roc + rng.normal(0, 0.001, roc.shape))
    noise_df = pd.DataFrame(rng.normal(size=roc.shape), index=roc.index, columns=roc.columns)
    noise = zoo.Factor("my_noise", "x", "随机数", lambda q: noise_df)
    res = evaluate.evaluate(p, [reskin, noise], mode="cross_section", known=known.library(["alpha158"]))
    rows = {r["id"]: r for r in res["table"]}
    assert rows["my_reskin"]["dup_flag"] and rows["my_reskin"]["dup_corr"] > 0.95
    assert rows["my_reskin"]["dup_of"].startswith("alpha158_roc") or rows["my_reskin"]["dup_of"] == "alpha158_beta5"
    assert not rows["my_noise"]["dup_flag"] and abs(rows["my_noise"]["dup_corr"]) < 0.3
    r = res["redundancy"]
    assert r["threshold"] == 0.7 and "示例值" in r["label"] and r["n_flagged"] == 1 and r["n_known"] == 158


def test_redundancy_excludes_self_and_respects_threshold():
    p = _cs_panel()
    f = known.KNOWN["alpha158_roc20"]
    res = evaluate.evaluate(p, [f], mode="cross_section", known=[f], dup_threshold=0.5)
    row = res["table"][0]
    assert row["dup_of"] is None and row["dup_flag"] is False         # 只和自己比 → 没有对照
    res = evaluate.evaluate(p, [f], mode="cross_section", known=known.library(["alpha158"]), dup_threshold=0.99)
    assert res["redundancy"]["threshold"] == 0.99
    assert res["table"][0]["dup_of"] != "alpha158_roc20"


def test_redundancy_time_series_mode():
    p = panel(300, assets=("BTC", "ETH"))
    f = zoo.Factor("ma_copy", "x", "Mean(close,20)/close", lambda q: 2 * known.KNOWN["alpha158_ma20"].compute(q))
    res = evaluate.evaluate(p, [f], mode="time_series", known=known.library(["alpha158"]))
    assert res["table"][0]["dup_of"] == "alpha158_ma20" and res["table"][0]["dup_corr"] > 0.99


def test_similarity_needs_enough_rows():
    a = np.arange(30, dtype=np.float32).reshape(5, 6)
    assert redundancy.similarity(a, a, "cross_section") is None      # 只有 5 个时间点 < 20
    b = np.tile(np.arange(6, dtype=np.float32), (30, 1))
    assert redundancy.similarity(b, b, "cross_section") == pytest.approx(1.0)
    assert redundancy.similarity(b, -b, "cross_section") == pytest.approx(-1.0)


def test_no_dup_check_keeps_old_table_shape():
    p = _cs_panel()
    res = evaluate.evaluate(p, [zoo.REGISTRY["q158_roc5"]], mode="cross_section")
    assert res["redundancy"] is None and "dup_flag" not in res["table"][0]


# ------------------------------------------------------------------ CLI
def _run(tmp_path, *a):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    return subprocess.run([sys.executable, "-m", "fwresearch", *a], capture_output=True, text=True, cwd=str(tmp_path),
                          env=env, timeout=300)


def test_cli_library_and_dup_report(tmp_path):
    _write_hl_csv(tmp_path / "data", panel(300, assets=("BTC", "ETH", "SOL", "BNB", "HYPE")))
    r = _run(tmp_path, "factors", "--source", "hl", "--data-dir", "data", "--library", "haa",
             "--ids", "q158_roc5,haa_roc5,haa_rsi14,alpha158_roc5")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    res = json.loads((tmp_path / out["json"]).read_text("utf-8"))
    ids = {row["id"] for row in res["table"]}
    assert ids == {"q158_roc5", "haa_roc5", "haa_rsi14"}                   # alpha158 没选进候选库
    rows = {row["id"]: row for row in res["table"]}
    assert rows["haa_roc5"]["dup_flag"] and rows["haa_roc5"]["dup_of"] in {"alpha158_roc5", "q158_roc5"}
    assert res["libraries"] == ["core", "haa"] and out["dup_flagged"] >= 2
    md = (tmp_path / out["markdown"]).read_text("utf-8")
    assert "换皮检测" in md and "dup_of" in md and "示例值" in md

    r = _run(tmp_path, "factors", "--source", "hl", "--data-dir", "data", "--ids", "q158_roc5", "--no-dup-check")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["dup_flagged"] is None

    r = _run(tmp_path, "factors", "--source", "hl", "--data-dir", "data", "--library", "alpha191")
    assert r.returncode != 0 and "未知的因子库" in r.stdout + r.stderr
