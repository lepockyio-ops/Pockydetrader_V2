"""v2.98：临场单逐单确认（只用于官方模拟盘）。离线夹具沿用 v2.79。数值是测试用的示例值。"""
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from s03ft import cli, live, live_confirm as C, live_order as book
from test_v277_live import BTC, NOW as DECIDED
from test_v279_live_orders import NOW, confirm, env, save, signal, submit, trade  # noqa: F401
from test_v280_live_manage import ask, gate, manage

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "monitor"))
import alerts_core  # noqa: E402

pytestmark = pytest.mark.real_defaults


def setup(env, **kw):  # noqa: F811
    p = env.admin / "confirm.json"
    save(p, {"enabled": True, "ioc_wait_min": 30, **kw})
    os.chmod(p, 0o644)


def view(now=NOW):
    return book.confirm_view(now)["orders"]


def say(did, value, now=NOW):
    o, = [x for x in view(now) if x["id"] == did]
    C.write_answer(did, o["key"], value, now)


@pytest.mark.parametrize("kw", [None, {"enabled": False}])
def test_off_by_default(env, kw):  # noqa: F811
    if kw:
        setup(env, **kw)
    submit(env)
    assert book.confirm_view(NOW) == {"required": False, "orders": []}
    assert confirm(env, signal(env))


def test_example_is_disabled(env):  # noqa: F811
    ex = json.loads((ROOT / "deploy/agent-live/confirm.example.json").read_text("utf-8"))
    setup(env, **ex)
    assert set(ex) == C.FIELDS and C.load_settings() is None


def test_waits_for_yes_then_trades(env):  # noqa: F811
    setup(env)
    did = submit(env)
    assert signal(env) is None and book.show(did, NOW)["state"] == "waiting"
    o, = view()
    assert o["answer"] is None and o["reason"] and o["invalidation"] and o["stop"] == 98.5
    say(did, "yes")
    tag = signal(env)
    assert tag and confirm(env, tag) and book.show(did, NOW)["state"] == "claimed"


def test_claim_itself_requires_confirmation(env):  # noqa: F811
    did = submit(env)
    tag = signal(env)
    setup(env)                                                         # 信号发出后才启用：占用这一步也要拦
    assert not confirm(env, tag) and book.show(did, NOW)["state"] == "waiting"


def test_no_cancels(env):  # noqa: F811
    setup(env)
    did = submit(env)
    say(did, "no")
    assert signal(env) is None and book.show(did, NOW)["state"] == "cancelled"


def test_yes_can_be_withdrawn_before_claim(env):  # noqa: F811
    setup(env)
    did = submit(env)
    say(did, "yes")
    tag = signal(env)
    say(did, "no")
    assert not confirm(env, tag) and book.show(did, NOW)["state"] == "cancelled"


def test_confirmation_does_not_skip_price_check(env):  # noqa: F811
    setup(env)
    did = submit(env)
    say(did, "yes")
    tag = signal(env)
    env.ticker["last"] = 101.5                                         # 涨出决定的滑点范围
    assert not confirm(env, tag, rate=100.15)
    assert book.show(did, NOW)["state"] == "waiting"


def test_ioc_waits_ioc_wait_min_then_expires(env):  # noqa: F811
    setup(env)
    did = submit(env)
    assert book.show(did, NOW)["expires"] == book._stamp(DECIDED + timedelta(minutes=30))
    assert view(DECIDED + timedelta(minutes=29)) and not view(DECIDED + timedelta(minutes=31))
    assert book.show(did, DECIDED + timedelta(minutes=31))["state"] == "expired"


def test_forged_or_stale_answers_are_refused(env, monkeypatch):  # noqa: F811
    setup(env)
    did = submit(env)
    C.write_answer(did, "0" * 64, "yes", NOW)                          # 哈希对不上
    assert signal(env) is None and "对不上" in view()[0]["answer"]
    say(did, "yes")
    f = env.admin / "confirm" / f"{did}.json"
    os.chmod(f, 0o666)
    assert signal(env) is None
    os.chmod(f, 0o644)
    real = os.getuid()
    monkeypatch.setattr(live, "OWNER_UID", real + 1)                   # 不是 root 写的
    with pytest.raises(ValueError):
        C.answer(did, "x")
    monkeypatch.setattr(live, "OWNER_UID", real)
    assert signal(env)


def test_bad_settings_refuse_entry(env):  # noqa: F811
    did = submit(env)
    for bad in ({"ioc_wait_min": 0}, {"enabled": 1}, {"x": 1}):
        setup(env, **bad)
        assert signal(env) is None, bad
        st = env.service.handle({"op": "status"})
        assert st["ok"] and st["confirm"]["error"] and st["entry_blocked"]
    assert book.show(did, NOW)["state"] == "waiting"


def test_manage_needs_no_confirmation(env):  # noqa: F811
    from test_v280_live_manage import filled
    oid, pid, t = filled(env)
    setup(env)
    did, = ask(env, "m1", manage("exit", pid))
    assert gate(env, did, "m1")["ok"]
    assert env.s.strategy_exit(BTC, t, NOW, 100.6, None) == "al_agent_exit"


def test_pending_limit_is_not_asked_again(env):  # noqa: F811
    setup(env)
    did = submit(env, order_type="limit", limit_price=100.1)
    say(did, "yes")
    tag = signal(env)
    assert confirm(env, tag, rate=100.1)
    (env.admin / "confirm" / f"{did}.json").unlink()
    assert not env.s.cancel_pending_plan(BTC, trade(tag), NOW)


def test_gate_has_no_confirm_op_and_status_lists(env):  # noqa: F811
    setup(env)
    did = submit(env)
    assert not env.service.handle({"op": "confirm", "order_id": did})["ok"]
    st = env.service.handle({"op": "status"})
    assert [o["id"] for o in st["confirm"]["orders"]] == [did]
    assert did in book.status_text(st) and "等你确认" in book.status_text(st)


def test_alert_once_per_order(env):  # noqa: F811
    setup(env)
    did = submit(env)
    e = alerts_core.AlertEngine(alerts_core.AlertConfig())
    a, = e.check_live_confirm(view(), 1.0)
    assert a.rule == "live_confirm_needed" and did in a.detail and "不能代为确认" in a.detail
    assert e.check_live_confirm(view(), 9999.0) == []
    say(did, "yes")
    assert alerts_core.AlertEngine(alerts_core.AlertConfig()).check_live_confirm(view(), 1.0) == []


def test_cli(env, monkeypatch, capsys):  # noqa: F811
    setup(env)
    did = submit(env)
    monkeypatch.setattr(book, "gate_call", lambda body: env.service.handle(body))
    assert cli.main(["live-confirm", "list"]) == 0 and did in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda *_: "")
    assert cli.main(["live-confirm", "yes", did]) == 1 and view()[0]["answer"] is None
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    assert cli.main(["live-confirm", "yes", did]) == 0 and view()[0]["answer"] == "yes"
    assert cli.main(["live-confirm", "yes", "0" * 12]) == 1
    assert cli.main(["live-confirm", "yes"]) == 1
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    capsys.readouterr()
    assert cli.main(["live-confirm", "no", did]) == 1 and "root" in capsys.readouterr().out
    assert view()[0]["answer"] == "yes"


def test_hermes_template_denies_agent_confirmation():
    text = (ROOT / "deploy/hermes/config.s03.yaml").read_text("utf-8")
    deny = [x.strip() for x in text.split("  deny:\n", 1)[1].splitlines()]
    assert {'- "*live-confirm yes*"', '- "*live-confirm no*"', '- "*gate allocate*"'} <= set(deny)
