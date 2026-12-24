"""v2.99：交易理由跟踪（只出报告）。全部离线，子进程用假的。"""
from __future__ import annotations

import io
import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import test_v261_agent_plan as plan_env
from s03ft import cli, live, plan_execution, thesis as T
from test_v277_live import BTC, ETH, NOW, _load, bounds, con, data, enter, manage, rec, wake, write_bars  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
driver = _load("s03_hermes_thesis", "deploy/bin/s03-hermes-thesis")


@pytest.fixture
def book(tmp_path, con, data, monkeypatch):  # noqa: F811
    monkeypatch.setattr(live, "LIVE_DB", str(tmp_path / "shadow.sqlite"))
    monkeypatch.setattr(T, "DB", str(tmp_path / "thesis.sqlite"))
    b = bounds()
    assert rec(b, con, data, [enter()])["results"][0]["accepted"]
    db = T.connect()
    yield NS(db=db, con=con, data=data, b=b, dirs={"live": str(data), "plan": ""})
    db.close()


def later(book, closes, hours, pair=BTC):  # noqa: F811
    now = NOW + timedelta(hours=hours)
    write_bars(book.data, pair, "1h", [100.0] * 150 + closes, now.replace(minute=0))
    return now


def due(book, now=NOW):
    return T.due(book.db, ["live"], book.dirs, "feather", now)["positions"]


def judge(book, pid, verdict="valid", wake_id="t1", now=NOW, **kw):
    r = {"id": pid, "verdict": verdict, "reason": "快照仍支持", "evidence": ["snapshot a 1h close"], **kw}
    return T.record(book.db, {"wake_id": wake_id, "reviews": [r]}, book.dirs, "feather", now)["results"][0]


# ------------------------------------------------------------------ 记录
def test_due_lists_open_position_with_its_reason(book):
    p, = due(book)
    assert p["id"].startswith("live:") and p["thesis"] == "日线突破" and p["invalidation"] == "跌回区间"
    assert p["last_reviews"] == [] and p["facts"]["r_now"] is None          # 入场后还没有收盘的 K 线


def test_reason_is_fixed_at_first_sight(book):
    p, = due(book)
    d = json.loads(book.con.execute("select payload from decisions").fetchone()[0])
    book.con.execute("update decisions set payload = ?", (json.dumps({**d, "reason": "改写后的理由"}, ensure_ascii=False),))
    book.con.commit()
    assert due(book)[0]["thesis"] == "日线突破"
    judge(book, p["id"])
    for sql in ("update theses set data = '{}'", "delete from theses", "update reviews set verdict = 'valid'", "delete from reviews"):
        with pytest.raises(sqlite3.IntegrityError):
            book.db.execute(sql)


def test_pending_orders_are_not_tracked(book):
    r = rec(book.b, book.con, book.data, [enter(ETH, stop=48.0, order_type="limit", limit_price=49.0)], "w2")
    assert r["results"][0]["accepted"]
    assert len(due(book)) == 1


# ------------------------------------------------------------------ 事实
def test_facts_from_closed_bars_only(book):
    now = later(book, [102.0, 104.0, 101.0], 3)
    f = due(book, now)[0]["facts"]
    entry = book.con.execute("select entry_price from positions").fetchone()[0]
    risk = entry - 95.0
    assert f["price"] == 101.0 and f["r_now"] == pytest.approx((101 - entry) / risk, abs=1e-3)
    assert f["mfe_r"] == pytest.approx((104 * 1.001 - entry) / risk, abs=1e-3) and f["over_hold"] is False


def test_short_side_and_invalidate_price():
    import pandas as pd
    t0 = pd.Timestamp("2026-12-22T10:00Z")
    bars = pd.DataFrame({"open": 100.0, "high": [101, 103, 106.], "low": [97, 99, 100.], "close": [98, 102, 104.], "volume": 1.},
                        index=[t0 + pd.Timedelta(hours=i) for i in range(3)])
    p = {"entry_at": "2026-12-22T09:30:00+00:00", "entry_price": 100.0, "stop0": 105.0, "side": -1, "expected_hold_days": None,
         "invalidate_price": 103.0}
    now = (t0 + pd.Timedelta(hours=3)).to_pydatetime()
    f = T.facts(p, bars, now)
    assert (f["r_now"], f["mfe_r"], f["mae_r"]) == (-0.8, 0.6, -1.2)
    assert f["invalidate_hit_at"].startswith("2026-12-22T13:00")
    assert T.facts(p, bars, now - timedelta(minutes=1))["invalidate_hit_at"] is None      # 没收盘的不算
    assert T.facts(p, None, now)["r_now"] is None


def test_over_expected_hold(book):
    f = due(book, NOW + timedelta(days=3))[0]["facts"]
    assert f["over_hold"] and f["held_days"] == 3


# ------------------------------------------------------------------ 核对结论
def test_record_validates_each_review(book):
    pid = due(book)[0]["id"]
    assert judge(book, pid)["ok"]
    assert "已经记过" in judge(book, pid)["error"]
    assert judge(book, pid, wake_id="t2", verdict="invalid")["ok"]
    for kw in ({"verdict": "sell"}, {"reason": "a\nb"}, {"reason": ""}, {"evidence": []}, {"evidence": ["x" * 161]}, {"action": "exit"}):
        assert not judge(book, pid, wake_id="t3", **kw)["ok"], kw
    assert not judge(book, "live:" + "0" * 12, wake_id="t3")["ok"]
    assert not judge(book, "../x", wake_id="t3")["ok"]
    assert [r["verdict"] for r in due(book)[0]["last_reviews"]] == ["invalid", "valid"]
    with pytest.raises(ValueError):
        T.record(book.db, {"wake_id": "a b", "reviews": []}, book.dirs, "feather", NOW)


# ------------------------------------------------------------------ 报告
def report(book, now=NOW, kinds=("live",)):
    return T.report(book.db, list(kinds), book.dirs, "feather", now)


def test_report_flags_and_never_acts(book):
    pid = due(book)[0]["id"]
    assert T.attention(report(book)["positions"][0]) == []
    judge(book, pid, "invalid")
    r = report(book, NOW + timedelta(days=3))
    why = T.attention(r["positions"][0])
    assert len(why) == 2 and "已失效" in why[0] and "超过预计" in why[1]
    md = T.markdown(r)
    assert "请看" in md and "日线突破" in md and "没有触发任何下单" in md
    assert book.con.execute("select status from positions").fetchone()[0] == "open"


def test_ended_positions_keep_history_and_result(book):
    p, = due(book)
    judge(book, p["id"], "invalid")
    rec(book.b, book.con, book.data, [manage("exit", p["id"][5:])], "w9")
    r = report(book)
    assert r["positions"] == []
    e, = r["ended"]
    assert e["last_verdict"] == "invalid" and e["first_invalid_at"] and e["realized_r"] is not None
    assert "首次判为失效" in T.markdown(r)


def test_unreadable_source_is_not_treated_as_closed(book, monkeypatch):
    judge(book, due(book)[0]["id"])
    monkeypatch.setattr(T, "live_open", lambda: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    r = report(book)
    assert r["ended"] == [] and r["errors"] and "没有当作没有持仓" in T.markdown(r)


def test_no_shadow_ledger_means_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "LIVE_DB", str(tmp_path / "none.sqlite"))
    with closing(T.connect(tmp_path / "t.sqlite")) as db:
        assert T.due(db, ["live"], {}, "feather", NOW) == {"positions": [], "errors": []}


# ------------------------------------------------------------------ 交易计划
env = plan_env.env


def test_plan_theses_only_filled(env, monkeypatch, tmp_path):
    pid = plan_env.submit(env)
    assert env.service.handle({"op": "theses"}) == {"ok": True, "plans": []}
    assert not env.service.handle({"op": "theses", "x": 1})["ok"]
    with plan_execution._write(plan_env.NOW) as (db, at):
        plan_execution._move(db, pid, "filled", at)
    env.clock.now.return_value = plan_env.NOW
    monkeypatch.setattr(cli, "gate_call", lambda action, body=None, **k: env.service.handle(body))
    with closing(T.connect(tmp_path / "t.sqlite")) as db:
        got = T.due(db, ["plan"], {}, "csv", plan_env.NOW)
    p, = got["positions"]
    assert p["id"] == f"plan:{pid}" and p["thesis"] and p["invalidate_price"] == 98.5 and "98.5" in p["invalidation"]
    monkeypatch.setattr(cli, "gate_call", lambda *a, **k: {"ok": False, "error": "代理不可用"})
    assert T.open_positions(["plan"]) == ([], ["交易计划：代理不可用"])


# ------------------------------------------------------------------ 命令行与唤醒脚本
def test_cli_roundtrip(book, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("S03_LIVE_NOW", NOW.isoformat())
    base = ["--kinds", "live", "--live-data-dir", str(book.data)]
    assert cli.main(["thesis", "due", *base]) == 0
    pid = json.loads(capsys.readouterr().out)["positions"][0]["id"]
    body = {"wake_id": "t1", "reviews": [{"id": pid, "verdict": "weakened", "reason": "动能变弱", "evidence": ["a"]}]}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(body)))
    assert cli.main(["thesis", "record", *base]) == 0
    capsys.readouterr()
    out = tmp_path / "r" / "x.md"
    assert cli.main(["thesis", "report", *base, "--out", str(out), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["attention"] == [pid] and "变弱" in out.read_text("utf-8")


POS = {"id": "live:" + "a" * 12, "kind": "live", "pair": BTC}
GOOD = {"id": POS["id"], "verdict": "invalid", "reason": "跌回区间", "evidence": ["x"]}


def drive(tmp_path, reviews=None, attention=(POS["id"],), positions=(POS,), errors=(), snap_ok=True, **env_kw):
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        if cmd[0] == driver.WAKE:
            body = json.loads(kw["input"])
            got = {"wake_id": body["wake_id"], "reviews": [GOOD] if reviews is None else reviews}
            return NS(returncode=0, stdout=json.dumps(got), stderr="")
        out = {"ok": True}
        if cmd[1:3] == ["live", "bounds"]:
            out["bounds"] = {"exchange": "okx"}
        elif cmd[1:3] == ["thesis", "due"]:
            out.update(positions=list(positions), errors=list(errors))
        elif cmd[1:3] == ["market", "snapshot"]:
            out.update(ok=snap_ok, snapshot_id="s", snapshot={})
        elif cmd[1:3] == ["thesis", "record"]:
            out["results"] = [{"ok": True}]
        elif cmd[1:3] == ["thesis", "report"]:
            out.update(attention=list(attention), markdown="报告")
        return NS(returncode=0, stdout=json.dumps(out), stderr="")
    e = {"S03_LIVE_DATA_DIR": "/d", "S03_THESIS_LOG": str(tmp_path / "log"), "S03_THESIS_REPORT_DIR": str(tmp_path),
         "S03_HERMES_DELIVER": "telegram", **env_kw}
    rc = driver.main(["review"], run=run, env=e, now=lambda: NOW, clock=lambda: 0.0)
    return rc, [c[0][1:3] for c in calls], calls


def test_driver_flow_only_reports(tmp_path):
    rc, names, _ = drive(tmp_path)
    assert rc == 0
    assert names == [["live", "bounds"], ["thesis", "due"], ["market", "snapshot"], ["s03-thesis-reviewer", "review"],
                     ["thesis", "record"], ["thesis", "report"], ["send", "--to"]]


def test_driver_quiet_when_nothing_needs_attention(tmp_path):
    assert ["send", "--to"] not in drive(tmp_path, attention=())[1]
    rc, names, _ = drive(tmp_path, positions=())
    assert rc == 0 and names == [["live", "bounds"], ["thesis", "due"]]


@pytest.mark.parametrize("reviews", [[{**GOOD, "id": "live:" + "b" * 12}], [{**GOOD, "id": ["x"]}], [GOOD, GOOD], ["x"], "x"])
def test_driver_rejects_bad_output_but_still_reports(tmp_path, reviews):
    rc, names, _ = drive(tmp_path, reviews)
    assert rc == 1 and ["thesis", "record"] not in names and ["thesis", "report"] in names


def test_driver_skips_review_without_snapshot(tmp_path):
    rc, names, _ = drive(tmp_path, snap_ok=False)
    assert rc == 1 and ["s03-thesis-reviewer", "review"] not in names and ["thesis", "report"] in names


def test_driver_bad_settings(tmp_path):
    assert drive(tmp_path, S03_THESIS_KINDS="live bot")[0] == 1
    assert drive(tmp_path, S03_LIVE_DATA_DIR="")[0] == 1
    assert driver.main(["trade"]) == 2


def test_wake_role_has_no_tools(tmp_path, capsys):
    roles = tmp_path / "roles"
    roles.mkdir()
    (roles / "s03-thesis-reviewer.md").write_text("核对说明", "utf-8")
    seen = []

    def run(cmd, **kw):
        seen.append((cmd, kw))
        return NS(returncode=0, stdout='{"wake_id": "t", "reviews": []}', stderr="")
    e = {"S03_HERMES_WORKDIR": str(tmp_path), "S03_ROLES_DIR": str(roles), "S03_HERMES_DELIVER": "telegram"}
    assert wake.main(["s03-thesis-reviewer", "review"], env=e, run=run, stdin=io.StringIO('{"mode": "review", "wake_id": "t"}')) == 0
    (cmd, kw), = seen                                                   # 只有一次调用，不外发
    assert cmd[cmd.index("--toolsets") + 1] == "delegation" and "核对说明" in kw["input"]


def test_nothing_that_trades_reads_the_thesis_book():
    for p in ("user_data/strategies/AgentLive.py", "user_data/strategies/AgentPlan.py", "s03ft/live_order.py", "s03ft/live_risk.py",
              "s03ft/live_guard.py", "monitor/live_gate.py", "monitor/agent_policy.py"):
        assert "thesis.sqlite" not in (ROOT / p).read_text("utf-8") and "import thesis" not in (ROOT / p).read_text("utf-8")
    src = (ROOT / "deploy/bin/s03-hermes-thesis").read_text("utf-8")
    for word in ("live-order", '"gate"', "tighten", '"exit"', "force"):
        assert word not in src
    inst = (ROOT / "deploy/install.sh").read_text("utf-8")
    assert "s03-hermes-thesis" in inst and "enable --now s03-wake-thesis" not in inst
