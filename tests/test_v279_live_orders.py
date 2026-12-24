"""v2.79（第三阶段模块 A）：临场单执行库、临场代理、AgentLive。临时库、合成行情、离线 ccxt 客户端，不联网。"""
import io
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pandas as pd
import pytest
from freqtrade.enums import RunMode, State
from freqtrade.rpc.rpc import RPC

from s03ft import cli, live, live_account, live_order as book, live_preflight, testnet
from test_v277_live import BTC, ETH, NOW as DECIDED, bounds, enter, write_bars

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "monitor"))
import AgentLive as strategy  # noqa: E402
import framework_base as fw  # noqa: E402
import gate  # noqa: E402
import live_gate  # noqa: E402

pytestmark = pytest.mark.real_defaults
NOW = DECIDED + timedelta(minutes=1)
UID, PLAN_UID = "1001", "1002"                          # 假的账户编号（v2.88 账户绑定）
ALLOW = NS(allow_entry=lambda *a: [], allow_manage=lambda *a: [])


def save(path, data):
    Path(path).write_text(json.dumps(data), encoding="utf-8")


def bot(name, ticker, frame):
    ex = json.loads(testnet.config_path(BASE, name).read_text("utf-8"))["exchange"]
    s = strategy.AgentLive.__new__(strategy.AgentLive)
    s.config = dict(strategy="AgentLive", bot_name=book.BOT, initial_state="paused",
                    fw_testnet_only=True, dry_run=False, exchange=ex, runmode=RunMode.LIVE,
                    stake_currency="USDT", stake_amount=1, margin_mode="isolated", trading_mode="futures",
                    position_adjustment_enable=True, max_entry_position_adjustment=0, use_exit_signal=True,
                    order_types={"entry": "limit", "stoploss_on_exchange": True},
                    fw_kill_switch={"enabled": True, "daily_dd_pct": 1},
                    fw_limits={"risk_per_trade": 0.001, "max_open_risk": 0.002},
                    user_data_dir=book.ROOT / "user_data",
                    db_url="sqlite:///" + str(book.ROOT / "tradesv3.agent-live-testnet.sqlite"))
    s.dp = NS(runmode=RunMode.LIVE, current_whitelist=lambda: [BTC, ETH],
              _exchange=NS(_api=testnet.offline_api(ex), _api_async=testnet.offline_api(ex), _exchange_ws=None),
              ticker=lambda pair: ticker, get_analyzed_dataframe=lambda *a: (frame, None),
              get_pair_dataframe=lambda *a, **kw: pd.DataFrame())
    s.dp._exchange._api.fetch_accounts = lambda: [{"id": UID, "info": {"uid": UID}}]
    s.wallets = NS(get_total_stake_amount=lambda: 10000, update=Mock(), get_all_positions=lambda: {})
    s.order_types = s.config["order_types"]
    s.bot_start()
    return s


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    admin = root / "agent-live"
    admin.mkdir()
    data = root / "futures"
    end = DECIDED.replace(minute=0)
    for pair, px in ((BTC, 100.0), (ETH, 50.0)):
        write_bars(data, pair, "1h", [px] * 50, end)
    monkeypatch.setattr(book, "ROOT", root)
    monkeypatch.setattr(book, "HOLD", root / "hold")
    monkeypatch.setattr(live, "LIVE_DIR", str(admin))
    monkeypatch.setattr(live, "LIVE_DB", str(root / "shadow.sqlite"))
    monkeypatch.setattr(live, "OWNER_UID", os.getuid())
    monkeypatch.setattr(strategy, "_now", lambda: NOW)
    # 模块 B 的风控另测，这里用放行的假模块（v2.88 起模块不可用 = 拒绝开仓）
    monkeypatch.setattr(strategy, "live_risk", ALLOW)
    monkeypatch.setattr(book, "bounds_changed_at", lambda: DECIDED - timedelta(days=1))
    clock = Mock()
    clock.now.return_value = NOW
    monkeypatch.setattr(live_gate, "datetime", clock)
    monkeypatch.setattr(fw.Trade, "get_trades_proxy", Mock(return_value=[]))
    monkeypatch.setattr("socket.socket.connect", Mock(side_effect=AssertionError("network")))
    monkeypatch.setattr("subprocess.run", Mock(side_effect=AssertionError("process")))
    (root / "user_data").mkdir()
    save(root / "alerts.health.json", {"checked": DECIDED.timestamp(), "expires": NOW.timestamp() + 7200})
    save(root / "user_data/fw_kill.json", {"day": NOW.date().isoformat(), "start_equity": 10000})
    b = bounds(mode="testnet", pair_pool={"crypto": [BTC, ETH]})
    save(admin / "bounds.json", b)
    (admin / "agent-level").write_text("3", "utf-8")
    (admin / "account.key").write_text("k" * 40, "utf-8")
    os.chmod(admin / "account.key", 0o640)
    save(admin / "account.json", {"exchange": "okx", "account": live_account.fingerprint("okx", UID),
                                  "forbidden": [live_account.fingerprint("okx", PLAN_UID)]})
    for f in admin.iterdir():
        if f.name != "account.key":
            os.chmod(f, 0o644)
    book.init_book()
    ticker = {"symbol": BTC, "last": 100.1, "timestamp": NOW.timestamp() * 1000}
    frame = pd.DataFrame([dict(date=pd.Timestamp(NOW).floor("1min"), open=100., high=100.2, low=99.9, close=100.1,
                               volume=10.)])
    s = bot("okx", ticker, frame)
    rpc = Mock()
    rpc.get.return_value = RPC._rpc_show_config(s.config, State.RUNNING, s.version())
    service = live_gate.LiveGate(rpc, Mock())
    return NS(s=s, b=b, admin=admin, data=data, ticker=ticker, frame=frame, rpc=rpc, service=service, clock=clock)


def decide(env, wake="lv1", **kw):
    """交易员决定 → 影子账本（v2.78 的 record），返回决定编号。止损距离要在框架的 stop_min_pct–stop_max_pct 之内。"""
    kw.setdefault("stop", 98.5)
    with closing(live.connect(live.LIVE_DB)) as con:
        out = live.record(env.b, "3", {"wake_id": wake, "decisions": [enter(**kw)]}, con, DECIDED, env.data,
                          news_file="", events_file="")
    r = out["results"][0]
    assert r["accepted"], r
    return r["decision_id"]


def submit(env, wake="lv1", **kw):
    did = decide(env, wake, **kw)
    got = env.service.handle({"op": "submit", "decision_id": did, "wake_id": wake})
    assert got["ok"] and got["state"] == "waiting", got
    return did


def signal(env, pair=BTC):
    with patch.object(env.s, "_add_regime_columns", side_effect=lambda df, md: df):
        row = env.s.advise_entry(env.frame.copy(), {"pair": pair}).iloc[-1]
    return row.enter_tag if row.enter_long or row.enter_short else None


def confirm(env, tag, side="long", rate=100.15, amount=1, kind="limit"):
    return env.s.confirm_trade_entry(BTC, kind, amount, rate, "GTC", NOW, tag, side)


def order(side, filled=1., status="closed", oid="entry", size=1., price=100.15):
    return NS(ft_order_side=side, safe_filled=filled, filled=filled, status=status, ft_is_open=status == "open",
              order_id=oid, ft_pair=BTC, ft_amount=size, ft_price=price, order_type="limit")


def trade(tag, short=False):
    data = {}
    return NS(id=1, strategy="AgentLive", exchange="okx", enter_tag=tag, pair=BTC, is_short=short, is_open=True,
              entry_side="sell" if short else "buy", exit_side="buy" if short else "sell", amount=1., open_rate=100.15,
              leverage=1., has_open_orders=False, stake_amount=100., orders=[order("sell" if short else "buy")],
              open_date_utc=NOW, get_custom_data=data.get, set_custom_data=data.__setitem__)


# ------------------------------------------------------------------ 授权与代理
def test_ioc_order_uses_shadow_fill_as_cap_and_signal(env):
    did = submit(env)
    got = book.show(did, NOW)
    cap = 100 * (1 + env.b["max_slippage_bp"] / 1e4)
    assert got["entry_price"] == pytest.approx(cap) and got["order_type"] == "ioc" and got["stop"] == 98.5
    tag = signal(env)
    assert strategy._oid(tag) == did
    assert signal(env, ETH) is None


def test_limit_order_price_is_trader_limit(env):
    did = submit(env, order_type="limit", limit_price=99.8)
    assert book.show(did, NOW)["entry_price"] == 99.8


@pytest.mark.parametrize("change", [
    {"mode": "shadow"}, {"enabled": False}, {"authorized_from": "2027-01-01T00:00:00+00:00"},
])
def test_gate_refuses_without_testnet_authorization(env, change):
    did = decide(env)
    save(env.admin / "bounds.json", {**env.b, **change})
    got = env.service.handle({"op": "submit", "decision_id": did, "wake_id": "lv1"})
    assert not got["ok"]


def test_gate_refuses_level_hold_kill_monitor_and_wrong_target(env):
    did = decide(env)
    req = {"op": "submit", "decision_id": did, "wake_id": "lv1"}
    (env.admin / "agent-level").write_text("2")
    assert not env.service.handle(req)["ok"]
    (env.admin / "agent-level").write_text("3")
    book.HOLD.touch()
    assert not env.service.handle(req)["ok"]
    book.HOLD.unlink()
    for item in ({"strategy": "AgentPlan"}, {"bot_name": "s03-freqtrade-agent"}, {"state": "paused"},
                 {"force_entry_enable": True}, {"stoploss_on_exchange": False}, {"strategy_version": None}):
        with patch.dict(env.rpc.get.return_value, item):
            assert not env.service.handle(req)["ok"]
    save(book.ROOT / "user_data/fw_kill.json", {"day": NOW.date().isoformat(), "start_equity": 10000, "killed": True})
    assert not env.service.handle(req)["ok"]


def test_gate_accepts_ids_only(env):
    did = decide(env)
    for body in ({"op": "submit", "decision_id": did, "wake_id": "lv1", "price": 1}, {"op": "forceenter"},
                 {"op": "submit", "decision_id": did, "wake_id": "other"}, {"op": "submit", "decision_id": "x", "wake_id": "lv1"},
                 [1], {"op": "exit", "order_id": did}):
        assert not env.service.handle(body)["ok"]


def test_rejected_or_stale_or_non_entry_decisions_refused(env):
    with closing(live.connect(live.LIVE_DB)) as con:
        out = live.record(env.b, "3", {"wake_id": "lv1", "decisions": [enter(risk_scale=0.9, stop=98.5)]}, con, DECIDED, env.data,
                          news_file="", events_file="")
    rejected = out["results"][0]["decision_id"]
    assert not env.service.handle({"op": "submit", "decision_id": rejected, "wake_id": "lv1"})["ok"]
    did = decide(env, "lv2")
    env.clock.now.return_value = DECIDED + timedelta(minutes=env.b["max_price_age_min"] + 1)
    assert not env.service.handle({"op": "submit", "decision_id": did, "wake_id": "lv2"})["ok"]


def test_duplicate_quota_one_per_pair_and_cancel(env):
    did = submit(env)
    assert env.service.handle({"op": "submit", "decision_id": did, "wake_id": "lv1"})["duplicate"]
    assert env.service.handle({"op": "cancel", "order_id": did})["state"] == "cancelled"
    assert signal(env) is None
    other = submit(env, "lv2", pair=ETH, stop=49.3)
    assert [o["id"] for o in env.service.handle({"op": "list"})["orders"]] == [other]


def test_ioc_expires_after_window(env):
    did = submit(env)
    later = DECIDED + timedelta(seconds=book.IOC_WINDOW_S + 1)
    assert book.show(did, later)["state"] == "expired"


# ------------------------------------------------------------------ AgentLive：下单前复查
def test_final_quote_and_risk_before_claim(env):
    did = submit(env)
    tag = signal(env)
    for kw in ({"kind": "market"}, {"amount": 100000}, {"side": "short"}, {"rate": 100.5}):
        assert not confirm(env, tag, **kw)
    for q in ({"last": 100.5}, {"symbol": ETH}, {"timestamp": 1}, {"last": 98.0}):
        with patch.dict(env.ticker, q):
            assert not confirm(env, tag)
        if q.get("last") == 98.0:
            break
    assert book.show(did, NOW)["state"] == "invalidated"                      # 最新价越过止损 → 作废


def test_claim_once_then_fill_and_close(env):
    did = submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    assert book.show(did, NOW)["state"] == "claimed"
    assert not confirm(env, tag)
    t = trade(tag)
    env.s.record_plan_fill(BTC, t, t.orders[0], NOW)
    assert book.show(did, NOW)["last_order_phase"] == "stop_missing"
    t.orders.append(order("stoploss", 0., status="open", oid="sl"))
    env.s.record_plan_fill(BTC, t, t.orders[0], NOW)
    got = book.show(did, NOW)
    assert got["state"] == "filled" and got["last_order_phase"] == "protected"
    t.is_open = False
    t.orders[-1] = order("stoploss", 1., status="closed", oid="sl")
    env.s.record_plan_fill(BTC, t, t.orders[0], NOW)
    assert book.show(did, NOW)["state"] == "closed"


def test_risk_scale_reaches_sizing(env):
    submit(env, risk_scale=0.25)
    tag = signal(env)
    assert env.s.entry_risk_scale(tag) == 0.25
    full = env.s.custom_stake_amount(BTC, NOW, 100.15, 0, None, 1e9, 1.0, tag, "long")
    with patch.object(env.s, "entry_risk_scale", return_value=1.0):
        assert env.s.custom_stake_amount(BTC, NOW, 100.15, 0, None, 1e9, 1.0, tag, "long") == pytest.approx(full * 4)
    with patch.object(env.s, "entry_risk_scale", return_value=1.5):
        assert env.s.custom_stake_amount(BTC, NOW, 100.15, 0, None, 1e9, 1.0, tag, "long") == 0


def test_allocation_live_share(env, tmp_path, monkeypatch):
    submit(env, risk_scale=0.5)
    tag = signal(env)
    f = tmp_path / "alloc.json"
    monkeypatch.setattr(strategy, "ALLOCATION", str(f))
    f.write_text(json.dumps({"default": 0.5, "plan": 0.2}))
    assert env.s.entry_risk_scale(tag) == 0.5
    f.write_text(json.dumps({"default": 0.5, "plan": 0.2, "live": 0.2}))
    assert env.s.entry_risk_scale(tag) == pytest.approx(0.1)
    f.write_text(json.dumps({"live": 2}))
    assert env.s.entry_risk_scale(tag) == 0.0


def test_ioc_cancels_at_first_timeout_check_and_limit_on_expiry(env):
    submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    t = trade(tag)
    assert env.s.check_entry_timeout(BTC, t, NS(status="open", filled=0), NOW)


def test_limit_pending_kept_until_expiry(env):
    did = submit(env, order_type="limit", limit_price=100.1)
    tag = signal(env)
    assert confirm(env, tag, rate=100.1)
    t = trade(tag)
    assert not env.s.cancel_pending_plan(BTC, t, NOW)
    with patch.object(strategy, "_now", lambda: DECIDED + timedelta(minutes=env.b["limit_valid_min"] + 1)):
        assert env.s.cancel_pending_plan(BTC, t, NOW)
    assert book.show(did, DECIDED + timedelta(minutes=env.b["limit_valid_min"] + 1))["state"] == "cancelling"


@pytest.mark.parametrize("change", [
    {"dry_run": True}, {"fw_testnet_only": False}, {"initial_state": "running"}, {"force_entry_enable": True},
    {"fw_kill_switch": {}}, {"fw_agent": {"risk_scale": 1}}, {"db_url": "sqlite:///other"}, {"bot_name": "s03-freqtrade-agent"},
    {"order_types": {"entry": "market", "stoploss_on_exchange": True}}, {"strategy": "AgentPlan"},
])
def test_unsafe_bot_settings(env, change):
    env.s.config.update(change)
    with pytest.raises(ValueError):
        env.s.validate_settings()


def test_tamper_stops_entry(env):
    did = submit(env)
    with closing(sqlite3.connect(book.ROOT / "execution.sqlite")) as db, db:
        src = json.loads(db.execute("select source from orders").fetchone()[0])
        src["order"]["stop"] = 90.0
        db.execute("update orders set source = ?", (json.dumps(src),))
    with pytest.raises(ValueError):
        book.show(did, NOW)
    assert signal(env) is None
    with closing(sqlite3.connect(book.ROOT / "execution.sqlite")) as db:
        with pytest.raises(sqlite3.DatabaseError):
            with db:
                db.execute("delete from audit")


def test_book_refuses_reinit(env):
    with pytest.raises(FileExistsError):
        book.init_book()


# ------------------------------------------------------------------ 接口、命令行、部署
def test_http_route_and_token_isolation(env):
    def send(path, token="x" * 30):
        handler = gate.make_handler(None, None, "x" * 30, plan_service=env.service, service_path="/live")
        h = handler.__new__(handler)
        h.path, h.rfile, h.wfile = path, io.BytesIO(b"{}"), io.BytesIO()
        h.headers = {"Authorization": "Bearer " + token, "Content-Length": "2"}
        codes = []
        h.send_response = lambda code, *args: codes.append(code)
        h.send_header = lambda *args: None
        h.end_headers = lambda: None
        h.do_POST()
        return codes[0]
    assert send("/live", "bad") == 401
    for path in ("/plan", "/preset", "/pause", "/forceenter", "/forceexit"):
        assert send(path) == 404
    assert send("/live") == 409


def test_cli_only_sends_ids(env):
    with patch.object(book, "gate_call", return_value={"ok": True}) as call:
        assert cli.main(["live-order", "submit", "0123456789ab", "lv1"]) == 0
        call.assert_called_once_with({"op": "submit", "decision_id": "0123456789ab", "wake_id": "lv1"})
        assert cli.main(["live-order", "submit", "0123456789ab"]) == 1
        assert call.call_count == 1


def test_preflight(env, monkeypatch):
    conf = dict(env.s.config, api_server=dict(enabled=True, listen_ip_address="127.0.0.1", listen_port=8082))
    conf.pop("user_data_dir")
    conf.pop("runmode")
    save(env.admin / "ft-config.json", conf)
    os.chmod(env.admin / "ft-config.json", 0o644)
    with patch.dict(os.environ, {}, clear=True):
        live_preflight.check(BASE)
        for key, value in (("initial_state", "running"), ("db_url", "sqlite:///default"), ("strategy", "AgentPlan"),
                           ("api_server", dict(enabled=True, listen_ip_address="0.0.0.0", listen_port=8082))):
            save(env.admin / "ft-config.json", {**conf, key: value})
            with pytest.raises(ValueError):
                live_preflight.check(BASE)
        save(env.admin / "ft-config.json", conf)
        os.environ["FREQTRADE__DRY_RUN"] = "false"
        with pytest.raises(ValueError):
            live_preflight.check(BASE)


def test_templates_manual_and_isolated():
    d = BASE / "deploy/agent-live"
    for name in ("s03-freqtrade-live", "s03-ft-live-gate", "s03-ft-live-monitor"):
        unit = (d / f"{name}.service.example").read_text("utf-8")
        assert "Restart=no" in unit and "WantedBy" not in unit and "agent-plan" not in unit and "s03-ft-agent" not in unit
        assert ("testnet.env" in unit) == (name == "s03-freqtrade-live")
    assert "live-gate" in (d / "s03-ft-live-gate.service.example").read_text("utf-8")
    assert "8082" in (d / "monitor.example.toml").read_text("utf-8")
    assert "s03ft.live_preflight" in (d / "s03-freqtrade-live.service.example").read_text("utf-8")


def test_driver_submits_only_accepted_entry_ids_in_testnet_mode(tmp_path):
    from test_v277_live import Fake, driver, _env

    scan = {"ok": True, "due": True, "interval_due": False, "pairs": {BTC: [{"event": "breakout", "detail": "x"}]},
            "us_session": {}}
    results = [{"decision_id": "0123456789ab", "action": "enter_long", "accepted": True},
               {"decision_id": "0123456789ac", "action": "enter_short", "accepted": False},
               {"decision_id": "0123456789ad", "action": "tighten", "accepted": True}]

    class F(Fake):
        def __call__(self, cmd, **kw):
            if cmd[1:3] == ["live", "record"]:
                self.recorded = json.loads(kw["input"])
                return NS(returncode=0, stdout=json.dumps({"ok": True, "results": results}), stderr="")
            if cmd[1] == "live-order":
                self.calls.append((cmd, kw))
                return NS(returncode=0, stdout=json.dumps({"ok": True, "state": "waiting"}), stderr="")
            return super().__call__(cmd, **kw)

    for mode, n in (("testnet", 1), ("shadow", 0)):
        f = F({"ok": True, "blocked_reason": None, "bounds": bounds(mode=mode)}, scan,
              lambda body: {"wake_id": body["wake_id"], "decisions": []})
        assert driver.main(["scan"], run=f, env=_env(tmp_path), now=lambda: DECIDED) == 0
        sent = [c[0] for c in f.calls if c[0][1:3] == ["live-order", "submit"]]
        assert len(sent) == n
        if n:
            assert sent[0][1:] == ["live-order", "submit", "0123456789ab", f.recorded["wake_id"]]
        synced = [c[0] for c in f.calls if c[0][1:3] == ["live-order", "sync"]]     # v2.85：转交之后跟随影子
        assert len(synced) == n
        if n:
            assert f.calls[-1][0][1:3] == ["live-order", "sync"]
