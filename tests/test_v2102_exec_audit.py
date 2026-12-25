"""v2.102 审核修复（执行与权限）：总开关状态文件损坏、方案切换的份额合计、人工批准的写法绕过、行情缓存。"""
from __future__ import annotations

import json
import re
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
for d in ("tests", "monitor", "user_data/strategies"):
    sys.path.insert(0, str(ROOT / d))
import fw_ops as O  # noqa: E402
from test_framework_guarantees import NOW, FakeTrade, strat, tag  # noqa: E402

KILL = {"enabled": True, "daily_dd_pct": 3.0}


# ------------------------------------------------------------------ 总开关状态文件读不懂
@pytest.mark.parametrize("text", ['{"killed": true, "day"', "", "[]", "null"])
def test_unreadable_kill_file_blocks_entry_but_keeps_positions(tmp_path, text):
    s = strat(config={"user_data_dir": str(tmp_path), "fw_kill_switch": KILL})
    s.bot_start()
    ok = lambda: s.confirm_trade_entry("BTC/USDT:USDT", "limit", 1, 100.0, "GTC", NOW, tag(98.0), "long")   # noqa: E731
    assert ok()                                                      # 文件不存在 = 没触发过
    f = tmp_path / "fw_kill.json"
    f.write_text(text, "utf-8")
    assert not ok()
    t = FakeTrade(tag(98.0), 100.0, 1.0)
    t.cd["stop_px"] = 98.0
    assert s.custom_exit(t.pair, t, NOW, 99.0, 0.0) is None          # 不因为文件坏了就平仓
    order = SimpleNamespace(filled=0, status="open")
    assert s.check_entry_timeout(t.pair, t, order, NOW) is True      # 入场挂单撤掉


def test_unreadable_kill_file_is_kept_and_reported_until_a_real_drawdown(tmp_path, monkeypatch, caplog):
    s = strat(config={"user_data_dir": str(tmp_path), "fw_kill_switch": KILL})
    sent, f = [], tmp_path / "fw_kill.json"
    s.dp.send_msg = sent.append
    f.write_text("{", "utf-8")
    eq = iter([10_000.0, 9_900.0, 9_600.0])
    monkeypatch.setattr(s, "_equity_with_upnl", lambda: next(eq))
    s.bot_loop_start(NOW)
    s.bot_loop_start(NOW + timedelta(minutes=5))
    assert f.read_text("utf-8") == "{" and len(sent) == 1            # 不覆盖，提醒不刷屏
    s.bot_loop_start(NOW + timedelta(minutes=10))                    # 从损坏时起算回撤 4%
    assert O.load_kill_state(f)["killed"]


def test_agents_refuse_entry_when_kill_file_is_unreadable():
    for name in ("AgentPlan", "AgentLive"):
        text = (ROOT / f"user_data/strategies/{name}.py").read_text("utf-8")
        assert "fw_ops.kill_blocks_entry(self._kill_state())" in text and '.get("killed")' not in text


# ------------------------------------------------------------------ 方案切换不能让三方份额合计超过 1
@pytest.mark.parametrize("alloc,risk,ok", [
    (None, 1.0, True), ({"default": 0.5, "plan": 0.5}, 0.5, True), ({"default": 0.5, "plan": 0.5}, 0.75, False),
    ({"default": 0.4, "plan": 0.3, "live": 0.3}, 0.4, True), ({"default": 0.4, "plan": 0.3, "live": 0.3}, 0.5, False)])
def test_preset_respects_allocated_shares(tmp_path, alloc, risk, ok):
    import agent_policy as AP
    from test_v253_agent_policy import META, NOW as T, FakeFt, svc

    s = svc(tmp_path, FakeFt("running"))
    s.allocation_path = tmp_path / "alloc.json"
    if alloc:
        s.allocation_path.write_text(json.dumps(alloc), "utf-8")
    name = next(n for n, p in AP.load_presets(s.presets_path)["presets"].items() if "strategy" not in p["overlay"])
    r = s.decide("preset", {**META, "name": name, "risk_scale": risk, "reason": "测试"}, T)
    assert r["ok"] is ok and (ok or "超过 1" in r["error"])


def test_preset_refused_when_allocation_file_is_damaged(tmp_path):
    from test_v253_agent_policy import META, NOW as T, FakeFt, svc

    s = svc(tmp_path, FakeFt("running"))
    s.allocation_path = tmp_path / "alloc.json"
    s.allocation_path.write_text("{", "utf-8")
    r = s.decide("preset", {**META, "name": "x", "risk_scale": 0.5, "reason": "测试"}, T)
    assert not r["ok"] and "分配文件" in r["error"]


# ------------------------------------------------------------------ 批准想法只能由人执行
@pytest.mark.parametrize("extra", [["--by", "human", "--approver", "P"], ["--by=human", "--approver=P"], ["--by=human"],
                                   ["--by", "agent", "--approver=P"]])
def test_agent_lab_cannot_approve_as_human(tmp_path, capsys, monkeypatch, extra):
    from fwresearch import __main__ as fw
    from s03ft import cli

    monkeypatch.setattr(fw, "main", lambda args: pytest.fail("不应执行"))
    a = cli.build_parser().parse_args(["lab", "idea", "move", "--file", str(tmp_path / "i.jsonl"), "--id", "x",
                                       "--to", "approved", "--reason", "r", *extra])
    assert a.fn(a) == 2 and "只能由人" in capsys.readouterr().out


def test_research_cli_rejects_abbreviated_options(capsys):
    from fwresearch.__main__ import build_parser

    with pytest.raises(SystemExit):
        build_parser().parse_args(["idea", "move", "--id", "x", "--to", "approved", "--reason", "r", "--appr", "P"])
    assert "--appr" in capsys.readouterr().err


def test_agent_allowlists_block_both_spellings():
    d = json.loads((ROOT / "deploy/openclaw/exec-approvals.s03.json").read_text("utf-8"))
    pats = [p for p in re.findall(r'"argPattern": "((?:[^"\\]|\\.)*)"', json.dumps(d)) if "lab idea" in p]
    rx = re.compile(json.loads(f'"{pats[0]}"'))
    assert rx.match("lab idea move --to screening --reason ok")
    for bad in ("--by human", "--by=human", "--by  human", "--approver=P", "--approver P"):
        assert not rx.match(f"lab idea move --to approved {bad}")
    deny = (ROOT / "deploy/hermes/config.s03.yaml").read_text("utf-8")
    assert '"*--by human*"' in deny and '"*--by=human*"' in deny


# ------------------------------------------------------------------ 取不到日线时不缓存一整天
def test_beta_is_recomputed_after_missing_data(monkeypatch):
    s = strat()
    days = pd.date_range("2026-01-01", periods=30, freq="D", tz="UTC")
    btc = pd.Series([0.01, -0.02, 0.015] * 10, index=days)
    data = {"BTC/USDT:USDT": btc, "ETH/USDT:USDT": None}
    monkeypatch.setattr(s, "_daily_returns", lambda p, now: data[p])
    assert s._beta("ETH/USDT:USDT", NOW) == 1.0
    data["ETH/USDT:USDT"] = btc * 2
    assert s._beta("ETH/USDT:USDT", NOW) == pytest.approx(2.0)


def test_incomplete_breadth_is_recomputed_soon(monkeypatch):
    import framework_base as fw
    from test_v249_breadth import hourly, lagging_members, strat as bstrat

    clock = [1000.0]
    monkeypatch.setattr(fw.time, "monotonic", lambda: clock[0])
    s = bstrat(members={**lagging_members(), "X9/USDT:USDT": pd.DataFrame()})
    asof = hourly("2025-05-10", 1)["date"].iloc[0]
    first = s.regime_breadth_daily("X0/USDT:USDT", asof)
    n = len(s._calls)
    assert s.regime_breadth_daily("X0/USDT:USDT", asof) is first and len(s._calls) == n
    clock[0] += 61
    s.regime_breadth_daily("X0/USDT:USDT", asof)
    assert len(s._calls) > n
