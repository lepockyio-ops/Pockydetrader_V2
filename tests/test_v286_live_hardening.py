"""v2.86（第三阶段模块 A 加固）：交易员看到的单据信息、status 中文摘要、重启恢复与部分成交。沿用 v2.79 的离线夹具。"""
import json
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from s03ft import cli, live_order as book
from test_v277_live import BTC, NOW as DECIDED, manage
from test_v279_live_orders import NOW, confirm, env, order, signal, submit, trade  # noqa: F401
from test_v280_live_manage import ask, filled, gate
from test_v285_live_ops import shadow_exit
import AgentLive as strategy
import framework_base as fw

pytestmark = pytest.mark.real_defaults
LATER = NOW + timedelta(seconds=book.STUCK_S + 5)


def claimed(env, **kw):
    did = submit(env, **kw)
    tag = signal(env)
    assert confirm(env, tag, rate=kw.get("limit_price", 100.15))
    return did, tag


def restart_with(monkeypatch, open_trades=(), closed_trades=()):
    """模拟 bot 重启后从本地交易库读出的交易。"""
    monkeypatch.setattr(fw.Trade, "get_trades_proxy",
                        Mock(side_effect=lambda is_open, **kw: list(open_trades if is_open else closed_trades)))
    monkeypatch.setattr(strategy.Trade, "get_trades_proxy", fw.Trade.get_trades_proxy)


# ------------------------------------------------------------------ 1 交易员看到的单据
def test_list_marks_manageable_follow_and_issues(env):
    oid, pid, t = filled(env)
    o, = book.list_orders(NOW)
    assert o["manageable"] and o["issues"] == [] and o["shadow_follow"] is None
    shadow_exit(env, pid)
    env.service.handle({"op": "sync"})
    o, = book.list_orders(LATER)
    assert not o["manageable"] and o["shadow_follow"]["outcome"] is None and o["issues"] == ["follow_pending"]


def test_list_not_manageable_while_waiting(env):
    did = submit(env)
    assert not book.list_orders(NOW)[0]["manageable"]


def test_list_not_manageable_after_trader_exit(env):
    oid, pid, t = filled(env)
    d, = ask(env, "m1", manage("exit", pid))
    assert gate(env, d, "m1")["ok"]
    assert not book.list_orders(NOW)[0]["manageable"]


def test_trader_role_doc_describes_new_fields():
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[1] / "deploy/hermes/roles/s03-live-trader.md").read_text("utf-8")
    assert "`manageable`" in doc and "`issues`" in doc and "`shadow_follow`" in doc


# ------------------------------------------------------------------ 2 status 中文摘要
def test_status_text_summary(env, monkeypatch):
    import live_gate
    monkeypatch.setattr(live_gate, "live_risk", NS(status=lambda now: {"risk": {}}))                  # 风控另测（test_status_text_risk_lines）
    oid, pid, t = filled(env)
    cfg = env.rpc.get.return_value
    env.rpc.get.side_effect = lambda ep: [] if ep == "status" else cfg
    text = book.status_text(env.service.handle({"op": "status"}))
    assert text.splitlines()[0] == "开仓：允许"
    assert f"{BTC} 多 filled（有止损）" in text and "order_without_trade" in text
    book.HOLD.touch()
    assert book.status_text(env.service.handle({"op": "status"})).startswith("开仓：被拦 — 已暂停 Agent 操作")
    env.rpc.get.side_effect = OSError
    assert "对账：不可用" in book.status_text(env.service.handle({"op": "status"}))
    assert book.status_text({"ok": False, "error": "临场代理不可用"}).startswith("临场单状态读取失败")


def test_status_text_risk_lines():
    r = {"ok": True, "entry_blocked": None, "orders": [], "issues": [], "pending_requests": [], "mismatches": [],
         "risk": {"set": True, "entry_blocked": [], "halt": {"until": "x"}, "streak_until": "2026-12-23T00:00:00+00:00",
                  "errors": []}}
    text = book.status_text(r)
    assert "当日亏损熔断中" in text and "连续亏损冷却到" in text and text.endswith("对账：一致")


def test_cli_status_text_and_json(monkeypatch, capsys):
    reply = {"ok": True, "entry_blocked": None, "orders": [], "issues": [], "pending_requests": [], "mismatches": []}
    monkeypatch.setattr(book, "gate_call", lambda body: reply)
    assert cli.main(["live-order", "status"]) == 0
    assert capsys.readouterr().out.startswith("开仓：允许")
    assert cli.main(["live-order", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["orders"] == []


# ------------------------------------------------------------------ 3 重启恢复与部分成交
def test_restart_with_pending_entry_resumes_tracking(env, monkeypatch):
    did, tag = claimed(env, order_type="limit", limit_price=100.1)
    t = trade(tag)
    t.orders = [order("buy", 0., status="open", price=100.1)]
    t.amount = 0.
    restart_with(monkeypatch, [t])
    env.s.sync_plan_orders()
    got = book.show(did, NOW)
    assert got["state"] == "claimed" and got["last_order_phase"] == "pending"


def test_restart_after_zero_fill_cancel_releases_claim(env, monkeypatch):
    did, tag = claimed(env, order_type="limit", limit_price=100.1)
    t = trade(tag)
    t.orders = [order("buy", 0., status="open", price=100.1)]
    t.amount = 0.
    env.s.record_plan_fill(BTC, t, NS(safe_filled=0), NOW)            # 没有成交：不取证
    restart_with(monkeypatch, [t])
    env.s.sync_plan_orders()                                           # 先记下挂单证据
    restart_with(monkeypatch)                                          # 重启后 freqtrade 删除了零成交交易
    env.s.dp._exchange.fetch_order = lambda oid, pair: {"id": "entry", "side": "buy", "status": "canceled", "filled": 0,
                                                        "amount": 1., "symbol": BTC, "type": "limit"}
    env.s.sync_plan_orders()
    assert book.show(did, NOW)["state"] == "cancelled"


def test_restart_keeps_claim_when_exchange_shows_fill(env, monkeypatch):
    did, tag = claimed(env, order_type="limit", limit_price=100.1)
    t = trade(tag)
    t.orders = [order("buy", 0., status="open", price=100.1)]
    t.amount = 0.
    restart_with(monkeypatch, [t])
    env.s.sync_plan_orders()
    restart_with(monkeypatch)
    env.s.dp._exchange.fetch_order = lambda oid, pair: {"id": "entry", "side": "buy", "status": "canceled", "filled": 0.4,
                                                        "amount": 1., "symbol": BTC, "type": "limit"}
    env.s.sync_plan_orders()                                           # 交易所显示有成交：不释放
    assert book.show(did, NOW)["state"] == "claimed"


def test_restart_without_any_evidence_is_flagged(env, monkeypatch):
    did, tag = claimed(env)
    restart_with(monkeypatch)
    env.s.sync_plan_orders()
    assert book.show(did, NOW)["state"] == "claimed"
    assert [(i["id"], i["kind"]) for i in book.issues(LATER)] == [(did, "unverified")]


def test_partial_fill_then_expiry_keeps_filled_part_protected(env, monkeypatch):
    did, tag = claimed(env, order_type="limit", limit_price=100.1)
    t = trade(tag)
    t.orders = [order("buy", 0.4, status="open", price=100.1)]
    t.amount = 0.4
    env.s.record_plan_fill(BTC, t, t.orders[0], NOW)
    assert book.show(did, NOW)["last_order_phase"] == "partial"
    assert book.show(did, NOW)["state"] == "cancelling"                # 部分成交：剩余部分要撤
    t.orders = [order("buy", 0.4, status="canceled", price=100.1),
                order("stoploss", 0., status="open", oid="sl", size=0.4)]
    env.s.record_plan_fill(BTC, t, t.orders[0], NOW)
    got = book.show(did, NOW)
    assert got["state"] == "filled" and got["last_order_phase"] == "protected"
    assert book.issues(LATER) == []


def test_partial_fill_without_stop_is_flagged(env):
    did, tag = claimed(env, order_type="limit", limit_price=100.1)
    t = trade(tag)
    t.orders = [order("buy", 0.4, status="canceled", price=100.1)]
    t.amount = 0.4
    env.s.record_plan_fill(BTC, t, t.orders[0], NOW)
    assert book.show(did, NOW)["last_order_phase"] == "stop_missing"
    assert [i["kind"] for i in book.issues(LATER)] == ["stop_missing"]


def test_restart_after_close_records_closed(env, monkeypatch):
    oid, pid, t = filled(env)
    t.is_open = False
    t.orders[-1] = order("stoploss", 1., status="closed", oid="sl")
    restart_with(monkeypatch, [], [t])                                 # 重启时交易已平仓
    env.s.sync_plan_orders()
    assert book.show(oid, NOW)["state"] == "closed"
