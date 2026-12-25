"""独立官方模拟计划。只读新鲜前向观察，不读写实验计划簿。"""
from __future__ import annotations

import json
import math
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from s03ft import live_order, market, plans, testnet

ROOT = Path("/var/lib/s03-ft-agent")
ADMIN = Path("/etc/s03/agent-plan")
HOLD = Path("/etc/s03/agent-hold")
BOT = "s03-freqtrade-agent"
FIELDS = {"enabled", "exchange", "pairs", "allowed_sources", "authorized_from", "max_daily", "max_active",
          "max_valid_minutes", "max_zone_pct", "min_first_r", "max_quote_age_s"}


def _protected(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("授权文件须由 root 持有且其他用户不可写")
    return path.read_text("utf-8")


def _json(path):
    return json.loads(path.read_text("utf-8"), object_pairs_hook=market._unique)


def policy(now, reducing=False):
    """代理与策略独立读取。请求不能指定权限路径、额度或交易环境。
    reducing（v2.102，用户决定 2026-12-25）：撤单和平仓只减少风险，监控过期或设了 agent-hold 时仍然接受；
    开仓和收紧止损照旧拒绝。档位、授权文件、授权起点和总开关的检查不变。"""
    if _protected(ADMIN / "agent-level").strip() != "1.5":
        raise ValueError("计划权限未开启")
    cfg = json.loads(_protected(ADMIN / "policy.json"), object_pairs_hook=market._unique)
    if not isinstance(cfg, dict) or set(cfg) != FIELDS or cfg["enabled"] is not True:
        raise ValueError("缺少独立计划授权")
    if cfg["exchange"] not in testnet.EXCHANGES:
        raise ValueError("模拟交易所未指定")
    allowed = cfg["allowed_sources"]
    if not isinstance(allowed, list) or "market" not in allowed or not set(allowed) <= set(market.SOURCES):
        raise ValueError("授权必须列出允许的数据来源")
    pairs = cfg["pairs"]
    if not isinstance(pairs, list) or not pairs or not all(type(p) is str and p for p in pairs):
        raise ValueError("必须指定允许的合约")
    for key in ("max_daily", "max_active", "max_valid_minutes"):
        if type(cfg[key]) is not int or cfg[key] <= 0:
            raise ValueError("计划数量和有效期上限须为正整数")
    for key in ("max_zone_pct", "min_first_r", "max_quote_age_s"):
        if market._number(cfg[key]) <= 0:
            raise ValueError("计划价格和时效限制须为正数")
    if now < market._utc(cfg["authorized_from"]):
        raise ValueError("授权尚未生效")
    if not reducing:
        try:
            HOLD.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("已暂停 Agent 操作")
        health = _json(ROOT / "alerts.health.json")
        if not market._number(health["checked"]) <= now.timestamp() < market._number(health["expires"]):
            raise ValueError("独立监控未就绪或已过期")
    kill = _json(ROOT / "user_data/fw_kill.json")
    if (kill.get("killed", False) is not False or kill.get("day") != plans._stamp(now)[:10]
            or market._number(kill["start_equity"]) <= 0):
        raise ValueError("总开关阻止操作")
    return cfg


def invalid(d, price):
    return price <= d["invalidate"] if d["view"] == "long" else price >= d["invalidate"]


def in_zone(d, price):
    lo, hi = d["entry_zone"]
    return math.isfinite(price) and lo <= price <= hi


def validate_source(src, cfg, now):
    snap, d = src["snapshot"], src["decision"]["input"]
    if snap["version"] == market.VERSION:
        sources = ["market"]
    elif snap["version"] == market.VERSION_SYNTH:
        sources = snap["sources"]
    else:
        raise ValueError("未知快照版本")
    if "market" not in sources or not set(sources) <= set(cfg["allowed_sources"]):
        raise ValueError("判断包含未授权数据来源")
    if (snap["venue"] != cfg["exchange"] or snap["pair"] not in cfg["pairs"]
            or market._utc(snap["as_of"]) < market._utc(cfg["authorized_from"])
            or snap["captured_at"] != snap["as_of"] or "15m" not in snap["frames"]):
        raise ValueError("快照不在授权范围内")
    if (market._utc(d["valid_until"]) - now).total_seconds() > cfg["max_valid_minutes"] * 60:
        raise ValueError("有效期超过授权上限")
    lo, hi = d["entry_zone"]
    ref = market._number(snap["frames"]["15m"]["close"])
    if ref <= 0 or invalid(d, ref) or (hi - lo) * 100 > cfg["max_zone_pct"] * ref:
        raise ValueError("快照已失效或入场区间过宽")
    entry, stop = d["entry_price"], d["stop"]
    if not (stop < lo if d["view"] == "long" else stop > hi):
        raise ValueError("止损必须在整个区间的保护侧")
    if abs(d["targets"][0]["price"] - entry) < cfg["min_first_r"] * abs(entry - stop):
        raise ValueError("第一目标毛盈亏比不足")


def quote(ticker, pair, now, cfg):
    price = market._number(ticker["last"])
    age = now.timestamp() - market._number(ticker["timestamp"]) / 1000
    if ticker.get("symbol") != pair or price <= 0 or not 0 <= age <= cfg["max_quote_age_s"]:
        raise ValueError("报价标的不符、价格无效、过期或来自未来")
    return price


def init_book():
    """只供管理员初始化。交易过程中绝不自动重建空库。"""
    path = ROOT / "execution.sqlite"
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        CREATE TABLE execution(
          id TEXT PRIMARY KEY, snapshot TEXT NOT NULL UNIQUE, pair TEXT NOT NULL,
          source TEXT NOT NULL, policy_hash TEXT NOT NULL, submitted TEXT NOT NULL,
          expires TEXT NOT NULL, state TEXT NOT NULL, updated TEXT NOT NULL);
        CREATE UNIQUE INDEX one_active_pair ON execution(pair)
          WHERE state IN ('waiting','claimed','cancelling','filled');
        CREATE TABLE audit(
          seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at TEXT NOT NULL, state TEXT NOT NULL);
        CREATE INDEX history ON audit(id,seq);
        CREATE UNIQUE INDEX one_attempt ON audit(id) WHERE state='claimed';
        """ + live_order.LOST_SCHEMA)


@contextmanager
def _write(now):
    path = ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        # v2.61 没有请求参数。仅在首次升级时标记历史占用，不自动重建丢失的记录。
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.execute("""CREATE TABLE order_history(
                seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at TEXT NOT NULL, phase TEXT NOT NULL,
                detail TEXT NOT NULL)""")
            db.execute("CREATE INDEX order_lookup ON order_history(id,seq)")
            db.execute("CREATE TABLE entry_request(id TEXT PRIMARY KEY, tag TEXT, amount REAL, rate REAL)")
            db.execute("INSERT INTO entry_request(id) SELECT id FROM audit WHERE state='claimed'")
            db.execute("PRAGMA user_version=1")
            version = 1
        if version == 1:
            # v2.65：成交后管理请求（收紧止损、请求平仓）与策略的执行结果，只追加。
            for sql in MANAGE_SCHEMA:
                db.execute(sql)
            db.execute("PRAGMA user_version=2")
        elif version != 2:
            raise ValueError("未知执行库版本")
        if not live_order._has_table(db, "lost_entry"):        # v2.95 之前建的库：只补这一张表，版本号不变
            for sql in live_order._statements(live_order.LOST_SCHEMA):
                db.execute(sql)
        at = plans._stamp(now)
        last = db.execute("""SELECT max(at) FROM (
            SELECT at FROM audit WHERE seq=(SELECT max(seq) FROM audit)
            UNION ALL SELECT at FROM order_history WHERE seq=(SELECT max(seq) FROM order_history))""").fetchone()
        if last[0] and last[0] > at:
            raise ValueError("时钟回退，需核对执行库")
        mismatch = db.execute("""SELECT 1 FROM execution p LEFT JOIN audit a
            ON a.seq=(SELECT MAX(seq) FROM audit WHERE id=p.id)
            WHERE p.state IS NOT a.state OR p.updated IS NOT a.at LIMIT 1""").fetchone()
        if mismatch:
            raise ValueError("执行记录与审计不一致，须人工核对")
        for row in db.execute("SELECT id FROM execution WHERE state='waiting' AND expires<=?", (at,)).fetchall():
            _move(db, row["id"], "expired", at)
        yield db, at


MANAGE_KINDS = ("tighten", "exit")
MANAGE_SCHEMA = (
    """CREATE TABLE manage_request(
        seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('tighten','exit')),
        wake_id TEXT NOT NULL, stop REAL, UNIQUE(id, kind, wake_id))""",
    "CREATE UNIQUE INDEX one_exit ON manage_request(id) WHERE kind='exit'",
    """CREATE TABLE manage_outcome(
        seq INTEGER PRIMARY KEY REFERENCES manage_request(seq), at TEXT NOT NULL, outcome TEXT NOT NULL)""",
    "CREATE TRIGGER manage_request_fixed BEFORE UPDATE ON manage_request BEGIN SELECT RAISE(ABORT, '请求只能追加'); END",
    "CREATE TRIGGER manage_request_kept BEFORE DELETE ON manage_request BEGIN SELECT RAISE(ABORT, '请求只能追加'); END",
    "CREATE TRIGGER manage_outcome_fixed BEFORE UPDATE ON manage_outcome BEGIN SELECT RAISE(ABORT, '结果只能追加'); END",
    "CREATE TRIGGER manage_outcome_kept BEFORE DELETE ON manage_outcome BEGIN SELECT RAISE(ABORT, '结果只能追加'); END",
)


def _move(db, pid, state, at):
    db.execute("UPDATE execution SET state=?,updated=? WHERE id=?", (state, at, pid))
    db.execute("INSERT INTO audit(id,at,state) VALUES(?,?,?)", (pid, at, state))


def _read(row):
    src = json.loads(row["source"])
    decision, snap = src["decision"], src["snapshot"]
    d = decision["input"]
    if (market._hash(decision) != row["id"] or market._hash(snap) != row["snapshot"]
            or d["snapshot_id"] != row["snapshot"] or snap["pair"] != row["pair"]
            or plans._stamp(market._utc(d["valid_until"])) != row["expires"]):
        raise ValueError("执行计划损坏")
    return d


def submit(wake, sid, now, cfg):
    src = plans._source(plans._identifier(wake), plans._identifier(sid), now)
    validate_source(src, cfg, now)
    pid, pair = src["decision_hash"], src["snapshot"]["pair"]
    expires = plans._stamp(market._utc(src["decision"]["input"]["valid_until"]))
    with _write(now) as (db, at):
        if cfg != policy(now):
            raise ValueError("授权已变更")
        if live_order._lost_halted(db, now):
            raise ValueError(live_order.LOST_HALT)
        old = db.execute("SELECT * FROM execution WHERE snapshot=?", (sid,)).fetchone()
        if old:
            _read(old)
            if old["id"] != pid or old["policy_hash"] != market._hash(cfg):
                raise ValueError("同一快照不可替换")
            return {"id": pid, "state": old["state"], "duplicate": True}
        if db.execute("SELECT count(*) FROM execution WHERE submitted>=?", (at[:10],)).fetchone()[0] >= cfg["max_daily"]:
            raise ValueError("已达 UTC 当日提交上限")
        active = db.execute("SELECT pair,state FROM execution WHERE state IN ('waiting','claimed','cancelling','filled')").fetchall()
        if len(active) >= cfg["max_active"] or any(r["pair"] == pair or r["state"] in ("claimed","cancelling") for r in active):
            raise ValueError("活动计划已满、同合约重复或有订单待核对")
        db.execute("INSERT INTO execution VALUES(?,?,?,?,?,?,?,'waiting',?)",
                   (pid, sid, pair, market._json(src), market._hash(cfg), at, expires, at))
        _move(db, pid, "waiting", at)
        return {"id": pid, "state": "waiting", "duplicate": False}


def manage(pid, cancel, now):
    with _write(now) as (db, at):
        row = db.execute("SELECT * FROM execution WHERE id=?", (plans._identifier(pid),)).fetchone()
        if not row:
            raise ValueError("未知计划")
        _read(row)
        state = row["state"]
        if cancel:
            if state == "filled":
                raise ValueError("已成交，不允许用取消指令平仓")
            if state in ("waiting", "claimed"):
                state = "cancelled" if state == "waiting" else "cancelling"
                _move(db, pid, state, at)
        result = {"id": pid, "pair": row["pair"], "state": state}
        event = db.execute("SELECT phase,at FROM order_history WHERE id=? ORDER BY seq DESC LIMIT 1",
                           (pid,)).fetchone()
        if event:
            result.update(last_order_phase=event["phase"], last_order_change=event["at"])
        elif state in ("claimed", "cancelling", "filled"):
            result["last_order_phase"] = "unverified"
        result["requests"] = _requests(db, pid)
        return result


def _requests(db, pid):
    return [dict(r) for r in db.execute(
        """SELECT r.seq,r.at,r.kind,r.wake_id,r.stop,o.outcome,o.at AS outcome_at FROM manage_request r
           LEFT JOIN manage_outcome o ON o.seq=r.seq WHERE r.id=? ORDER BY r.seq""", (pid,))]


def _current_stop(d, requests):
    applied = [r["stop"] for r in requests if r["kind"] == "tighten" and r["outcome"] == "applied"]
    return applied[-1] if applied else d["stop"]


def list_plans(now):
    """v2.65：活动计划及其最近订单阶段和管理请求，供定时检查使用。只读语义，不改变计划状态。"""
    with _write(now) as (db, _):
        out = []
        for row in db.execute("""SELECT * FROM execution WHERE state IN ('waiting','claimed','cancelling','filled')
                                 ORDER BY submitted"""):
            d = _read(row)
            event = db.execute("SELECT phase,at FROM order_history WHERE id=? ORDER BY seq DESC LIMIT 1",
                               (row["id"],)).fetchone()
            reqs = _requests(db, row["id"])
            out.append({"id": row["id"], "pair": row["pair"], "state": row["state"], "view": d["view"],
                        "entry_price": d["entry_price"], "plan_stop": d["stop"], "current_stop": _current_stop(d, reqs),
                        "targets": d["targets"], "valid_until": d["valid_until"], "submitted": row["submitted"],
                        "last_order_phase": event["phase"] if event else None, "requests": reqs})
        return out


def theses(now):
    """v2.99：已成交计划当初写下的理由和失效价，给交易理由跟踪用（只读）。入场时间取第一条订单证据的时间。"""
    out = []
    with _write(now) as (db, _):
        for row in db.execute("SELECT * FROM execution WHERE state='filled' ORDER BY submitted"):
            d = _read(row)
            first = db.execute("SELECT min(at) FROM order_history WHERE id=?", (row["id"],)).fetchone()[0]
            out.append({"id": row["id"], "pair": row["pair"], "entry_at": first or row["updated"],
                        **{k: d[k] for k in ("view", "entry_price", "stop", "thesis", "invalidate", "evidence", "confidence")}})
    return out


def request_manage(pid, kind, wake, stop, now):
    """v2.65：成交后只允许收紧止损或请求平掉这份计划自己开的仓。由 AgentPlan 在自己的循环里执行。"""
    if kind not in MANAGE_KINDS:
        raise ValueError("未知管理请求")
    wake = plans._identifier(wake)
    with _write(now) as (db, at):
        row = db.execute("SELECT * FROM execution WHERE id=?", (plans._identifier(pid),)).fetchone()
        if not row:
            raise ValueError("未知计划")
        d = _read(row)
        event = db.execute("SELECT phase FROM order_history WHERE id=? ORDER BY seq DESC LIMIT 1", (pid,)).fetchone()
        if row["state"] != "filled" or not event or event["phase"] not in ("protected", "reduced"):
            raise ValueError("只有已成交且有交易所止损的计划可以管理")
        reqs = _requests(db, pid)
        if any(r["kind"] == "exit" for r in reqs):
            if kind == "exit":
                return {"id": pid, "kind": "exit", "duplicate": True}
            raise ValueError("已请求平仓，不再接受其他管理请求")
        if any(r["kind"] == kind and r["wake_id"] == wake for r in reqs):
            raise ValueError("同一次唤醒每份计划每类请求只能一次")
        if kind == "tighten":
            stop = market._number(stop)
            ref = _current_stop(d, reqs)
            if any(r["kind"] == "tighten" and r["outcome"] is None for r in reqs):
                raise ValueError("上一次收紧止损尚未执行")
            if stop <= 0 or (stop <= ref if d["view"] == "long" else stop >= ref):
                raise ValueError("止损只能收紧，不能放宽或不变")
        elif stop is not None:
            raise ValueError("平仓请求不接受价格")
        cur = db.execute("INSERT INTO manage_request(id,at,kind,wake_id,stop) VALUES(?,?,?,?,?)",
                         (pid, at, kind, wake, stop))
        return {"id": pid, "kind": kind, "seq": cur.lastrowid, "stop": stop, "duplicate": False}


def pending_manage(pid):
    """策略读取尚未执行的管理请求。只读连接，不占写锁。"""
    path = ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA user_version").fetchone()[0] < 2:
            return []
        return [r for r in _requests(db, pid) if r["outcome"] is None]


def record_outcome(seq, outcome, now):
    if not isinstance(outcome, str) or not outcome or len(outcome) > 80:
        raise ValueError("结果说明无效")
    with _write(now) as (db, at):
        if not db.execute("SELECT 1 FROM manage_request WHERE seq=?", (seq,)).fetchone():
            raise ValueError("未知管理请求")
        if db.execute("SELECT 1 FROM manage_outcome WHERE seq=?", (seq,)).fetchone():
            return False
        db.execute("INSERT INTO manage_outcome VALUES(?,?,?)", (seq, at, outcome))
        return True


def inspect_plan(pair, now, cfg, *, pid=None, price=None, claim=False, pending=False, positions=(), request=None):
    """最终确认时在同一事务重查授权、计划和价格，再占用一次。"""
    with _write(now) as (db, at):
        row = db.execute("SELECT * FROM execution WHERE pair=? AND state=?",
                         (pair, "claimed" if pending else "waiting")).fetchone()
        if not row or (pid is not None and row["id"] != pid):
            return None
        d = _read(row)
        if (row["policy_hash"] != market._hash(cfg) or row["expires"] <= at
                or (price is not None and invalid(d, price))):
            _move(db, row["id"], "cancelling" if pending else "invalidated", at)
            return None
        if claim:
            held = db.execute("SELECT id,pair FROM execution WHERE state='filled'").fetchall()
            if (len(held) >= cfg["max_active"]
                    or sorted((r["id"], r["pair"]) for r in held) != sorted(positions)):
                return None
            if (pending or not pid or not request or price is None or not in_zone(d, price) or cfg != policy(now)
                    or db.execute("SELECT 1 FROM execution WHERE state IN ('claimed','cancelling')").fetchone()):
                return None
            tag, amount, rate = request
            if not tag or market._number(amount) <= 0 or market._number(rate) <= 0:
                raise ValueError("缺少有效的入场请求")
            _move(db, pid, "claimed", at)
            db.execute("INSERT INTO entry_request VALUES(?,?,?,?)", (pid, tag, amount, rate))
        return row["id"], d, market._utc(row["submitted"])


def targets(pid, pair):
    # 撤权不能影响存量保护。
    path = ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM execution WHERE id=? AND pair=? AND state IN ('claimed','cancelling','filled')",
                         (pid, pair)).fetchone()
        if not row:
            raise ValueError("缺少成交计划")
        return _read(row)["targets"]


# ------------------------------------------------------------------ v2.95 入场答复丢失（s03ft/live_recover.py 调用，与 live_order 同名同义）
def _ro(path=None):
    db = sqlite3.connect(Path(path or ROOT / "execution.sqlite").resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return closing(db)


def lost_halted(now) -> bool:
    with _ro() as db:
        return live_order._lost_halted(db, now)


def _lost_row(db, pid):
    row = db.execute("SELECT * FROM execution WHERE id=?", (pid,)).fetchone()
    if (not row or row["state"] not in ("claimed", "cancelling")
            or db.execute("SELECT 1 FROM order_history WHERE id=?", (pid,)).fetchone()):
        raise ValueError("不是答复丢失的入场")
    return row


def lost_context(pid, now) -> dict:
    with _write(now) as (db, _):
        row = _lost_row(db, pid)
        d = _read(row)
        req = db.execute("SELECT amount,rate FROM entry_request WHERE id=?", (pid,)).fetchone()
        if not req or req["amount"] is None:
            raise ValueError("v2.61 的占用没有下单参数，须人工核对")
        claimed = db.execute("SELECT at FROM audit WHERE id=? AND state='claimed'", (pid,)).fetchone()
        return {"pair": row["pair"], "side": 1 if d["view"] == "long" else -1, "amount": req["amount"], "rate": req["rate"],
                "claimed": market._utc(claimed["at"]), "events": live_order._lost(db, pid)}


def lost_record(pid, event, detail, now) -> None:
    if event not in live_order.LOST_RESULTS and event not in ("found", "closing", "close_sent"):
        raise ValueError("未知处理记录")
    with _write(now) as (db, at):
        _lost_row(db, pid)
        db.execute("INSERT INTO lost_entry(id,at,event,detail) VALUES(?,?,?,?)", (pid, at, event, market._json(detail)))
        if event in live_order.LOST_RESULTS:
            _move(db, pid, live_order.LOST_RESULTS[event], at)


def lost_results(now, within_s, path=None) -> list[dict]:
    """只读：最近 within_s 秒内处理完的答复丢失入场。"""
    with _ro(path) as db:
        pairs = {r["id"]: r["pair"] for r in db.execute("SELECT id,pair FROM execution")}
        return [{**e, "pair": pairs[e["id"]]} for e in live_order._lost(db) if e["event"] in live_order.LOST_RESULTS
                and 0 <= (now - market._utc(e["at"])).total_seconds() <= within_s]


def issues(now, grace_s, path=None) -> list[dict]:
    """只读：已占用但持续超过 grace_s 没有订单证据的计划。"""
    with _ro(path) as db:
        rows = db.execute("""SELECT id,pair,(SELECT at FROM audit a WHERE a.id=e.id AND a.state='claimed') AS since
                             FROM execution e WHERE state IN ('claimed','cancelling')
                             AND NOT EXISTS (SELECT 1 FROM order_history h WHERE h.id=e.id)""").fetchall()
    out = [{**dict(r), "kind": "unverified", "age_s": round((now - market._utc(r["since"])).total_seconds(), 1)} for r in rows]
    return [i for i in out if i["age_s"] >= grace_s]
