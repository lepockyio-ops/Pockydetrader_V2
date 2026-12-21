"""v2.66–v2.68：第二步（全权运营）。边界文件、档位 2、tune（交易对 / 风险系数 / 参数）、strategy（判定通过 + 哈希一致）。

边界里的数值都是测试用的示例值，不是建议。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "monitor"))
sys.path.insert(0, str(ROOT / "user_data" / "strategies"))
sys.path.insert(0, str(ROOT / "tests"))
import agent_bounds as AB  # noqa: E402
import agent_policy as AP  # noqa: E402
from test_v253_agent_policy import FakeFt, FakeJournal, NOW  # noqa: E402

EXAMPLE = ROOT / "deploy" / "agent" / "agent-bounds.example.json"
UID = os.getuid()
META = {"wake_id": "w1", "evidence": "模拟数据", "confidence": 0.6, "reason": "测试"}
CODE = b"class StratB:\n    pass\n"


def _h(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def bounds_dict(tmp_path, **over):
    d = json.loads(EXAMPLE.read_text("utf-8"))
    d["enabled"] = True
    d["authorized_from"] = "2026-12-01T00:00:00Z"
    sdir = tmp_path / "strategies"
    sdir.mkdir(exist_ok=True)
    (sdir / "strat_b.py").write_bytes(CODE)
    verdict = json.dumps({"verdict": "通过", "idea": "idea-b", "manifest": {"strategy": "StratB"}}, ensure_ascii=False).encode()
    (tmp_path / "verdict.json").write_bytes(verdict)
    d["strategies"] = {"StratB": {"idea": "idea-b", "verdict_file": str(tmp_path / "verdict.json"),
                                  "verdict_sha256": _h(verdict), "code_file": "strat_b.py", "code_sha256": _h(CODE)}}
    d.update(over)
    return d


def write_bounds(tmp_path, d):
    p = tmp_path / "bounds.json"
    p.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
    p.chmod(0o644)
    return p


def loaded(tmp_path, **over):
    return AB.load_bounds(write_bounds(tmp_path, bounds_dict(tmp_path, **over)), UID)


# ------------------------------------------------------------------ v2.66 边界文件
def test_example_bounds_disabled_and_missing_file(tmp_path):
    p = tmp_path / "b.json"
    p.write_bytes(EXAMPLE.read_bytes())
    p.chmod(0o644)
    b = AB.load_bounds(p, UID)
    assert b["enabled"] is False and b["strategies"] == {} and b["risk_scale"] == [0.25, 1.0]
    assert AB.summary(b) == {"enabled": False}
    assert AB.load_bounds(tmp_path / "none.json", UID) == {"enabled": False}


def test_bounds_file_must_be_protected(tmp_path):
    p = write_bounds(tmp_path, bounds_dict(tmp_path))
    with pytest.raises(ValueError):
        AB.load_bounds(p, UID + 1)                                   # 不是指定用户拥有
    p.chmod(0o666)
    with pytest.raises(ValueError):
        AB.load_bounds(p, UID)                                       # 其他用户可写
    p.chmod(0o644)
    link = tmp_path / "link.json"
    link.symlink_to(p)
    with pytest.raises(ValueError):
        AB.load_bounds(link, UID)                                    # 符号链接


@pytest.mark.parametrize("over", [
    {"risk_scale": [0.5, 1.5]},                                      # 上限不能超过 fw_limits
    {"risk_scale": [0.8, 0.5]},
    {"risk_scale": [0, 1]},
    {"max_pairs": 9},
    {"pair_pool": ["btc"]},
    {"pair_pool": []},
    {"params": {"fw_limits": [{}]}},                                 # 风险上限不能调
    {"params": {"dry_run": [False]}},
    {"params": {"fw_trade_direction": ["sideways"]}},
    {"params": {"fw_regime": [1]}},
    {"change_limits": {"min_interval_h": 24, "max_per_week": 0, "max_risk_step": 0.25, "safety_clear_min": 30}},
    {"change_limits": {"min_interval_h": 24}},
    {"testnet_target": {"exchange": "x"}},
    {"authorized_from": "2026-12-01"},                               # 须含时区
    {"enabled": "yes"},
    {"fw_kill_switch": {}},                                          # 未知键
])
def test_bounds_reject_bad_values(tmp_path, over):
    with pytest.raises(ValueError):
        loaded(tmp_path, **over)


def test_bounds_reject_bad_strategy_entry_and_duplicates(tmp_path):
    d = bounds_dict(tmp_path)
    d["strategies"]["StratB"]["code_file"] = "../x.py"
    with pytest.raises(ValueError):
        AB.load_bounds(write_bounds(tmp_path, d), UID)
    p = tmp_path / "dup.json"
    p.write_text('{"enabled": false, "enabled": true}', "utf-8")
    p.chmod(0o644)
    with pytest.raises(ValueError):
        AB.load_bounds(p, UID)


def test_summary_numbers_params(tmp_path):
    s = AB.summary(loaded(tmp_path))
    assert s["params"]["fw_trade_direction"] == [(0, "both"), (1, "long"), (2, "short")]
    assert s["strategies"] == {"StratB": {"idea": "idea-b"}} and "verdict_sha256" not in json.dumps(s)


# ------------------------------------------------------------------ v2.67 tune
def test_plan_tune_rules(tmp_path):
    b = loaded(tmp_path)
    ok, why, ov = AB.plan_tune(b, {"risk_scale": 0.8}, {}, {}, False, NOW)
    assert not ok and "交易对" in why                                 # 第一次须指定交易对
    ok, why, ov = AB.plan_tune(b, {"pairs": ["BTC/USDT:USDT"], "risk_scale": 0.8, "params": {"fw_trade_direction": 2}},
                               {}, {}, False, NOW)
    assert ok, why
    assert ov["fw_trade_direction"] == "short"
    assert ov["fw_agent"] == {"mode": "bounds", "risk_scale": 0.8, "pairs": ["BTC/USDT:USDT"],
                              "applied_at": "2026-12-18T12:00:00+00:00"}
    bad = [
        {"pairs": ["DOGE/USDT:USDT"]},                               # 不在候选池
        {"pairs": ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]},   # 超过 max_pairs
        {"pairs": ["BTC/USDT:USDT"], "risk_scale": 0.2},             # 低于下限
        {"pairs": ["BTC/USDT:USDT"], "risk_scale": 1.2},             # 高于上限
        {"pairs": ["BTC/USDT:USDT"], "risk_scale": 0.5},             # 单次调幅 0.5 > 0.25
        {"pairs": ["BTC/USDT:USDT"], "params": {"fw_trade_direction": 3}},
        {"pairs": ["BTC/USDT:USDT"], "params": {"fw_router": 0}},    # 边界没列
        {"pairs": ["BTC/USDT:USDT"], "leverage": 5},                 # 不允许的字段
        {},
    ]
    for ch in bad:
        assert not AB.plan_tune(b, ch, {}, {}, False, NOW)[0], ch
    assert not AB.plan_tune(b, {"pairs": ["BTC/USDT:USDT"]}, {}, {}, True, NOW)[0]                    # 别动标记
    assert not AB.plan_tune(b, {"pairs": ["BTC/USDT:USDT"]}, {}, ov, False, NOW)[0]   # 与当前不同才算变更
    # 已有交易对时可以只调风险；回调到 1（= fw_limits）也受单次调幅限制
    ok, _, ov2 = AB.plan_tune(b, {"risk_scale": 1.0}, {}, ov, False, NOW)
    assert ok and ov2["fw_agent"]["pairs"] == ["BTC/USDT:USDT"] and ov2["fw_trade_direction"] == "short"
    early = loaded(tmp_path, authorized_from="2027-01-01T00:00:00Z")
    assert "尚未生效" in AB.plan_tune(early, {"pairs": ["BTC/USDT:USDT"]}, {}, {}, False, NOW)[1]
    off = loaded(tmp_path, enabled=False)
    assert "未启用" in AB.plan_tune(off, {"pairs": ["BTC/USDT:USDT"]}, {}, {}, False, NOW)[1]


def test_rate_limits(tmp_path):
    b = loaded(tmp_path)
    ch = {"pairs": ["ETH/USDT:USDT"]}
    recent = {"changes": [(NOW - dt.timedelta(hours=23)).isoformat()]}
    assert "24" in AB.plan_tune(b, ch, recent, {}, False, NOW)[1]
    week = {"changes": [(NOW - dt.timedelta(days=d)).isoformat() for d in (1.5, 3, 5)]}
    assert "7 天" in AB.plan_tune(b, ch, week, {}, False, NOW)[1]
    old = {"changes": [(NOW - dt.timedelta(days=d)).isoformat() for d in (1.5, 3, 8)]}
    assert AB.plan_tune(b, ch, old, {}, False, NOW)[0]


# ------------------------------------------------------------------ v2.68 strategy
def test_plan_strategy_requires_verdict_and_hashes(tmp_path):
    b = loaded(tmp_path)
    sdir = tmp_path / "strategies"
    cur = {"strategy": "StratA", "fw_router": {"x": 1},
           "fw_agent": {"mode": "bounds", "risk_scale": 0.8, "pairs": ["BTC/USDT:USDT"]}}
    ok, why, ov = AB.plan_strategy(b, "StratB", {}, cur, 0, False, NOW, sdir)
    assert ok, why
    assert ov["strategy"] == "StratB" and "fw_router" not in ov and ov["fw_agent"]["strategy_idea"] == "idea-b"
    assert ov["fw_agent"]["pairs"] == ["BTC/USDT:USDT"] and ov["fw_agent"]["risk_scale"] == 0.8
    assert "空仓" in AB.plan_strategy(b, "StratB", {}, cur, 1, False, NOW, sdir)[1]
    assert "清单" in AB.plan_strategy(b, "StratX", {}, cur, 0, False, NOW, sdir)[1]
    assert "已在使用" in AB.plan_strategy(b, "StratB", {}, {**cur, "strategy": "StratB"}, 0, False, NOW, sdir)[1]
    assert "tune" in AB.plan_strategy(b, "StratB", {}, {"strategy": "StratA"}, 0, False, NOW, sdir)[1]
    (sdir / "strat_b.py").write_bytes(CODE + b"# changed\n")                       # 代码被改过
    assert "代码" in AB.plan_strategy(b, "StratB", {}, cur, 0, False, NOW, sdir)[1]
    (sdir / "strat_b.py").write_bytes(CODE)
    (tmp_path / "verdict.json").write_text(json.dumps({"verdict": "不通过"}), "utf-8")
    assert "哈希" in AB.plan_strategy(b, "StratB", {}, cur, 0, False, NOW, sdir)[1]


@pytest.mark.parametrize("verdict,expect", [
    ({"verdict": "不通过", "idea": "idea-b", "manifest": {"strategy": "StratB"}}, "通过"),
    ({"verdict": "通过", "idea": "idea-x", "manifest": {"strategy": "StratB"}}, "想法"),
    ({"verdict": "通过", "idea": "idea-b", "manifest": {"strategy": "StratZ"}}, "策略名"),
])
def test_verify_strategy_checks_verdict_content(tmp_path, verdict, expect):
    raw = json.dumps(verdict, ensure_ascii=False).encode()
    (tmp_path / "v.json").write_bytes(raw)
    (tmp_path / "s.py").write_bytes(CODE)
    e = {"idea": "idea-b", "verdict_file": str(tmp_path / "v.json"), "verdict_sha256": _h(raw),
         "code_file": "s.py", "code_sha256": _h(CODE)}
    assert expect in AB.verify_strategy("StratB", e, tmp_path)
    (tmp_path / "link.py").symlink_to(tmp_path / "s.py")
    good = json.dumps({"verdict": "通过", "idea": "idea-b", "manifest": {"strategy": "StratB"}}, ensure_ascii=False).encode()
    (tmp_path / "v.json").write_bytes(good)
    e2 = {**e, "verdict_sha256": _h(good)}
    assert AB.verify_strategy("StratB", e2, tmp_path) == ""
    assert "代码" in AB.verify_strategy("StratB", {**e2, "code_file": "link.py"}, tmp_path)   # 不跟随符号链接


# ------------------------------------------------------------------ 代理服务（档位 2）
def fresh_guard(tmp_path, t=NOW):
    """v2.70：第二步变更要求自动回退检查按时运行过。"""
    p = tmp_path / "bstate.json"
    st = json.loads(p.read_text("utf-8")) if p.exists() else {}
    st["guard"] = {"at": t.isoformat(), "drawdown_pct": {}, "reasons": []}
    p.write_text(json.dumps(st), "utf-8")


def svc(tmp_path, ft, level="2", journal=None, hold=False, **over):
    p = write_bounds(tmp_path, bounds_dict(tmp_path, **over))
    fresh_guard(tmp_path)
    (tmp_path / "level").write_text(level, "utf-8")
    if hold:
        (tmp_path / "hold").write_text("", "utf-8")
    return AP.PolicyService(ft, journal or FakeJournal(), presets_path=tmp_path / "nopresets.json",
                            overlay_path=tmp_path / "overlay.json", state_path=tmp_path / "state.json",
                            hold_path=tmp_path / "hold", kill_path=tmp_path / "kill.json", wait_s=9,
                            sleep=lambda s: None, level_path=tmp_path / "level", bounds_path=p,
                            bounds_state_path=tmp_path / "bstate.json", bounds_owner_uid=UID,
                            strategies_dir=tmp_path / "strategies")


def _ov(tmp_path):
    return json.loads((tmp_path / "overlay.json").read_text("utf-8"))


def test_operate_tune_then_strategy(tmp_path):
    ft = FakeFt("running")
    s = svc(tmp_path, ft)
    r = s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT", "ETH/USDT:USDT"], "risk_scale": 0.8}, NOW)
    assert r["ok"], r
    ov = _ov(tmp_path)
    assert ov["fw_agent"]["mode"] == "bounds" and ov["fw_agent"]["change_id"] == r["decision_id"]
    assert ft.calls == ["reload_config", "start"] and ft.state == "running"
    kinds = [x["kind"] for x in s.j.records]
    assert kinds == ["agent_operate", "agent_operate_applied", "agent_operate_result"]
    assert s.j.records[0]["agent_level"] == 2 and s.j.records[0]["change"]["risk_scale"] == 0.8
    st = json.loads((tmp_path / "bstate.json").read_text("utf-8"))
    assert st["last"]["action"] == "tune" and st["previous_overlay"] == {} and len(st["changes"]) == 1
    r2 = s.operate("strategy", {**META, "name": "StratB"}, NOW + dt.timedelta(hours=1))
    assert not r2["ok"] and "24" in r2["error"]                                   # 变更间隔
    later = NOW + dt.timedelta(hours=25)
    fresh_guard(tmp_path, later)
    r3 = s.operate("strategy", {**META, "name": "StratB"}, later)
    assert r3["ok"], r3
    assert _ov(tmp_path)["strategy"] == "StratB" and _ov(tmp_path)["fw_agent"]["strategy_idea"] == "idea-b"
    b = s.bounds_status()
    assert b["ok"] and b["agent_level"] == 2 and b["current"]["strategy"] == "StratB"
    assert b["last_change"]["action"] == "strategy" and b["bounds"]["enabled"]


def test_operate_refused_below_level_two_and_with_hold(tmp_path):
    for level in ("0", "1", "3"):
        s = svc(tmp_path, FakeFt("running"), level=level)
        r = s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"]}, NOW)
        assert not r["ok"] and "观察" in r["error"], level
        assert not (tmp_path / "overlay.json").exists()
    s = svc(tmp_path, FakeFt("running"), hold=True)
    assert not s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"]}, NOW)["ok"]
    (tmp_path / "hold").unlink()
    s = svc(tmp_path, FakeFt("running"), enabled=False)
    assert not s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"]}, NOW)["ok"]
    assert not (tmp_path / "overlay.json").exists()


def test_operate_validates_request(tmp_path):
    s = svc(tmp_path, FakeFt("running"))
    assert "理由" in s.operate("tune", {"pairs": ["BTC/USDT:USDT"], "reason": "x"}, NOW)["error"]
    assert "不允许" in s.operate("tune", {**META, "name": "StratB"}, NOW)["error"]
    assert "不允许" in s.operate("strategy", {**META, "name": "StratB", "risk_scale": 1}, NOW)["error"]
    assert "不允许" in s.operate("tune", {**META, "fw_limits": {"risk_per_trade": 1}}, NOW)["error"]
    r = s.operate("tune", {**META, "pairs": ["DOGE/USDT:USDT"]}, NOW)
    assert not r["ok"] and s.j.records[-2]["kind"] == "agent_operate_refused"
    assert s.j.records[-1]["kind"] == "agent_operate_result" and s.j.records[-1]["ok"] is False


def test_operate_keeps_pause_and_rolls_back(tmp_path):
    ft = FakeFt("paused")
    ft.initial = "running"
    s = svc(tmp_path, ft)
    assert s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"]}, NOW)["ok"]
    assert ft.calls[-1] == "stopentry" and ft.state == "paused"                   # 不能借运营变更解除暂停
    prev = _ov(tmp_path)
    ft2 = FakeFt("running", fail_after_reload=True)
    (tmp_path / "bstate.json").unlink()
    s2 = svc(tmp_path, ft2)
    r = s2.operate("tune", {**META, "pairs": ["ETH/USDT:USDT"]}, NOW)
    assert not r["ok"] and "退回" in r["error"]
    assert _ov(tmp_path) == prev and any(x["kind"] == "agent_operate_rollback" for x in s2.j.records)


def test_operate_testnet_target_checked(tmp_path):
    tt = {"exchange": "binance", "bot_name": "s03-testnet"}
    s = svc(tmp_path, FakeFt("running"), testnet_target=tt)
    r = s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"]}, NOW)
    assert not r["ok"] and "官方模拟盘" in r["error"]                             # 本地模拟盘与授权的官方模拟盘不符
    assert not (tmp_path / "overlay.json").exists()
    assert AB.as_policy_cfg(AB.load_bounds(tmp_path / "bounds.json", UID))["testnet_target"] == tt


def test_bounds_status_reports_invalid_file(tmp_path):
    s = svc(tmp_path, FakeFt("running"))
    (tmp_path / "bounds.json").chmod(0o666)
    assert not s.bounds_status()["ok"]
    assert not s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"]}, NOW)["ok"]
    (tmp_path / "bounds.json").chmod(0o644)
    st = svc(tmp_path, FakeFt("running"), level="1").bounds_status()
    assert st["ok"] and st["agent_level"] == 1 and st["blocked_reason"]


# ------------------------------------------------------------------ 代理接口与命令行
def test_gate_routes_bounds_tune_strategy():
    from gate import make_handler

    class P:
        def bounds_status(self):
            return {"ok": True, "bounds": {"enabled": True}}

        def operate(self, action, body):
            return {"ok": action == "tune" and "pairs" in body, "action": action}

    H = make_handler(lambda: {}, lambda r: None, "t" * 30, policy=P())

    def call(method, path, body=None):
        h = H.__new__(H)
        data = json.dumps(body or {}).encode()
        h.rfile, h.wfile = io.BytesIO(data), io.BytesIO()
        h.headers = {"Authorization": "Bearer " + "t" * 30, "Content-Length": str(len(data))}
        h.path, h.requestline, h.request_version, h.command = path, "", "HTTP/1.1", method
        out = {}
        h.send_response = lambda code, *a: out.setdefault("code", code)
        h.send_header = lambda *a: None
        h.end_headers = lambda: None
        getattr(h, f"do_{method}")()
        return out["code"], json.loads(h.wfile.getvalue() or b"{}")

    assert call("GET", "/bounds") == (200, {"ok": True, "bounds": {"enabled": True}})
    assert call("POST", "/tune", {"pairs": ["A/B"]})[0] == 200
    assert call("POST", "/strategy", {"name": "X"})[0] == 409
    assert call("POST", "/forceenter", {})[0] == 404


@pytest.fixture()
def cli(monkeypatch):
    monkeypatch.setenv("S03FT_DRY_RUN", "1")
    import importlib

    import s03ft.cli as c

    importlib.reload(c)
    return c


def _out(capsys):
    return json.loads(capsys.readouterr().out)


def test_cli_tune_and_strategy_bodies(cli, capsys):
    c = cli
    m = ["--wake-id", "w", "--evidence", "e", "--confidence", "0.5"]
    assert c.main(["gate", "tune", "--pairs", "BTC/USDT:USDT,ETH/USDT:USDT", "--risk-scale", "0.75",
                   "--param", "fw_trade_direction=2", *m, "转为", "下跌"]) == 0
    o = _out(capsys)
    assert o["pairs"] == ["BTC/USDT:USDT", "ETH/USDT:USDT"] and o["risk_scale"] == 0.75
    assert o["params"] == {"fw_trade_direction": 2} and o["action"] == "tune"
    assert c.main(["gate", "strategy", *m, "StratB", "判定通过"]) == 0
    assert _out(capsys)["name"] == "StratB"
    assert c.main(["gate", "tune", *m, "理由"]) == 1                                 # 没有变更内容
    capsys.readouterr()
    assert c.main(["gate", "tune", "--pairs", "BTC/USDT:USDT", *m]) == 1             # 没有理由
    capsys.readouterr()
    assert c.main(["gate", "tune", "--param", "fw_regime=x", *m, "理由"]) == 1
    capsys.readouterr()
    assert c.main(["gate", "strategy", "--risk-scale", "0.5", *m, "StratB", "理由"]) == 1
    capsys.readouterr()
    assert c.main(["gate", "plan", "--pairs", "A", "list"]) == 1
    capsys.readouterr()
    assert c.main(["gate", "bounds"]) == 0


# ------------------------------------------------------------------ 框架：只在选定交易对上开新仓
def test_framework_agent_pairs_filter():
    from test_framework_guarantees import NOW as FNOW, strat, tag
    ag = {"mode": "bounds", "risk_scale": 0.5, "pairs": ["ETH/USDT:USDT"], "change_id": "x", "strategy_idea": "i",
          "applied_at": "t", "testnet_target": None}
    s = strat({"risk_per_trade": 0.004, "max_open_risk": 0.02}, config={"fw_agent": ag})
    assert s._agent_risk_scale() == 0.5 and s._agent_pairs() == {"ETH/USDT:USDT"}
    assert s.confirm_trade_entry("BTC/USDT:USDT", "limit", 1, 100.0, "GTC", FNOW, tag(98.0), "long") is False
    assert strat()._agent_pairs() is None
    for bad in ({"pairs": []}, {"pairs": "BTC"}, {"pairs": [1]}):
        with pytest.raises(ValueError):
            strat(config={"fw_agent": bad})._agent_pairs()
    with pytest.raises(ValueError):
        strat(config={"fw_agent": {"leverage": 3}})._agent_risk_scale()
