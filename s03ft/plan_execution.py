"""独立官方模拟计划。只读新鲜前向观察，不读写实验计划簿。"""
from __future__ import annotations

import json
import math
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from s03ft import market, plans, testnet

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


def policy(now):
    """代理与策略独立读取。请求不能指定权限路径、额度或交易环境。"""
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
        """)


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
        elif version != 1:
            raise ValueError("未知执行库版本")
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
        return result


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
