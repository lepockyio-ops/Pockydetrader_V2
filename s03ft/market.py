"""v2.55 本地观察。只读行情，单独保留快照和模拟判断，不接交易引擎。

v2.60：快照可选加入衍生品（资金费率、标记价）和机构周报（--sources），判断须逐份处理周报、
分开写支持和反驳的数据、给出重新评估条件。不带 --sources 时仍按 v2.55 格式。
v2.109：周报由程序直接截取原文，不再经 LLM 整理；采纳或否决须附原文引句，由程序核对。"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

PERIODS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
COLS = ["open", "high", "low", "close", "volume"]
CONTEXT = {"regime", "news_event_count", "open_positions", "open_risk_pct"}
VERSION = "2.55"
VERSION_SYNTH = "2.60"
SOURCES = ("market", "derivs", "research")
DERIV_PERIODS = {**PERIODS, "8h": 28800}
FUNDING_N = 9          # 示例值：资金费率取最近 9 期
FUNDING_LIMIT = 0.1    # 单期资金费率绝对值 ≥ 10% 视为数据异常（格式检查，不是交易阈值）
REASSESS_MAX = 5       # 示例值：重新评估条件最多 5 条
STANCES = ("adopted", "rejected", "noted")
SCALAR_FIELDS = ("close", "volume", "change_pct", "sma20", "tr_mean14")
DERIV_FIELDS = ("funding_last", "funding_mean", "funding_history", "mark_close", "basis_pct")


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _hash(obj):
    return hashlib.sha256(_json(obj).encode()).hexdigest()


def _unique(items):
    if len(dict(items)) != len(items):
        raise ValueError("JSON 字段重复")
    return dict(items)


def _utc(s):
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        raise ValueError("时间必须包含时区")
    return d.astimezone(timezone.utc)


def _number(v):
    if type(v) not in (int, float) or not math.isfinite(v):
        raise ValueError("要求有限数字")
    return v


def _frame(path, tf, as_of):
    import numpy as np
    import pandas as pd

    # 时间按开盘记，CSV 要求显式时区，Feather 使用交易框架的 UTC date。
    if path.suffix == ".csv":
        df = pd.read_csv(path, usecols=["time", *COLS])
        if not df.time.astype(str).str.contains(r"(?:Z|[+-]\d\d:\d\d)$").all():
            raise ValueError("CSV 开盘时间必须带时区")
        times = pd.to_datetime(df.time, utc=True, format="ISO8601")
    else:
        df = pd.read_feather(path, columns=["date", *COLS])
        if not isinstance(df.date.dtype, pd.DatetimeTZDtype):
            raise ValueError("Feather date 必须为带时区的时间列")
        times = df.date.dt.tz_convert("UTC")
    step = pd.Timedelta(seconds=PERIODS[tf])
    if times.isna().any():
        raise ValueError("无法识别开盘时间")
    closed = times + step <= as_of
    times = times[closed]
    if not times.is_monotonic_increasing or times.duplicated().any():
        raise ValueError(f"{tf} 已收盘数据乱序或重复")
    grid = pd.date_range(end=pd.Timestamp(as_of).floor(step) - step, periods=20, freq=step)
    if not times.tail(20).reset_index(drop=True).equals(pd.Series(grid).astype(times.dtype)):
        raise ValueError(f"{tf} 最新 20 根已收盘 K 线不足、过期、错位或有缺口")
    bars = df.loc[closed, COLS].tail(20)
    if any(pd.api.types.is_bool_dtype(bars[c]) for c in COLS):
        raise ValueError("K 线包含布尔值")
    bars = bars.astype(float)
    if (not np.isfinite(bars.to_numpy()).all() or (bars[COLS[:4]] <= 0).any().any()
            or (bars.volume < 0).any() or (bars.high < bars[["open", "close"]].max(axis=1)).any()
            or (bars.low > bars[["open", "close"]].min(axis=1)).any()):
        raise ValueError(f"{tf} OHLCV 数据异常")
    prev = bars.close.shift(1)
    tr = pd.concat([bars.high - bars.low, (bars.high - prev).abs(), (bars.low - prev).abs()], axis=1).max(axis=1)
    last = bars.iloc[-1]
    return {"closed_at": (grid[-1] + step).isoformat(), "first_open": grid[0].isoformat(),
            "ohlcv": bars.values.tolist(), "close": float(last.close), "volume": float(last.volume),
            "change_pct": float((last.close / prev.iloc[-1] - 1) * 100),
            "sma20": float(bars.close.mean()), "tr_mean14": float(tr.tail(14).mean())}


def _context(path, venue, pair, as_of, interval):
    if path is None:
        return None
    obj = json.loads(path.read_text("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(obj, dict) or set(obj) - CONTEXT - {"venue", "pair", "available_at"}
            or obj["venue"] != venue or obj["pair"] != pair):
        raise ValueError("上下文不匹配或含未允许字段")
    if not 0 <= (as_of - _utc(obj["available_at"])).total_seconds() < interval:
        raise ValueError("上下文尚不可见或已过期")
    for key in CONTEXT & obj.keys():
        v = obj[key]
        if key == "regime":
            if v not in ("up", "down", "range", "unknown"):
                raise ValueError("未知行情状态")
        elif _number(v) < 0 or (key != "open_risk_pct" and type(v) is not int):
            raise ValueError("上下文数值无效")
    return obj


def _tz_dates(df, what):
    import pandas as pd

    if "date" not in df.columns or not isinstance(df.date.dtype, pd.DatetimeTZDtype):
        raise ValueError(f"{what}文件须有带时区的 date 列")
    times = df.date.dt.tz_convert("UTC")
    if times.isna().any() or not times.is_monotonic_increasing or times.duplicated().any():
        raise ValueError(f"{what}数据乱序、重复或时间无效")
    return times


def _floats(values, what):
    out = []
    for v in values:
        if "bool" in type(v).__name__ or not hasattr(v, "__float__") or isinstance(v, str):
            raise ValueError(f"{what}数值无效")
        f = float(v)
        if not math.isfinite(f):
            raise ValueError(f"{what}数值无效")
        out.append(f)
    return out


def funding_file(data_dir, stem, tf):
    """资金费率文件。v2.108：freqtrade 2026.11 不管几小时结算一次都存成 1h 文件名，只按设置的周期找会一直找不到；
    设置的那个没有时用目录里实际有的那个。"""
    path = Path(data_dir) / f"{stem}-{tf}-funding_rate.feather"
    if path.exists():
        return path
    return next(iter(sorted(Path(data_dir).glob(f"{stem}-*-funding_rate.feather"))), path)


def funding_step(times, tf):
    """两次结算隔多少秒：按最近几期实际的间隔（中位数），不足两期时按设置的周期。"""
    gaps = sorted((b - a).total_seconds() for a, b in zip(times, times[1:]))
    return gaps[len(gaps) // 2] if gaps else DERIV_PERIODS[tf]


def _derivs(a, stem, as_of, frames):
    """资金费率按结算时间、标记价按已收盘 K 线截断到快照时刻。文件不存在或已过期记为缺失，不报错；数值异常则拒绝。"""
    import pandas as pd

    mark_tf = a.mark_tf                    # v2.108：freqtrade 只按 K 线周期和 1h 存标记价，没有 8h；设置的没有时用 1h
    if not (a.data_dir / f"{stem}-{mark_tf}-mark.feather").exists() and (a.data_dir / f"{stem}-1h-mark.feather").exists():
        mark_tf = "1h"
    out, missing = {"funding_tf": a.funding_tf, "mark_tf": mark_tf}, []
    path = funding_file(a.data_dir, stem, a.funding_tf)
    if path.exists():
        df = pd.read_feather(path)
        col = "funding_rate" if "funding_rate" in df.columns else "open"
        if col not in df.columns:
            raise ValueError("资金费率文件缺少费率列")
        times = _tz_dates(df, "资金费率")
        keep = times <= as_of
        times, rates = times[keep].tail(FUNDING_N), _floats(df.loc[keep, col].tail(FUNDING_N).tolist(), "资金费率")
        if any(abs(r) >= FUNDING_LIMIT for r in rates):
            raise ValueError("资金费率数值异常")
        if rates and (as_of - times.iloc[-1]).total_seconds() <= 2 * funding_step(list(times), a.funding_tf):
            out.update(funding_history=[[t.isoformat(), r] for t, r in zip(times, rates)],
                       funding_last=rates[-1], funding_mean=sum(rates) / len(rates),
                       funding_at=times.iloc[-1].isoformat())
        else:
            missing.append("funding")
    else:
        missing.append("funding")
    path = a.data_dir / f"{stem}-{mark_tf}-mark.feather"
    if path.exists():
        df = pd.read_feather(path)
        if "close" not in df.columns:
            raise ValueError("标记价文件缺少 close 列")
        times = _tz_dates(df, "标记价")
        step = pd.Timedelta(seconds=DERIV_PERIODS[mark_tf])
        closed = times + step <= as_of
        latest = pd.Timestamp(as_of).floor(step) - step
        if closed.any() and times[closed].iloc[-1] == latest:
            close, = _floats([df.loc[closed, "close"].iloc[-1]], "标记价")
            if close <= 0:
                raise ValueError("标记价数值异常")
            out.update(mark_close=close, mark_closed_at=(latest + step).isoformat())
            if mark_tf in frames:
                out["basis_pct"] = (frames[mark_tf]["close"] / close - 1) * 100
        else:
            missing.append("mark")
    else:
        missing.append("mark")
    out["missing"] = missing
    return out


def _research(pair, as_of):
    from s03ft import reports

    return reports.excerpts(as_of, pair.split("/")[0])


def _fields(snap):
    """快照里真实存在、判断可以引用的数据字段。"""
    fields = {f"{tf}.{k}" for tf in snap["frames"] for k in (*SCALAR_FIELDS, "ohlcv")}
    fields |= {"context." + k for k in CONTEXT & (snap["context"] or {}).keys()}
    fields |= {"derivs." + k for k in DERIV_FIELDS if k in (snap.get("derivs") or {})}
    return fields


def snapshot(a, now):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", a.venue):
        raise ValueError("行情来源标识无效")
    m = re.fullmatch(r"([A-Z0-9]{1,35})/([A-Z0-9]{1,16}):([A-Z0-9]{1,16})", a.pair)
    if not m or len(set(a.tf)) != len(a.tf):
        raise ValueError("合约格式或周期列表无效")
    as_of = _utc(a.as_of) if a.as_of is not None else now
    if as_of > now:
        raise ValueError("快照时间不能晚于当前时间")
    frames = {}
    for tf in a.tf:
        path = a.data_dir / f"{'_'.join(m.groups())}-{tf}-futures.{a.format}"
        frames[tf] = _frame(path, tf, as_of)
    interval = min(PERIODS[k] for k in frames)
    context = _context(a.context, a.venue, a.pair, as_of, interval)
    sources = getattr(a, "sources", None)
    if sources is not None:
        if "market" not in sources or len(set(sources)) != len(sources):
            raise ValueError("--sources 须包含 market 且不重复")
        snap = {"version": VERSION_SYNTH, "sources": [k for k in SOURCES if k in sources]}
        if "derivs" in sources:
            snap["derivs"] = _derivs(a, "_".join(m.groups()), as_of, frames)
        if "research" in sources:
            snap["research"] = _research(a.pair, as_of)
    else:
        snap = {"version": VERSION}
    return {**snap, "wake_id": a.wake_id, "pair": a.pair, "venue": a.venue,
            "mode": "replay" if a.as_of is not None else "forward", "as_of": as_of.isoformat(),
            "captured_at": now.isoformat(), "format": a.format, "frames": frames,
            "context": context, "ohlcv_columns": COLS, "executable": False}


def _text(d, key, limit):
    if not isinstance(d[key], str) or not d[key].strip() or len(d[key]) > limit:
        raise ValueError(f"{key} 为空或过长")


def _fresh(snap, now):
    as_of = _utc(snap["as_of"])
    if snap["mode"] == "forward":
        if now < as_of or any(now.timestamp() // PERIODS[k] != as_of.timestamp() // PERIODS[k] for k in snap["frames"]):
            raise ValueError("快照已过期或时钟回退，需重新观察")
    return as_of


def _direction(d, snap, now, as_of):
    if _utc(d["valid_until"]) <= (now if snap["mode"] == "forward" else as_of):
        raise ValueError("假设已过期")
    if not isinstance(d["entry_zone"], list) or len(d["entry_zone"]) != 2:
        raise ValueError("入场区间格式无效")
    lo, hi = map(_number, d["entry_zone"])
    entry, stop, invalid = (_number(d[k]) for k in ("entry_price", "stop", "invalidate"))
    sign = 1 if d["view"] == "long" else -1
    if not (0 < lo <= entry <= hi and stop > 0 and (entry - stop) * sign > 0
            and invalid > 0 and (invalid < lo if sign == 1 else invalid > hi)):
        raise ValueError("区间、止损或失效价方向错误")
    if not isinstance(d["targets"], list) or not d["targets"]:
        raise ValueError("缺少目标")
    total, last = 0.0, entry
    for t in d["targets"]:
        if not isinstance(t, dict) or set(t) != {"price", "fraction"}:
            raise ValueError("目标格式错误")
        price, fraction = _number(t["price"]), _number(t["fraction"])
        if price <= 0 or (price - last) * sign <= 0 or not 0 < fraction <= 1:
            raise ValueError("目标顺序或比例错误")
        last, total = price, total + fraction
    if abs(total - 1) > 1e-9:
        raise ValueError("目标比例之和须为 1")


DIRECTION = {"entry_zone", "entry_price", "stop", "invalidate", "targets", "valid_until"}


def validate(d, snap, now):
    """判断只能引用快照已有证据。方向性假设的价格只做结构检查。"""
    if snap.get("version") == VERSION_SYNTH:
        return _validate_synth(d, snap, now)
    required = {"snapshot_id", "view", "thesis", "evidence", "confidence", "model", "prompt_version"}
    if d["view"] in ("long", "short"):
        required |= DIRECTION
    elif d["view"] != "wait":
        raise ValueError("view 只允许 wait / long / short")
    if set(d) != required:
        raise ValueError("缺少必填项或含未允许字段")
    for key, limit in (("thesis", 1000), ("model", 100), ("prompt_version", 100)):
        _text(d, key, limit)
    if not 0 <= _number(d["confidence"]) <= 1:
        raise ValueError("置信度应在 0 至 1 之间")
    if not isinstance(d["evidence"], list) or not d["evidence"] or not set(d["evidence"]) <= _fields(snap):
        raise ValueError("依据须引用快照中存在的数据字段")
    as_of = _fresh(snap, now)
    if d["view"] != "wait":
        _direction(d, snap, now, as_of)


def _validate_synth(d, snap, now):
    """v2.60 综合判断：每份机构周报都要处理并写理由；支持与反驳分开；方向判断不能只靠周报。"""
    required = {"snapshot_id", "view", "thesis", "confidence", "model", "prompt_version", "sources",
                "report_views", "supporting", "contradicting", "reassess_if"}
    if d["view"] in ("long", "short"):
        required |= DIRECTION
    elif d["view"] != "wait":
        raise ValueError("view 只允许 wait / long / short")
    if set(d) != required:
        raise ValueError("缺少必填项或含未允许字段")
    for key, limit in (("thesis", 1500), ("model", 100), ("prompt_version", 100)):
        _text(d, key, limit)
    if not 0 <= _number(d["confidence"]) <= 1:
        raise ValueError("置信度应在 0 至 1 之间")
    if d["sources"] != snap["sources"]:
        raise ValueError("sources 须照抄快照的来源列表")
    views = {v["view_id"]: v for v in snap.get("research", [])}
    raw = any("excerpts" in v for v in views.values())          # v2.109 起是原文截取；以前的快照是整理过的观点，没有 quote
    keys = {"view_id", "stance", "reason"} | ({"quote"} if raw else set())
    rv = d["report_views"]
    if not isinstance(rv, list) or any(not isinstance(x, dict) or set(x) != keys for x in rv):
        raise ValueError(f"report_views 每项须恰好包含 {sorted(keys)}")
    got = [x["view_id"] for x in rv]
    if len(set(got)) != len(got) or set(got) != set(views):
        raise ValueError("快照里的每份机构周报都要处理一次，不能多也不能少")
    for x in rv:
        if x["stance"] not in STANCES:
            raise ValueError(f"stance 只允许 {STANCES}")
        _text(x, "reason", 300)
        if raw and not (x["quote"] is None and x["stance"] == "noted"):
            from s03ft import reports

            _text(x, "quote", 300)
            if not reports.quote_found(x["quote"], views[x["view_id"]]):
                raise ValueError("quote 在给出的周报原文里找不到（采纳或否决须逐字摘录）")
    fields = _fields(snap)
    sup, con = d["supporting"], d["contradicting"]
    if (not isinstance(sup, list) or not sup or not isinstance(con, list)
            or any(not isinstance(k, str) for k in sup + con) or len(set(sup)) != len(sup) or len(set(con)) != len(con)):
        raise ValueError("supporting 须为非空字段数组，contradicting 须为字段数组，均不重复")
    if not set(sup) | set(con) <= fields:
        raise ValueError("依据须引用快照中存在的数据字段")
    if set(sup) & set(con):
        raise ValueError("同一字段不能既支持又反驳")
    if d["view"] != "wait" and not any(not k.startswith("context.") for k in sup):
        raise ValueError("方向判断须至少有一个行情或衍生品字段支持，不能只靠机构周报")
    as_of = _fresh(snap, now)
    cond = d["reassess_if"]
    if not isinstance(cond, list) or not 1 <= len(cond) <= REASSESS_MAX:
        raise ValueError(f"reassess_if 须为 1 至 {REASSESS_MAX} 条")
    numeric = {f for f in fields if not f.endswith((".ohlcv", ".funding_history"))}
    for c in cond:
        if isinstance(c, dict) and set(c) == {"at"}:
            if _utc(c["at"]) <= as_of:
                raise ValueError("重新评估时间须晚于快照时刻")
        elif isinstance(c, dict) and set(c) == {"field", "op", "value"}:
            if c["field"] not in numeric or c["op"] not in ("<", "<=", ">", ">="):
                raise ValueError("重新评估条件须引用快照里的数值字段，比较符为 < <= > >=")
            _number(c["value"])
        else:
            raise ValueError("重新评估条件须为 {field, op, value} 或 {at}")
    if d["view"] != "wait":
        _direction(d, snap, now, as_of)


def usage(records):
    """按报告统计采纳、否决、只记录的次数（v2.63；v2.109 起一份报告一条）。"""
    out = {}
    for r in records:
        snap, dec = r["snapshot"], r["decision"]
        if snap.get("version") != VERSION_SYNTH or dec is None:
            continue
        meta = {v["view_id"]: v for v in snap.get("research", [])}
        for x in dec["input"]["report_views"]:
            v = meta[x["view_id"]]
            e = out.setdefault(x["view_id"], {"source": v["source"], "doc_sha256": v["doc_sha256"],
                                              "asset": v["asset"], **{k: 0 for k in STANCES}})
            e[x["stance"]] += 1
    return out


SCHEMA = """CREATE TABLE IF NOT EXISTS observations (
    snapshot_id TEXT PRIMARY KEY, wake_id TEXT NOT NULL, venue TEXT NOT NULL, pair TEXT NOT NULL,
    snapshot TEXT NOT NULL, decision TEXT, decision_hash TEXT, UNIQUE(wake_id, venue, pair))"""


def _read(row):
    sid, raw, decision, digest = row
    snap = json.loads(raw)
    result = json.loads(decision) if decision else None
    if (_hash(snap) != sid or (result is not None and result["input"]["snapshot_id"] != sid)
            or (None if result is None else _hash(result)) != digest):
        raise ValueError("快照或决策内容校验失败")
    return {"snapshot_id": sid, "snapshot": snap, "decision": result, "decision_hash": digest}


def run(a, now, stream):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", a.wake_id):
        raise ValueError("唤醒编号无效")
    default_db = Path.home() / ".local/state/s03/observations.sqlite"
    db = Path(os.environ.get("S03_OBSERVATIONS_DB", default_db)).resolve()
    columns = "snapshot_id,snapshot,decision,decision_hash"
    if a.action == "snapshot":
        snap = snapshot(a, now)
        sid = _hash(snap)
        db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(SCHEMA)
            conn.execute("INSERT INTO observations(snapshot_id,wake_id,venue,pair,snapshot) VALUES (?,?,?,?,?)",
                         (sid, a.wake_id, a.venue, a.pair, _json(snap)))
        return {"snapshot_id": sid, "snapshot": snap}
    mode = "ro" if a.action == "review" else "rw"
    with closing(sqlite3.connect(db.as_uri() + "?mode=" + mode, uri=True)) as conn, conn:
        query = f"SELECT {columns} FROM observations WHERE wake_id=?"
        if a.action == "review":
            rows = [_read(row) for row in conn.execute(query + " ORDER BY venue,pair", (a.wake_id,))]
            if not rows:
                raise ValueError("没有该唤醒的观察记录")
            if any(row["snapshot"]["wake_id"] != a.wake_id for row in rows):
                raise ValueError("快照与唤醒编号不匹配")
            return {"records": rows, "missing": sum(row["decision"] is None for row in rows),
                    "report_usage": usage(rows)}
        if a.action != "observe":
            raise ValueError("未知动作")
        raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("判断内容过长")
        d = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(d, dict) or not isinstance(d.get("snapshot_id"), str):
            raise ValueError("需提供快照编号")
        sid = d["snapshot_id"]
        row = conn.execute(query + " AND snapshot_id=?", (a.wake_id, sid)).fetchone()
        if row is None:
            raise ValueError("唤醒编号和快照不匹配")
        snap = _read(row)["snapshot"]
        if snap["wake_id"] != a.wake_id:
            raise ValueError("快照与唤醒编号不匹配")
        validate(d, snap, now)
        result = {"input": d, "recorded_at": now.isoformat(), "executable": False, "mode": snap["mode"]}
        digest = _hash(result)
        changed = conn.execute("UPDATE observations SET decision=?,decision_hash=? WHERE snapshot_id=? AND decision IS NULL",
                               (_json(result), digest, sid))
        if changed.rowcount != 1:
            raise ValueError("此快照已有决策，禁止覆盖")
        return {"decision": result, "decision_hash": digest}


def add_parser(sub, emit):
    def command(a):
        try:
            return emit({"ok": True, **run(a, datetime.now(timezone.utc), sys.stdin)}, True)
        except sqlite3.IntegrityError:
            return emit({"ok": False, "error": "同一唤醒的该合约已有快照"}, True)
        except (ValueError, TypeError, KeyError, OverflowError, OSError, sqlite3.Error, ImportError) as exc:
            message = str(exc) if type(exc) is ValueError else type(exc).__name__
            return emit({"ok": False, "error": message}, True)

    p = sub.add_parser("market", help="本地观察与模拟判断，无订单接口")
    actions = p.add_subparsers(dest="action", required=True)
    p.set_defaults(fn=command)
    cmd = actions.add_parser("snapshot")
    for action in (cmd, actions.add_parser("observe"), actions.add_parser("review")):
        action.add_argument("--wake-id", required=True)
    cmd.add_argument("--venue", required=True)
    cmd.add_argument("--pair", required=True)
    cmd.add_argument("--tf", nargs="+", choices=PERIODS, required=True)
    cmd.add_argument("--format", choices=["csv", "feather"], required=True)
    cmd.add_argument("--data-dir", type=Path, required=True)
    cmd.add_argument("--as-of", help="回放时间，含时区。不填则按采集时间前向记录")
    cmd.add_argument("--context", type=Path, help="可选的脱敏 JSON 摘要")
    cmd.add_argument("--sources", nargs="+", choices=SOURCES,
                     help="v2.60 来源：market 必选，可加 derivs（资金费率、标记价）、research（机构周报原文截取）；不填为 v2.55 格式")
    cmd.add_argument("--funding-tf", choices=["1h", "4h", "8h"], default="8h", help="资金费率文件周期，按交易所设置（默认 8h）")
    cmd.add_argument("--mark-tf", choices=sorted(DERIV_PERIODS), default="8h", help="标记价文件周期，按交易所设置（默认 8h）")
