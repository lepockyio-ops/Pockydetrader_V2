"""v2.76 美股数据层：交易所美股永续（登记表、K 线 + 标记价 + 指数价 + 资金费、增量更新）、永续复核（时段、溢价、
资金费、休市跳空）、按上线日期进池、正股日线（Yahoo）、FRED、CBOE、命令行。网络全部用假的取数函数代替。"""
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
from fwresearch import usdata as UD

ROOT = Path(__file__).resolve().parents[1]
H = 3_600_000
D = 86_400_000


# ------------------------------------------------------------------ 登记表
def mk(symbol, info, swap=True, active=True):
    return {"symbol": symbol, "swap": swap, "active": active, "info": info}


def test_registry_rows_filters_and_maps():
    markets = {
        "TSLA/USDT:USDT": mk("TSLA/USDT:USDT", {"instCategory": "3", "listTime": "1772010000000"}),
        "BTC/USDT:USDT": mk("BTC/USDT:USDT", {"instCategory": "1", "listTime": "1572010000000"}),
        "XAU/USDT:USDT": mk("XAU/USDT:USDT", {"instCategory": "4", "listTime": "1772010000000"}),      # 商品
        "ANTHROPIC/USDT:USDT": mk("ANTHROPIC/USDT:USDT", {"instCategory": "3", "listTime": "1778146200000"}),  # 未上市
        "BRKB/USDT:USDT": mk("BRKB/USDT:USDT", {"instCategory": "3", "listTime": "1786014900000"}),
        "AAPL/USDT": mk("AAPL/USDT", {"instCategory": "3"}, swap=False),                                # 现货
    }
    reg = UD.registry_rows(markets, "okx")
    assert list(reg["ticker"]) == ["TSLA", "BRKB"]
    assert reg.loc[0, "listed"] == "2026-02-25" and reg.loc[1, "stock_symbol"] == "BRK-B"
    assert list(reg.columns) == UD.REGISTRY_COLS


def test_registry_hyperliquid_hip3_and_unique():
    markets = {
        "XYZ-TSLA/USDC:USDC": mk("XYZ-TSLA/USDC:USDC", {"hip3": True}),
        "FLX-TSLA/USDC:USDC": mk("FLX-TSLA/USDC:USDC", {"hip3": True}),
        "BTC/USDC:USDC": mk("BTC/USDC:USDC", {}),
    }
    reg = UD.registry_rows(markets, "hyperliquid")
    assert set(reg["file"]) == {"XYZ-TSLA", "FLX-TSLA"} and set(reg["ticker"]) == {"TSLA"} and (reg["listed"] == "").all()
    assert len(UD.unique_by_ticker(reg)) == 1


def test_update_registry_and_aliases_file(tmp_path):
    (tmp_path / "al.txt").write_text("# x\nGOOGLC,GOOG\n", "utf-8")

    class Ex:
        def load_markets(self):
            return {"GOOGLC/USDT:USDT": mk("GOOGLC/USDT:USDT", {"instCategory": "3", "listTime": "1772010000000"})}

    res = UD.update_registry("okx", tmp_path, make=lambda n: Ex(), aliases_file=str(tmp_path / "al.txt"))
    assert res["perps"] == 1 and res["listed_from"] == "2026-02-25"
    reg = UD.load_registry("okx", tmp_path)
    assert reg.loc[0, "stock_symbol"] == "GOOG"
    assert json.loads((tmp_path / "perps" / "okx.manifest.json").read_text("utf-8"))["listed_field"] == "listTime"

    class Empty:
        def load_markets(self):
            return {}

    with pytest.raises(ValueError, match="没有识别到"):
        UD.update_registry("okx", tmp_path, make=lambda n: Empty())
    with pytest.raises(ValueError, match="还没有"):
        UD.load_registry("bitget", tmp_path)


# ------------------------------------------------------------------ 永续数据
class FakeEx:
    """按 since / limit 返回的假交易所：K 线从 start 起每 step 一根，价格 100 + i；指数价低 0.1%；每 8 小时结算资金费。"""
    id = "fake"

    def __init__(self, start, n, step, fail=False):
        self.start, self.n, self.step, self.fail, self.calls = start, n, step, fail, 0
        self.has = {"fetchMarkOHLCV": True, "fetchIndexOHLCV": True, "fetchFundingRateHistory": True}

    def load_markets(self):
        return {}

    def _bars(self, since, limit, mult=1.0):
        self.calls += 1
        if self.fail:
            raise RuntimeError("429")
        out = []
        for i in range(self.n):
            t = self.start + i * self.step
            if t >= since:
                p = (100 + i) * mult
                out.append([t, p, p + 1, p - 1, p, 10.0])
            if len(out) >= limit:
                break
        return out

    def fetch_ohlcv(self, s, tf, since=None, limit=100):
        return self._bars(since, limit)

    def fetch_mark_ohlcv(self, s, tf, since=None, limit=100):
        return self._bars(since, limit)

    def fetch_index_ohlcv(self, s, tf, since=None, limit=100):
        return self._bars(since, limit, 0.999)

    def fetch_funding_rate_history(self, s, since=None, limit=100):
        out = []
        for i in range(0, self.n * self.step // (8 * H) + 1):
            t = self.start + i * 8 * H
            if t >= since:
                out.append({"timestamp": t, "fundingRate": 0.0001})
            if len(out) >= limit:
                break
        return out


def test_update_perp_full_then_incremental(tmp_path):
    start = int(pd.Timestamp("2026-03-02", tz="UTC").timestamp() * 1000)
    ex = FakeEx(start, 250, H)
    row = {"pair": "TSLA/USDT:USDT", "file": "TSLA", "ticker": "TSLA", "listed": "2026-03-02"}
    now = start + 250 * H + 30 * 60_000                              # 第 251 根还没走完
    UD.update_perp(ex, row, tmp_path, "1h", now_ms=now)
    df = pd.read_csv(tmp_path / "TSLA.csv")
    assert len(df) == 250 and list(df.columns) == ["time", "open", "high", "low", "close", "volume", "mark_close",
                                                   "index_close", "funding"]
    assert df["funding"].notna().sum() == 32 and abs(df["funding"].dropna().iloc[0] - 0.0001) < 1e-12
    assert abs(df["index_close"].iloc[0] - 99.9) < 1e-9
    man = json.loads((tmp_path / "TSLA.manifest.json").read_text("utf-8"))
    assert man["rows"] == 250 and man["tf"] == "1h" and man["funding_from"].startswith("2026-03-02")
    ex2 = FakeEx(start, 300, H)
    UD.update_perp(ex2, row, tmp_path, "1h", now_ms=start + 300 * H)
    df2 = pd.read_csv(tmp_path / "TSLA.csv")
    assert len(df2) == 300 and df2["time"].is_unique and df2["close"].iloc[-1] == 399
    assert df2["funding"].notna().sum() == 38                       # 资金费按全部已存的结算重新对齐
    assert len(pd.read_csv(tmp_path / "TSLA.funding.csv")) == 38


def test_update_perps_streak_and_filter(tmp_path):
    pd.DataFrame([{"exchange": "okx", "pair": f"S{i}/USDT:USDT", "file": f"S{i}", "ticker": f"S{i}", "stock_symbol": f"S{i}",
                   "listed": "2026-03-01", "active": True} for i in range(8)]).to_csv(
        UD.registry_path("okx", tmp_path).parent.mkdir(parents=True) or UD.registry_path("okx", tmp_path), index=False)
    logs = []
    res = UD.update_perps("okx", "1h", tmp_path, make=lambda n: FakeEx(0, 10, H, fail=True), sleep=0, log=logs.append)
    assert res["done"] == 0 and "_stopped" in res["failed"] and len(logs) == 5
    start = int(pd.Timestamp("2026-03-01", tz="UTC").timestamp() * 1000)
    res = UD.update_perps("okx", "1d", tmp_path, tickers=["s1", "S2"], make=lambda n: FakeEx(start, 20, D), sleep=0)
    assert res["done"] == 2 and sorted(p.name for p in (tmp_path / "perps/okx/1d").glob("S*.csv")) == \
        ["S1.csv", "S1.funding.csv", "S2.csv", "S2.funding.csv"]
    res = UD.update_perps("okx", "1d", tmp_path, tickers=["S3"], make=lambda n: FakeEx(start + 10 * D, 0, D), sleep=0)
    assert res["done"] == 0 and res["skipped"] == {"S3": "刚上线，还没有走完的 K 线"} and not (tmp_path / "perps/okx/1d/S3.csv").exists()
    with pytest.raises(ValueError, match="只支持"):
        UD.update_perps("okx", "5m", tmp_path)


# ------------------------------------------------------------------ 复核
def test_session_labels_and_closures():
    idx = pd.DatetimeIndex(["2026-12-18 15:00", "2026-12-18 10:00", "2026-12-18 02:00", "2026-12-19 15:00",
                            "2026-12-25 15:00", "2026-12-24 19:00"], tz="UTC")
    lab = list(UD.session_labels(idx))
    # 12-18 周五：15:00 UTC = 10:00 NY 正常时段；10:00 UTC = 5:00 NY 盘前；02:00 UTC 夜间；周六；圣诞节；12-24 提前收盘（13:00 NY = 18:00 UTC）后
    assert lab == ["regular", "extended", "closed", "closed", "closed", "extended"]
    cl = UD.closures(pd.Timestamp("2026-12-17", tz="UTC"), pd.Timestamp("2026-12-31", tz="UTC"))
    by = {c.strftime("%m-%d"): (o.strftime("%m-%d"), days) for c, o, days in cl}
    assert by["12-18"] == ("12-21", 3) and by["12-24"] == ("12-28", 4)          # 圣诞节 + 周末
    assert by["12-17"] == ("12-18", 1)


def synthetic_perp(start="2026-11-02", days=40, seed=1):
    """1 小时永续：休市期间按一个随机跳空线性移动，开盘时刻的价格就是正股开盘价 → 跳空检验应完全吻合。"""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=days * 24, freq="h", tz="UTC")
    lab = UD.session_labels(idx)
    px = pd.Series(np.nan, index=idx)
    stock_rows, p = [], 100.0
    cl = UD.closures(idx[0], idx[-1])
    px[:] = p
    for c, o, days_ in cl:
        g = float(rng.normal(0, 0.02))
        px[px.index >= c.floor("h")] = p                       # 收盘时刻价格 p
        px[px.index >= o.floor("h")] = p * (1 + g)             # 开盘时刻（所在 K 线开盘价）= 跳空后价格
        stock_rows.append((c.tz_convert("America/New_York").strftime("%Y-%m-%d"), p, None))
        stock_rows.append((o.tz_convert("America/New_York").strftime("%Y-%m-%d"), None, p * (1 + g)))
        p = p * (1 + g)
    df = pd.DataFrame({"open": px, "high": px, "low": px, "close": px, "volume": np.where(lab == "regular", 3.0, 1.0),
                       "index_close": px * 0.999, "funding": np.where(idx.hour % 8 == 0, 0.0001, np.nan)}, index=idx)
    st = {}
    for d, close, open_ in stock_rows:
        r = st.setdefault(d, {"time": d, "open": np.nan, "close_raw": np.nan})
        if close is not None:
            r["close_raw"] = close
        if open_ is not None:
            r["open"] = open_
    stock = pd.DataFrame(st.values())
    stock["open"] = stock["open"].fillna(stock["close_raw"])
    stock["close_raw"] = stock["close_raw"].fillna(stock["open"])
    stock["close"] = stock["close_raw"] * 0.5                    # 复权因子 0.5：原始开盘价要还原
    stock["open"] = stock["open"] * 0.5
    return df, stock


def test_review_one_gap_premium_funding():
    df, stock = synthetic_perp()
    out, events = UD.review_one(df, stock, "1h")
    g = out["closure_gap"]
    assert g["n"] >= 25 and g["corr"] > 0.999 and g["sign_hit"] == 1.0 and abs(g["beta"] - 1) < 1e-6 and g["mae_bp"] < 0.01
    assert out["weekend_gap"]["n"] >= 5
    assert abs(out["premium_bp"]["regular"]["median"] - 10.01) < 0.05            # 1/0.999 − 1 ≈ 10 bp
    assert out["funding"]["share_nonzero"] == 1.0 and abs(out["funding"]["annualized_pct"] - 0.0001 * 3 * 365 * 100) < 0.5
    assert set(out["volume_share"]) == {"regular", "extended", "closed"}
    out2, ev2 = UD.review_one(df, None, "1h")                   # 没有正股数据：不做跳空检验
    assert "closure_gap" not in out2 and ev2 == []


def test_review_end_to_end_and_md(tmp_path):
    df, stock = synthetic_perp()
    d = tmp_path / "perps" / "okx" / "1h"
    d.mkdir(parents=True)
    df.reset_index(names="time").to_csv(d / "TSLA.csv", index=False)
    (tmp_path / "stocks").mkdir()
    stock.to_csv(tmp_path / "stocks" / "TSLA.csv", index=False)
    pd.DataFrame([{"exchange": "okx", "pair": "TSLA/USDT:USDT", "file": "TSLA", "ticker": "TSLA", "stock_symbol": "TSLA",
                   "listed": "2026-11-01", "active": True},
                  {"exchange": "okx", "pair": "AAPL/USDT:USDT", "file": "AAPL", "ticker": "AAPL", "stock_symbol": "AAPL",
                   "listed": "2026-11-01", "active": True}]).to_csv(tmp_path / "perps" / "okx.csv", index=False)
    r = UD.review("okx", tmp_path, "1h")
    assert r["n_perps"] == 1 and r["missing"]["perp"] == ["AAPL"] and r["summary"]["closure_gap"]["corr"] > 0.999
    md = UD.review_md(r)
    assert "休市跳空" in md and "| TSLA |" in md and "缺永续数据：AAPL" in md and "没有阈值" in md
    with pytest.raises(ValueError, match="没有永续数据"):
        UD.review("okx", tmp_path, "1h", ["AAPL"])


def test_listing_membership():
    idx = pd.date_range("2026-03-01", periods=30, freq="D", tz="UTC")
    m = U.listing_membership(idx, ["A", "B", "C"], {"A": "2026-03-01", "B": "2026-03-10", "C": ""}, 7)
    assert not m.loc["2026-03-07", "A"] and m.loc["2026-03-08", "A"]
    assert not m.loc["2026-03-16", "B"] and m.loc["2026-03-17", "B"] and not m["C"].any()


# ------------------------------------------------------------------ 正股、FRED、CBOE
def yahoo_payload(ts, close, adj, opens=None):
    return json.dumps({"chart": {"result": [{"timestamp": ts, "indicators": {
        "quote": [{"open": opens or close, "high": close, "low": close, "close": close, "volume": [1] * len(ts)}],
        "adjclose": [{"adjclose": adj}]}}], "error": None}}).encode()


def test_parse_yahoo_adjusts_and_keeps_raw():
    ts = [1767225600 + 86400 * i for i in range(3)]
    df = UD.parse_yahoo(yahoo_payload(ts, [10.0, 20.0, None], [5.0, 10.0, None], [8.0, 18.0, None]))
    assert len(df) == 2 and list(df["close"]) == [5.0, 10.0] and list(df["close_raw"]) == [10.0, 20.0]
    assert list(df["open"]) == [4.0, 9.0]
    with pytest.raises(ValueError, match="Yahoo"):
        UD.parse_yahoo(json.dumps({"chart": {"error": {"code": "Not Found"}}}).encode())
    assert UD.yahoo_symbol("brk.b") == "BRK-B"


def test_update_stocks_streak_and_manifest(tmp_path):
    ts = [1767225600 + 86400 * i for i in range(3)]
    ok = yahoo_payload(ts, [1.0, 2.0, 3.0], [1.0, 2.0, 3.0])
    res = UD.update_stocks(["AAA", "BBB"], tmp_path, "2020-01-01", get=lambda u, h, t: ok, sleep=0)
    assert res["done"] == 2 and json.loads((tmp_path / "AAA.manifest.json").read_text("utf-8"))["rows"] == 3

    def bad(u, h, t):
        raise OSError("429")

    res = UD.update_stocks([f"T{i}" for i in range(9)], tmp_path, "2020-01-01", get=bad, sleep=0, log=lambda s: None)
    assert res["done"] == 0 and "_stopped" in res["failed"] and len(res["failed"]) == 6


def test_parse_fred_both_headers_and_lag():
    new = b"observation_date,CPIAUCSL\n2026-01-01,320.1\n2026-02-01,.\n"
    old = b"DATE,CPIAUCSL\n2026-01-01,320.1\n"
    assert len(UD.parse_fred(new, "CPIAUCSL")) == 1 and UD.parse_fred(old, "CPIAUCSL")["value"].iloc[0] == 320.1
    df = UD.fetch_fred("CPIAUCSL", get=lambda u, h, t: new)
    assert df["available_from"].iloc[0] == "2026-02-15"


def test_parse_cboe():
    raw = b"DATE,OPEN,HIGH,LOW,CLOSE\n01/02/2026,14.1,15.0,13.9,14.5\n01/05/2026,14.5,16.0,14.0,15.2\n"
    df = UD.parse_cboe(raw)
    assert list(df["time"]) == ["2026-01-02", "2026-01-05"] and df["close"].iloc[1] == 15.2


# ------------------------------------------------------------------ 命令行
def _run(cwd, *args):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    return subprocess.run([sys.executable, "-m", "fwresearch", *args], capture_output=True, text=True, cwd=str(cwd),
                          env=env, timeout=300)


def test_cli_us_perps_factors_and_show(tmp_path):
    rng = np.random.default_rng(3)
    idx = pd.date_range("2026-02-25", periods=200, freq="D", tz="UTC")
    rows, d, sd = [], tmp_path / "research/data/us/perps/okx/1d", tmp_path / "research/data/us/stocks"
    d.mkdir(parents=True)
    sd.mkdir(parents=True)
    for i in range(26):
        name = f"S{i:02d}"
        rows.append({"exchange": "okx", "pair": f"{name}/USDT:USDT", "file": name, "ticker": name, "stock_symbol": name,
                     "listed": str((idx[0] + pd.Timedelta(days=i)).date()), "active": True})
        c = 10 * np.exp(np.cumsum(rng.normal(0, 0.02, len(idx))))
        frame = pd.DataFrame({"time": idx, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c, "volume": 1000.0})
        frame.to_csv(d / f"{name}.csv", index=False)
        frame.to_csv(sd / f"{name}.csv", index=False)
    pd.DataFrame(rows).to_csv(tmp_path / "research/data/us/perps/okx.csv", index=False)
    r = _run(tmp_path, "factors", "--source", "csv", "--data-dir", str(d), "--universe", "us-perps", "--ids", "q158_roc5",
             "--no-dup-check")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads((tmp_path / json.loads(r.stdout.strip().splitlines()[-1])["json"]).read_text("utf-8"))
    u = res["universe"]
    assert u["kind"] == "us-perps" and u["min_assets"] == 20 and u["min_listing_days"] == 7 and "_listed" not in u
    assert u["membership"]["per_day_max"] == 26
    r = _run(tmp_path, "factors", "--source", "csv", "--data-dir", str(sd), "--universe", "us-perps-long", "--ids",
             "q158_roc5", "--no-dup-check", "--min-assets", "20")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads((tmp_path / json.loads(r.stdout.strip().splitlines()[-1])["json"]).read_text("utf-8"))
    assert "选择偏差" in res["universe"]["notes"][0]
    r = _run(tmp_path, "usdata", "show")
    out = json.loads(r.stdout)
    assert out["perp_registries"] == {"okx": 26} and out["stocks"] == {"files": 0}   # 测试数据没写 manifest
    r = _run(tmp_path, "usdata", "review", "--exchange", "bitget")
    assert r.returncode == 2 and "还没有 bitget" in r.stdout


def test_s03ft_lab_us_defaults(tmp_path, monkeypatch):
    from s03ft import cli

    monkeypatch.setenv("S03_FT_CONFIG", str(tmp_path / "none.json"))
    monkeypatch.setenv("S03_US_ROOT", str(tmp_path))
    (tmp_path / "perps").mkdir()
    (tmp_path / "perps" / "okx.csv").write_text("exchange,pair,file\nokx,TSLA/USDT:USDT,TSLA\nokx,QQQ/USDT:USDT,QQQ\n")
    seen = {}
    monkeypatch.setattr("fwresearch.__main__.main", lambda args: seen.__setitem__("args", args) or 0)
    cli.cmd_lab(type("A", (), {"sub": "factors", "args": ["--universe", "us-perps", "--exchange", "bitget"]})())
    assert seen["args"][-4:] == ["--source", "csv", "--data-dir", "research/data/us/perps/bitget/1d"]
    cli.cmd_lab(type("A", (), {"sub": "factors", "args": ["--universe", "us-perps-long"]})())
    assert seen["args"][-1] == "research/data/us/stocks" and "--exclude" not in seen["args"]
    cli.cmd_lab(type("A", (), {"sub": "factors", "args": ["--tf", "1d"]})())   # 加密池：排除登记表里的美股永续
    assert seen["args"][-2:] == ["--exclude", "QQQ,TSLA"]
    cli.cmd_lab(type("A", (), {"sub": "usdata", "args": ["show"]})())
    assert seen["args"] == ["usdata", "show"]
