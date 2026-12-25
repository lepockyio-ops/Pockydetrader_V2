"""v2.102 审核修复：收紧止损后分批止盈的目标价不变（框架按入场时的止损换算，和 AGENT_PLAN.md 一致）。"""
import pytest

from test_v261_agent_plan import NOW, PAIR, env  # noqa: F401
from test_v265_plan_manage import ask, protected, stoploss

pytestmark = pytest.mark.real_defaults


def adjust(env, t, px):
    return env.s.adjust_trade_position(t, NOW, px, 0, None, 10000, px, px, 0, 0)


@pytest.mark.parametrize("stop", [None, 99., 99.9, 100.5])
def test_partial_target_price_is_fixed_after_tightening(env, stop):
    pid, t = protected(env)
    t.open_rate, t.stake_amount, t.amount = 100., 100., 1.
    if stop:
        assert ask(env, "tighten", pid, stop=stop)["ok"]
        stoploss(env, t, 103.)
        assert t.get_custom_data("stop_px") == stop
    assert adjust(env, t, 103.99) is None
    stake, tag = adjust(env, t, 104.)
    assert tag == "ap_tp_1" and stake == pytest.approx(-40.)


def test_second_tightening_still_uses_entry_stop(env):
    pid, t = protected(env)
    t.open_rate, t.stake_amount, t.amount = 100., 100., 1.
    for wake, stop in (("w1", 98.5), ("w2", 99.5)):
        assert ask(env, "tighten", pid, wake, stop)["ok"]
        stoploss(env, t, 103.)
    assert t.get_custom_data("stop_history") == [[98., 98.5], [98.5, 99.5]]
    assert adjust(env, t, 103.99) is None and adjust(env, t, 104.)[1] == "ap_tp_1"


def test_target_price_is_fixed_when_stop_was_widened_after_fill(env):
    """成交价更优、止损被放宽到下限：order_stop（98）和实际止损（97.5）不同，目标价仍是计划里的 104。"""
    _, t = protected(env)
    t.open_rate, t.stake_amount, t.amount = 100., 100., 1.
    t.set_custom_data("stop_px", 97.5)
    assert adjust(env, t, 103.99) is None and adjust(env, t, 104.)[1] == "ap_tp_1"


def test_tighten_result_lost_then_recorded_as_applied(env, monkeypatch):
    """止损已收紧、但结果没写进执行库：下一轮记 applied，不是 not_tighter。"""
    import sqlite3

    from test_v261_agent_plan import book

    pid, t = protected(env)
    assert ask(env, "tighten", pid, stop=99.)["ok"]
    real = book.record_outcome
    monkeypatch.setattr(book, "record_outcome", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    try:
        stoploss(env, t, 103.)
    except sqlite3.OperationalError:
        pass
    assert t.get_custom_data("stop_px") == 99.
    monkeypatch.setattr(book, "record_outcome", real)
    stoploss(env, t, 103.)
    assert book.manage(pid, False, NOW)["requests"][0]["outcome"] == "applied"
    assert t.get_custom_data("stop_history") == [[98., 99.]]
