"""v2.96：默认策略、交易计划、临场单三方分风险份额。用户决定 2026-12-24（按推荐）：上下限由用户写，合计 ≤ 1，调高限幅、调低不限。
数值都是测试用的示例值。"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from test_v253_agent_policy import NOW, iso
from test_v266_agent_bounds import META, UID, bounds_dict, fresh_guard, loaded
from test_v269_allocate_guard import AB, PAIRS, BalFt, _j, _tuned, cli, operator, svc, write_bounds  # noqa: F401
from test_v271_operator_report import OR, T, change, journal, trades

THREE = {"default": [0.2, 0.75], "plan": [0.1, 0.5], "live": [0.05, 0.3]}
CUR = {"fw_agent": dict(PAIRS)}


def alloc(b, ch, cur_alloc=None, cur=CUR):
    return AB.plan_allocate(b, ch, {}, cur, cur_alloc or {}, False, NOW)


def test_bounds_accept_live_and_check_sum(tmp_path):
    assert set(loaded(tmp_path, allocation=THREE)["allocation"]) == {"default", "plan", "live"}
    for bad in ({**THREE, "live": [0.8, 0.9]}, {**THREE, "live": [0, 0.3]}, {**THREE, "x": [0.1, 0.2]},
                {"default": [0.2, 0.7], "live": [0.1, 0.2]}):
        with pytest.raises(ValueError):
            loaded(tmp_path, allocation=bad)


def test_three_way_rules(tmp_path):
    b = loaded(tmp_path, allocation=THREE)
    ok, why, ov, al = alloc(b, {"default": 0.5, "plan": 0.3, "live": 0.2})
    assert ok and "临场单 × 0.2" in why and al["live"] == 0.2 and ov["fw_agent"]["risk_scale"] == 0.5
    for ch, word in (({"default": 0.5, "plan": 0.3}, "live"),
                     ({"default": 0.5, "plan": 0.4, "live": 0.2}, "合计"),
                     ({"default": 0.5, "plan": 0.2, "live": 0.31}, "临场单"),
                     ({"default": 0.5, "plan": 0.2, "live": True}, "数字")):
        ok, why, _, _ = alloc(b, ch)
        assert not ok and word in why, (ch, why)


def test_live_raise_is_step_limited_lowering_free(tmp_path):
    b = loaded(tmp_path, allocation=THREE, change_limits={"min_interval_h": 24, "max_per_week": 3, "max_risk_step": 0.1,
                                                          "safety_clear_min": 30})
    old = {"default": 0.75, "plan": 0.1, "live": 0.05}
    assert "调高" in alloc(b, {"default": 0.6, "plan": 0.1, "live": 0.3}, old)[1]
    assert alloc(b, {"default": 0.6, "plan": 0.1, "live": 0.15}, old)[0]
    assert alloc(b, {"default": 0.25, "plan": 0.1, "live": 0.05}, {**old, "live": 0.3})[0]
    same = {"default": 0.75, "plan": 0.1, "live": 0.05}
    assert "相同" in alloc(b, same, old)[1]


def test_two_way_bounds_keep_existing_live_share(tmp_path):
    b = loaded(tmp_path)
    ok, _, _, al = alloc(b, {"default": 0.5, "plan": 0.4}, {"default": 0.75, "plan": 0.25, "live": 0.1})
    assert ok and al["live"] == 0.1                                    # 丢掉这个键会让 AgentLive 变回 1
    assert "live" not in alloc(b, {"default": 0.5, "plan": 0.4})[3]
    assert "同时" in alloc(b, {"default": 0.5, "plan": 0.3, "live": 0.1})[1]


def test_first_live_write_is_never_treated_as_same(tmp_path):
    b = loaded(tmp_path, allocation={"default": [0.2, 0.75], "plan": [0.1, 0.5], "live": [0.05, 1]})
    ok, why, _, _ = alloc(b, {"default": 0.75, "plan": 0.2, "live": 0.05}, {"default": 0.75, "plan": 0.2})
    assert ok, why


def test_others_share_and_tune(tmp_path):
    b3 = loaded(tmp_path, allocation=THREE)
    al = {"default": 0.5, "plan": 0.2, "live": 0.1}
    assert AB.others_share(b3, al) == pytest.approx(0.3)
    assert AB.others_share(b3, {"default": 0.5, "plan": 0.2}) == pytest.approx(1.2)      # 没写 live = AgentLive 用 1
    b2 = loaded(tmp_path)
    assert AB.others_share(b2, {"default": 0.5, "plan": 0.2}) == 0.2 and AB.others_share(b2, {}) is None
    low = {"fw_agent": {**PAIRS, "risk_scale": 0.6}}
    ok, why, _ = AB.plan_tune(b3, {"risk_scale": 0.75}, {}, low, False, NOW, 0.3)
    assert not ok and "超过 1" in why


def test_load_allocation_validates_live(tmp_path):
    p = tmp_path / "a.json"
    p.write_text(json.dumps({"default": 0.5, "plan": 0.2, "live": 0.1}), "utf-8")
    assert AB.load_allocation(p)["live"] == 0.1
    for bad in (0, 1.2, True, "x"):
        p.write_text(json.dumps({"default": 0.5, "plan": 0.2, "live": bad}), "utf-8")
        with pytest.raises(ValueError):
            AB.load_allocation(p)


def test_service_allocates_three_ways(tmp_path):
    ft = BalFt("running")
    _tuned(tmp_path, ft)
    s = svc(tmp_path, ft, allocation=THREE)
    later = NOW + dt.timedelta(hours=25)
    fresh_guard(tmp_path, later)
    r = s.operate("allocate", {**META, "default": 0.75, "plan": 0.15, "live": 0.1}, later)
    assert r["ok"], r
    assert {k: _j(tmp_path / "alloc.json")[k] for k in THREE} == {"default": 0.75, "plan": 0.15, "live": 0.1}
    assert "不允许" in s.operate("allocate", {**META, "default": 0.5, "plan": 0.2, "live": 0.1, "x": 1}, later)["error"]


@pytest.mark.parametrize("base,want", [
    (None, {"plan": 0.25, "live": 0.1}),                               # 没有基准：保持当前值，不调高
    ({"plan": 0.2}, {"plan": 0.2, "live": 0.1}),
    ({"live": 0.05}, {"plan": 0.25, "live": 0.05}),
])
def test_rollback_keeps_live_share(tmp_path, base, want):
    ft = BalFt("running")
    _tuned(tmp_path, ft)
    s = svc(tmp_path, ft, allocation=THREE)
    if base:
        p = tmp_path / "baseline.json"
        p.write_text(json.dumps({"allocation": base}), "utf-8")
        p.chmod(0o644)
    (tmp_path / "alloc.json").write_text(json.dumps({"default": 0.6, "plan": 0.25, "live": 0.1}), "utf-8")
    (tmp_path / "plan_kill.json").write_text(json.dumps({"last_equity": 500, "updated": iso(NOW), "killed": True}), "utf-8")
    assert s.guard(NOW)["rolled_back"]
    got = _j(tmp_path / "alloc.json")
    assert {k: got[k] for k in want} == want


def test_baseline_live_share(tmp_path):
    p = tmp_path / "base.json"
    for al, ok in (({"plan": 0.2, "live": 0.1}, True), ({"live": 0.1}, True), ({}, False), ({"default": 0.5}, False),
                   ({"live": 1.5}, False)):
        p.write_text(json.dumps({"allocation": al}), "utf-8")
        p.chmod(0o644)
        if ok:
            assert AB.load_baseline(p, UID)[1] == al
        else:
            with pytest.raises(ValueError):
                AB.load_baseline(p, UID)


def test_cli_live_share(cli, capsys):  # noqa: F811
    m = ["--wake-id", "w", "--evidence", "e", "--confidence", "0.5"]
    base = ["gate", "allocate", "--default-share", "0.5", "--plan-share", "0.3"]
    assert cli.main([*base, "--live-share", "0.1", *m, "理由"]) == 0
    assert json.loads(capsys.readouterr().out)["live"] == 0.1
    assert cli.main([*base, *m, "理由"]) == 0
    assert "live" not in json.loads(capsys.readouterr().out)
    assert cli.main(["gate", "tune", "--live-share", "0.1", *m, "理由"]) == 1


def test_operator_report_compares_live_account(tmp_path):
    j, c, lv = tmp_path / "a.jsonl", tmp_path / "c.sqlite", tmp_path / "l.sqlite"
    journal(j, change("d1", T, "allocate", change={"default": 0.5, "plan": 0.2, "live": 0.1}))
    trades(c, [(-1, 1), (1, 1)])
    trades(lv, [(-2, -10), (-1, -10), (1, 10), (2, 10)], "AgentLive")
    r = OR.build("2026-12-01", "2026-12-20", 2, j, c, tmp_path / "none", tmp_path / "base.json", lv)
    cmp = r["changes"][0]["comparison"]["live"]
    assert (cmp["before"]["n"], cmp["after"]["n"]) == (2, 2)
    assert "临场单（前后" in OR.markdown(r)
    r = OR.build("2026-12-01", "2026-12-20", 2, j, c, tmp_path / "none", tmp_path / "base.json", tmp_path / "none2")
    assert any("临场单" in n for n in r["notes"])


def test_operator_script_passes_live_share():
    from test_v269_allocate_guard import GOOD
    w = GOOD["wake_id"]
    ch = {"default": 0.5, "plan": 0.3, "live": 0.1}
    got = {**GOOD, "action": "allocate", "change": ch}
    assert operator.valid(got, w)
    cmd = operator.command(got)
    assert cmd[cmd.index("--live-share") + 1] == "0.1"
    assert operator.valid({**got, "change": {"default": 0.5, "plan": 0.3}}, w)
    for bad in ({**ch, "live": 1.2}, {**ch, "live": None}, {"default": 0.5, "live": 0.1}, {**ch, "x": 0.1}):
        assert not operator.valid({**got, "change": bad}, w), bad
