"""v2.79（第三阶段模块 A）：临场单执行库。只用于独立官方模拟盘实例 s03-freqtrade-live，没有真钱路径。

流程：交易员的决定先经 `s03ft live record` 按边界核对并记进影子账本（v2.78）。边界 `mode = "testnet"` 时，
唤醒脚本再把**已接受的开仓决定的编号**交给临场代理（monitor/live_gate.py，127.0.0.1:8776，独立令牌）。
代理按编号从影子账本重新读出决定（请求里不能带价格、数量或交易所），写进本执行库；AgentLive 在自己的循环里
复查授权、最新价、账户风险后占用一次并下单，仓位、杠杆、交易所止损仍由框架算。

- 限价单：价格 = 交易员给的限价，挂到 `limit_valid_min` 到期撤单。
- IOC：价格 = 影子参考价按 `max_slippage_bp` 放宽后的上限（与影子纸面成交价相同），挂单后第一次超时检查就撤（近似 IOC）。
- 每份决定只允许一次尝试；同一合约只能有一份活动单；占用中或撤单待核对时不接受下一笔占用。
- 订单证据（order_history）只追加，核对路径与第 1.5 步（s03ft/plan_sync.py）相同。
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from s03ft import live, live_confirm, market, plans, testnet

ROOT = Path(os.environ.get("S03_LIVE_ROOT", "/var/lib/s03-ft-live"))
HOLD = Path("/etc/s03/agent-hold")
BOT = "s03-freqtrade-live"
STRATEGY = "AgentLive"
TAG = "al-"
IOC_WINDOW_S = 300            # 示例值：IOC 决定交给代理后多久内必须占用，超过即作废
QUOTE_AGE_S = 30              # 示例值：下单前最新成交价的最大年龄（秒）
ACTIVE = ("waiting", "claimed", "cancelling", "filled")
CANCELLED = {"cancelled", "canceled", "expired", "rejected"}
UTC = timezone.utc


def _stamp(t: datetime) -> str:
    return plans._stamp(t)


def _json(path: Path):
    return json.loads(path.read_text("utf-8"), object_pairs_hook=market._unique)


def shadow_db() -> str:
    return live.LIVE_DB


def policy(now: datetime, reducing: bool = False) -> dict:
    """代理与策略各自独立读取。返回边界（只认档位 3、enabled、mode = testnet、已到授权起点）。
    reducing（v2.102，用户决定 2026-12-25）：减仓和平仓只减少风险，监控过期或设了 agent-hold 时仍然接受；
    开仓和收紧止损照旧拒绝。档位、边界和总开关的检查不变。"""
    b = live.load_bounds(live.LIVE_DIR, live.OWNER_UID)
    why = live.blocked_reason(b, live.read_level(live.LIVE_DIR, live.OWNER_UID), now)
    if why:
        raise ValueError(f"临场单未授权：{why}")
    if b["mode"] != "testnet":
        raise ValueError("边界 mode 不是 testnet（影子模式不下单）")
    if b["exchange"] not in testnet.EXCHANGES:
        raise ValueError("这个交易所没有受支持的官方模拟盘")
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
    if (kill.get("killed", False) is not False or kill.get("day") != _stamp(now)[:10]
            or market._number(kill["start_equity"]) <= 0):
        raise ValueError("总开关阻止操作")
    return b


def quote(ticker, pair, now):
    price = market._number(ticker["last"])
    age = now.timestamp() - market._number(ticker["timestamp"]) / 1000
    if ticker.get("symbol") != pair or price <= 0 or not 0 <= age <= QUOTE_AGE_S:
        raise ValueError("报价标的不符、价格无效、过期或来自未来")
    return price


def invalid(d, price) -> bool:
    """最新价已越过止损：多单 ≤ 止损，空单 ≥ 止损。"""
    return price <= d["stop"] if d["side"] > 0 else price >= d["stop"]


def acceptable(d, price) -> bool:
    """最新价不能比下单价差：多单 ≤ 下单价，空单 ≥ 下单价。"""
    return math.isfinite(price) and (price <= d["entry_price"] if d["side"] > 0 else price >= d["entry_price"])


# ------------------------------------------------------------------ 执行库
SCHEMA = """
CREATE TABLE orders(
  id TEXT PRIMARY KEY, wake_id TEXT NOT NULL, pair TEXT NOT NULL, source TEXT NOT NULL, bounds_hash TEXT NOT NULL,
  submitted TEXT NOT NULL, expires TEXT NOT NULL, state TEXT NOT NULL, updated TEXT NOT NULL);
CREATE UNIQUE INDEX one_active_pair ON orders(pair) WHERE state IN ('waiting','claimed','cancelling','filled');
CREATE TABLE audit(seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at TEXT NOT NULL, state TEXT NOT NULL);
CREATE INDEX history ON audit(id,seq);
CREATE UNIQUE INDEX one_attempt ON audit(id) WHERE state='claimed';
CREATE TABLE order_history(seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at TEXT NOT NULL, phase TEXT NOT NULL,
  detail TEXT NOT NULL);
CREATE INDEX order_lookup ON order_history(id,seq);
CREATE TABLE entry_request(id TEXT PRIMARY KEY, tag TEXT NOT NULL, amount REAL NOT NULL, rate REAL NOT NULL);
CREATE TRIGGER audit_fixed BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT, '审计只能追加'); END;
CREATE TRIGGER audit_kept BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT, '审计只能追加'); END;
CREATE TRIGGER history_fixed BEFORE UPDATE ON order_history BEGIN SELECT RAISE(ABORT, '订单证据只能追加'); END;
CREATE TRIGGER history_kept BEFORE DELETE ON order_history BEGIN SELECT RAISE(ABORT, '订单证据只能追加'); END;
"""
# v2.80：交易员的收紧止损、减仓、平仓请求与 AgentLive 的执行结果，只追加
MANAGE_KINDS = ("tighten", "reduce", "exit")
MANAGE_SCHEMA = """
CREATE TABLE manage_request(
  seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('tighten','reduce','exit')),
  wake_id TEXT NOT NULL, decision_id TEXT NOT NULL UNIQUE, stop REAL, fraction REAL);
CREATE UNIQUE INDEX one_exit ON manage_request(id) WHERE kind='exit';
CREATE TABLE manage_outcome(seq INTEGER PRIMARY KEY REFERENCES manage_request(seq), at TEXT NOT NULL, outcome TEXT NOT NULL);
CREATE TRIGGER manage_request_fixed BEFORE UPDATE ON manage_request BEGIN SELECT RAISE(ABORT, '请求只能追加'); END;
CREATE TRIGGER manage_request_kept BEFORE DELETE ON manage_request BEGIN SELECT RAISE(ABORT, '请求只能追加'); END;
CREATE TRIGGER manage_outcome_fixed BEFORE UPDATE ON manage_outcome BEGIN SELECT RAISE(ABORT, '结果只能追加'); END;
CREATE TRIGGER manage_outcome_kept BEFORE DELETE ON manage_outcome BEGIN SELECT RAISE(ABORT, '结果只能追加'); END;
"""
# v2.85：跟随影子平仓的记录与执行结果，只追加。放在单独的表里，不混进交易员的 manage_request
#（模块 C 按影子决定逐条核对 manage_request）。库版本仍为 2：首次写事务时按需建表，读的一方表不存在时当作没有记录。
FOLLOW_SCHEMA = """
CREATE TABLE shadow_follow(id TEXT PRIMARY KEY, at TEXT NOT NULL, shadow_status TEXT NOT NULL, shadow_reason TEXT);
CREATE TABLE follow_outcome(id TEXT PRIMARY KEY REFERENCES shadow_follow(id), at TEXT NOT NULL, outcome TEXT NOT NULL);
CREATE TRIGGER shadow_follow_fixed BEFORE UPDATE ON shadow_follow BEGIN SELECT RAISE(ABORT, '跟随记录只能追加'); END;
CREATE TRIGGER shadow_follow_kept BEFORE DELETE ON shadow_follow BEGIN SELECT RAISE(ABORT, '跟随记录只能追加'); END;
CREATE TRIGGER follow_outcome_fixed BEFORE UPDATE ON follow_outcome BEGIN SELECT RAISE(ABORT, '结果只能追加'); END;
CREATE TRIGGER follow_outcome_kept BEFORE DELETE ON follow_outcome BEGIN SELECT RAISE(ABORT, '结果只能追加'); END;
"""
# v2.93：入场答复丢失后的处理记录（s03ft/live_recover.py），只追加。同样单独放表、按需建表，库版本仍为 2。
LOST_SCHEMA = """
CREATE TABLE lost_entry(seq INTEGER PRIMARY KEY, id TEXT NOT NULL, at TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TRIGGER lost_entry_fixed BEFORE UPDATE ON lost_entry BEGIN SELECT RAISE(ABORT, '处理记录只能追加'); END;
CREATE TRIGGER lost_entry_kept BEFORE DELETE ON lost_entry BEGIN SELECT RAISE(ABORT, '处理记录只能追加'); END;
"""
# 处理结束 → 单据的最终状态
LOST_RESULTS = {"never_arrived": "cancelled", "unfilled": "cancelled", "closed": "closed", "closed_elsewhere": "closed"}


def _statements(script):
    for stmt in (x.strip() for x in script.split(";\n") if x.strip()):
        yield stmt if stmt.endswith("END") or not stmt.endswith(";") else stmt[:-1]


def _has_table(db, name) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _has_follow(db) -> bool:
    return _has_table(db, "shadow_follow")


def init_book() -> None:
    """只供管理员初始化一次。交易过程中绝不自动重建空库。"""
    path = ROOT / "execution.sqlite"
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA + MANAGE_SCHEMA + FOLLOW_SCHEMA + LOST_SCHEMA + "PRAGMA user_version=2;")


@contextmanager
def _write(now):
    path = ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 1:                                   # v2.79 建的库：首次写事务时加 v2.80 的管理表
            for stmt in _statements(MANAGE_SCHEMA):
                db.execute(stmt)
            db.execute("PRAGMA user_version=2")
        elif version != 2:
            raise ValueError("未知执行库版本")
        if not _has_follow(db):                            # v2.85 之前建的库：按需加跟随表
            for stmt in _statements(FOLLOW_SCHEMA):
                db.execute(stmt)
        if not _has_table(db, "lost_entry"):               # v2.93 之前建的库
            for stmt in _statements(LOST_SCHEMA):
                db.execute(stmt)
        at = _stamp(now)
        last = db.execute("""SELECT max(at) FROM (
            SELECT at FROM audit WHERE seq=(SELECT max(seq) FROM audit)
            UNION ALL SELECT at FROM order_history WHERE seq=(SELECT max(seq) FROM order_history))""").fetchone()
        if last[0] and last[0] > at:
            raise ValueError("时钟回退，需核对执行库")
        mismatch = db.execute("""SELECT 1 FROM orders p LEFT JOIN audit a
            ON a.seq=(SELECT MAX(seq) FROM audit WHERE id=p.id)
            WHERE p.state IS NOT a.state OR p.updated IS NOT a.at LIMIT 1""").fetchone()
        if mismatch:
            raise ValueError("执行记录与审计不一致，须人工核对")
        for row in db.execute("SELECT id FROM orders WHERE state='waiting' AND expires<=?", (at,)).fetchall():
            _move(db, row["id"], "expired", at)
        yield db, at


def _move(db, oid, state, at):
    db.execute("UPDATE orders SET state=?,updated=? WHERE id=?", (state, at, oid))
    db.execute("INSERT INTO audit(id,at,state) VALUES(?,?,?)", (oid, at, state))


def _read(row) -> dict:
    """来源记录 → 下单要素。来源被改动（哈希不符）时拒绝。"""
    src = json.loads(row["source"])
    d = src["order"]
    if (market._hash(src["entry"]) != src["entry_hash"] or src["entry"]["decision_id"] != row["id"]
            or src["entry"]["wake_id"] != row["wake_id"] or d["pair"] != row["pair"] or d != _order(src["entry"])):
        raise ValueError("执行记录损坏")
    return d


def _order(entry: dict) -> dict:
    """影子账本的决定 → 下单要素（只由代码推出，不接受外部参数）。"""
    d, paper = entry["decision"], entry["paper"]
    side = live.ENTER[d["action"]]
    if d["order_type"] == "limit":
        price = d["limit_price"]
    else:
        price = paper["entry_price"]             # 影子即时成交价 = 参考价按滑点上限放宽
    return {"pair": d["pair"], "side": side, "order_type": d["order_type"], "entry_price": float(price),
            "stop": float(d["stop"]), "risk_scale": float(d["risk_scale"]), "confidence": float(d["confidence"])}


def bounds_changed_at() -> datetime:
    """边界文件最后一次改动的时间。用 ctime：改内容、换文件都会更新，保留旧 mtime 的复制也瞒不过。"""
    info = (Path(live.LIVE_DIR) / "bounds.json").stat()
    return datetime.fromtimestamp(max(info.st_mtime, info.st_ctime), UTC)


def submit(decision_id: str, wake_id: str, now: datetime, b: dict) -> dict:
    """按编号从影子账本读出已接受的开仓决定，写成一份待执行单。"""
    with closing(sqlite3.connect(Path(shadow_db()).as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        entry = live.accepted_entry(con, decision_id, wake_id)
    d = _order(entry)
    decided = live._utc(entry["at"])
    if not 0 <= (now - decided).total_seconds() <= b["max_price_age_min"] * 60:
        raise ValueError("决定已过时，不能再交给模拟盘")
    if d["pair"] not in {p for ps in b["pair_pool"].values() for p in ps} or d["risk_scale"] > b["max_risk_scale"] \
            or d["order_type"] not in b["order_types"]:
        raise ValueError("决定已不在当前边界内")
    raw = entry["decision"]                      # v2.88：影子核对过的其余边界，提交时再核对一次
    if ("long" if d["side"] > 0 else "short") not in b["directions"] or d["confidence"] < b["min_confidence"] \
            or raw["expected_hold_days"] > b["max_hold_days"]:
        raise ValueError("决定的方向、信心或持有天数已不在当前边界内")
    window = timedelta(minutes=b["limit_valid_min"]) if d["order_type"] == "limit" else timedelta(seconds=IOC_WINDOW_S)
    ask = live_confirm.load_settings()
    if ask and d["order_type"] != "limit":       # v2.98：要等你确认，IOC 单的等待时间改用你设定的值；下单前仍按最新价核对滑点
        window = timedelta(minutes=ask["ioc_wait_min"])
    expires = _stamp(decided + window)
    src = {"entry": entry, "entry_hash": market._hash(entry), "order": d}
    with _write(now) as (db, at):
        if b != policy(now):
            raise ValueError("授权已变更")
        old = db.execute("SELECT * FROM orders WHERE id=?", (decision_id,)).fetchone()
        if old:
            _read(old)
            return {"id": decision_id, "state": old["state"], "duplicate": True}
        if bounds_changed_at() >= decided:       # v2.88：滑点、冷却等没法事后重算，决定之后边界动过就整份作废
            raise ValueError("边界在这份决定之后改过，等下一次决定")
        if expires <= at:
            raise ValueError("决定已过期")
        if _lost_halted(db, now):
            raise ValueError(LOST_HALT)
        if db.execute("SELECT count(*) FROM orders WHERE submitted>=?", (at[:10],)).fetchone()[0] >= b["max_new_per_day"]:
            raise ValueError("已达 UTC 当日开仓上限")
        active = db.execute("SELECT pair,state FROM orders WHERE state IN ('waiting','claimed','cancelling','filled')").fetchall()
        if len(active) >= b["max_open"] or any(r["pair"] == d["pair"] or r["state"] in ("claimed", "cancelling") for r in active):
            raise ValueError("活动单已满、同合约重复或有订单待核对")
        db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,'waiting',?)",
                   (decision_id, wake_id, d["pair"], market._json(src), market._hash(b), at, expires, at))
        _move(db, decision_id, "waiting", at)
        return {"id": decision_id, "state": "waiting", "duplicate": False, **d, "expires": expires}


def _latest(db, oid):
    row = db.execute("SELECT phase,at,detail FROM order_history WHERE id=? ORDER BY seq DESC LIMIT 1", (oid,)).fetchone()
    return row


def show(oid: str, now: datetime, cancel: bool = False) -> dict:
    with _write(now) as (db, at):
        row = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not row:
            raise ValueError("未知临场单")
        d = _read(row)
        state = row["state"]
        if cancel:
            if state == "filled":
                raise ValueError("已成交，不能用撤单指令平仓")
            if state in ("waiting", "claimed"):
                state = "cancelled" if state == "waiting" else "cancelling"
                _move(db, oid, state, at)
        out = {"id": oid, "pair": row["pair"], "state": state, **d, "submitted": row["submitted"], "expires": row["expires"]}
        ev = _latest(db, oid)
        if ev:
            out.update(last_order_phase=ev["phase"], last_order_change=ev["at"])
        elif state in ("claimed", "cancelling", "filled"):
            out["last_order_phase"] = "unverified"
        out["requests"] = _requests(db, oid)
        out["current_stop"] = current_stop(d, out["requests"])
        out["shadow_follow"] = _follow(db, oid)
        return out


def list_orders(now: datetime) -> list[dict]:
    """活动单。v2.86 起每份带 manageable（交易员现在能不能管理它）和 issues（已持续超过宽限期的异常）。"""
    with _write(now) as (db, _):
        out = []
        for row in db.execute("SELECT * FROM orders WHERE state IN ('waiting','claimed','cancelling','filled') ORDER BY submitted"):
            ev = _latest(db, row["id"])
            d, reqs, follow = _read(row), _requests(db, row["id"]), _follow(db, row["id"])
            phase = ev["phase"] if ev else None
            out.append({"id": row["id"], "pair": row["pair"], "state": row["state"], **d, "expires": row["expires"],
                        "last_order_phase": phase, "current_stop": current_stop(d, reqs),
                        "requests": reqs, "shadow_follow": follow,
                        "manageable": (row["state"] == "filled" and phase in ("protected", "reduced") and follow is None
                                       and not any(r["kind"] == "exit" for r in reqs))})
    found = {}
    for i in issues(now):
        found.setdefault(i["id"], []).append(i["kind"])
    for o in out:
        o["issues"] = found.get(o["id"], [])
    return out


def inspect(pair, now, b, *, oid=None, price=None, claim=False, pending=False, positions=(), request=None):
    """在同一事务里重查授权、单据和价格；claim = True 时占用一次。返回 (id, 下单要素) 或 None。"""
    with _write(now) as (db, at):
        row = db.execute("SELECT * FROM orders WHERE pair=? AND state=?",
                         (pair, "claimed" if pending else "waiting")).fetchone()
        if not row or (oid is not None and row["id"] != oid):
            return None
        d = _read(row)
        if (row["bounds_hash"] != market._hash(b) or row["expires"] <= at
                or (price is not None and invalid(d, price))):
            _move(db, row["id"], "cancelling" if pending else "invalidated", at)
            return None
        if not pending and live_confirm.load_settings():         # v2.98：发信号、定价、占用都要有你的确认；已挂出的单不再问
            said = live_confirm.answer(row["id"], _confirm_key(row))
            if said == "no":
                _move(db, row["id"], "cancelled", at)
            if said != "yes":
                return None
        if claim:
            held = db.execute("SELECT id,pair FROM orders WHERE state='filled'").fetchall()
            if len(held) >= b["max_open"] or sorted((r["id"], r["pair"]) for r in held) != sorted(positions):
                return None
            if (pending or not oid or not request or price is None or not acceptable(d, price) or b != policy(now)
                    or db.execute("SELECT 1 FROM orders WHERE state IN ('claimed','cancelling')").fetchone()):
                return None
            tag, amount, rate = request
            if not tag or market._number(amount) <= 0 or market._number(rate) <= 0:
                raise ValueError("缺少有效的入场请求")
            _move(db, oid, "claimed", at)
            db.execute("INSERT INTO entry_request VALUES(?,?,?,?)", (oid, tag, amount, rate))
        return row["id"], d


def _confirm_key(row) -> str:
    """你确认的是哪份内容：来源、边界和到期时间任何一项变了，旧的确认就对不上。"""
    return market._hash([row["id"], row["source"], row["bounds_hash"], row["expires"]])


def confirm_view(now: datetime, path=None) -> dict:
    """v2.98（只读）：是否要逐单确认，以及还没到期的等待单。"""
    if live_confirm.load_settings() is None:
        return {"required": False, "orders": []}
    out = []
    with _ro(path) as db:
        for row in db.execute("SELECT * FROM orders WHERE state='waiting' AND expires>? ORDER BY submitted", (_stamp(now),)):
            d, raw = _read(row), json.loads(row["source"])["entry"]["decision"]
            key = _confirm_key(row)
            try:
                said = live_confirm.answer(row["id"], key)
            except ValueError as e:
                said = str(e)
            out.append({"id": row["id"], "key": key, **d, "reason": raw["reason"], "invalidation": raw["invalidation"],
                        "expires": row["expires"], "answer": said})
    return {"required": True, "orders": out}


def waiting_order(oid: str) -> dict | None:
    """定仓时按编号读等待或已占用的单据（只读）。"""
    path = ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM orders WHERE id=? AND state IN ('waiting','claimed')", (oid,)).fetchone()
        return _read(row) if row else None


def order_for(oid: str, pair: str) -> dict:
    """撤权后仍要能读出存量单的要素（保护存量，不放行新单）。只读。"""
    path = ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM orders WHERE id=? AND pair=? AND state IN ('claimed','cancelling','filled','closed')",
                         (oid, pair)).fetchone()
        if not row:
            raise ValueError("缺少已占用的临场单")
        return _read(row)


# ------------------------------------------------------------------ v2.80 持仓管理
def _requests(db, oid):
    return [dict(r) for r in db.execute(
        """SELECT r.seq,r.at,r.kind,r.wake_id,r.decision_id,r.stop,r.fraction,o.outcome,o.at AS outcome_at
           FROM manage_request r LEFT JOIN manage_outcome o ON o.seq=r.seq WHERE r.id=? ORDER BY r.seq""", (oid,))]


def current_stop(d, requests) -> float:
    applied = [r["stop"] for r in requests if r["kind"] == "tighten" and r["outcome"] == "applied"]
    return applied[-1] if applied else d["stop"]


def request_manage(decision_id: str, wake_id: str, now: datetime, b: dict, paused: bool = False) -> dict:
    """按编号从影子账本读一条已接受的管理决定，记成对这份临场单的请求，由 AgentLive 在自己的循环里执行。
    只管 agent 自己开、已成交且有交易所止损的仓；止损只能收紧；平仓请求之后不再接受其他请求。
    paused（v2.102）：AgentLive 处于暂停（只停开新仓，离场照常），这时只接受减仓和平仓。"""
    with closing(sqlite3.connect(Path(shadow_db()).as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        m = live.accepted_manage(con, decision_id, wake_id)
    if not 0 <= (now - live._utc(m["at"])).total_seconds() <= b["max_price_age_min"] * 60:
        raise ValueError("决定已过时")
    d, oid = m["decision"], m["entry_decision_id"]
    kind = d["action"]
    if paused and kind == "tighten":
        raise ValueError("AgentLive 已暂停，只接受减仓和平仓")
    with _write(now) as (db, at):
        if b != policy(now, reducing=kind != "tighten"):
            raise ValueError("授权已变更")
        old = db.execute("SELECT * FROM manage_request WHERE decision_id=?", (decision_id,)).fetchone()
        if old:
            return {"id": old["id"], "kind": old["kind"], "seq": old["seq"], "duplicate": True}
        row = db.execute("SELECT * FROM orders WHERE id=? AND pair=?", (oid, d["pair"])).fetchone()
        if not row:
            raise ValueError("这份纸面持仓没有对应的临场单")
        order = _read(row)
        ev = _latest(db, oid)
        if row["state"] != "filled" or not ev or ev["phase"] not in ("protected", "reduced"):
            raise ValueError("只有已成交且有交易所止损的临场单可以管理")
        reqs = _requests(db, oid)
        if any(r["kind"] == "exit" for r in reqs) or _follow(db, oid):
            raise ValueError("已请求平仓，不再接受其他请求")
        if any(r["kind"] == kind and r["outcome"] is None for r in reqs):
            raise ValueError("上一次同类请求还没执行")
        stop = fraction = None
        if kind == "tighten":
            stop = market._number(d["stop"])
            ref = current_stop(order, reqs)
            if stop <= 0 or (stop <= ref if order["side"] > 0 else stop >= ref):
                raise ValueError("止损只能收紧，不能放宽或不变")
        elif kind == "reduce":
            fraction = market._number(d["fraction"])
            if not 0 < fraction < 1:
                raise ValueError("减仓比例须在 0 和 1 之间")
        cur = db.execute("INSERT INTO manage_request(id,at,kind,wake_id,decision_id,stop,fraction) VALUES(?,?,?,?,?,?,?)",
                         (oid, at, kind, wake_id, decision_id, stop, fraction))
        return {"id": oid, "kind": kind, "seq": cur.lastrowid, "stop": stop, "fraction": fraction, "duplicate": False}


def pending_manage(oid: str) -> list[dict]:
    """AgentLive 读尚未执行的请求。只读连接。"""
    path = ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA user_version").fetchone()[0] < 2:
            return []
        return [r for r in _requests(db, oid) if r["outcome"] is None]


def record_outcome(seq: int, outcome: str, now: datetime) -> bool:
    if not isinstance(outcome, str) or not outcome or len(outcome) > 80:
        raise ValueError("结果说明无效")
    with _write(now) as (db, at):
        if not db.execute("SELECT 1 FROM manage_request WHERE seq=?", (seq,)).fetchone():
            raise ValueError("未知管理请求")
        if db.execute("SELECT 1 FROM manage_outcome WHERE seq=?", (seq,)).fetchone():
            return False
        db.execute("INSERT INTO manage_outcome VALUES(?,?,?)", (seq, at, outcome))
        return True


# ------------------------------------------------------------------ v2.85 运维：跟随影子、异常、对账、逐笔导出
STUCK_S = 120                 # 示例值：订单停在缺止损、撤单待核对、未取证，或管理请求没人执行，超过这么久算异常
SHADOW_ENDED = ("closed", "expired", "cancelled")


@contextmanager
def _ro(path=None):
    path = Path(path) if path else ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        yield db


def _shadow_positions(oids, path=None) -> dict:
    """按开仓决定编号读影子持仓（只读）。"""
    oids = list(oids)
    if not oids:
        return {}
    with _ro(path or shadow_db()) as con:
        q = f"select * from positions where decision_id in ({','.join('?' * len(oids))})"
        return {r["decision_id"]: dict(r) for r in con.execute(q, oids)}


def _follow(db, oid) -> dict | None:
    if not _has_follow(db):
        return None
    row = db.execute("""SELECT f.id,f.at,f.shadow_status,f.shadow_reason,o.outcome,o.at AS outcome_at
                        FROM shadow_follow f LEFT JOIN follow_outcome o ON o.id=f.id WHERE f.id=?""", (oid,)).fetchone()
    return dict(row) if row else None


def follow_pending(oid: str) -> bool:
    """AgentLive 读：影子已结束、还没发出平仓的跟随记录。只读连接。"""
    with _ro() as db:
        f = _follow(db, oid)
        return bool(f) and f["outcome"] is None


def record_follow(oid: str, outcome: str, now: datetime) -> bool:
    if not isinstance(outcome, str) or not outcome or len(outcome) > 80:
        raise ValueError("结果说明无效")
    with _write(now) as (db, at):
        f = _follow(db, oid)
        if not f:
            raise ValueError("没有跟随记录")
        if f["outcome"] is not None:
            return False
        db.execute("INSERT INTO follow_outcome VALUES(?,?,?)", (oid, at, outcome))
        return True


def sync_shadow(now: datetime) -> list[dict]:
    """影子持仓已结束（平仓、到期、撤销）时跟着处理对应的临场单，只减少风险，撤权后也执行：
    已成交 → 记一条跟随记录（shadow_follow，由 AgentLive 以 al_shadow_exit 平仓）；等待 → 撤销；已占用 → 撤单中（AgentLive 撤掉挂单）。"""
    with _ro() as db:
        ids = [r[0] for r in db.execute("SELECT id FROM orders WHERE state IN ('waiting','claimed','filled')")]
    ended = {k: v for k, v in _shadow_positions(ids).items() if v["status"] in SHADOW_ENDED}
    done = []
    if not ended:
        return done
    with _write(now) as (db, at):
        for oid, pos in sorted(ended.items()):
            row = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            if not row or row["state"] not in ("waiting", "claimed", "filled"):
                continue
            _read(row)
            base = {"id": oid, "pair": row["pair"], "shadow": pos["status"], "shadow_reason": pos["close_reason"]}
            if row["state"] == "waiting":
                _move(db, oid, "cancelled", at)
                done.append({**base, "action": "cancelled"})
            elif row["state"] == "claimed":
                _move(db, oid, "cancelling", at)
                done.append({**base, "action": "cancelling"})
            elif not any(r["kind"] == "exit" for r in _requests(db, oid)) and not _follow(db, oid):
                db.execute("INSERT INTO shadow_follow VALUES(?,?,?,?)", (oid, at, pos["status"], pos["close_reason"]))
                done.append({**base, "action": "exit_requested"})
    return done


# ------------------------------------------------------------------ v2.93 入场答复丢失
LOST_HALT = "今天自动平过一笔答复丢失的入场，次日（UTC）恢复开仓"


def _lost(db, oid=None) -> list[dict]:
    if not _has_table(db, "lost_entry"):
        return []
    q, args = ("WHERE id=? ", (oid,)) if oid else ("", ())
    return [{**json.loads(r["detail"]), "id": r["id"], "at": r["at"], "event": r["event"]}
            for r in db.execute(f"SELECT * FROM lost_entry {q}ORDER BY seq", args)]


def _lost_halted(db, now) -> bool:
    return any(e["event"] in ("closing", "closed") and e["at"][:10] == _stamp(now)[:10] for e in _lost(db))


def lost_halted(now: datetime) -> bool:
    with _ro() as db:
        return _lost_halted(db, now)


def _lost_row(db, oid):
    row = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not row or row["state"] not in ("claimed", "cancelling") or _latest(db, oid):
        raise ValueError("不是答复丢失的入场")
    return row


def lost_context(oid: str, now: datetime) -> dict:
    """已占用、从没有过本地交易证据的单据：下单请求、占用时间和已有的处理记录。"""
    with _write(now) as (db, _):
        row = _lost_row(db, oid)
        d = _read(row)
        req = db.execute("SELECT amount,rate FROM entry_request WHERE id=?", (oid,)).fetchone()
        claimed = db.execute("SELECT at FROM audit WHERE id=? AND state='claimed'", (oid,)).fetchone()
        return {"pair": row["pair"], "side": d["side"], "amount": req["amount"], "rate": req["rate"],
                "claimed": market._utc(claimed["at"]), "events": _lost(db, oid)}


def lost_record(oid: str, event: str, detail: dict, now: datetime) -> None:
    if event not in LOST_RESULTS and event not in ("found", "closing", "close_sent"):
        raise ValueError("未知处理记录")
    with _write(now) as (db, at):
        row = _lost_row(db, oid)
        db.execute("INSERT INTO lost_entry(id,at,event,detail) VALUES(?,?,?,?)", (oid, at, event, market._json(detail)))
        if event in LOST_RESULTS:
            _move(db, oid, LOST_RESULTS[event], at)


def lost_results(now: datetime, within_s: float, path=None) -> list[dict]:
    """只读：最近 within_s 秒内处理完的答复丢失入场。"""
    with _ro(path) as db:
        pairs = {r["id"]: r["pair"] for r in db.execute("SELECT id,pair FROM orders")}
        return [{**e, "pair": pairs[e["id"]]} for e in _lost(db) if e["event"] in LOST_RESULTS
                and 0 <= (now - market._utc(e["at"])).total_seconds() <= within_s]


def issues(now: datetime, grace_s: float = STUCK_S, path=None) -> list[dict]:
    """只读：持续超过 grace_s 的异常。缺止损、撤单待核对（本地交易消失，等交易所零成交证明）、
    已占用但没有订单证据、撤单中挂单还在、管理请求或跟随平仓没人执行。"""
    out = []
    with _ro(path) as db:
        managed = db.execute("PRAGMA user_version").fetchone()[0] >= 2
        for row in db.execute("SELECT * FROM orders WHERE state IN ('claimed','cancelling','filled') ORDER BY id"):
            ev = _latest(db, row["id"])
            phase, since = (ev["phase"], ev["at"]) if ev else ("unverified", row["updated"])
            kind = None
            if phase in ("verify_cancel", "stop_missing", "unverified"):
                kind = phase
            elif row["state"] == "cancelling" and phase in ("pending", "partial"):
                kind, since = "cancel_pending", max(since, row["updated"])
            found = [(kind, since)] if kind else []
            if managed:
                found += [("manage_pending", r["at"]) for r in _requests(db, row["id"]) if r["outcome"] is None]
            f = _follow(db, row["id"])
            if f and f["outcome"] is None:
                found.append(("follow_pending", f["at"]))
            for k, t in found:
                age = (now - market._utc(t)).total_seconds()
                if age >= grace_s:
                    out.append({"id": row["id"], "pair": row["pair"], "kind": k, "since": t, "age_s": round(age, 1)})
    return out


def reconcile(orders: list[dict], trades: list[dict]) -> list[dict]:
    """执行库的活动单 ↔ freqtrade 的未平仓交易（/status）。只列不一致，不做任何修改。"""
    import re

    known = {o["id"]: o for o in orders}
    out, seen = [], set()
    for t in trades:
        if not t.get("is_open", True):
            continue
        m = re.search(r"al-([0-9a-f]{12})", str(t.get("enter_tag") or ""))
        oid = m.group(1) if m else None
        o = known.get(oid)
        if o is None or o["state"] not in ("claimed", "cancelling", "filled") or o["pair"] != t.get("pair"):
            out.append({"kind": "trade_without_order", "pair": t.get("pair"), "trade_id": t.get("trade_id"), "id": oid})
        else:
            seen.add(oid)
    for o in orders:
        if o["state"] == "filled" and o["id"] not in seen:
            out.append({"kind": "order_without_trade", "pair": o["pair"], "id": o["id"]})
    return out


def export(book=None, shadow=None, trades=None) -> list[dict]:
    """逐笔导出（只读，离线可用）：每份交给模拟盘的决定 ↔ 影子持仓 ↔ freqtrade 交易。
    滑点 = 实际开仓价相对影子纸面开仓价的差，正数表示比影子差（多单更贵、空单更便宜）。"""
    with _ro(book) as db:
        managed = db.execute("PRAGMA user_version").fetchone()[0] >= 2
        orders = []
        for row in db.execute("SELECT * FROM orders ORDER BY submitted,id"):
            d = _read(row)
            orders.append((dict(row), d, _detail(db, row["id"]), _requests(db, row["id"]) if managed else [],
                           _follow(db, row["id"])))
        lost = {e["id"]: e for e in _lost(db) if e["event"] in LOST_RESULTS}
    pos = _shadow_positions([o[0]["id"] for o in orders], shadow)
    tids = [o[2]["trade"] for o in orders if o[2]]
    ft, risks = {}, {}
    if tids:
        with _ro(trades or ROOT / "tradesv3.agent-live-testnet.sqlite") as con:
            q = ",".join("?" * len(tids))
            ft = {r["id"]: dict(r) for r in con.execute(
                f"SELECT id,pair,is_short,open_rate,close_rate,is_open,close_profit_abs,open_date,close_date,exit_reason "
                f"FROM trades WHERE id IN ({q})", tids)}
            for tid, v in con.execute(f"SELECT ft_trade_id,cd_value FROM trade_custom_data "
                                      f"WHERE cd_key='fw_init_risk' AND ft_trade_id IN ({q})", tids):
                risks.setdefault(tid, []).append(v)
    out = []
    for row, d, detail, reqs, follow in orders:
        p = pos.get(row["id"])
        shadow_view = None if p is None else {k: p[k] for k in ("status", "entry_price", "realized_r", "close_reason", "closed_at")}
        t = ft.get(detail["trade"]) if detail else None
        live_view = slip = None
        if t is not None:
            if t["pair"] != row["pair"] or bool(t["is_short"]) != (d["side"] < 0):
                raise ValueError("交易库与执行库不符")
            r = risks.get(t["id"], [])
            try:
                risk = float(r[0]) if len(r) == 1 else None
                live_r = None if t["is_open"] or not risk or risk <= 0 else float(t["close_profit_abs"]) / risk
            except (TypeError, ValueError):
                risk = live_r = None
            live_view = {"trade_id": t["id"], "open_rate": t["open_rate"], "close_rate": t["close_rate"],
                         "is_open": bool(t["is_open"]), "close_profit_abs": t["close_profit_abs"], "init_risk": risk,
                         "r": live_r, "exit_reason": t["exit_reason"], "open_date": t["open_date"], "close_date": t["close_date"]}
            ref = p["entry_price"] if p and p["entry_price"] else None
            if ref and t["open_rate"]:
                slip = round(d["side"] * (float(t["open_rate"]) - ref) / ref * 1e4, 2)
        out.append({"decision_id": row["id"], "wake_id": row["wake_id"], "pair": row["pair"],
                    "side": "long" if d["side"] > 0 else "short", "order_type": d["order_type"],
                    "order_price": d["entry_price"], "stop": d["stop"], "risk_scale": d["risk_scale"],
                    "submitted": row["submitted"], "state": row["state"],
                    "last_order_phase": detail["phase"] if detail else None, "lost_entry": lost.get(row["id"]),
                    "shadow": shadow_view, "live": live_view, "slippage_bp_vs_shadow": slip,
                    "manage": [{"kind": q["kind"], "decision_id": q["decision_id"], "outcome": q["outcome"]} for q in reqs],
                    "shadow_follow": None if follow is None else {k: follow[k] for k in
                                                                  ("at", "shadow_status", "shadow_reason", "outcome")}})
    return out


# ------------------------------------------------------------------ 订单证据（与 s03ft/plan_sync.py 同一套规则）
def _detail(db, oid):
    row = _latest(db, oid)
    return json.loads(row["detail"]) if row else None


def active(now):
    with _write(now) as (db, _):
        return {r["id"]: (r["pair"], r["submitted"], _detail(db, r["id"]))
                for r in db.execute("SELECT * FROM orders WHERE state IN ('claimed','cancelling','filled')")}


def _snapshot(t):
    from s03ft import plan_sync
    return plan_sync._snapshot(t)


def _append(db, at, row, data, state):
    oid = row["id"]
    old = _detail(db, oid)
    if old == data:
        return
    if old:
        if any(data[k] != old[k] for k in ("trade", "entry", "exchange", "tag")):
            raise ValueError("禁止重绑交易或入场单")
        for k, (kind, status, qty, size) in old["orders"].items():
            new = data["orders"].get(k)
            if (not new or new[0] != kind or new[2] < qty or new[3] != size
                    or (status != "open" and new != old["orders"][k])):
                raise ValueError("订单丢失、成交量回退或终态冲突")
    db.execute("INSERT INTO order_history(id,at,phase,detail) VALUES(?,?,?,?)", (oid, at, data["phase"], market._json(data)))
    if state != row["state"]:
        _move(db, oid, state, at)


def observe(oid, plan, trade, now, exchange):
    """成交回调、轮询、重启恢复共用同一条幂等路径。返回订单阶段。"""
    data = _snapshot(trade)
    with _write(now) as (db, at):
        row = db.execute("SELECT * FROM orders WHERE id=? AND pair=?", (oid, trade.pair)).fetchone()
        if not row or row["state"] not in ("claimed", "cancelling", "filled", "closed"):
            raise ValueError("交易没有对应的已占用临场单")
        d = _read(row)
        request = db.execute("SELECT * FROM entry_request WHERE id=?", (oid,)).fetchone()
        entry = next(o for o in trade.orders if o.order_id == data["entry"])
        if (not request or entry.order_type != "limit" or request["tag"] != trade.enter_tag
                or not math.isclose(request["amount"], entry.ft_amount, rel_tol=1e-9)
                or not math.isclose(request["rate"], entry.ft_price, rel_tol=1e-9)):
            raise ValueError("入场单与占用请求不符")
        if (trade.strategy != STRATEGY or trade.exchange != exchange or trade.is_short != (d["side"] < 0)
                or plan["user"] != TAG + oid or plan["stop"] != d["stop"] or plan["entry"] != d["entry_price"]
                or plan["cap"] != d["entry_price"] or plan["mode"] != "limit"):
            raise ValueError("交易与来源决定不符")
        phase, state = data["phase"], row["state"]
        if state == "closed" and data != _detail(db, oid):
            raise ValueError("已平仓记录不可覆盖")
        if phase == "closed":
            state = "closed"
        elif phase in ("protected", "stop_missing", "reduced"):
            state = "filled"
        elif state == "filled":
            raise ValueError("成交状态不可回退")
        elif phase in ("partial", "verify_cancel"):
            state = "cancelling"
        _append(db, at, row, data, state)
        return phase


def confirm_empty(oid, previous, receipt, now):
    """本地交易消失、曾记录入场单、交易所明确零成交撤销时才释放占用。"""
    k = previous["entry"]
    side, _, qty, size = previous["orders"][k]
    if (qty != 0 or len(previous["orders"]) != 1 or receipt["id"] != k or receipt["side"] != side
            or receipt["status"] not in CANCELLED or market._number(receipt["filled"]) != 0
            or market._number(receipt["amount"]) != size or receipt.get("type") != "limit"):
        raise ValueError("未证实零成交撤单")
    with _write(now) as (db, at):
        row = db.execute("SELECT * FROM orders WHERE id=? AND pair=?", (oid, receipt["symbol"])).fetchone()
        if not row or row["state"] not in ("claimed", "cancelling") or _detail(db, oid) != previous:
            raise ValueError("核对期间单据已变化")
        _read(row)
        data = dict(previous, phase="cancelled", orders={k: [side, receipt["status"], 0, size]})
        _append(db, at, row, data, "cancelled")


# ------------------------------------------------------------------ 命令行（只发编号给本机临场代理）
GATE_URL = "http://127.0.0.1:8776/live"
GATE_TOKEN = os.environ.get("S03_LIVE_GATE_TOKEN_FILE", "/etc/s03/agent-live/gate.token")


def gate_call(body: dict) -> dict:
    import urllib.error
    import urllib.request

    if os.environ.get("S03FT_DRY_RUN") == "1":
        return {"ok": True, "dry_run": True, **body}
    try:
        token = Path(GATE_TOKEN).read_text("utf-8").strip()
    except OSError as e:
        return {"ok": False, "error": f"读取临场代理 token 失败：{type(e).__name__}"}
    req = urllib.request.Request(GATE_URL, method="POST", data=json.dumps(body).encode())
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode() or "{}")
        except (ValueError, OSError):
            return {"ok": False, "error": f"HTTP {e.code}"}
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "error": f"临场代理不可用：{type(e).__name__}"}


PHASE_TEXT = {"pending": "挂单中", "partial": "部分成交", "verify_cancel": "撤单待核对", "protected": "有止损",
              "reduced": "已减仓", "stop_missing": "缺止损", "closed": "已平仓", "cancelled": "已撤销", None: "未取证"}


LOST_TEXT = {"never_arrived": "没有到达交易所，已释放占用", "unfilled": "没有成交，已撤单",
             "closed": "已成交，已自动平仓", "closed_elsewhere": "已成交，但仓位已被别处平掉"}


def status_text(r: dict) -> str:
    """v2.86：live-order status 的中文摘要（手机上看）。完整内容用 --json。"""
    if not r.get("ok"):
        return f"临场单状态读取失败：{r.get('error')} {r.get('detail', '')}".strip()
    risk = r.get("risk") or {}
    blocked = [r["entry_blocked"]] if r.get("entry_blocked") else []
    blocked += list(risk.get("entry_blocked") or []) + list(risk.get("errors") or [])
    guard = r.get("guard") or {}
    blocked += list(guard.get("entry_blocked") or [])
    if risk.get("error"):
        blocked.append(risk["error"])
    if risk.get("halt"):
        blocked.append("当日亏损熔断中")
    if risk.get("streak_until"):
        blocked.append(f"连续亏损冷却到 {risk['streak_until']}")
    lines = ["开仓：" + ("被拦 — " + "；".join(blocked) if blocked else "允许")]
    if guard.get("locked"):
        lines.append(f"已锁定（{guard['locked']['at']}）：" + "；".join(guard["locked"]["reasons"]))
    asked = [o for o in (r.get("confirm") or {}).get("orders") or [] if o["answer"] is None]
    if asked:
        lines.append(f"等你确认 {len(asked)} 份（s03ft live-confirm list）：" + "；".join(f"{o['id']} {o['pair']}" for o in asked))
    orders = r.get("orders") or []
    lines.append(f"活动单 {len(orders)} 份" + ("：" if orders else ""))
    for o in orders:
        side = "多" if o["side"] > 0 else "空"
        extra = []
        if o.get("shadow_follow"):
            extra.append("跟随影子平仓")
        if o.get("issues"):
            extra.append("异常 " + "、".join(o["issues"]))
        lines.append(f"- {o['pair']} {side} {o['state']}（{PHASE_TEXT.get(o.get('last_order_phase'), o.get('last_order_phase'))}）"
                     f" 止损 {o['current_stop']:g}" + (" · " + "；".join(extra) if extra else ""))
    if r.get("pending_requests"):
        lines.append(f"未执行的管理请求 {len(r['pending_requests'])} 条")
    if r.get("issues"):
        lines.append("异常：" + "；".join(f"{i['pair']} {i['kind']} {int(i['age_s'])} 秒" for i in r["issues"]))
    for e in r.get("lost_entries") or []:
        pnl = "" if e.get("gross_pnl") is None else f"，毛盈亏 {e['gross_pnl']:.4g} USDT"
        lines.append(f"答复丢失的入场：{e['pair']} {e['at'][:16]} {LOST_TEXT[e['event']]}{pnl}")
    if r.get("mismatches") is None:
        lines.append("对账：" + (r.get("freqtrade") or "freqtrade 不可用"))
    elif r["mismatches"]:
        lines.append("对账不一致：" + "；".join(f"{m['kind']} {m['pair']}" for m in r["mismatches"]))
    else:
        lines.append("对账：一致")
    return "\n".join(lines)


def add_parser(sub, emit):
    p = sub.add_parser("live-order", help="v2.79 临场单（第三阶段模块 A）：只把编号交给本机临场代理，限独立官方模拟盘")
    p.add_argument("action", choices=["submit", "manage", "show", "cancel", "list", "sync", "guard", "status", "export"])
    p.add_argument("ids", nargs="*", help="submit / manage：决定编号 唤醒编号；show / cancel：单据编号")
    p.add_argument("--book", help="export：执行库路径（默认独立实例的 execution.sqlite）")
    p.add_argument("--shadow", help="export：影子账本路径")
    p.add_argument("--trades", help="export：AgentLive 的 freqtrade 交易库路径")
    p.add_argument("--json", action="store_true")

    def command(a):
        need = {"submit": 2, "manage": 2, "show": 1, "cancel": 1, "list": 0, "sync": 0, "guard": 0, "status": 0, "export": 0}[a.action]
        if len(a.ids) != need:
            return emit({"ok": False, "error": "用法：live-order submit|manage 决定编号 唤醒编号 / show|cancel 单据编号 / "
                                               "list|sync|guard|status / export [--book --shadow --trades]"}, True)
        if a.action == "export":                         # v2.85：离线只读，不经过临场代理
            try:
                return emit({"ok": True, "rows": export(a.book, a.shadow, a.trades)}, True)
            except (OSError, sqlite3.Error, ValueError, KeyError) as e:
                return emit({"ok": False, "error": f"导出失败：{type(e).__name__}", "detail": str(e)[:200]}, True)
        if a.action in ("submit", "manage"):
            body = {"op": a.action, "decision_id": a.ids[0], "wake_id": a.ids[1]}
        elif a.action in ("list", "sync", "guard", "status"):
            body = {"op": a.action}
        else:
            body = {"op": a.action, "order_id": a.ids[0]}
        got = gate_call(body)
        if a.action == "status" and not a.json:
            return emit(got, False, status_text(got))
        return emit(got, True)

    p.set_defaults(fn=command)
