"""第三阶段（临场下单）准备：v2.77 档位 3 与边界文件，v2.78 唤醒与影子模式。**本模块没有任何下单接口。**

第三阶段让交易员 agent 在看盘时自己决定开仓、平仓、收紧止损（用户 2026-12-22 决定先开发 v2.77–v2.78）。这两版只做准备：
- v2.77：档位文件 `/etc/s03/agent-live/agent-level`（内容须为 3）与边界文件 `/etc/s03/agent-live/bounds.json`
  （你写、root 拥有、组和其他用户不可写，agent 只读），`s03ft live bounds` 只读查询；决策记录格式与按边界的逐条核对。
- v2.78：定时 + 事件唤醒（`s03ft live scan` 只算不写），影子模式（`s03ft live record` 把交易员的决定按边界核对后
  记成纸面成交，`s03ft live update` 用已收盘 K 线结算止损、限价成交、到期），`s03ft live report` 汇总。
  影子记录是关卡 1（建议跑满 4 周）的证据；启用下单代理（v2.79）由你决定。

边界文件里的数值全部由你填写，代码不预设（示例文件 deploy/agent-live/bounds.example.json 里都是示例值）。
仓位、杠杆、交易所止损、总开关仍由框架执行；影子模式只记 R（以初始止损距离为 1R），不涉及金额。
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import re
import sqlite3
import stat
import sys
import uuid
from contextlib import closing
from pathlib import Path

LIVE_DIR = os.environ.get("S03_LIVE_DIR", "/etc/s03/agent-live")
LIVE_DB = os.environ.get("S03_LIVE_DB", "/var/lib/s03-live/shadow.sqlite")
OWNER_UID = 0                                         # 档位与边界文件必须由 root 拥有
LEVEL = "3"
MODES = ("shadow", "testnet")                         # v2.79：testnet = 影子记录照常，合格的开仓另经临场代理交给独立官方模拟盘
ASSET_CLASSES = ("crypto", "us_equity")
EVENTS = ("interval", "breakout", "vol_spike", "funding", "us_open", "us_close", "earnings", "news")
ENTER = {"enter_long": 1, "enter_short": -1}
MANAGE = ("tighten", "reduce", "exit", "hold")
ACTIONS = (*ENTER, *MANAGE, "no_trade")
ORDER_TYPES = ("limit", "ioc")
FIELDS = {"enabled", "mode", "authorized_from", "exchange", "pair_pool", "directions", "max_risk_scale",
          "max_new_per_day", "max_open", "pair_cooldown_h", "max_slippage_bp", "order_types", "limit_valid_min",
          "us_closed_entry", "earnings_block_h", "max_hold_days", "min_confidence", "max_price_age_min", "shadow", "wake"}
WAKE_FIELDS = {"interval_h", "events", "breakout_days", "vol_spike_ratio", "vol_lookback_h", "funding_abs",
               "us_window_min", "earnings_ahead_h", "event_cooldown_h"}
SHADOW_FIELDS = {"fee_bp"}
PAIR_RE = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,30}/[A-Z0-9]{1,12}:[A-Z0-9]{1,12}")
WAKE_RE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
MAX_REASON, MAX_EVIDENCE, MAX_EVIDENCE_ITEM, MAX_DECISIONS = 300, 10, 160, 30
UTC = _dt.timezone.utc


# ------------------------------------------------------------------ 公共
def _utc(text) -> _dt.datetime:
    t = _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("时间须含时区")
    return t.astimezone(UTC)


def _num(x, what, lo=None, hi=None, lo_open=False) -> float:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
        raise ValueError(f"{what} 须为有限数字")
    x = float(x)
    if lo is not None and (x < lo or (lo_open and x == lo)):
        raise ValueError(f"{what} 超出范围")
    if hi is not None and x > hi:
        raise ValueError(f"{what} 超出范围")
    return x


def _int(x, what, lo=0) -> int:
    if isinstance(x, bool) or not isinstance(x, int) or x < lo:
        raise ValueError(f"{what} 须为 ≥ {lo} 的整数")
    return x


def _unique(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"重复的键：{k}")
        out[k] = v
    return out


def _protected_text(path: Path, owner_uid: int) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or info.st_mode & 0o022:
        raise ValueError(f"{path.name} 须为 root 拥有、组和其他用户不可写的普通文件")
    return path.read_text("utf-8")


def _strategies() -> None:
    p = str(Path(__file__).resolve().parents[1] / "user_data" / "strategies")
    if p not in sys.path:
        sys.path.insert(0, p)


# ------------------------------------------------------------------ v2.77 档位与边界
def read_level(live_dir: str | Path = LIVE_DIR, owner_uid: int = 0) -> str | None:
    p = Path(live_dir) / "agent-level"
    try:
        return _protected_text(p, owner_uid).strip()
    except FileNotFoundError:
        return None


def check_bounds(b: dict) -> dict:
    """边界文件结构与取值校验。所有字段必填，没有默认值（数值由你设定）。出错 ValueError。"""
    if not isinstance(b, dict):
        raise ValueError("边界文件须为 JSON 对象")
    if set(b) != FIELDS:
        missing, extra = sorted(FIELDS - set(b)), sorted(set(b) - FIELDS)
        raise ValueError(f"边界文件字段不对：缺 {missing}，多 {extra}")
    if not isinstance(b["enabled"], bool) or not isinstance(b["us_closed_entry"], bool):
        raise ValueError("enabled、us_closed_entry 须为 true / false")
    if b["mode"] not in MODES:
        raise ValueError(f"mode 只能是 {MODES}（没有真钱模式）")
    _utc(b["authorized_from"])
    if b["exchange"] not in ("okx", "binance", "hyperliquid", "bitget"):
        raise ValueError("exchange 只能是 okx、binance、hyperliquid、bitget")
    pool = b["pair_pool"]
    if not isinstance(pool, dict) or not pool or set(pool) - set(ASSET_CLASSES):
        raise ValueError(f"pair_pool 须为 {{资产类别: [交易对]}}，类别只能是 {ASSET_CLASSES}")
    seen = set()
    for cls, pairs in pool.items():
        if not isinstance(pairs, list) or not pairs:
            raise ValueError(f"pair_pool.{cls} 须为非空列表")
        for p in pairs:
            if not isinstance(p, str) or not PAIR_RE.fullmatch(p):
                raise ValueError(f"交易对格式不对：{p!r}（例如 BTC/USDT:USDT）")
            if p in seen:
                raise ValueError(f"交易对重复：{p}")
            seen.add(p)
    if not isinstance(b["directions"], list) or not b["directions"] or set(b["directions"]) - {"long", "short"}:
        raise ValueError("directions 须为 long / short 的非空列表")
    if not isinstance(b["order_types"], list) or not b["order_types"] or set(b["order_types"]) - set(ORDER_TYPES):
        raise ValueError(f"order_types 须为 {ORDER_TYPES} 的非空子集（不开放市价单）")
    _num(b["max_risk_scale"], "max_risk_scale", 0, 1, lo_open=True)
    _int(b["max_new_per_day"], "max_new_per_day", 1)
    _int(b["max_open"], "max_open", 1)
    _num(b["pair_cooldown_h"], "pair_cooldown_h", 0)
    _num(b["max_slippage_bp"], "max_slippage_bp", 0, 500, lo_open=True)
    _num(b["limit_valid_min"], "limit_valid_min", 0, 10080, lo_open=True)
    _num(b["earnings_block_h"], "earnings_block_h", 0)
    _num(b["max_hold_days"], "max_hold_days", 0, 365, lo_open=True)
    _num(b["min_confidence"], "min_confidence", 0, 1)
    _num(b["max_price_age_min"], "max_price_age_min", 0, 1440, lo_open=True)
    sh = b["shadow"]
    if not isinstance(sh, dict) or set(sh) != SHADOW_FIELDS:
        raise ValueError(f"shadow 须含且只含 {sorted(SHADOW_FIELDS)}")
    _num(sh["fee_bp"], "shadow.fee_bp", 0, 100)
    w = b["wake"]
    if not isinstance(w, dict) or set(w) != WAKE_FIELDS:
        raise ValueError(f"wake 须含且只含 {sorted(WAKE_FIELDS)}")
    if not isinstance(w["events"], list) or set(w["events"]) - set(EVENTS) or len(set(w["events"])) != len(w["events"]):
        raise ValueError(f"wake.events 须为 {EVENTS} 的子集，不重复")
    _num(w["interval_h"], "wake.interval_h", 0, 168, lo_open=True)
    _int(w["breakout_days"], "wake.breakout_days", 2)
    _num(w["vol_spike_ratio"], "wake.vol_spike_ratio", 1, lo_open=True)
    _int(w["vol_lookback_h"], "wake.vol_lookback_h", 24)
    _num(w["funding_abs"], "wake.funding_abs", 0, 0.1, lo_open=True)
    _num(w["us_window_min"], "wake.us_window_min", 0, 390, lo_open=True)
    _num(w["earnings_ahead_h"], "wake.earnings_ahead_h", 0, 720, lo_open=True)
    _num(w["event_cooldown_h"], "wake.event_cooldown_h", 0)
    return b


def load_bounds(live_dir: str | Path = LIVE_DIR, owner_uid: int = 0) -> dict | None:
    """文件不存在 = 没启用（None）；格式或权限有问题 = ValueError（一律拒绝）。"""
    p = Path(live_dir) / "bounds.json"
    try:
        text = _protected_text(p, owner_uid)
    except FileNotFoundError:
        return None
    return check_bounds(json.loads(text, object_pairs_hook=_unique))


def asset_class(b: dict, pair: str) -> str | None:
    return next((c for c, ps in b["pair_pool"].items() if pair in ps), None)


def blocked_reason(b: dict | None, level: str | None, now: _dt.datetime) -> str | None:
    if b is None:
        return "没有边界文件（第三步未启用）"
    if not b["enabled"]:
        return "边界文件 enabled = false"
    if level != LEVEL:
        return f"档位不是 3（现在是 {level or '缺失'}）"
    if now < _utc(b["authorized_from"]):
        return "还没到授权起点 authorized_from"
    return None


# ------------------------------------------------------------------ 影子账本
SCHEMA = """
create table if not exists wakes (wake_id text primary key, at text not null, status text not null, events text not null);
create table if not exists decisions (id text primary key, wake_id text not null, at text not null, pair text not null,
  action text not null, accepted integer not null, rejections text not null, payload text not null, events text not null);
create table if not exists positions (id text primary key, decision_id text not null, pair text not null, side integer not null,
  status text not null, order_type text not null, created_at text not null, expires_at text, limit_price real,
  entry_at text, entry_price real, stop0 real not null, stop real not null, risk_scale real not null, remaining real not null,
  realized_r real not null, closed_at text, close_reason text, checked_until text, confidence real not null,
  expected_hold_days real not null, events text not null);
create table if not exists fired (pair text not null, event text not null, at text not null);
create table if not exists settlements (seq integer primary key, position_id text not null, at text not null,
  reason text not null, fraction real not null, price real not null, slip_r real not null, fee_r real not null, funding_r real);
"""
FUNDING_MAX_GAP_H = 8         # 示例值：资金费记录的最大间隔（小时），OKX、Binance 最长 8 小时；间隔更大算缺数据


def connect(path: str | Path = LIVE_DB) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def _iso(t: _dt.datetime) -> str:
    return t.astimezone(UTC).isoformat()


# ------------------------------------------------------------------ 行情（已收盘 K 线）
def load_bars(data_dir: str | Path, pair: str, tf: str, fmt: str = "feather"):
    """freqtrade 数据目录里的已下载 K 线（{BASE}_{QUOTE}_{SETTLE}-{tf}-futures.{fmt}）→ DataFrame（index = 开盘时间 UTC）。"""
    import pandas as pd

    stem = pair.replace("/", "_").replace(":", "_")
    p = Path(data_dir) / f"{stem}-{tf}-futures.{fmt}"
    if fmt == "csv":
        df = pd.read_csv(p)
        t = pd.to_datetime(df["time" if "time" in df else "date"], utc=True)
    else:
        df = pd.read_feather(p)
        t = pd.to_datetime(df["date"], utc=True)
    df = df.assign(t=t).set_index("t")[["open", "high", "low", "close", "volume"]].astype(float)
    return df[~df.index.duplicated(keep="last")].sort_index()


def _closed(df, tf_s: int, now: _dt.datetime):
    import pandas as pd

    return df[df.index + pd.Timedelta(seconds=tf_s) <= now]


def ref_price(bars_1h, now: _dt.datetime, max_age_min: float) -> tuple[float, _dt.datetime] | None:
    """参考价 = 最近一根已收盘 1 小时 K 线的收盘价；收盘时间离现在超过 max_age_min 视为过期（None）。"""
    import pandas as pd

    c = _closed(bars_1h, 3600, now)
    if c.empty:
        return None
    closed_at = (c.index[-1] + pd.Timedelta(hours=1)).to_pydatetime()
    if (now - closed_at).total_seconds() > max_age_min * 60:
        return None
    return float(c["close"].iloc[-1]), closed_at


# ------------------------------------------------------------------ v2.78 事件
def _us_session(now: _dt.datetime) -> dict:
    _strategies()
    from fw_sessions import NyseCalendar

    cal = NyseCalendar("regular")
    st = cal.status(now)
    d = now.astimezone(_dt.timezone(_dt.timedelta(hours=-5))).date()      # 只用于取“今天”的候选日，下面按日历精确判断
    hours = [h for h in (cal.hours(d), cal.hours(d + _dt.timedelta(days=1)), cal.hours(d - _dt.timedelta(days=1))) if h]
    return {"is_open": st.is_open, "minutes_since_open": st.minutes_since_open, "minutes_to_close": st.minutes_to_close,
            "next_open": st.next_open.isoformat() if st.next_open else None, "today_hours": [[h[0].isoformat(), h[1].isoformat()] for h in hours]}


def earnings_for(pair: str, now: _dt.datetime, ahead_h: float, behind_h: float = 0.0, path: str | None = None) -> list[str]:
    """个股事件文件（v2.30，S03_EQUITY_EVENTS_FILE）里，这只股票在 [now − behind_h, now + ahead_h] 内的事件时间。"""
    _strategies()
    import fw_assets as A

    path = path if path is not None else os.environ.get("S03_EQUITY_EVENTS_FILE", "")
    if not path:
        return []
    info = A.load_equity_events(path)
    if info.get("error"):
        return []
    names = A.event_symbols(pair)
    lo, hi = now - _dt.timedelta(hours=behind_h), now + _dt.timedelta(hours=ahead_h)
    return sorted(t.isoformat() for sym, t, _typ, _vis in info["events"] if sym in names and lo <= t <= hi)


def earnings_problem(now: _dt.datetime, path: str | None = None) -> str | None:
    """v2.81.3：财报文件不能用的原因（未配置、不存在、损坏、超过框架默认的 3 天）；能用为 None。"""
    _strategies()
    import fw_assets as A

    path = path if path is not None else os.environ.get("S03_EQUITY_EVENTS_FILE", "")
    return A.events_status({**A.CLASS_DEFAULTS, "events_file": path}, now)[0] if path else "未配置个股事件文件"


def news_events(now: _dt.datetime, path: str | None = None) -> list[dict]:
    _strategies()
    import fw_news as N

    data, _mt = N.read_json(path if path is not None else os.environ.get("S03_NEWS_FILE", ""))
    return N.active(N.merge(N.from_blocks(data)), now) if data else []


def pair_events(b: dict, pair: str, cls: str, bars_1h, bars_1d, funding: float | None, now: _dt.datetime,
                news: list[dict], earnings: list[str]) -> list[dict]:
    """一个交易对此刻触发的事件（只用已收盘 K 线）。interval 不在这里算。"""
    import numpy as np
    import pandas as pd

    w, out = b["wake"], []
    on = set(w["events"])
    if "breakout" in on and bars_1d is not None:
        d = _closed(bars_1d, 86400, now)
        n = w["breakout_days"]
        if len(d) > n:
            last, prev = d.iloc[-1], d.iloc[-n - 1:-1]
            if last.close > prev.high.max():
                out.append({"event": "breakout", "detail": f"日线收盘 {last.close:g} 高于前 {n} 天最高 {prev.high.max():g}"})
            elif last.close < prev.low.min():
                out.append({"event": "breakout", "detail": f"日线收盘 {last.close:g} 低于前 {n} 天最低 {prev.low.min():g}"})
    if "vol_spike" in on and bars_1h is not None:
        h = _closed(bars_1h, 3600, now)
        k = w["vol_lookback_h"]
        if len(h) > k + 1:
            prev_close = h.close.shift(1)
            tr = pd.concat([h.high - h.low, (h.high - prev_close).abs(), (h.low - prev_close).abs()], axis=1).max(axis=1)
            base = float(np.median(tr.iloc[-k - 1:-1]))
            if base > 0 and tr.iloc[-1] / base >= w["vol_spike_ratio"]:
                out.append({"event": "vol_spike", "detail": f"最近 1 小时波幅是前 {k} 小时中位数的 {tr.iloc[-1] / base:.1f} 倍"})
    if "funding" in on and funding is not None and abs(funding) >= w["funding_abs"]:
        out.append({"event": "funding", "detail": f"最新资金费率 {funding:.5f}"})
    if cls == "us_equity" and ({"us_open", "us_close"} & on):
        s = _us_session(now)
        win = w["us_window_min"]
        if "us_open" in on and s["is_open"] and s["minutes_since_open"] is not None and s["minutes_since_open"] <= win:
            out.append({"event": "us_open", "detail": f"美股开盘后 {s['minutes_since_open']:.0f} 分钟"})
        if "us_close" in on and s["is_open"] and s["minutes_to_close"] is not None and s["minutes_to_close"] <= win:
            out.append({"event": "us_close", "detail": f"美股收盘前 {s['minutes_to_close']:.0f} 分钟"})
    if "earnings" in on and cls == "us_equity" and earnings:
        out.append({"event": "earnings", "detail": f"财报 {earnings[0]}"})
    if "news" in on and news:
        _strategies()
        import fw_news as N

        coin = N.coin_of(pair)
        hit = [e for e in news if e.get("category") != "macro" and (e["target"] == coin or e["target"].startswith("@"))]
        if hit:
            out.append({"event": "news", "detail": f"{hit[0]['category']}:{hit[0]['target']}"})
    return out


def latest_funding(data_dir: str | Path, pair: str, now: _dt.datetime) -> float | None:
    import pandas as pd

    stem = pair.replace("/", "_").replace(":", "_")
    for p in sorted(Path(data_dir).glob(f"{stem}-*-funding_rate.feather")):
        df = pd.read_feather(p)
        col = "funding_rate" if "funding_rate" in df.columns else "open"
        t = pd.to_datetime(df["date"], utc=True)
        keep = df[t <= now]
        if len(keep):
            return float(keep[col].iloc[-1])
    return None


def scan(b: dict, data_dir: str | Path, now: _dt.datetime, con: sqlite3.Connection, fmt: str = "feather",
         news_file: str | None = None, events_file: str | None = None) -> dict:
    """要不要唤醒、为哪些交易对唤醒（只算不写）。定时：距上次唤醒 ≥ interval_h；事件：同一交易对同一事件 event_cooldown_h 内只算一次。"""
    w = b["wake"]
    last = con.execute("select max(at) from wakes").fetchone()[0]
    interval_due = "interval" in w["events"] and (last is None or now - _utc(last) >= _dt.timedelta(hours=w["interval_h"]))
    news = news_events(now, news_file) if "news" in w["events"] else []
    cool = _dt.timedelta(hours=w["event_cooldown_h"])
    pairs, errors, sessions = {}, {}, {}
    for cls, plist in b["pair_pool"].items():
        for pair in plist:
            try:
                h = load_bars(data_dir, pair, "1h", fmt)
                try:
                    d = load_bars(data_dir, pair, "1d", fmt)
                except FileNotFoundError:
                    d = None
                fund = latest_funding(data_dir, pair, now) if "funding" in w["events"] else None
                earn = earnings_for(pair, now, w["earnings_ahead_h"], path=events_file) if cls == "us_equity" else []
                evs = pair_events(b, pair, cls, h, d, fund, now, news, earn)
            except (OSError, ValueError, KeyError) as e:
                errors[pair] = f"{type(e).__name__}: {str(e)[:120]}"
                continue
            fresh = []
            for e in evs:
                row = con.execute("select max(at) from fired where pair = ? and event = ?", (pair, e["event"])).fetchone()[0]
                if row is None or now - _utc(row) >= cool:
                    fresh.append(e)
            if fresh:
                pairs[pair] = fresh
            if cls == "us_equity":
                sessions[pair] = _us_session(now)
    return {"due": bool(interval_due or pairs), "interval_due": bool(interval_due), "last_wake": last,
            "pairs": pairs, "errors": errors, "us_session": sessions}


# ------------------------------------------------------------------ v2.77 决策记录格式与核对
def _text(d, key, limit, required=True):
    v = d.get(key)
    if v is None and not required:
        return None
    if not isinstance(v, str) or not v.strip() or len(v) > limit or "\n" in v:
        raise ValueError(f"{key} 须为不超过 {limit} 字的单行文字")
    return v


DECISION_KEYS = {
    "enter": {"pair", "action", "reason", "evidence", "confidence", "stop", "risk_scale", "order_type", "limit_price",
              "invalidation", "expected_hold_days"},
    "tighten": {"pair", "action", "reason", "evidence", "confidence", "position_id", "stop"},
    "reduce": {"pair", "action", "reason", "evidence", "confidence", "position_id", "fraction"},
    "exit": {"pair", "action", "reason", "evidence", "confidence", "position_id"},
    "hold": {"pair", "action", "reason", "evidence", "confidence", "position_id"},
    "no_trade": {"pair", "action", "reason", "evidence", "confidence"},
}


def shape(d: dict) -> str:
    """决策记录的形状检查（与边界无关）。返回 kind；不合格 ValueError。"""
    if not isinstance(d, dict) or d.get("action") not in ACTIONS:
        raise ValueError(f"action 只能是 {ACTIONS}")
    kind = "enter" if d["action"] in ENTER else d["action"]
    keys = DECISION_KEYS[kind] - ({"limit_price"} if kind == "enter" and d.get("order_type") == "ioc" else set())
    if set(d) != keys:
        raise ValueError(f"{d['action']} 的字段须为 {sorted(keys)}")
    if not isinstance(d["pair"], str) or not PAIR_RE.fullmatch(d["pair"]):
        raise ValueError("pair 格式不对")
    _text(d, "reason", MAX_REASON)
    ev = d["evidence"]
    if (not isinstance(ev, list) or not 1 <= len(ev) <= MAX_EVIDENCE
            or not all(isinstance(x, str) and x.strip() and len(x) <= MAX_EVIDENCE_ITEM and "\n" not in x for x in ev)):
        raise ValueError(f"evidence 须为 1–{MAX_EVIDENCE} 条单行文字（快照编号、数据字段、来源）")
    _num(d["confidence"], "confidence", 0, 1)
    if kind == "enter":
        _num(d["stop"], "stop", 0, lo_open=True)
        _num(d["risk_scale"], "risk_scale", 0, 1, lo_open=True)
        if d["order_type"] not in ORDER_TYPES:
            raise ValueError(f"order_type 只能是 {ORDER_TYPES}（不开放市价单）")
        if d["order_type"] == "limit":
            _num(d["limit_price"], "limit_price", 0, lo_open=True)
        _text(d, "invalidation", 200)
        _num(d["expected_hold_days"], "expected_hold_days", 0, 365, lo_open=True)
    if kind in MANAGE and (not isinstance(d["position_id"], str) or not re.fullmatch(r"[0-9a-f]{12}", d["position_id"])):
        raise ValueError("position_id 格式不对")
    if kind == "tighten":
        _num(d["stop"], "stop", 0, lo_open=True)
    if kind == "reduce":
        _num(d["fraction"], "fraction", 0, 1, lo_open=True)
        if d["fraction"] >= 1:
            raise ValueError("fraction 须小于 1（全部平仓用 exit）")
    return kind


def _today_entries(con, now) -> int:
    day = now.astimezone(UTC).strftime("%Y-%m-%d")
    return con.execute("select count(*) from decisions where accepted = 1 and action in ('enter_long','enter_short') "
                       "and substr(at, 1, 10) = ?", (day,)).fetchone()[0]


def check_enter(b: dict, d: dict, con, now: _dt.datetime, price: tuple[float, _dt.datetime] | None,
                news: list[dict], earnings: list[str], earnings_problem: str | None = None) -> list[str]:
    """开仓决定按边界逐条核对，返回全部不符合的原因（空 = 接受）。"""
    rej = []
    pair, side = d["pair"], ENTER[d["action"]]
    cls = asset_class(b, pair)
    if cls is None:
        rej.append("交易对不在 pair_pool")
    if ("long" if side > 0 else "short") not in b["directions"]:
        rej.append("方向不在 directions")
    if d["risk_scale"] > b["max_risk_scale"]:
        rej.append(f"risk_scale 超过 max_risk_scale {b['max_risk_scale']}")
    if d["order_type"] not in b["order_types"]:
        rej.append("order_type 不在 order_types")
    if d["confidence"] < b["min_confidence"]:
        rej.append(f"confidence 低于 min_confidence {b['min_confidence']}")
    if d["expected_hold_days"] > b["max_hold_days"]:
        rej.append(f"expected_hold_days 超过 max_hold_days {b['max_hold_days']}")
    if _today_entries(con, now) >= b["max_new_per_day"]:
        rej.append(f"今天已达 max_new_per_day {b['max_new_per_day']}")
    n_open = con.execute("select count(*) from positions where status in ('pending','open')").fetchone()[0]
    if n_open >= b["max_open"]:
        rej.append(f"持仓与挂单已达 max_open {b['max_open']}")
    if con.execute("select 1 from positions where pair = ? and status in ('pending','open')", (pair,)).fetchone():
        rej.append("这个交易对已有持仓或挂单（不加仓、不对冲）")
    last = con.execute("select max(closed_at) from positions where pair = ? and status = 'closed'", (pair,)).fetchone()[0]
    if last and now - _utc(last) < _dt.timedelta(hours=b["pair_cooldown_h"]):
        rej.append(f"平仓后 {b['pair_cooldown_h']} 小时冷却中")
    if price is None:
        rej.append(f"没有 {b['max_price_age_min']} 分钟内的已收盘 1 小时 K 线（行情过期）")
    else:
        ref = price[0]
        if (side > 0 and d["stop"] >= ref) or (side < 0 and d["stop"] <= ref):
            rej.append("止损价在参考价错误的一侧")
        if d["order_type"] == "limit":
            lp = d["limit_price"]
            if (side > 0 and not d["stop"] < lp) or (side < 0 and not d["stop"] > lp):
                rej.append("止损价在限价错误的一侧")
            if (side > 0 and lp > ref * (1 + b["max_slippage_bp"] / 1e4)) or (side < 0 and lp < ref * (1 - b["max_slippage_bp"] / 1e4)):
                rej.append("限价比参考价差出 max_slippage_bp 以上（追价）")
    if cls == "us_equity":
        s = _us_session(now)
        if not s["is_open"] and not b["us_closed_entry"]:
            rej.append("美股休市时不开仓（us_closed_entry = false）")
        if earnings_problem and b["earnings_block_h"] > 0:        # v2.81.3：数据不可用不等于没有财报；0 = 不限制财报
            rej.append(f"财报数据不可用，美股不开仓：{earnings_problem}")
        if earnings:
            rej.append(f"财报前后 {b['earnings_block_h']} 小时内不开仓（{earnings[0]}）")
    if news:
        _strategies()
        import fw_news as N

        g = N.guard(news, N.coin_of(pair), b["exchange"], side < 0, now)
        if g:
            rej.append(f"新闻守卫：{g}")
    return rej


def check_manage(b: dict, d: dict, pos: sqlite3.Row | None, price: tuple[float, _dt.datetime] | None) -> list[str]:
    if pos is None:
        return ["没有这个持仓"]
    if pos["pair"] != d["pair"]:
        return ["position_id 与 pair 不符"]
    if pos["status"] not in ("pending", "open"):
        return [f"持仓已是 {pos['status']}"]
    rej = []
    if d["action"] in ("tighten", "reduce") and pos["status"] != "open":
        rej.append("挂单还没成交，只能 exit（撤单）或 hold")
    if d["action"] == "tighten":
        s, new = pos["side"], d["stop"]
        if (s > 0 and new <= pos["stop"]) or (s < 0 and new >= pos["stop"]):
            rej.append("新止损没有更紧（不能放宽止损）")
        if price is not None and ((s > 0 and new >= price[0]) or (s < 0 and new <= price[0])):
            rej.append("新止损越过了参考价")
    if d["action"] in ("reduce", "exit") and pos["status"] == "open" and price is None:
        rej.append("行情过期，无法记录纸面成交")
    return rej


# ------------------------------------------------------------------ v2.78 影子模式：记录与结算
def _fill_price(ref: float, side: int, slip_bp: float) -> float:
    """纸面成交按最不利的滑点上限算（买入更高、卖出更低）。"""
    return ref * (1 + side * slip_bp / 1e4)


def _load_rates(data_dir: str | Path, pair: str) -> list[tuple[_dt.datetime, float]]:
    """已下载的资金费率（结算时间, 费率），按时间排序、去重。读不到就是空。"""
    import pandas as pd

    stem, out = pair.replace("/", "_").replace(":", "_"), {}
    for p in sorted(Path(data_dir).glob(f"{stem}-*-funding_rate.feather")):
        try:
            df = pd.read_feather(p)
            col = "funding_rate" if "funding_rate" in df.columns else "open"
            times = pd.to_datetime(df["date"], utc=True).dt.round("min")      # 有的交易所时间戳带几毫秒
            for t, rate in zip(times, df[col].astype(float)):
                if math.isfinite(rate):
                    out.setdefault(t.to_pydatetime(), float(rate))
        except (OSError, ValueError, KeyError):
            continue
    return sorted(out.items())


def _funding_r(pos, frac: float, at: _dt.datetime, rates) -> float | None:
    """这部分仓位从成交到平仓付出的资金费（R，正数 = 付出）。多头在正费率时付。名义价值按入场价近似。
    记录没有覆盖整段持仓时返回 None（缺数据，不当作 0）。"""
    entry, gap = _utc(pos["entry_at"]), _dt.timedelta(hours=FUNDING_MAX_GAP_H)
    times = [t for t, _ in rates]
    before, after = [t for t in times if t <= entry], [t for t in times if t > entry]
    seen = [*before[-1:], *after]
    if not before or any(b - a > gap for a, b in zip(seen, seen[1:]) if a < at):
        return None
    last = seen[-1]
    if last < at:                                             # 平仓之前还有没有该结算、但还没下载到的一次
        step = min((b - a for a, b in zip(times[-3:], times[-2:])), default=gap)
        if last + min(step, gap) < at:
            return None
    paid = sum(rate for t, rate in rates if entry <= t < at)
    return pos["side"] * paid * pos["entry_price"] * frac / abs(pos["entry_price"] - pos["stop0"])


def _close_part(con, pos, raw_price: float, frac: float, at: _dt.datetime, reason: str, fee_bp: float, slip_bp: float,
                rates) -> float:
    """平掉一部分：成交价 = 参考价按滑点上限变差，扣双边费用和资金费。每次平仓另记一行明细。返回成交价。"""
    side, risk = pos["side"], abs(pos["entry_price"] - pos["stop0"])
    price = _fill_price(raw_price, -side, slip_bp)
    fee = frac * fee_bp / 1e4 * (pos["entry_price"] + price) / risk
    fund = _funding_r(pos, frac, at, rates)
    rr = pos["realized_r"] + frac * side * (price - pos["entry_price"]) / risk - fee - (fund or 0.0)
    con.execute("insert into settlements(position_id, at, reason, fraction, price, slip_r, fee_r, funding_r) "
                "values (?, ?, ?, ?, ?, ?, ?, ?)",
                (pos["id"], _iso(at), reason, frac, price, frac * abs(price - raw_price) / risk, fee, fund))
    remaining = round(pos["remaining"] - frac, 10)
    if remaining <= 1e-9:
        con.execute("update positions set realized_r = ?, remaining = 0, status = 'closed', closed_at = ?, close_reason = ? "
                    "where id = ?", (rr, _iso(at), reason, pos["id"]))
    else:
        con.execute("update positions set realized_r = ?, remaining = ? where id = ?", (rr, remaining, pos["id"]))
    return price


def _fill_funding(con, rates_for) -> list[str]:
    """平仓时资金费还没下载到的，之后补上（每行只补一次），并从累计 R 里扣掉。"""
    done = []
    for s in con.execute("select s.*, p.pair, p.side, p.entry_at, p.entry_price, p.stop0 from settlements s "
                         "join positions p on p.id = s.position_id where s.funding_r is null").fetchall():
        fund = _funding_r(s, s["fraction"], _utc(s["at"]), rates_for(s["pair"]))
        if fund is None:
            continue
        con.execute("update settlements set funding_r = ? where seq = ? and funding_r is null", (fund, s["seq"]))
        con.execute("update positions set realized_r = realized_r - ? where id = ?", (fund, s["position_id"]))
        done.append(s["position_id"])
    return done


def record(b: dict, level: str | None, payload: dict, con: sqlite3.Connection, now: _dt.datetime, data_dir: str | Path,
           fmt: str = "feather", news_file: str | None = None, events_file: str | None = None) -> dict:
    """把一次唤醒里交易员的全部决定核对后写进影子账本。同一 wake_id 只能记一次。没有任何下单接口。"""
    if not isinstance(payload, dict) or set(payload) - {"wake_id", "events", "decisions", "status"} or "wake_id" not in payload:
        raise ValueError("输入须为 {wake_id, events, decisions[, status]}")
    wake = payload["wake_id"]
    if not isinstance(wake, str) or not WAKE_RE.fullmatch(wake):
        raise ValueError("wake_id 格式不对")
    events = payload.get("events") or {}
    decisions = payload.get("decisions") or []
    if not isinstance(events, dict) or not isinstance(decisions, list) or len(decisions) > MAX_DECISIONS:
        raise ValueError(f"events 须为对象，decisions 须为不超过 {MAX_DECISIONS} 条的列表")
    status = payload.get("status", "ok")
    if status not in ("ok", "trader_invalid", "trader_failed"):
        raise ValueError("status 只能是 ok / trader_invalid / trader_failed")
    why = blocked_reason(b, level, now)
    if why:
        raise ValueError(f"未授权：{why}")
    if con.execute("select 1 from wakes where wake_id = ?", (wake,)).fetchone():
        raise ValueError("这个 wake_id 已经记录过")
    news = news_events(now, news_file)
    out = []
    with con:
        con.execute("insert into wakes values (?, ?, ?, ?)", (wake, _iso(now), status, json.dumps(events, ensure_ascii=False)))
        for pair, evs in events.items():
            for e in evs if isinstance(evs, list) else []:
                if isinstance(e, dict) and e.get("event") in EVENTS and e["event"] != "interval":
                    con.execute("insert into fired values (?, ?, ?)", (pair, e["event"], _iso(now)))
        prices: dict[str, tuple | None] = {}
        for d in decisions:
            did = uuid.uuid4().hex[:12]
            try:
                kind = shape(d)
            except ValueError as e:
                con.execute("insert into decisions values (?,?,?,?,?,?,?,?,?)",
                            (did, wake, _iso(now), str((d or {}).get("pair") if isinstance(d, dict) else ""),
                             str((d or {}).get("action") if isinstance(d, dict) else ""), 0,
                             json.dumps([f"格式：{e}"], ensure_ascii=False), json.dumps(d, ensure_ascii=False, default=str), "[]"))
                out.append({"decision_id": did, "accepted": False, "rejections": [f"格式：{e}"]})
                continue
            pair = d["pair"]
            if pair not in prices:
                try:
                    prices[pair] = ref_price(load_bars(data_dir, pair, "1h", fmt), now, b["max_price_age_min"])
                except (OSError, ValueError, KeyError):
                    prices[pair] = None
            price = prices[pair]
            pev = json.dumps(events.get(pair) or [], ensure_ascii=False)
            pos = None
            if kind == "enter":
                us = asset_class(b, pair) == "us_equity"
                earn = earnings_for(pair, now, b["earnings_block_h"], b["earnings_block_h"], events_file) if us else []
                rej = check_enter(b, d, con, now, price, news, earn, earnings_problem(now, events_file) if us else None)
            elif kind in MANAGE:
                pos = con.execute("select * from positions where id = ?", (d["position_id"],)).fetchone()
                rej = check_manage(b, d, pos, price)
            else:
                rej = [] if asset_class(b, pair) else ["交易对不在 pair_pool"]
            con.execute("insert into decisions values (?,?,?,?,?,?,?,?,?)",
                        (did, wake, _iso(now), pair, d["action"], int(not rej), json.dumps(rej, ensure_ascii=False),
                         json.dumps(d, ensure_ascii=False), pev))
            res = {"decision_id": did, "pair": pair, "action": d["action"], "accepted": not rej, "rejections": rej}
            if not rej:
                rates = _load_rates(data_dir, pair) if kind in ("reduce", "exit") else []
                res.update(_apply(b, d, kind, did, pos, price, con, now, pev, rates))
            out.append(res)
    return {"wake_id": wake, "mode": "shadow", "results": out}


def _apply(b, d, kind, did, pos, price, con, now, pev, rates) -> dict:
    fee = b["shadow"]["fee_bp"]
    if kind == "enter":
        side = ENTER[d["action"]]
        pid = uuid.uuid4().hex[:12]
        base = (pid, did, d["pair"], side)
        if d["order_type"] == "ioc":
            fill = _fill_price(price[0], side, b["max_slippage_bp"])
            con.execute("insert into positions values (?,?,?,?,'open','ioc',?,NULL,NULL,?,?,?,?,?,1,0,NULL,NULL,?,?,?,?)",
                        (*base, _iso(now), _iso(now), fill, d["stop"], d["stop"], d["risk_scale"], _iso(now),
                         d["confidence"], d["expected_hold_days"], pev))
            return {"position_id": pid, "paper_fill": fill}
        exp = now + _dt.timedelta(minutes=b["limit_valid_min"])
        con.execute("insert into positions values (?,?,?,?,'pending','limit',?,?,?,NULL,NULL,?,?,?,1,0,NULL,NULL,?,?,?,?)",
                    (*base, _iso(now), _iso(exp), d["limit_price"], d["stop"], d["stop"], d["risk_scale"], _iso(now),
                     d["confidence"], d["expected_hold_days"], pev))
        return {"position_id": pid, "pending_until": _iso(exp)}
    if kind == "tighten":
        con.execute("update positions set stop = ? where id = ?", (d["stop"], pos["id"]))
        return {"position_id": pos["id"], "stop": d["stop"]}
    if kind == "exit" and pos["status"] == "pending":
        con.execute("update positions set status = 'cancelled', closed_at = ?, close_reason = 'agent_cancel' where id = ?",
                    (_iso(now), pos["id"]))
        return {"position_id": pos["id"], "cancelled": True}
    if kind in ("reduce", "exit"):
        frac = pos["remaining"] * d["fraction"] if kind == "reduce" else pos["remaining"]
        px = _close_part(con, pos, price[0], frac, now, "agent_exit" if kind == "exit" else "agent_reduce", fee,
                         b["max_slippage_bp"], rates)
        return {"position_id": pos["id"], "paper_fill": px, "fraction": frac}
    return {}


def update(b: dict, con: sqlite3.Connection, now: _dt.datetime, data_dir: str | Path, fmt: str = "feather") -> dict:
    """用已收盘 1 小时 K 线结算：限价挂单是否成交或到期，持仓是否触及止损。同一根 K 线里先成交后止损都按最不利处理。
    v2.90：限价要被价格穿过才成交（刚好碰到不算），v2.103 起跳空也按限价成交；止损成交再计入滑点上限；平仓计入资金费，缺数据时留空、之后补上。"""
    import pandas as pd

    fee = b["shadow"]["fee_bp"]
    out = {"filled": [], "expired": [], "stopped": [], "overdue": [], "funding_filled": [], "errors": {}}
    cache: dict[str, list] = {}

    def rates_for(pair):
        if pair not in cache:
            cache[pair] = _load_rates(data_dir, pair)
        return cache[pair]

    with con:
        out["funding_filled"] = _fill_funding(con, rates_for)
        for pos in con.execute("select * from positions where status in ('pending','open')").fetchall():
            try:
                h = _closed(load_bars(data_dir, pos["pair"], "1h", fmt), 3600, now)
            except (OSError, ValueError, KeyError) as e:
                out["errors"][pos["id"]] = type(e).__name__
                continue
            start = _utc(pos["checked_until"])
            # 持仓：包含决定时刻所在的那根（对止损更保守）；挂单：只用决定之后开始的 K 线（不拿决定之前的价格成交）
            bars = h[h.index >= (pd.Timestamp(start).floor("h") if pos["status"] == "open" else pd.Timestamp(start).ceil("h"))]
            p, s = dict(pos), pos["side"]
            for t, bar in bars.iterrows():
                t_end = (t + pd.Timedelta(hours=1)).to_pydatetime()
                if p["status"] == "pending":
                    if t >= _utc(p["expires_at"]):
                        con.execute("update positions set status = 'expired', closed_at = ?, close_reason = 'limit_expired' "
                                    "where id = ?", (p["expires_at"], p["id"]))
                        out["expired"].append(p["id"])
                        p["status"] = "expired"
                        break
                    lp = p["limit_price"]
                    if (s > 0 and bar.low < lp) or (s < 0 and bar.high > lp):
                        # v2.103：挂着的限价单按限价成交。以前跳空时按开盘价，开盘价可能已到止损附近或另一侧，
                        # 1R 的距离接近 0 或反向，算出 −34R 甚至负无穷
                        p.update(status="open", entry_price=lp, entry_at=_iso(t_end))
                        con.execute("update positions set status = 'open', entry_price = ?, entry_at = ? where id = ?",
                                    (lp, p["entry_at"], p["id"]))
                        out["filled"].append(p["id"])
                    else:
                        continue
                st = p["stop"]
                if (s > 0 and bar.low <= st) or (s < 0 and bar.high >= st):
                    px = (min(bar.open, st) if s > 0 else max(bar.open, st))
                    _close_part(con, p, px, p["remaining"], t_end, "stop", fee, b["max_slippage_bp"], rates_for(p["pair"]))
                    out["stopped"].append(p["id"])
                    p["status"] = "closed"
                    break
            if p["status"] in ("pending", "open"):
                if len(bars):
                    con.execute("update positions set checked_until = ? where id = ?",
                                (_iso((bars.index[-1] + pd.Timedelta(hours=1)).to_pydatetime()), p["id"]))
                if p["status"] == "pending" and now >= _utc(p["expires_at"]):
                    con.execute("update positions set status = 'expired', closed_at = ?, close_reason = 'limit_expired' "
                                "where id = ?", (p["expires_at"], p["id"]))
                    out["expired"].append(p["id"])
                elif p["status"] == "open" and now - _utc(p["entry_at"]) > _dt.timedelta(days=b["max_hold_days"]):
                    out["overdue"].append(p["id"])          # 只提醒，不强制平仓（是否强制由你决定）
    return out


def accepted_entry(con: sqlite3.Connection, decision_id: str, wake_id: str) -> dict:
    """v2.79：临场代理只按编号从影子账本读一条已接受的开仓决定和它的纸面持仓，请求里不能带价格或数量。"""
    if not isinstance(decision_id, str) or not re.fullmatch(r"[0-9a-f]{12}", decision_id) \
            or not isinstance(wake_id, str) or not WAKE_RE.fullmatch(wake_id):
        raise ValueError("编号格式不对")
    row = con.execute("select * from decisions where id = ? and wake_id = ?", (decision_id, wake_id)).fetchone()
    if not row or row["accepted"] != 1 or row["action"] not in ENTER:
        raise ValueError("不是已接受的开仓决定")
    pos = con.execute("select * from positions where decision_id = ?", (decision_id,)).fetchone()
    if not pos:
        raise ValueError("缺少对应的纸面持仓")
    d = json.loads(row["payload"])
    shape(d)
    return {"decision_id": decision_id, "wake_id": wake_id, "at": row["at"], "decision": d, "paper": dict(pos)}


def accepted_manage(con: sqlite3.Connection, decision_id: str, wake_id: str) -> dict:
    """v2.80：临场代理按编号读一条已接受的管理决定（tighten / reduce / exit），以及它指向的纸面持仓来自哪份开仓决定。"""
    if not isinstance(decision_id, str) or not re.fullmatch(r"[0-9a-f]{12}", decision_id) \
            or not isinstance(wake_id, str) or not WAKE_RE.fullmatch(wake_id):
        raise ValueError("编号格式不对")
    row = con.execute("select * from decisions where id = ? and wake_id = ?", (decision_id, wake_id)).fetchone()
    if not row or row["accepted"] != 1 or row["action"] not in ("tighten", "reduce", "exit"):
        raise ValueError("不是已接受的收紧、减仓或平仓决定")
    d = json.loads(row["payload"])
    shape(d)
    pos = con.execute("select * from positions where id = ?", (d["position_id"],)).fetchone()
    if not pos or pos["pair"] != d["pair"]:
        raise ValueError("找不到对应的纸面持仓")
    return {"decision_id": decision_id, "wake_id": wake_id, "at": row["at"], "decision": d,
            "entry_decision_id": pos["decision_id"]}


def positions(con: sqlite3.Connection, status: tuple = ("pending", "open")) -> list[dict]:
    q = f"select * from positions where status in ({','.join('?' * len(status))}) order by created_at"
    return [dict(r) for r in con.execute(q, status).fetchall()]


def report(con: sqlite3.Connection, since: _dt.datetime | None = None) -> dict:
    """影子记录汇总（描述统计，没有阈值，不是上线判定）。"""
    import numpy as np

    cond, args = ("where created_at >= ?", (_iso(since),)) if since else ("", ())
    rows = [dict(r) for r in con.execute(f"select * from positions {cond}", args).fetchall()]
    costs = {}
    if con.execute("select 1 from sqlite_master where type = 'table' and name = 'settlements'").fetchone():
        for pid, n, miss, slip, fee, fund in con.execute(
                "select position_id, count(*), sum(funding_r is null), sum(slip_r), sum(fee_r), sum(funding_r) "
                "from settlements group by position_id"):
            costs[pid] = {"missing": miss, "slip": slip, "fee": fee, "funding": fund or 0.0}
    done = [r for r in rows if r["status"] == "closed"]
    closed = [r for r in done if r["id"] in costs]            # 按 v2.90 口径结算的；之前结算的不混在一起
    legacy = [r for r in done if r["id"] not in costs]
    mine = [costs[r["id"]] for r in closed]
    rs = np.array([r["realized_r"] for r in closed]) if closed else np.array([])

    def stats(sub):
        x = np.array([r["realized_r"] for r in sub])
        return {"n": len(sub), "win_rate": round(float((x > 0).mean()), 3) if len(x) else None,
                "avg_r": round(float(x.mean()), 3) if len(x) else None, "total_r": round(float(x.sum()), 3) if len(x) else None}

    def bucket(c):
        return "<0.6" if c < 0.6 else "0.6–0.8" if c < 0.8 else "≥0.8"

    by_conf, by_event = {}, {}
    for r in closed:
        by_conf.setdefault(bucket(r["confidence"]), []).append(r)
        evs = {e.get("event") for e in json.loads(r["events"] or "[]") if isinstance(e, dict)} or {"interval"}
        for e in evs:
            by_event.setdefault(e, []).append(r)
    dcond = ("where at >= ?", (_iso(since),)) if since else ("", ())
    rej = {}
    for (text,) in con.execute(f"select rejections from decisions {dcond[0]}", dcond[1]).fetchall():
        for x in json.loads(text):
            key = x.split("（")[0].split(" ")[0][:40]
            rej[key] = rej.get(key, 0) + 1
    acts = {a: n for a, n in con.execute(f"select action, count(*) from decisions {dcond[0]} group by action", dcond[1]).fetchall()}
    wakes = {s: n for s, n in con.execute(
        f"select status, count(*) from wakes {'where at >= ?' if since else ''} group by status", dcond[1]).fetchall()}
    first = con.execute("select min(at) from wakes").fetchone()[0]
    return {"mode": "shadow", "first_wake": first, "wakes": wakes, "decisions": acts,
            "positions": {s: sum(r["status"] == s for r in rows) for s in ("pending", "open", "closed", "expired", "cancelled")},
            "closed": {**stats(closed), "median_r": round(float(np.median(rs)), 3) if len(rs) else None},
            "costs": {"slip_r": round(sum(c["slip"] for c in mine), 3), "fee_r": round(sum(c["fee"] for c in mine), 3),
                      "funding_r": round(sum(c["funding"] for c in mine), 3),
                      "funding_missing": sum(c["missing"] > 0 for c in mine)},
            "closed_before_v290": stats(legacy),
            "by_confidence": {k: stats(v) for k, v in sorted(by_conf.items())},
            "by_event": {k: stats(v) for k, v in sorted(by_event.items())},
            "rejections": dict(sorted(rej.items(), key=lambda kv: -kv[1])),
            "notes": ["纸面成交：即时限价单按参考价加满额滑点上限成交，限价单在之后的 1 小时 K 线穿过限价才成交（刚好碰到不算）；"
                      "止损按 K 线最不利处理（跳空按开盘价），再加满额滑点上限。没有盘口深度和部分成交，结果偏乐观的地方要另外考虑。",
                      "R 以初始止损距离为 1R，已扣 shadow.fee_bp 的双边费用、止损滑点和资金费。funding_missing 是还缺资金费数据的笔数，它们的 R 没有扣资金费。",
                      "closed_before_v290 是 v2.90 之前按旧口径结算的（止损无滑点、不计资金费、触及即成交），不合并统计。",
                      "这是关卡 1 的证据，不是上线判定；与规则策略的对照在 v2.82。"]}


# ------------------------------------------------------------------ 命令行
def _now() -> _dt.datetime:
    t = os.environ.get("S03_LIVE_NOW", "").strip()          # 测试用
    return _utc(t) if t else _dt.datetime.now(UTC)


def add_parser(sub, emit):
    p = sub.add_parser("live", help="第三阶段准备（v2.77–v2.78）：边界查询、事件扫描、影子记录（不下单）")
    p.add_argument("action", choices=["bounds", "scan", "record", "update", "positions", "report"])
    p.add_argument("--data-dir", default=os.environ.get("S03_LIVE_DATA_DIR", ""), help="freqtrade 期货数据目录（已下载的 K 线）")
    p.add_argument("--format", choices=["feather", "csv"], default=os.environ.get("S03_LIVE_FORMAT", "feather"))
    p.add_argument("--since", default="", help="report：只统计这个时间（含时区）之后")
    p.add_argument("--json", action="store_true")

    def command(a):
        now = _now()
        try:
            b = load_bounds(LIVE_DIR, OWNER_UID)
            level = read_level(LIVE_DIR, OWNER_UID)
            if a.action == "bounds":
                why = blocked_reason(b, level, now)
                return emit({"ok": True, "agent_level": level, "bounds": b, "blocked_reason": why, "mode": (b or {}).get("mode"),
                             "orders": "官方模拟盘（经临场代理，v2.79）" if (b or {}).get("mode") == "testnet" else "无：影子模式"}, True)
            if b is None:
                return emit({"ok": False, "error": "没有边界文件（第三步未启用）"}, True)
            with closing(connect(LIVE_DB)) as con:
                if a.action in ("scan", "record", "update") and not a.data_dir:
                    return emit({"ok": False, "error": "需要 --data-dir（或 S03_LIVE_DATA_DIR）"}, True)
                if a.action == "scan":
                    why = blocked_reason(b, level, now)
                    if why:
                        return emit({"ok": True, "due": False, "blocked_reason": why}, True)
                    return emit({"ok": True, **scan(b, a.data_dir, now, con, a.format)}, True)
                if a.action == "record":
                    payload = json.loads(sys.stdin.read() or "{}", object_pairs_hook=_unique)
                    return emit({"ok": True, **record(b, level, payload, con, now, a.data_dir, a.format)}, True)
                if a.action == "update":
                    return emit({"ok": True, **update(b, con, now, a.data_dir, a.format)}, True)
                if a.action == "positions":
                    return emit({"ok": True, "positions": positions(con)}, True)
                return emit({"ok": True, **report(con, _utc(a.since) if a.since else None)}, True)
        except (ValueError, OSError, sqlite3.Error, KeyError, TypeError) as e:
            msg = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {str(e)[:200]}"
            return emit({"ok": False, "error": msg}, True)

    p.set_defaults(fn=command)
