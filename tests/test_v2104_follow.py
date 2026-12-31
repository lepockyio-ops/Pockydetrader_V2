"""v2.104：0x9e8b 首仓跟随（Follow0x9e8b + fw_follow + 附加配置）。行情与成交都是假的，不联网。"""
from __future__ import annotations

import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "user_data" / "strategies"))
import Follow0x9e8b as S  # noqa: E402
import framework_base as F  # noqa: E402
import fw_assets as A  # noqa: E402
import fw_follow as FF  # noqa: E402

T0 = 1_798_700_400                                              # 2026-12-31 07:00 UTC，整点
OVERLAY = ROOT / "user_data" / "follow-0x9e8b.json"
LIMITS = {"risk_per_trade": 0.004, "max_open_risk": 0.04}        # 只用于测试


class Book:
    """按成交前仓位连续生成假的成交记录。"""

    def __init__(self):
        self.pos, self.rows, self.n = {}, [], 0

    def add(self, t, coin, usd, px=100.0):
        p, sz, self.n = self.pos.get(coin, 0.0), usd / px, self.n + 1
        self.rows.append({"time": int(t * 1000), "tid": self.n, "coin": coin, "side": "B" if sz > 0 else "A",
                          "px": str(px), "sz": str(abs(sz)), "startPosition": str(p)})
        self.pos[coin] = round(p + sz, 8)

    def post(self, body):
        return [r for r in self.rows if r["time"] >= body["startTime"]][:2000]


def signals(book):
    tr = FF.Tracker()
    tr.feed([FF.slim(r) for r in book.rows])
    return [(s["coin"], s["side"], s["entry"], s["blind"]) for s in tr.sig]


def started():
    b = Book()
    b.add(T0 - 9 * 86400, "OLD", 100)                           # 让历史早于后面的信号
    return b


# ---------------------------------------------------------------- 信号规则
def test_trigger_at_50k_enters_next_full_hour():
    b = started()
    b.add(T0 + 60, "BTC", 49_000)
    b.add(T0 + 120, "BTC", 1_000)
    b.add(T0 + 180, "BTC", 90_000)                               # 加仓不再触发
    assert signals(b) == [("BTC", 1, T0 + 3600, False)]


@pytest.mark.parametrize("gap_h,n", [(23, 1), (25, 2)])
def test_reopen_within_24h_is_not_first(gap_h, n):
    b = started()
    b.add(T0, "ETH", -60_000)
    b.add(T0 + 600, "ETH", 60_000)
    b.add(T0 + 600 + gap_h * 3600, "ETH", -60_000)
    assert len(signals(b)) == n


def test_flip_counts_as_new_side_and_carried_position_is_ignored():
    b = started()
    b.add(T0, "SOL", 60_000)
    b.add(T0 + 60, "SOL", -120_000)
    assert [s[1] for s in signals(b)] == [1, -1]
    c = started()
    c.pos["AVAX"] = 2000.0                                       # 开始看之前就有的仓位
    c.add(T0, "AVAX", 50_000)
    assert signals(c) == []


def test_blind_when_history_too_short():
    b = Book()
    b.add(T0, "BTC", 60_000)
    assert signals(b)[0][3] is True


def test_same_millisecond_fills_in_any_order():
    b = started()
    for _ in range(12):
        b.add(T0, "NEAR", 5_000)
    head, tail = b.rows[:1], b.rows[1:]
    for seed in range(5):
        random.Random(seed).shuffle(tail)
        b.rows = head + tail
        assert signals(b) == [("NEAR", 1, T0 + 3600, False)]


def test_poll_pages_and_marks_breaks(monkeypatch):
    b = started()
    for i in range(2500):
        b.add(T0 + i, "BTC", 40)
    monkeypatch.setattr(FF, "post", b.post)
    monkeypatch.setattr(FF.time, "sleep", lambda s: None)
    tr = FF.Tracker()
    FF.poll(tr, "x", T0 + 3000)
    assert len(tr.seen) == 2501 and len(tr.sig) == 1 and tr.gaps == 0
    b.add(T0 + 4000, "ETH", 60_000)
    FF.poll(tr, "x", T0 + 4100)
    assert [s["blind"] for s in tr.sig] == [False, False]
    b.rows = [r for r in b.rows if r["time"] > (T0 + 4000) * 1000]     # 停机太久：接不上最后一笔
    b.add(T0 + 9 * 86400, "SUI", 60_000)
    FF.poll(tr, "x", T0 + 9 * 86400 + 60)
    assert tr.sig[-1]["coin"] == "SUI" and tr.sig[-1]["blind"] is True


# ---------------------------------------------------------------- 策略
def cfg(tmp, **kw):
    return {"dry_run": True, "fw_sim_only": True, "exchange": {"name": "hyperliquid"}, "user_data_dir": tmp, "fw_limits": LIMITS,
            "runmode": SimpleNamespace(value="dry_run"), "candle_type_def": "futures", **kw}


@pytest.fixture
def strat(tmp_path, monkeypatch):
    book, clock = started(), SimpleNamespace(t=T0)
    monkeypatch.setattr(FF, "post", book.post)
    monkeypatch.setattr(S, "_now", lambda: clock.t)
    monkeypatch.setattr(F.FrameworkStrategy, "bot_loop_start", lambda *a, **k: None)
    s = S.Follow0x9e8b(cfg(tmp_path))
    s.book, s.clock = book, clock
    s.tick = lambda t: (setattr(clock, "t", t), s.bot_loop_start(datetime.fromtimestamp(t, timezone.utc)))
    s.tick(T0)
    return s


def frame(close=100.0):
    return pd.DataFrame({"date": pd.date_range("2026-12-31", periods=3, freq="1h", tz="UTC"), "close": close})


def entry(s, pair="BTC/USDC:USDC"):
    return s.populate_entry_trend(frame(), {"pair": pair}).iloc[-1]


def test_only_local_hyperliquid_sim(tmp_path):
    S.Follow0x9e8b(cfg(tmp_path)).validate_settings()
    for bad in ({"dry_run": False}, {"fw_sim_only": False}, {"exchange": {"name": "okx"}},
                {"runmode": SimpleNamespace(value="live")}, {"runmode": SimpleNamespace(value="backtest")}):
        with pytest.raises(ValueError):
            S.Follow0x9e8b(cfg(tmp_path, **bad)).validate_settings()


@pytest.mark.parametrize("usd,col,stop", [(60_000, "enter_long", 80.0), (-60_000, "enter_short", 120.0)])
def test_entry_window_and_stop(strat, usd, col, stop):
    strat.book.add(T0 + 3590, "BTC", usd)                        # 整点前 10 秒
    strat.tick(T0 + 3595)
    assert "enter_tag" not in entry(strat)                       # 还没到整点
    strat.clock.t = T0 + 3601
    row = entry(strat)
    assert row[col] == 1 and row["fw_stop"] == pytest.approx(stop) and row["fw_entry_mode"] == "taker"
    strat.clock.t = T0 + 3600 + S.LATE_S
    assert "enter_tag" not in entry(strat)                       # 过了 5 分钟不追


def test_polls_again_right_after_the_hour(strat):
    strat.tick(T0 + 3590)
    strat.book.add(T0 + 3595, "BTC", 60_000)
    strat.tick(T0 + 3601)                                        # 距上次只有 11 秒，但跨了整点
    assert entry(strat)["enter_long"] == 1


def test_api_failure_keeps_running_and_retries(strat, monkeypatch):
    strat.book.add(T0 + 3000, "BTC", 60_000)
    ok = FF.post
    monkeypatch.setattr(FF, "post", lambda b: (_ for _ in ()).throw(RuntimeError("down")))
    strat.tick(T0 + 3601)
    monkeypatch.setattr(FF, "post", ok)
    strat.tick(T0 + 3601 + S.RETRY_S)
    assert entry(strat)["enter_long"] == 1


def test_pairs_file_and_signal_log(strat, tmp_path):
    strat.book.add(T0 + 60, "xyz:GOLD", 60_000)
    strat.book.add(T0 + 60, "kPEPE", 100)
    strat.tick(T0 + 120)
    strat.tick(T0 + 200)
    pairs = json.loads((tmp_path / "pairs" / "follow-0x9e8b.json").read_text("utf-8"))["pairs"]
    assert pairs == ["BTC/USDC:USDC", "KPEPE/USDC:USDC", "OLD/USDC:USDC", "XYZ-GOLD/USDC:USDC"]
    rows = [json.loads(x) for x in (tmp_path / "follow_0x9e8b" / "signals.jsonl").read_text("utf-8").splitlines()]
    assert rows[0] == {"start": T0} and [r["id"] for r in rows[1:]] == [f"e8b-xyz:GOLD-L-{T0 + 3600}"]
    assert rows[1]["late"] is False


def test_one_trade_per_signal_and_24h_exit(strat, monkeypatch):
    from freqtrade.persistence import Trade

    strat.book.add(T0 + 60, "BTC", 60_000)
    strat.tick(T0 + 3601)
    tag = F.encode_plan(80, None, T0, f"e8b-BTC-L-{T0 + 3600}", mode="taker")
    ask = lambda t: strat.reserve_entry("BTC/USDC:USDC", "limit", 1, 100, t, "long", None, None)  # noqa: E731
    old = []
    monkeypatch.setattr(Trade, "get_trades_proxy", lambda **k: old)
    assert ask(tag) is True and ask(F.encode_plan(80, None, T0, "别的", mode="taker")) is False
    trade = SimpleNamespace(enter_tag=tag, open_date_utc=datetime.fromtimestamp(T0 + 3650, timezone.utc))
    old.append(trade)
    assert ask(tag) is False
    at = lambda t: strat.strategy_exit("p", trade, datetime.fromtimestamp(t, timezone.utc), 100, None)  # noqa: E731
    assert at(T0 + 3600 + 86399) is None and at(T0 + 3600 + 86400) == "follow_24h"


# ---------------------------------------------------------------- 附加配置
def merged(tmp_path, monkeypatch):
    from freqtrade.configuration.load_config import load_from_files

    lim = tmp_path / "limits.json"
    lim.write_text(json.dumps({"fw_limits": LIMITS}), "utf-8")
    return load_from_files([str(ROOT / "user_data" / "config-sim-hyperliquid.json"), str(OVERLAY), str(lim)])


def test_overlay_is_separate_and_simulated(tmp_path, monkeypatch):
    base = json.loads((ROOT / "user_data" / "config-sim-hyperliquid.json").read_text("utf-8"))
    c = merged(tmp_path, monkeypatch)
    assert c["dry_run"] is True and c["fw_sim_only"] is True and c["strategy"] == "Follow0x9e8b"
    assert c["bot_name"] != base["bot_name"] and "follow-0x9e8b" in c["db_url"]
    assert c["fw_limits"]["max_positions"] == {"crypto": 5, "us_equity": 5, "commodity": 5}
    assert c["fw_limits"]["max_net_exposure_r"] == base["fw_limits"]["max_net_exposure_r"]
    assert c["fw_asset_classes"]["us_equity"] == base["fw_asset_classes"]["us_equity"]
    assert c["pairlists"][0]["pairlist_url"].endswith("/".join(S.PAIRS))
    own = json.loads(OVERLAY.read_text("utf-8"))["fw_limits"]
    assert not {"risk_per_trade", "max_open_risk"} & set(own)     # 风险额度由用户填


def test_overlay_covers_every_default_excluded_symbol(tmp_path, monkeypatch):
    c = A.parse_classes(merged(tmp_path, monkeypatch))["commodity"]
    assert set(c["pairs"]) == {f"XYZ-{x}/USDC:USDC" for x in A.DEFAULT_TRADFI_EXCLUDE}


@pytest.mark.real_defaults
def test_refuses_to_start_without_user_limits(tmp_path):
    s = S.Follow0x9e8b(cfg(tmp_path, fw_limits={}))
    s.dp = SimpleNamespace(runmode=SimpleNamespace(value="dry_run"))
    with pytest.raises(ValueError, match="risk_per_trade"):
        s.bot_start()


def test_service_example_is_not_installed_and_uses_own_directory():
    text = (ROOT / "deploy" / "follow" / "s03-follow-0x9e8b.service.example").read_text("utf-8")
    assert "User=s03trader" in text and "/opt/s03/ft-s03" not in text and "EnvironmentFile" not in text
    assert "follow-0x9e8b.json" in text and "--strategy Follow0x9e8b" in text
    assert not list((ROOT / "deploy" / "systemd").glob("*follow*"))
