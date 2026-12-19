"""本地离线计划簿。只消费已确认的前向观察，状态事件不具备下单能力。"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from argparse import Namespace
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from s03ft import market

# 额度在计划创建时占用一次，部分成交、撤单在途、状态不明和持仓均保守地全额占用。
FINAL = {"cancelled", "expired", "invalidated", "closed"}
IN_FLIGHT = {"pending", "partial", "cancelling", "unknown"}
EVENTS = ("placed", "partial", "timeout", "unknown", "empty", "filled", "closed")
SCHEMA = (
    """CREATE TABLE budget(singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        total INTEGER NOT NULL, per_plan INTEGER NOT NULL CHECK(per_plan>0 AND per_plan<=total))""",
    """CREATE TABLE plans(
        id TEXT PRIMARY KEY, snapshot_id TEXT UNIQUE NOT NULL, wake_id TEXT NOT NULL,
        venue TEXT NOT NULL, pair TEXT NOT NULL, units INTEGER NOT NULL CHECK(units>0),
        source TEXT NOT NULL, expires TEXT NOT NULL, updated TEXT NOT NULL,
        state TEXT NOT NULL, active INTEGER NOT NULL, order_id TEXT,
        partial INTEGER NOT NULL DEFAULT 0, cancel_to TEXT,
        CHECK(active=(state NOT IN ('cancelled','expired','invalidated','closed'))))""",
    "CREATE UNIQUE INDEX one_active ON plans(venue,pair) WHERE active=1",
    """CREATE TABLE events(
        seq INTEGER PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES plans(id), at TEXT NOT NULL,
        event_id TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, request TEXT NOT NULL,
        old_state TEXT, new_state TEXT NOT NULL, order_id TEXT,
        partial INTEGER NOT NULL, cancel_to TEXT)""",
    "CREATE UNIQUE INDEX unique_attempt ON events(order_id) WHERE kind='placed'",
    "CREATE INDEX plan_history ON events(plan_id,seq)",
)


def _stamp(d):
    return d.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _identifier(s):
    if not isinstance(s, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", s):
        raise ValueError("编号须为 1–96 位字母、数字、下划线或短横线")
    return s


def _units(v):
    if type(v) is not int or not 0 < v <= 2**63 - 1:
        raise ValueError("实验额度须为正整数")
    return v


def _source(wake, sid, now):
    # 与 market review 共用校验；不允许任意传入计划 JSON 或改动观察库。
    report = market.run(Namespace(action="review", wake_id=wake), now, None)
    src = next((r for r in report["records"] if r["snapshot_id"] == sid), None)
    if not src or not src["decision"]:
        raise ValueError("找不到对应的已归档判断")
    snap, decision = src["snapshot"], src["decision"]
    if any(x["mode"] != "forward" or x["executable"] is not False for x in (snap, decision)):
        raise ValueError("仅接受前向观察，不得导入回放")
    if not market._utc(snap["as_of"]) <= market._utc(decision["recorded_at"]) <= now:
        raise ValueError("观察时间顺序异常")
    d = decision["input"]
    if d["view"] not in ("long", "short"):
        raise ValueError("观望不能生成计划")
    market.validate(d, snap, now)
    return src


def _source_record(p):
    src = json.loads(p["source"])
    snap, decision = src["snapshot"], src["decision"]
    if (market._hash(snap) != p["snapshot_id"] or market._hash(decision) != p["id"]
            or src["snapshot_id"] != p["snapshot_id"]
            or decision["input"]["snapshot_id"] != p["snapshot_id"] or src["decision_hash"] != p["id"]
            or (snap["wake_id"], snap["venue"], snap["pair"]) != (p["wake_id"], p["venue"], p["pair"])
            or _stamp(market._utc(decision["input"]["valid_until"])) != p["expires"]):
        raise ValueError("计划数据与来源不一致")
    return src


def _plan(db, pid):
    row = db.execute("SELECT * FROM plans WHERE id=?", (pid,)).fetchone()
    if row is None:
        raise ValueError("未知计划")
    _source_record(row)
    return dict(row)


def _budget(db):
    row = db.execute("SELECT total,per_plan FROM budget WHERE singleton=1").fetchone()
    if row is None:
        raise ValueError("尚未设置实验额度")
    used = db.execute("SELECT COALESCE(SUM(units),0) FROM plans WHERE active=1").fetchone()[0]
    return {**dict(row), "reserved": used, "available": row["total"] - used}


def _record(db, plan, at, eid, request, state):
    old = plan.get("state")
    db.execute("""UPDATE plans SET state=?,active=?,updated=?,order_id=?,partial=?,cancel_to=? WHERE id=?""",
               (state, state not in FINAL, at, plan.get("order_id"), plan.get("partial", 0),
                plan.get("cancel_to"), plan["id"]))
    db.execute("""INSERT INTO events(plan_id,at,event_id,kind,request,old_state,new_state,order_id,partial,cancel_to)
                  VALUES (?,?,?,?,?,?,?,?,?,?)""",
               (plan["id"], at, eid, request["kind"], market._json(request), old, state, plan.get("order_id"),
                plan.get("partial", 0), plan.get("cancel_to")))


def _stop(plan, target):
    if plan["state"] == "waiting":
        return target
    if plan["state"] not in IN_FLIGHT:
        raise ValueError("已成交或终态计划不能取消")
    if plan.get("cancel_to") in (None, "waiting"):
        plan["cancel_to"] = target
    return "unknown" if plan["state"] == "unknown" else "cancelling"


def _expire(db, at):
    due = db.execute("""SELECT * FROM plans WHERE active=1 AND state!='filled' AND expires<=?
                        AND (cancel_to IS NULL OR cancel_to='waiting')""", (at,)).fetchall()
    for row in due:
        _source_record(row)
        p = dict(row)
        _record(db, p, at, "expiry:" + p["id"], {"kind": "expire"}, _stop(p, "expired"))


def _check_inflight(db):
    if db.execute("SELECT 1 FROM plans WHERE state IN ('partial','unknown','cancelling')").fetchone():
        raise ValueError("部分成交、撤单或状态不明尚未核对，暂停新增风险")


def _submit(db, a, now, at):
    sid, wake, units = _identifier(a.snapshot_id), _identifier(a.wake_id), _units(a.units)
    existing = db.execute("SELECT * FROM plans WHERE snapshot_id=?", (sid,)).fetchone()
    if existing:
        if (existing["units"], existing["wake_id"]) != (units, wake):
            raise ValueError("重复快照的提交参数不一致")
        return existing["id"], True
    _check_inflight(db)
    src = _source(wake, sid, now)
    snap, decision = src["snapshot"], src["decision"]
    pid = src["decision_hash"]
    limit = _budget(db)
    if units > min(limit["per_plan"], limit["available"]):
        raise ValueError("超出单份或剩余实验额度")
    if db.execute("SELECT 1 FROM plans WHERE venue=? AND pair=? AND active=1",
                  (snap["venue"], snap["pair"])).fetchone():
        raise ValueError("同一来源和合约已有活动计划")
    expiry = _stamp(market._utc(decision["input"]["valid_until"]))
    db.execute("""INSERT INTO plans(id,snapshot_id,wake_id,venue,pair,units,source,expires,updated,state,active)
                  VALUES (?,?,?,?,?,?,?,?,?,'waiting',1)""",
               (pid, sid, wake, snap["venue"], snap["pair"], units, market._json(src), expiry, at))
    _record(db, {"id": pid}, at, "submit:" + pid, {"kind": "submit", "units": units}, "waiting")
    return pid, False


def _transition(p, req):
    kind, old = req["kind"], p["state"]
    if old in FINAL or (old == "filled" and kind != "closed"):
        raise ValueError("当前状态不允许该事件")
    if kind == "cancel":
        return _stop(p, "cancelled")
    if kind in ("price", "placed"):
        if kind == "placed" and old != "waiting":
            raise ValueError("只有待触发计划能登记离线挂单")
        d = json.loads(p["source"])["decision"]["input"]
        price = market._number(req["price"])
        if price <= 0:
            raise ValueError("价格必须为正数")
        invalid = price <= d["invalidate"] if d["view"] == "long" else price >= d["invalidate"]
        if invalid:
            return _stop(p, "invalidated")
        if kind == "price":
            return old
        if not d["entry_zone"][0] <= price <= d["entry_zone"][1]:
            raise ValueError("须在待触发状态且价格位于入场区间")
        p["order_id"] = req["order_id"]
        return "pending"
    if not p["order_id"] or p["order_id"] != req["order_id"]:
        raise ValueError("事件不属于当前挂单尝试")
    if old == "filled" and kind == "closed":
        return "closed"
    if old not in IN_FLIGHT:
        raise ValueError("无可核对的挂单")
    if kind == "unknown":
        return "unknown"
    if kind == "partial":
        p["partial"] = 1
        return old if old in ("unknown", "cancelling") else "partial"
    if kind == "timeout" and old in ("pending", "partial"):
        return _stop(p, "waiting")
    if kind == "empty" and old in ("cancelling", "unknown") and not p["partial"]:
        # 只有确认零成交且原订单已撤，才允许下次使用新编号重新挂单。
        state = p["cancel_to"] or "waiting"
        p["cancel_to"] = None
        if state == "waiting":
            p["order_id"] = None
        return state
    if kind == "filled":
        # 已确认成交且没有在途余单，包括撤单期间成交和部分成交后余单已撤。
        p["cancel_to"] = None
        return "filled"
    raise ValueError("事件与计划状态不符")


def _event(db, a, at):
    pid, eid = _identifier(a.plan_id), _identifier(a.event_id)
    kind = a.kind if a.action == "simulate" else a.action
    req = {"kind": kind}
    if kind in EVENTS:
        req["order_id"] = _identifier(a.order_id)
    if kind in ("placed", "price"):
        req["price"] = a.price
    elif getattr(a, "price", None) is not None:
        raise ValueError("此事件不接受价格")
    previous = db.execute("SELECT plan_id,request FROM events WHERE event_id=?", (eid,)).fetchone()
    if previous:
        if previous["plan_id"] != pid or previous["request"] != market._json(req):
            raise ValueError("事件编号冲突")
        return pid, True
    p = _plan(db, pid)
    if kind == "placed" and db.execute("SELECT 1 FROM events WHERE kind='placed' AND order_id=?",
                                       (req["order_id"],)).fetchone():
        raise ValueError("挂单尝试编号已用过")
    new = _transition(p, req)
    if kind == "placed" and new == "pending":
        _check_inflight(db)
    _record(db, p, at, eid, req, new)
    return pid, False


def _summary(p):
    details = json.loads(p["source"])["decision"]["input"]
    return {**{k: v for k, v in p.items() if k != "source"},
            "side": details["view"], "entry_zone": details["entry_zone"],
            "entry_price": details["entry_price"], "executable": False}


def _verify_state(db):
    """恢复前先比对日志和计划状态，不能依靠失配的记录释放额度。"""
    mismatch = db.execute("""SELECT p.id FROM plans p LEFT JOIN events e
        ON e.seq=(SELECT MAX(seq) FROM events WHERE plan_id=p.id)
        WHERE p.state IS NOT e.new_state OR p.updated IS NOT e.at OR p.order_id IS NOT e.order_id
           OR p.partial IS NOT e.partial OR p.cancel_to IS NOT e.cancel_to
           OR p.units IS NOT (SELECT json_extract(request,'$.units') FROM events
                              WHERE plan_id=p.id AND kind='submit') LIMIT 1""").fetchone()
    if mismatch or _budget(db)["available"] < 0:
        raise ValueError("计划、额度与事件记录不一致，须人工核对")


def _open(path, init):
    if init:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = "rwc" if init else "rw"
    return sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=10)


def run(a, now=None):
    # 单独的实验文件。没有网络连接、交易配置、下单接口或监控写权限。
    default = Path.home() / ".local/state/s03/plans.sqlite"
    path = Path(os.environ.get("S03_PLANS_DB", default)).resolve()
    obs = Path(os.environ.get("S03_OBSERVATIONS_DB", default.with_name("observations.sqlite"))).resolve()
    if path == obs:
        raise ValueError("计划库必须与观察库分开")
    init = a.action == "init"
    with closing(_open(path, init)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if init:
                if tables:
                    raise ValueError("只允许初始化空库，不能重设预算")
                if _units(a.per_plan) > _units(a.total):
                    raise ValueError("单份上限不能超过总额")
                for sql in SCHEMA:
                    db.execute(sql)
                db.execute("INSERT INTO budget VALUES(1,?,?)", (a.total, a.per_plan))
                return {"budget": _budget(db)}
            if tables != {"plans", "events", "budget"}:
                raise ValueError("不是本地计划库")
            _verify_state(db)
            # 到期处理即使后续请求被拒也要持久化。
            current = now or datetime.now(timezone.utc)
            at = _stamp(current)
            last = db.execute("SELECT at FROM events ORDER BY seq DESC LIMIT 1").fetchone()
            if last and at < last["at"]:
                raise ValueError("检测到时钟回退，需人工核对")
            _expire(db, at)
            db.execute("SAVEPOINT request")
            try:
                return _dispatch(db, a, current, at)
            except (ValueError, KeyError, OverflowError, TypeError):
                db.execute("ROLLBACK TO request")
                db.commit()  # 只保留到期检查结果
                raise


def _dispatch(db, a, current, at):
    if a.action in ("list", "recover"):
        plans = []
        for row in db.execute("SELECT * FROM plans ORDER BY rowid"):
            _source_record(row)
            plans.append(_summary(dict(row)))
        return {"plans": plans, "budget": _budget(db),
                "reconcile": [p["id"] for p in plans if p["state"] in IN_FLIGHT or p["state"] == "filled"]}
    if a.action == "show":
        p = _plan(db, _identifier(a.plan_id))
        events = [dict(r) for r in db.execute("SELECT * FROM events WHERE plan_id=? ORDER BY seq", (p["id"],))]
        for ev in events:
            ev["request"] = json.loads(ev["request"])
        return {"plan": _summary(p), "source": json.loads(p["source"]), "events": events, "budget": _budget(db)}
    if a.action == "submit":
        pid, duplicate = _submit(db, a, current, at)
    else:
        pid, duplicate = _event(db, a, at)
    return {"plan": _summary(_plan(db, pid)), "duplicate": duplicate, "budget": _budget(db)}


def add_parser(sub, emit):
    def command(a):
        try:
            result = run(a)
            return emit({"ok": True, "executable": False, **result}, True)
        except (ValueError, TypeError, KeyError, OverflowError, OSError, sqlite3.Error) as exc:
            error = str(exc) if type(exc) is ValueError else type(exc).__name__
            return emit({"ok": False, "executable": False, "error": error}, True)

    p = sub.add_parser("plan", help="仅管理本地离线计划，不生成订单")
    p.set_defaults(fn=command)
    actions = p.add_subparsers(dest="action", required=True)
    init = actions.add_parser("init", help="初始化独立实验预算，单位为整数")
    init.add_argument("--total", type=int, required=True)
    init.add_argument("--per-plan", type=int, required=True)
    submit = actions.add_parser("submit", help="导入前向方向性判断")
    submit.add_argument("--wake-id", required=True)
    submit.add_argument("--snapshot-id", required=True)
    submit.add_argument("--units", required=True, type=int)
    actions.add_parser("list")
    actions.add_parser("recover", help="检查到期并列出需要人工核对的计划")
    for name in ("show", "cancel", "price", "simulate"):
        cmd = actions.add_parser(name)
        cmd.add_argument("--plan-id", required=True)
        if name != "show":
            cmd.add_argument("--event-id", required=True)
        if name == "price":
            cmd.add_argument("--price", required=True, type=float)
        if name == "simulate":
            cmd.add_argument("kind", choices=EVENTS)
            cmd.add_argument("--order-id", required=True)
            cmd.add_argument("--price", type=float)
