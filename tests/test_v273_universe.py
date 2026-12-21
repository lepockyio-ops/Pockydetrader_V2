"""v2.73 研究范围：加密池（成交额前 N、上市天数、每月按当时数据重选）、不等数截面、美股成分股快照、s03ft 排除美股永续。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from fwresearch import universe as U
from fwresearch.factors import evaluate, zoo

ROOT = Path(__file__).resolve().parents[1]


def wide(n_days=300, coins=40, seed=0, start="2024-01-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n_days, freq="D", tz="UTC")
    names = [f"C{i:02d}" for i in range(coins)]
    close = pd.DataFrame({c: 10 * np.exp(np.cumsum(rng.normal(0, 0.03, n_days))) for c in names}, index=idx)
    vol = pd.DataFrame({c: np.full(n_days, 1000.0 * 3.0 ** (coins - i)) for i, c in enumerate(names)}, index=idx)
    return close, vol


# ------------------------------------------------------------------ 加密池
def test_liquidity_membership_top_n_listing_and_point_in_time():
    close, vol = wide()
    close.loc[: "2024-05-31", "C00"] = np.nan                     # 最大成交额的币 6 月才上市
    m = U.liquidity_membership(close, vol, top_n=10, min_listing_days=90, liquidity_days=30)
    assert not m.loc["2024-01-15"].any()                           # 第一个月之前没有历史数据，不建池
    assert not m.loc["2024-02-10"].any()                           # 全部上市不满 90 天
    apr = m.loc["2024-04-10"]
    assert apr.sum() == 10 and set(apr[apr].index) == {f"C{i:02d}" for i in range(1, 11)}
    assert not m.loc["2024-08-15", "C00"]                          # 上市不满 90 天
    assert m.loc["2024-09-15", "C00"]                              # 满 90 天后的下一个月初进池
    assert (m.sum(axis=1)[m.index >= "2024-04-01"] == 10).all()
    # 只用月初之前的数据：改掉之后的成交额，不影响之前的成员
    vol2 = vol.copy()
    vol2.loc["2024-07-01":, "C39"] = 1e40
    m2 = U.liquidity_membership(close, vol2, 10, 90, 30)
    assert m2.loc[:"2024-06-30"].equals(m.loc[:"2024-06-30"]) and m2.loc["2024-08-10", "C39"]


def test_delisted_coin_leaves_pool():
    close, vol = wide()
    close.loc["2024-04-10":, "C01"] = np.nan                       # 停止交易
    m = U.liquidity_membership(close, vol, 5, 0, 30)
    assert m.loc["2024-04-05", "C01"] and not m.loc["2024-05-05", "C01"]


def test_crypto_candidates_drop_stablecoins_and_excluded():
    keep, dropped = U.crypto_candidates(["BTC", "USDC", "FDUSD", "USUAL", "TSLA", "ETH", "EUR"], ["tsla"])
    assert keep == ["BTC", "USUAL", "ETH"]
    assert dropped == {"USDC": "稳定币", "FDUSD": "稳定币", "EUR": "稳定币", "TSLA": "排除名单（美股永续或用户指定）"}


def test_unbalanced_cross_section_uses_members_only():
    close, vol = wide(n_days=400, coins=30, seed=3)
    m = U.liquidity_membership(close, vol, 12, 0, 30)
    pnl = {"close": close, "open": close, "high": close * 1.01, "low": close * 0.99, "volume": vol}
    f = [zoo.REGISTRY["q158_roc5"]]
    res = evaluate.evaluate(pnl, f, 1, "cross_section", min_assets=10, member=m)
    assert res["coverage"]["min_assets"] == 10 and res["coverage"]["dates_usable"] > 300
    # 少于 min_assets 的日期跳过：池子只有 8 个时没有可用日期
    m8 = U.liquidity_membership(close, vol, 8, 0, 30)
    res8 = evaluate.evaluate(pnl, f, 1, "cross_section", min_assets=10, member=m8)
    assert res8["coverage"]["dates_usable"] == 0 and res8["table"][0]["category"] == "insufficient"


def test_non_members_do_not_enter_ic():
    """池外标的放一个完美预测的因子，IC 不应受它影响。"""
    close, vol = wide(n_days=300, coins=20, seed=5)
    member = pd.DataFrame(True, index=close.index, columns=close.columns)
    member.loc[:, ["C18", "C19"]] = False
    fwd = evaluate.forward_returns(close, 1)
    fac = pd.DataFrame(np.random.default_rng(1).normal(size=close.shape), index=close.index, columns=close.columns)
    fac2 = fac.copy()
    fac2[["C18", "C19"]] = fwd[["C18", "C19"]] * 1e6
    from fwresearch.universe import restrict
    a = evaluate.cs_ic(restrict(fac, member), restrict(fwd, member), 10)
    b = evaluate.cs_ic(restrict(fac2, member), restrict(fwd, member), 10)
    assert np.allclose(a.to_numpy(), b.to_numpy())


# ------------------------------------------------------------------ 美股成分股快照
def tickers(n, prefix="T"):
    return [f"{prefix}{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(n)]


def test_snapshots_point_in_time_and_survivorship_note(tmp_path):
    a, b = tickers(60), tickers(55) + ["NEWA", "NEWB", "NEWC", "NEWD", "NEWE"]
    U.save_snapshot(tmp_path, "ndx100", a, "2024-03-01", "test")
    U.save_snapshot(tmp_path, "ndx100", b, "2024-06-01", "test")
    with pytest.raises(ValueError, match="不覆盖"):
        U.save_snapshot(tmp_path, "ndx100", a, "2024-03-01", "test")
    with pytest.raises(ValueError, match="不完整"):
        U.save_snapshot(tmp_path, "ndx100", a[:10], "2024-07-01", "test")
    snaps = U.load_snapshots(tmp_path, "ndx100")
    idx = pd.date_range("2024-01-01", "2024-12-31", freq="D", tz="UTC")
    cols = sorted(set(a) | set(b))
    m, notes = U.snapshot_membership(idx, cols, snaps)
    assert m.loc["2024-01-10", a[59]] and not m.loc["2024-01-10", "NEWA"]       # 第一份快照之前用第一份
    assert m.loc["2024-05-31", a[59]] and not m.loc["2024-06-01", a[59]] and m.loc["2024-06-01", "NEWA"]
    assert notes and "幸存者偏差" in notes[0] and "2024-03-01" in notes[0]


def test_parse_and_fetch_nasdaq100():
    rows = [{"symbol": s} for s in tickers(101)] + [{"symbol": "BRK/B"}]
    assert len(U.parse_nasdaq100({"data": {"data": {"rows": rows}}})) == 102
    assert U.parse_nasdaq100({"data": {"rows": rows}})[-1] == "BRK.B"
    with pytest.raises(ValueError, match="没有成分股"):
        U.parse_nasdaq100({"data": {"data": {"rows": []}}})
    seen = {}

    def get(url, headers, timeout):
        seen.update(url=url, ua=headers["User-Agent"])
        return {"data": {"data": {"rows": rows}}}

    assert len(U.fetch_nasdaq100(get)) == 102 and seen["url"] == U.NASDAQ100_URL


# ------------------------------------------------------------------ 命令行
def _run(cwd, *args, env_extra=None):
    env = {**os.environ, "PYTHONPATH": str(ROOT), **(env_extra or {})}
    return subprocess.run([sys.executable, "-m", "fwresearch", *args], capture_output=True, text=True, cwd=str(cwd),
                          env=env, timeout=300)


def test_cli_crypto_top_default(tmp_path):
    pytest.importorskip("pyarrow")
    close, vol = wide(n_days=260, coins=15, seed=2)
    d = tmp_path / "futures"
    d.mkdir()
    names = dict(zip(close.columns, [f"X{i}" for i in range(13)] + ["USDC", "TSLA"]))
    for c, name in names.items():
        pd.DataFrame({"date": close.index, "open": close[c], "high": close[c] * 1.01, "low": close[c] * 0.99,
                      "close": close[c], "volume": vol[c]}).to_feather(d / f"{name}_USDT_USDT-1d-futures.feather")
    r = _run(tmp_path, "factors", "--source", "freqtrade", "--data-dir", str(d), "--top-n", "11", "--min-listing-days",
             "0", "--exclude", "TSLA", "--ids", "q158_roc5,q158_ma20")
    assert r.returncode == 0, r.stdout + r.stderr
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["universe"] == "crypto-top" and out["mode"] == "cross_section"
    res = json.loads((tmp_path / out["json"]).read_text("utf-8"))
    u = res["universe"]
    assert u["found"] == 15 and set(u["dropped"]) == {"USDC", "TSLA"} and u["min_assets"] == 10
    assert u["membership"]["per_day_max"] == 11 and u["label"].startswith("示例值")
    assert "USDC" not in res["assets"] and "TSLA" not in res["assets"]
    md = (tmp_path / out["markdown"]).read_text("utf-8")
    assert "加密池" in md and "前 11 个" in md


def test_cli_ndx100_with_imported_snapshot(tmp_path):
    names = tickers(60)
    (tmp_path / "list.txt").write_text("# test\n" + "\n".join(names), "utf-8")
    r = _run(tmp_path, "universe", "import", "--file", "list.txt", "--as-of", "2024-02-01")
    assert r.returncode == 0, r.stdout + r.stderr
    close, vol = wide(n_days=200, coins=60, seed=4)
    d = tmp_path / "stocks"
    d.mkdir()
    for c, name in zip(close.columns, names):
        pd.DataFrame({"time": close.index, "open": close[c], "high": close[c] * 1.01, "low": close[c] * 0.99,
                      "close": close[c], "volume": vol[c]}).to_csv(d / f"{name}.csv", index=False)
    r = _run(tmp_path, "factors", "--source", "csv", "--data-dir", str(d), "--universe", "ndx100", "--ids", "q158_roc5")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads((tmp_path / json.loads(r.stdout.strip().splitlines()[-1])["json"]).read_text("utf-8"))
    assert res["universe"]["kind"] == "ndx100" and res["universe"]["min_assets"] == 50
    assert "幸存者偏差" in res["universe"]["notes"][0]
    r = _run(tmp_path, "universe", "show")
    assert json.loads(r.stdout)["snapshots"][0]["n"] == 60


def test_s03ft_excludes_us_equity_perps(tmp_path, monkeypatch):
    from s03ft import cli
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"fw_asset_classes": {"us_equity": {"pairs": ["TSLA/USDT:USDT", "NVDA/USDT:USDT", "X*"]}}}))
    monkeypatch.setenv("S03_FT_CONFIG", str(cfg))
    assert cli._us_equity_bases() == ["NVDA", "TSLA"]
    seen = {}
    monkeypatch.setattr("fwresearch.__main__.main", lambda args: seen.setdefault("args", args) and 0)
    cli.cmd_lab(type("A", (), {"sub": "factors", "args": ["--tf", "1d"]})())
    assert seen["args"][-2:] == ["--exclude", "NVDA,TSLA"]
