"""v2.93（第三阶段模块 A）：入场答复丢失后自动查单、撤单、平仓。假交易所，不联网、不下单。"""
import sqlite3
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import ccxt
import pytest
from freqtrade.enums import MarginMode, TradingMode
from freqtrade.exchange.okx import Okx

from s03ft import live_order as book, live_recover as rec
from test_v277_live import BTC, ETH
from test_v279_live_orders import NOW, decide, env, trade  # noqa: F401
from test_v286_live_hardening import claimed, restart_with

import AgentLive as strategy  # noqa: E402 - 路径由 test_v279 加好
import alerts_core  # noqa: E402
import binance_monitor  # noqa: E402

pytestmark = pytest.mark.real_defaults


class Venue:
    """假交易所：下单请求的处理结果由测试直接摆好。"""

    def __init__(self, pair=BTC):
        self.orders, self.pos, self.sent, self.cancelled = {}, None, [], []
        self.down = self.cancel_times_out = self.close_times_out = False
        self._api = NS(fetch_canceled_orders=lambda p, since: self._rows("canceled"),
                       fetch_accounts=lambda: [{"id": "1001", "info": {"uid": "1001"}}])

    def entry(self, status="open", filled=0., side="buy", amount=1., price=100.1, oid="e1", at=NOW, **kw):
        self.orders[oid] = {"id": oid, "symbol": BTC, "side": side, "type": "limit", "status": status, "amount": amount,
                            "price": price, "filled": filled, "average": price if filled else None, "reduceOnly": False,
                            "timestamp": at.timestamp() * 1000, "fee": {"cost": 0.02, "currency": "USDT"}, **kw}
        if filled:
            self.pos = NS(symbol=BTC, side="long" if side == "buy" else "short", position=filled, leverage=2.)

    def _rows(self, *status):
        if self.down:
            raise ConnectionError("down")
        return [dict(o) for o in self.orders.values() if o["status"] in status]

    def fetch_orders(self, pair, since):
        return self._rows("open", "closed")               # 和 freqtrade 的 OKX 实现一样，不含已撤销

    def _order_contracts_to_amount(self, o):
        return o

    def amount_to_contract_precision(self, pair, amount):
        return amount

    def price_to_precision(self, pair, rate):
        return rate

    def fetch_order(self, oid, pair):
        if self.down:
            raise ConnectionError("down")
        return dict(self.orders[oid])

    def cancel_order(self, oid, pair):
        self.cancelled.append(oid)
        if self.orders[oid]["status"] == "open":
            self.orders[oid]["status"] = "canceled"
        if self.cancel_times_out:
            raise TimeoutError

    def create_order(self, **kw):
        self.sent.append(kw)
        assert kw["reduceOnly"] is True and kw["ordertype"] == "market"
        oid = f"x{len(self.sent)}"
        self.orders[oid] = {"id": oid, "symbol": BTC, "side": kw["side"], "type": "market", "status": "closed",
                            "amount": kw["amount"], "price": None, "filled": kw["amount"], "average": 100.6,
                            "reduceOnly": True, "timestamp": NOW.timestamp() * 1000,
                            "fee": {"cost": 0.05, "currency": "USDT"}}
        self.pos = None
        if self.close_times_out:
            raise TimeoutError
        return dict(self.orders[oid])


@pytest.fixture
def lost(env, monkeypatch):
    """已占用、下单请求超时、本地没有交易。"""
    did, _ = claimed(env, order_type="limit", limit_price=100.1)
    restart_with(monkeypatch)
    v = Venue()
    env.s.dp._exchange = v
    monkeypatch.setattr(env.s, "validate_settings", lambda: None)            # 环境核对另测；这里换掉了交易所对象
    env.s.wallets = NS(update=Mock(), get_all_positions=lambda: {BTC: v.pos} if v.pos else {},
                       get_total_stake_amount=lambda: 10000)
    known = set()
    monkeypatch.setattr(strategy.Order, "order_by_id", lambda oid: oid if oid in known else None)
    clock = NS(now=NOW)
    monkeypatch.setattr(strategy, "_now", lambda: clock.now)

    def run(after=0):
        clock.now += timedelta(seconds=after)
        env.s.sync_plan_orders()
        return book.show(did, clock.now)["state"]

    return NS(env=env, v=v, did=did, run=run, clock=clock, known=known,
              events=lambda: [e["event"] for e in book.lost_context(did, clock.now)["events"]],
              results=lambda: book.lost_results(clock.now, 86400))


# ------------------------------------------------------------------ 没成交
def test_resting_order_is_cancelled_and_released(lost):
    lost.v.entry()
    assert lost.run() == "cancelled"
    assert lost.v.cancelled == ["e1"] and lost.v.sent == []
    assert [r["event"] for r in lost.results()] == ["unfilled"]
    assert not book.lost_halted(lost.clock.now)                              # 没平过仓，不暂停


def test_order_already_cancelled_with_no_fill_is_released(lost):
    lost.v.entry("canceled")
    assert lost.run() == "cancelled" and lost.v.cancelled == []


def test_cancel_reply_lost_is_requeried(lost):
    lost.v.entry()
    lost.v.cancel_times_out = True
    assert lost.run() == "cancelled"


def test_cancel_not_effective_keeps_claim_then_retries(lost):
    lost.v.entry()
    real, lost.v.cancel_order = lost.v.cancel_order, Mock(side_effect=TimeoutError)
    assert lost.run() == "claimed" and lost.events() == ["found"]
    lost.v.cancel_order = real
    assert lost.run(rec.RETRY_S) == "cancelled"


# ------------------------------------------------------------------ 已成交
def test_filled_entry_is_closed_reduce_only_and_billed(lost):
    lost.v.entry("closed", 1.)
    assert lost.run() == "claimed" and lost.events() == ["found", "closing", "close_sent"]
    sent, = lost.v.sent
    assert (sent["side"], sent["amount"], sent["reduceOnly"]) == ("sell", 1., True)
    assert lost.run(rec.RETRY_S) == "closed" and len(lost.v.sent) == 1
    r, = lost.results()
    assert r["event"] == "closed" and r["gross_pnl"] == pytest.approx(0.5) and r["fee"] == pytest.approx(0.07)


def test_partial_fill_cancels_rest_then_closes_filled_part(lost):
    lost.v.entry("open", 0.4)
    lost.run()
    assert lost.v.cancelled == ["e1"] and lost.v.sent[0]["amount"] == 0.4
    assert lost.run(rec.RETRY_S) == "closed"


def test_fill_while_cancelling_is_closed(lost):
    lost.v.entry()

    def race(oid, pair):
        lost.v.entry("closed", 1.)
        raise ValueError("already filled")
    lost.v.cancel_order = race
    lost.run()
    assert lost.v.sent[0]["amount"] == 1. and lost.run(rec.RETRY_S) == "closed"


def test_close_reply_lost_never_double_closes(lost):
    lost.v.entry("closed", 1.)
    lost.v.close_times_out = True
    lost.run()
    assert lost.events() == ["found", "closing"]
    assert lost.run(rec.RETRY_S) == "claimed"                                # 没有平仓单号：等仓位持续为零
    assert lost.run(rec.MISSING_S) == "closed" and len(lost.v.sent) == 1
    assert lost.results()[0]["gross_pnl"] is None                            # 成交价不明，不估算


def test_position_lag_is_not_read_as_flat(lost):
    lost.v.entry("closed", 1.)
    pos, lost.v.pos = lost.v.pos, None
    assert lost.run() == "claimed" and lost.v.sent == []
    lost.v.pos = pos
    lost.run(rec.RETRY_S)
    assert len(lost.v.sent) == 1


def test_position_closed_elsewhere_is_recorded_without_order(lost):
    lost.v.entry("closed", 1.)
    lost.v.pos = None
    lost.run()
    assert lost.run(rec.MISSING_S) == "closed" and lost.v.sent == []
    assert lost.results()[0]["event"] == "closed_elsewhere"


def test_restart_midway_continues(lost):
    lost.v.entry("closed", 1.)
    lost.run()
    lost.env.s._lost = None                                                  # 新进程没有内存状态
    assert lost.run() == "closed" and len(lost.v.sent) == 1


# ------------------------------------------------------------------ 没有到达交易所
def test_never_arrived_needs_continuous_absence(lost):
    assert lost.run() == "claimed"
    assert lost.run(rec.MISSING_S - 20) == "claimed"
    lost.v.down = True
    assert lost.run(rec.RETRY_S) == "claimed"                                # 查询失败：重新计时
    lost.v.down = False
    assert lost.run(rec.RETRY_S) == "claimed"
    assert lost.run(rec.MISSING_S - 1) == "claimed"
    assert lost.run(rec.RETRY_S) == "cancelled"
    assert lost.results()[0]["event"] == "never_arrived" and lost.v.sent == lost.v.cancelled == []


def test_late_arrival_during_wait_is_handled(lost):
    lost.run()
    lost.v.entry()
    assert lost.run(rec.RETRY_S) == "cancelled" and lost.v.cancelled == ["e1"]


# ------------------------------------------------------------------ 对不上就不动
@pytest.mark.parametrize("setup", [
    lambda v: v.entry(amount=2.),
    lambda v: v.entry(price=99.),
    lambda v: (v.entry(), v.entry(oid="e2")),
    lambda v: v.entry("closed", 1., symbol=ETH),
    lambda v: (v.entry("closed", 1.), setattr(v.pos, "position", 1.5)),
    lambda v: (v.entry("closed", 1.), setattr(v.pos, "side", "short")),
    lambda v: (v.entry("closed", 1.), v.orders.clear()),                     # 有仓位、没有单
    lambda v: setattr(v, "down", True),
])
def test_mismatch_touches_nothing(lost, setup):
    setup(lost.v)
    for wait in (0, rec.MISSING_S, rec.MISSING_S):
        assert lost.run(wait) == "claimed"
    assert lost.v.sent == lost.v.cancelled == []
    assert [i["kind"] for i in book.issues(lost.clock.now)] == ["unverified"]


@pytest.mark.parametrize("kw", [{"side": "sell"}, {"at": NOW - timedelta(minutes=1)}, {"reduceOnly": True}])
def test_unrelated_orders_are_ignored(lost, kw):
    lost.v.entry(**kw)
    assert lost.run() == "claimed" and lost.v.cancelled == []


def test_order_known_to_freqtrade_is_never_touched(lost):
    lost.v.entry()
    lost.known.add("e1")
    assert lost.run() == "claimed" and lost.v.cancelled == []


def test_wrong_account_or_other_exchange_does_nothing(lost, monkeypatch):
    lost.v.entry()
    lost.env.s._account_uid = "1002"
    assert lost.run() == "claimed" and lost.v.cancelled == []
    lost.env.s._account_uid = None
    monkeypatch.setattr(rec, "EXCHANGES", ())
    assert lost.run(rec.RETRY_S) == "claimed" and lost.v.cancelled == []


def test_too_old_claim_is_left_to_human(lost):
    lost.v.entry()
    assert lost.run(7 * 86400) == "claimed" and lost.v.cancelled == []


def test_live_trade_is_not_recovered(env, monkeypatch):
    did, tag = claimed(env, order_type="limit", limit_price=100.1)
    t = trade(tag)
    t.orders[0].ft_price = 100.1
    restart_with(monkeypatch, [t])
    env.s._recover_lost = Mock()
    env.s.sync_plan_orders()
    env.s._recover_lost.assert_not_called()


# ------------------------------------------------------------------ 撤权、暂停、告警
def test_runs_after_revocation_and_hold(lost):
    book.HOLD.touch()
    (lost.env.admin / "agent-level").write_text("0")
    lost.v.entry("closed", 1.)
    lost.run()
    assert lost.run(rec.RETRY_S) == "closed"


def test_auto_close_blocks_new_entries_until_next_utc_day(lost):
    lost.v.entry("closed", 1.)
    lost.run()
    lost.run(rec.RETRY_S)
    lost.env.clock.now.return_value = lost.clock.now
    did = decide(lost.env, "lv2", pair=ETH, stop=49.3)
    got = lost.env.service.handle({"op": "submit", "decision_id": did, "wake_id": "lv2"})
    assert not got["ok"] and got["detail"] == book.LOST_HALT
    with pytest.raises(ValueError, match="答复丢失"):
        lost.env.s._entry_authorization(BTC, lost.clock.now)
    st = lost.env.service.handle({"op": "status"})
    assert st["entry_blocked"] == book.LOST_HALT and "已自动平仓" in book.status_text(st)
    midnight = (NOW + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    assert book.lost_halted(midnight - timedelta(seconds=1)) and not book.lost_halted(midnight)


def test_monitor_reports_each_result_once(lost):
    lost.v.entry("closed", 1.)
    lost.run()
    lost.run(rec.RETRY_S)
    m = NS(cfg=binance_monitor.MonitorConfig(live_book=str(book.ROOT / "execution.sqlite")), LOST_WINDOW_S=3600,
           journal=Mock())
    rows = binance_monitor.BinanceMonitor.lost_entries(m, lost.clock.now.timestamp())
    eng = alerts_core.AlertEngine()
    a, = eng.check_lost_entries(rows)
    assert a.rule == "live_entry_recovered" and a.severity == alerts_core.SEV_CRIT and "已自动平仓" in a.detail
    assert eng.check_lost_entries(rows) == []


def test_records_are_append_only_and_old_book_is_upgraded(lost):
    path = book.ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE lost_entry")                                  # v2.92 及更早的库
    assert book.lost_results(NOW, 60) == [] and not book.lost_halted(NOW)
    lost.v.entry()
    assert lost.run() == "cancelled"
    with closing(sqlite3.connect(path)) as db:
        for q in ("UPDATE lost_entry SET event='x'", "DELETE FROM lost_entry"):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(q)


# ------------------------------------------------------------------ 真实的 freqtrade OKX 类 + ccxt 解析（离线）
def test_real_okx_adapter_finds_cancelled_and_sends_reduce_only(monkeypatch):
    api = ccxt.okx()
    raw = {"id": "BTC-USDT-SWAP", "symbol": BTC, "base": "BTC", "quote": "USDT", "settle": "USDT", "baseId": "BTC",
           "quoteId": "USDT", "settleId": "USDT", "type": "swap", "spot": False, "margin": False, "swap": True,
           "future": False, "option": False, "contract": True, "linear": True, "inverse": False, "contractSize": 0.01,
           "active": True, "precision": {"amount": 0.01, "price": 0.1}, "limits": {}, "info": {}}
    api.set_markets([raw])
    ms = str(int(NOW.timestamp() * 1000))
    # v2.104：固定时钟。freqtrade 对 7 天前的订单另查归档接口，写死的 NOW 过了 7 天测试就会失败
    monkeypatch.setattr("freqtrade.exchange.okx.dt_now", lambda: NOW)
    base = {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "side": "buy", "posSide": "net", "ordType": "limit", "px": "100.1",
            "sz": "100", "reduceOnly": "false", "cTime": ms, "uTime": ms, "tag": "", "clOrdId": "", "avgPx": "", "fee": "0",
            "feeCcy": "USDT", "lever": "2", "tdMode": "isolated", "accFillSz": "0"}
    api.privateGetTradeOrdersPending = lambda r: {"code": "0", "data": []}
    api.privateGetTradeOrdersHistory = lambda r: {"code": "0", "data": [{**base, "ordId": "e1", "state": "canceled"}]
                                                  if r["state"] == "canceled" else []}
    sent = []
    post = lambda r: sent.append(r) or {"code": "0", "data": [{"ordId": "x1", "clOrdId": "", "sCode": "0", "sMsg": "", "tag": ""}]}
    api.privatePostTradeOrder = post
    api.privatePostTradeBatchOrders = post
    ex = Okx.__new__(Okx)
    ex._api, ex._config, ex._params, ex._markets = api, {"dry_run": False}, {}, api.markets
    ex.trading_mode, ex.margin_mode, ex.net_only, ex.log_responses = TradingMode.FUTURES, MarginMode.ISOLATED, True, False
    ex._ft_has, ex._exchange_ws = {**Okx._ft_has_default, **Okx._ft_has, **Okx._ft_has_futures}, None
    ex._api_async, ex.loop = NS(has=api.has), None
    o, = rec._orders(ex, BTC, NOW - timedelta(seconds=5))
    assert (o["id"], o["status"], o["amount"], o["filled"], o["timestamp"]) == ("e1", "canceled", 1., 0., int(ms))
    assert ex.amount_to_contract_precision(BTC, 1.00004) == o["amount"] and ex.price_to_precision(BTC, 100.1) == o["price"]
    ex.create_order(pair=BTC, ordertype="market", side="sell", amount=0.4, rate=100.1, leverage=2., reduceOnly=True,
                    initial_order=False)
    req = sent[0][0] if isinstance(sent[0], list) else sent[0]
    assert (req["ordType"], req["side"], float(req["sz"]), req["reduceOnly"], req["tdMode"]) \
        == ("market", "sell", 40., True, "isolated")
