"""v2.64 多组前向验证：哈希链、实验登记、三组快照、离线模拟、评估报告、留出期、重放。全部用合成数据和临时库。"""
import importlib.machinery
import importlib.util
import io
import json
import sqlite3
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from s03ft import cli, forward, forward_sim, market

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 12, 18, 12, 1, tzinfo=timezone.utc)      # 唤醒时刻
REG = T0 - timedelta(days=2)
PAIR = "TEST/USDT:USDT"
STEM = "TEST_USDT_USDT"
UP = [(100, 100.6, 99.9, 100.5), (100.5, 100.6, 99.8, 100.2), (100.2, 104.5, 100.1, 104),
      (104, 106.5, 103.5, 106)]                               # 12:00 收盘入区，12:15 触及 100，12:30 / 12:45 到两个目标


def config(**over):
    c = {"name": "exp1", "groups": ["A", "B", "C"], "venue": "synthetic",
         "research_pairs": [PAIR], "confirm_pairs": ["CONF/USDT:USDT"], "tf": ["15m"], "format": "feather",
         "funding_tf": "8h", "mark_tf": "8h", "model": "fixture", "prompt_version": "s03-observer-v2.109",
         "periods": {"observe": {"start": "2026-12-18T00:00:00+00:00", "end": "2026-12-25T00:00:00+00:00"},
                     "confirm": {"start": "2026-12-25T00:00:00+00:00", "end": "2027-01-01T00:00:00+00:00"},
                     "holdout": {"start": "2027-01-01T00:00:00+00:00", "end": "2027-01-08T00:00:00+00:00"}},
         "wake_times_utc": ["00:01", "12:01"], "news": {"window_h": 24, "max_age_min": 30},
         "costs": {"fee_pct": 0.05, "stop_slip_pct": 0.1},
         "sim": {"max_hold_h": 72, "miss_move_pct": 3, "miss_window_h": 2, "extreme_quantile": 0.9},
         "criteria": {"min_trades": 5, "confidence": 0.95, "n_boot": 500, "seed": 7, "block": "D", "segment_weeks": 4},
         "report_cost_monthly": 0}
    c.update(over)
    return c


def write_data(root, future=UP, n_future=40):
    step = pd.Timedelta(minutes=15)
    first = pd.Timestamp(T0).floor(step)
    hist = [(100, 100.5, 99.5, 100)] * 30
    rows = hist + list(future) + [(future[-1][3],) * 4] * (n_future - len(future))
    dates = pd.date_range(end=first - step, periods=30, freq=step).append(
        pd.date_range(start=first, periods=n_future, freq=step))
    pd.DataFrame({"date": dates, "open": [r[0] for r in rows], "high": [r[1] for r in rows],
                  "low": [r[2] for r in rows], "close": [r[3] for r in rows], "volume": 5.0}).to_feather(
        root / f"{STEM}-15m-futures.feather")
    fd = pd.date_range(end=pd.Timestamp(T0 + timedelta(days=3)).floor("8h"), periods=15, freq="8h")
    pd.DataFrame({"date": fd, "funding_rate": 0.0001}).to_feather(root / f"{STEM}-8h-funding_rate.feather")
    md = pd.date_range(end=pd.Timestamp(T0).floor("8h"), periods=4, freq="8h")
    pd.DataFrame({"date": md, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0,
                  "volume": 0.0}).to_feather(root / f"{STEM}-8h-mark.feather")


def write_news(root, generated=T0 - timedelta(minutes=1), ok=True):
    ev = [{"target": "TEST", "received_utc": (T0 - timedelta(hours=2)).isoformat()},
          {"target": "TEST", "received_utc": (T0 - timedelta(hours=30)).isoformat()},
          {"target": "BTC", "received_utc": (T0 - timedelta(hours=1)).isoformat()},
          {"target": "TEST", "received_utc": (T0 + timedelta(minutes=5)).isoformat()}]
    (root / "news.json").write_text(json.dumps({"generated_at": generated.isoformat(), "ok": ok, "events": ev}))


@pytest.fixture
def env(tmp_path, monkeypatch):
    def forbidden(*a, **k):
        pytest.fail("前向验证触达交易接口、网络或外部进程")
    monkeypatch.setattr(cli, "gate_call", forbidden)
    monkeypatch.setattr(cli.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(cli.subprocess, "run", forbidden)
    for k, v in {"S03_OBSERVATIONS_DB": "观察.sqlite", "S03_FORWARD_DB": "forward.sqlite",
                 "S03_REPORTS_DOCS_DB": "docs.sqlite",
                 "S03_NEWS_EVENTS_FILE": "news.json"}.items():
        monkeypatch.setenv(k, str(tmp_path / v))
    write_data(tmp_path)
    write_news(tmp_path)
    return tmp_path


def fw(argv, now):
    return forward.run(cli.build_parser().parse_args(["forward", *argv]), now)


def register(root, cfg=None, now=REG):
    path = root / "cfg.json"
    path.write_text(json.dumps(cfg or config()))
    return fw(["register", "--config", str(path)], now)


def wake(root, wid="w1", now=T0):
    return fw(["snapshot", "--experiment", "exp1", "--wake-id", wid, "--pair", PAIR, "--data-dir", str(root)], now)


def decide(wid, group, view, now=T0 + timedelta(minutes=2), model="fixture"):
    rec = market.run(Namespace(action="review", wake_id=f"{wid}-{group}"), now, None)["records"][0]
    s = rec["snapshot"]
    d = {"snapshot_id": rec["snapshot_id"], "view": view, "thesis": "合成", "confidence": 0.5, "model": model,
         "prompt_version": "s03-observer-v2.109", "sources": s["sources"],
         "report_views": [{"view_id": v["view_id"], "stance": "adopted", "reason": "测试", "quote": "Support 42,000 and 40000"} for v in s.get("research", [])],
         "supporting": ["15m.close"], "contradicting": [], "reassess_if": [{"field": "15m.close", "op": "<", "value": 90}]}
    if view != "wait":
        sign = 1 if view == "long" else -1
        d.update(entry_zone=[99, 101], entry_price=100, stop=100 - 3 * sign, invalidate=100 - 4 * sign,
                 targets=[{"price": 100 + 4 * sign, "fraction": 0.5}, {"price": 100 + 6 * sign, "fraction": 0.5}],
                 valid_until=(T0 + timedelta(hours=6)).isoformat())
    argv = cli.build_parser().parse_args(["market", "observe", "--wake-id", f"{wid}-{group}"])
    return market.run(argv, now, io.StringIO(json.dumps(d)))


def record(wid, group, order, rc=0, now=T0 + timedelta(minutes=3)):
    return fw(["record", "--experiment", "exp1", "--wake-id", wid, "--group", group, "--order", str(order),
               "--elapsed-s", "12.5", "--exit-code", str(rc)], now)


def full_wake(root, views=("long", "wait", "short"), wid="w1"):
    wake(root, wid)
    for i, (g, v) in enumerate(zip("ABC", views)):
        decide(wid, g, v)
        record(wid, g, i)


# ------------------------------------------------------------------ 哈希链
def test_chain_detects_edit_delete_insert(env):
    register(env)
    full_wake(env)
    with sqlite3.connect(env / "forward.sqlite") as db:
        with pytest.raises(sqlite3.IntegrityError, match="只能追加"):
            db.execute("UPDATE chain SET body='{}' WHERE seq=1")
        with pytest.raises(sqlite3.IntegrityError, match="只能追加"):
            db.execute("DELETE FROM chain WHERE seq=2")
    assert fw(["verify"], T0)["events"] == 5
    for attack in ("UPDATE chain SET body=replace(body,'long','short') WHERE kind='call'",
                   "DELETE FROM chain WHERE seq=3",
                   "INSERT INTO chain SELECT 99,at,kind,experiment,body,prev,hash||'x' FROM chain WHERE seq=5"):
        copy = env / "copy.sqlite"
        copy.write_bytes((env / "forward.sqlite").read_bytes())
        with sqlite3.connect(copy) as db:
            db.execute("DROP TRIGGER chain_no_update")
            db.execute("DROP TRIGGER chain_no_delete")
            db.execute(attack)
            db.execute(forward.SCHEMA[1])
            db.execute(forward.SCHEMA[2])
        with sqlite3.connect(copy) as db:
            db.row_factory = sqlite3.Row
            with pytest.raises(ValueError, match="哈希链"):
                forward.verify_chain(db)


def test_chain_requires_append_only_triggers(env):
    register(env)
    with sqlite3.connect(env / "forward.sqlite") as db:
        db.execute("DROP TRIGGER chain_no_delete")
    with pytest.raises(ValueError, match="只追加保护"):
        fw(["verify"], T0)


# ------------------------------------------------------------------ 登记
def test_register_freezes_config_and_rejects_duplicate(env):
    first = register(env)
    assert first["attempt"] == 1
    again = register(env)
    assert again["rejected"].startswith("配置哈希")
    renamed = register(env, config(name="exp2"))
    assert renamed["attempt"] == 2                               # 换名字也是新的尝试
    same_name = register(env, config(costs={"fee_pct": 0.06, "stop_slip_pct": 0.1}))
    assert same_name["rejected"] == "实验名已被使用"
    rep = fw(["report", "--experiment", "exp1"], T0)
    assert rep["attempts_total"] == 2 and rep["rejected_registrations"] == 2


@pytest.mark.parametrize("over,msg", [
    ({"confirm_pairs": [PAIR]}, "重叠"),
    ({"tf": ["1h"]}, "15m"),
    ({"groups": ["A", "B"]}, "groups"),
    ({"periods": {"observe": {"start": "2026-12-25T00:00:00+00:00", "end": "2026-12-26T00:00:00+00:00"},
                  "confirm": {"start": "2026-12-20T00:00:00+00:00", "end": "2027-01-01T00:00:00+00:00"},
                  "holdout": {"start": "2027-01-01T00:00:00+00:00", "end": "2027-01-08T00:00:00+00:00"}}}, "顺序"),
    ({"news": {"window_h": 72, "max_age_min": 30}}, "48"),
    ({"sim": {"max_hold_h": 72, "miss_move_pct": 3, "miss_window_h": 2}}, "sim"),
    ({"extra": 1}, "登记配置"),
])
def test_register_rejects_bad_config(env, over, msg):
    with pytest.raises(ValueError, match=msg):
        register(env, config(**over))


def test_register_must_precede_observation_period(env):
    with pytest.raises(ValueError, match="登记之后"):
        register(env, now=T0)


# ------------------------------------------------------------------ 三组快照
def test_three_snapshots_share_market_part(env):
    register(env)
    body = wake(env)
    assert body["news_event_count"] == 1 and body["period"] == "observe"
    recs = {g: market.run(Namespace(action="review", wake_id=f"w1-{g}"), T0, None)["records"][0]["snapshot"]
            for g in "ABC"}
    for k in ("frames", "derivs", "as_of", "captured_at", "pair", "venue"):
        assert market._json(recs["A"][k]) == market._json(recs["B"][k]) == market._json(recs["C"][k])
    assert recs["A"]["context"] is None and "research" not in recs["A"] and "research" not in recs["B"]
    assert recs["B"]["context"]["news_event_count"] == 1 == recs["C"]["context"]["news_event_count"]
    assert recs["C"]["sources"] == ["market", "derivs", "research"] and recs["B"]["sources"] == ["market", "derivs"]
    assert body["groups"] == {g: market._hash(recs[g]) for g in "ABC"}


def test_c_group_alone_gets_research(env):
    from test_v260_synthesis import report as add_report

    add_report(env, received=T0 - timedelta(days=1))
    register(env)
    wake(env)
    snaps = {g: market.run(Namespace(action="review", wake_id=f"w1-{g}"), T0, None)["records"][0]["snapshot"]
             for g in "ABC"}
    assert snaps["C"]["research"] and "research" not in snaps["A"] and "research" not in snaps["B"]
    decide("w1", "C", "wait")
    assert record("w1", "C", 0)["adopted"] == len(snaps["C"]["research"])


@pytest.mark.parametrize("case,msg", [
    ("stale_news", "新闻事件文件"), ("news_failed", "新闻事件文件"), ("off_schedule", "唤醒时间"),
    ("pair", "交易对"), ("before", "期间"), ("reuse", "已用过"), ("bad_id", "唤醒编号"),
])
def test_snapshot_refusals(env, case, msg):
    register(env)
    now, wid, pair = T0, "w1", PAIR
    if case == "stale_news":
        write_news(env, generated=T0 - timedelta(hours=2))
    elif case == "news_failed":
        write_news(env, ok=False)
    elif case == "off_schedule":
        now = T0 + timedelta(hours=1)
    elif case == "pair":
        pair = "CONF/USDT:USDT"                                   # 确认币观察期不唤醒
    elif case == "before":
        now = datetime(2026, 12, 17, 12, 1, tzinfo=timezone.utc)
    elif case == "reuse":
        wake(env)
    elif case == "bad_id":
        wid = "w-1"
    with pytest.raises(ValueError, match=msg):
        fw(["snapshot", "--experiment", "exp1", "--wake-id", wid, "--pair", pair, "--data-dir", str(env)], now)


# ------------------------------------------------------------------ 调用记录
def test_model_is_optional_and_then_only_recorded(env):
    """v2.107：模型由 agent 自己选。不登记模型时换模型照常计入，提示词版本仍然核对。"""
    cfg = config()
    del cfg["model"]
    register(env, cfg)
    wake(env)
    decide("w1", "A", "long", model="model-1")
    decide("w1", "B", "long", model="model-2")
    assert [record("w1", g, i)["status"] for i, g in enumerate("AB")] == ["ok", "ok"]


def test_failed_group_does_not_block_others_and_wake_is_incomplete(env):
    register(env)
    wake(env)
    decide("w1", "A", "long")
    record("w1", "A", 0)
    assert record("w1", "B", 1, rc=124)["status"] == "failed"
    decide("w1", "C", "wait", model="other-model")
    assert record("w1", "C", 2)["status"] == "mismatch"
    with pytest.raises(ValueError, match="已记录"):
        record("w1", "A", 0)
    fw(["settle", "--experiment", "exp1", "--data-dir", str(env)], T0 + timedelta(hours=8))
    sec = fw(["report", "--experiment", "exp1"], T0 + timedelta(hours=8))["sections"]["observe"]
    assert sec["incomplete_wakes"] == 1 and sec["complete_wakes"] == 0
    assert sec["groups"]["A"]["trades"] == 1 and sec["groups"]["B"]["failed"] == 1


# ------------------------------------------------------------------ 离线模拟（规则）
def bars(rows, start=T0.replace(minute=0)):
    return [(start + i * forward_sim.STEP, *r) for i, r in enumerate(rows)]


SNAP = {"as_of": T0.isoformat(), "frames": {"15m": {"close": 100.0}}}
COSTS = {"fee_pct": 0.05, "stop_slip_pct": 0.1}
SIM = {"max_hold_h": 2, "miss_move_pct": 3, "miss_window_h": 1, "extreme_quantile": 0.9}
FUND = [(T0.replace(hour=16, minute=0), 0.001)]


def long(**k):
    d = {"view": "long", "entry_zone": [99, 101], "entry_price": 100, "stop": 97, "invalidate": 96,
         "targets": [{"price": 104, "fraction": 0.5}, {"price": 106, "fraction": 0.5}],
         "valid_until": (T0 + timedelta(hours=1)).isoformat()}
    d.update(k)
    return d


def simulate(d, rows, funding=FUND, sim=SIM, costs=COSTS):
    return forward_sim.simulate(d, SNAP, T0 + timedelta(minutes=2), bars(rows), funding, costs, sim, timedelta(hours=8))


FLAT = (106, 106, 106, 106)


def test_sim_entry_targets_and_costs():
    r = simulate(long(), list(UP) + [FLAT] * 6)
    assert r["status"] == "closed" and r["wrong_direction"] is False
    assert r["gross_R"] == pytest.approx((0.5 * 4 + 0.5 * 6) / 3)
    fee = 0.0005 * (100 + 52 + 53) / 3
    assert r["fee_R"] == pytest.approx(fee) and r["slip_R"] == 0 and r["funding_R"] == 0
    assert r["net_R"] == pytest.approx(5 / 3 - fee) and r["net_R_2x"] == pytest.approx(5 / 3 - 2 * fee)


def test_sim_invalidation_checked_before_arming():
    r = simulate(long(), [(100, 100.5, 95, 100.5)] + [FLAT] * 6)
    assert r["status"] == "invalidated" and r["missed"] is True


def test_sim_needs_close_in_zone_then_next_bar_touch():
    # 收盘不在区间就不挂单，直到有效期结束也没成交 → 到期
    r = simulate(long(), [(102, 102.5, 101.5, 102)] * 8)
    assert r["status"] == "expired" and r["missed"] is False


def test_sim_same_bar_fill_and_stop_is_stop():
    r = simulate(long(), [(100, 100.5, 99.5, 100.5), (100.5, 100.6, 96.5, 98)] + [FLAT] * 6)
    assert r["status"] == "closed" and r["exits"][0]["kind"] == "stop" and r["wrong_direction"] is True
    assert r["slip_R"] == pytest.approx(0.001 * 97 / 3)
    assert r["gross_R"] == pytest.approx(-1)


def test_sim_same_bar_stop_and_target_is_stop():
    rows = [(100, 100.5, 99.5, 100.5), (100.5, 100.6, 99.8, 100.2), (100, 104.5, 96.9, 100)] + [FLAT] * 6
    r = simulate(long(), rows)
    assert [e["kind"] for e in r["exits"]] == ["stop"] and r["gross_R"] == pytest.approx(-1)


def test_sim_timeout_and_funding():
    rows = [(100, 100.5, 99.5, 100.5), (100.5, 100.6, 99.8, 100.2)] + [(101, 101.5, 100.5, 101)] * 10
    r = simulate(long(), rows, funding=[(T0.replace(minute=30), 0.001), (T0.replace(hour=16, minute=0), 0.0)])
    assert r["exits"][0]["kind"] == "timeout" and r["exits"][0]["price"] == 101
    assert r["funding_R"] == pytest.approx(0.001 * 100 / 3)       # 持有期间一次结算，多头付费


def test_sim_open_until_data_arrives_and_gap_refused():
    assert simulate(long(), list(UP[:2]))["status"] == "open"
    gap = bars([UP[0], UP[1]]) + [(T0.replace(minute=0) + 3 * forward_sim.STEP, *UP[2])]
    with pytest.raises(ValueError, match="缺 K 线"):
        forward_sim.simulate(long(), SNAP, T0, gap, FUND, COSTS, SIM, timedelta(hours=8))
    assert simulate(long(), list(UP) + [FLAT] * 6, funding=[])["status"] == "open"   # 资金费率未覆盖持仓期


def test_sim_wait_missed_opportunity():
    assert simulate({"view": "wait"}, list(UP) + [FLAT] * 6) == {
        "sim_version": forward_sim.VERSION, "view": "wait", "status": "wait", "missed": True}
    assert simulate({"view": "wait"}, [(100, 100.5, 99.5, 100)] * 8)["missed"] is False


# ------------------------------------------------------------------ 结算、报告、重放
def test_settle_report_and_replay(env):
    register(env)
    full_wake(env)
    later = T0 + timedelta(hours=8)
    out = fw(["settle", "--experiment", "exp1", "--data-dir", str(env)], later)
    assert out["settled"] == 3 and out["errors"] == []
    assert fw(["settle", "--experiment", "exp1", "--data-dir", str(env)], later)["settled"] == 0
    rep = fw(["report", "--experiment", "exp1"], later)
    sec = rep["sections"]["observe"]
    assert sec["complete_wakes"] == 1 and sec["criteria"] == "观察期只看结果，不判定"
    a, b, c = (sec["groups"][g] for g in "ABC")
    assert a["trades"] == 1 and a["mean_net_R"] > 1.5 and a["wrong_direction"] == 0
    assert b["trades"] == 0 and b["missed"] == 1 and b["decisions"]["wait"] == 1
    assert c["trades"] == 1 and c["wrong_direction"] == 1 and c["mean_net_R"] < -1
    assert sec["report_impact"]["c_vs_b_view_differs"] == 1
    assert rep["sections"]["confirm"]["sealed"] and rep["sections"]["holdout"]["sealed"]
    assert fw(["replay", "--experiment", "exp1", "--data-dir", str(env)], later)["mismatches"] == []
    # 数据被改过：重放结果不一致
    write_data(env, future=[UP[0], UP[1], (100.2, 103, 100.1, 102.9), UP[3]])
    bad = fw(["replay", "--experiment", "exp1", "--data-dir", str(env)], later)
    assert bad["checked"] == 3 and {m["group"] for m in bad["mismatches"]} >= {"A"}


def test_settle_skips_rows_with_missing_bars(env):
    register(env)
    full_wake(env)
    (env / f"{STEM}-8h-funding_rate.feather").unlink()
    out = fw(["settle", "--experiment", "exp1", "--data-dir", str(env)], T0 + timedelta(hours=8))
    assert out["settled"] == 0 and len(out["errors"]) == 3


def test_decision_tampered_in_observations_is_refused(env):
    register(env)
    full_wake(env)
    with sqlite3.connect(env / "观察.sqlite") as db:
        db.execute("UPDATE observations SET decision=replace(decision,'合成','改过') WHERE wake_id='w1-A'")
    out = fw(["settle", "--experiment", "exp1", "--data-dir", str(env)], T0 + timedelta(hours=8))
    assert any(e["group"] == "A" for e in out["errors"])


def test_holdout_opens_once_after_end(env):
    register(env)
    early = datetime(2027, 1, 5, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="尚未结束"):
        fw(["open-holdout", "--experiment", "exp1", "--data-dir", str(env)], early)
    after = datetime(2027, 1, 9, tzinfo=timezone.utc)
    assert fw(["report", "--experiment", "exp1"], after)["sections"]["holdout"]["sealed"]
    fw(["open-holdout", "--experiment", "exp1", "--data-dir", str(env)], after)
    with pytest.raises(ValueError, match="只能打开一次"):
        fw(["open-holdout", "--experiment", "exp1", "--data-dir", str(env)], after)
    rep = fw(["report", "--experiment", "exp1"], after)["sections"]
    assert "sealed" not in rep["holdout"] and "sealed" not in rep["confirm"]
    assert rep["holdout"]["criteria"]["A"]["verdict"] == "insufficient"


def test_criteria_are_conjunctive():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cr = config()["criteria"]

    def trades(rs, rs2=None):
        return [{"result": {"net_R": r, "net_R_2x": (rs2 or rs)[i],
                            "exit_at": (start + timedelta(days=i * 3)).isoformat()}} for i, r in enumerate(rs)]
    good = [1.0, 0.5, 0.8, 1.2, 0.6, 0.9, 0.7, 1.1, 0.4, 0.3]
    ok = forward._criteria(trades(good), start, cr)
    assert ok["pass"] is True and ok["verdict"] == "pass"
    costly = forward._criteria(trades(good, [-0.1] * 10), start, cr)
    assert costly["pass"] is False and costly["checks"]["cost_doubled_positive"]["pass"] is False
    assert forward._criteria(trades(good[:3]), start, cr)["verdict"] == "insufficient"
    late = forward._criteria(trades([-1, -1, -1, -1, -1, -1, -1, -1, 5, 6]), start, cr)
    assert late["checks"]["mean_net_R_positive"]["pass"] is True and late["pass"] is False


def test_forward_db_must_be_separate(env, monkeypatch):
    monkeypatch.setenv("S03_FORWARD_DB", str(env / "观察.sqlite"))
    with pytest.raises(ValueError, match="分开"):
        register(env)


def test_cli_reports_rejection_as_not_ok(env, capsys):
    register(env)
    path = env / "cfg.json"
    from unittest import mock
    with mock.patch.object(forward, "datetime") as dt:
        dt.now.return_value = REG
        assert cli.main(["forward", "register", "--config", str(path)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["executable"] is False and "rejected" in out


# ------------------------------------------------------------------ 唤醒脚本与部署
def _load(name):
    path = ROOT / "deploy/bin" / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class Result:
    def __init__(self, rc=0, out=None):
        self.returncode, self.stdout = rc, json.dumps(out or {"ok": True})


def test_forward_script_random_order_and_failure_isolated():
    m = _load("s03-hermes-forward")
    calls = []

    def run(cmd, **k):
        calls.append(cmd)
        if cmd[1:3] == ["forward", "status"]:
            return Result(out={"ok": True, "period": "observe", "on_schedule": True, "pairs": ["X/USDT:USDT"]})
        if cmd[0] == m.WAKE:
            return Result(1 if cmd[2].endswith("-B") else 0)
        if cmd[1:3] == ["forward", "record"]:
            rc = cmd[cmd.index("--exit-code") + 1]
            return Result(out={"ok": True, "status": "ok" if rc == "0" else "failed"})
        return Result()

    class Rng:
        def shuffle(self, x):
            x.reverse()
    rc = m.main(["exp1"], run=run, env={"S03_FORWARD_DATA_DIR": "/d"}, rng=Rng(),
                now=datetime(2026, 12, 18, 12, 1, tzinfo=timezone.utc))
    assert rc == 1
    wakes = [c[2] for c in calls if c[0] == m.WAKE]
    assert wakes == ["fw202612181201p00-C", "fw202612181201p00-B", "fw202612181201p00-A"]
    recs = [c for c in calls if c[1:3] == ["forward", "record"]]
    assert len(recs) == 3 and [r[r.index("--order") + 1] for r in recs] == ["0", "1", "2"]
    assert all("gate" not in c for c in calls)


def test_forward_script_updates_data_before_the_first_snapshot(tmp_path, capsys):
    """v2.108：以前没有任何一步更新行情，快照会因为 15 分钟 K 线过期被拒。"""
    m = _load("s03-hermes-forward")
    calls = []

    def run(cmd, **k):
        calls.append(cmd)
        if cmd[1:3] == ["forward", "status"]:
            return Result(out={"ok": True, "period": "observe", "on_schedule": True, "pairs": ["X/USDT:USDT"], "venue": "okx",
                               "tf": ["15m", "1h"], "format": "feather"})
        if cmd[1] == "download-data":
            assert Path(cmd[cmd.index("--userdir") + 1]).is_dir()
            return SimpleNamespace(returncode=2, stdout="", stderr="第一行\n交易所连不上")
        return Result(out={"ok": True, "status": "ok"})
    env = {"S03_FORWARD_DATA_DIR": str(tmp_path / "forward/futures")}
    assert m.main(["exp1"], run=run, env=env) == 0                       # 下载失败不中止，过旧的数据由快照拒绝
    kinds = [c[1] if c[1] == "download-data" else c[2] for c in calls]
    assert kinds[:3] == ["status", "download-data", "snapshot"] and "交易所连不上" in capsys.readouterr().out
    dl = calls[1]
    assert dl[dl.index("--exchange") + 1] == "okx" and dl[dl.index("--datadir") + 1] == str(tmp_path / "forward")
    calls.clear()
    m.main(["exp1"], run=run, env={**env, "S03_FORWARD_DOWNLOAD": "0"})
    assert not any(c[1] == "download-data" for c in calls)


def test_forward_script_skips_off_schedule():
    m = _load("s03-hermes-forward")
    calls = []

    def run(cmd, **k):
        calls.append(cmd)
        return Result(out={"ok": True, "period": None, "on_schedule": False, "pairs": []})
    assert m.main(["exp1"], run=run, env={"S03_FORWARD_DATA_DIR": "/d"}) == 0
    assert len(calls) == 1
    assert m.main(["exp1"], run=run, env={}) == 2


def test_timer_installed_not_enabled():
    install = (ROOT / "deploy/install.sh").read_text()
    assert "s03-hermes-forward" in install and "s03-wake-forward.timer" in install
    assert "enable --now s03-wake-forward.timer" not in install.replace("由你 systemctl enable --now s03-wake-forward.timer", "")
    svc = (ROOT / "deploy/hermes/systemd/s03-wake-forward.service").read_text()
    assert "s03-hermes-forward" in svc and "gate" not in svc
    assert "示例值" in (ROOT / "deploy/hermes/systemd/s03-wake-forward.timer").read_text()
