"""v2.29：审查修复——总开关实时价与撤挂单（中 1）、同方向净敞口（中 4）、维持保证金分档（中 5）、取整后核对与价格过滤（低 1）、
弹性风险缓存（低 2）、名额按优先级分配（低 3）、按当时条件选币与幸存者偏差记录（高 1）、集中止损压力情景。"""
from __future__ import annotations

import json
import random
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "user_data" / "strategies"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))
import framework_base as F  # noqa: E402
import fw_ops as O  # noqa: E402
from test_framework_guarantees import NOW, FakeTrade, strat, tag  # noqa: E402

CONFIGS = [f for f in sorted(ROOT.glob("user_data/config*.json")) if "private" not in f.name]


class FakeEx:
    def __init__(self, mmr=None, tick=0.01):
        self.mmr, self.tick = mmr, tick

    def get_maintenance_ratio_and_amt(self, pair, notional):
        if self.mmr is None:
            raise ValueError("no tiers")
        return self.mmr, 0.0

    def price_to_precision(self, pair, price, rounding_mode=None):
        import math
        from ccxt import ROUND_DOWN, ROUND_UP
        q = price / self.tick
        q = math.floor(q + 1e-12) if rounding_mode == ROUND_DOWN else math.ceil(q - 1e-12) if rounding_mode == ROUND_UP else round(q)
        return round(q * self.tick, 10)

    def get_option(self, k):
        return {"ohlcv_volume_currency": "base", "ohlcv_volume_in_contracts": False}.get(k)


@pytest.mark.parametrize("f", CONFIGS, ids=lambda f: f.name)
def test_configs_have_price_filter_and_exposure_cap(f):
    c = json.loads(f.read_text("utf-8"))
    pf = [p for p in c["pairlists"] if p["method"] == "PriceFilter"]
    assert pf and pf[0]["low_price_ratio"] == 0.002 and c["fw_limits"]["max_net_exposure_r"] == 3.0


# ------------------------------------------------------------------ 中 1
def test_kill_switch_uses_live_price_then_close(tmp_path):
    t = FakeTrade(tag(99.0), 100.0, 1.0)
    t.calc_profit = lambda px: (px - 100.0) * 1.0
    s = strat(open_trades=[t])
    api = SimpleNamespace(has={"fetchTickers": True}, fetch_tickers=lambda ps: {p: {"markPrice": 90.0, "last": 91.0} for p in ps})
    s.dp._exchange = SimpleNamespace(_api=api)                                  # v2.31：一次批量请求、不重试
    s.dp.get_analyzed_dataframe = lambda p, tf: (pd.DataFrame({"close": [100.0]}), None)
    assert s._equity_with_upnl() == pytest.approx(10_000 - 10)                  # 标记价优先
    api.fetch_tickers = lambda ps: {}
    assert s._equity_with_upnl() == pytest.approx(10_000)                       # 取不到实时价：收盘价


def test_kill_switch_cancels_pending_entries(tmp_path):
    s = strat(config={"fw_kill_switch": {"enabled": True, "state_file": str(tmp_path / "k.json")}})
    (tmp_path / "k.json").write_text(json.dumps({"killed": True}), "utf-8")
    t = FakeTrade(tag(99.0), 100.0, 1.0, entries=0)
    order = SimpleNamespace(filled=0, status="open", order_date_utc=NOW)
    assert s.check_entry_timeout("BTC/USDT:USDT", t, order, NOW) is True and t.cd["entry_cancel_reason"] == "fw_kill"


# ------------------------------------------------------------------ 中 5
def test_maintenance_margin_from_exchange_tiers():
    s = strat()
    s.dp._exchange = FakeEx(mmr=0.05)
    assert s._mm("PEPE/USDT:USDT", 5000) == 0.05
    s.dp._exchange = FakeEx(mmr=None)
    assert s._mm("PEPE/USDT:USDT", 5000) == 0.025                               # 没有分档：估计值
    low = F.isolated_leverage(0.01, 100, 0.005, F.FW_DEFAULTS)
    high = F.isolated_leverage(0.01, 100, 0.05, F.FW_DEFAULTS)
    assert high < low                                                            # 保证金率越高，杠杆越低


def test_bind_rejects_when_real_tier_makes_liquidation_too_close():
    s = strat()
    s.dp._exchange = FakeEx(mmr=0.08)
    t = FakeTrade(tag(98.5), 100.0, 1.0, leverage=30.0)
    t.open_rate_requested = 100.0
    assert s._bind_stop(t) is None and t.cd["fw_invalid"] == "liq_too_close"
    t2 = FakeTrade(tag(98.5), 100.0, 1.0, leverage=2.0)
    assert s._bind_stop(t2) == pytest.approx(98.5)


# ------------------------------------------------------------------ 低 1
def test_entry_price_rounded_to_safe_side_and_checked_after_rounding():
    s = strat(config={"fw_entry": {"mode": "taker"}})
    s.dp._exchange = FakeEx(tick=0.5)
    cap = F.encode_plan(98.0, 100.2, NOW - timedelta(minutes=15))
    assert s.custom_entry_price("BTC/USDT:USDT", None, NOW, 100.4, cap, "long") == 100.0       # 上限 100.2 → 向下取整 100.0
    assert s._round_price("BTC/USDT:USDT", 100.26) == 100.5                                    # 下单时的取整（最近）
    assert s.confirm_trade_entry("BTC/USDT:USDT", "limit", 0.01, 100.26, "GTC", NOW, cap, "long") is False   # 取整后越过上限


# ------------------------------------------------------------------ 低 2
def test_drawdown_stats_equal_full_calculation():
    rnd = random.Random(1)
    for _ in range(50):
        pnl = [rnd.uniform(-100, 120) for _ in range(rnd.randint(0, 30))]
        eq = 10_000 + sum(pnl) + rnd.uniform(-50, 50)
        full = O.realized_drawdown_pct(list(enumerate(pnl)), eq)
        assert O.drawdown_from_stats(*O.pnl_stats(pnl), eq) == pytest.approx(full, abs=1e-9)


def test_risk_scale_reads_closed_trades_only_when_count_changes(monkeypatch):
    closed = [SimpleNamespace(close_date_utc=NOW - timedelta(days=2), close_profit_abs=500.0),
              SimpleNamespace(close_date_utc=NOW - timedelta(days=1), close_profit_abs=-1300.0)]
    s = strat(closed_trades=closed)
    s.risk_scaling = {"enabled": True, "max_dd_pct": 15}
    calls = []
    orig = F.Trade.get_trades_proxy
    F.Trade.get_trades_proxy = staticmethod(lambda is_open=True, **kw: calls.append(is_open) or orig(is_open=is_open, **kw))
    key = {"n": 2}
    monkeypatch.setattr(type(s), "_closed_trades_key", lambda self: ("t", key["n"]))
    a = s.risk_scale(NOW)
    b = s.risk_scale(NOW)
    assert a == b and a[0] == 0.25 and calls.count(False) == 1
    key["n"] = 3
    s.risk_scale(NOW)
    assert calls.count(False) == 2


# ------------------------------------------------------------------ 中 4
def daily(beta, n=60, seed=0):
    rng = np.random.default_rng(seed)
    b = rng.normal(0, 0.03, n)
    x = beta * b + rng.normal(0, 0.002, n)
    d = pd.date_range(NOW - timedelta(days=n), periods=n, freq="1D", tz="UTC")
    return b, pd.DataFrame({"date": d, "close": 100 * np.cumprod(1 + x)})


def exposure_strat(open_trades, betas):
    s = strat({"max_net_exposure_r": 3.0}, open_trades=open_trades)
    s.dp.get_pair_dataframe = lambda p, tf: betas[p]
    return s


def test_net_exposure_cap_blocks_same_direction_and_allows_hedge():
    b, btc = daily(1.0)
    frames = {"BTC/USDT:USDT": btc}
    for i, p in enumerate(["ETH/USDT:USDT", "SOL/USDT:USDT", "DOGE/USDT:USDT", "LINK/USDT:USDT"]):
        _, df = daily(1.0, seed=0)
        frames[p] = df
    risk = 10_000 * 0.005                                                         # 一笔单笔风险
    opens = [FakeTrade(tag(99.0), 100.0, risk / 1.0, pair=p) for p in ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]]
    for t in opens:
        t.cd["stop_px"] = 99.0
    s = exposure_strat(opens, frames)
    assert s._beta("ETH/USDT:USDT", NOW) == pytest.approx(1.0, abs=0.1)
    assert "净敞口" in s._net_exposure_reason("DOGE/USDT:USDT", False, risk, 10_000, opens, NOW)
    assert s._net_exposure_reason("DOGE/USDT:USDT", True, risk, 10_000, opens, NOW) is None   # 对冲方向
    assert s._net_exposure_reason("DOGE/USDT:USDT", False, risk, 10_000, opens[:2], NOW) is None


def test_daily_returns_do_not_look_ahead_in_backtest():
    _, df = daily(1.0, n=90)
    s = strat()
    s.dp.get_pair_dataframe = lambda p, tf: df
    s.dp.runmode = SimpleNamespace(value="backtest")
    cut = NOW - timedelta(days=40)
    r = s._daily_returns("ETH/USDT:USDT", cut)
    assert r.index.max() < pd.Timestamp(cut).floor("D")


# ------------------------------------------------------------------ 低 3
def test_slots_go_to_higher_priority_signals():
    F.FrameworkStrategy._signal_reg = {}
    t = int((NOW - timedelta(minutes=15)).timestamp())
    s = strat({"max_positions": {"crypto": 5, "us_equity": 5}})
    s.dp.current_whitelist = lambda: ["A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT", "D/USDT:USDT"]
    F.FrameworkStrategy._signal_reg.update({"A/USDT:USDT": {t: (0.0, 9e6)}, "B/USDT:USDT": {t: (0.0, 8e6)},
                                            "C/USDT:USDT": {t: (1.0, 1e6)}, "D/USDT:USDT": {t: (0.0, 1e6)}})
    opens = [FakeTrade(tag(99.0), 100.0, 1.0, pair=f"X{i}/USDT:USDT") for i in range(3)]        # 剩 2 个名额
    plan = lambda: F.decode_plan(F.encode_plan(99.0, None, NOW - timedelta(minutes=15)))       # noqa: E731
    assert s._priority_reason("C/USDT:USDT", plan(), opens) is None                            # 策略优先级最高
    assert s._priority_reason("A/USDT:USDT", plan(), opens) is None                            # 成交额第二
    assert "优先级更高" in s._priority_reason("B/USDT:USDT", plan(), opens)
    assert "优先级更高" in s._priority_reason("D/USDT:USDT", plan(), opens)
    s.fw_for, s.framework_params = s.fw_for, {**s.framework_params, "max_positions": {"crypto": None}}
    assert s._priority_reason("D/USDT:USDT", plan(), opens) is None


def test_advise_entry_records_signals_with_priority():
    F.FrameworkStrategy._signal_reg = {}
    s = strat()
    s.dp._exchange = FakeEx()
    df = pd.DataFrame({"date": pd.date_range(NOW - timedelta(hours=30), periods=30, freq="1h", tz="UTC"),
                       "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1000.0})
    S = type(s)
    old = S.populate_entry_trend
    S.populate_entry_trend = lambda self, d, md: d.assign(enter_long=[0] * 29 + [1], fw_stop=98.0, fw_priority=[0] * 29 + [2.5])
    s.timeframe = "1h"
    try:
        s.advise_entry(df, {"pair": "BTC/USDT:USDT"})
    finally:
        S.populate_entry_trend = old
    rows = F.FrameworkStrategy._signal_reg["BTC/USDT:USDT"]
    (ts, (prio, vol, short, close, stop)), = rows.items()                     # v2.31：另登记方向、收盘价、计划止损
    assert prio == 2.5 and vol == pytest.approx(24 * 1000 * 100.0)
    assert short is False and close == 100.0 and stop == 98.0


# ------------------------------------------------------------------ 高 1
def test_point_in_time_filter_masks_signals_before_liquidity_or_listing():
    F.FrameworkStrategy._pit_start = {}
    s = strat()
    s.dp._exchange = FakeEx()
    s.dp.runmode = SimpleNamespace(value="backtest")
    d = pd.date_range("2026-01-01", periods=60, freq="1D", tz="UTC")
    s.dp.get_pair_dataframe = lambda p, tf: pd.DataFrame({"date": d if p == "OLD/USDT:USDT" else d[20:], "close": 1.0})
    s.dp.current_whitelist = lambda: ["OLD/USDT:USDT", "NEW/USDT:USDT"]
    df = pd.DataFrame({"date": d, "close": 1.0})
    vol = pd.Series([1e6] * 30 + [1e7] * 30, index=df.index)
    keep = s._pit_ok(df, "NEW/USDT:USDT", vol, {"min_quote_volume": 5e6, "min_days_listed": 30})
    assert not keep[:50].any() and keep[50:].all()                               # 上市（第 20 天）满 30 天才可以
    keep_old = s._pit_ok(df, "OLD/USDT:USDT", vol, {"min_quote_volume": 5e6, "min_days_listed": 30})
    assert not keep_old[:30].any() and keep_old[30:].all()                       # 老币只看成交额


def test_frozen_list_carries_filters_and_research_records_bias(tmp_path, monkeypatch):
    from s03ft import pairs as P
    cfg = json.loads((ROOT / "user_data" / "config.json").read_text("utf-8"))
    assert P.pit_filters(cfg) == {"min_quote_volume": 5_000_000.0, "min_days_listed": 30}
    ov = P.write(tmp_path, "config.json", ["BTC/USDT:USDT"], P.pit_filters(cfg))
    sys.path.insert(0, str(ROOT / "research"))
    import matrix
    monkeypatch.setenv("S03_PAIRS_OVERLAY", str(ov))
    assert matrix.pairs_bias_gaps() == [] and any("已下架" in n for n in matrix.pairs_bias_notes())
    monkeypatch.setenv("S03_PAIRS_OVERLAY", str(P.write(tmp_path, "x.json", ["BTC/USDT:USDT"])))
    assert "幸存者偏差" in matrix.pairs_bias_gaps()[0]


# ------------------------------------------------------------------ 集中止损压力
@pytest.mark.filterwarnings("error:Series.values returning an ndarray")
def test_cluster_stop_utc_window_includes_exact_boundary():
    from fwresearch.stats import cluster_stop_trades
    t0 = pd.Timestamp("2026-10-01 08:30", tz="Asia/Tokyo")
    end = t0 + pd.Timedelta(hours=1)
    trades = pd.DataFrame({"time": [t0, end, end + pd.Timedelta(nanoseconds=1)],
                           "exit_reason": ["stop_loss"] * 3, "R": [-1.0] * 3,
                           "notional": [1000.0] * 3, "risk": [10.0] * 3})
    out = cluster_stop_trades(trades, 0.002, window_min=60, min_cluster=3)
    assert out["cluster_stop"].tolist() == [False, True, False]
    assert out["R"].round(3).tolist() == [-1.2, -1.4, -1.2]


def test_cluster_stop_doubles_slip_for_clustered_stops():
    from fwresearch.stats import cluster_stop_trades
    t0 = pd.Timestamp("2026-10-01", tz="UTC")
    tr = pd.DataFrame({"R": [-1.0, -1.0, -1.0, -1.0, 2.0], "exit_reason": ["stop_loss"] * 4 + ["roi"],
                       "notional": [1000.0] * 5, "risk": [10.0] * 5,
                       "time": [t0, t0 + pd.Timedelta(minutes=20), t0 + pd.Timedelta(minutes=40), t0 + pd.Timedelta(days=1), t0]})
    out = cluster_stop_trades(tr, 0.002)
    assert list(out["R"].round(3)) == [-1.4, -1.4, -1.4, -1.2, 2.0] and out["cluster_stop"].sum() == 3
    assert cluster_stop_trades(tr.drop(columns=["time"]), 0.002) is None
    assert "clusterstop" in F.DEFAULT_RESEARCH_STRESS
