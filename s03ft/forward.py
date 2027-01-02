"""v2.64 多组前向验证。同一时刻、同一份行情读数派生三份快照：A = 行情 + 衍生品，B = A + 新闻事件数，
C = B + 机构周报观点。三组各由观察员独立判断，之后按 15m K 线离线模拟（s03ft/forward_sim.py），扣费后比较。

评估协议：实验先登记、后运行；配置哈希相同的方案拒绝；观察期随时可看，确认期结束后一次性计算，
留出期只能打开一次；登记、唤醒、调用、结果、拒绝、打开留出期都写进只能追加的哈希链（forward.sqlite）。
结果只用于研究，不下单，不改权限、风险上限或权重。所有数值参数都在登记配置里由用户填写，代码不预设。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import statistics
from argparse import Namespace
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from s03ft import forward_sim as sim
from s03ft import market

GROUPS = ("A", "B", "C")
PERIODS = ("observe", "confirm", "holdout")
GENESIS = "0" * 64
WAKE_TOLERANCE_MIN = 30   # 唤醒须在登记时刻之后 30 分钟内（防止事后挑时间；示例值）
NAME = re.compile(r"[A-Za-z0-9_]{1,40}")
CONFIG_KEYS = {"name", "groups", "venue", "research_pairs", "confirm_pairs", "tf", "format", "funding_tf", "mark_tf",
               "prompt_version", "periods", "wake_times_utc", "news", "costs", "sim", "criteria",
               "report_cost_monthly"}
SCHEMA = (
    """CREATE TABLE chain(seq INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, experiment TEXT NOT NULL,
        body TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL UNIQUE)""",
    "CREATE TRIGGER chain_no_update BEFORE UPDATE ON chain BEGIN SELECT RAISE(ABORT, '哈希链只能追加'); END",
    "CREATE TRIGGER chain_no_delete BEFORE DELETE ON chain BEGIN SELECT RAISE(ABORT, '哈希链只能追加'); END",
)


# ------------------------------------------------------------------ 哈希链
def _link(seq, at, kind, experiment, body, prev):
    return hashlib.sha256(market._json([seq, at, kind, experiment, body, prev]).encode()).hexdigest()


def _db_path():
    default = Path.home() / ".local/state/s03/forward.sqlite"
    path = Path(os.environ.get("S03_FORWARD_DB", default)).resolve()
    obs = Path(os.environ.get("S03_OBSERVATIONS_DB", default.with_name("observations.sqlite"))).resolve()
    if path == obs:
        raise ValueError("前向验证库必须与观察库分开")
    return path


def _connect(write):
    path = _db_path()
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path.as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    if write:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='chain'").fetchone():
            for sql in SCHEMA:
                db.execute(sql)
    return db


def verify_chain(db):
    """逐条重算哈希。改、删、插、换顺序任何一条都会失败。"""
    names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    if not {"chain_no_update", "chain_no_delete"} <= names:
        raise ValueError("哈希链缺少只追加保护")
    prev, n = GENESIS, 0
    for r in db.execute("SELECT * FROM chain ORDER BY seq"):
        n += 1
        if r["seq"] != n or r["prev"] != prev or r["hash"] != _link(r["seq"], r["at"], r["kind"], r["experiment"],
                                                                     r["body"], r["prev"]):
            raise ValueError(f"哈希链第 {n} 条校验失败，记录被改动、删除或插入")
        json.loads(r["body"])
        prev = r["hash"]
    return {"events": n, "head": prev}


def _append(db, now, kind, experiment, body):
    last = db.execute("SELECT seq,at,hash FROM chain ORDER BY seq DESC LIMIT 1").fetchone()
    seq, prev = (last["seq"] + 1, last["hash"]) if last else (1, GENESIS)
    at = now.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if last and at < last["at"]:
        raise ValueError("检测到时钟回退，需人工核对")
    raw = market._json(body)
    digest = _link(seq, at, kind, experiment, raw, prev)
    db.execute("INSERT INTO chain VALUES (?,?,?,?,?,?,?)", (seq, at, kind, experiment, raw, prev, digest))
    return {"seq": seq, "hash": digest}


def _events(db, experiment=None):
    q = "SELECT seq,at,kind,experiment,body FROM chain" + (" WHERE experiment=?" if experiment else "") + " ORDER BY seq"
    return [{**dict(r), "body": json.loads(r["body"])} for r in db.execute(q, (experiment,) if experiment else ())]


# ------------------------------------------------------------------ 登记
def _pos(v, what, zero=False):
    v = market._number(v)
    if v < 0 or (v == 0 and not zero):
        raise ValueError(f"{what} 须为{'非负' if zero else '正'}数")
    return v


def _int(v, what, lo=1):
    if type(v) is not int or v < lo:
        raise ValueError(f"{what} 须为不小于 {lo} 的整数")
    return v


def _exact(obj, keys, what):
    if not isinstance(obj, dict) or set(obj) != set(keys):
        raise ValueError(f"{what} 须恰好包含 {sorted(keys)}")


def validate_config(c, now):
    _exact(c, CONFIG_KEYS | ({"model"} & set(c) if isinstance(c, dict) else set()), "登记配置")      # model 可省（v2.107）
    if not isinstance(c["name"], str) or not NAME.fullmatch(c["name"]):
        raise ValueError("实验名须为 1–40 位字母、数字或下划线")
    if c["groups"] != list(GROUPS):
        raise ValueError("groups 须为 [\"A\", \"B\", \"C\"]")
    if not isinstance(c["venue"], str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", c["venue"]):
        raise ValueError("行情来源标识无效")
    pairs = []
    for key in ("research_pairs", "confirm_pairs"):
        v = c[key]
        if not isinstance(v, list) or not v or any(
                not isinstance(p, str) or not re.fullmatch(r"[A-Z0-9]{1,35}/[A-Z0-9]{1,16}:[A-Z0-9]{1,16}", p) for p in v):
            raise ValueError(f"{key} 须为非空合约列表")
        pairs += v
    if len(set(pairs)) != len(pairs):
        raise ValueError("研究币与确认币不能重叠或重复")
    if (not isinstance(c["tf"], list) or "15m" not in c["tf"] or len(set(c["tf"])) != len(c["tf"])
            or not set(c["tf"]) <= set(market.PERIODS)):
        raise ValueError("tf 须包含 15m 且不重复")
    if c["format"] not in ("csv", "feather") or c["funding_tf"] not in ("1h", "4h", "8h") \
            or c["mark_tf"] not in market.DERIV_PERIODS:
        raise ValueError("format、funding_tf 或 mark_tf 无效")
    for key in ("model", "prompt_version"):
        if key == "model" and key not in c:
            continue                                         # v2.107：模型由 agent 自己选，不登记就不核对，只记在判断里
        if not isinstance(c[key], str) or not c[key].strip() or len(c[key]) > 100:
            raise ValueError(f"{key} 为空或过长")
    _exact(c["periods"], PERIODS, "periods")
    last = now
    for name in PERIODS:
        p = c["periods"][name]
        _exact(p, ("start", "end"), f"periods.{name}")
        start, end = market._utc(p["start"]), market._utc(p["end"])
        if not last <= start < end:
            raise ValueError("各期须在登记之后，按观察、确认、留出顺序排列且不重叠")
        last = end
    times = c["wake_times_utc"]
    if not isinstance(times, list) or not times or len(set(times)) != len(times) or any(
            not isinstance(t, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) for t in times):
        raise ValueError("wake_times_utc 须为 HH:MM 列表")
    _exact(c["news"], ("window_h", "max_age_min"), "news")
    if not 0 < _pos(c["news"]["window_h"], "news.window_h") <= 48:
        raise ValueError("news.window_h 不能超过事件文件保留的 48 小时")
    _pos(c["news"]["max_age_min"], "news.max_age_min")
    _exact(c["costs"], ("fee_pct", "stop_slip_pct"), "costs")
    for k in c["costs"]:
        _pos(c["costs"][k], f"costs.{k}", zero=True)
    _exact(c["sim"], ("max_hold_h", "miss_move_pct", "miss_window_h", "extreme_quantile"), "sim")
    for k in ("max_hold_h", "miss_move_pct", "miss_window_h"):
        _pos(c["sim"][k], f"sim.{k}")
    if not 0 < _pos(c["sim"]["extreme_quantile"], "sim.extreme_quantile") < 1:
        raise ValueError("sim.extreme_quantile 须在 0 与 1 之间")
    _exact(c["criteria"], ("min_trades", "confidence", "n_boot", "seed", "block", "segment_weeks"), "criteria")
    cr = c["criteria"]
    _int(cr["min_trades"], "criteria.min_trades")
    _int(cr["n_boot"], "criteria.n_boot", 100)
    _int(cr["seed"], "criteria.seed", 0)
    _int(cr["segment_weeks"], "criteria.segment_weeks")
    if not 0 < _pos(cr["confidence"], "criteria.confidence") < 1:
        raise ValueError("criteria.confidence 须在 0 与 1 之间")
    if cr["block"] not in ("D", "W"):
        raise ValueError("criteria.block 只允许 D（按天）或 W（按周）")
    _pos(c["report_cost_monthly"], "report_cost_monthly", zero=True)
    return c


def _config(db, experiment):
    reg = [e for e in _events(db, experiment) if e["kind"] == "register"]
    if not reg:
        raise ValueError("未登记的实验")
    return reg[0]["body"]["config"]


def period_of(cfg, t):
    for name in PERIODS:
        p = cfg["periods"][name]
        if market._utc(p["start"]) <= t < market._utc(p["end"]):
            return name
    return None


def pairs_for(cfg, period):
    """确认币只在确认期和留出期唤醒，观察期只看研究币。"""
    return list(cfg["research_pairs"]) + ([] if period == "observe" else list(cfg["confirm_pairs"]))


def register(db, path, now):
    cfg = json.loads(Path(path).read_text("utf-8"), object_pairs_hook=market._unique)
    validate_config(cfg, now)
    digest = market._hash(cfg)
    previous = [e for e in _events(db) if e["kind"] == "register"]
    reason = None
    if any(e["body"]["config_hash"] == digest for e in previous):
        reason = "配置哈希与已登记的实验相同，不算新的尝试"
    elif any(e["experiment"] == cfg["name"] for e in previous):
        reason = "实验名已被使用"
    if reason:
        _append(db, now, "register_rejected", cfg["name"], {"config_hash": digest, "reason": reason})
        return {"rejected": reason, "config_hash": digest}
    attempt = len(previous) + 1
    _append(db, now, "register", cfg["name"], {"config": cfg, "config_hash": digest, "attempt": attempt})
    return {"experiment": cfg["name"], "config_hash": digest, "attempt": attempt}


# ------------------------------------------------------------------ 三组快照
def news_count(cfg, pair, as_of):
    """B、C 组的新闻事件数：新闻事件文件（EQN 事件扫描写的 news_events.json）里该币在快照前 window_h 小时内收到的事件数。
    文件过期、不可读或标记失败时整次唤醒失败，不把未知当成零。"""
    path = Path(os.environ.get("S03_NEWS_EVENTS_FILE", "/var/lib/s03-news/news_events.json"))
    data = json.loads(path.read_text("utf-8"))
    generated = market._utc(data["generated_at"].replace("Z", "+00:00"))
    age = (as_of - generated).total_seconds() / 60
    if data.get("ok") is not True or not 0 <= age <= cfg["news"]["max_age_min"]:
        raise ValueError("新闻事件文件过期、来自未来或采集失败")
    coin = pair.split("/")[0]
    since = as_of - timedelta(hours=cfg["news"]["window_h"])
    n = 0
    for e in data["events"]:
        t = market._utc(e["received_utc"].replace("Z", "+00:00"))
        n += e["target"] == coin and since < t <= as_of
    return n, generated.isoformat()


def derive(base, news, available_at):
    """一份读数派生三份快照：行情和衍生品部分逐字节相同，只在来源和 context 上不同。"""
    out = {}
    for g in GROUPS:
        snap = json.loads(market._json(base))
        snap["wake_id"] = f"{base['wake_id']}-{g}"
        if g == "C":
            snap["sources"] = ["market", "derivs", "research"]
        else:
            snap["sources"] = ["market", "derivs"]
            snap.pop("research")
        snap["context"] = None if g == "A" else {"venue": base["venue"], "pair": base["pair"],
                                                 "available_at": available_at, "news_event_count": news}
        out[g] = snap
    return out


def _on_schedule(cfg, now):
    m = now.hour * 60 + now.minute
    for t in cfg["wake_times_utc"]:
        h, mm = map(int, t.split(":"))
        if 0 <= (m - h * 60 - mm) % 1440 < WAKE_TOLERANCE_MIN:
            return True
    return False


def snapshot(db, a, now):
    cfg = _config(db, a.experiment)
    if not NAME.fullmatch(a.wake_id):
        raise ValueError("唤醒编号须为 1–40 位字母、数字或下划线（组后缀由程序加）")
    period = period_of(cfg, now)
    if period is None:
        raise ValueError("当前不在任何登记的期间内")
    if a.pair not in pairs_for(cfg, period):
        raise ValueError("该合约不在本期登记的交易对里")
    if not _on_schedule(cfg, now):
        raise ValueError("不在登记的唤醒时间内，拒绝额外唤醒")
    if any(e["kind"] == "wake" and e["body"]["wake"] == a.wake_id for e in _events(db)):
        raise ValueError("唤醒编号已用过")
    news, available = news_count(cfg, a.pair, now)
    base = market.snapshot(Namespace(
        venue=cfg["venue"], pair=a.pair, tf=cfg["tf"], format=cfg["format"], data_dir=Path(a.data_dir), as_of=None,
        context=None, sources=["market", "derivs", "research"], funding_tf=cfg["funding_tf"], mark_tf=cfg["mark_tf"],
        wake_id=a.wake_id), now)
    snaps = derive(base, news, available)
    obs = Path(os.environ.get("S03_OBSERVATIONS_DB", Path.home() / ".local/state/s03/observations.sqlite")).resolve()
    obs.parent.mkdir(parents=True, exist_ok=True)
    ids = {g: market._hash(s) for g, s in snaps.items()}
    with closing(sqlite3.connect(obs)) as conn, conn:
        conn.execute(market.SCHEMA)
        for g, s in snaps.items():
            conn.execute("INSERT INTO observations(snapshot_id,wake_id,venue,pair,snapshot) VALUES (?,?,?,?,?)",
                         (ids[g], s["wake_id"], s["venue"], s["pair"], market._json(s)))
    f15 = base["frames"]["15m"]
    body = {"wake": a.wake_id, "pair": a.pair, "period": period, "as_of": base["as_of"], "groups": ids,
            "news_event_count": news, "news_generated_at": available, "research_views": len(base["research"]),
            "derivs_missing": base["derivs"]["missing"], "vol_15m": f15["tr_mean14"] / f15["close"]}
    _append(db, now, "wake", a.experiment, body)
    return body


def _wake(events, wake):
    w = [e for e in events if e["kind"] == "wake" and e["body"]["wake"] == wake]
    if not w:
        raise ValueError("该实验没有这个唤醒编号")
    return w[0]["body"]


def _observation(wake, group, now):
    rows = market.run(Namespace(action="review", wake_id=f"{wake}-{group}"), now, None)["records"]
    if len(rows) != 1:
        raise ValueError("观察库里该组快照数量异常")
    return rows[0]


def record(db, a, now):
    """记录一次观察员调用：顺序、耗时、退出码，以及观察库里是否有通过校验的判断。"""
    cfg = _config(db, a.experiment)
    events = _events(db, a.experiment)
    w = _wake(events, a.wake_id)
    if a.group not in GROUPS or not 0 <= a.order < len(GROUPS):
        raise ValueError("组或调用顺序无效")
    if any(e["kind"] == "call" and e["body"]["wake"] == a.wake_id and e["body"]["group"] == a.group for e in events):
        raise ValueError("这一组的调用已记录")
    body = {"wake": a.wake_id, "group": a.group, "order": a.order, "elapsed_s": round(_pos(a.elapsed_s, "耗时", True), 3),
            "exit_code": a.exit_code, "tokens": None, "snapshot_id": w["groups"][a.group], "decision_hash": None}
    try:
        row = _observation(a.wake_id, a.group, now)
    except (ValueError, sqlite3.Error) as exc:
        row, body["error"] = None, str(exc)[:200]
    if row and row["snapshot_id"] != w["groups"][a.group]:
        raise ValueError("观察库里的快照与哈希链记录不一致")
    d = row and row["decision"]
    if not d:
        body["status"] = "failed"
    else:
        inp = d["input"]
        body.update(decision_hash=row["decision_hash"], view=inp["view"],
                    adopted=sum(x["stance"] == "adopted" for x in inp["report_views"]),
                    views_handled=len(inp["report_views"]))
        same = inp["model"] == cfg.get("model", inp["model"]) and inp["prompt_version"] == cfg["prompt_version"]
        body["status"] = "ok" if same and a.exit_code == 0 else "mismatch"
    _append(db, now, "call", a.experiment, body)
    return body


# ------------------------------------------------------------------ 结果
class Data:
    def __init__(self, cfg, data_dir):
        self.cfg, self.dir, self.cache = cfg, Path(data_dir), {}

    def get(self, pair):
        if pair not in self.cache:
            stem = pair.replace("/", "_").replace(":", "_")
            self.cache[pair] = (sim.load_bars(self.dir / f"{stem}-15m-futures.{self.cfg['format']}"),
                                sim.load_funding(market.funding_file(self.dir, stem, self.cfg["funding_tf"])))
        return self.cache[pair]


def _simulate(cfg, data, w, group, call, now):
    row = _observation(w["wake"], group, now)
    if row["snapshot_id"] != call["snapshot_id"] or row["decision_hash"] != call["decision_hash"]:
        raise ValueError("观察库里的快照或判断与哈希链记录不一致")
    bars, funding = data.get(w["pair"])
    period = timedelta(seconds=market.funding_step([t for t, _ in funding[-market.FUNDING_N:]], cfg["funding_tf"]))
    return sim.simulate(row["decision"]["input"], row["snapshot"], market._utc(row["decision"]["recorded_at"]),
                        bars, funding, cfg["costs"], cfg["sim"], period)


def _visible(cfg, events, period, now):
    if period == "observe":
        return True
    if period == "confirm":
        return now >= market._utc(cfg["periods"]["confirm"]["end"])
    return any(e["kind"] == "holdout_open" for e in events)


def settle(db, a, now, only=None):
    cfg = _config(db, a.experiment)
    events = _events(db, a.experiment)
    data = Data(cfg, a.data_dir)
    wakes = {e["body"]["wake"]: e["body"] for e in events if e["kind"] == "wake"}
    done = {(e["body"]["wake"], e["body"]["group"]) for e in events if e["kind"] == "result"}
    out = {"settled": 0, "open": 0, "hidden": 0, "errors": []}
    for e in events:
        c = e["body"]
        if e["kind"] != "call" or c["status"] != "ok" or (c["wake"], c["group"]) in done:
            continue
        w = wakes[c["wake"]]
        if (only and w["period"] != only) or not _visible(cfg, events, w["period"], now):
            out["hidden"] += 1
            continue
        try:
            res = _simulate(cfg, data, w, c["group"], c, now)
        except (ValueError, OSError, sqlite3.Error) as exc:
            # 缺 K 线、缺资金费率或记录不一致：这一笔拒绝计算，不影响其他。
            out["errors"].append({"wake": c["wake"], "group": c["group"], "error": str(exc)[:200]})
            continue
        if res["status"] == "open":
            out["open"] += 1
            continue
        _append(db, now, "result", a.experiment, {"wake": c["wake"], "group": c["group"], "snapshot_id": c["snapshot_id"],
                                                  "decision_hash": c["decision_hash"], "result": res})
        out["settled"] += 1
    return out


def open_holdout(db, a, now):
    cfg = _config(db, a.experiment)
    if now < market._utc(cfg["periods"]["holdout"]["end"]):
        raise ValueError("留出期尚未结束，不能打开")
    if any(e["kind"] == "holdout_open" for e in _events(db, a.experiment)):
        raise ValueError("留出期已经打开过，只能打开一次")
    _append(db, now, "holdout_open", a.experiment, {"opened_at": now.isoformat()})
    db.commit()   # 先落下不可改的打开记录，再计算
    db.execute("BEGIN IMMEDIATE")
    return settle(db, a, now, only="holdout")


def replay(db, a, now):
    """从记录重新核对快照和判断的哈希，重算每笔结果，必须与已存结果完全一致。"""
    cfg = _config(db, a.experiment)
    events = _events(db, a.experiment)
    wakes = {e["body"]["wake"]: e["body"] for e in events if e["kind"] == "wake"}
    data = Data(cfg, a.data_dir)
    mismatches = []
    results = [e["body"] for e in events if e["kind"] == "result"]
    for r in results:
        try:
            again = _simulate(cfg, data, wakes[r["wake"]], r["group"], r, now)
        except (ValueError, sqlite3.Error) as exc:
            again = {"error": str(exc)}
        if market._json(again) != market._json(r["result"]):
            mismatches.append({"wake": r["wake"], "group": r["group"]})
    return {"checked": len(results), "mismatches": mismatches}


# ------------------------------------------------------------------ 报告
def _max_dd(rs):
    peak = cum = dd = 0.0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return round(dd, 6)


def _group_stats(calls, results, wakes, extreme_cut):
    trades = sorted((r for r in results if r["result"]["status"] == "closed"), key=lambda r: r["result"]["exit_at"])
    rs = [t["result"]["net_R"] for t in trades]
    ok = [c for c in calls if c["status"] == "ok"]
    views = {v: sum(c.get("view") == v for c in ok) for v in ("long", "short", "wait")}
    st = {"calls": len(calls), "failed": len(calls) - len(ok), "decisions": views, "trades": len(rs),
          "pending": len(ok) - len(results),
          "mean_elapsed_s": round(statistics.fmean(c["elapsed_s"] for c in calls), 3) if calls else None,
          "tokens": "未知"}
    if rs:
        st.update(mean_net_R=round(statistics.fmean(rs), 6), median_net_R=round(statistics.median(rs), 6),
                  mean_net_R_2x=round(statistics.fmean(t["result"]["net_R_2x"] for t in trades), 6),
                  win_rate=round(sum(r > 0 for r in rs) / len(rs), 4), max_drawdown_R=_max_dd(rs),
                  wrong_direction=round(sum(t["result"]["wrong_direction"] for t in trades) / len(rs), 4))
    st["missed"] = sum(bool(r["result"].get("missed")) for r in results)
    if extreme_cut is not None:
        ex = [t["result"]["net_R"] for t in trades if wakes[t["wake"]]["vol_15m"] >= extreme_cut]
        st["extreme"] = {"trades": len(ex), "mean_net_R": round(statistics.fmean(ex), 6) if ex else None}
    return st, trades


def _criteria(trades, start, cr):
    import pandas as pd
    from fwresearch.stats import block_bootstrap_mean_ci

    n = len(trades)
    if n < cr["min_trades"]:
        return {"verdict": "insufficient", "trades": n, "min_trades": cr["min_trades"], "pass": None}
    rs = [t["result"]["net_R"] for t in trades]
    rs2 = [t["result"]["net_R_2x"] for t in trades]
    df = pd.DataFrame({"time": [t["result"]["exit_at"] for t in trades], "R": rs})
    bb = block_bootstrap_mean_ci(df, "time", cr["block"], n_boot=cr["n_boot"], confidence=cr["confidence"], seed=cr["seed"])
    seg = {}
    span = timedelta(weeks=cr["segment_weeks"])
    for t in trades:
        k = (market._utc(t["result"]["exit_at"]) - start) // span
        seg[k] = seg.get(k, 0.0) + t["result"]["net_R"]
    positive = sum(v > 0 for v in seg.values())
    checks = {
        "mean_net_R_positive": {"value": round(statistics.fmean(rs), 6), "pass": statistics.fmean(rs) > 0},
        "cost_doubled_positive": {"value": round(statistics.fmean(rs2), 6), "pass": statistics.fmean(rs2) > 0},
        "block_bootstrap_lower_positive": {**bb, "pass": None if "error" in bb else bb["ci_lower"] > 0},
        "segments_mostly_positive": {"segments": len(seg), "positive": positive, "pass": positive * 2 > len(seg)},
    }
    ok = all(c["pass"] is True for c in checks.values())
    return {"verdict": "pass" if ok else "fail", "trades": n, "checks": checks, "pass": ok}


def _section(cfg, events, period, now):
    import numpy as np
    from fwresearch.stats import bootstrap_mean_ci

    wakes = {e["body"]["wake"]: e["body"] for e in events if e["kind"] == "wake" and e["body"]["period"] == period}
    calls = [e["body"] for e in events if e["kind"] == "call" and e["body"]["wake"] in wakes]
    results = [e["body"] for e in events if e["kind"] == "result" and e["body"]["wake"] in wakes]
    vols = [w["vol_15m"] for w in wakes.values()]
    cut = float(np.quantile(vols, cfg["sim"]["extreme_quantile"])) if vols else None
    out = {"pairs": sorted({w["pair"] for w in wakes.values()}), "wakes": len(wakes), "groups": {}}
    trades = {}
    for g in GROUPS:
        out["groups"][g], trades[g] = _group_stats([c for c in calls if c["group"] == g],
                                                   [r for r in results if r["group"] == g], wakes, cut)
    by = {(r["wake"], r["group"]): r["result"] for r in results}
    okc = {(c["wake"], c["group"]): c for c in calls if c["status"] == "ok"}
    # 任意一组缺报、校验失败或超时，这次唤醒不进入配对比较；三组都有判断但还没算完的记为待计算。
    full = [w for w in wakes if all((w, g) in okc for g in GROUPS)]
    complete = [w for w in full if all((w, g) in by for g in GROUPS)]
    out["complete_wakes"] = len(complete)
    out["incomplete_wakes"] = len(wakes) - len(full)
    out["pending_wakes"] = len(full) - len(complete)
    cr = cfg["criteria"]
    paired = {}
    for hi, lo in (("B", "A"), ("C", "B")):
        diffs = [by[(w, hi)].get("net_R", 0.0) - by[(w, lo)].get("net_R", 0.0) for w in complete]
        paired[f"{hi}-{lo}"] = bootstrap_mean_ci(diffs, n_boot=cr["n_boot"], confidence=cr["confidence"], seed=cr["seed"])
    out["paired"] = paired
    both = [w for w in wakes if (w, "B") in okc and (w, "C") in okc]
    c_ok = [c for c in calls if c["group"] == "C" and c["status"] == "ok"]
    out["report_impact"] = {
        "c_adopted_any": round(sum(c["adopted"] > 0 for c in c_ok) / len(c_ok), 4) if c_ok else None,
        "c_vs_b_view_differs": round(sum(okc[(w, "B")]["view"] != okc[(w, "C")]["view"] for w in both) / len(both), 4)
        if both else None}
    if period != "observe":
        start = market._utc(cfg["periods"][period]["start"])
        out["criteria"] = {g: _criteria(trades[g], start, cr) for g in GROUPS}
    else:
        out["criteria"] = "观察期只看结果，不判定"
    return out


def report(db, a, now):
    chain = verify_chain(db)
    cfg = _config(db, a.experiment)
    events = _events(db, a.experiment)
    attempts = sum(e["kind"] == "register" for e in _events(db))
    out = {"experiment": a.experiment, "config_hash": events[0]["body"]["config_hash"], "attempts_total": attempts,
           "chain": chain, "report_cost_monthly": cfg["report_cost_monthly"], "sections": {}}
    for period in PERIODS:
        if not _visible(cfg, events, period, now):
            out["sections"][period] = {"sealed": True, "note": "确认期结束后计算" if period == "confirm"
                                       else "留出期打开前不计算、不显示"}
        else:
            out["sections"][period] = _section(cfg, events, period, now)
    rejected = [e["body"] for e in _events(db) if e["kind"] == "register_rejected"]
    out["rejected_registrations"] = len(rejected)
    return out


def status(db, a, now):
    cfg = _config(db, a.experiment)
    period = period_of(cfg, now)
    return {"experiment": a.experiment, "period": period, "pairs": pairs_for(cfg, period) if period else [],
            "on_schedule": _on_schedule(cfg, now), "groups": list(GROUPS), "venue": cfg["venue"], "tf": cfg["tf"], "format": cfg["format"]}


# ------------------------------------------------------------------ 命令行
WRITE = {"register", "snapshot", "record", "settle", "open-holdout"}


def run(a, now):
    write = a.action in WRITE
    if not write and not _db_path().exists():
        raise ValueError("前向验证库不存在")
    with closing(_connect(write)) as db:
        if write:
            verify_chain(db)
        fn = {"register": lambda: register(db, a.config, now), "snapshot": lambda: snapshot(db, a, now),
              "record": lambda: record(db, a, now), "settle": lambda: settle(db, a, now),
              "open-holdout": lambda: open_holdout(db, a, now), "report": lambda: report(db, a, now),
              "replay": lambda: {**replay(db, a, now), "chain": verify_chain(db)},
              "verify": lambda: verify_chain(db), "status": lambda: status(db, a, now)}[a.action]
        try:
            result = fn()
        except Exception:
            if write:
                db.rollback()
            raise
        if write:
            db.commit()
        return result


def add_parser(sub, emit):
    def command(a):
        try:
            result = run(a, datetime.now(timezone.utc))
            ok = not result.get("rejected") and not result.get("mismatches")
            return emit({"ok": ok, "executable": False, **result}, True)
        except (ValueError, TypeError, KeyError, OverflowError, OSError, sqlite3.Error, ImportError) as exc:
            error = str(exc) if type(exc) in (ValueError, sqlite3.IntegrityError) else type(exc).__name__
            return emit({"ok": False, "executable": False, "error": error}, True)

    p = sub.add_parser("forward", help="v2.64 多组前向验证：登记、三组快照、离线结果、报告，无交易接口")
    p.set_defaults(fn=command)
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("register", help="登记并冻结实验配置").add_argument("--config", required=True, type=Path)
    actions.add_parser("verify", help="核对整条哈希链")
    for name in ("status", "snapshot", "record", "settle", "open-holdout", "report", "replay"):
        cmd = actions.add_parser(name)
        cmd.add_argument("--experiment", required=True)
        if name in ("snapshot", "settle", "open-holdout", "replay"):
            cmd.add_argument("--data-dir", required=True, type=Path)
        if name in ("snapshot", "record"):
            cmd.add_argument("--wake-id", required=True)
        if name == "snapshot":
            cmd.add_argument("--pair", required=True)
        if name == "record":
            cmd.add_argument("--group", required=True, choices=GROUPS)
            cmd.add_argument("--order", required=True, type=int)
            cmd.add_argument("--elapsed-s", required=True, type=float)
            cmd.add_argument("--exit-code", required=True, type=int)
