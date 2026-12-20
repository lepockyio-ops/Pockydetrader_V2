"""v2.65 成交后管理：收紧止损、请求平仓、活动计划列表。复用 v2.61/v2.62 的隔离环境，禁止访问网络。"""
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from test_v261_agent_plan import NOW, PAIR, book, cli, env, order  # noqa: F401
from test_v262_plan_sync import claimed, history

pytestmark = pytest.mark.real_defaults


def protected(env):
    pid, t = claimed(env)
    t.set_custom_data("order_stop", 98.)
    t.orders.append(order("stoploss", 0., "open", "sl"))
    env.s.sync_plan_orders()
    assert history(pid)[-1] == "protected"
    return pid, t


def ask(env, op, pid, wake="w1", stop=None):
    env.clock.now.return_value = NOW                                 # 代理时钟与成交记录同步
    body = {"op": op, "plan_id": pid, "wake_id": wake}
    if op == "tighten":
        body["stop"] = stop
    return env.service.handle(body)


def stoploss(env, t, rate):
    return env.s.custom_stoploss(PAIR, t, NOW, rate, 0., False)


def test_requests_only_after_protected_fill(env):
    pid, t = claimed(env)
    assert not ask(env, "tighten", pid, stop=99.)["ok"]          # 还没有交易所止损
    assert not ask(env, "exit", pid)["ok"]
    t.set_custom_data("order_stop", 98.)
    t.orders.append(order("stoploss", 0., "open", "sl"))
    env.s.sync_plan_orders()
    assert ask(env, "tighten", pid, stop=99.)["ok"]


@pytest.mark.parametrize("stop", [97., 98., 0., -1.])
def test_tighten_never_widens(env, stop):
    pid, _ = protected(env)
    assert not ask(env, "tighten", pid, stop=stop)["ok"]


def test_tighten_once_per_wake_and_waits_for_outcome(env):
    pid, t = protected(env)
    assert ask(env, "tighten", pid, "w1", 98.5)["ok"]
    assert not ask(env, "tighten", pid, "w1", 99.)["ok"]           # 同一次唤醒
    assert not ask(env, "tighten", pid, "w2", 99.)["ok"]           # 上一次还没执行
    stoploss(env, t, 101.)
    assert t.get_custom_data("stop_px") == 98.5
    assert not ask(env, "tighten", pid, "w2", 98.4)["ok"]          # 以已生效的止损为基准
    assert ask(env, "tighten", pid, "w2", 99.)["ok"]
    reqs = book.manage(pid, False, NOW)["requests"]
    assert [(r["stop"], r["outcome"]) for r in reqs] == [(98.5, "applied"), (99., None)]


def test_strategy_applies_tighten_and_keeps_targets(env):
    pid, t = protected(env)
    legs = env.s.take_profit_legs(t)
    assert ask(env, "tighten", pid, stop=99.)["ok"]
    stoploss(env, t, 101.)
    assert t.get_custom_data("stop_px") == 99.
    assert t.get_custom_data("stop_history") == [[98., 99.]]
    assert env.s.take_profit_legs(t) == legs                         # 目标仍按入场时的 1R 换算
    assert book.pending_manage(pid) == []


def test_strategy_rejects_tighten_too_close_to_price(env):
    pid, t = protected(env)
    assert ask(env, "tighten", pid, stop=99.)["ok"]
    stoploss(env, t, 99.5)                                           # 距离 0.5%，低于 stop_min_pct
    assert t.get_custom_data("stop_px") == 98.
    assert book.manage(pid, False, NOW)["requests"][0]["outcome"] == "too_close_to_price"


def test_strategy_rejects_tighten_after_revoke(env):
    pid, t = protected(env)
    assert ask(env, "tighten", pid, stop=99.)["ok"]
    book.HOLD.touch()
    stoploss(env, t, 101.)
    assert t.get_custom_data("stop_px") == 98.
    assert book.manage(pid, False, NOW)["requests"][0]["outcome"] == "not_authorized"


def test_exit_request_signals_exit_and_blocks_further_requests(env):
    pid, t = protected(env)
    assert env.s.strategy_exit(PAIR, t, NOW, 100, None) is None
    first = ask(env, "exit", pid)
    assert first["ok"] and not first["duplicate"]
    assert ask(env, "exit", pid, "w2")["duplicate"]
    assert not ask(env, "tighten", pid, "w3", 99.)["ok"]
    assert env.s.strategy_exit(PAIR, t, NOW, 100, None) == "ap_agent_exit"
    assert env.s.strategy_exit(PAIR, t, NOW, 100, None) == "ap_agent_exit"
    assert book.manage(pid, False, NOW)["requests"][0]["outcome"] == "exit_signalled"


def test_exit_only_for_own_plan(env):
    protected(env)
    assert not ask(env, "exit", "f" * 64)["ok"]


def test_list_and_field_checks(env):
    pid, _ = protected(env)
    ask(env, "tighten", pid, stop=99.)
    env.clock.now.return_value = NOW
    got = env.service.handle({"op": "list"})
    assert got["ok"] and [p["id"] for p in got["plans"]] == [pid]
    plan = got["plans"][0]
    assert plan["state"] == "filled" and plan["last_order_phase"] == "protected"
    assert plan["plan_stop"] == plan["current_stop"] == 98 and plan["requests"][0]["kind"] == "tighten"
    for bad in ({"op": "list", "pair": PAIR}, {"op": "tighten", "plan_id": pid, "wake_id": "w", "stop": 99, "x": 1},
                {"op": "exit", "plan_id": pid}, {"op": "forceexit", "plan_id": pid}):
        assert not env.service.handle(bad)["ok"]


def test_requests_are_append_only(env):
    pid, t = protected(env)
    ask(env, "tighten", pid, stop=99.)
    stoploss(env, t, 101.)
    with closing(sqlite3.connect(book.ROOT / "execution.sqlite")) as db:
        for sql in ("UPDATE manage_request SET stop=90", "DELETE FROM manage_request",
                    "UPDATE manage_outcome SET outcome='x'", "DELETE FROM manage_outcome"):
            with pytest.raises(sqlite3.IntegrityError, match="只能追加"):
                db.execute(sql)


def test_v262_book_upgrades_without_losing_records(env):
    pid, _ = claimed(env)
    with closing(sqlite3.connect(book.ROOT / "execution.sqlite")) as db, db:
        db.execute("DROP TABLE manage_outcome")
        db.execute("DROP TABLE manage_request")
        db.execute("PRAGMA user_version=1")
    assert book.pending_manage(pid) == []                            # 旧库只读时不报错
    assert book.manage(pid, False, NOW)["requests"] == []
    with closing(sqlite3.connect(book.ROOT / "execution.sqlite")) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM audit WHERE id=?", (pid,)).fetchone()[0] >= 2


def test_cli_plan_management_sends_only_ids_and_price():
    with patch.object(cli, "gate_call", return_value={"ok": True}) as send:
        assert cli.main(["gate", "plan", "list"]) == 0
        assert cli.main(["gate", "plan", "tighten", "p" * 64, "99.5", "w1"]) == 0
        assert cli.main(["gate", "plan", "exit", "p" * 64, "w1"]) == 0
        assert cli.main(["gate", "plan", "tighten", "p" * 64, "abc", "w1"]) != 0
        assert cli.main(["gate", "plan", "exit", "p" * 64]) != 0
    assert [c.kwargs["body"] for c in send.call_args_list] == [
        {"op": "list"}, {"op": "tighten", "plan_id": "p" * 64, "stop": 99.5, "wake_id": "w1"},
        {"op": "exit", "plan_id": "p" * 64, "wake_id": "w1"}]
