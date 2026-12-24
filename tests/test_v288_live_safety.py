"""v2.88（第三阶段模块 A）：风控不可用时不开仓、提交时重新核对边界、账户身份绑定、暂停的三个时点。离线。"""
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pytest
from freqtrade.freqtradebot import FreqtradeBot

import s03ft
from s03ft import cli, live_account, live_order as book, live_preflight
from test_v277_live import BTC, NOW as DECIDED, manage
from test_v279_live_orders import (BASE, NOW, PLAN_UID, UID, confirm, decide, env, order, save, signal,  # noqa: F401
                                   submit, trade)
from test_v280_live_manage import ask, filled, gate
import AgentLive as strategy
import live_gate

pytestmark = pytest.mark.real_defaults
CHANGED = book.bounds_changed_at                                 # 夹具会换掉它，这里留原函数


def ask_submit(env, did):
    return env.service.handle({"op": "submit", "decision_id": did, "wake_id": "lv1"})


# ------------------------------------------------------------------ 风控模块不可用
def test_missing_risk_module_blocks_entry_at_every_step(env):
    submit(env)
    tag = signal(env)
    with patch.object(strategy, "live_risk", None):
        assert signal(env) is None and not confirm(env, tag)
    assert confirm(env, tag)


def test_missing_risk_module_keeps_managing_positions(env):
    _, pid, t = filled(env)
    t.set_custom_data("stop_px", 98.5)
    did, = ask(env, "m1", manage("tighten", pid, stop=99.0))
    assert gate(env, did, "m1")["ok"]
    with patch.object(strategy, "live_risk", None):
        env.s.manage_plan_stop(t, 100.6, NOW)
        assert t.get_custom_data("stop_px") == 99.0
        did, = ask(env, "m2", manage("exit", pid))
        assert gate(env, did, "m2")["ok"]
        assert env.s.strategy_exit(BTC, t, NOW, 100.6, None) == "al_agent_exit"


def test_gate_refuses_submit_without_risk_module(env):
    did = decide(env)
    with patch.object(live_gate, "live_risk", None):
        got = ask_submit(env, did)
        assert not got["ok"] and "风控模块不可用" in got["detail"]
        assert "风控模块不可用" in env.service.handle({"op": "status"})["entry_blocked"]
    assert ask_submit(env, did)["ok"]


@pytest.mark.parametrize("error", ["ImportError", "RuntimeError"])
def test_strategy_still_loads_when_risk_import_breaks(error):
    code = f"""
import sys
sys.path[:0] = [{str(BASE)!r}, {str(BASE / 'user_data/strategies')!r}]
class Broken:
    def find_spec(self, name, *a):
        if name == "s03ft.live_risk":
            raise {error}("broken")
sys.meta_path.insert(0, Broken())
import AgentLive as a
print(a.live_risk is None, a.AgentLive.risk_gate(None, "x", "long", 1, None) != [])
"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.stdout.split() == ["True", "True"], out.stderr


# ------------------------------------------------------------------ 提交时重新核对边界
@pytest.mark.parametrize("change", [{"directions": ["short"]}, {"min_confidence": 1.0}, {"max_hold_days": 0.01},
                                    {"max_risk_scale": 0.01}, {"order_types": ["limit"]}])
def test_bounds_tightened_after_decision_refuse_submit(env, change):
    did = decide(env)
    save(env.admin / "bounds.json", {**env.b, **change})
    got = ask_submit(env, did)
    assert not got["ok"] and "边界内" in got["detail"]


@pytest.mark.parametrize("change", [{"max_slippage_bp": 0.1}, {"pair_cooldown_h": 999}])
def test_any_bounds_edit_after_decision_refuses_submit(env, change, monkeypatch):
    did = decide(env)
    save(env.admin / "bounds.json", {**env.b, **change})
    monkeypatch.setattr(book, "bounds_changed_at", lambda: DECIDED + timedelta(seconds=1))
    got = ask_submit(env, did)
    assert not got["ok"] and "改过" in got["detail"]


def test_change_time_ignores_backdated_mtime(env):
    f = env.admin / "bounds.json"
    before = datetime.now(UTC) - timedelta(seconds=5)
    save(f, env.b)
    os.utime(f, (1, 1))
    assert CHANGED() > before


def test_resubmit_after_bounds_edit_still_reports_duplicate(env, monkeypatch):
    did = submit(env)
    monkeypatch.setattr(book, "bounds_changed_at", lambda: NOW)
    assert ask_submit(env, did)["duplicate"]


# ------------------------------------------------------------------ 账户绑定
def connect_as(env, uid):
    env.s._account_uid = None
    env.s._account_retry = 0
    env.s.dp._exchange._api.fetch_accounts = Mock(return_value=[{"info": {"uid": uid}}])
    return env.s.dp._exchange._api.fetch_accounts


@pytest.mark.parametrize("uid", [PLAN_UID, "1003", "", None])
def test_wrong_account_never_enters(env, uid):
    submit(env)
    tag = signal(env)
    connect_as(env, uid)
    assert signal(env) is None and not confirm(env, tag)


def test_uid_read_once_and_retry_is_throttled(env):
    submit(env)
    call = connect_as(env, UID)
    assert signal(env) and signal(env) and call.call_count == 1
    call = connect_as(env, UID)
    call.side_effect = OSError("secret-uid")
    assert signal(env) is None and signal(env) is None and call.call_count == 1
    env.s._account_retry = 0
    call.side_effect = None
    assert signal(env)


def test_binding_problem_keeps_managing_positions(env):
    _, pid, t = filled(env)
    t.set_custom_data("stop_px", 98.5)
    did, = ask(env, "m1", manage("tighten", pid, stop=99.0))
    assert gate(env, did, "m1")["ok"]
    (env.admin / "account.json").unlink()
    env.s.manage_plan_stop(t, 100.6, NOW)
    assert t.get_custom_data("stop_px") == 99.0


def test_gate_refuses_submit_without_binding(env):
    did = decide(env)
    (env.admin / "account.json").unlink()
    got = ask_submit(env, did)
    assert not got["ok"] and "account.json" in got["detail"]
    assert "account.json" in env.service.handle({"op": "status"})["entry_blocked"]


def test_binding_files_are_strict(env):
    f, k = env.admin / "account.json", env.admin / "account.key"
    good = json.loads(f.read_text("utf-8"))
    assert live_account.problem("okx") is None
    for bad in ({**good, "forbidden": []}, {**good, "forbidden": [good["account"]]}, {**good, "account": UID},
                {**good, "exchange": "binance"}, {**good, "extra": 1}, []):
        save(f, bad)
        assert live_account.problem("okx")
    save(f, good)
    os.chmod(k, 0o644)
    assert "其他用户" in live_account.problem("okx")
    os.chmod(k, 0o640)
    k.write_text("short", "utf-8")
    assert "至少" in live_account.problem("okx")
    k.unlink()
    assert "account.key" in live_account.problem("okx")


@pytest.mark.parametrize("name", ["binance", "hyperliquid"])
def test_other_exchanges_refuse_new_entries(env, name):
    assert "只支持 okx" in live_account.problem(name)


def test_fingerprint_cli_returns_only_fingerprint(env, capsys):
    with patch("getpass.getpass", return_value=UID):
        assert cli.main(["live-account", "fingerprint"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "fingerprint": live_account.fingerprint("okx", UID)}
    assert cli.main(["live-account", "check"]) == 0


def test_preflight_warns_but_does_not_block(env, monkeypatch):
    assert live_preflight.entry_warnings("okx") == []
    (env.admin / "account.json").unlink()
    assert "account.json" in live_preflight.entry_warnings("okx")[0]
    monkeypatch.delattr(s03ft, "live_risk", raising=False)
    monkeypatch.setitem(sys.modules, "s03ft.live_risk", None)
    assert "风控模块" in live_preflight.entry_warnings("okx")[0]


# ------------------------------------------------------------------ 暂停（agent-hold）的三个时点
def test_hold_before_claim_blocks_entry(env):
    submit(env)
    tag = signal(env)
    book.HOLD.touch()
    assert signal(env) is None and not confirm(env, tag)


def pending(env):
    did = submit(env, order_type="limit", limit_price=100.1)
    tag = signal(env)
    assert confirm(env, tag, rate=100.1)
    t = trade(tag)
    t.orders = [order("buy", 0., status="open", price=100.1)]
    t.open_rate = 100.1
    return did, t


def test_hold_with_resting_order_cancels_it(env):
    _, t = pending(env)
    env.s._observe(t)
    assert not env.s.cancel_pending_plan(BTC, t, NOW)
    book.HOLD.touch()
    assert env.s.check_entry_timeout(BTC, t, t.orders[0], NOW)


def test_fill_after_hold_still_gets_exchange_stop(env):
    """暂停后、撤单前成交：成交照记，freqtrade 照常把计划止损挂到交易所，单据变为有止损。"""
    did, t = pending(env)
    env.s._observe(t)
    book.HOLD.touch()
    t.orders = [order("buy", price=100.1)]
    env.s.record_plan_fill(BTC, t, t.orders[0], NOW)
    assert book.show(did, NOW)["last_order_phase"] == "stop_missing"
    # 框架给 freqtrade 的止损 = 计划止损
    ratio = env.s.custom_stoploss(BTC, t, NOW, 100.1, 0., False)
    assert 100.1 * (1 - abs(ratio)) == pytest.approx(98.5)
    # 用 freqtrade 自己的函数下交易所止损单
    t.open_sl_orders, t.has_open_position, t.stoploss_or_liquidation = [], True, 98.5
    ex = Mock()
    ex.create_stoploss.return_value = {"id": "sl", "status": "open", "side": "sell", "amount": 1., "filled": 0.,
                                       "price": None, "average": None, "remaining": 1., "type": "market",
                                       "timestamp": int(NOW.timestamp() * 1000), "symbol": BTC}
    ft = NS(exchange=ex, strategy=env.s, manage_trade_stoploss_orders=Mock())
    ft.create_stoploss_order = lambda **kw: FreqtradeBot.create_stoploss_order(ft, **kw)
    assert FreqtradeBot.handle_stoploss_on_exchange(ft, t) is False
    kw = ex.create_stoploss.call_args.kwargs
    assert kw["stop_price"] == 98.5 and kw["amount"] == 1. and kw["side"] == "sell"
    assert t.orders[-1].ft_order_side == "stoploss" and t.orders[-1].order_id == "sl"
    with patch.object(strategy.Trade, "get_trades_proxy", return_value=[t]):
        env.s.sync_plan_orders()
    assert book.show(did, NOW)["last_order_phase"] == "protected"


def test_hold_with_open_position_keeps_stop_and_exit(env):
    did, pid, t = filled(env)
    req, = ask(env, "m1", manage("exit", pid))
    assert gate(env, req, "m1")["ok"]
    book.HOLD.touch()
    with patch.object(strategy.Trade, "get_trades_proxy", return_value=[t]):
        env.s.sync_plan_orders()
    assert book.show(did, NOW)["last_order_phase"] == "protected"
    assert env.s.strategy_exit(BTC, t, NOW, 100.6, None) == "al_agent_exit"
