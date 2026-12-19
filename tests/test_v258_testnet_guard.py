"""只创建离线 ccxt 对象并调用 RPC 的纯序列化方法。交易动作均由 FakeFt 记录。"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from freqtrade.enums import RunMode, State
from freqtrade.rpc.rpc import RPC

from test_framework_guarantees import NOW as CANDLE, strat, tag
from test_v253_agent_policy import AP, META, NOW, ROOT, FakeFt, FakeJournal, _records, presets, svc
from s03ft import testnet

V = AP.V
REQUEST = {**META, "reason": "离线测试", "name": "base", "risk_scale": 0.5}


def runtime(venue="okx"):
    config = json.loads(testnet.config_path(ROOT, venue).read_text("utf-8"))
    ex = config["exchange"]
    s = strat(config={"exchange": ex, "dry_run": False, "fw_testnet_only": True,
                      "initial_state": "paused", "bot_name": "test-agent", "runmode": RunMode.LIVE,
                      "stake_currency": "USDT", "stake_amount": 1, "strategy": "S",
                      "order_types": config["order_types"]})
    s.dp.runmode = RunMode.LIVE
    s.dp._exchange = SimpleNamespace(_api=testnet.offline_api(ex), _api_async=testnet.offline_api(ex),
                                     _exchange_ws=None)
    return s


def show(s, state="paused"):
    return RPC._rpc_show_config(s.config, State[state.upper()], s.version())


@pytest.mark.parametrize("venue", V.SUPPORTED)
def test_real_rpc_serializer_and_runtime_recheck(venue):
    s = runtime(venue)
    assert s.version() is None

    async def check():
        import ccxt.pro
        ex = s.config["exchange"]
        api = getattr(ccxt.pro, venue)(ex.get("ccxt_config", {}))
        try:
            if ex.get("demo_trading"):
                api.enable_demo_trading(True)
            s.dp._exchange._api_async = api
            s.bot_start()
            assert V.environment(show(s)) == "TESTNET"
            api.urls["api"] = {"private": "https://production.invalid"}
            assert s.version() is None and V.environment(show(s)) == "LIVE"
        finally:
            await api.close()
    asyncio.run(check())


@pytest.mark.parametrize("fault", [
    "sync", "async", "wrong_id", "ws", "ws_config", "header", "duplicate", "sandbox",
    "dry", "flag", "sim", "runmode", "unknown", "insecure", "malformed", "missing_ws", "same",
])
def test_no_marker_if_runtime_is_ambiguous(fault):
    s = runtime()
    s.bot_start()
    ex = s.dp._exchange
    if fault == "sync":
        ex._api = None
    elif fault == "async":
        ex._api_async = None
    elif fault == "wrong_id":
        ex._api_async.id = "binance"
    elif fault == "ws":
        ex._exchange_ws = object()
    elif fault == "missing_ws":
        del ex._exchange_ws
    elif fault == "same":
        ex._api_async = ex._api
    elif fault == "ws_config":
        del s.config["exchange"]["enable_ws"]
    elif fault == "header":
        ex._api.headers = {}
    elif fault == "duplicate":
        ex._api.headers = {"x-simulated-trading": "1", "X-Simulated-Trading": "0"}
    elif fault == "sandbox":
        ex._api_async.options["sandboxMode"] = 1
    elif fault == "dry":
        s.config["dry_run"] = 0
    elif fault == "flag":
        s.config["fw_testnet_only"] = "true"
    elif fault == "sim":
        s.config["fw_sim_only"] = True
    elif fault == "runmode":
        s.dp.runmode = RunMode.BACKTEST
    elif fault == "unknown":
        s.config["exchange"]["name"] = "unknown"
    elif fault == "insecure":
        ex._api.urls["api"] = "http://www.okx.com"
    else:
        ex._api.urls["api"]["private"] = "not-a-url"
    assert s.version() is None


@pytest.mark.parametrize("mode,dry,env", [
    ("live", False, "LIVE"), ("live", True, "UNKNOWN"), ("dry_run", False, "UNKNOWN"),
    ("dry_run", True, "DRY_RUN"), (None, True, "UNKNOWN"), ("future", True, "UNKNOWN"),
    ("backtest", True, "BACKTEST"), ("hyperopt", True, "BACKTEST"), ("dry_run", 1, "UNKNOWN"),
])
def test_default_allows_only_local_dry_run(tmp_path, mode, dry, env):
    ft = FakeFt()
    ft.get = lambda path: {"state": "running", "dry_run": dry, "runmode": mode}
    status = svc(tmp_path, ft).status()
    assert status["environment"] == env
    assert status["can_apply"] == (env == "DRY_RUN")


@pytest.mark.parametrize("bad", [
    True, {}, {"exchange": "okx"}, {"exchange": "live", "bot_name": "x"},
    {"exchange": "okx", "bot_name": "*"}, {"exchange": "okx", "bot_name": "x", "url": "x"},
])
def test_invalid_operator_target(tmp_path, bad):
    with pytest.raises(ValueError, match="testnet_target"):
        AP.load_presets(presets(tmp_path, testnet_target=bad))


class DemoFt(FakeFt):
    def __init__(self, tmp_path, state, venue):
        super().__init__(state)
        self.s = runtime(venue)
        self.s.bot_start()
        self.overlay = tmp_path / "overlay.json"

    def get(self, path):
        return show(self.s, self.state) if path == "show_config" else super().get(path)

    def post(self, path):
        super().post(path)
        if path == "reload_config":
            self.s.config.update(AP.load_state(self.overlay))
            self.s.bot_start()
        return {}


def service(tmp_path, state="paused", venue="okx", resume=True):
    ft = DemoFt(tmp_path, state, venue)
    policy = svc(tmp_path, ft, FakeJournal(_records(60, 45)))
    presets(tmp_path, allow_resume=resume, testnet_target={"exchange": venue, "bot_name": "test-agent"})
    return policy


@pytest.mark.parametrize("venue", V.SUPPORTED)
@pytest.mark.parametrize("state", ["running", "paused"])
def test_switch_preserves_state_and_binds_overlay(tmp_path, venue, state):
    p = service(tmp_path, state, venue, resume=False)
    assert p.status()["can_apply"] and not p.status()["allow_resume"]
    result = p.decide("preset", REQUEST, NOW)
    assert result["ok"] and p.ft.state == state, result
    assert p.ft.calls == (["reload_config", "start"] if state == "running" else ["reload_config"])
    assert p.ft.s.config["fw_agent"]["testnet_target"] == {"exchange": venue, "bot_name": "test-agent"}
    assert p.status()["can_apply"]
    p.ft.s.config["fw_testnet_only"] = False
    assert not p.ft.s.confirm_trade_entry("BTC/USDT:USDT", "limit", 1, 100, "GTC", CANDLE, tag(98), "long")
    with pytest.raises(ValueError, match="Agent"):
        p.ft.s.bot_start()
    assert p.ft.s.version() is None


@pytest.mark.parametrize("fault", [
    "default", "wrong_bot", "wrong_exchange", "manual", "live", "stop", "force", "stale", "level",
    "hold", "kill", "health", "local", "fake_mode", "invalid_marker",
])
def test_guard_blocks_mutations_even_if_body_claims_testnet(tmp_path, fault):
    p = service(tmp_path)
    s = p.ft.s
    if fault == "default":
        presets(tmp_path, allow_resume=True)
    elif fault == "wrong_bot":
        s.config["bot_name"] = "another"
    elif fault == "wrong_exchange":
        presets(tmp_path, testnet_target={"exchange": "binance", "bot_name": "test-agent"})
    elif fault == "manual":
        s.config["initial_state"] = "running"
    elif fault == "live":
        s.config.pop("fw_testnet_only")
    elif fault == "stop":
        s.config["order_types"]["stoploss_on_exchange"] = False
    elif fault == "force":
        s.config["force_entry_enable"] = True
    elif fault == "stale":
        AP.write_json(p.overlay_path, {"fw_agent": {"risk_scale": 0.75}})
    elif fault == "level":
        Path(p.level_path).write_text("0", "utf-8")
    elif fault == "hold":
        Path(p.hold_path).touch()
    elif fault == "kill":
        AP.write_json(p.kill_path, {"killed": True})
    elif fault == "health":
        p.j.fresh = lambda now: False
    elif fault == "local":
        s.config.update(dry_run=True, runmode=RunMode.DRY_RUN)
    elif fault == "fake_mode":
        s.config["runmode"] = RunMode.DRY_RUN
    else:
        s.version = lambda: "s03-testnet-v1/okx/test-agent/paused/fake"
    assert not p.status()["can_apply"] and p.status()["blocked_reason"]
    for action in ("preset", "resume"):
        assert not p.decide(action, {**REQUEST, "environment": "TESTNET", "fw_testnet_only": True}, NOW)["ok"]
    assert not p.ft.calls


@pytest.mark.parametrize("resume", [False, True])
def test_recovery_still_requires_own_permission(tmp_path, resume):
    p = service(tmp_path, resume=resume)
    assert p.decide("resume", REQUEST, NOW)["ok"] is resume
    assert p.ft.calls == (["start"] if resume else [])


@pytest.mark.parametrize("action", ["preset", "resume"])
def test_recheck_before_change(tmp_path, action):
    p = service(tmp_path)
    get = p.ft.get
    def drift(path):
        reply = get(path)
        if path == "status":
            p.ft.s.dp._exchange._api_async = None
        return reply
    p.ft.get = drift
    assert not p.decide(action, REQUEST, NOW)["ok"]
    assert not p.ft.calls and not p.ft.overlay.exists()


@pytest.mark.parametrize("fault", ["stale", "live", "target", "running", "hold", "missing"])
def test_reload_drift_never_starts(tmp_path, fault):
    p = service(tmp_path, "running")
    def drift(seconds):
        if fault == "stale":
            p.ft.s.config.pop("fw_agent")
        elif fault == "missing":
            p.ft.s.config.pop("fw_agent")
            p.ft.overlay.unlink()
        elif fault == "live":
            p.ft.s.config["fw_testnet_only"] = False
        elif fault == "target":
            presets(tmp_path)
        elif fault == "hold":
            Path(p.hold_path).touch()
        else:
            p.ft.state = "running"
    p.sleep = drift
    assert not p.decide("preset", REQUEST, NOW)["ok"]
    assert p.ft.state == "paused" and "start" not in p.ft.calls


@pytest.mark.parametrize("fault", ["running", "revoke"])
def test_last_reload_check_uses_latest_state_and_permission(tmp_path, fault):
    p = service(tmp_path, "running")
    get = p.ft.get
    def drift(path):
        if path == "status" and p.ft.calls == ["reload_config"]:
            if fault == "running":
                p.ft.state = "running"
            else:
                presets(tmp_path, enabled=False)
        return get(path)
    p.ft.get = drift
    result = p.decide("preset", REQUEST, NOW)
    assert not result["ok"] and "start" not in p.ft.calls
    assert p.ft.state == "paused"


def test_unknown_reload_result_no_second_request(tmp_path):
    p = service(tmp_path, "running")
    def timeout(action):
        p.ft.calls.append(action)
        raise TimeoutError
    p.ft.post = timeout
    result = p.decide("preset", REQUEST, NOW)
    assert not result["ok"] and "人工核对" in result["error"]
    assert p.ft.calls == ["reload_config"] and AP.load_state(p.overlay_path) == {}


def test_local_overlay_cannot_move_to_live_path():
    s = runtime()
    s.config["fw_agent"] = {"risk_scale": 0.5}
    with pytest.raises(ValueError, match="本地模拟盘"):
        s.bot_start()
    s.config.pop("fw_testnet_only")
    with pytest.raises(ValueError, match="本地模拟盘"):
        s.bot_start()


@pytest.mark.parametrize("change", [{"dry_run": True}, {"dry_run": 0}, {"fw_sim_only": True}])
def test_offline_config_rejects_conflicting_flags(tmp_path, change):
    cfg = json.loads(testnet.config_path(ROOT, "okx").read_text("utf-8"))
    f = tmp_path / "config.json"
    AP.write_json(f, {**cfg, **change})
    checks = {}
    testnet.config_checks(lambda n, ok, detail="": checks.update({n: ok}), f, ROOT)
    assert [ok for name, ok in checks.items() if "fw_testnet_only" in name] == [False]


@pytest.mark.parametrize("change,ok", [
    ({"initial_state": "paused"}, True), ({"fw_testnet_only": False}, False),
    ({"exchange": {"name": "binance"}}, False),
    ({"exchange": {"ccxt_async_config": {"headers": {"x-simulated-trading": "0"}}}}, False),
    ({"exchange": {"ccxt_sync_config": {"urls": {"api": {"rest": "https://wrong.invalid"}}}}}, False),
])
def test_extra_config_checked_after_merge(tmp_path, change, ok):
    extra = tmp_path / "extra.json"
    AP.write_json(extra, change)
    checks = []
    testnet.config_checks(lambda n, passed, detail="": checks.append(passed),
                          testnet.config_path(ROOT, "okx"), ROOT, [str(extra)], "okx")
    assert all(checks) is ok


def test_extra_config_does_not_echo_database_url(tmp_path):
    extra = tmp_path / "extra.json"
    AP.write_json(extra, {"db_url": "postgresql://demo:private-placeholder@localhost/testnet"})
    checks = []
    testnet.config_checks(lambda *args: checks.append(args), testnet.config_path(ROOT, "okx"),
                          ROOT, [str(extra)], "okx")
    assert "private-placeholder" not in str(checks)
