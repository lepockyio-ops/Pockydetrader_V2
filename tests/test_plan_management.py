"""计划簿离线验收。使用真实 SQLite 和合成行情，禁止交易代理、网络及启动进程。"""
import io
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from s03ft import cli, market, plans
from test_v255_observation import NOW, PAIR, args, capture, decision, write


@pytest.fixture
def env(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("计划管理触达外部接口")
    monkeypatch.setattr(cli, "gate_call", forbidden)
    monkeypatch.setattr(cli.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(cli.subprocess, "run", forbidden)
    monkeypatch.setenv("S03_OBSERVATIONS_DB", str(tmp_path / "观察.sqlite"))
    monkeypatch.setenv("S03_PLANS_DB", str(tmp_path / "计划.sqlite"))
    write(tmp_path)
    return tmp_path


def call(*argv, now=NOW):
    a = cli.build_parser().parse_args(["plan", *map(str, argv)])
    return plans.run(a, now)


def init(total=10, per=8):
    return call("init", "--total", total, "--per-plan", per)


def origin(root, wake="one", view="long", pair=PAIR, replay=False, missing=False):
    def observe(argv, d=None):
        return market.run(cli.build_parser().parse_args(argv), NOW, io.StringIO(json.dumps(d)))
    cmd = capture(root, wake=wake)
    if pair != PAIR:
        cmd[cmd.index(PAIR)] = pair
        new = pair.replace("/", "_").replace(":", "_") + "-1h-futures.csv"
        (root / new).write_bytes((root / "TEST_USDT_USDT-1h-futures.csv").read_bytes())
    if replay:
        cmd.extend(["--as-of", NOW.isoformat()])
    sid = observe(cmd)["snapshot_id"]
    if not missing:
        observe(args("observe", wake), decision(sid, view))
    return ("submit", "--wake-id", wake, "--snapshot-id", sid, "--units", "6")


def new(root, view="long"):
    init()
    return call(*origin(root, view=view))["plan"]["id"]


def event(pid, kind, eid, order="try1", price=None, now=NOW):
    cmd = [kind] if kind in ("cancel", "price") else ["simulate", kind, "--order-id", order]
    cmd.extend(["--plan-id", pid, "--event-id", eid])
    if price is not None:
        cmd.extend(["--price", price])
    return call(*cmd, now=now)


def check(res, state, reserved):
    assert res["plan"]["state"] == state
    assert res["budget"]["reserved"] == reserved
    assert res["budget"]["available"] == res["budget"]["total"] - reserved


@pytest.mark.parametrize("settings", [(0, 1), (1, 0), (1, 2), (2**63, 10)])
def test_budget_requires_explicit_valid_limits(env, settings):
    with pytest.raises(ValueError):
        init(*settings)
    init()
    with pytest.raises(ValueError):
        init(100, 100)


def test_foreign_database_never_modified(env, monkeypatch):
    origin(env)
    monkeypatch.setenv("S03_PLANS_DB", os.environ["S03_OBSERVATIONS_DB"])
    with pytest.raises(ValueError):
        init()
    other = env / "other.sqlite"
    db = sqlite3.connect(other)
    db.execute("CREATE TABLE other(k)")
    db.close()
    monkeypatch.setenv("S03_PLANS_DB", str(other))
    before = other.read_bytes()
    with pytest.raises(ValueError):
        init()
    assert before == other.read_bytes()


@pytest.mark.parametrize("kw", [{"view": "wait"}, {"replay": True}, {"missing": True}])
def test_no_conversion_of_replays_wait_or_missing(env, kw):
    init()
    with pytest.raises(ValueError):
        call(*origin(env, **kw))
    assert call("list")["plans"] == []


def test_source_integrity_and_freshness(env):
    init()
    cmd = origin(env)
    with pytest.raises(ValueError):
        call(*cmd, now=NOW + timedelta(hours=1))
    with pytest.raises(ValueError):
        call(*cmd, now=NOW - timedelta(seconds=1))
    db = sqlite3.connect(os.environ["S03_OBSERVATIONS_DB"])
    with db:
        db.execute("UPDATE observations SET decision_hash='broken'")
    db.close()
    with pytest.raises(ValueError, match="校验"):
        call(*cmd)


def test_submit_idempotence_and_terminal_state(env):
    init()
    cmd = origin(env)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: call(*cmd), range(2)))
    assert sorted(r["duplicate"] for r in results) == [False, True]
    p = results[0]["plan"]["id"]
    for r in results:
        check(r, "waiting", 6)
        assert r["plan"]["id"] == p
    with pytest.raises(ValueError, match="不一致"):
        call(*cmd[:-1], 4)
    check(event(p, "cancel", "cancel1"), "cancelled", 0)
    assert event(p, "cancel", "cancel1")["duplicate"]
    with pytest.raises(ValueError, match="冲突"):
        event(p, "price", "cancel1", price=100)
    check(call(*cmd), "cancelled", 0)
    with pytest.raises(ValueError):
        event(p, "placed", "a", price=100)
    assert len(call("show", "--plan-id", p)["events"]) == 2


def test_budget_concurrency(env):
    init()
    commands = [origin(env), origin(env, "two", pair="ALT/USDT:USDT")]
    def attempt(cmd):
        try:
            return call(*cmd)
        except ValueError as e:
            assert "额度" in str(e)
    with ThreadPoolExecutor(2) as pool:
        result = list(pool.map(attempt, commands))
    assert result.count(None) == 1
    assert call("recover")["budget"]["reserved"] == 6


def test_budget_and_pair_guard(env):
    init(20, 8)
    cmd = origin(env)
    for bad in (0, -1, 9):
        with pytest.raises(ValueError):
            call(*cmd[:-1], bad)
    one = call(*cmd)
    other = origin(env, "other", "short")
    with pytest.raises(ValueError, match="合约"):
        call(*other)
    event(one["plan"]["id"], "cancel", "cancel")
    check(call(*other), "waiting", 6)


@pytest.mark.parametrize("view,price", [("long", 98), ("short", 102)])
def test_invalidation(env, view, price):
    pid = new(env, view)
    check(event(pid, "price", "e1", price=100), "waiting", 6)
    check(event(pid, "price", "e2", price=price), "invalidated", 0)


@pytest.mark.parametrize("price", ["nan", "inf", -2, 103])
def test_invalid_placement(env, price):
    pid = new(env)
    with pytest.raises(ValueError):
        event(pid, "placed", "a", price=price)
    check(call("show", "--plan-id", pid), "waiting", 6)


def test_timeout_and_late_events(env):
    pid = new(env)
    check(event(pid, "placed", "a", price=100), "pending", 6)
    with pytest.raises(ValueError):
        event(pid, "placed", "b", "try2", 100)
    check(event(pid, "timeout", "c"), "cancelling", 6)
    check(event(pid, "empty", "d"), "waiting", 6)
    with pytest.raises(ValueError):
        event(pid, "placed", "e", price=100)
    check(event(pid, "placed", "e", "try2", 100), "pending", 6)
    with pytest.raises(ValueError):
        event(pid, "filled", "late", "try1")
    assert event(pid, "empty", "d")["duplicate"]
    check(event(pid, "filled", "f", "try2"), "filled", 6)
    check(event(pid, "closed", "g", "try2"), "closed", 0)


@pytest.mark.parametrize("kind,terminal", [("price", "invalidated"), ("cancel", "cancelled")])
def test_pending_invalidation_or_cancel(env, kind, terminal):
    pid = new(env)
    event(pid, "placed", "a", price=100)
    check(event(pid, kind, "b", price=97 if kind == "price" else None), "cancelling", 6)
    check(event(pid, "empty", "c"), terminal, 0)


def test_partial_cancel_race_and_restart(env):
    pid = new(env)
    event(pid, "placed", "a", price=100)
    event(pid, "cancel", "b")
    check(event(pid, "partial", "c"), "cancelling", 6)
    with pytest.raises(ValueError):
        event(pid, "empty", "d")
    check(event(pid, "unknown", "e"), "unknown", 6)
    assert call("recover")["reconcile"] == [pid]
    other = origin(env, "two", pair="ALT/USDT:USDT")
    with pytest.raises(ValueError, match="核对"):
        call(*other[:-1], 2)
    check(event(pid, "filled", "f"), "filled", 6)
    later = NOW + timedelta(days=2)
    with pytest.raises(ValueError):
        event(pid, "cancel", "g", now=later)
    assert call("recover", now=later)["reconcile"] == [pid]
    check(event(pid, "closed", "h", now=later), "closed", 0)


@pytest.mark.parametrize("state", ["waiting", "pending", "unknown", "partial", "timeout"])
def test_restart_at_expiry_and_repeated_sweeps(env, state):
    pid = new(env)
    if state != "waiting":
        event(pid, "placed", "a", price=100)
    if state in ("unknown", "partial", "timeout"):
        event(pid, state, "b")
    due = NOW + timedelta(days=1)
    with pytest.raises(ValueError):
        event(pid, "placed", "late", "new", 100, due)
    assert call("recover", now=due) == call("recover", now=due)
    r = call("show", "--plan-id", pid, now=due)
    assert sum(e["kind"] == "expire" for e in r["events"]) == 1
    if state == "waiting":
        check(r, "expired", 0)
    else:
        check(r, "unknown" if state == "unknown" else "cancelling", 6)
        if state == "partial":
            check(event(pid, "filled", "c", now=due), "filled", 6)
        else:
            check(event(pid, "empty", "c", now=due), "expired", 0)
    with pytest.raises(ValueError, match="时钟"):
        call("list", now=NOW)


def test_failed_journal_write_rolls_back_reservation(env):
    init()
    db = sqlite3.connect(os.environ["S03_PLANS_DB"])
    db.execute("CREATE TRIGGER fail BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'test'); END")
    db.close()
    with pytest.raises(sqlite3.IntegrityError):
        call(*origin(env))
    r = call("list")
    assert not r["plans"] and r["budget"]["reserved"] == 0


def test_cli_flag_and_error(env, capsys):
    assert cli.main(["plan", "init", "--total", "8", "--per-plan", "4"]) == 0
    assert json.loads(capsys.readouterr().out)["executable"] is False
    assert cli.main(["plan", "show", "--plan-id", "missing"]) == 1
    assert not json.loads(capsys.readouterr().out)["ok"]


def test_recovery_rejects_inconsistent_journal(env):
    pid = new(env)
    event(pid, "placed", "a", price=100)
    db = sqlite3.connect(os.environ["S03_PLANS_DB"])
    with db:
        db.execute("DELETE FROM events WHERE kind='placed'")
    db.close()
    with pytest.raises(ValueError, match="事件记录"):
        call("recover", now=NOW + timedelta(days=2))


def test_frozen_copy_survives_loss_of_observation_db(env):
    pid = new(env, view="short")
    os.unlink(os.environ["S03_OBSERVATIONS_DB"])
    r = call("recover")
    assert r["plans"][0]["side"] == "short"
    assert not r["plans"][0]["executable"]
    assert call("show", "--plan-id", pid)["source"]["decision_hash"] == pid
    check(event(pid, "cancel", "cancel"), "cancelled", 0)


def test_unknown_after_timeout_never_rearms_cancelled_plan(env):
    pid = new(env)
    event(pid, "placed", "a", price=100)
    event(pid, "timeout", "b")
    event(pid, "unknown", "c")
    check(event(pid, "cancel", "d"), "unknown", 6)
    check(event(pid, "empty", "e"), "cancelled", 0)


@pytest.mark.parametrize("corruption", ["partial=0", "cancel_to='waiting'"])
def test_recovery_blocks_loss_of_cancel_or_fill_evidence(env, corruption):
    pid = new(env)
    event(pid, "placed", "a", price=100)
    event(pid, "cancel", "b")
    event(pid, "partial", "c")
    db = sqlite3.connect(os.environ["S03_PLANS_DB"])
    try:
        with db:
            db.execute("UPDATE plans SET " + corruption)
        with pytest.raises(ValueError, match="事件记录"):
            call("recover")
        with pytest.raises(ValueError, match="事件记录"):
            event(pid, "empty", "d")
        assert db.execute("SELECT units FROM plans WHERE active=1").fetchone() == (6,)
    finally:
        db.close()
