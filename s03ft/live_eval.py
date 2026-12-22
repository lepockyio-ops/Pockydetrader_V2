"""v2.82 评估与 v2.83 模拟盘验收。只打开离线快照；唯一写入点是独立目录中的评估登记库。"""
from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import random
import re
import sqlite3
import statistics
from collections import Counter, defaultdict
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from s03ft import live, live_order

PROTOCOL = "v2.82/2"
METRICS = {
    "primary": "mean(net R), max drawdown of cumulative closed R",
    "population": "UTC [start,end), created/opened in window, closed before end",
    "order": "close time then id, simultaneous closes netted for drawdown",
    "shadow": "realized_r including fees, no funding",
    "freqtrade": "close_profit_abs / fw_init_risk",
    "secondary": "median,win rate,payoff,profit factor,worst,loss streak,fill rate,wakes,rejections",
    "uncertainty": "per group avg R, resample active UTC close days, 2000 draws, seed 282, central 95%",
    "matching": "accepted decision -> execution id, wake, immutable source -> request, history -> AgentLive id, tag",
    "paired": "both closed before end, net R delta = agent - shadow, adverse bp = side * (fill / paper - 1) * 1e4",
    "execution": "filled, expired, cancelled / submitted; partial and protection evidence / filled; management outcomes",
    "latency": "first observed positive fill time minus decision time, seconds",
    "evidence": "insufficient when execution missing, unmatched closes, incomplete audit evidence, stop_missing or shadow gaps",
    "decision": "closed >= min_closed, mean >= min_avg_r, drawdown <= max_drawdown_r",
}
_SCOPE = "evaluation-core/1"
# 已发布文件的逐字节 SHA-256（Git LF / Windows CRLF），只用于识别没有 scope 的旧凭证。
_LEGACY = {
    "v2.82/1": {
        "65b31450032f3cadcd8a4fd02e5b87e29286979d9b29416c0d1974d97574c985",  # #30
        "6aff94800c3d2ca44991f09a8e49af106f3cdf4f08ad8e933d0caa16611868fb",
    },
    "v2.82/2": {
        "bcb43103a00f5bf74c9fd02f58fabe1a6e9a4410f27d3b1ff8aa171c16e51c23",  # #34
        "764daa43f17f2f7b962a78e335b29c573feb03b701151ca507b7c3401b811c81",
        "d25163a3af3edc99ca1db84b07175ac8e5c703f7e7133a8169e98f5f8ea4d649",  # #40
        "84c117926f0799ea7d7bdaba39f9a51ed1043f367a117dc94acbcc4adc56d1ab",
    },
}
_LEGACY_CORE = "707b199a2e7acebf9a2efcc1d0cabaf59a53370700df2c466c82630edc2ad742"
REGISTRY = "live-eval.sqlite"
SCHEMA = """
CREATE TABLE journal(seq INTEGER PRIMARY KEY, event TEXT NOT NULL, digest TEXT UNIQUE NOT NULL);
CREATE TRIGGER no_change BEFORE UPDATE ON journal BEGIN SELECT RAISE(ABORT,'append only'); END;
CREATE TRIGGER no_delete BEFORE DELETE ON journal BEGIN SELECT RAISE(ABORT,'append only'); END;
"""
STATES = ("pending", "open", "closed", "expired", "cancelled")


def _now():
    return datetime.now(UTC)


def _dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _time(value, *, ft=False):
    t = datetime.fromisoformat(value)
    if ft and t.tzinfo is None:  # Freqtrade SQLite 以 UTC 存无时区时间
        t = t.replace(tzinfo=UTC)
    _require(t.tzinfo is not None, "时间必须含时区")
    return t.astimezone(UTC)


def _number(value):
    _require(type(value) in (float, int) and math.isfinite(value), "需要有限数字")
    return value


def _file(name):
    p = Path(name)
    _require(p.is_absolute() and p.name != REGISTRY and p == p.resolve() and p.is_file(),
             "使用绝对路径的独立普通文件，不能使用链接或评估登记库")
    return p


@contextmanager
def _snapshot(name):
    """只接受已完成 SQLite 备份的静态副本。immutable 禁止 SQLite 创建共享内存等伴随文件。"""
    path = _file(name)
    _require(not any(Path(str(path) + ext).exists() for ext in ("-wal", "-shm", "-journal")),
             "请提供无伴随文件的完整离线备份")
    digest = _hash(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        _require(db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "快照完整性检查失败")
        yield db, digest
    _require(digest == _hash(path), "读取期间快照发生变化")


def _config(raw, now):
    keys = {"id", "exchange", "pairs", "start", "end", "shadow", "min_closed",
            "min_avg_r", "max_drawdown_r", "max_gap_hours"}
    _require(isinstance(raw, dict) and keys <= raw.keys() <= keys | {"rule", "agent", "execution"}, "登记字段不完整或未知")
    c = dict(raw)
    _require(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", c["id"]), "实验编号无效")
    _require(c["exchange"] in ("okx", "binance", "hyperliquid", "bitget"), "交易所无效")
    pairs = c["pairs"]
    _require(isinstance(pairs, list) and pairs and all(isinstance(p, str) and p.strip() == p and p for p in pairs)
             and len(set(pairs)) == len(pairs), "交易对须为非空且不重复的列表")
    c["pairs"] = sorted(pairs)
    start, end = _time(c["start"]), _time(c["end"])
    _require(now < start < end, "只能登记尚未开始的有效窗口")
    c.update(start=start.isoformat(), end=end.isoformat())
    _require(type(c["min_closed"]) is int and c["min_closed"] > 0 and
             _number(c["max_drawdown_r"]) >= 0 and _number(c["max_gap_hours"]) > 0, "样本、回撤或间隔条件无效")
    _number(c["min_avg_r"])
    _require("agent" not in c or "rule" in c, "临场组须同时登记规则组")
    paths = [c["shadow"]]
    if "execution" in c:
        _require("agent" in c, "执行库须与临场交易库一同登记")
        paths.append(c["execution"])
    for group in ("rule", "agent"):
        if group not in c:
            continue
        src = c[group]
        _require(isinstance(src, dict) and set(src) == {"db", "strategy", "file", "sha256"}, "策略来源字段无效")
        _require(re.fullmatch(r"[A-Za-z_]\w*", src["strategy"]) and
                 (src["strategy"] == "AgentLive") == (group == "agent"), "策略组别无效")
        _require(Path(src["file"]).suffix == ".py" and _hash(_file(src["file"])) == src["sha256"],
                 "登记策略文件或哈希不匹配")
        paths.append(src["db"])
    _require(all(Path(p).is_absolute() and Path(p).name != REGISTRY and Path(p).resolve() == Path(p)
                 for p in paths) and len(set(paths)) == len(paths), "各组须单独指定快照绝对路径")
    return {**c, "protocol": PROTOCOL, "metrics": METRICS, "fingerprint_scope": _SCOPE,
            "evaluator_sha256": _engine_digest()}


def _link(previous, seq, event):
    return hashlib.sha256(_dump([previous, seq, event]).encode()).hexdigest()


def _history(db):
    history, head = {}, ""
    records = db.execute("SELECT seq,event,digest FROM journal ORDER BY seq")
    for index, (seq, body, digest) in enumerate(records, 1):
        event = json.loads(body, object_pairs_hook=live._unique)
        _require(seq == index and _link(head, seq, event) == digest, "登记链损坏")
        key, kind = event["id"], event["kind"]
        if kind == "register":
            _require(key not in history and _time(event["at"]) < _time(event["data"]["start"]), "登记顺序异常")
            history[key] = {"receipt": digest, "registration": event}
        else:
            _require(kind in ("result", "abort") and key in history and "final" not in history[key], "终态异常")
            history[key]["final"] = event
        head = digest
    return history, head


@contextmanager
def _registry(directory, *, write=False, create=False):
    path = Path(directory) / REGISTRY
    _require(not path.is_symlink(), "登记库不能是链接")
    if create and not path.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)
    _require(path.is_file() and path.stat().st_nlink == 1, "缺少独立登记库")
    uri = path.resolve().as_uri()
    # 先只读核验身份，误把交易库放到此处也不初始化、不迁移。
    with closing(sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)) as probe:
        objects = set(probe.execute("SELECT type,name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"))
        _require(objects == {("table", "journal"), ("trigger", "no_change"), ("trigger", "no_delete")},
                 "不是评估登记库")
    with closing(sqlite3.connect(uri + ("?mode=rw" if write else "?mode=ro"), uri=True)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        history, head = _history(db)
        yield db, history, head


def _append(db, head, key, kind, data, now):
    event = {"id": key, "kind": kind, "data": data, "at": now.isoformat()}
    seq = db.execute("SELECT count(*)+1 FROM journal").fetchone()[0]
    digest = _link(head, seq, event)
    db.execute("INSERT INTO journal VALUES (?,?,?)", (seq, _dump(event), digest))
    return digest


def _without_id(config):
    return {k: v for k, v in config.items() if k not in ("id", "fingerprint_scope", "evaluator_sha256")}


def register(directory, raw):
    with _registry(directory, write=True, create=True) as (db, history, head):
        now = _now()
        c = _config(raw, now)
        _require(c["id"] not in history, "编号已登记，不可修改或复用")
        _require(all(_without_id(c) != _without_id(entry["registration"]["data"]) for entry in history.values()),
                 "不能换编号重复登记同一实验")
        now = _now()
        _require(now < _time(c["start"]), "登记时窗口已开始")
        receipt = _append(db, head, c["id"], "register", c, now)
        return {"receipt": receipt, "config": c, "registered_at": now.isoformat()}


def _ratio(a, b):
    return _number(a / b) if b else None


def _stats(rows):
    ordered = sorted(rows, key=lambda r: (r["closed"], r["id"]))
    values = [r["r"] for r in ordered]
    wins = [x for x in values if x > 0]
    losses = [-x for x in values if x < 0]
    totals = defaultdict(list)
    streak = longest = 0
    for r in ordered:
        totals[r["closed"]].append(r["r"])
        streak = streak + 1 if r["r"] < 0 else 0
        longest = max(streak, longest)
    equity = peak = dd = 0.0
    for group in totals.values():
        equity = _number(equity + math.fsum(group))
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    return {"n": len(values), "avg_r": _ratio(math.fsum(values), len(values)),
            "median_r": statistics.median(values) if values else None,
            "win_rate": _ratio(len(wins), len(values)), "max_drawdown_r": dd if values else None,
            "worst_r": min(values, default=None), "longest_loss_streak": longest if values else None,
            "payoff": _ratio(statistics.fmean(wins), statistics.fmean(losses)) if wins and losses else None,
            "profit_factor": _ratio(math.fsum(wins), math.fsum(losses))}


def _day_interval(rows):
    # 描述性区间。保留同日交易的相关性，不用于判定达标，也不把无交易日当作零收益交易。
    days = defaultdict(list)
    for r in rows:
        days[r["closed"].date()].append(r["r"])
    if len(days) < 2:
        return None
    blocks = [(math.fsum(days[d]), len(days[d])) for d in sorted(days)]
    rng = random.Random(282)
    draws = []
    for _ in range(2000):
        totals, sizes = zip(*rng.choices(blocks, k=len(blocks)))
        draws.append(math.fsum(totals) / sum(sizes))
    draws.sort()
    return [draws[49], draws[1949]]


def _summary(rows, c, problems):
    stats = _stats(rows)
    stats["avg_r_day_interval_95"] = _day_interval(rows)
    if stats["n"] < c["min_closed"]:
        problems.append("样本不足")
    passed = not problems and stats["avg_r"] >= c["min_avg_r"] and stats["max_drawdown_r"] <= c["max_drawdown_r"]
    groups = {}
    for dim in ("pair", "side", "confidence", "event"):
        buckets = defaultdict(list)
        for r in rows:
            for label in (r.get("event", []) if dim == "event" else [r.get(dim)]):
                if label is not None:
                    buckets[label].append(r)
        if buckets:
            groups[dim] = {k: _stats(v) for k, v in buckets.items()}
    return {"closed": stats, "by": groups, "issues": problems,
            "criteria": "证据不足" if problems else "达到登记指标" if passed else "未达到登记指标"}


def _shadow(c, paper=None):
    start, end = _time(c["start"]), _time(c["end"])
    pairs = set(c["pairs"])
    wakes, entries, rows = {}, {}, []
    actions, reasons, states, fired = Counter(), Counter(), Counter(), Counter()
    types = defaultdict(Counter)
    rejected = 0
    with _snapshot(c["shadow"]) as (db, digest):
        for w in db.execute("SELECT wake_id, at, status FROM wakes"):
            at = _time(w["at"])
            if start <= at < end:
                _require(w["status"] in ("ok", "trader_invalid", "trader_failed"), "唤醒状态异常")
                wakes[w["wake_id"]] = (at, w["status"])
        for pair, event, at in db.execute("SELECT pair,event,at FROM fired"):
            if pair in pairs and start <= _time(at) < end:
                fired[event] += 1
        for d in db.execute("SELECT id,wake_id,at,pair,action,accepted,rejections FROM decisions"):
            at = _time(d["at"])
            if not start <= at < end or d["pair"] not in pairs:
                continue
            _require(d["wake_id"] in wakes and wakes[d["wake_id"]][0] == at, "决策缺少对应唤醒")
            errors = json.loads(d["rejections"])
            _require(isinstance(errors, list) and all(isinstance(x, str) for x in errors)
                     and d["accepted"] == int(not errors), "决策与拒绝原因冲突")
            action = d["action"]
            actions[action if action in live.ACTIONS else "invalid"] += 1
            if errors:
                rejected += 1
                reasons.update(x.split("（")[0].split(" ")[0][:40] for x in errors)
            elif action in live.ENTER:
                _require(wakes[d["wake_id"]][1] == "ok", "异常唤醒不能作为有效开仓来源")
                entries[d["id"]] = (d["pair"], live.ENTER[action], at)
            else:
                _require(action in live.ACTIONS, "接受了未知动作")
        for p in db.execute("SELECT * FROM positions"):
            at = _time(p["created_at"])
            if not start <= at < end or p["pair"] not in pairs:
                continue
            _require(entries.pop(p["decision_id"], None) == (p["pair"], p["side"], at), "持仓重复或决策不匹配")
            status, kind = p["status"], p["order_type"]
            _require(status in STATES and kind in live.ORDER_TYPES, "持仓状态或类型异常")
            entry = _time(p["entry_at"]) if p["entry_at"] else None
            closed = _time(p["closed_at"]) if p["closed_at"] else None
            _require((entry is not None) == (status in ("open", "closed")) and
                     (closed is not None) == (status in ("closed", "cancelled", "expired")) and
                     (entry is None or entry >= at) and (closed is None or closed >= (entry or at)), "持仓时间异常")
            # 仅按时间还原窗口末状态，绝不把截止后发生的平仓或部分减仓 R 带入。
            if closed and closed >= end:
                status = "open" if entry and entry < end else "pending"
            if entry and entry >= end:
                status = "pending"
            states[status] += 1
            types[kind][status] += 1
            if paper is not None:
                paper[p["decision_id"]] = {"status": status, "pair": p["pair"], "kind": kind,
                                           "side": p["side"], "at": at, "position_id": p["id"],
                                           "r": p["realized_r"] if status == "closed" else None,
                                           "price": p["entry_price"] if status in ("open", "closed") else None}
            if status != "closed":
                continue
            _require(p["remaining"] == 0 and _number(p["entry_price"]) > 0 and
                     p["entry_price"] != _number(p["stop0"]), "平仓数量或初始风险异常")
            conf = _number(p["confidence"])
            _require(0 <= conf <= 1, "置信度异常")
            events = json.loads(p["events"])
            _require(isinstance(events, list) and all(isinstance(e, dict) and e.get("event") in live.EVENTS
                                                      for e in events), "持仓事件异常")
            rows.append({"id": p["id"], "pair": p["pair"], "side": "long" if p["side"] == 1 else "short",
                         "closed": closed, "r": _number(p["realized_r"]),
                         "confidence": "<0.6" if conf < .6 else "0.6–0.8" if conf < .8 else "≥0.8",
                         "event": sorted({e["event"] for e in events} or {"interval"})})
    _require(not entries, "已接受的开仓决策缺少持仓")
    times = sorted(at for at, status in wakes.values() if status == "ok")
    gaps = [(b - a).total_seconds() / 3600 for a, b in zip([start, *times], [*times, end])]
    issues = [] if times and max(gaps) <= c["max_gap_hours"] else ["有效唤醒覆盖不足"]
    counts = Counter(status for _, status in wakes.values())
    return {**_summary(rows, c, issues), "sha256": digest, "wakes": dict(counts),
            "wake_ok_rate": _ratio(counts["ok"], len(wakes)), "max_gap_hours": max(gaps),
            "fired": dict(fired), "actions": dict(actions), "rejections": dict(reasons),
            "rejected_rate": _ratio(rejected, actions.total()), "no_trade_rate": _ratio(actions["no_trade"], actions.total()),
            "positions": {s: states[s] for s in STATES},
            "fill_rate": {k: _ratio(v["open"] + v["closed"], v.total()) for k, v in types.items()}}


def _trades(c, group, trades=None):
    src = c[group]
    _require(_hash(_file(src["file"])) == src["sha256"], "策略与登记版本不一致")
    start, end = _time(c["start"]), _time(c["end"])
    rows, missing, unclosed = [], [], 0
    with _snapshot(src["db"]) as (db, digest):
        risks = defaultdict(list)
        for tid, risk in db.execute("SELECT ft_trade_id,cd_value FROM trade_custom_data WHERE cd_key='fw_init_risk'"):
            risks[tid].append(risk)
        seen = set()
        extra = ", enter_tag, open_rate" if trades is not None else ""
        for t in db.execute(f"""SELECT id, strategy, exchange, pair, is_short, open_date, close_date,
                                       is_open, close_profit_abs{extra} FROM trades"""):
            opened = _time(t["open_date"], ft=True)
            if not start <= opened < end or t["pair"] not in c["pairs"]:
                continue
            tid = t["id"]
            _require(tid not in seen and t["strategy"] == src["strategy"] and t["exchange"] == c["exchange"],
                     "交易重复或交易所、策略不符")
            seen.add(tid)
            _require(t["is_short"] in (0, 1) and t["is_open"] == int(t["close_date"] is None), "交易状态异常")
            closed = _time(t["close_date"], ft=True) if not t["is_open"] else None
            if trades is not None:
                trades[tid] = {"pair": t["pair"], "side": -1 if t["is_short"] else 1, "tag": t["enter_tag"],
                               "opened": opened, "closed": closed if closed and closed < end else None,
                               "price": t["open_rate"], "r": None}
            if closed is None or closed >= end:
                unclosed += 1
                continue
            _require(closed >= opened, "平仓早于开仓")
            try:
                risk = float(risks[tid][0]) if len(risks[tid]) == 1 else None
                _require(_number(risk) > 0, "初始风险无效")
                net = _number(_number(t["close_profit_abs"]) / risk)
            except (ValueError, TypeError, OverflowError):
                missing.append(tid)
                continue
            if trades is not None:
                trades[tid]["r"] = net
            rows.append({"id": tid, "pair": t["pair"], "side": "short" if t["is_short"] else "long",
                         "r": net, "closed": closed})
    issues = ["初始风险或净盈亏无效"] if missing else []
    if group == "agent" and trades is None:
        issues.append("缺少 orders 契约核验，仅描述交易库样本" if c["protocol"] == "v2.82/1"
                      else "未登记执行库，仅描述交易库样本")
    return {**_summary(rows, c, issues), "sha256": digest, "unclosed": unclosed, "missing_r_ids": sorted(missing)}


# ------------------- v2.79/v2.80 执行证据。只用纯查询和来源核验，绝不调用执行库的写事务。
def _audit(db, order, end):
    oid = order["id"]
    changes = [(_time(at), state) for at, state in db.execute(
        "SELECT at,state FROM audit WHERE id=? ORDER BY seq", (oid,))]
    _require(changes and changes[0] == (_time(order["submitted"]), "waiting")
             and changes[-1] == (_time(order["updated"]), order["state"]), "订单与审计首尾不一致")
    transitions = {"waiting": {"claimed", "expired", "invalidated", "cancelled"},
                   "claimed": {"filled", "cancelling", "closed", "cancelled"},
                   "cancelling": {"filled", "closed", "cancelled"}, "filled": {"closed"}}
    for (a, old), (b, new) in zip(changes, changes[1:]):
        _require(a <= b and new in transitions.get(old, ()), "订单审计状态或时间回退")
    visible = [(at, state) for at, state in changes if at < end]
    claim = next((at for at, state in visible if state == "claimed"), None)
    return visible[-1][1], claim


def _source(shadow, order, paper):
    oid = order["id"]
    current = live.accepted_entry(shadow, oid, order["wake_id"])
    source = json.loads(order["source"], object_pairs_hook=live._unique)["entry"]
    _require(isinstance(source, dict) and isinstance(source["paper"], dict), "缺少纸面来源")
    terms = live_order._read(order)  # 只校验原始来源哈希和从决策推导的下单要素
    _require(source["decision"] == current["decision"] and source["at"] == current["at"]
             and terms["stop"] == current["paper"]["stop0"] and terms["risk_scale"] == current["paper"]["risk_scale"]
             and terms["confidence"] == current["paper"]["confidence"]
             and terms["pair"] == paper["pair"] and terms["side"] == paper["side"]
             and terms["order_type"] == paper["kind"] and _time(order["submitted"]) >= paper["at"],
             "订单与原始开仓决定不一致")
    # 持仓后来可成交、减仓、收紧及平仓。只比对开仓时即固定的字段。
    for field in ("id", "decision_id", "pair", "side", "created_at", "order_type", "limit_price", "stop0",
                  "risk_scale", "confidence", "expected_hold_days"):
        _require(source["paper"][field] == current["paper"][field], "纸面持仓来源不一致")
    price = paper["price"] if paper["kind"] == "ioc" else current["paper"]["limit_price"]
    _require(terms["entry_price"] == price, "原始下单价格与纸面来源不符")


def _quantities(detail, side, request):
    entry = detail["entry"]
    orders = detail["orders"]
    _require(isinstance(orders, dict) and entry in orders, "缺少入场单")
    entry_side = "buy" if side == 1 else "sell"
    exited = 0.
    for key, (kind, status, qty, size) in orders.items():
        _require(kind in ("buy", "sell", "stoploss") and (key == entry) == (kind == entry_side)
                 and status in live_order.CANCELLED | {"open", "closed"}
                 and 0 <= _number(qty) <= _number(size) and size > 0, "订单方向、状态或数量异常")
        if key != entry:
            exited += qty
    _, status, filled, amount = orders[entry]
    _require(math.isclose(amount, request["amount"], rel_tol=1e-9), "入场数量与占用请求不符")
    phase = detail["phase"]
    if phase == "closed":
        _require(filled > 0 and math.isclose(filled, exited, rel_tol=1e-9)
                 and all(o[1] != "open" for o in orders.values()), "已平仓订单数量未核平")
    elif phase in ("cancelled", "verify_cancel"):
        _require(not filled and len(orders) == 1 and status in live_order.CANCELLED, "零成交撤单证据异常")
    elif phase in ("pending", "partial"):
        _require(status == "open" and len(orders) == 1 and (filled > 0) == (phase == "partial"), "挂单证据异常")
    else:
        _require(phase in ("protected", "reduced", "stop_missing") and status != "open" and filled > exited,
                 "持仓证据异常")
        protection = any(o[0] == "stoploss" and o[1] == "open" and o[3] - o[2] >= filled - exited
                         for o in orders.values())
        _require(protection == (phase != "stop_missing") and (not protection or (phase == "reduced") == (exited > 0)),
                 "止损或减仓证据与阶段不一致")
    return filled


def _history_at(db, oid, claim, end, exchange, paper):
    request = db.execute("SELECT tag,amount,rate FROM entry_request WHERE id=?", (oid,)).fetchone() if claim else None
    if request:
        _require(isinstance(request["tag"], str) and request["tag"].endswith("|u=al-" + oid) and _number(request["amount"]) > 0
                 and _number(request["rate"]) > 0, "占用请求与决定不符")
    previous = first_fill = None
    last_at = claim
    phases = set()
    for at, phase, raw in db.execute("SELECT at,phase,detail FROM order_history WHERE id=? ORDER BY seq", (oid,)):
        at = _time(at)
        if at >= end:
            continue
        _require(claim and last_at <= at, "订单证据早于占用或时间回退")
        if not request:
            return None, None, phases
        detail = json.loads(raw, object_pairs_hook=live._unique)
        _require(detail["phase"] == phase and detail["exchange"] == exchange and detail["tag"] == request["tag"]
                 and type(detail["trade"]) is int and detail["trade"] > 0, "订单阶段、交易所或标签冲突")
        filled = _quantities(detail, paper["side"], request)
        if previous:
            _require(previous["phase"] not in ("closed", "cancelled") and
                     all(previous[k] == detail[k] for k in ("trade", "entry")), "订单终态被覆盖或交易被重绑")
            for k, old in previous["orders"].items():
                new = detail["orders"].get(k)
                _require(new and new[0] == old[0] and new[3] == old[3] and new[2] >= old[2]
                         and (old[1] == "open" or old == new), "订单丢失或已成交数量回退")
        if filled and first_fill is None:
            first_fill = at
        phases.add(phase)
        previous, last_at = detail, at
    return previous, first_fill, phases


def _management(db, shadow, oid, start, end):
    items = []
    for req in live_order._requests(db, oid):
        at = _time(req["at"])
        if at >= end:
            continue
        m = live.accepted_manage(shadow, req["decision_id"], req["wake_id"])
        d = m["decision"]
        _require(m["entry_decision_id"] == oid and start <= _time(m["at"]) <= at
                 and req["kind"] == d["action"] and req["stop"] == d.get("stop")
                 and req["fraction"] == d.get("fraction"), "管理请求与影子决策不符")
        done = _time(req["outcome_at"]) if req["outcome_at"] else None
        _require(done is None or at <= done, "管理结果早于请求")
        result = req["outcome"] if done and done < end else "pending"
        allowed = {"tighten": {"applied", "not_tighter", "too_close_to_price", "not_authorized", "invalid_price"},
                   "reduce": {"reduce_signalled", "not_reducible"}, "exit": {"exit_signalled"}}
        if result != "pending" and result not in allowed[req["kind"]]:
            result = "unknown"
        items.append({"kind": req["kind"], "decision_id": req["decision_id"], "outcome": result})
    return items


def _match(db, shadow, order, paper, c, end, trades, seen, version):
    oid = order["id"]
    _source(shadow, order, paper)
    state, claim = _audit(db, order, end)
    detail, first, phases = _history_at(db, oid, claim, end, c["exchange"], paper)
    item = {"decision_id": oid, "position_id": paper["position_id"], "pair": paper["pair"],
            "side": paper["side"], "order_type": paper["kind"], "shadow_state": paper["status"],
            "state": state, "phase": detail["phase"] if detail else None, "filled": None,
            "management": _management(db, shadow, oid, paper["at"], end) if version == 2 else None}
    if not detail:
        if claim:
            item["issue"] = "missing_execution_evidence"
        else:
            item["filled"] = False
        return item
    phase, tid = detail["phase"], detail["trade"]
    _require((state == "closed") == (phase == "closed") and (state == "cancelled") == (phase == "cancelled")
             and (state == "filled") == (phase in ("protected", "reduced", "stop_missing")), "审计状态与订单阶段冲突")
    _require(tid not in seen, "同一临场交易不能重复归因")
    seen.add(tid)
    _, status, qty, size = detail["orders"][detail["entry"]]
    item.update(trade_id=tid, filled=bool(qty), partial=0 < qty < size, stop_missing="stop_missing" in phases,
                protected=bool(phases & {"protected", "reduced"}))
    if not qty:
        return item  # 零成交撤单可被 Freqtrade 删除，不能据此造交易
    item["first_fill_evidence_s"] = (first - paper["at"]).total_seconds()
    trade = trades.get(tid)
    if trade is None:
        item["issue"] = "missing_trade"
        return item
    _require(trade["tag"] == detail["tag"] and trade["side"] == paper["side"] and trade["pair"] == paper["pair"]
             and paper["at"] <= trade["opened"] <= first, "交易与临场决定不匹配")
    if phase == "closed" and trade["closed"]:
        _require(trade["closed"] <= _time(order["updated"]), "交易平仓晚于执行库确认")
    if (phase == "closed") != bool(trade["closed"]):
        item["issue"] = "incomplete_close_evidence"
        return item
    if status != "open" and paper["price"] is not None:
        _require(_number(trade["price"]) > 0 and _number(paper["price"]) > 0, "成交均价异常")
        item["adverse_entry_bps"] = _number((trade["price"] / paper["price"] - 1) * paper["side"] * 10000)
    if phase == "closed" and trade["r"] is not None and paper["r"] is not None:
        item.update(agent_r=trade["r"], shadow_r=paper["r"], delta_r=trade["r"] - paper["r"])
    return item


def _execution(c, groups, paper, trades):
    start, end = _time(c["start"]), _time(c["end"])
    items, seen = {}, set()
    with _snapshot(c["execution"]) as (db, digest), _snapshot(c["shadow"]) as (shadow, source):
        _require(source == groups["shadow"]["sha256"] and digest not in {g["sha256"] for g in groups.values()},
                 "影子快照已改变或执行库与其他组重复")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        _require(version in (1, 2), "未知执行库版本")
        for order in db.execute("SELECT * FROM orders ORDER BY submitted,id"):
            if order["pair"] not in c["pairs"] or not start <= _time(order["submitted"]) < end:
                continue
            oid = order["id"]
            if oid not in paper:
                row = shadow.execute("SELECT at FROM decisions WHERE id=?", (oid,)).fetchone()
                if row and _time(row["at"]) < start:
                    continue
                raise ValueError("临场单没有匹配的影子开仓")
            _require(oid not in items, "重复临场单")
            items[oid] = _match(db, shadow, order, paper[oid], c, end, trades, seen, version)
    rows = list(items.values())
    closed_ids = {r["trade_id"] for r in rows if r["phase"] == "closed"}
    unmatched = sorted(tid for tid, trade in trades.items() if trade["closed"] and tid not in closed_ids)
    issues = []
    if unmatched:
        issues.append("临场平仓缺少订单证据")
    if any("issue" in r for r in rows):
        issues.append("执行证据不完整")
    if any(r.get("stop_missing") for r in rows):
        issues.append("发现缺失止损保护的记录")
    if not rows or groups["shadow"]["issues"]:
        issues.append("订单或影子样本不足")
    if any(r["phase"] == "closed" and r["shadow_state"] == "closed" and "delta_r" not in r for r in rows):
        issues.append("配对平仓缺少净 R")
    summary = {}
    for key in ("delta_r", "adverse_entry_bps", "first_fill_evidence_s"):
        values = [r[key] for r in rows if key in r]
        summary[key] = {"n": len(values), "mean": statistics.fmean(values) if values else None}
    rates = {}
    for kind in live.ORDER_TYPES:
        subset = [r for r in rows if r["order_type"] == kind]
        filled = sum(r["filled"] is True for r in subset)
        unknown = sum(r["filled"] is None for r in subset)
        rates[kind] = {"submitted": len(subset), "filled": filled, "unknown": unknown,
                       "fill_rate": None if unknown else _ratio(filled, len(subset)),
                       "expired": sum(r["state"] == "expired" for r in subset),
                       "cancelled": sum(r["state"] == "cancelled" for r in subset),
                       "partial": sum(bool(r.get("partial")) for r in subset),
                       "protected": sum(bool(r.get("protected")) for r in subset)}
        for key in ("expired", "cancelled"):
            rates[kind][key + "_rate"] = _ratio(rates[kind][key], len(subset))
        for key in ("partial", "protected"):
            rates[kind][key + "_rate"] = None if unknown else _ratio(rates[kind][key], filled)
    management = Counter((r["kind"], r["outcome"]) for row in rows for r in row["management"] or ())
    summary["management"] = ([{"kind": k, "outcome": o, "n": n} for (k, o), n in sorted(management.items())]
                             if version == 2 else None)
    return {"version": version, "sha256": digest, "orders": rows, "by_type": rates, "summary": summary,
            "shadow_only": sorted(paper.keys() - items.keys()), "unmatched_closed": unmatched, "issues": issues}


def _engine_digest():
    """固定计算、取样和来源校验的源码与常量。维护计算依赖时同步维护此清单。"""
    functions = (_dump, _hash, _require, _time, _number, _file, _snapshot, _ratio, _stats, _day_interval,
                 _summary, _shadow, _trades, _audit, _source, _quantities, _history_at, _management,
                 _match, _execution, _evaluate, live.accepted_entry, live.accepted_manage, live.shape,
                 live._num, live._text, live._unique, live_order._read, live_order._order, live_order._requests,
                 live_order.market._hash, live_order.market._json)
    constants = (STATES, live.ENTER, live.MANAGE, live.ACTIONS, live.ORDER_TYPES, live.EVENTS,
                 live.MAX_REASON, live.MAX_EVIDENCE, live.MAX_EVIDENCE_ITEM, sorted(live_order.CANCELLED),
                 {k: sorted(v) for k, v in live.DECISION_KEYS.items()},
                 [(p.pattern, p.flags) for p in (live.WAKE_RE, live.PAIR_RE)])
    sources = [inspect.getsource(f).replace("\r\n", "\n") for f in functions]
    return hashlib.sha256(_dump([constants, sources]).encode()).hexdigest()


def _compatible(c):
    protocol = c["protocol"]
    metrics = METRICS
    if protocol == "v2.82/1":
        if "execution" in c:
            return False
        metrics = {k: METRICS[k] for k in ("primary", "population", "order", "shadow", "freqtrade",
                                           "secondary", "uncertainty", "decision")}
    if c["metrics"] != metrics:
        return False
    if "fingerprint_scope" in c:
        return (protocol == PROTOCOL and c["fingerprint_scope"] == _SCOPE
                and c["evaluator_sha256"] == _engine_digest())
    return c["evaluator_sha256"] in _LEGACY.get(protocol, ()) and _engine_digest() == _LEGACY_CORE


def _evaluate(c):
    paired = "execution" in c
    paper, trades = {}, {}
    groups = {"shadow": _shadow(c, paper if paired else None)}
    for group in ("rule", "agent"):
        if group in c:
            groups[group] = _trades(c, group, trades if paired and group == "agent" else None)
    _require(len({g["sha256"] for g in groups.values()}) == len(groups), "不同组不能复用同一快照")
    extra = {}
    if paired:
        evidence = _execution(c, groups, paper, trades)
        extra["execution"] = evidence
        if evidence["issues"]:
            groups["agent"]["issues"].extend(evidence["issues"])
            groups["agent"]["criteria"] = "证据不足"
    differences = {}
    for left, right in (("shadow", "rule"), ("agent", "rule"), ("agent", "shadow")):
        if left in groups and right in groups:
            a, b = groups[left]["closed"], groups[right]["closed"]
            differences[f"{left}-{right}"] = {
                k: a[k] - b[k] if a["n"] and b["n"] else None for k in ("avg_r", "max_drawdown_r")}
    return {"groups": groups, "descriptive_deltas": differences, **extra,
            "notes": ["同池同期独立样本，未逐笔配对。交易库不能单独证明订单来源或官方模拟环境。"
                      if c["protocol"] == "v2.82/1" else "组间差为独立样本统计，逐笔配对仅见 execution。离线副本不能证明官方模拟环境。",
                      "影子已扣双边费用，未计资金费。回撤仅按已平仓累计 R 计算。",
                      "指标结果不授权交易、切换档位或解除锁定。"]}


def run(directory, action, key=None, receipt=None):
    write = action in ("shadow", "compare", "abort")
    with _registry(directory, write=write) as (db, history, head):
        if action == "list":
            return {"experiments": [{"id": k, "state": v.get("final", {}).get("kind", "registered")}
                                    for k, v in history.items()], "head": head}
        _require(key in history, "实验未登记")
        item = history[key]
        _require(item["receipt"] == receipt, "登记凭证不匹配")
        _require(_now() >= _time(item["registration"]["at"]), "本机时间早于登记时间")
        c = item["registration"]["data"]
        if action == "verify" and "final" not in item:
            return {"head": head, **item, "evaluator_compatible": _compatible(c)}
        if action in ("verify", "report"):
            return {"head": head, **item}
        _require(write and "final" not in item, "实验已结束或命令无效")
        now = _now()
        if action == "abort":
            result, kind = {}, "abort"
        else:
            _require(action == ("compare" if "rule" in c else "shadow"), "必须按登记组别结算")
            _require(now >= _time(c["end"]), "评估尚未结束")
            _require(_compatible(c), "请使用登记时的评估版本")
            result, kind = _evaluate(c), "result"
        digest = _append(db, head, key, kind, result, now)
        return {"id": key, "state": kind, "receipt": receipt, "head": digest, **result}


def check(snapshot):
    # live.connect 会建表；仅复用 report 的 SELECT 逻辑，不打开边界或档位文件。
    with _snapshot(snapshot) as (db, digest):
        db.execute("SELECT pair,event,at FROM fired LIMIT 0")
        db.execute("SELECT wake_id,at,status FROM wakes LIMIT 0")
        db.execute("SELECT id,wake_id,at,pair,action,accepted,rejections FROM decisions LIMIT 0")
        db.execute("""SELECT id,decision_id,pair,side,created_at,entry_at,entry_price,stop0,closed_at,
                             status,order_type,remaining,realized_r,confidence,events FROM positions LIMIT 0""")
        report = live.report(db)
        return {"sha256": digest, "wakes": report["wakes"], "positions": report["positions"],
                "scope": "整份影子快照，仅核对计数"}


# v2.83：只核验离线材料，不从文件中获取命令、路径或交易接口。
VENUES = {"okx": "okx_demo", "binance": "binance_demo", "hyperliquid": "hyperliquid_testnet", "bitget": None}
PASS, FAIL, INCOMPLETE, ABSENT, NA = "通过", "不通过", "证据不足", "未执行", "不适用"
LAYERS = {
    "code": ("revision",),
    "offline": ("tests",),
    "functional": ("environment", "isolation", "limit", "ioc", "no_stop", "protection", "cancel", "partial",
                   "manage", "risk", "rollback", "recovery", "reconcile", "follow"),
    "continuous": ("continuity", "evaluation"),
}


def _cases(exchange):
    return {
        "revision": {"installed_commit_matches": True, "agent_live": True, "live_risk": True, "live_eval": True},
        "tests": {"full_suite": True, "validation_executed": True, "failures": 0, "errors": 0, "validation_skipped": 0},
        "environment": {"venue": VENUES[exchange], "testnet_only": True, "dry_run": False, "production_routes": 0},
        "isolation": {"bot": live_order.BOT, "strategy": "AgentLive", "separate_db": True, "started_paused": True},
        "limit": {"limit_accepted": True, "fill_observed": True, "duplicate_entries": 0},
        "ioc": {"capped_limit": True, "cancel_on_first_timeout": True, "market_fallback": False},
        "no_stop": {"rejected": True, "orders_created": 0},
        "protection": {"exchange_stop": True, "unprotected_quantity": 0},
        "cancel": {"cancel_confirmed": True, "expired_released": True, "orphan_orders": 0},
        "partial": {"partial_observed": True, "remainder_cancelled": True, "filled_quantity_protected": True},
        "manage": {"tighter_stop": True, "reduction_filled": True, "exit_filled": True, "foreign_position_changed": False},
        "risk": {"daily_block": True, "streak_block": True, "pair_block": True, "exit_allowed": True},
        "rollback": {"prior_stages_accepted": True, "baseline_restored": True, "locked": True, "auto_unlock": False},
        "recovery": {"disconnect_observed": True, "restart_reconciled": True, "duplicate_entries": 0},
        "reconcile": {"trade_without_order": 0, "order_without_trade": 0, "stuck": 0, "pending_management": 0},
        "follow": {"shadow_ended": True, "follow_recorded": True, "exit_reason": "al_shadow_exit", "exit_filled": True},
        "continuity": {"automatic": True, "manual_backfills": 0, "unresolved_alerts": 0, "window_complete": True},
    }


def _evidence_path(root, name):
    path = root / name
    _require(not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1 and path.stat().st_size > 0,
             "缺少独立的非空证据文件")
    return path


def _evidence_json(text):
    obj = json.loads(text, object_pairs_hook=live._unique)
    _require(isinstance(obj, dict), "证据格式无效")
    return obj


def _case(root, name, digest, expected, now, exchange, revision):
    if digest is None:
        return {"status": ABSENT}
    path = _evidence_path(root, name + ".txt")
    _require(_hash(path) == digest, "脱敏记录摘要不符")
    with path.open("rb") as f:
        record = _evidence_json(f.readline(16384).decode("utf-8"))
        _require(any(block.strip() for block in iter(lambda: f.read(65536), b"")), "缺少脱敏原始输出")
    _require(_hash(path) == digest, "记录发生变化")
    _require(set(record) == {"at", "exchange", "revision", "case", "observed"} and
             record["exchange"] == exchange and record["revision"] == revision and record["case"] == name,
             "用例来源不匹配")
    at = _time(record["at"])
    _require(at <= now, "证据时间在未来")
    result = {"at": at.isoformat(), "sha256": digest}
    facts = record["observed"]
    if facts is None:
        return {**result, "status": NA}
    _require(isinstance(facts, dict) and facts.keys() == expected.keys(), "观察字段不完整")
    mismatches = [k for k, v in expected.items() if type(facts[k]) is not type(v) or facts[k] != v]
    return {**result, "status": FAIL if mismatches else PASS, "mismatches": mismatches}


def _follow_summary(snapshots, orders, start, end):
    """只查已纳入实验的订单。跟随请求、发出信号与最终成交是不同的证据。"""
    book = snapshots["execution"]
    if not live_order._has_follow(book):
        return None
    counts = dict(requests=0, signals=0, closed_by_follow=0, other_exit=0, unclosed=0)
    for order in orders:
        oid = order["decision_id"]
        follow = live_order._follow(book, oid)
        if not follow or not start <= _time(follow["at"]) < end:
            continue
        at = _time(follow["at"])
        pos = snapshots["shadow"].execute(
            "SELECT status,closed_at FROM positions WHERE decision_id=?", (oid,)).fetchone()
        _require(pos and pos["status"] == follow["shadow_status"] and pos["status"] in live_order.SHADOW_ENDED
                 and _time(pos["closed_at"]) <= at, "跟随请求与影子持仓不符")
        counts["requests"] += 1
        signal = _time(follow["outcome_at"]) if follow["outcome_at"] else None
        signalled = signal is not None and signal < end
        if signalled:
            _require(signal >= at and follow["outcome"] == "exit_signalled", "跟随记录异常")
            counts["signals"] += 1
        if order["phase"] != "closed":
            counts["unclosed"] += 1
            continue
        trade = snapshots["agent"].execute(
            "SELECT exit_reason,close_date FROM trades WHERE id=?", (order["trade_id"],)).fetchone()
        _require(trade and at <= _time(trade["close_date"], ft=True) < end, "跟随平仓时间不符")
        if trade["exit_reason"] == "al_shadow_exit":
            _require(signalled and signal <= _time(trade["close_date"], ft=True), "跟随平仓缺少信号")
            counts["closed_by_follow"] += 1
        else:
            counts["other_exit"] += 1
    return counts


def _study(root, exchange, reference, now):
    """核对独立凭证和已结算记录。既不重算指标，也不打开登记内容中给出的路径。"""
    if reference is None:
        return {"status": ABSENT}
    _require(isinstance(reference, dict) and set(reference) == {"id", "receipt", "head"}, "登记凭证不完整")
    key = reference["id"]
    _require(isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key), "实验编号无效")
    path = _evidence_path(root, REGISTRY)
    _require(not any(Path(str(path) + ext).exists() for ext in ("-wal", "-shm", "-journal")), "登记副本不完整")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        history, _ = _history(db)
        item = history[key]
        _require(reference["receipt"] == item["receipt"], "登记凭证不一致")
        c = item["registration"]["data"]
        _require(c["exchange"] == exchange and c["protocol"] == PROTOCOL and c["agent"]["strategy"] == "AgentLive"
                 and {"rule", "execution", "shadow"} <= c.keys(), "评估来源或协议不一致")
        final = item.get("final")
        if final is None or final["kind"] != "result":
            return {"status": INCOMPLETE, "reason": "未结算或已中止"}
        # 结算时的链头仍须对应这一条结果，允许后来登记其他实验。
        found = db.execute("SELECT event FROM journal WHERE digest=?", (reference["head"],)).fetchone()
        _require(found and json.loads(found[0]) == final, "结算凭证不符")
    start, end, settled = _time(c["start"]), _time(c["end"]), _time(final["at"])
    _require(start < end <= settled <= now, "结算时间与窗口不符")
    result = final["data"]
    groups, execution = result["groups"], result["execution"]
    digests = {k: groups[k]["sha256"] for k in ("agent", "rule", "shadow")}
    digests["execution"] = execution["sha256"]
    _require(len(set(digests.values())) == len(digests), "快照重复")
    with ExitStack() as stack:
        snapshots = {}
        for source, digest in digests.items():
            # 只接受固定名称的离线副本。原始位置可能位于其他机器。
            snapshot = _evidence_path(root, source + ".sqlite")
            db, actual = stack.enter_context(_snapshot(str(snapshot)))
            _require(actual == digest, "副本与结算证据不一致")
            snapshots[source] = db
        follow = _follow_summary(snapshots, execution["orders"], start, end)
    criteria = {k: groups[k]["criteria"] for k in ("agent", "shadow", "rule")}
    _require(all(v in ("达到登记指标", "未达到登记指标", INCOMPLETE) for v in criteria.values()), "未知指标结论")
    paired = execution["summary"]["delta_r"]["n"]
    _require(type(paired) is int and paired >= 0, "配对计数无效")
    status = PASS
    if execution["issues"] or not paired or any(g["issues"] for g in groups.values()) or INCOMPLETE in criteria.values():
        status = INCOMPLETE
    if criteria["agent"] == "未达到登记指标" or criteria["shadow"] == "未达到登记指标":
        status = FAIL
    metrics = {k: {field: groups[k]["closed"][field] for field in ("n", "avg_r", "max_drawdown_r")}
               for k in criteria}
    return {"status": status, "id": key, "start": start.isoformat(), "end": end.isoformat(),
            "closed": metrics, "shadow_follow": follow,
            "settled": settled.isoformat(), "criteria": criteria, "paired": paired,
            "receipt": item["receipt"], "head": reference["head"], "snapshots": digests}


def _verdict(statuses):
    if FAIL in statuses:
        return FAIL
    if all(s == PASS for s in statuses):
        return PASS
    return ABSENT if all(s == ABSENT for s in statuses) else INCOMPLETE


_EVIDENCE_ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error, RecursionError)


_SOURCES = ("order-status", "order-export", "risk-status", "ci")
_SEAL = "collection.json"


def _manifest(root, exchange):
    _require(root.is_dir() and root.resolve() == root, "证据目录无效")
    raw = _evidence_path(root, "evidence.json").read_bytes()
    manifest = _evidence_json(raw.decode("utf-8"))
    _require(set(manifest) == {"format", "exchange", "revision", "checks", "study"}
             and manifest["format"] == "live-validation/1" and manifest["exchange"] == exchange, "清单不匹配")
    _require(re.fullmatch(r"[a-f0-9]{40}", manifest["revision"]), "提交编号无效")
    records = manifest["checks"]
    _require(isinstance(records, dict) and records.keys() <= _cases(exchange).keys(), "用例编号无效")
    return manifest, hashlib.sha256(raw).hexdigest()


def _ci_facts(ci, revision):
    _require(ci["repository"]["full_name"] == "lepockyio-ops/Pockydetrader_V2"
             and ci["head_sha"] == revision and ci["status"] == "completed"
             and type(ci["id"]) is int and ci["id"] > 0, "CI 来源不符")
    stats = ci["pytest"]
    for key in ("passed", "failures", "errors", "validation_passed", "validation_skipped"):
        _require(type(stats[key]) is int and stats[key] >= 0, "测试计数无效")
    _require(type(stats["full_suite"]) is bool and stats["validation_passed"] <= stats["passed"],
             "测试范围无效")
    _require(isinstance(ci["conclusion"], str), "CI 结论无效")
    return {"full_suite": stats["full_suite"] and ci["conclusion"] == "success",
            "validation_executed": stats["validation_passed"] > 0,
            **{k: stats[k] for k in ("failures", "errors", "validation_skipped")}}


def _risk_facts(risk, status, at, closed):
    account, summary = risk["account"], status["risk"]
    _require(summary["set"] is True and risk["risk"]["enabled"] is True
             and account["errors"] == summary["errors"] == []
             and type(risk["closed_trades"]) is int and risk["closed_trades"] == closed,
             "风控不可用或交易数量不一致")
    for key in ("halt", "streak_until", "killed"):
        _require(_dump(account[key]) == _dump(summary[key]), "风控状态不一致")
    halt, until, pairs = account["halt"], account["streak_until"], risk["pair_cooldowns"]
    if halt is not None:
        _require(halt["day"] == at.date().isoformat() and _time(halt["at"]) <= at, "熔断记录时间不符")
        _number(halt["loss_pct"])
    _require(type(account["killed"]) is bool and isinstance(pairs, dict)
             and pairs == summary["pair_cooldowns"] and all(_time(t) > at for t in pairs.values()), "冷却状态不符")
    return {"closed_trades": closed, "halt": halt is not None, "killed": account["killed"],
            "streak_active": until is not None and _time(until) > at, "pair_cooldowns": len(pairs)}


def _indexed(rows, field):
    _require(isinstance(rows, list), "记录应为列表")
    index = {row[field]: row for row in rows}
    _require(len(rows) == len(index), "重复编号")
    return index


def _crosscheck(snapshots, status, exported, risk, at, exchange):
    """对照整份归档核对单据、交易与活动单。只读快照，禁止调用会开启写事务的状态命令。"""
    book, agent = snapshots["execution"], snapshots["agent"]
    orders = {o["id"]: o for o in book.execute("SELECT * FROM orders")}
    trades = _indexed([dict(t) for t in agent.execute(
        "SELECT id, strategy, exchange, pair, is_short, enter_tag, open_rate, close_rate, is_open, "
        "close_profit_abs, exit_reason, open_date, close_date FROM trades")], "id")
    _require(all(t["strategy"] == "AgentLive" and t["exchange"] == exchange for t in trades.values()),
             "交易库来源不一致")
    rows = _indexed(exported["rows"], "decision_id")
    active = _indexed(status["orders"], "id")
    _require(rows.keys() == orders.keys() and active.keys() == {
        oid for oid, o in orders.items() if o["state"] in ("waiting", "claimed", "cancelling", "filled")},
        "导出或活动单范围不符")
    managed = book.execute("PRAGMA user_version").fetchone()[0] >= 2
    linked, pending, follows = set(), [], []
    for oid, o in orders.items():
        row = rows[oid]
        terms = live_order._read(o)
        _require(all(row[k] == o[k] for k in ("wake_id", "pair", "submitted", "state"))
                 and row["order_type"] == terms["order_type"]
                 and row["side"] == ("long" if terms["side"] > 0 else "short"), "导出单据不符")
        position = snapshots["shadow"].execute(
            "SELECT status,entry_price,realized_r,close_reason,closed_at FROM positions WHERE decision_id=?", (oid,)
        ).fetchone()
        _require(position and _dump(row["shadow"]) == _dump(dict(position)), "影子导出不符")
        requests = live_order._requests(book, oid) if managed else []
        _require(row["manage"] == [{k: r[k] for k in ("kind", "decision_id", "outcome")} for r in requests],
                 "管理记录不符")
        detail = live_order._detail(book, oid)
        _require(row["last_order_phase"] == (detail["phase"] if detail else None), "订单阶段不符")
        follow = live_order._follow(book, oid)
        expected = None if not follow else {k: follow[k] for k in ("at", "shadow_status", "shadow_reason", "outcome")}
        _require(row["shadow_follow"] == expected, "跟随记录不符")
        if oid in active:
            current = active[oid]
            _require(all(current[k] == o[k] for k in ("pair", "state")) and current["requests"] == requests
                     and current["shadow_follow"] == follow and current["last_order_phase"] == row["last_order_phase"],
                     "活动单状态不符")
            pending.extend({"id": oid, **r} for r in requests if r["outcome"] is None)
            if follow and follow["outcome"] is None:
                follows.append(oid)
        trade = trades.get(detail["trade"]) if detail else None
        if trade is None:
            _require(row["live"] is None and o["state"] not in ("filled", "closed"), "缺少成交记录")
            continue
        tid = trade["id"]
        view = row["live"]
        _require(tid not in linked and type(view["trade_id"]) is int and tid == view["trade_id"]
                 and trade["enter_tag"] == detail["tag"] and trade["pair"] == o["pair"]
                 and bool(trade["is_short"]) == (terms["side"] < 0) and view["is_open"] is bool(trade["is_open"])
                 and all(view[k] == trade[k] for k in ("open_rate", "close_rate", "close_profit_abs",
                                                       "exit_reason", "open_date", "close_date")), "导出交易不符")
        linked.add(tid)
    opened = [dict(t, trade_id=t["id"]) for t in trades.values() if t["is_open"]]
    _require(all(t["is_open"] or t["id"] in linked for t in trades.values()), "有未关联的已平仓交易")
    mismatch = status["mismatches"]
    _require(isinstance(mismatch, list) and sorted(map(_dump, mismatch)) ==
             sorted(map(_dump, live_order.reconcile(status["orders"], opened))), "对账不可用或不一致")
    for key in ("issues", "pending_requests", "pending_follow"):
        _require(isinstance(status[key], list), "缺少状态列表")
    _require(sorted(map(_dump, status["pending_requests"])) == sorted(map(_dump, pending))
             and sorted(status["pending_follow"]) == sorted(follows), "待处理请求不符")
    counts = Counter(m["kind"] for m in mismatch)
    reconcile = {"trade_without_order": counts["trade_without_order"], "order_without_trade": counts["order_without_trade"],
                 "stuck": len(status["issues"]), "pending_management": len(status["pending_requests"]) + len(status["pending_follow"])}
    return reconcile, _risk_facts(risk, status, at, len(trades) - len(opened))


def _collection(root, manifest, digest, study, now):
    inputs, sources, instances, times = {}, {}, set(), {}
    exchange, revision = manifest["exchange"], manifest["revision"]
    for name in _SOURCES:
        raw = _evidence_path(root, name + ".json").read_bytes()
        envelope = _evidence_json(raw.decode("utf-8"))
        _require(set(envelope) == {"exchange", "revision", "instance", "receipt", "at", "payload"}
                 and envelope["exchange"] == exchange and envelope["revision"] == revision
                 and envelope["receipt"] == study["receipt"] and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", envelope["instance"]),
                 "采集来源不符")
        instances.add(envelope["instance"])
        times[name] = at = _time(envelope["at"])
        _require(at <= now and (name == "ci" or _time(study["end"]) <= at <= _time(study["settled"])),
                 "采集时间不符")
        inputs[name] = payload = envelope["payload"]
        _require(isinstance(payload, dict) and (name == "ci" or payload["ok"] is True), "采集失败")
        sources[name] = {"sha256": hashlib.sha256(raw).hexdigest(), "at": at.isoformat()}
    _require(len(instances) == 1, "混用不同实例")
    with ExitStack() as stack:
        snapshots = {}
        for name in ("agent", "execution", "shadow"):
            path = _evidence_path(root, name + ".sqlite")
            db, actual = stack.enter_context(_snapshot(str(path)))
            _require(actual == study["snapshots"][name], "采集快照不符")
            snapshots[name] = db
        reconcile, risk = _crosscheck(snapshots, inputs["order-status"], inputs["order-export"],
                                      inputs["risk-status"], times["risk-status"], exchange)
    observed = {"tests": _ci_facts(inputs["ci"], revision), "reconcile": reconcile}
    if study["shadow_follow"] and study["shadow_follow"]["closed_by_follow"]:
        observed["follow"] = {"shadow_ended": True, "follow_recorded": True,
                              "exit_reason": "al_shadow_exit", "exit_filled": True}
    return {"format": "live-collection/1", "ok": True, "live_authorized": False, "manifest_sha256": digest,
            "snapshots": study["snapshots"],
            "exchange": exchange, "revision": revision, "sources": sources, "ci_run": inputs["ci"]["id"],
            "orders": len(inputs["order-export"]["rows"]), "risk": risk, "observed": observed}


def collect(exchange, bundle):
    try:
        _require(VENUES[exchange] is not None, "未接入")
        root, now = Path(bundle).absolute(), _now()
        manifest, digest = _manifest(root, exchange)
        study = _study(root, exchange, manifest["study"], now)
        return _collection(root, manifest, digest, study, now)
    except _EVIDENCE_ERRORS:
        return {"ok": False, "live_authorized": False, "error": "核对已结算凭证、采集来源、时间和四份脱敏输出"}


def validate(exchange, bundle=None):
    """输出每项的证据状态，不把文件内容、账户信息或外部异常文本回显到报告。"""
    _require(exchange in VENUES, "未知交易所")
    base = {"exchange": exchange, "ok": False, "scope": "仅离线证据核验", "live_authorized": False}
    if VENUES[exchange] is None:
        return {**base, "status": "未接入、未验收", "layers": {}, "checks": {}}
    cases = _cases(exchange)
    root = Path(bundle).absolute() if bundle is not None else None
    records, reference, revision = {}, None, None
    now = _now()
    if root is not None:
        try:
            manifest, digest = _manifest(root, exchange)
            revision, records, reference = manifest["revision"], manifest["checks"], manifest["study"]
        except _EVIDENCE_ERRORS:
            return {**base, "status": INCOMPLETE, "reason": "清单缺失、格式或交易所不匹配", "layers": {}, "checks": {}}
    checks = {}
    for name, expected in cases.items():
        try:
            row = _case(root, name, records.get(name), expected, now, exchange, revision)
        except _EVIDENCE_ERRORS:
            row = {"status": INCOMPLETE, "reason": "检查用例字段、时间及脱敏记录摘要"}
        checks[name] = row
    try:
        checks["evaluation"] = _study(root, exchange, reference, now)
    except _EVIDENCE_ERRORS:
        checks["evaluation"] = {"status": INCOMPLETE, "reason": "核对登记凭证、链头、时间、交易所及四份快照"}
    study = checks["evaluation"]
    collection = {}
    if root is not None and any((root / f).exists() or (root / f).is_symlink()
                                for f in [_SEAL, *(name + ".json" for name in _SOURCES)]):
        try:
            seal = _evidence_json(_evidence_path(root, _SEAL).read_text(encoding="utf-8"))
            facts = _collection(root, manifest, digest, study, now)
            _require(_dump(seal) == _dump(facts), "采集证据发生变化")
            collection["collection"] = facts
            for name, observed in facts["observed"].items():
                row = checks[name]
                if name not in records:
                    row.update(status=PASS, source=_SEAL)
                if observed != cases[name]:
                    row.update(status=FAIL, mismatches=[k for k, v in observed.items() if cases[name][k] != v])
        except _EVIDENCE_ERRORS:
            collection["collection"] = {"ok": False, "reason": "采集证据缺失、来源冲突或摘要不符"}
            for name in ("tests", "reconcile", "follow", "risk"):
                if checks[name]["status"] != FAIL:
                    checks[name] = {"status": INCOMPLETE, "reason": "采集核对失败"}
    if ("settled" in study and checks["continuity"]["status"] == PASS
            and _time(checks["continuity"]["at"]) < _time(study["end"])):
        checks["continuity"].update(status=INCOMPLETE, reason="持续运行证明早于窗口结束")
    layers = {label: _verdict([checks[name]["status"] for name in names]) for label, names in LAYERS.items()}
    status = _verdict(list(layers.values()))
    blocker = next((k for k, v in layers.items() if v != PASS), None)
    return {**base, **collection, "ok": status == PASS, "status": status, "revision": revision, "layers": layers,
            "first_incomplete_layer": blocker,
            "checks": checks, "required_observations": cases if bundle is None else {}}


def validation_report(root):
    """始终按四家列示。缺席、未接入和不适用均不计为通过。"""
    base = Path(root).absolute()
    _require(base.is_dir() and base.resolve() == base, "请提供独立验收目录")
    venues = {}
    for venue in VENUES:
        directory = base / venue
        venues[venue] = validate(venue, directory if directory.exists() or directory.is_symlink() else None)
        venues[venue].pop("required_observations", None)
    passed = [x for x, row in venues.items() if row["ok"]]
    return {"ok": len(passed) == len(VENUES), "passed": passed, "total": len(VENUES), "venues": venues,
            "counts": dict(Counter(row["status"] for row in venues.values())),
            "live_authorized": False, "scope": "仅离线证据核验，逐家人工复核，不自动放行"}


def add_parser(sub, emit):
    parser = sub.add_parser("live-eval", help="v2.82 评估登记与 v2.83 模拟盘离线验收")
    commands = parser.add_subparsers(dest="operation", required=True)
    p = commands.add_parser("collect", help="从归档副本生成采集摘要，仅输出 JSON")
    p.add_argument("--exchange", required=True, choices=tuple(VENUES))
    p.add_argument("--bundle", required=True, help="脱敏证据目录")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("validate", help="单家模拟盘验收；省略 --bundle 查看所需证据")
    p.add_argument("--exchange", required=True, choices=tuple(VENUES))
    p.add_argument("--bundle", help="脱敏证据目录")
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("validation-report", help="逐家汇总四个模拟盘验收状态")
    p.add_argument("--root", required=True, help="包含各交易所子目录的验收目录")
    p.add_argument("--json", action="store_true")
    for action in ("check", "register", "list", "verify", "shadow", "compare", "report", "abort"):
        p = commands.add_parser(action)
        p.add_argument("--json", action="store_true")
        if action == "check":
            p.add_argument("--snapshot", required=True)
        else:
            p.add_argument("--directory", required=True, help="独立登记库目录")
            if action == "register":
                p.add_argument("--config", required=True)
            elif action != "list":
                p.add_argument("--id", required=True)
                p.add_argument("--receipt", required=True, help="外部保留的登记凭证")

    def command(a):
        try:
            if a.operation == "collect":
                return emit(collect(a.exchange, a.bundle), True)
            if a.operation == "validate":
                return emit(validate(a.exchange, a.bundle), True)
            if a.operation == "validation-report":
                return emit(validation_report(a.root), True)
            if a.operation == "check":
                result = check(a.snapshot)
            elif a.operation == "register":
                raw = json.loads(Path(a.config).read_text(encoding="utf-8"), object_pairs_hook=live._unique)
                result = register(a.directory, raw)
            else:
                result = run(a.directory, a.operation, getattr(a, "id", None), getattr(a, "receipt", None))
            return emit({"ok": True, **result}, True)
        except (OSError, ValueError, sqlite3.Error, TypeError, KeyError, OverflowError) as exc:
            message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            return emit({"ok": False, "error": message}, True)

    parser.set_defaults(fn=command)
