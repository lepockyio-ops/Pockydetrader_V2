"""v2.103 审核修复（新闻、对账、影子账本与低级别问题）。"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from fwresearch import eqn, universe as U, usdata as UD  # noqa: E402
from s03ft import live, reports as R, testnet_ops as T  # noqa: E402
from test_v222 import NOW, FakeClient, rest  # noqa: E402
from test_v277_live import BTC, bounds, con, data, enter, rec, write_bars  # noqa: E402,F401
from test_v290_shadow_costs import END, pos  # noqa: E402

HACK = "Radiant Capital 遭黑客攻击"


# ------------------------------------------------------------------ 新闻采集
def runner(tmp_path, pages):
    return eqn.Runner(str(tmp_path / "ev.json"), str(tmp_path / "arch"), poll_s=0.02, client=FakeClient(pages))


def targets(tmp_path):
    return {e["target"] for e in json.loads((tmp_path / "ev.json").read_text("utf-8"))["events"]}


def test_failed_batch_is_fetched_again(tmp_path, monkeypatch):
    old = rest(1, "普通快讯", [], NOW - timedelta(hours=1))
    fresh = rest(2, HACK, ["RDNT"], NOW - timedelta(seconds=20))
    r = runner(tmp_path, [[old], [fresh, old], [fresh, old]])
    r.poll_once(NOW)
    r.client.etag = "旧标签"
    real = r.store.write
    monkeypatch.setattr(r.store, "write", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    assert r.poll_once(NOW) == []
    assert not r.status["eqn_rest"]["ok"] and r.client.etag is None and 2 not in r.seen_rest
    monkeypatch.setattr(r.store, "write", real)
    r.poll_once(NOW)
    assert targets(tmp_path) == {"RDNT"} and r.status["eqn_rest"]["ok"] and 2 in r.seen_rest


def test_poll_loop_survives_unexpected_errors(tmp_path):
    r = runner(tmp_path, [])
    calls = []

    def news(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("没想到的错误")
        return [rest(2, HACK, ["RDNT"], datetime.now(timezone.utc))]

    r.client.news = news

    async def main():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.4, stop.set)
        await r.run(stop, ws=False)

    asyncio.run(main())
    assert len(calls) > 2 and targets(tmp_path) == {"RDNT"}


def test_events_from_both_threads_are_all_written(tmp_path):
    r = runner(tmp_path, [])
    errors = []

    def feed(prefix):
        try:
            for i in range(25):
                r.handle([{**eqn.normalize_rest(rest(f"{prefix}{i}", f"{prefix}{i} Protocol 遭黑客攻击", [f"{prefix}{i}"], NOW), NOW)}], NOW)
        except Exception as e:                                        # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=feed, args=(p,)) for p in ("AA", "BB")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors and len(targets(tmp_path)) == 50


# ------------------------------------------------------------------ 模拟盘对账
def test_position_amount_uses_contract_size():
    db = {"trades": [{"id": 1, "pair": "BTC/USDT:USDT", "is_short": 0, "amount": 0.05, "open_rate": 1.0}], "orders": []}
    p = {"symbol": "BTC/USDT:USDT", "contracts": 5.0, "contractSize": 0.01}
    assert T.reconcile(db, [p], [], False)["ok"]
    assert T.reconcile(db, [{**p, "contracts": 6.0}], [], False)["issues"][0]["kind"] == "amount_mismatch"
    assert T._amount({"contracts": 0.05}) == 0.05 and T._amount({"contracts": 3, "contractSize": None}) == 3


@pytest.mark.parametrize("name,stop", [("okx", {"stop": True, "ordType": "conditional"}), ("binance", {"stop": True})])
def test_exchange_orders_query_finds_stops(name, stop):
    class Api:
        id = name

        def __init__(self):
            self.options, self.asked = {}, []

        def fetch_positions(self):
            return []

        def fetch_open_orders(self, params=None):
            assert self.options["warnOnFetchOpenOrdersWithoutSymbol"] is False
            self.asked.append(params)
            return [{"id": "sl"}] if params == stop else []

    api = Api()
    _, orders, notes = T.fetch_exchange(api)
    assert [o["id"] for o in orders] == ["sl"] and not notes and api.asked == [None, {"trigger": True}, stop]


def test_ccxt_okx_needs_the_conditional_type(monkeypatch):
    """用真实的 ccxt（不联网）确认两种写法各查哪类单。"""
    ccxt = pytest.importorskip("ccxt")
    api = ccxt.okx()
    asked = []
    monkeypatch.setattr(api, "load_markets", lambda *a, **k: {})
    monkeypatch.setattr(api, "privateGetTradeOrdersAlgoPending", lambda q: asked.append(q["ordType"]) or {"data": []}, raising=False)
    api.fetch_open_orders(params={"stop": True})
    api.fetch_open_orders(params={"stop": True, "ordType": "conditional"})
    assert asked == ["trigger", "conditional"]


# ------------------------------------------------------------------ 影子账本：跳空越过止损
@pytest.mark.parametrize("side,limit,stop,opened", [("enter_long", 99.5, 98.0, 98.05), ("enter_long", 99.5, 98.0, 98.0),
                                                    ("enter_long", 99.5, 98.0, 95.0), ("enter_short", 100.5, 102.0, 105.0)])
def test_limit_filled_by_gap_through_stop_has_finite_loss(con, data, side, limit, stop, opened):  # noqa: F811
    b = bounds(limit_valid_min=600)
    pid = rec(b, con, data, [enter(action=side, stop=stop, order_type="limit", limit_price=limit)])["results"][0]["position_id"]
    lo, hi = min(opened, stop) - 0.5, max(opened, stop) + 0.5
    lows, highs = ([99.9] * 201 + [lo], None) if side == "enter_long" else (None, [100.1] * 201 + [hi])
    write_bars(data, BTC, "1h", [100.0] * 201 + [opened], END + timedelta(hours=2), opens=[100.0] * 201 + [opened],
               **({"lows": lows} if lows else {"highs": highs}))
    live.update(b, con, END + timedelta(hours=2, minutes=1), data)
    p = pos(con, pid)
    assert p["entry_price"] == limit and p["close_reason"] == "stop"
    assert -6 < p["realized_r"] < -0.9


# ------------------------------------------------------------------ 研究工具
def test_membership_uses_first_bar_without_listing_date():
    idx = pd.date_range("2026-03-01", periods=30, freq="D", tz="UTC")
    close = pd.DataFrame({"A": 1.0, "B": 1.0, "C": float("nan")}, index=idx)
    close.loc[: idx[4], "B"] = float("nan")
    m = U.listing_membership(idx, ["A", "B", "C"], {"A": "2026-03-10", "B": "", "C": ""}, 7, close)
    assert m["A"].idxmax() == idx[16] and m["B"].idxmax() == idx[12] and not m["C"].any()


def test_pull_continues_after_a_gap():
    step, have = UD.TF_MS["1h"], {*range(0, 50), *range(400, 500)}

    def fetch(symbol, tf, since, limit):
        return [[i * step, 1, 1, 1, 1, 1] for i in range(since // step + (since % step > 0), since // step + limit) if i in have]

    assert [r[0] // step for r in UD._pull(fetch, "X", "1h", 0, 500 * step)] == sorted(have)


@pytest.mark.parametrize("v,text,ok", [
    (42000, "阻力 142000", False), (42000, "阻力 420001", False), (42000, "阻力 42,000 附近", True), (200, "支撑 1,200", False),
    (42000, "支撑42000，43000", True), (43000, "支撑42000，43000", True), (43000, "42000,43000", True), (42000, "42000,43000", True),
    (1200, "1 200 点", True), (1200, "1200.00", True), (1200, "1200.5", False), (0.65, "10.65", False), (0.65, "0.650", True),
    (48000, "48k", True), (48000, "148k", False), (100, "支撑 100，200", True), (200, "支撑 100，200", True), (42000, "42000usdt。", True)])
def test_number_must_be_a_whole_number_in_the_text(v, text, ok):
    assert R._number_in_text(v, text) is ok


def test_failed_permutation_is_retried_on_resume(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "research"))
    import prevalidate as PV

    monkeypatch.chdir(tmp_path)
    (tmp_path / "user_data/data/okx/futures").mkdir(parents=True)
    monkeypatch.setattr(PV, "permuted_datadir", lambda *a: [])
    ran, broken = [], {1}

    class M:
        def record_backtest(self, *a, **k):
            pass

        def run_freqtrade(self, name, tr, x, out, datadir=None, detail=False):
            i = int(str(out).rsplit("-", 1)[1])
            ran.append(i)
            return {"status": "failed" if i in broken else "ok"}, None if i in broken else pd.DataFrame({"profit_abs": [1.0]})

    monkeypatch.setattr(PV, "_pnl", lambda t: None if t is None else float(t["profit_abs"].sum()))
    monkeypatch.setattr(PV.P, "mcpt_check", lambda real, perms, th: {"n": len(perms)})
    go = lambda: PV._mcpt(M(), "i", {}, {"id": "f"}, "okx", ["BTC/USDT:USDT"], "t", None, {"n_perm": 3}, 1, tmp_path,  # noqa: E731
                          {"status": "ok", "pnl": 5.0})
    assert go()["n_failed"] == 1 and ran == [0, 1, 2]
    broken.clear()
    assert go() | {"log": "", "notes": []} == {"n": 3, "log": "", "seed": 1, "notes": [], "n_failed": 0} and ran == [0, 1, 2, 1]


@pytest.mark.parametrize("cmd", ["prevalidate --idea abc", "entry-signal --idea abc", "portfolio-verify --run r1"])
def test_openclaw_research_agent_can_run_documented_commands(cmd):
    from test_deploy import _allowed

    assert _allowed("s03-research", "s03ft", f"research {cmd}") and not _allowed("s03-research", "s03ft", f"research {cmd}; rm x")
