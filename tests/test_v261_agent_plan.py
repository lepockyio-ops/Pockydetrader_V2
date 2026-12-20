"""临时库和合成行情。只创建离线 ccxt 客户端并调用 Freqtrade 的配置序列化方法。"""
import io
import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pandas as pd
import pytest
from freqtrade.enums import RunMode, State
from freqtrade.rpc.rpc import RPC

from test_v255_observation import NOW as START, PAIR, args, bars, decision, run, write
from s03ft import cli, plan_execution as book, plan_preflight, testnet

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "monitor"))
import AgentPlan as strategy
import framework_base as fw
import gate
import plan_gate

pytestmark = pytest.mark.real_defaults
NOW = START.replace(minute=15, second=1)


def save(name, data):
    (book.ROOT / name).write_text(json.dumps(data), encoding="utf-8")


def bot(name, ticker, frame):
    ex = json.loads(testnet.config_path(BASE, name).read_text("utf-8"))["exchange"]
    s = strategy.AgentPlan.__new__(strategy.AgentPlan)
    s.config = dict(strategy="AgentPlan", bot_name=book.BOT, initial_state="paused",
                    fw_testnet_only=True, dry_run=False, exchange=ex, runmode=RunMode.LIVE,
                    stake_currency="USDT", stake_amount=1, margin_mode="isolated", trading_mode="futures",
                    position_adjustment_enable=True, max_entry_position_adjustment=0, use_exit_signal=True,
                    order_types={"entry": "limit", "stoploss_on_exchange": True},
                    fw_kill_switch={"enabled": True, "daily_dd_pct": 1},
                    fw_limits={"risk_per_trade": 0.001, "max_open_risk": 0.002},
                    user_data_dir=book.ROOT / "user_data",
                    db_url="sqlite:///" + str(book.ROOT / "tradesv3.agent-testnet.sqlite"))
    s.dp = NS(runmode=RunMode.LIVE, current_whitelist=lambda: [PAIR],
              _exchange=NS(_api=testnet.offline_api(ex), _api_async=testnet.offline_api(ex), _exchange_ws=None),
              ticker=lambda pair: ticker, get_analyzed_dataframe=lambda *a: (frame, None),
              get_pair_dataframe=lambda *a, **kw: pd.DataFrame())
    s.wallets = NS(get_total_stake_amount=lambda: 10000, update=Mock(), get_all_positions=lambda: {})
    s.order_types = s.config["order_types"]
    s.bot_start()
    return s


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setattr(book, "ROOT", root)
    monkeypatch.setattr(book, "ADMIN", root)
    monkeypatch.setattr(book, "HOLD", root / "hold")
    monkeypatch.setenv("S03_OBSERVATIONS_DB", str(root / "obs.sqlite"))
    protected = book._protected
    monkeypatch.setattr(book, "_protected", lambda p: p.read_text("utf-8"))
    monkeypatch.setattr(strategy, "_now", lambda: NOW)
    clock = Mock()
    clock.now.return_value = START
    monkeypatch.setattr(plan_gate, "datetime", clock)
    monkeypatch.setattr(fw.Trade, "get_trades_proxy", Mock(return_value=[]))
    monkeypatch.setattr("socket.socket.connect", Mock(side_effect=AssertionError("network")))
    monkeypatch.setattr("subprocess.run", Mock(side_effect=AssertionError("process")))
    (root / "user_data").mkdir()
    save("alerts.health.json", {"checked": START.timestamp(), "expires": NOW.timestamp()+7200})
    save("user_data/fw_kill.json", {"day": START.date().isoformat(), "start_equity": 10000})
    (root / "agent-level").write_text("1.5", "utf-8")
    cfg = dict(enabled=True, exchange="okx", pairs=[PAIR], allowed_sources=["market"], authorized_from=START.isoformat(),
               max_daily=2, max_active=2, max_valid_minutes=60, max_zone_pct=3, min_first_r=1.5, max_quote_age_s=10)
    save("policy.json", cfg)
    book.init_book()
    ticker = {"symbol": PAIR, "last": 100, "timestamp": NOW.timestamp()*1000}
    frame = pd.DataFrame([dict(date=pd.Timestamp(START).floor("15min"), open=100., high=100.5,
                               low=99.5, close=100., volume=10.)])
    s = bot("okx", ticker, frame)
    rpc = Mock()
    rpc.get.return_value = RPC._rpc_show_config(s.config, State.RUNNING, s.version())
    service = plan_gate.PlanGate(rpc, Mock())
    return NS(s=s, cfg=cfg, ticker=ticker, frame=frame, rpc=rpc, service=service, clock=clock, protected=protected)


def request(wake="one", side="long", replay=False, venue="okx", sources=None, **changes):
    df = bars("15m")
    df["close"] = 100
    write(book.ROOT, df, "15m")
    cmd = args("snapshot", wake) + ["--venue", venue, "--pair", PAIR, "--data-dir", str(book.ROOT),
                                    "--format", "csv", "--tf", "15m"]
    if replay:
        cmd.extend(["--as-of", START.isoformat()])
    if sources:
        cmd.extend(["--sources", *sources])
    sid = run(cmd)["snapshot_id"]
    d = decision(sid, side)
    d["evidence"] = ["15m.close"]
    if sources:
        d.update(sources=sources, supporting=d.pop("evidence"), contradicting=["15m.sma20"],
                 report_views=[], reassess_if=[{"field": "15m.close", "op": "<", "value": 98.5}])
    if side != "wait":
        sign = 1 if side == "long" else -1
        d.update(stop=100-2*sign, invalidate=100-1.5*sign, valid_until=(START+timedelta(minutes=55)).isoformat())
    run(args("observe", wake), {**d, **changes})
    return dict(op="submit", wake_id=wake, snapshot_id=sid)


def submit(env, **kw):
    result = env.service.handle(request(**kw))
    assert result["ok"] and result["state"] == "waiting", result
    return result["id"]


def signal(env):
    with patch.object(env.s, "_add_regime_columns", side_effect=lambda df, md: df):
        row = env.s.advise_entry(env.frame.copy(), {"pair": PAIR}).iloc[-1]
    return row.enter_tag if row.enter_long or row.enter_short else None


def confirm(env, tag, side="long", rate=100, amount=1, kind="limit"):
    return env.s.confirm_trade_entry(PAIR, kind, amount, rate, "GTC", NOW, tag, side)


def order(side, filled=1., status="closed", oid="entry", size=1.):
    return NS(ft_order_side=side, safe_filled=filled, filled=filled, status=status, ft_is_open=status == "open",
              order_id=oid, ft_pair=PAIR, ft_amount=size, ft_price=100., order_type="limit")


def trade(tag, short=False):
    data = {}
    return NS(id=1, strategy="AgentPlan", exchange="okx", enter_tag=tag, pair=PAIR, is_short=short,
              is_open=True, entry_side="sell" if short else "buy",
              exit_side="buy" if short else "sell", amount=1., open_rate=100., leverage=1.,
              has_open_orders=False, stake_amount=100., orders=[order("sell" if short else "buy")], open_date_utc=NOW,
              get_custom_data=data.get, set_custom_data=data.__setitem__)


@pytest.mark.parametrize("name", testnet.EXCHANGES)
def test_offline_rpc_and_venue_guard(env, name):
    env.cfg["exchange"] = name
    save("policy.json", env.cfg)
    env.s = bot(name, env.ticker, env.frame)
    env.rpc.get.return_value = RPC._rpc_show_config(env.s.config, State.RUNNING, env.s.version())
    pid = submit(env, venue=name)
    tag = signal(env)
    assert strategy._pid(tag) == pid
    assert confirm(env, tag)
    env.s.dp._exchange._api_async.urls["api"] = "https://wrong.invalid"
    with pytest.raises(ValueError):
        env.s.validate_settings()


@pytest.mark.parametrize("side", ["long", "short"])
def test_targets_after_revoke_and_close(env, side):
    pid = submit(env, side=side)
    tag = signal(env)
    assert confirm(env, tag, side)
    t = trade(tag, side == "short")
    env.s.record_plan_fill(PAIR, t, t.orders[0], NOW)
    assert book.manage(pid, False, NOW)["state"] == "filled"
    t.set_custom_data("stop_px", 102 if t.is_short else 98)
    book.HOLD.touch()
    assert env.s.take_profit_legs(t) == [(2., .4, "ap_tp_1")]
    assert env.s.strategy_exit(PAIR, t, NOW, 100, None) is None
    assert env.s.strategy_exit(PAIR, t, NOW, 94 if t.is_short else 106, None) == "ap_final"
    t.orders.append(order(t.exit_side, .4, oid="tp1", size=.4))
    t.amount = .6
    env.s.record_plan_fill(PAIR, t, t.orders[-1], NOW)
    with pytest.raises(ValueError):
        book.manage(pid, True, NOW)
    t.is_open = False
    t.orders.append(order(t.exit_side, .6, oid="tp2", size=.6))
    env.s.record_plan_fill(PAIR, t, t.orders[-1], NOW)
    assert book.manage(pid, False, NOW)["state"] == "closed"


@pytest.mark.parametrize("change", [
    {"dry_run": True}, {"fw_testnet_only": False}, {"initial_state": "running"},
    {"force_entry_enable": True}, {"fw_kill_switch": {}}, {"fw_agent": {"risk_scale": 1}},
    {"position_adjustment_enable": False}, {"max_entry_position_adjustment": 1}, {"db_url": "sqlite:///other"},
    {"bot_name": "default"}, {"order_types": {"entry": "market", "stoploss_on_exchange": True}},
    {"order_types": {"entry": "limit", "stoploss_on_exchange": False}},
])
def test_unsafe_bot_settings(env, change):
    env.s.config.update(change)
    with pytest.raises(ValueError):
        env.s.validate_settings()


def test_gate_rejects_non_executable_sources_and_extra_fields(env):
    for data in (request(replay=True), request("wait", side="wait"), request("venue", venue="binance"),
                 {**request("extra"), "amount": 10}, {"op": "forceenter"}, {"op": "resume"}):
        assert not env.service.handle(data)["ok"]
    data = request("later")
    save("policy.json", {**env.cfg, "authorized_from": (START + timedelta(seconds=1)).isoformat()})
    env.clock.now.return_value = START + timedelta(seconds=2)
    assert not env.service.handle(data)["ok"]
    save("policy.json", env.cfg)
    env.clock.now.return_value = NOW
    assert not env.service.handle(data)["ok"]


def test_reject_wrong_target_or_permissions(env):
    msg = request()
    for item in ({"strategy_version": None}, {"exchange": "binance"}, {"bot_name": "other"},
                 {"strategy": "Other"}, {"force_entry_enable": True}, {"state": "paused"},
                 {"stoploss_on_exchange": False}):
        with patch.dict(env.rpc.get.return_value, item):
            assert not env.service.handle(msg)["ok"]
    for key, value in (("enabled", False), ("max_daily", True), ("max_zone_pct", 0.5), ("min_first_r", 3),
                       ("max_valid_minutes", 30), ("max_quote_age_s", None), ("pairs", [])):
        save("policy.json", {**env.cfg, key: value})
        assert not env.service.handle(msg)["ok"]
    save("policy.json", env.cfg)
    (book.ADMIN / "agent-level").write_text("1", "utf-8")
    assert not env.service.handle(msg)["ok"]


def test_quota_unique_submit_cancel(env):
    req = request()
    result = env.service.handle(req)
    assert result["ok"] and env.service.handle(req)["duplicate"]
    assert not env.service.handle(request("two"))["ok"]
    assert env.service.handle(dict(op="cancel", plan_id=result["id"]))["state"] == "cancelled"
    assert env.service.handle(req)["state"] == "cancelled"
    assert signal(env) is None
    other = submit(env, wake="three")
    assert env.service.handle(dict(op="cancel", plan_id=other))["ok"]
    assert not env.service.handle(request("four"))["ok"]


def test_signal_must_follow_closed_continuous_candles(env):
    submit(env)
    with patch.object(strategy, "_now", return_value=START):
        assert signal(env) is None
    with patch.object(strategy, "_now", return_value=NOW+timedelta(minutes=15)):
        assert signal(env) is None
    env.frame.loc[1] = env.frame.iloc[0]
    env.frame.loc[1, "date"] = pd.Timestamp(NOW).floor("15min")
    assert signal(env) is None
    env.frame = env.frame.drop(index=1)
    env.s.dp.get_analyzed_dataframe = lambda *a: (env.frame, None)
    assert signal(env)
    with patch.object(env.s, "plan_trigger", return_value=False):
        assert signal(env) is None


@pytest.mark.parametrize("field,value", [("volume", 0), ("volume", float("inf")), ("open", 103),
                                          ("low", float("nan")), ("close", 102)])
def test_invalid_candle(env, field, value):
    submit(env)
    env.frame.loc[0, field] = value
    assert signal(env) is None


@pytest.mark.parametrize("side,field,price", [("long", "low", 98.5), ("short", "high", 101.5)])
def test_invalidation_wins_over_close(env, side, field, price):
    pid = submit(env, side=side)
    env.frame.loc[0, field] = price
    assert signal(env) is None
    assert book.manage(pid, False, NOW)["state"] == "invalidated"


def test_realtime_touch_cannot_revive(env):
    pid = submit(env)
    tag = signal(env)
    env.ticker["last"] = 98.5
    assert not confirm(env, tag)
    env.ticker["last"] = 100
    assert not confirm(env, tag)
    assert book.manage(pid, False, NOW)["state"] == "invalidated"


def test_final_quote_and_risk_before_claim(env):
    pid = submit(env)
    tag = signal(env)
    for kw in ({"kind": "market"}, {"amount": 100000}, {"amount": 6}, {"side": "short"}, {"rate": 100.5}):
        assert not confirm(env, tag, **kw)
    assert not confirm(env, tag+"x")
    for q in ({"last": 101.5}, {"symbol": "OTHER"}, {"last": float("nan")}, {"timestamp": 1},
              {"timestamp": (NOW.timestamp()+5)*1000}):
        with patch.dict(env.ticker, q):
            assert not confirm(env, tag)
    for key in ("symbol", "timestamp", "last"):
        with patch.dict(env.ticker):
            del env.ticker[key]
            assert not confirm(env, tag)
    assert book.manage(pid, False, NOW)["state"] == "waiting"
    assert confirm(env, tag)
    assert not confirm(env, tag)


def test_restart_and_concurrency(env):
    pid = submit(env)
    tag = signal(env)
    def claim(_):
        return book.inspect_plan(PAIR, NOW, env.cfg, pid=pid, price=100, claim=True, request=(tag, 1., 100.))
    with ThreadPoolExecutor(4) as pool:
        assert sum(bool(r) for r in pool.map(claim, range(8))) == 1
    env.s = bot("okx", env.ticker, env.frame)
    assert signal(env) is None
    assert book.manage(pid, False, NOW)["state"] == "claimed"
    with pytest.raises(FileExistsError):
        book.init_book()


@pytest.mark.parametrize("reason", ["hold", "degrade", "kill", "stale", "policy", "direction", "whitelist"])
def test_revoke_between_signal_and_submit(env, reason):
    submit(env)
    tag = signal(env)
    if reason == "hold":
        book.HOLD.touch()
    elif reason == "degrade":
        (book.ADMIN / "agent-level").write_text("1", "utf-8")
    elif reason == "kill":
        save("user_data/fw_kill.json", {"killed": True})
    elif reason == "stale":
        save("alerts.health.json", {"checked": START.timestamp(), "expires": NOW.timestamp()})
    elif reason == "policy":
        save("policy.json", {**env.cfg, "max_daily": 3})
    elif reason == "direction":
        env.s.config["fw_trade_direction"] = "short"
    else:
        env.s.dp.current_whitelist = lambda: []
    assert not confirm(env, tag)


def test_revoked_while_fetching_quote(env):
    submit(env)
    tag = signal(env)
    def revoke(pair):
        book.HOLD.touch()
        return env.ticker
    env.s.dp.ticker = revoke
    assert not confirm(env, tag)


def test_pending_cancel_racing_fill(env):
    pid = submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    t = trade(tag)
    assert not env.s.cancel_pending_plan(PAIR, t, NOW)
    env.clock.now.return_value = NOW
    assert env.service.handle(dict(op="cancel", plan_id=pid))["state"] == "cancelling"
    assert env.s.cancel_pending_plan(PAIR, t, NOW)
    t.amount = .5
    t.orders = [order("buy", .5, "canceled")]
    env.s.record_plan_fill(PAIR, t, t.orders[0], NOW)
    assert book.manage(pid, False, NOW)["state"] == "filled"


def test_pending_timeout_and_waiting_expiry(env):
    pid = submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    end = START + timedelta(minutes=60)
    env.ticker["timestamp"] = end.timestamp()*1000
    with patch.object(strategy, "_now", return_value=end):
        assert env.s.cancel_pending_plan(PAIR, trade(tag), end)
    assert book.manage(pid, False, end)["state"] == "cancelling"


def test_waiting_expiry_clock_rollback(env):
    pid = submit(env)
    end = START + timedelta(minutes=60)
    assert book.manage(pid, False, end)["state"] == "expired"
    with pytest.raises(ValueError):
        book.manage(pid, False, NOW)


@pytest.mark.parametrize("sql", ["UPDATE execution SET source='{}'", "UPDATE execution SET state='waiting'"])
def test_tamper_stops_entry(env, sql):
    pid = submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    with closing(sqlite3.connect(book.ROOT / "execution.sqlite")) as db, db:
        db.execute(sql)
    with pytest.raises((ValueError, KeyError)):
        book.manage(pid, False, NOW)
    assert not confirm(env, tag)


def test_bad_permissions_or_missing_book(env):
    path = book.ADMIN / "agent-level"
    path.chmod(0o666)
    with pytest.raises(ValueError):
        env.protected(path)
    (book.ROOT / "execution.sqlite").rename(book.ROOT / "missing.sqlite")
    assert not env.service.handle(request())["ok"]
    assert not (book.ROOT / "execution.sqlite").exists()


def test_default_gate_no_plan_ops(env):
    import agent_policy
    base = agent_policy.PolicyService(env.rpc, Mock())
    assert base._environment_issue({"testnet_target": {"bot_name": book.BOT, "exchange": "okx"}},
                                   env.rpc.get.return_value)


def test_cli_only_sends_ids(env):
    with patch.object(cli, "gate_call", return_value={"ok": True}) as send:
        assert cli.main(["gate", "plan", "submit", "test", "a"*64]) == 0
        send.assert_called_once_with("plan", body={"op": "submit", "wake_id": "test", "snapshot_id": "a"*64})
        assert cli.main(["gate", "plan", "market", "X"]) != 0
        assert send.call_count == 1


def test_http_token_and_route_isolation(env):
    def send(service, path, token="x"*30):
        handler = gate.make_handler(None, None, "x"*30, plan_service=service)
        h = handler.__new__(handler)
        h.path, h.rfile, h.wfile = path, io.BytesIO(b"{}"), io.BytesIO()
        h.headers = {"Authorization": "Bearer " + token, "Content-Length": "2"}
        codes = []
        h.send_response = lambda code, *args: codes.append(code)
        h.send_header = lambda *args: None
        h.end_headers = lambda: None
        h.do_POST()
        return codes[0]
    assert send(None, "/plan") == 404
    assert send(env.service, "/plan", "bad") == 401
    for path in ("/preset", "/pause", "/resume", "/forceenter", "/forceexit"):
        assert send(env.service, path) == 404
    assert send(env.service, "/plan") == 409


def test_preflight_rejects_unsafe_overrides(env):
    conf = dict(env.s.config, api_server=dict(enabled=True, listen_ip_address="127.0.0.1", listen_port=8081))
    conf.pop("user_data_dir")
    conf.pop("runmode")
    save("ft-config.json", conf)
    with patch.dict(os.environ, {}, clear=True):
        plan_preflight.check(BASE)
        for key, value in (("initial_state", "running"), ("db_url", "sqlite:///default"),
                           ("add_config_files", ["other.json"]), ("strategy", "Other")):
            save("ft-config.json", {**conf, key: value})
            with pytest.raises(ValueError):
                plan_preflight.check(BASE)
        save("ft-config.json", conf)
        os.environ["FREQTRADE__DRY_RUN"] = "false"
        with pytest.raises(ValueError):
            plan_preflight.check(BASE)


def test_standalone_templates_disabled_and_isolated(env):
    from binance_monitor import load_config
    d = BASE / "deploy/agent-plan"
    p = json.loads((d / "policy.example.json").read_text("utf-8"))
    assert set(p) == book.FIELDS and p["enabled"] is False and p["exchange"] is None
    m = load_config(str(d / "monitor.example.toml"))
    assert m.ft_api_url == "http://127.0.0.1:8081"
    assert m.auto_pause.enabled and m.require_exchange_stop
    for name in ("s03-freqtrade-agent", "s03-ft-agent-gate", "s03-ft-agent-monitor"):
        unit = (d / f"{name}.service.example").read_text("utf-8")
        assert "/etc/s03/ft-trader.env" not in unit
        assert ("testnet.env" in unit) == (name == "s03-freqtrade-agent")
        assert "Restart=no" in unit and "WantedBy" not in unit


def test_v260_synthesis_requires_new_submit_and_source_authorization(env):
    with patch.object(book.market, "_research", return_value=[]):
        msg = request(sources=["market", "research"])
    assert book.market.run(NS(action="review", wake_id="one"), START, None)["records"][0]["decision"]["executable"] is False
    assert not env.service.handle(msg)["ok"]
    save("policy.json", {**env.cfg, "allowed_sources": ["market", "research"]})
    assert env.service.handle(msg)["state"] == "waiting"
    assert confirm(env, signal(env))


def test_v260_market_only_no_implicit_execution(env):
    msg = request(sources=["market"])
    assert signal(env) is None
    assert env.service.handle(msg)["ok"]
    assert confirm(env, signal(env))


def test_fill_binds_actual_stop_and_partial_exit_once(env):
    pid = submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    t = trade(tag)
    t.open_rate_requested = 100
    t.open_rate = 99.5
    t.stake_amount = 99.5
    with patch.object(env.s, "_record_execution"), patch.object(env.s, "version_info", return_value={"params_hash": "test"}):
        env.s.order_filled(PAIR, t, NS(ft_order_side="buy", safe_filled=1), NOW)
    assert t.get_custom_data("stop_px") == 98
    assert t.get_custom_data("fw_init_risk") == 1.5
    assert book.manage(pid, False, NOW)["state"] == "filled"
    def adjust(px):
        return env.s.adjust_trade_position(t, NOW, px, 0, None, 10000, px, px, 0, 0)
    assert adjust(103.99) is None
    stake, label = adjust(104)
    assert stake == pytest.approx(-39.8) and label == "ap_tp_1"
    t.amount = .6
    assert adjust(104) is None


def test_tighter_fill_must_exit_instead_of_widening_stop(env):
    submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    t = trade(tag)
    t.open_rate_requested = 100
    t.open_rate = 98.01
    assert env.s._bind_stop(t) is None
    assert t.get_custom_data("fw_invalid") == "stop_too_close_after_fill"
    assert not t.get_custom_data("stop_widened")


def test_partial_and_revoked_pending_cancel_through_framework(env):
    submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    t = trade(tag)
    assert env.s.check_entry_timeout(PAIR, t, NS(status="open", filled=.1), NOW)
    book.HOLD.touch()
    assert env.s.check_entry_timeout(PAIR, t, NS(status="open", filled=0), NOW)
