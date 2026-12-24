"""v2.95：交易计划（AgentPlan）入场答复丢失后自动查单、撤单、平仓。逐条规则在 test_v293；这里测接到交易计划后的行为。"""
import sqlite3
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from s03ft import live_order, live_recover as rec
from test_v261_agent_plan import NOW, PAIR, book, env, plan_gate, request, signal, submit, confirm  # noqa: F401
from test_v262_plan_sync import claimed
from test_v293_lost_entry import Venue

import AgentPlan as strategy  # noqa: E402
import alerts_core  # noqa: E402
import binance_monitor  # noqa: E402

pytestmark = pytest.mark.real_defaults
DB = "execution.sqlite"


@pytest.fixture
def lost(env, monkeypatch):
    pid, _ = claimed(env)
    strategy.Trade.get_trades_proxy.side_effect = None
    strategy.Trade.get_trades_proxy.return_value = []                        # 答复丢失：本地没有交易
    v = Venue()
    env.s.dp._exchange = v
    monkeypatch.setattr(env.s, "validate_settings", lambda: None)
    env.s.wallets = NS(update=Mock(), get_total_stake_amount=lambda: 10000,
                       get_all_positions=lambda: {PAIR: v.pos} if v.pos else {})
    known = set()
    monkeypatch.setattr(strategy.Order, "order_by_id", lambda oid: oid if oid in known else None)
    clock = NS(now=NOW)
    monkeypatch.setattr(strategy, "_now", lambda: clock.now)

    def run(after=0):
        clock.now += timedelta(seconds=after)
        env.s.sync_plan_orders()
        return book.manage(pid, False, clock.now)["state"]

    def entry(*a, **kw):
        v.entry(*a, **{"symbol": PAIR, "price": 100., "at": NOW, **kw})
    return NS(env=env, v=v, pid=pid, run=run, clock=clock, entry=entry, known=known,
              results=lambda: book.lost_results(clock.now, 86400))


def test_resting_order_is_cancelled_and_released(lost):
    lost.entry()
    assert lost.run() == "cancelled" and lost.v.cancelled == ["e1"] and lost.v.sent == []
    assert [r["event"] for r in lost.results()] == ["unfilled"] and not book.lost_halted(lost.clock.now)


def test_filled_entry_is_closed_after_revocation_and_halts_the_day(lost):
    book.HOLD.touch()                                                        # 撤权后也执行：只减少风险
    lost.entry("closed", 1.)
    assert lost.run() == "claimed"
    sent, = lost.v.sent
    assert (sent["side"], sent["amount"], sent["reduceOnly"]) == ("sell", 1., True)
    assert lost.run(rec.RETRY_S) == "closed" and len(lost.v.sent) == 1
    assert lost.results()[0]["gross_pnl"] == pytest.approx(0.6)
    book.HOLD.unlink()
    with pytest.raises(ValueError, match="答复丢失"):
        lost.env.s._entry_authorization(PAIR, lost.clock.now)
    assert lost.env.s._authorization(PAIR, lost.clock.now)                   # 管理已有持仓不受影响
    lost.env.clock.now.return_value = lost.clock.now
    got = lost.env.service.handle({"op": "list"})
    assert got["entry_blocked"] == live_order.LOST_HALT and got["lost_entries"][0]["event"] == "closed" and got["plans"] == []
    midnight = (NOW + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    assert book.lost_halted(midnight - timedelta(seconds=1)) and not book.lost_halted(midnight)


def test_halt_refuses_new_plan_at_submit(env, monkeypatch):
    monkeypatch.setattr(live_order, "_lost_halted", lambda db, now: True)
    assert not env.service.handle(request())["ok"]
    with closing(sqlite3.connect(book.ROOT / DB)) as db:
        assert db.execute("SELECT count(*) FROM execution").fetchone()[0] == 0


def test_halt_between_submit_and_entry_gives_no_signal(env, monkeypatch):
    submit(env)
    monkeypatch.setattr(book, "lost_halted", lambda now: True)
    assert signal(env) is None


def test_short_plan_is_closed_with_buy(env, monkeypatch):
    pid = submit(env, side="short")
    assert confirm(env, signal(env), "short")
    assert book.lost_context(pid, NOW)["side"] == -1


def test_never_arrived_is_released_only_after_wait(lost):
    assert lost.run() == lost.run(rec.MISSING_S - 1) == "claimed"
    assert lost.run(rec.RETRY_S) == "cancelled" and lost.results()[0]["event"] == "never_arrived"


@pytest.mark.parametrize("setup", [
    lambda s: s.entry(amount=2.),
    lambda s: (s.entry(), s.entry(oid="e2")),
    lambda s: (s.entry("closed", 1.), setattr(s.v.pos, "side", "short")),
    lambda s: (s.entry("closed", 1.), s.v.orders.clear()),
    lambda s: setattr(s.v, "down", True),
])
def test_mismatch_touches_nothing_and_is_reported(lost, setup):
    setup(lost)
    for wait in (0, rec.MISSING_S, rec.MISSING_S):
        assert lost.run(wait) == "claimed"
    assert lost.v.sent == lost.v.cancelled == []
    i, = book.issues(lost.clock.now, 120)
    assert i["kind"] == "unverified" and i["age_s"] == 2 * rec.MISSING_S
    a, = alerts_core.AlertEngine().check_live_book([i], plan=True)
    assert a.rule == "live_book_stuck" and "交易计划" in a.detail


def test_other_exchange_and_known_order_are_left_alone(lost, monkeypatch):
    lost.entry()
    lost.known.add("e1")
    assert lost.run() == "claimed" and lost.v.cancelled == []
    lost.known.clear()
    monkeypatch.setattr(rec, "EXCHANGES", ())
    assert lost.run(rec.RETRY_S) == "claimed" and lost.v.cancelled == []


def test_monitor_reads_plan_book(lost):
    lost.entry("closed", 1.)
    lost.run()
    lost.run(rec.RETRY_S)
    m = NS(cfg=binance_monitor.MonitorConfig(plan_book=str(book.ROOT / DB)), LOST_WINDOW_S=3600, journal=Mock())
    m.engine = alerts_core.AlertEngine()
    now = lost.clock.now.timestamp()
    a, = m.engine.check_lost_entries(binance_monitor.BinanceMonitor.lost_entries(m, now, True), now, plan=True)
    assert a.severity == alerts_core.SEV_CRIT and "交易计划" in a.detail and "已自动平仓" in a.detail
    assert binance_monitor.BinanceMonitor.live_book_issues(m, now, True) == []
    m.journal.write.assert_not_called()


def test_old_book_is_upgraded_and_records_are_append_only(lost):
    path = book.ROOT / DB
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE lost_entry")
    assert book.lost_results(NOW, 60) == [] and not book.lost_halted(NOW)
    lost.entry()
    assert lost.run() == "cancelled"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        for q in ("UPDATE lost_entry SET event='x'", "DELETE FROM lost_entry"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(q)
