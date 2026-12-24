"""v2.97：临场单自动回退与锁定。离线夹具沿用 v2.79。阈值都是测试用的示例值。"""
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from s03ft import live, live_guard as G, live_order as book
from test_v277_live import BTC, ETH
from test_v279_live_orders import NOW, confirm, decide, env, save, signal, submit, trade  # noqa: F401
from test_v280_live_manage import filled

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "monitor"))
import alerts_core  # noqa: E402
import AgentLive as strategy  # noqa: E402

pytestmark = pytest.mark.real_defaults
SET = dict(enabled=True, window_days=14, max_dd_pct=5, max_data_age_min=5, max_check_age_min=15)


@pytest.fixture
def g(env, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(G, "STATE_PATH", tmp_path / "guard-state.json")
    monkeypatch.setattr(G, "LOCK_PATH", tmp_path / "guard-lock.json")
    settings(env)
    equity(env, 10000)
    env.show = env.rpc.get.return_value
    env.trades = []
    env.rpc.get.side_effect = lambda path: env.trades if path == "status" else env.show
    return env


def settings(env, **kw):
    p = env.admin / "guard.json"
    save(p, {**SET, **kw})
    os.chmod(p, 0o644)


def equity(env, value, at=NOW, **kw):
    save(book.ROOT / "user_data/fw_kill.json", {"day": at.date().isoformat(), "start_equity": 10000, "last_equity": value,
                                                "updated": live._iso(at), **kw})


def at(env, monkeypatch, t):
    env.clock.now.return_value = t
    monkeypatch.setattr(strategy, "_now", lambda: t)


def run(env):
    got = env.service.handle({"op": "guard"})
    assert got["ok"], got
    return got


def test_missing_or_disabled_changes_nothing(g):
    (g.admin / "guard.json").unlink()
    assert "没有" in run(g)["skipped"] and G.entry_problems(NOW) == []
    settings(g, enabled=False)
    assert "enabled" in run(g)["skipped"] and G.entry_problems(NOW) == []
    assert not G.STATE_PATH.exists()


def test_example_and_bad_settings(g):
    ex = json.loads((ROOT / "deploy/agent-live/guard.example.json").read_text("utf-8"))
    assert G.check_settings(ex)["enabled"] is False
    for bad in ({"window_days": 0}, {"max_dd_pct": 100}, {"max_dd_pct": True}, {"enabled": 1}, {"x": 1}):
        settings(g, **bad)
        assert "不可用" in G.entry_problems(NOW)[0], bad
        assert not g.service.handle({"op": "guard"})["ok"]
    settings(g)
    os.chmod(g.admin / "guard.json", 0o666)
    assert G.entry_problems(NOW)


def test_check_must_run_and_stay_fresh(g):
    assert "还没有运行" in G.entry_problems(NOW)[0]
    got = g.service.handle({"op": "submit", "decision_id": decide(g), "wake_id": "lv1"})
    assert not got["ok"] and "还没有运行" in got["detail"]
    r = run(g)
    assert r == {"ok": True, "locked": False, "new": False, "reasons": [], "problems": [], "drawdown_pct": 0.0}
    assert G.entry_problems(NOW + timedelta(minutes=15)) == []
    assert "没有运行" in G.entry_problems(NOW + timedelta(minutes=16))[0]
    G.STATE_PATH.write_text("[]", "utf-8")
    assert "不可用" in G.entry_problems(NOW)[0]


def test_drawdown_locks_and_blocks_entry(g):
    run(g)
    submit(g)
    tag = signal(g)
    assert tag
    equity(g, 9600)
    assert not run(g)["locked"]                                        # 4% < 5%
    equity(g, 9400)
    r = run(g)
    assert r["locked"] and r["new"] and "回撤 6.00% 超过 5%" in r["reasons"][0]
    assert len(r["cancelled"]) == 1                                    # 还没到交易所的等待单一并取消
    assert signal(g) is None and not confirm(g, tag)
    assert any(c.args[0] == "agent_live_lock" for c in g.service.journal.write.call_args_list)
    equity(g, 10000)                                                   # 权益回升不解锁
    assert run(g) == {"ok": True, "skipped": "已锁定", "locked": True, "cancelled": []}
    assert "锁定" in g.service.handle({"op": "submit", "decision_id": decide(g, "lv2", pair=ETH, stop=49.25), "wake_id": "lv2"})["detail"]


def test_lock_survives_disabling_and_only_file_removal_unlocks(g):
    run(g)
    equity(g, 9000)
    assert run(g)["locked"]
    settings(g, enabled=False)
    assert G.entry_problems(NOW)
    settings(g)
    G.LOCK_PATH.unlink()                                               # 用户解锁：回撤从现在重新算
    r = run(g)
    assert not r["locked"] and r["drawdown_pct"] == 0.0 and G.entry_problems(NOW) == []


def test_unreadable_lock_still_locks(g):
    G.LOCK_PATH.write_text("{", "utf-8")
    assert G.entry_problems(NOW) and G.status(NOW)["locked"]["at"] is None


def test_stop_missing_locks_but_position_still_managed(g, monkeypatch):
    run(g)
    submit(g)
    tag = signal(g)
    assert confirm(g, tag)
    t = trade(tag)
    g.s.record_plan_fill(BTC, t, t.orders[0], NOW)                     # 成交了但没有交易所止损
    later = NOW + timedelta(seconds=book.STUCK_S + 5)
    at(g, monkeypatch, later)
    equity(g, 10000, later)
    g.trades = [{"is_open": True, "enter_tag": tag, "pair": BTC, "trade_id": 1}]
    r = run(g)
    assert r["locked"] and r["reasons"] == [f"{BTC} 缺少交易所止损"] and r["cancelled"] == []
    assert g.s._authorization(BTC, later)                              # 管理路径不受锁定影响
    with pytest.raises(ValueError, match="锁定"):
        g.s._entry_authorization(BTC, later)
    assert g.s.cancel_pending_plan(BTC, t, later)                      # 没成交的入场单会撤


def test_mismatch_blocks_first_then_locks(g, monkeypatch):
    run(g)
    oid, _, t = filled(g)
    assert run(g)["problems"] == [f"{BTC} 执行库有单但没有持仓"]
    assert "没通过" in G.entry_problems(NOW)[0]
    g.trades = [{"is_open": True, "enter_tag": t.enter_tag, "pair": BTC, "trade_id": 1}]
    assert run(g)["problems"] == [] and G.entry_problems(NOW) == []    # 恢复一致：自动放行
    g.trades = []
    assert not run(g)["locked"]
    r = run(g)
    assert r["locked"] and r["reasons"] == [f"{BTC} 执行库有单但没有持仓"]


def test_unreadable_data_blocks_without_locking(g):
    def down(path):
        raise RuntimeError("down")
    ok = g.rpc.get.side_effect
    filled_before = run(g)
    assert not filled_before["locked"]
    g.rpc.get.side_effect = down
    for _ in range(3):
        r = run(g)
        assert not r["locked"] and "无法对账" in r["problems"][0]
    g.rpc.get.side_effect = ok
    equity(g, 10000, NOW - timedelta(minutes=6))
    assert "权益" in run(g)["problems"][0]
    equity(g, 9000, NOW - timedelta(days=1), killed=True)              # 总开关触发后文件不更新，权益仍可用
    assert run(g)["locked"]


def test_window_drops_old_peak(g, monkeypatch):
    run(g)
    later = NOW + timedelta(days=15)
    at(g, monkeypatch, later)
    equity(g, 9000, later)
    assert run(g)["drawdown_pct"] == 0.0


def test_status_text_and_alert_once(g):
    run(g)
    equity(g, 9000)
    run(g)
    st = g.service.handle({"op": "status"})
    assert st["guard"]["locked"]["reasons"]
    text = book.status_text(st)
    assert "已锁定" in text and "被拦" in text
    e = alerts_core.AlertEngine(alerts_core.AlertConfig())
    lock = st["guard"]["locked"]
    a, = e.check_live_lock(lock, 1000.0)
    assert a.rule == "live_locked" and a.severity == alerts_core.SEV_CRIT and "回撤" in a.detail
    assert e.check_live_lock(lock, 9000.0) == [] and e.check_live_lock(None, 9000.0) == []
    assert e.check_live_lock({**lock, "at": "2030-01-01T00:00:00Z"}, 9001.0)


def test_guard_request_takes_no_fields_and_has_no_unlock(g):
    assert not g.service.handle({"op": "guard", "reason": "x"})["ok"]
    assert not g.service.handle({"op": "unlock"})["ok"]


def test_cli_and_install():
    inst = (ROOT / "deploy/install.sh").read_text("utf-8")
    assert "guard.example.json" in inst and "enable --now s03-live-guard" not in inst
    unit = (ROOT / "deploy/hermes/systemd/s03-live-guard.service").read_text("utf-8")
    assert "s03ft live-order guard" in unit
