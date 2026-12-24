"""v2.80（第三阶段模块 A）：临场单的收紧止损、减仓、平仓。沿用 v2.79 的离线夹具。"""
import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from s03ft import live, live_order as book
from test_v277_live import BTC, ETH, NOW as DECIDED, manage
from test_v279_live_orders import NOW, confirm, env, order, signal, submit, trade  # noqa: F401
import AgentLive as strategy


def filled(env, side="long"):
    """开仓 → 占用 → 成交并挂上交易所止损，返回 (单据编号, 影子持仓编号, 交易)。"""
    did = submit(env) if side == "long" else submit(env, action="enter_short", stop=101.5)
    tag = signal(env)
    assert confirm(env, tag, side=side, rate=100.15 if side == "long" else 99.85)
    t = trade(tag, short=side == "short")
    if side == "short":
        t.orders = [order("sell", price=99.85)]
        t.open_rate = 99.85
    t.orders.append(order("stoploss", 0., status="open", oid="sl"))
    env.s.record_plan_fill(BTC, t, t.orders[0], NOW)
    assert book.show(did, NOW)["last_order_phase"] == "protected"
    with closing(live.connect(live.LIVE_DB)) as con:
        pid = con.execute("select id from positions where decision_id = ?", (did,)).fetchone()[0]
    return did, pid, t


def ask(env, wake, *decisions):
    with closing(live.connect(live.LIVE_DB)) as con:
        out = live.record(env.b, "3", {"wake_id": wake, "decisions": list(decisions)}, con, DECIDED, env.data,
                          news_file="", events_file="")
    return [r["decision_id"] for r in out["results"] if r["accepted"]]


def gate(env, did, wake):
    return env.service.handle({"op": "manage", "decision_id": did, "wake_id": wake})


def test_tighten_reduce_exit_flow(env):
    oid, pid, t = filled(env)
    t.set_custom_data("stop_px", 98.5)
    did, = ask(env, "m1", manage("tighten", pid, stop=99.0))
    got = gate(env, did, "m1")
    assert got["ok"] and got["kind"] == "tighten" and got["id"] == oid
    assert gate(env, did, "m1")["duplicate"]
    env.s.manage_plan_stop(t, 100.6, NOW)
    assert t.get_custom_data("stop_px") == 99.0
    assert book.show(oid, NOW)["current_stop"] == 99.0
    did, = ask(env, "m2", manage("reduce", pid, fraction=0.5))
    assert gate(env, did, "m2")["ok"]
    with patch.object(env.s, "_bind_stop", return_value=99.0):
        stake, label = env.s.adjust_trade_position(t, NOW, 100.6, 0, None, 1e9, 100.6, 100.6, 0, 0)
    assert label == "al_reduce" and stake == pytest.approx(-t.stake_amount * 0.5)
    with patch.object(env.s, "_bind_stop", return_value=99.0):
        assert env.s.adjust_trade_position(t, NOW, 100.6, 0, None, 1e9, 100.6, 100.6, 0, 0) is None   # 只下一次
    did, = ask(env, "m3", manage("exit", pid))
    assert gate(env, did, "m3")["ok"]
    assert env.s.strategy_exit(BTC, t, NOW, 100.6, None) == "al_agent_exit"
    assert env.s.strategy_exit(BTC, t, NOW, 100.6, None) == "al_agent_exit"         # 已发出后保持
    outcomes = [r["outcome"] for r in book.show(oid, NOW)["requests"]]
    assert outcomes == ["applied", "reduce_signalled", "exit_signalled"]


def test_tighten_cannot_loosen_against_live_stop(env):
    oid, pid, t = filled(env)
    did, = ask(env, "m1", manage("tighten", pid, stop=99.0))
    assert gate(env, did, "m1")["ok"]
    t.set_custom_data("stop_px", 98.5)
    env.s.manage_plan_stop(t, 100.6, NOW)
    # 影子账本里止损已是 99；再交一个 98.8 的会在 record 时被影子核对拒绝，不会到代理
    assert ask(env, "m2", manage("tighten", pid, stop=98.8)) == []


def test_manage_refused_until_filled_and_protected(env):
    did_entry = submit(env)
    with closing(live.connect(live.LIVE_DB)) as con:
        pid = con.execute("select id from positions where decision_id = ?", (did_entry,)).fetchone()[0]
    did, = ask(env, "m1", manage("exit", pid))
    assert not gate(env, did, "m1")["ok"]                       # 单据还在等待，没有成交


def test_exit_blocks_further_requests_and_one_pending_per_kind(env):
    oid, pid, t = filled(env)
    a, = ask(env, "m1", manage("reduce", pid, fraction=0.3))
    assert gate(env, a, "m1")["ok"]
    b, = ask(env, "m2", manage("reduce", pid, fraction=0.3))
    assert not gate(env, b, "m2")["ok"]                         # 上一次减仓还没执行
    d, = ask(env, "m3", manage("tighten", pid, stop=99.0))      # 影子里先收紧、再平仓
    c, = ask(env, "m4", manage("exit", pid))
    assert gate(env, c, "m4")["ok"]
    assert not gate(env, d, "m3")["ok"]                         # 平仓请求之后不再接受其他请求


def test_manage_refused_without_authorization_but_risk_reduction_still_executes(env):
    oid, pid, t = filled(env)
    did, = ask(env, "m1", manage("exit", pid))
    assert gate(env, did, "m1")["ok"]
    book.HOLD.touch()
    assert env.s.strategy_exit(BTC, t, NOW, 100.6, None) == "al_agent_exit"     # 撤权后平仓请求照样执行
    did2, = ask(env, "m2", manage("tighten", pid, stop=99.2)) or [None]
    if did2:
        assert not gate(env, did2, "m2")["ok"]


def test_only_own_strategy_trades_are_managed(env):
    oid, pid, t = filled(env)
    did, = ask(env, "m1", manage("exit", pid))
    assert gate(env, did, "m1")["ok"]
    other = NS(**{**t.__dict__, "strategy": "AgentPlan"})
    assert env.s._pending(other, "exit") is None


def test_gate_manage_ids_only_and_requires_manage_decision(env):
    oid, pid, t = filled(env)
    for body in ({"op": "manage", "decision_id": oid, "wake_id": "lv1"},             # 开仓决定不是管理决定
                 {"op": "manage", "decision_id": oid, "wake_id": "lv1", "stop": 99}):
        assert not env.service.handle(body)["ok"]


def test_risk_module_hooks(env):
    oid, pid, t = filled(env)
    fake = NS(allow_entry=lambda *a: ["当日亏损熔断"], allow_manage=lambda pair, action, now: [])
    with patch.object(strategy, "live_risk", fake):
        submit_id = submit(env, "lv9", pair=ETH, stop=49.3)
        assert env.s.risk_gate(ETH, "long", 0.5, NOW) == ["当日亏损熔断"]
    with patch.object(strategy, "live_risk", None):
        assert env.s.risk_gate(ETH, "long", 0.5, NOW)            # v2.88：模块不可用 = 拒绝
    assert submit_id


def test_v279_book_upgrades_in_place(env, tmp_path, monkeypatch):
    root = tmp_path / "old"
    root.mkdir()
    monkeypatch.setattr(book, "ROOT", root)
    with closing(sqlite3.connect(root / "execution.sqlite")) as db, db:
        db.executescript(book.SCHEMA + "PRAGMA user_version=1;")
    assert book.list_orders(NOW) == []
    with closing(sqlite3.connect(root / "execution.sqlite")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("select count(*) from sqlite_master where name = 'manage_request'").fetchone()[0] == 1


def test_driver_forwards_manage_and_shows_live_orders(tmp_path):
    from test_v277_live import Fake, bounds, driver, _env

    scan = {"ok": True, "due": True, "interval_due": False, "pairs": {BTC: [{"event": "vol_spike", "detail": "x"}]},
            "us_session": {}}
    seen = {}

    class F(Fake):
        def __call__(self, cmd, **kw):
            if cmd[1:3] == ["live", "record"]:
                self.recorded = json.loads(kw["input"])
                res = [{"decision_id": "0123456789ab", "action": "tighten", "accepted": True}]
                return NS(returncode=0, stdout=json.dumps({"ok": True, "results": res}), stderr="")
            if cmd[1:3] == ["live-order", "list"]:
                return NS(returncode=0, stdout=json.dumps({"ok": True, "orders": [{"id": "x"}]}), stderr="")
            if cmd[1] == "live-order":
                self.calls.append((cmd, kw))
                return NS(returncode=0, stdout=json.dumps({"ok": True, "state": "filled"}), stderr="")
            return super().__call__(cmd, **kw)

    def trader(body):
        seen.update(body)
        return {"wake_id": body["wake_id"], "decisions": []}
    f = F({"ok": True, "blocked_reason": None, "bounds": bounds(mode="testnet")}, scan, trader)
    assert driver.main(["scan"], run=f, env=_env(tmp_path), now=lambda: DECIDED) == 0
    assert seen["live_orders"] == [{"id": "x"}]
    sent = [c[0] for c in f.calls if len(c[0]) > 1 and c[0][1] == "live-order"]
    assert sent[-2][1:3] == ["live-order", "manage"] and sent[-1][1:3] == ["live-order", "sync"]   # v2.85：最后跟随影子


def test_real_risk_module_blocks_entry_without_risk_file(env):
    from s03ft import live_risk
    submit(env)
    tag = signal(env)
    with patch.object(strategy, "live_risk", live_risk):
        assert any("risk.json" in x for x in env.s.risk_gate(BTC, "long", 0.5, NOW))
        assert not confirm(env, tag)
    assert confirm(env, tag)                                    # 风控放行时照常占用
