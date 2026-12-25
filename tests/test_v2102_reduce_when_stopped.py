"""v2.102（用户决定 2026-12-25）：监控过期、设了 agent-hold 或 bot 自动暂停时，agent 仍可撤单、减仓、平仓，不能开仓或收紧止损。"""
from unittest.mock import patch

import pytest

import test_v261_agent_plan as P
import test_v265_plan_manage as PM
import test_v279_live_orders as L
import test_v280_live_manage as LM
from test_v261_agent_plan import env as plan_env  # noqa: F401
from test_v277_live import manage
from test_v279_live_orders import env as live_env  # noqa: F401

pytestmark = pytest.mark.real_defaults
STOPS = ["hold", "stale", "no_health"]


def stop(book, health, now, reason):
    if reason == "hold":
        book.HOLD.touch()
    elif reason == "stale":
        health("alerts.health.json", {"checked": now.timestamp() - 3600, "expires": now.timestamp() - 1})
    else:
        (book.ROOT / "alerts.health.json").unlink()


# ------------------------------------------------------------------ 交易计划
@pytest.mark.parametrize("reason", STOPS)
def test_plan_exit_and_cancel_still_work(plan_env, reason):
    env = plan_env
    pid, t = PM.protected(env)
    stop(P.book, P.save, P.NOW, reason)
    assert not PM.ask(env, "tighten", pid, stop=99.)["ok"]
    assert PM.ask(env, "exit", pid)["ok"]
    assert env.s.strategy_exit(P.PAIR, t, P.NOW, 100, None) == "ap_agent_exit"


@pytest.mark.parametrize("reason", STOPS)
def test_waiting_plan_can_be_cancelled_but_not_submitted(plan_env, reason):
    env = plan_env
    pid = P.submit(env)
    body = P.request(wake="two")
    stop(P.book, P.save, P.START, reason)
    assert not env.service.handle(body)["ok"]
    assert env.service.handle({"op": "cancel", "plan_id": pid})["state"] == "cancelled"


def test_plan_revoked_authorization_still_refuses(plan_env):
    env = plan_env
    pid, _ = PM.protected(env)
    (P.book.ADMIN / "agent-level").write_text("0", "utf-8")
    assert not PM.ask(env, "exit", pid)["ok"]


# ------------------------------------------------------------------ 临场单
def _save(name, data):
    L.save(L.book.ROOT / name, data)


@pytest.mark.parametrize("reason", [*STOPS, "paused"])
def test_live_reduce_and_exit_still_work(live_env, reason):
    env = live_env
    oid, pid, t = LM.filled(env)
    tight, = LM.ask(env, "m1", manage("tighten", pid, stop=99.0))
    less, = LM.ask(env, "m2", manage("reduce", pid, fraction=0.5))
    out, = LM.ask(env, "m3", manage("exit", pid))
    patched = patch.dict(env.rpc.get.return_value, {"state": "paused"} if reason == "paused" else {})
    if reason != "paused":
        stop(L.book, _save, L.NOW, reason)
    with patched:
        assert not LM.gate(env, tight, "m1")["ok"]
        assert LM.gate(env, less, "m2")["ok"]
        assert LM.gate(env, out, "m3")["ok"]
    assert [r["kind"] for r in L.book.show(oid, L.NOW)["requests"]] == ["reduce", "exit"]
    assert env.s.strategy_exit(L.BTC, t, L.NOW, 100.6, None) == "al_agent_exit"


@pytest.mark.parametrize("change", [{"state": "stopped"}, {"strategy": "AgentPlan"}, {"bot_name": "s03-freqtrade-agent"}])
def test_live_manage_still_checks_target(live_env, change):
    env = live_env
    _, pid, _ = LM.filled(env)
    out, = LM.ask(env, "m1", manage("exit", pid))
    with patch.dict(env.rpc.get.return_value, change):
        assert not LM.gate(env, out, "m1")["ok"]
