"""v2.71：第二步运营评估报告（s03ft agent operator-report）。用户决定 2026-12-21（3 项均按建议）。数值是测试用的示例值。"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from s03ft import operator_report as OR  # noqa: E402
from test_v265_plan_wake import _ft  # noqa: E402

T = datetime(2026, 12, 10, tzinfo=timezone.utc)


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


def journal(path, rows):
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\nnot json\n", "utf-8")


def change(did, t, action="tune", ok=True, change=None):
    return [
        {"ts": iso(t), "kind": "agent_operate", "decision_id": did, "wake_id": "w-" + did, "action": action,
         "reason": "回撤上升", "evidence": "两周回撤 3%", "confidence": 0.6, "change": change or {"risk_scale": 0.5}},
        {"ts": iso(t), "kind": "agent_operate_applied", "decision_id": did, "action": action, "note": "n",
         "overlay": {"fw_agent": {}}, "overlay_sha": "ab" * 32},
        {"ts": iso(t), "kind": "agent_operate_result", "decision_id": did, "ok": ok, "detail": "n" if ok else "失败"},
    ]


def trades(path, rows, strategy="MartinLukPullback"):
    """rows: (天数偏移, 净盈亏)，初始风险都是 10。"""
    _ft(path, [(i + 1, "BTC/USDT:USDT", strategy, 0, 0, iso(T + timedelta(days=d)), "USDT", pnl, 0.1, 0.1, 0.0, "t")
               for i, (d, pnl) in enumerate(rows)], [(i + 1, 10.0) for i in range(len(rows))])


def test_before_after_and_sample_rule(tmp_path):
    j = tmp_path / "alerts.jsonl"
    journal(j, change("d1", T) + [
        {"ts": iso(T + timedelta(days=1)), "kind": "agent_operate", "decision_id": "d2", "wake_id": "w2", "action": "tune",
         "reason": "r", "evidence": "e", "confidence": 0.5, "change": {"pairs": ["DOGE/USDT:USDT"]}},
        {"ts": iso(T + timedelta(days=1)), "kind": "agent_operate_refused", "decision_id": "d2", "why": "交易对不在候选池内：['DOGE']"},
        {"ts": iso(T + timedelta(days=1)), "kind": "agent_operate_result", "decision_id": "d2", "ok": False, "detail": "交易对不在候选池内"},
        {"ts": iso(T + timedelta(days=6)), "kind": "agent_rollback", "decision_id": "r1", "reasons": ["默认账户 14 天内回撤 9% 超过 8%"],
         "baseline": True, "overlay_sha": "cd" * 32},
    ])
    c = tmp_path / "c.sqlite"
    trades(c, [(-5, -10), (-4, 10), (-3, -10), (-1, -10), (1, 10), (2, 20), (3, -10), (5, 10), (8, 50)])
    r = OR.build("2026-12-01", "2026-12-20", 3, j, c, tmp_path / "none.sqlite", tmp_path / "base.json")
    assert r["requests"] == 2 and r["applied"] == 1 and r["unreadable_lines"] == 1
    assert r["refused"] == {"交易对不在候选池内：['DOGE']": 1} and r["bounds_refusals"] == 1
    assert r["rollbacks"][0]["reasons"] == ["默认账户 14 天内回撤 9% 超过 8%"]
    ch = r["changes"][0]
    assert ch["wake_id"] == "w-d1" and ch["reason"] == "回撤上升" and ch["overlay_sha"] == "ab" * 32
    # 窗口长度 = min(距区间起点 9 天, 距下一次回退 6 天) = 6 天；前 4 笔 / 后 4 笔（第 8 天那笔在回退之后，不计）
    assert ch["window_days"] == 6.0
    b, a = ch["comparison"]["default"]["before"], ch["comparison"]["default"]["after"]
    assert (b["n"], a["n"]) == (4, 4)
    assert b["mean_r"] == pytest.approx(-0.5) and a["mean_r"] == pytest.approx(0.75)
    assert "平均 R上升" in ch["comparison"]["default"]["verdict"] and "不代表因果" in ch["comparison"]["default"]["verdict"]
    assert ch["baseline_backtest"]["timerange"] == "20261210-20261216"
    assert "--timerange 20261210-20261216" in ch["baseline_backtest"]["command"]
    r5 = OR.build("2026-12-01", "2026-12-20", 5, j, c, tmp_path / "none.sqlite", tmp_path / "base.json")
    assert r5["changes"][0]["comparison"]["default"]["verdict"] == "样本不足"
    assert any("交易计划" in n for n in r["notes"])                  # 计划交易库不存在：注明，不估算
    md = OR.markdown(r)
    assert "平均 R上升" in md and "回撤上升" in md and "基准对照" in md and "自动回退" in md


def test_allocate_compares_both_accounts_and_failed_change(tmp_path):
    j = tmp_path / "alerts.jsonl"
    journal(j, change("a1", T, "allocate", change={"default": 0.5, "plan": 0.4}) + change("f1", T + timedelta(days=2), ok=False))
    c, p = tmp_path / "c.sqlite", tmp_path / "p.sqlite"
    trades(c, [(-1, 10), (1, 10)])
    trades(p, [(-1, -10), (1, 10)], strategy="AgentPlan")
    r = OR.build("2026-12-01", "2026-12-20", 1, j, c, p, tmp_path / "base.json")
    a1, f1 = r["changes"]
    assert set(a1["comparison"]) == {"default", "plan"} and a1["window_days"] == 9.0      # 下一次变更没生效，不算边界：min(距起点 9 天, 距终点 10 天)
    assert a1["comparison"]["plan"]["after"]["mean_r"] == pytest.approx(1.0)
    assert not f1["ok"] and "comparison" not in f1 and f1["result"] == "失败"
    assert r["failed"] == {"失败": 1}


def test_min_trades_required_and_cli(tmp_path, capsys, monkeypatch):
    j = tmp_path / "alerts.jsonl"
    journal(j, [])
    with pytest.raises(ValueError):
        OR.build("2026-12-01", "2026-12-20", 0, j)
    monkeypatch.setenv("S03FT_DRY_RUN", "1")
    import importlib

    import s03ft.cli as c
    importlib.reload(c)
    with pytest.raises(SystemExit):
        c.main(["agent", "operator-report", "--since", "2026-12-01", "--until", "2026-12-20", "--journal", str(j)])
    capsys.readouterr()
    assert c.main(["agent", "operator-report", "--since", "2026-12-01", "--until", "2026-12-20", "--min-trades", "3",
                   "--journal", str(j), "--control-db", str(tmp_path / "x.sqlite"), "--out-dir", str(tmp_path / "out")]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["ok"] and body["requests"] == 0 and Path(body["markdown_path"]).exists()
    assert c.main(["agent", "operator-report", "--since", "2026-12-20", "--until", "2026-12-01", "--min-trades", "3",
                   "--journal", str(j)]) == 1


def test_policy_journal_records_overlay(tmp_path):
    """生效记录里带上生效配置和哈希，报告据此追溯。"""
    sys.path.insert(0, str(ROOT / "monitor"))
    from test_v266_agent_bounds import META, svc
    from test_v253_agent_policy import FakeFt, NOW
    import agent_bounds as AB
    s = svc(tmp_path, FakeFt("running"))
    assert s.operate("tune", {**META, "pairs": ["BTC/USDT:USDT"]}, NOW)["ok"]
    rec = next(x for x in s.j.records if x["kind"] == "agent_operate_applied")
    assert rec["overlay_sha"] == AB.sha(rec["overlay"]) and rec["overlay"]["fw_agent"]["pairs"] == ["BTC/USDT:USDT"]
