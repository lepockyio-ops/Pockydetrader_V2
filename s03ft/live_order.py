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

from s03ft import live, market, plans, testnet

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


def policy(now: datetime) -> dict:
    """代理与策略各自独立读取。返回边界（只认档位 3、enabled、mode = testnet、已到授权起点）。"""
    b = live.load_bounds(live.LIVE_DIR, live.OWNER_UID)
    why = live.blocked_reason(b, live.read_level(live.LIVE_DIR, live.OWNER_UID), now)
    if why:
        raise ValueError(f"临场单未授权：{why}")
    if b["mode"] != "testnet":
        raise ValueError("边界 mode 不是 testnet（影子模式不下单）")
    if b["exchange"] not in testnet.EXCHANGES:
        raise ValueError("这个交易所没有受支持的官方模拟盘")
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
PRAGMA user_version=1;
"""


def init_book() -> None:
    """只供管理员初始化一次。交易过程中绝不自动重建空库。"""
    path = ROOT / "execution.sqlite"
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)


@contextmanager
def _write(now):
    path = ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError("未知执行库版本")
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
    window = timedelta(minutes=b["limit_valid_min"]) if d["order_type"] == "limit" else timedelta(seconds=IOC_WINDOW_S)
    expires = _stamp(decided + window)
    src = {"entry": entry, "entry_hash": market._hash(entry), "order": d}
    with _write(now) as (db, at):
        if b != policy(now):
            raise ValueError("授权已变更")
        old = db.execute("SELECT * FROM orders WHERE id=?", (decision_id,)).fetchone()
        if old:
            _read(old)
            return {"id": decision_id, "state": old["state"], "duplicate": True}
        if expires <= at:
            raise ValueError("决定已过期")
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
        return out


def list_orders(now: datetime) -> list[dict]:
    with _write(now) as (db, _):
        out = []
        for row in db.execute("SELECT * FROM orders WHERE state IN ('waiting','claimed','cancelling','filled') ORDER BY submitted"):
            ev = _latest(db, row["id"])
            out.append({"id": row["id"], "pair": row["pair"], "state": row["state"], **_read(row),
                        "expires": row["expires"], "last_order_phase": ev["phase"] if ev else None})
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


def add_parser(sub, emit):
    p = sub.add_parser("live-order", help="v2.79 临场单（第三阶段模块 A）：只把编号交给本机临场代理，限独立官方模拟盘")
    p.add_argument("action", choices=["submit", "show", "cancel", "list"])
    p.add_argument("ids", nargs="*", help="submit：决定编号 唤醒编号；show / cancel：单据编号")
    p.add_argument("--json", action="store_true")

    def command(a):
        need = {"submit": 2, "show": 1, "cancel": 1, "list": 0}[a.action]
        if len(a.ids) != need:
            return emit({"ok": False, "error": "用法：live-order submit 决定编号 唤醒编号 / show|cancel 单据编号 / list"}, True)
        if a.action == "submit":
            body = {"op": "submit", "decision_id": a.ids[0], "wake_id": a.ids[1]}
        elif a.action == "list":
            body = {"op": "list"}
        else:
            body = {"op": a.action, "order_id": a.ids[0]}
        return emit(gate_call(body), True)

    p.set_defaults(fn=command)
