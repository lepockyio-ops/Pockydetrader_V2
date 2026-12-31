"""v2.105：Follow0x9e8b 的回测（重放历史成交）与 s03ft follow。行情与成交都是假的，不联网。"""
from __future__ import annotations

import gzip
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from test_v2104_follow import ROOT, Book, F, FF, S, cfg

from s03ft import follow as W

A, B = FF.HISTORY[1], FF.HISTORY[2]                             # 信号取用的范围
T = A + 10 * 86400                                              # 整点


def save(book, tmp):
    f = tmp.joinpath(*S.FILLS)
    f.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(f, "wt", encoding="utf-8") as h:
        h.writelines(json.dumps(r) + "\n" for r in book.rows)
    return f


def book():
    b = Book()
    b.add(A - 5 * 86400, "OLD", 100)
    return b


def backtester(tmp, b):
    save(b, tmp)
    s = S.Follow0x9e8b(cfg(tmp, runmode=SimpleNamespace(value="backtest")))
    s.validate_settings()
    return s


def candles(start, n, price=100.0):
    return pd.DataFrame({"date": pd.date_range(pd.Timestamp(start, unit="s", tz="UTC"), periods=n, freq="1h"), "open": price, "close": price})


def test_history_range_matches_the_original_test():
    iso = [datetime.fromtimestamp(t, timezone.utc).date().isoformat() for t in FF.HISTORY]
    assert iso == ["2026-07-01", "2026-08-01", "2026-12-24"]


def test_replay_only_uses_the_seen_period(tmp_path):
    b = book()
    b.add(A - 60, "SOL", 60_000)                                 # 8 月 1 日以前触发
    b.add(T, "BTC", 60_000)
    b.add(T, "@107", 90_000)                                     # 现货
    b.add(B + 60, "ETH", 60_000)                                 # 留给模拟盘判断的新成交
    tr = FF.replay(save(b, tmp_path))
    assert [s["coin"] for s in tr.sig] == ["BTC"] and tr.last < B * 1000


def test_replay_is_causal(tmp_path):
    """去掉某一刻之后的全部成交，之前的信号不变。"""
    b = book()
    for i, (c, usd) in enumerate([("BTC", 60_000), ("ETH", -70_000), ("BTC", -130_000), ("SOL", 51_000), ("ETH", 90_000)]):
        b.add(T + i * 40 * 3600 + 17, c, usd)
    full = FF.replay(save(b, tmp_path)).sig
    assert len(full) >= 4
    rows = b.rows
    for s in full:
        b.rows = [r for r in rows if r["time"] <= s["trig"] * 1000]
        assert FF.replay(save(b, tmp_path)).sig == [x for x in full if x["trig"] <= s["trig"]]


def test_backtest_needs_saved_fills(tmp_path):
    s = S.Follow0x9e8b(cfg(tmp_path, runmode=SimpleNamespace(value="backtest")))
    with pytest.raises(ValueError, match="follow data"):
        s.validate_settings()


@pytest.mark.parametrize("bad", [{"dry_run": False}, {"fw_sim_only": False}, {"exchange": {"name": "okx"}}])
def test_backtest_only_with_the_local_sim_config(tmp_path, bad):
    save(book(), tmp_path)
    with pytest.raises(ValueError, match="只能用"):
        S.Follow0x9e8b(cfg(tmp_path, **{"runmode": SimpleNamespace(value="backtest"), **bad})).validate_settings()


@pytest.mark.parametrize("usd,col,stop", [(60_000, "enter_long", 80.0), (-60_000, "enter_short", 120.0)])
def test_signal_row_is_the_candle_before_the_entry_hour(tmp_path, monkeypatch, usd, col, stop):
    monkeypatch.setattr(FF, "post", lambda b: pytest.fail("回测不能联网"))
    monkeypatch.setattr(F.FrameworkStrategy, "bot_loop_start", lambda *a, **k: None)
    b = book()
    b.add(T + 1800, "BTC", usd)                                  # 10:30 触发 → 11:00 进场 → 写在 10:00 那根
    s = backtester(tmp_path, b)
    s.bot_loop_start(datetime.fromtimestamp(T, timezone.utc))
    df = s.populate_entry_trend(candles(T - 5 * 3600, 12), {"pair": "BTC/USDC:USDC"})
    hit = df[df.get(col) == 1]
    assert len(hit) == 1 and hit["date"].iloc[0].timestamp() == T and hit["fw_stop"].iloc[0] == pytest.approx(stop)
    assert "enter_tag" not in s.populate_entry_trend(candles(T - 5 * 3600, 12), {"pair": "ETH/USDC:USDC"})


def test_reserve_entry_uses_backtest_time(tmp_path, monkeypatch):
    from freqtrade.persistence import Trade

    monkeypatch.setattr(Trade, "get_trades_proxy", lambda **k: [])
    b = book()
    b.add(T + 60, "BTC", 60_000)
    s = backtester(tmp_path, b)
    tag = F.encode_plan(80, None, T, f"e8b-BTC-L-{T + 3600}", mode="taker")
    ask = lambda t: s.reserve_entry("BTC/USDC:USDC", "limit", 1, 100, tag, "long", datetime.fromtimestamp(t, timezone.utc), None)  # noqa: E731
    assert ask(T + 3600) is True and ask(T + 7200) is False


def test_backtest_fills_at_the_exact_open(tmp_path, monkeypatch):
    """开盘价是那根最高价时，取整会落到 K 线外，freqtrade 就当成没成交（实测漏掉过一笔 ZEC）。"""
    monkeypatch.setattr(F.FrameworkStrategy, "custom_entry_price", lambda *a, **k: 818.4)
    now = datetime.fromtimestamp(T, timezone.utc)
    s = backtester(tmp_path, book())
    assert s.custom_entry_price("ZEC/USDC:USDC", None, now, 818.42, None, "short") == 818.42
    assert S.Follow0x9e8b(cfg(tmp_path)).custom_entry_price("ZEC/USDC:USDC", None, now, 818.42, None, "short") == 818.4


# ---------------------------------------------------------------- s03ft follow
def test_rule_trades_open_to_open_with_24_funding_hours(tmp_path):
    (tmp_path / "futures").mkdir()
    k = candles(T, 30)
    k["open"] = [100.0 + i for i in range(30)]
    k.to_feather(W._feather(tmp_path, "BTC/USDC:USDC", "1h-futures"))
    f = candles(T, 30, 0.0001).rename(columns={"open": "funding_rate"})
    f.to_feather(W._feather(tmp_path, "BTC/USDC:USDC", "1h-funding_rate"))
    sig = [dict(coin="BTC", side=x, trig=T + 60, entry=T + 3600) for x in (1, -1)] + [dict(coin="ETH", side=1, trig=T, entry=T + 3600)]
    rows, lost = W.rule_trades(S, tmp_path, sig)
    g = 125 / 101 - 1
    assert [r["gross"] for r in rows] == pytest.approx([g, -g]) and [r["funding"] for r in rows] == pytest.approx([-0.0024, 0.0024])
    assert rows[0]["net"] == pytest.approx(g - 0.0024 - 0.0011) and lost == [f"e8b-ETH-L-{T + 3600}"]


def test_compare_lines_up_signals_and_explains_skips():
    sig = [dict(coin=c, side=1, trig=t, entry=t) for c, t in (("BTC", T), ("BTC", T + 3600), ("BTC", T + 86400), ("ETH", T), ("SOL", T))]
    rule = [dict(id=S.Follow0x9e8b._id(x), open=100.0, close=110.0, gross=.1, net=.0989) for x in sig]
    at = lambda t: pd.Timestamp(t, unit="s", tz="UTC")  # noqa: E731
    trades = pd.DataFrame([dict(pair="BTC/USDC:USDC", enter_tag=F.encode_plan(80, None, T, f"e8b-BTC-L-{T}", mode="taker"), open_date=at(T),
                                close_date=at(T + 86400), open_rate=100.0, close_rate=80.0, leverage=2.0, profit_ratio=-.4022, profit_abs=-20.0,
                                exit_reason="stop_loss")])
    log = "2027 - framework_base - INFO - 资产类别检查：拒绝入场：ETH/USDC:USDC（休市）"
    r = {x["id"]: x for x in W.compare(S, sig, rule, trades, log)}
    assert r[f"e8b-BTC-L-{T}"]["fw_net"] == pytest.approx(-.2011) and r[f"e8b-BTC-L-{T}"]["fw_gross"] == pytest.approx(-.2)
    assert "冷却" in r[f"e8b-BTC-L-{T + 86400}"]["note"]
    assert "已有持仓" in r[f"e8b-BTC-L-{T + 3600}"]["note"] and "休市" in r[f"e8b-ETH-L-{T}"]["note"] and "没有原因" in r[f"e8b-SOL-L-{T}"]["note"]


def test_stats():
    assert W.stats([]) == {"n": 0}
    m = W.stats([.1, -.1, .2, 0., .3])
    assert (m["n"], m["mean"], m["median"], m["win"], m["worst"], m["ex_top1"], m["ex_top3"]) == (5, .1, .1, .6, -.1, .05, -.05)


def test_fetch_pages_until_the_end(tmp_path, monkeypatch):
    b = book()
    for i in range(4500):
        b.add(T + i, "BTC", 1)
    b.add(B + 5, "ETH", 60_000)
    monkeypatch.setattr(FF, "post", lambda q: [r for r in b.rows if q["startTime"] <= r["time"] <= q["endTime"]][:2000])
    monkeypatch.setattr(W.time, "sleep", lambda s: None)
    out = tmp_path / "x" / "fills.jsonl.gz"
    assert W.fetch_fills(S, out) == 4501
    with gzip.open(out, "rt") as h:
        assert json.loads(h.readline())["startPosition"] == "0.0"


def test_cli_registers_follow():
    from s03ft.cli import build_parser

    a = build_parser().parse_args(["follow", "backtest", "--limits", "x.json"])
    assert a.limits == "x.json" and callable(a.fn)
    assert (ROOT / "user_data" / "follow-0x9e8b.json").exists()
