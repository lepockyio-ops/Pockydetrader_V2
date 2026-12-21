"""v2.69–v2.70：第二步的风险分配（allocate）、自动回退（guard）、运营者唤醒（s03-hermes-operator）。

用户决定 2026-12-21（5 项都按建议）：两边按份额分、合计 ≤ 1；计划侧只读分配文件取更严值；回退写锁定标记，第二步全部拒绝、第一步照常；
基准配置放 /etc/s03/agent-baseline.json，没有就清空叠加配置；两个账户分别算回撤，任一边超阈值两边都回退。数值都是测试用的示例值。
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import os
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "monitor"))
sys.path.insert(0, str(ROOT / "user_data" / "strategies"))
sys.path.insert(0, str(ROOT / "tests"))
import agent_bounds as AB  # noqa: E402
import agent_policy as AP  # noqa: E402
from test_v253_agent_policy import FakeFt, FakeJournal, NOW, iso  # noqa: E402
from test_v266_agent_bounds import META, UID, bounds_dict, fresh_guard, loaded, write_bounds  # noqa: E402


def _load(name, rel):
    loader = SourceFileLoader(name, str(ROOT / rel))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


operator = _load("s03_hermes_operator", "deploy/bin/s03-hermes-operator")
alerts = _load("s03_hermes_alerts_v270", "deploy/bin/s03-hermes-alerts")
wake = _load("s03_hermes_wake_v270", "deploy/bin/s03-hermes-wake")
PAIRS = {"mode": "bounds", "risk_scale": 0.75, "pairs": ["BTC/USDT:USDT"]}


# ------------------------------------------------------------------ 边界文件：allocation / rollback
def test_example_has_allocation_and_rollback(tmp_path):
    p = tmp_path / "b.json"
    p.write_bytes((ROOT / "deploy/agent/agent-bounds.example.json").read_bytes())
    p.chmod(0o644)
    b = AB.load_bounds(p, UID)
    assert b["allocation"] == {"default": [0.25, 0.75], "plan": [0.25, 0.5]}
    assert b["rollback"] == {"window_days": 14.0, "max_dd_pct": 8.0, "max_sample_age_min": 90.0}


@pytest.mark.parametrize("over", [
    {"allocation": {"default": [0.6, 0.8], "plan": [0.5, 0.6]}},      # 两边下限合计超过 1
    {"allocation": {"default": [0.5, 1.2], "plan": [0.1, 0.2]}},
    {"allocation": {"default": [0.5, 0.6]}},
    {"rollback": {"window_days": 14, "max_dd_pct": 0, "max_sample_age_min": 90}},
    {"rollback": {"window_days": 14, "max_dd_pct": 8}},
])
def test_bad_allocation_or_rollback(tmp_path, over):
    with pytest.raises(ValueError):
        loaded(tmp_path, **over)


def test_missing_rollback_refuses_step_two(tmp_path):
    d = bounds_dict(tmp_path)
    d.pop("rollback")
    b = AB.load_bounds(write_bounds(tmp_path, d), UID)
    ok, why, _ = AB.plan_tune(b, {"pairs": ["BTC/USDT:USDT"]}, {}, {}, False, NOW)
    assert not ok and "rollback" in why


# ------------------------------------------------------------------ v2.69 allocate
def test_plan_allocate_rules(tmp_path):
    b = loaded(tmp_path)
    cur = {"fw_agent": dict(PAIRS)}
    ok, why, ov, al = AB.plan_allocate(b, {"default": 0.5, "plan": 0.4}, {}, cur, {}, False, NOW)
    assert ok, why
    assert ov["fw_agent"]["risk_scale"] == 0.5 and al["default"] == 0.5 and al["plan"] == 0.4
    ok, _, ov2, _ = AB.plan_allocate(b, {"default": 0.75, "plan": 0.25}, {}, cur, {}, False, NOW)
    assert ok and ov2 == cur                                           # 默认份额没变：不改叠加配置
    for ch, word in (({"default": 0.6, "plan": 0.5}, "合计"), ({"default": 0.2, "plan": 0.3}, "默认"),
                     ({"default": 0.5, "plan": 0.6}, "交易计划"), ({"default": 0.5}, "同时"),
                     ({"default": "x", "plan": 0.3}, "数字")):
        ok, why, _, _ = AB.plan_allocate(b, ch, {}, cur, {}, False, NOW)
        assert not ok and word in why, (ch, why)
    low = {"fw_agent": {**PAIRS, "risk_scale": 0.25}}
    ok, why, _, _ = AB.plan_allocate(b, {"default": 0.6, "plan": 0.3}, {}, low, {"plan": 0.3, "default": 0.25}, False, NOW)
    assert not ok and "调高" in why                                    # 调高受单次调幅限制
    assert not AB.plan_allocate(b, {"default": 0.5, "plan": 0.4}, {}, {}, {}, False, NOW)[0]          # 先 tune 选交易对
    assert "相同" in AB.plan_allocate(b, {"default": 0.75, "plan": 0.25}, {}, cur, {"default": 0.75, "plan": 0.25}, False, NOW)[1]
    no = AB.load_bounds(write_bounds(tmp_path, {k: v for k, v in bounds_dict(tmp_path).items() if k != "allocation"}), UID)
    assert "allocation" in AB.plan_allocate(no, {"default": 0.5, "plan": 0.4}, {}, cur, {}, False, NOW)[1]


def test_tune_respects_plan_share(tmp_path):
    b = loaded(tmp_path)
    cur = {"fw_agent": dict(PAIRS)}
    assert not AB.plan_tune(b, {"risk_scale": 0.75}, {}, {"fw_agent": {**PAIRS, "risk_scale": 0.5}}, False, NOW, 0.4)[0]
    assert AB.plan_tune(b, {"risk_scale": 0.6}, {}, cur, False, NOW, 0.4)[0]


# ------------------------------------------------------------------ 代理服务
class BalFt(FakeFt):
    def __init__(self, *a, equity=1000.0, **kw):
        super().__init__(*a, **kw)
        self.equity = equity

    def get(self, path):
        if path == "balance":
            if self.equity is None:
                raise RuntimeError("down")
            return {"total_bot": self.equity}
        return super().get(path)


class StaleJournal(FakeJournal):
    def fresh(self, now):
        return False


def svc(tmp_path, ft, journal=None, level="2", **over):
    p = write_bounds(tmp_path, bounds_dict(tmp_path, **over))
    fresh_guard(tmp_path)
    (tmp_path / "level").write_text(level, "utf-8")
    return AP.PolicyService(ft, journal or FakeJournal(), presets_path=tmp_path / "nopresets.json",
                            overlay_path=tmp_path / "overlay.json", state_path=tmp_path / "state.json",
                            hold_path=tmp_path / "hold", kill_path=tmp_path / "kill.json", wait_s=9,
                            sleep=lambda s: None, level_path=tmp_path / "level", bounds_path=p,
                            bounds_state_path=tmp_path / "bstate.json", bounds_owner_uid=UID,
                            strategies_dir=tmp_path / "strategies", allocation_path=tmp_path / "alloc.json",
                            lock_path=tmp_path / "lock.json", baseline_path=tmp_path / "baseline.json",
                            plan_kill_path=tmp_path / "plan_kill.json")


def _j(p):
    return json.loads(Path(p).read_text("utf-8"))


def _tuned(tmp_path, ft):
    s = svc(tmp_path, ft, change_limits={"min_interval_h": 24, "max_per_week": 10, "max_risk_step": 0.25,
                                         "safety_clear_min": 30})
    assert s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"], "risk_scale": 0.75}, NOW)["ok"]
    return s


def test_service_allocate(tmp_path):
    ft = BalFt("running")
    s = _tuned(tmp_path, ft)
    later = NOW + dt.timedelta(hours=25)
    fresh_guard(tmp_path, later)
    n = len(ft.calls)
    r = s.operate("allocate", {**META, "default": 0.75, "plan": 0.25}, later)
    assert r["ok"], r
    assert len(ft.calls) == n                                         # 只改计划份额：不重载 freqtrade
    assert _j(tmp_path / "alloc.json")["plan"] == 0.25 and _j(tmp_path / "alloc.json")["decision_id"] == r["decision_id"]
    later2 = later + dt.timedelta(hours=25)
    fresh_guard(tmp_path, later2)
    r = s.operate("allocate", {**META, "default": 0.5, "plan": 0.5}, later2)
    assert r["ok"], r
    assert ft.calls[-2:] == ["reload_config", "start"] and _j(tmp_path / "overlay.json")["fw_agent"]["risk_scale"] == 0.5
    later3 = later2 + dt.timedelta(hours=25)
    fresh_guard(tmp_path, later3)
    r = s.operate("tune", {**META, "risk_scale": 0.75}, later3)       # 0.75 + 计划 0.5 > 1
    assert not r["ok"] and "超过 1" in r["error"]
    assert "不允许" in s.operate("allocate", {**META, "default": 0.5, "plan": 0.5, "pairs": []}, later3)["error"]
    st = s.bounds_status()
    assert st["allocation"]["plan"] == 0.5 and st["locked"] is None


def test_operate_refused_when_guard_stale_or_locked(tmp_path):
    s = svc(tmp_path, BalFt("running"))
    fresh_guard(tmp_path, NOW - dt.timedelta(hours=3))
    assert "自动回退检查" in s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"]}, NOW)["error"]
    fresh_guard(tmp_path)
    (tmp_path / "lock.json").write_text("{}", "utf-8")
    assert "锁定" in s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"]}, NOW)["error"]
    assert s.bounds_status()["locked"] == {}


# ------------------------------------------------------------------ v2.70 guard
def test_guard_skips_when_not_enabled(tmp_path):
    assert svc(tmp_path, BalFt("running"), level="1").guard(NOW)["skipped"]
    assert svc(tmp_path, BalFt("running"), enabled=False).guard(NOW)["skipped"]


def test_guard_samples_and_drawdown_rollback(tmp_path):
    ft = BalFt("running")
    s = _tuned(tmp_path, ft)
    r = s.guard(NOW)
    assert r == {"ok": True, "rolled_back": False, "drawdown_pct": {"default": 0.0}}
    ft.equity = 950.0                                                 # 回撤 5% < 8%
    assert not s.guard(NOW + dt.timedelta(minutes=15))["rolled_back"]
    ft.equity = 900.0                                                 # 回撤 10% > 8%
    r = s.guard(NOW + dt.timedelta(minutes=30))
    assert r["rolled_back"] and "回撤" in r["reasons"][0]
    assert _j(tmp_path / "lock.json")["reasons"] == r["reasons"]
    assert _j(tmp_path / "overlay.json") == {}                        # 没有基准配置：清空叠加配置
    assert ft.calls[-2:] == ["reload_config", "start"]               # 不平仓，恢复原运行状态
    assert any(x["kind"] == "agent_rollback" for x in s.j.records)
    assert s.guard(NOW + dt.timedelta(minutes=45))["skipped"] == "已锁定"
    later = NOW + dt.timedelta(days=2)
    fresh_guard(tmp_path, later)
    assert "锁定" in s.operate("tune", {**META, "pairs": ["ETH/USDT:USDT"]}, later)["error"]


def test_guard_uses_baseline_and_plan_share(tmp_path):
    ft = BalFt("running")
    s = _tuned(tmp_path, ft)
    base = {"strategy": "StratA", "fw_agent": {"preset": "base", "risk_scale": 0.5}, "allocation": {"plan": 0.3}}
    (tmp_path / "baseline.json").write_text(json.dumps(base), "utf-8")
    (tmp_path / "baseline.json").chmod(0o644)
    (tmp_path / "alloc.json").write_text(json.dumps({"default": 0.75, "plan": 0.25}), "utf-8")
    (tmp_path / "plan_kill.json").write_text(json.dumps({"last_equity": 500, "updated": iso(NOW), "killed": True}), "utf-8")
    r = s.guard(NOW)
    assert r["rolled_back"] and "交易计划账户总开关已触发" in r["reasons"]
    assert _j(tmp_path / "overlay.json") == {"strategy": "StratA", "fw_agent": {"preset": "base", "risk_scale": 0.5}}
    assert _j(tmp_path / "alloc.json")["plan"] == 0.3 and _j(tmp_path / "alloc.json")["rollback"] is True


@pytest.mark.parametrize("setup,word", [
    (lambda tp, s, ft: (tp / "kill.json").write_text(json.dumps({"killed": True}), "utf-8"), "总开关"),
    (lambda tp, s, ft: setattr(s, "j", StaleJournal()), "监控"),
    (lambda tp, s, ft: s.j.records.append({"ts": iso(NOW + dt.timedelta(seconds=30)), "kind": "alert", "rule": "stop_missing", "coin": "BTC"}), "止损缺失"),
    (lambda tp, s, ft: (tp / "overlay.json").write_text(json.dumps({"fw_agent": {"risk_scale": 1.0}}), "utf-8"), "不一致"),
    (lambda tp, s, ft: setattr(ft, "equity", None), "权益"),
    (lambda tp, s, ft: (tp / "plan_kill.json").write_text(
        json.dumps({"last_equity": 500, "updated": iso(NOW - dt.timedelta(hours=3))}), "utf-8"), "过期"),
])
def test_guard_triggers(tmp_path, setup, word):
    ft = BalFt("running")
    s = _tuned(tmp_path, ft)
    (tmp_path / "alloc.json").write_text(json.dumps({"default": 0.75, "plan": 0.25}), "utf-8")
    (tmp_path / "plan_kill.json").write_text(json.dumps({"last_equity": 500, "updated": iso(NOW)}), "utf-8")
    setup(tmp_path, s, ft)
    r = s.guard(NOW + dt.timedelta(minutes=1))
    assert r["rolled_back"] and any(word in x for x in r["reasons"]), r
    assert (tmp_path / "lock.json").exists()


def test_guard_without_allocation_ignores_plan_account(tmp_path):
    d = {k: v for k, v in bounds_dict(tmp_path).items() if k != "allocation"}
    ft = BalFt("running")
    s = svc(tmp_path, ft)
    write_bounds(tmp_path, d)
    assert s.guard(NOW) == {"ok": True, "rolled_back": False, "drawdown_pct": {"default": 0.0}}


def test_baseline_validation(tmp_path):
    p = tmp_path / "base.json"
    assert AB.load_baseline(p, UID) == ({}, None)
    for bad in ({"dry_run": False}, {"allocation": {"plan": 2}}, {"fw_agent": {"risk_scale": 1.5}}):
        p.write_text(json.dumps(bad), "utf-8")
        p.chmod(0o644)
        with pytest.raises(ValueError):
            AB.load_baseline(p, UID)
    p.chmod(0o666)
    with pytest.raises(ValueError):
        AB.load_baseline(p, UID)


# ------------------------------------------------------------------ AgentPlan 读分配文件
def test_agent_plan_reads_allocation(tmp_path, monkeypatch):
    import AgentPlan as AGP
    s = AGP.AgentPlan.__new__(AGP.AgentPlan)
    monkeypatch.setattr(AGP, "ALLOCATION", str(tmp_path / "alloc.json"))
    assert s._agent_risk_scale() == 1.0
    (tmp_path / "alloc.json").write_text(json.dumps({"default": 0.5, "plan": 0.4}), "utf-8")
    assert s._agent_risk_scale() == 0.4
    for bad in ({"plan": 0}, {"plan": 1.5}, {"plan": True}, [1]):
        (tmp_path / "alloc.json").write_text(json.dumps(bad), "utf-8")
        with pytest.raises(ValueError):
            s._agent_risk_scale()


# ------------------------------------------------------------------ 代理接口与命令行
def test_gate_routes_allocate_and_guard():
    from gate import make_handler

    class P:
        def operate(self, action, body):
            return {"ok": action == "allocate", "body": body}

        def guard(self):
            return {"ok": True, "rolled_back": False}

    H = make_handler(lambda: {}, lambda r: None, "t" * 30, policy=P())

    def call(path, body=None):
        h = H.__new__(H)
        data = json.dumps(body or {}).encode()
        h.rfile, h.wfile = io.BytesIO(data), io.BytesIO()
        h.headers = {"Authorization": "Bearer " + "t" * 30, "Content-Length": str(len(data))}
        h.path, h.requestline, h.request_version, h.command = path, "", "HTTP/1.1", "POST"
        out = {}
        h.send_response = lambda code, *a: out.setdefault("code", code)
        h.send_header = lambda *a: None
        h.end_headers = lambda: None
        h.do_POST()
        return out["code"], json.loads(h.wfile.getvalue() or b"{}")

    assert call("/allocate", {"default": 0.5, "plan": 0.4})[0] == 200
    assert call("/guard", {"reason": "guard"}) == (200, {"ok": True, "rolled_back": False})


@pytest.fixture()
def cli(monkeypatch):
    monkeypatch.setenv("S03FT_DRY_RUN", "1")
    import importlib

    import s03ft.cli as c

    importlib.reload(c)
    return c


def test_cli_allocate_and_guard(cli, capsys):
    m = ["--wake-id", "w", "--evidence", "e", "--confidence", "0.5"]
    assert cli.main(["gate", "allocate", "--default-share", "0.5", "--plan-share", "0.4", *m, "回撤上升"]) == 0
    o = json.loads(capsys.readouterr().out)
    assert o["default"] == 0.5 and o["plan"] == 0.4 and o["action"] == "allocate"
    assert cli.main(["gate", "allocate", "--default-share", "0.5", *m, "理由"]) == 1
    capsys.readouterr()
    assert cli.main(["gate", "tune", "--plan-share", "0.4", *m, "理由"]) == 1
    capsys.readouterr()
    assert cli.main(["gate", "guard"]) == 0
    assert json.loads(capsys.readouterr().out)["action"] == "guard"


# ------------------------------------------------------------------ 运营者唤醒
GOOD = {"wake_id": "op20261221000000", "action": "tune", "change": {"pairs": ["BTC/USDT:USDT"], "risk_scale": 0.5,
                                                                   "params": {"fw_trade_direction": 1}},
        "reason": "回撤上升", "evidence": "近两周回撤 3%", "confidence": 0.6}


def test_operator_validation_and_commands():
    w = GOOD["wake_id"]
    assert operator.valid(GOOD, w)
    cmd = operator.command(GOOD)
    assert cmd[:2] == ["gate", "tune"] and "--pairs" in cmd and "fw_trade_direction=1" in cmd and cmd[-1] == "回撤上升"
    assert operator.command({**GOOD, "action": "allocate", "change": {"default": 0.5, "plan": 0.4}})[:6] == [
        "gate", "allocate", "--default-share", "0.5", "--plan-share", "0.4"]
    assert operator.command({**GOOD, "action": "maintain", "change": {}})[:2] == ["gate", "maintain"]
    assert operator.command({**GOOD, "action": "strategy", "change": {"name": "StratB"}})[-2:] == ["StratB", "回撤上升"]
    bad = [
        {**GOOD, "wake_id": "x"},
        {**GOOD, "extra": 1},
        {**GOOD, "action": "forceenter"},
        {**GOOD, "change": {"leverage": 5}},
        {**GOOD, "change": {"pairs": ["BTC/USDT:USDT; rm -rf /"]}},
        {**GOOD, "change": {"risk_scale": 1.5}},
        {**GOOD, "action": "strategy", "change": {"name": "../x"}},
        {**GOOD, "action": "allocate", "change": {"default": 0.5}},
        {**GOOD, "action": "tune", "change": {}},
        {**GOOD, "reason": "a\nb"},
        {**GOOD, "confidence": 2},
    ]
    for b in bad:
        assert not operator.valid(b, w), b


class FakeRun:
    def __init__(self, bounds, out):
        self.bounds, self.out, self.calls = bounds, out, []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if cmd[0] == operator.WAKE:
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.out))
        args = cmd[1:]
        if args[:2] == ["gate", "bounds"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(self.bounds))
        if args[:2] == ["gate", "wake"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "wake_id": args[3]}))
        if args[:1] == ["metrics"]:
            return SimpleNamespace(returncode=0, stdout="{}")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "decision_id": "d"}))


def test_operator_main(tmp_path):
    now = lambda: dt.datetime(2026, 12, 21, 0, 0, tzinfo=dt.timezone.utc)   # noqa: E731
    env = {"S03_OPERATOR_DECISIONS": str(tmp_path / "d.jsonl")}
    ok_bounds = {"ok": True, "agent_level": 2, "bounds": {"enabled": True}, "locked": None, "blocked_reason": ""}
    fr = FakeRun(ok_bounds, GOOD)
    assert operator.main(["weekly"], run=fr, env=env, now=now) == 0
    sent = [c for c, _ in fr.calls if c[1:3] == ["gate", "tune"]]
    assert len(sent) == 1
    body = json.loads(next(kw["input"] for c, kw in fr.calls if c[0] == operator.WAKE))
    assert body["mode"] == "weekly" and body["bounds"] == ok_bounds
    for b in ({**ok_bounds, "locked": {"at": "x"}}, {**ok_bounds, "agent_level": 1}, {**ok_bounds, "blocked_reason": "hold"},
              {"ok": False}):
        fr = FakeRun(b, GOOD)
        assert operator.main(["weekly"], run=fr, env=env, now=now) == 0
        assert not any(c[0] == operator.WAKE for c, _ in fr.calls)        # 不唤醒
    fr = FakeRun(ok_bounds, {**GOOD, "action": "forceexit"})
    assert operator.main(["weekly"], run=fr, env=env, now=now) == 1
    assert not any(c[1:3] == ["gate", "tune"] for c, _ in fr.calls)
    (tmp_path / "a.md").write_text('{"severity": "critical"}', "utf-8")
    fr = FakeRun(ok_bounds, GOOD)
    assert operator.main(["alert", str(tmp_path / "a.md")], run=fr, env=env, now=now) == 0
    assert "critical" in json.loads(next(kw["input"] for c, kw in fr.calls if c[0] == operator.WAKE))["alert"]
    rows = [json.loads(x) for x in (tmp_path / "d.jsonl").read_text("utf-8").splitlines()]
    assert {"skipped", "operator", "operator_invalid", "gate_tune"} <= {r["event"] for r in rows}


def test_wake_accepts_operator_stdin(tmp_path):
    (tmp_path / "roles").mkdir()
    (tmp_path / "roles" / "s03-operator.md").write_text("运营者说明", "utf-8")
    env = {"S03_HERMES_WORKDIR": str(tmp_path), "S03_HERMES_BIN": "/bin/hermes"}
    out = {"wake_id": "op1", "action": "maintain"}
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        return SimpleNamespace(returncode=0, stdout=json.dumps(out), stderr="")

    body = {"mode": "weekly", "wake_id": "op1"}
    assert wake.main(["s03-operator", "weekly"], env=env, run=run, stdin=io.StringIO(json.dumps(body))) == 0
    cmd, kw = calls[-1]
    assert "delegation" in cmd and "运营者说明" in kw["input"]
    assert wake.main(["s03-operator", "analyze"], env=env, run=run, stdin=io.StringIO(json.dumps(body))) == 2
    assert wake.main(["s03-operator", "alert"], env=env, run=run, stdin=io.StringIO(json.dumps(body))) == 2   # 模式不一致


def test_alerts_route_critical_to_operator(tmp_path):
    spool = tmp_path / "spool"
    spool.mkdir()
    (spool / "001-a.md").write_text('{"alert": {"severity": "critical", "rule": "stop_missing"}}'.replace('{"severity"', '{\n "severity"'), "utf-8")
    (spool / "002-b.md").write_text('"severity": "warning"', "utf-8")
    (tmp_path / "bounds.json").write_text(json.dumps({"enabled": True}), "utf-8")
    (tmp_path / "level").write_text("2", "utf-8")
    env = {"S03_AGENT_SPOOL": str(spool), "S03_AGENT_SPOOL_STATE": str(tmp_path / "last"),
           "S03_AGENT_BOUNDS": str(tmp_path / "bounds.json"), "S03_AGENT_LEVEL": str(tmp_path / "level"),
           "S03_AGENT_STEP2_LOCK": str(tmp_path / "lock.json"), "S03_AGENT_PRESETS": str(tmp_path / "none.json")}
    calls = []
    alerts.main(env, run=lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0))
    ops = [c for c in calls if c[0] == alerts.OPERATOR]
    assert len(ops) == 1 and ops[0][2].endswith("001-a.md")
    (tmp_path / "lock.json").write_text("{}", "utf-8")                 # 锁定后不再交给运营者
    assert not alerts.operator_enabled(env)
