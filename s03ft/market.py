"""v2.55 本地观察。只读行情，单独保留快照和模拟判断，不接交易引擎。"""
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
    return {"version": VERSION, "wake_id": a.wake_id, "pair": a.pair, "venue": a.venue,
            "mode": "replay" if a.as_of is not None else "forward", "as_of": as_of.isoformat(),
            "captured_at": now.isoformat(), "format": a.format, "frames": frames,
            "context": context, "ohlcv_columns": COLS, "executable": False}


def validate(d, snap, now):
    """判断只能引用快照已有证据。方向性假设的价格只做结构检查。"""
    required = {"snapshot_id", "view", "thesis", "evidence", "confidence", "model", "prompt_version"}
    if d["view"] in ("long", "short"):
        required |= {"entry_zone", "entry_price", "stop", "invalidate", "targets", "valid_until"}
    elif d["view"] != "wait":
        raise ValueError("view 只允许 wait / long / short")
    if set(d) != required:
        raise ValueError("缺少必填项或含未允许字段")
    for key, limit in (("thesis", 1000), ("model", 100), ("prompt_version", 100)):
        if not isinstance(d[key], str) or not d[key].strip() or len(d[key]) > limit:
            raise ValueError(f"{key} 为空或过长")
    if not 0 <= _number(d["confidence"]) <= 1:
        raise ValueError("置信度应在 0 至 1 之间")
    fields = {f"{tf}.{k}" for tf in snap["frames"] for k in ("close", "volume", "change_pct", "sma20", "tr_mean14", "ohlcv")}
    fields |= {"context." + k for k in CONTEXT & (snap["context"] or {}).keys()}
    if not isinstance(d["evidence"], list) or not d["evidence"] or not set(d["evidence"]) <= fields:
        raise ValueError("依据须引用快照中存在的数据字段")
    as_of = _utc(snap["as_of"])
    if snap["mode"] == "forward":
        if now < as_of or any(now.timestamp() // PERIODS[k] != as_of.timestamp() // PERIODS[k] for k in snap["frames"]):
            raise ValueError("快照已过期或时钟回退，需重新观察")
    if d["view"] == "wait":
        return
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
            return {"records": rows, "missing": sum(row["decision"] is None for row in rows)}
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
