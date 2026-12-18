"""v2.54 验收。只用临时文件、内存日志和假 RPC，绝不运行交易服务。"""
import datetime as dt
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_v253_agent_policy import AP, NOW, FakeFt, FakeJournal, _load, _records, presets, svc

REQUEST = {"name": "base", "risk_scale": 0.5, "reason": "测试", "wake_id": "daily1",
           "evidence": "BTC 1d 已收盘", "confidence": 0.6}


def service(tmp_path, rule="stop_missing", trades=()):
    return svc(tmp_path, FakeFt("paused", trades), FakeJournal(_records(60, 45, rule=rule)))


@pytest.mark.parametrize("level", [None, "", "0", "1.5", "2", "3", "-1", "true", "01"])
def test_default_deny_and_observe(tmp_path, level):
    s = service(tmp_path)
    p = Path(s.level_path)
    p.unlink() if level is None else p.write_text(level, "utf-8")
    assert s.status()["agent_level"] == 0
    for op in ("resume", "preset"):
        assert not s.decide(op, REQUEST, NOW)["ok"]
    assert s.decide("maintain", REQUEST, NOW)["ok"]
    assert not s.ft.calls and not Path(s.overlay_path).exists()


@pytest.mark.parametrize("mode", [False, None, 1, "true", "missing"])
def test_live_or_unknown_cannot_mutate(tmp_path, mode):
    s = service(tmp_path)
    get = s.ft.get
    s.ft.get = lambda path: get(path) if path != "show_config" else (
        {"state": "paused"} if mode == "missing" else {"state": "paused", "dry_run": mode})
    for op in ("resume", "preset"):
        assert not s.decide(op, REQUEST, NOW)["ok"]
    assert not s.ft.calls


@pytest.mark.parametrize("rule", AP.RESUME_RULES)
@pytest.mark.parametrize("orders", [
    [],
    [{"is_open": True, "ft_order_side": "stoploss"}, {"is_open": True, "ft_order_side": "buy", "filled": 1}],
    [{"is_open": "false", "ft_order_side": "stoploss"}],
])
def test_cross_faults_block_both_causes(tmp_path, rule, orders):
    s = service(tmp_path, rule, [{"pair": "BTC", "is_open": True, "orders": orders, "amount": 1}])
    assert not s.decide("resume", REQUEST, NOW)["ok"]
    assert s.ft.calls == []


@pytest.mark.parametrize("kind", ["gate_pause", "auto_pause_error", "agent_resume_intent", "alert"])
def test_manual_pause_or_other_recent_critical(tmp_path, kind):
    s = service(tmp_path)
    s.j.write(kind, severity="critical", rule="other")
    assert not s.decide("resume", REQUEST, NOW)["ok"]
    assert not s.ft.calls


def test_resume_needs_explicit_permission_and_provenance(tmp_path):
    s = service(tmp_path)
    presets(tmp_path, enabled=True)
    assert not s.decide("resume", REQUEST, NOW)["ok"]
    presets(tmp_path, enabled=True, allow_resume=True)
    s.j.records[0].pop("was_running")
    assert not s.decide("resume", REQUEST, NOW)["ok"]
    assert not s.ft.calls


@pytest.mark.parametrize("file", ["kill_path", "state_path", "overlay_path", "presets_path"])
def test_corrupt_files_block_switch(tmp_path, file):
    s = service(tmp_path)
    Path(getattr(s, file)).write_text("{", "utf-8")
    assert not s.decide("preset", REQUEST, NOW)["ok"]
    assert not s.ft.calls


@pytest.mark.parametrize("key", ["enabled", "allow_resume"])
def test_string_false_cannot_enable(tmp_path, key):
    p = presets(tmp_path)
    data = json.loads(p.read_text("utf-8"))
    data[key] = "false"
    p.write_text(json.dumps(data), "utf-8")
    with pytest.raises(ValueError):
        AP.load_presets(p)


@pytest.mark.parametrize("fault", ["hold", "kill", "level", "alert", "partial", "permit"])
def test_reload_never_bypasses_new_blocker(tmp_path, fault):
    s = svc(tmp_path, FakeFt())
    def change(seconds):
        if fault == "hold":
            Path(s.hold_path).touch()
        elif fault == "kill":
            AP.write_json(s.kill_path, {"killed": True})
        elif fault == "level":
            Path(s.level_path).write_text("0", "utf-8")
        elif fault == "alert":
            s.j.write("gate_pause")
        elif fault == "permit":
            presets(tmp_path, enabled=True, allow_resume=False)
        else:
            s.ft.trades = [{"is_open": True, "amount": 0, "orders": [
                {"ft_order_side": "buy", "filled": 1, "is_open": True}]}]
    s.sleep = change
    assert not s.decide("preset", REQUEST, NOW)["ok"]
    assert s.ft.calls == ["reload_config"] and s.ft.state == "paused"


def test_risk_cannot_go_up_after_cooldown(tmp_path):
    s = service(tmp_path)
    assert s.decide("preset", REQUEST, NOW)["ok"]
    assert not s.decide("preset", dict(REQUEST, risk_scale=1), NOW + dt.timedelta(days=2))["ok"]
    assert s.ft.calls == ["reload_config"]


def test_concurrent_requests_consume_pause_once(tmp_path):
    s = service(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: s.decide("resume", REQUEST, NOW), range(2)))
    assert sum(r["ok"] for r in results) == 1
    assert s.ft.calls == ["start"]


def test_audit_and_keep(tmp_path):
    s = service(tmp_path)
    assert s.decide("wake", REQUEST)["wake_id"] == "daily1"
    result = s.decide("maintain", dict(REQUEST, unrelated="private"))
    wake, choice, outcome = s.j.records[-3:]
    assert wake["kind"] == "agent_wake" and choice["action"] == "maintain"
    assert choice["decision_id"] == outcome["decision_id"] == result["decision_id"]
    assert wake["wake_id"] == choice["wake_id"] == outcome["wake_id"]
    assert choice["evidence"] == REQUEST["evidence"] and choice["confidence"] == 0.6
    assert "unrelated" not in choice and not s.ft.calls
    for value in (True, -1, 1.1, float("nan")):
        assert not s.decide("maintain", dict(REQUEST, confidence=value))["ok"]


def test_broken_journal_never_acts(tmp_path):
    s = service(tmp_path)
    def fail(*args, **kwargs):
        raise OSError("disk full")
    s.j.write = fail
    assert not s.decide("resume", REQUEST, NOW)["ok"]
    assert not s.ft.calls


def test_wake_is_logged_before_hermes(tmp_path):
    m = _load("s03-hermes-wake")
    calls = []
    def run(cmd, **kw):
        calls.append((cmd, kw))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"wake_id": cmd[4]}))
    assert m.main(["s03-trader", "daily"], env={"S03_HERMES_BIN": str(tmp_path / "fake")}, run=run) == 0
    assert calls[0][0][1:4] == ["gate", "wake", "--wake-id"]
    assert calls[0][0][4] in calls[1][1]["input"]


def test_cli_maintain(monkeypatch, capsys):
    from s03ft import cli
    monkeypatch.setenv("S03FT_DRY_RUN", "1")
    args = cli.build_parser().parse_args(["gate", "maintain", "--wake-id", "daily1",
                                         "--evidence", "BTC 1d", "--confidence", "0.6", "维持"])
    args.fn(args)
    logged = json.loads(capsys.readouterr().out)
    assert logged["wake_id"] == "daily1" and logged["confidence"] == 0.6


def test_health_snapshot_and_stale_gate(tmp_path):
    from binance_monitor import AlertConfig, Journal
    j = Journal(str(tmp_path / "events.jsonl"))
    assert not j.fresh(100)
    for updates, ok in (([100, None], True), ([100, 50], True), ([100], False), ([], True)):
        j.update_health(100, updates, ok, AlertConfig())
        assert not j.fresh(100)
    j.update_health(100, [100, 90], True, AlertConfig(feed_stale_s=30))
    assert j.fresh(119) and not j.fresh(120) and not j.fresh(99)
    s = service(tmp_path)
    s.j.fresh = lambda now: False
    for action in ("resume", "preset"):
        assert not s.decide(action, REQUEST, NOW)["ok"]
    assert not s.ft.calls


def test_pause_origin_requires_positive_running_observation(tmp_path):
    from binance_monitor import AutoPauseConfig, BinanceMonitor, MonitorConfig
    from test_v246_audit import FakeFt as MonitorFt, alert
    m = BinanceMonitor(MonitorConfig(journal_path=str(tmp_path / "log.jsonl"),
                                    auto_pause=AutoPauseConfig(enabled=True)))
    m.ft = MonitorFt()
    m.auto_pause(alert("stop_missing"))
    assert m.journal.read()[-1]["was_running"] is False
    m._observed_running = True
    m.auto_pause(alert("entry_partial_stuck"))
    assert m.journal.read()[-1]["was_running"] is True and not m._observed_running


@pytest.mark.parametrize("missing", ["wake_id", "reason", "evidence", "confidence"])
def test_decision_requires_trace(tmp_path, missing):
    s = service(tmp_path)
    body = dict(REQUEST)
    del body[missing]
    assert not s.decide("preset", body)["ok"]
    assert not s.ft.calls


def test_no_implicit_restart_without_permission(tmp_path):
    s = svc(tmp_path, FakeFt("running"))
    presets(tmp_path, enabled=True, allow_resume=False)
    assert not s.status()["can_apply"]
    assert not s.decide("preset", REQUEST)["ok"]
    assert not Path(s.overlay_path).exists() and not s.ft.calls
