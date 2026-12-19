"""v2.53：agent 代你交易·第一阶段（用户决定 2026-12-18，5 条规则“都按建议”）。

方案清单 → 白名单代理校验 → 叠加配置 → freqtrade 重载并恢复原状态；风险只能调低；间隔 24 小时；空仓才能换策略；
只恢复关键告警自动暂停（原因消失 ≥ 30 分钟，不是总开关、不是重启后的初始暂停、没有“别动”标记）。数值都是示例值。
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "monitor"))
sys.path.insert(0, str(ROOT / "user_data" / "strategies"))
sys.path.insert(0, str(ROOT / "tests"))
import agent_policy as AP  # noqa: E402

NOW = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc)
EXAMPLE = ROOT / "deploy" / "agent" / "agent-presets.example.json"


def presets(tmp_path, enabled=True, **over):
    d = json.loads(EXAMPLE.read_text("utf-8"))
    d["enabled"] = enabled
    d["presets"]["ml05"] = {"overlay": {"strategy": "MartinLukML05"}, "verified": False, "note": "换策略"}
    d.update(over)
    p = tmp_path / "presets.json"
    p.write_text(json.dumps(d), "utf-8")
    return p


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------------ 方案清单
def test_example_presets_valid_and_disabled_by_default():
    cfg = AP.load_presets(EXAMPLE)
    assert cfg["enabled"] is False and cfg["limits"] == {"min_interval_h": 24.0, "risk_scale_min": 0.25, "resume_clear_min": 30.0}
    assert set(cfg["presets"]) == {"base", "short-only-downtrend", "flat-in-range"}
    assert all(not v["verified"] for v in cfg["presets"].values())
    assert AP.load_presets("/nonexistent/x.json")["enabled"] is False


@pytest.mark.parametrize("bad", [
    {"presets": {"x": {"overlay": {"fw_limits": {"risk_per_trade": 0.1}}}}},        # 风险上限不能写
    {"presets": {"x": {"overlay": {"dry_run": False}}}},
    {"presets": {"x": {"overlay": {"fw_kill_switch": {"enabled": False}}}}},
    {"presets": {"x": {"overlay": {"pair_whitelist": []}}}},
    {"presets": {"bad name": {"overlay": {}}}},
    {"limits": {"risk_scale_min": 1.5}},
    {"limits": {"foo": 1}},
    {"extra": 1},
])
def test_presets_reject_forbidden_keys(tmp_path, bad):
    d = {"enabled": True, "presets": {}, **bad}
    p = tmp_path / "p.json"
    p.write_text(json.dumps(d), "utf-8")
    with pytest.raises(ValueError):
        AP.load_presets(p)


# ------------------------------------------------------------------ 切换规则
def test_plan_apply_rules(tmp_path):
    cfg = AP.load_presets(presets(tmp_path))
    ok, why, ov = AP.plan_apply(cfg, "short-only-downtrend", 0.5, {}, {}, 3, False, NOW)
    assert ok and "未经验证" in why
    assert ov["fw_trade_direction"] == "short" and ov["fw_agent"] == {
        "preset": "short-only-downtrend", "risk_scale": 0.5, "verified": False, "applied_at": "2026-12-18T12:00:00+00:00"}
    assert not AP.plan_apply(cfg, "short-only-downtrend", 1.2, {}, {}, 0, False, NOW)[0]       # 只能调低
    assert not AP.plan_apply(cfg, "short-only-downtrend", 0.2, {}, {}, 0, False, NOW)[0]       # 低于下限
    assert not AP.plan_apply(cfg, "nope", 1, {}, {}, 0, False, NOW)[0]
    assert not AP.plan_apply(cfg, "base", 1, {}, {}, 0, True, NOW)[0]                          # 别动标记
    st = {"last_apply_at": (NOW - dt.timedelta(hours=23)).isoformat()}
    ok, why, _ = AP.plan_apply(cfg, "base", 1, st, {}, 0, False, NOW)
    assert not ok and "24" in why
    st = {"last_apply_at": (NOW - dt.timedelta(hours=24, minutes=1)).isoformat()}
    assert AP.plan_apply(cfg, "base", 1, st, {}, 0, False, NOW)[0]
    ok, why, _ = AP.plan_apply(cfg, "ml05", 1, {}, {}, 1, False, NOW)                          # 有持仓不能换策略
    assert not ok and "空仓" in why
    assert AP.plan_apply(cfg, "ml05", 1, {}, {}, 0, False, NOW)[0]
    assert AP.plan_apply(cfg, "ml05", 1, {}, {"strategy": "MartinLukML05"}, 2, False, NOW)[0]  # 策略没变：有持仓也行
    off = AP.load_presets(presets(tmp_path, enabled=False))
    assert not AP.plan_apply(off, "base", 1, {}, {}, 0, False, NOW)[0]


# ------------------------------------------------------------------ 恢复规则
def _records(ap_min_ago=60, alert_min_ago=None, rule="stop_missing"):
    r = [{"ts": iso(NOW - dt.timedelta(minutes=ap_min_ago)), "kind": "auto_pause", "was_running": True, "rule": rule, "coin": "KORU"}]
    if alert_min_ago is not None:
        r.append({"ts": iso(NOW - dt.timedelta(minutes=alert_min_ago)), "kind": "alert", "rule": rule, "coin": "KORU"})
    return r


def test_plan_resume_rules(tmp_path):
    cfg = AP.load_presets(presets(tmp_path))
    start = (NOW - dt.timedelta(hours=5)).timestamp()
    ok_trades = [{"pair": "KORU", "is_open": True, "exchange_stop": True}]
    ok, why = AP.plan_resume(cfg, _records(60, 40), "paused", start, ok_trades, False, False, {}, NOW)
    assert ok, why
    assert not AP.plan_resume(cfg, _records(60, 20), "paused", start, ok_trades, False, False, {}, NOW)[0]   # 告警 20 分钟前还在
    assert not AP.plan_resume(cfg, _records(20), "paused", start, ok_trades, False, False, {}, NOW)[0]       # 暂停才 20 分钟
    assert not AP.plan_resume(cfg, _records(), "running", start, ok_trades, False, False, {}, NOW)[0]
    assert not AP.plan_resume(cfg, _records(), "paused", start, ok_trades, True, False, {}, NOW)[0]          # 别动标记
    assert "总开关" in AP.plan_resume(cfg, _records(), "paused", start, ok_trades, False, True, {}, NOW)[1]
    assert not AP.plan_resume(cfg, [], "paused", start, ok_trades, False, False, {}, NOW)[0]                 # 不是自动暂停
    late_start = (NOW - dt.timedelta(minutes=10)).timestamp()                                               # 重启过 = 初始暂停
    assert "重启" in AP.plan_resume(cfg, _records(), "paused", late_start, ok_trades, False, False, {}, NOW)[1]
    st = {"last_resume_at": (NOW - dt.timedelta(minutes=30)).isoformat()}                                   # 已经恢复过一次
    assert not AP.plan_resume(cfg, _records(), "paused", start, ok_trades, False, False, st, NOW)[0]
    miss = [{"pair": "KORU", "is_open": True, "exchange_stop": False}]
    assert "止损" in AP.plan_resume(cfg, _records(), "paused", start, miss, False, False, {}, NOW)[1]
    stuck = [{"pair": "X", "is_open": True, "exchange_stop": True, "partial_stuck": True}]
    assert not AP.plan_resume(cfg, _records(rule="entry_partial_stuck"), "paused", start, stuck, False, False, {}, NOW)[0]
    other = [{"ts": iso(NOW - dt.timedelta(minutes=60)), "kind": "auto_pause", "rule": "shock_1m"}]
    assert not AP.plan_resume(cfg, other, "paused", start, ok_trades, False, False, {}, NOW)[0]


# ------------------------------------------------------------------ 服务（假 freqtrade）
class FakeFt:
    def __init__(self, state="running", trades=(), startup=None, fail_after_reload=False):
        self.state, self.trades, self.calls = state, list(trades), []
        self.startup = startup if startup is not None else (NOW - dt.timedelta(hours=5)).timestamp()
        self.initial, self.fail = "paused", fail_after_reload

    def get(self, path):
        if path == "show_config":
            if self.state == "dead":
                raise RuntimeError("down")
            return {"state": self.state, "dry_run": True, "runmode": "dry_run"}
        if path == "status":
            return self.trades
        if path == "health":
            return {"bot_startup_ts": self.startup}
        raise KeyError(path)

    def post(self, path):
        self.calls.append(path)
        if path == "reload_config":
            self.state = "dead" if self.fail else self.initial      # freqtrade 重载后按 initial_state 起来
            if self.fail:
                self.fail = False
        elif path == "start":
            self.state = "running"
        elif path == "stopentry":
            self.state = "paused"
        return {}


class FakeJournal:
    def __init__(self, records=()):
        self.records = list(records)

    def fresh(self, now):
        return True

    def write(self, kind, **kw):
        self.records.append({"ts": iso(NOW), "kind": kind, **kw})

    def read(self):
        return list(self.records)


META = {"wake_id": "test", "evidence": "模拟状态", "confidence": 0.5}


def svc(tmp_path, ft, journal=None, enabled=True, hold=False):
    p = presets(tmp_path, enabled=enabled, allow_resume=True)
    (tmp_path / "level").write_text("1", "utf-8")
    if hold:
        (tmp_path / "hold").write_text("", "utf-8")
    return AP.PolicyService(ft, journal or FakeJournal(), presets_path=p, overlay_path=tmp_path / "overlay.json",
                            state_path=tmp_path / "state.json", hold_path=tmp_path / "hold", kill_path=tmp_path / "kill.json",
                            wait_s=9, sleep=lambda s: None, level_path=tmp_path / "level")


def test_apply_writes_overlay_and_restores_running(tmp_path):
    ft = FakeFt("running")
    s = svc(tmp_path, ft)
    r = s.decide("preset", {**META, "name": "short-only-downtrend", "risk_scale": 0.5, "reason": "BTC 转为下跌"}, NOW)
    assert r["ok"], r
    ov = json.loads((tmp_path / "overlay.json").read_text("utf-8"))
    assert ov["fw_agent"]["preset"] == "short-only-downtrend" and ov["fw_agent"]["risk_scale"] == 0.5
    assert ft.calls == ["reload_config", "start"] and ft.state == "running"      # 重载后按原状态继续运行
    assert s.j.records[-2]["kind"] == "agent_preset" and s.j.records[-2]["reason"] == "BTC 转为下跌"
    r2 = s.decide("preset", {**META, "name": "base", "risk_scale": 1.0, "reason": "再切一次"}, NOW + dt.timedelta(hours=1))
    assert not r2["ok"] and "24" in r2["error"]                                   # 间隔不够


def test_apply_keeps_pause_and_rolls_back_on_failure(tmp_path):
    ft = FakeFt("paused")
    ft.initial = "running"                                                       # 服务器 initial_state 是 running 时也不能借切换解除暂停
    s = svc(tmp_path, ft)
    assert s.decide("preset", {**META, "name": "flat-in-range", "risk_scale": 1.0, "reason": "震荡"}, NOW)["ok"]
    assert ft.calls[-1] == "stopentry" and ft.state == "paused"
    ft2 = FakeFt("running", fail_after_reload=True)
    (tmp_path / "state.json").unlink()
    (tmp_path / "overlay.json").write_text(json.dumps({"fw_agent": {"preset": "base"}}), "utf-8")
    s2 = svc(tmp_path, ft2)
    r = s2.decide("preset", {**META, "name": "short-only-downtrend", "risk_scale": 1.0, "reason": "试试"}, NOW)
    assert not r["ok"] and "退回" in r["error"]
    assert json.loads((tmp_path / "overlay.json").read_text("utf-8")) == {"fw_agent": {"preset": "base"}}
    assert any(x["kind"] == "agent_preset_rollback" for x in s2.j.records)


def test_resume_service_and_status(tmp_path):
    trades = [{"pair": "KORU/USDT:USDT", "is_open": True, "amount": 1.0,
               "orders": [{"ft_order_side": "stoploss", "is_open": True}]}]
    ft = FakeFt("paused", trades)
    j = FakeJournal(_records(60, 45))
    s = svc(tmp_path, ft, j)
    st = s.status()
    assert st["ok"] and st["enabled"] and st["auto_pause_pending"] and st["last_auto_pause"]["rule"] == "stop_missing"
    r = s.decide("resume", {**META, "reason": "止损单已补上"}, NOW)
    assert r["ok"], r
    assert ft.calls == ["start"] and json.loads((tmp_path / "state.json").read_text("utf-8"))["last_resume_at"]
    ft.state = "paused"
    assert not s.decide("resume", {**META, "reason": "再来"}, NOW)["ok"]                                      # 同一次自动暂停只能恢复一次
    (tmp_path / "kill.json").write_text(json.dumps({"killed": True}), "utf-8")
    assert "总开关" in svc(tmp_path, FakeFt("paused", trades), FakeJournal(_records(60, 45))).decide("resume", {**META, "reason": "x"}, NOW)["error"]


def test_trade_views():
    v = AP.trade_views([
        {"pair": "A", "is_open": True, "amount": 1, "orders": [{"ft_order_side": "stoploss", "is_open": True}]},
        {"pair": "B", "is_open": True, "amount": 1, "orders": []},
        {"pair": "C", "is_open": True, "amount": 0, "is_short": True,
         "orders": [{"ft_order_side": "sell", "is_open": True, "filled": 0.5}]},
        {"pair": "D", "is_open": False}])
    assert [(x["pair"], x["exchange_stop"], x["partial_stuck"]) for x in v] == [("A", True, False), ("B", False, False), ("C", True, True)]


# ------------------------------------------------------------------ 代理接口
def test_gate_routes(tmp_path):
    import io

    from gate import make_handler

    class P:
        def status(self):
            return {"ok": True, "enabled": True}

        def decide(self, action, body):
            if action == "resume":
                return {"ok": False, "error": "不行"}
            return {"ok": action == "maintain" or body.get("name") == "base"}

    H = make_handler(lambda: {"s": 1}, lambda r: None, "t" * 30, policy=P())

    def call(method, path, body=None, token="t" * 30):
        h = H.__new__(H)
        data = json.dumps(body or {}).encode()
        h.rfile, h.wfile = io.BytesIO(data), io.BytesIO()
        h.headers = {"Authorization": f"Bearer {token}", "Content-Length": str(len(data))}
        h.path, h.requestline, h.request_version, h.command = path, "", "HTTP/1.1", method
        out = {}
        h.send_response = lambda code, *a: out.setdefault("code", code)
        h.send_header = lambda *a: None
        h.end_headers = lambda: None
        getattr(h, f"do_{method}")()
        return out["code"], json.loads(h.wfile.getvalue() or b"{}")

    assert call("GET", "/policy") == (200, {"ok": True, "enabled": True})
    assert call("POST", "/preset", {"name": "base", "risk_scale": 0.5, "reason": "r"})[0] == 200
    assert call("POST", "/preset", {"name": "x", "reason": "r"})[0] == 409
    assert call("POST", "/preset", {"name": "base"})[0] == 400                     # 必须写理由
    assert call("POST", "/resume", {"reason": "r"}) == (409, {"ok": False, "error": "不行"})
    assert call("POST", "/maintain", {"reason": "维持"})[0] == 200
    assert call("POST", "/resume", {"reason": "x"}, token="invalid")[0] == 401
    assert call("GET", "/policy", token="x" * 30)[0] == 401
    H0 = make_handler(lambda: {}, lambda r: None, "t" * 30)                        # 没有 policy：接口不存在
    h = H0.__new__(H0)
    h.rfile, h.wfile = io.BytesIO(b"{}"), io.BytesIO()
    h.headers = {"Authorization": "Bearer " + "t" * 30, "Content-Length": "2"}
    h.path, h.request_version = "/policy", "HTTP/1.1"
    codes = []
    h.send_response = lambda code, *a: codes.append(code)
    h.send_header = lambda *a: None
    h.end_headers = lambda: None
    h.do_GET()
    assert codes == [404]


def test_ft_client_post_whitelist():
    from binance_monitor import FtClient
    c = FtClient.__new__(FtClient)
    c.url, c.auth = "http://127.0.0.1:8080", None
    c.s = SimpleNamespace(post=lambda url, **kw: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"url": url}))
    assert c.post("reload_config")["url"].endswith("/api/v1/reload_config")
    for bad in ("forceenter", "forceexit", "stop", "../forceenter"):
        with pytest.raises(ValueError):
            c.post(bad)


# ------------------------------------------------------------------ 框架：风险系数
def test_framework_agent_risk_scale():
    from test_framework_guarantees import NOW as FNOW, strat
    s = strat({"risk_per_trade": 0.004, "max_open_risk": 0.02}, config={"fw_agent": {"preset": "x", "risk_scale": 0.5}})
    assert s.risk_scale(FNOW)[0] == 0.5
    s2 = strat({"risk_per_trade": 0.004, "max_open_risk": 0.02})
    assert s2.risk_scale(FNOW)[0] == 1.0
    for bad in ({"risk_scale": 1.5}, {"risk_scale": 0}, {"risk_scale": True}, {"foo": 1}):
        with pytest.raises(ValueError):
            strat(config={"fw_agent": bad})._agent_risk_scale()


# ------------------------------------------------------------------ 部署与唤醒
def _load(name):
    spec = importlib.util.spec_from_loader(name, loader=None)
    mod = importlib.util.module_from_spec(spec)
    exec((ROOT / "deploy" / "bin" / name).read_text("utf-8"), mod.__dict__)
    return mod


def test_systemd_loads_overlay_last_and_install_places_presets():
    svc_ = (ROOT / "deploy/systemd/s03-freqtrade.service").read_text("utf-8")
    assert "-c /etc/s03/ft-api.json -c /var/lib/s03-ft/agent-overlay.json" in svc_
    assert "agent-overlay.json || echo" in svc_
    inst = (ROOT / "deploy/install.sh").read_text("utf-8")
    assert "agent-presets.example.json" in inst and "s03-hermes-trader" in inst
    assert "systemctl enable s03-wake-trader" not in inst                       # 只安装不启用


def test_trader_wake_only_when_needed():
    m = _load("s03-hermes-trader")
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[1:3] == ["gate", "policy"]:
            return SimpleNamespace(stdout=json.dumps(pol), returncode=0)
        return SimpleNamespace(returncode=0)

    pol = {"ok": True, "enabled": False}
    assert m.main(["daily"], run) == 0 and len(calls) == 1                      # 没启用：不唤醒
    pol = {"ok": True, "enabled": True, "auto_pause_pending": False}
    calls.clear()
    m.main(["check"], run)
    assert len(calls) == 1                                                      # 没有待恢复的暂停：不唤醒
    calls.clear()
    m.main(["daily"], run)
    assert calls[-1][1] == "s03-trader"
    pol = {"ok": True, "enabled": True, "auto_pause_pending": True, "last_auto_pause": {"rule": "stop_missing"}}
    calls.clear()
    m.main(["check"], run)
    assert calls[-1][1] == "s03-trader" and "stop_missing" in calls[-1][2]


def test_alerts_route_regime_change_to_trader(tmp_path):
    m = _load("s03-hermes-alerts")
    a = tmp_path / "1-a.md"
    a.write_text('```json\n{"alert": {"rule": "regime_change"}}\n```', "utf-8")
    b = tmp_path / "2-b.md"
    b.write_text('```json\n{"alert": {"rule": "stop_missing"}}\n```', "utf-8")
    assert m.role_for(a, True) == "s03-trader" and m.role_for(b, True) == "s03-analyst"
    assert m.role_for(a, False) == "s03-analyst"
    p = tmp_path / "p.json"
    p.write_text(json.dumps({"enabled": True}), "utf-8")
    assert m.trader_enabled({"S03_AGENT_PRESETS": str(p)}) and not m.trader_enabled({"S03_AGENT_PRESETS": str(tmp_path / "no")})


def test_trader_role_and_rules():
    r = (ROOT / "deploy/hermes/roles/s03-trader.md").read_text("utf-8")
    assert "s03ft gate preset" in r and "s03ft gate resume" in r and "forceenter" in r and "不能**再派生" in r
    md = (ROOT / "deploy/hermes/AGENTS.md").read_text("utf-8")
    assert "`s03-trader`" in md and "roles/s03-trader.md" in md
    assert '- "*gate resume*"' not in (ROOT / "deploy/hermes/config.s03.yaml").read_text("utf-8")
    yaml = pytest.importorskip("yaml")
    deny = yaml.safe_load((ROOT / "deploy/hermes/config.s03.yaml").read_text("utf-8"))["approvals"]["deny"]
    assert "*gate resume*" not in deny and "*forceenter*" in deny and "*/etc/s03*" in deny


def test_cli_gate_preset_and_resume(monkeypatch, capsys):
    from s03ft import cli
    monkeypatch.setenv("S03FT_DRY_RUN", "1")
    ap = cli.build_parser() if hasattr(cli, "build_parser") else None
    if ap is None:
        pytest.skip("cli 没有 build_parser")
    a = ap.parse_args(["gate", "preset", "--risk", "0.5", "short-only-downtrend", "BTC", "转弱"])
    a.fn(a)
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "preset" and out["name"] == "short-only-downtrend" and out["risk_scale"] == 0.5
    a = ap.parse_args(["gate", "resume"])
    a.fn(a)
    assert json.loads(capsys.readouterr().out)["ok"] is False
