"""离线订单对账。复用 v2.61 的隔离环境，禁止访问网络。"""
import sqlite3
from contextlib import closing
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pytest
from freqtrade.persistence import Order

from test_v261_agent_plan import NOW, PAIR, bot, book, confirm, env, fw, order, signal, submit, trade
from s03ft import plan_sync

pytestmark = pytest.mark.real_defaults
OTHER = "OTHER/USDT:USDT"


def claimed(env):
    pid = submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    t = trade(tag)
    t.nr_of_successful_entries = 1
    t.set_custom_data("stop_px", 98.)
    fw.Trade.get_trades_proxy.side_effect = lambda **kw: [t] if kw["is_open"] == t.is_open else []
    return pid, t


def history(pid):
    with closing(sqlite3.connect(book.ROOT / "execution.sqlite")) as db:
        return [r[0] for r in db.execute("SELECT phase FROM order_history WHERE id=? ORDER BY seq", (pid,))]


def state(pid):
    return book.manage(pid, False, NOW)["state"]


def receipt(**kw):
    return dict(dict(id="entry", symbol=PAIR, status="canceled", amount=1., filled=0., type="limit",
                     side="buy", price=100.), **kw)


def pending(env):
    pid, t = claimed(env)
    t.amount = 0.
    t.orders = [Order.parse_from_ccxt_object(receipt(status="open"), PAIR, "buy", 1., 100.)]
    env.s.sync_plan_orders()
    assert history(pid) == ["pending"]
    return pid, t


def missing(env, result):
    fw.Trade.get_trades_proxy.side_effect = None
    fw.Trade.get_trades_proxy.return_value = []
    env.s.dp._exchange.fetch_order = Mock(return_value=result)
    env.s.sync_plan_orders()


def test_restart_partial_protection_reduction_and_close(env):
    pid, t = pending(env)
    t.orders[0].update_from_ccxt_object(receipt(status="open", filled=.5))
    env.s.sync_plan_orders()
    assert state(pid) == "cancelling"
    assert env.s.check_entry_timeout(PAIR, t, t.orders[0], NOW)
    book.HOLD.touch()
    env.s = bot("okx", env.ticker, env.frame)
    t.orders[0].update_from_ccxt_object(receipt(filled=.5))
    t.amount = .5
    env.s.sync_plan_orders()
    assert state(pid) == "filled"
    assert book.manage(pid, False, NOW)["last_order_phase"] == "stop_missing"
    t.orders.append(order("stoploss", 0., "open", "sl", .5))
    env.s.sync_plan_orders()
    t.orders.append(order("sell", .2, "closed", "tp", .2))
    t.amount = .3
    env.s.sync_plan_orders()
    env.s.sync_plan_orders()
    assert history(pid) == ["pending", "partial", "stop_missing", "protected", "reduced"]
    t.orders[1] = order("stoploss", .3, "closed", "sl", .5)
    t.is_open = False
    env.s.sync_plan_orders()
    assert state(pid) == "closed"
    env.s.record_plan_fill(PAIR, t, t.orders[1], NOW)
    assert history(pid).count("closed") == 1


def test_deleted_order_requires_matching_exchange_proof(env):
    pid, t = pending(env)
    book.manage(pid, True, NOW)
    env.s = bot("okx", env.ticker, env.frame)
    book.HOLD.touch()
    missing(env, receipt())
    env.s.dp._exchange.fetch_order.assert_called_once_with("entry", PAIR)
    assert state(pid) == "cancelled"
    env.s.sync_plan_orders()
    assert history(pid) == ["pending", "cancelled"]
    with pytest.raises(ValueError):
        env.s._observe(t)


@pytest.mark.parametrize("bad", [dict(id="other"), dict(symbol=OTHER), dict(side="sell"), dict(type="market"),
                                 dict(amount=2.), dict(status="open"), dict(status="closed"), dict(filled=.1),
                                 dict(filled=None), dict(filled=False), dict(filled=float("nan"))])
def test_no_release_on_conflicting_evidence(env, bad):
    pid, _ = pending(env)
    missing(env, receipt(**bad))
    assert state(pid) == "claimed" and history(pid) == ["pending"]


def test_unknown_or_disconnected_never_resubmits(env):
    pid, t = claimed(env)
    original = fw.Trade.get_trades_proxy.side_effect
    missing(env, receipt())
    env.s.dp._exchange.fetch_order.assert_not_called()
    assert book.manage(pid, False, NOW)["last_order_phase"] == "unverified"
    t.orders, t.amount = [order("buy", 0., "open")], 0.
    fw.Trade.get_trades_proxy.side_effect = original
    env.s.sync_plan_orders()
    env.s.wallets.get_all_positions = lambda: {PAIR: object()}
    missing(env, receipt())
    env.s.dp._exchange.fetch_order.side_effect = TimeoutError
    env.s.sync_plan_orders()
    assert state(pid) == "claimed" and history(pid) == ["pending"]


def test_fill_racing_cancel_wins(env):
    pid, t = pending(env)
    previous = plan_sync.active(NOW)[pid][2]
    book.manage(pid, True, NOW)
    t.orders, t.amount = [order("buy")], 1.
    env.s.record_plan_fill(PAIR, t, t.orders[0], NOW)
    with pytest.raises(ValueError):
        plan_sync.confirm_empty(pid, previous, receipt(), NOW)
    assert state(pid) == "filled"


def test_no_zero_cancel_after_partial_execution(env):
    pid, t = pending(env)
    t.orders[0].filled = .4
    env.s.sync_plan_orders()
    t.orders[0].filled = 0.
    env.s.sync_plan_orders()
    missing(env, receipt())
    env.s.dp._exchange.fetch_order.assert_not_called()
    assert state(pid) == "cancelling" and history(pid) == ["pending", "partial"]


@pytest.mark.parametrize("bad", [dict(id=2), dict(is_short=True), dict(pair=OTHER), dict(exchange="binance"),
                                 dict(strategy="other"), dict(is_open=False), dict(amount=.3)])
def test_no_rebind_or_unproven_close(env, bad):
    pid, t = pending(env)
    t.amount, t.orders = 1., [order("buy")]
    vars(t).update(bad)
    with pytest.raises(ValueError):
        env.s._observe(t)
    assert history(pid) == ["pending"] and state(pid) == "claimed"


@pytest.mark.parametrize("attr,value", [("ft_price", 99.), ("ft_amount", 1.1), ("order_type", "market"),
                                        ("ft_pair", OTHER), ("status", "unknown"), ("filled", -1.)])
def test_bad_first_observation(env, attr, value):
    pid, t = claimed(env)
    setattr(t.orders[0], attr, value)
    with pytest.raises(ValueError):
        env.s._observe(t)
    assert not history(pid) and state(pid) == "claimed"


def test_legacy_book_recovery_and_existing_watchers(env):
    pid, t = claimed(env)
    with closing(sqlite3.connect(book.ROOT / "execution.sqlite")) as db, db:
        db.execute("DROP TABLE order_history")
        db.execute("DROP TABLE entry_request")
        db.execute("DROP TABLE manage_outcome")          # v2.65 的表：模拟 v2.61 旧库
        db.execute("DROP TABLE manage_request")
        db.execute("PRAGMA user_version=0")
    with patch.object(env.s, "_watch_partial_entries") as watch, patch.object(env.s, "_update_kill_switch"), \
            patch.object(env.s, "_news_trigger"):
        env.s.bot_loop_start(NOW)
        watch.assert_called_once()
    assert state(pid) == "filled" and history(pid) == ["stop_missing"]
    t.orders.append(order("stoploss", 0., "open", "sl", .1))
    env.s.sync_plan_orders()
    assert history(pid)[-1] == "stop_missing"
    assert len(history(pid)) == 2


def test_wallet_failure_and_unmatched_position_veto_entry(env):
    pid = submit(env)
    tag = signal(env)
    env.s.wallets.update.side_effect = TimeoutError
    assert not confirm(env, tag)
    env.s.wallets.update.side_effect = None
    env.s.wallets.get_all_positions = lambda: {OTHER: object()}
    assert not confirm(env, tag)
    assert state(pid) == "waiting"


def test_account_risk_and_missing_stop(env):
    pid, t = claimed(env)
    pos = NS(symbol=PAIR, position=1., side="long", unrealized_pnl=0.)
    env.s.wallets.get_all_positions = lambda: {PAIR: pos}
    with pytest.raises(ValueError):
        env.s._account(OTHER, NOW, 1.)
    t.orders.append(order("stoploss", 0., "open", "sl"))
    # 账户预算 20，已有风险 2；边界仅用于测试。
    assert env.s._account(OTHER, NOW, 18.) == [(pid, PAIR)]
    with pytest.raises(ValueError):
        env.s._account(OTHER, NOW, 18.001)
    pos.unrealized_pnl = -100.
    with pytest.raises(ValueError):
        env.s._account(OTHER, NOW, 18.)
    pos.position = .5
    with pytest.raises(ValueError):
        env.s._account(OTHER, NOW, 1.)
    pos.position, pos.side = 1., "short"
    with pytest.raises(ValueError):
        env.s._account(OTHER, NOW, 1.)


def test_no_claim_with_unmatched_account_snapshot(env):
    pid = submit(env)
    assert not book.inspect_plan(PAIR, NOW, env.cfg, pid=pid, price=100, claim=True,
                                 positions=[("missing", OTHER)], request=(signal(env), 1., 100.))
    assert state(pid) == "waiting"


def test_target_validation_before_recovery_io(env):
    pid, _ = pending(env)
    env.s.config["fw_testnet_only"] = False
    env.s.dp._exchange.fetch_order = Mock()
    with pytest.raises(ValueError):
        env.s.sync_plan_orders()
    env.s.dp._exchange.fetch_order.assert_not_called()
    assert state(pid) == "claimed"


def test_lost_request_does_not_become_legacy(env):
    pid, t = claimed(env)
    with closing(sqlite3.connect(book.ROOT / "execution.sqlite")) as db, db:
        db.execute("DELETE FROM entry_request WHERE id=?", (pid,))
    with pytest.raises(ValueError):
        env.s._observe(t)
    assert state(pid) == "claimed" and history(pid) == []


def test_closed_recovery_requires_all_orders_settled(env):
    pid, t = claimed(env)
    t.is_open = False
    t.orders.extend([order("sell", oid="exit"), order("stoploss", 0., "open", "sl")])
    env.s.sync_plan_orders()
    assert state(pid) == "claimed"
    t.orders[-1] = order("stoploss", 0., "canceled", "sl")
    env.s.sync_plan_orders()
    assert state(pid) == "closed" and history(pid) == ["closed"]


def test_duplicate_trades_do_not_release_occupancy(env):
    pid, t = claimed(env)
    fw.Trade.get_trades_proxy.side_effect = lambda **kw: [t, t]
    with pytest.raises(ValueError):
        env.s.sync_plan_orders()
    assert state(pid) == "claimed" and history(pid) == []


def test_recovery_after_reported_zero_fill(env):
    pid, t = pending(env)
    t.orders[0].update_from_ccxt_object(receipt())
    env.s.sync_plan_orders()
    assert state(pid) == "cancelling"
    missing(env, receipt())
    assert state(pid) == "cancelled"
    assert history(pid) == ["pending", "verify_cancel", "cancelled"]
