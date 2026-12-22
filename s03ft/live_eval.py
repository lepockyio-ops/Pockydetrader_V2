"""v2.82 评估。只打开离线快照；唯一写入点是独立目录中的评估登记库。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import sqlite3
import statistics
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from s03ft import live

PROTOCOL = "v2.82/1"
METRICS = {
    "primary": "mean(net R), max drawdown of cumulative closed R",
    "population": "UTC [start,end), created/opened in window, closed before end",
    "order": "close time then id, simultaneous closes netted for drawdown",
    "shadow": "realized_r including fees, no funding",
    "freqtrade": "close_profit_abs / fw_init_risk",
    "secondary": "median,win rate,payoff,profit factor,worst,loss streak,fill rate,wakes,rejections",
    "uncertainty": "per group avg R, resample active UTC close days, 2000 draws, seed 282, central 95%",
    "decision": "closed >= min_closed, mean >= min_avg_r, drawdown <= max_drawdown_r",
}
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
    _require(isinstance(raw, dict) and keys <= raw.keys() <= keys | {"rule", "agent"}, "登记字段不完整或未知")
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
    return {**c, "protocol": PROTOCOL, "metrics": METRICS, "evaluator_sha256": _hash(Path(__file__))}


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
    return {k: v for k, v in config.items() if k != "id"}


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


def _shadow(c):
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


def _trades(c, group):
    src = c[group]
    _require(_hash(_file(src["file"])) == src["sha256"], "策略与登记版本不一致")
    start, end = _time(c["start"]), _time(c["end"])
    rows, missing, unclosed = [], [], 0
    with _snapshot(src["db"]) as (db, digest):
        risks = defaultdict(list)
        for tid, risk in db.execute("SELECT ft_trade_id,cd_value FROM trade_custom_data WHERE cd_key='fw_init_risk'"):
            risks[tid].append(risk)
        seen = set()
        for t in db.execute("""SELECT id, strategy, exchange, pair, is_short, open_date, close_date,
                                      is_open, close_profit_abs FROM trades"""):
            opened = _time(t["open_date"], ft=True)
            if not start <= opened < end or t["pair"] not in c["pairs"]:
                continue
            tid = t["id"]
            _require(tid not in seen and t["strategy"] == src["strategy"] and t["exchange"] == c["exchange"],
                     "交易重复或交易所、策略不符")
            seen.add(tid)
            _require(t["is_short"] in (0, 1) and t["is_open"] == int(t["close_date"] is None), "交易状态异常")
            closed = _time(t["close_date"], ft=True) if not t["is_open"] else None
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
            rows.append({"id": tid, "pair": t["pair"], "side": "short" if t["is_short"] else "long",
                         "r": net, "closed": closed})
    issues = ["初始风险或净盈亏无效"] if missing else []
    if group == "agent":
        issues.append("缺少 orders 契约核验，仅描述交易库样本")
    return {**_summary(rows, c, issues), "sha256": digest, "unclosed": unclosed, "missing_r_ids": sorted(missing)}


def _evaluate(c):
    _require(c["protocol"] == PROTOCOL and c["metrics"] == METRICS and c["evaluator_sha256"] == _hash(Path(__file__)),
             "请使用登记时的评估版本")
    groups = {"shadow": _shadow(c)}
    for group in ("rule", "agent"):
        if group in c:
            groups[group] = _trades(c, group)
    _require(len({g["sha256"] for g in groups.values()}) == len(groups), "不同组不能复用同一快照")
    differences = {}
    for left, right in (("shadow", "rule"), ("agent", "rule"), ("agent", "shadow")):
        if left in groups and right in groups:
            a, b = groups[left]["closed"], groups[right]["closed"]
            differences[f"{left}-{right}"] = {
                k: a[k] - b[k] if a["n"] and b["n"] else None for k in ("avg_r", "max_drawdown_r")}
    return {"groups": groups, "descriptive_deltas": differences,
            "notes": ["同池同期独立样本，未逐笔配对。交易库不能单独证明订单来源或官方模拟环境。",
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
        if action in ("verify", "report"):
            return {"head": head, **item}
        _require(write and "final" not in item, "实验已结束或命令无效")
        c = item["registration"]["data"]
        now = _now()
        if action == "abort":
            result, kind = {}, "abort"
        else:
            _require(action == ("compare" if "rule" in c else "shadow"), "必须按登记组别结算")
            _require(now >= _time(c["end"]), "评估尚未结束")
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


def add_parser(sub, emit):
    parser = sub.add_parser("live-eval", help="v2.82 离线只读评估与独立预登记")
    commands = parser.add_subparsers(dest="operation", required=True)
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
