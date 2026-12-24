"""第三阶段模块 B（v2.81）：临场单的熔断与冷却。**本模块没有任何下单接口，只回答“能不能开仓”。**

- 设定文件 `/etc/s03/agent-live/risk.json`：你写、root 拥有、组和其他用户不可写。字段全部必填，代码不预设数值
  （deploy/agent-live/risk.example.json 里都是示例值）。文件不存在或 enabled = false 时一律拒绝开仓：没有风控就不下单。
- `allow_entry(pair, side, risk_scale, now)`：模块 A 下单前调用，返回全部拒绝原因，空列表 = 放行。不抛异常；
  账户数据缺失、过期、读不懂，或状态写不进去，都算拒绝原因。
- `allow_manage(pair, action, now)`：收紧止损、减仓、平仓（撤单）、维持都放行，熔断时也一样；只拒绝未知动作。

数据来源都由 s03trader 写入，agent 改不了：AgentLive 的 freqtrade 交易库（只读）和它的总开关状态文件（只读）。
v2.81.2：美股合约下单前再按 bounds.json 查一次休市（us_closed_entry）和财报（earnings_block_h）；财报文件不可用就拒绝美股开仓。
不读影子账本：它的目录归 agent 账号所有，不能作为风控依据。影子模式也不套用这里的规则。
三方风险份额、自动回退与锁定不在这一版，等第二阶段验收后再接。
"""
from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from s03ft import live as L

STATE_PATH = os.environ.get("S03_LIVE_RISK_STATE", "/var/lib/s03-live-risk/state.json")
# v2.81.1：默认就是模块 A 的独立实例（与 live_order.ROOT、live_preflight 要求的 db_url 相同）；读不到仍然拒绝
_ROOT = Path(os.environ.get("S03_LIVE_ROOT", "/var/lib/s03-ft-live"))
TRADES_DB = os.environ.get("S03_LIVE_TRADES_DB", str(_ROOT / "tradesv3.agent-live-testnet.sqlite"))
KILL_FILE = os.environ.get("S03_LIVE_KILL_FILE", str(_ROOT / "user_data/fw_kill.json"))
FIELDS = {"enabled", "daily_loss_pct", "loss_streak", "pair_loss_cooldown_h", "max_data_age_min"}
STREAK_FIELDS = {"count", "cooldown_h"}
SIDES = ("long", "short")
MAX_H = 8760                                                    # 冷却时长的格式上限（一年），防止多写几个零
CLOCK_SKEW = _dt.timedelta(seconds=5)
UTC = _dt.timezone.utc


# ------------------------------------------------------------------ 设定文件
def check_risk(r: dict) -> dict:
    """结构与取值校验。所有字段必填，没有默认值。出错 ValueError。"""
    if not isinstance(r, dict):
        raise ValueError("risk.json 须为 JSON 对象")
    if set(r) != FIELDS:
        raise ValueError(f"risk.json 字段不对：缺 {sorted(FIELDS - set(r))}，多 {sorted(set(r) - FIELDS)}")
    if not isinstance(r["enabled"], bool):
        raise ValueError("enabled 须为 true / false")
    if L._num(r["daily_loss_pct"], "daily_loss_pct", 0, 100, lo_open=True) == 100:
        raise ValueError("daily_loss_pct 须小于 100")
    s = r["loss_streak"]
    if not isinstance(s, dict) or set(s) != STREAK_FIELDS:
        raise ValueError(f"loss_streak 须含且只含 {sorted(STREAK_FIELDS)}")
    L._int(s["count"], "loss_streak.count", 1)
    L._num(s["cooldown_h"], "loss_streak.cooldown_h", 0, MAX_H, lo_open=True)
    L._num(r["pair_loss_cooldown_h"], "pair_loss_cooldown_h", 0, MAX_H)              # 0 = 不加这一项冷却
    L._num(r["max_data_age_min"], "max_data_age_min", 0, 1440, lo_open=True)
    return r


def load_risk(live_dir: str | Path | None = None, owner_uid: int | None = None) -> dict | None:
    """文件不存在 = None；格式或权限有问题 = ValueError。"""
    p = Path(live_dir if live_dir is not None else L.LIVE_DIR) / "risk.json"
    try:
        text = L._protected_text(p, L.OWNER_UID if owner_uid is None else owner_uid)
    except FileNotFoundError:
        return None
    return check_risk(json.loads(text, object_pairs_hook=L._unique))


# ------------------------------------------------------------------ 账户数据（只读）
def closed_trades(path: str | Path) -> list[dict]:
    """已平仓交易，按平仓时间排序：[{pair, at, profit}]。profit 是扣费后的金额（close_profit_abs）。"""
    if not str(path):
        raise ValueError("没有设置 S03_LIVE_TRADES_DB")
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as con:
        rows = con.execute("select pair, close_date, close_profit_abs from trades where is_open = 0").fetchall()
    out = []
    for pair, at, profit in rows:
        t = _dt.datetime.fromisoformat(str(at))                 # freqtrade 存的是不带时区的 UTC
        t = t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)
        out.append({"pair": pair, "at": t, "profit": L._num(profit, "close_profit_abs")})
    return sorted(out, key=lambda x: x["at"])


def daily_loss(path: str | Path, now: _dt.datetime, max_age_min: float) -> tuple[float | None, bool]:
    """(当日亏损 %, 总开关是否已触发)。权益含浮动盈亏，由 AgentLive 的总开关逐轮写入；出入金也会被算成盈亏。
    总开关触发后文件不再更新，所以不查时效；是今天触发的就仍算出亏损，好让当日熔断也记下来。"""
    if not str(path):
        raise ValueError("没有设置 S03_LIVE_KILL_FILE")
    st = json.loads(Path(path).read_text("utf-8"))
    if not isinstance(st, dict):
        raise ValueError("总开关状态文件不是对象")
    killed = bool(st.get("killed"))
    if killed and st.get("day") != _day(now):
        return None, True
    if not killed:
        at = L._utc(st["updated"])
        if now - at > _dt.timedelta(minutes=max_age_min) or at - now > CLOCK_SKEW:
            raise ValueError(f"权益数据不在 {max_age_min:g} 分钟以内")
        if st.get("day") != _day(now):
            raise ValueError("今天（UTC）的起始权益还没有写入")
    start = L._num(st["start_equity"], "start_equity", 0, lo_open=True)
    return (start - L._num(st["last_equity"], "last_equity")) / start * 100, killed


def _day(now: _dt.datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ 冷却（每次从交易库重算，不存状态）
def streak_until(trades: list[dict], count: int, cooldown_h: float) -> _dt.datetime | None:
    """最近一次连续亏损冷却的结束时间。连亏 count 笔触发；冷却期内平仓的亏损单从它平仓时起重新计时；冷却结束后重新计数。"""
    cool, until, n = _dt.timedelta(hours=cooldown_h), None, 0
    for t in trades:
        if until is not None and t["at"] < until:
            if t["profit"] < 0:
                until = t["at"] + cool
            continue
        n = n + 1 if t["profit"] < 0 else 0
        if n >= count:
            until, n = t["at"] + cool, 0
    return until


def pair_until(trades: list[dict], pair: str, cooldown_h: float) -> _dt.datetime | None:
    """这个合约最近一次亏损平仓后的冷却结束时间。"""
    last = [t["at"] for t in trades if t["pair"] == pair and t["profit"] < 0]
    return last[-1] + _dt.timedelta(hours=cooldown_h) if last else None


# ------------------------------------------------------------------ 熔断状态
def load_state(path: str | Path) -> dict:
    """文件不存在 = 还没有熔断记录；内容读不懂 = ValueError（拒绝开仓，不覆盖原文件）。"""
    try:
        st = json.loads(Path(path).read_text("utf-8"))
    except FileNotFoundError:
        return {}
    halt = st.get("halt") if isinstance(st, dict) else 0
    if halt is not None and not (isinstance(halt, dict) and isinstance(halt.get("day"), str)
                                 and isinstance(halt.get("loss_pct"), (int, float))):
        raise ValueError("熔断状态文件格式不对")
    return st


def _write_state(path: Path, st: dict) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(st, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _halt(loss: float | None, limit: float, now: _dt.datetime, persist: bool) -> dict | None:
    """当日熔断：触发后写进状态文件，当天权益回升也不解除，下一个 UTC 日自动失效。
    persist 时每次都写（即使没触发），这样目录不可写会在出事之前就暴露为拒绝。"""
    path = Path(STATE_PATH)

    def current() -> dict | None:
        old = load_state(path).get("halt")
        if old and old["day"] == _day(now):
            return old
        if loss is not None and loss >= limit:
            return {"day": _day(now), "loss_pct": round(loss, 4), "limit_pct": limit, "at": L._iso(now)}
        return None

    if not persist:
        return current()
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        halt = current()
        _write_state(path, {"halt": halt, "checked_at": L._iso(now)})
    return halt


# ------------------------------------------------------------------ 美股休市与财报（v2.81.2）
def us_rules(b: dict, pair: str, now: _dt.datetime) -> list[str]:
    """按下单这一刻的边界核对；加密货币返回空。决定在盘中作出、收盘后才下单的，也会在这里拦住。"""
    cls = L.asset_class(b, pair)
    if cls is None:
        return ["交易对不在 pair_pool"]
    if cls != "us_equity":
        return []
    rej = []
    if not b["us_closed_entry"] and not L._us_session(now)["is_open"]:
        rej.append("美股休市时不开仓（us_closed_entry = false）")
    h = b["earnings_block_h"]
    if h > 0:                                                    # 0 = 你没有设财报限制，不要求财报文件
        L._strategies()
        import fw_assets as A

        problem, _ = A.events_status(A.CLASS_DEFAULTS, now)       # 路径读 S03_EQUITY_EVENTS_FILE；时效用框架默认的 3 天
        if problem:
            rej.append(f"财报数据不可用，美股不开仓：{problem}")
        hit = L.earnings_for(pair, now, h, h)
        if hit:
            rej.append(f"财报前后 {h:g} 小时内不开仓（{hit[0]}）")
    return rej


# ------------------------------------------------------------------ 判断
def _why(e: Exception) -> str:
    return str(e) if type(e) is ValueError else f"{type(e).__name__}: {str(e)[:120]}"


def account_view(r: dict, now: _dt.datetime, persist: bool) -> dict:
    """与具体交易对无关的部分：当日亏损、熔断、连续亏损。errors 非空时不能开仓。"""
    out = {"loss_pct": None, "killed": False, "halt": None, "streak_until": None, "trades": [], "errors": []}
    try:
        out["loss_pct"], out["killed"] = daily_loss(KILL_FILE, now, r["max_data_age_min"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        out["errors"].append(f"读不到当日权益：{_why(e)}")
    try:
        out["halt"] = _halt(out["loss_pct"], r["daily_loss_pct"], now, persist)
    except (OSError, ValueError, TypeError) as e:
        out["errors"].append(f"熔断状态不可用：{_why(e)}")
        if out["loss_pct"] is not None and out["loss_pct"] >= r["daily_loss_pct"]:
            out["errors"].append(f"当日亏损 {out['loss_pct']:.2f}% 已达 daily_loss_pct {r['daily_loss_pct']:g}%")
    try:
        out["trades"] = closed_trades(TRADES_DB)
        out["streak_until"] = streak_until(out["trades"], r["loss_streak"]["count"], r["loss_streak"]["cooldown_h"])
    except (OSError, sqlite3.Error, ValueError, TypeError) as e:
        out["errors"].append(f"读不到已平仓交易：{_why(e)}")
    return out


def _entry(pair, side, risk_scale, now, persist: bool) -> list[str]:
    rej = []
    if not isinstance(pair, str) or not L.PAIR_RE.fullmatch(pair):
        rej.append("pair 格式不对")
    if side not in SIDES:
        rej.append(f"side 只能是 {SIDES}")
    try:
        L._num(risk_scale, "risk_scale", 0, 1, lo_open=True)
    except ValueError as e:
        rej.append(str(e))
    if not isinstance(now, _dt.datetime) or now.tzinfo is None:
        return [*rej, "now 须为含时区的时间"]
    try:
        r = load_risk()
    except (OSError, ValueError) as e:
        return [*rej, f"risk.json 无效：{_why(e)}"]
    if r is None:
        return [*rej, "没有 risk.json（风控未设定，不开仓）"]
    if not r["enabled"]:
        return [*rej, "risk.json enabled = false（风控未启用，不开仓）"]
    try:
        b = L.load_bounds(L.LIVE_DIR, L.OWNER_UID)
        rej += us_rules(b, pair, now) if b is not None else ["没有边界文件"]
    except (OSError, ValueError) as e:
        rej.append(f"边界文件无效：{_why(e)}")
    v = account_view(r, now, persist)
    rej += v["errors"]
    if v["killed"]:
        rej.append("AgentLive 总开关已触发")
    if v["halt"]:
        rej.append(f"当日亏损熔断：亏损曾达 {v['halt']['loss_pct']:.2f}%，下一个 UTC 日解除")
    if v["streak_until"] and now < v["streak_until"]:
        rej.append(f"连续亏损冷却中，到 {L._iso(v['streak_until'])}")
    until = pair_until(v["trades"], pair, r["pair_loss_cooldown_h"])
    if until and now < until:
        rej.append(f"这个合约亏损后冷却中，到 {L._iso(until)}")
    return rej


def allow_entry(pair: str, side: str, risk_scale: float, now: _dt.datetime) -> list[str]:
    """能不能开仓：返回全部拒绝原因，空列表 = 放行。会更新熔断状态，须由 s03trader 调用。不抛异常。"""
    try:
        return _entry(pair, side, risk_scale, now, True)
    except Exception as e:                                       # noqa: BLE001  风控自身出错也不能放行
        return [f"风控检查出错：{type(e).__name__}"]


def allow_manage(pair: str, action: str, now: _dt.datetime) -> list[str]:
    """能不能管理持仓：减少风险的动作永远放行（熔断、数据过期、risk.json 无效时也一样），只拒绝未知动作。
    止损只能更紧、只能动自己开的仓，由模块 A 和 live.check_manage 核对。"""
    return [] if action in L.MANAGE else [f"action 只能是 {L.MANAGE}"]


# ------------------------------------------------------------------ 命令行（只读，不更新熔断状态）
def status(now: _dt.datetime) -> dict:
    r = load_risk()
    if r is None:
        return {"risk": None, "entry_blocked": ["没有 risk.json（风控未设定，不开仓）"]}
    v = account_view(r, now, False)
    trades = v.pop("trades")
    v["streak_until"] = L._iso(v["streak_until"]) if v["streak_until"] else None
    cooling = {}
    for p in sorted({t["pair"] for t in trades}):
        until = pair_until(trades, p, r["pair_loss_cooldown_h"])
        if until and now < until:
            cooling[p] = L._iso(until)
    return {"risk": r, "account": v, "closed_trades": len(trades), "pair_cooldowns": cooling}


def add_parser(sub, emit):
    p = sub.add_parser("live-risk", help="第三阶段模块 B（v2.81）：临场单的熔断与冷却，只读查询（不下单）")
    p.add_argument("action", choices=["status", "check"])
    p.add_argument("--pair", default="", help="check：交易对，例如 BTC/USDT:USDT")
    p.add_argument("--side", choices=SIDES, default="long")
    p.add_argument("--risk-scale", type=float, default=1.0)
    p.add_argument("--json", action="store_true")

    def command(a):
        now = L._now()
        try:
            if a.action == "status":
                return emit({"ok": True, **status(now)}, True)
            rej = _entry(a.pair, a.side, a.risk_scale, now, False)
            return emit({"ok": True, "allowed": not rej, "rejections": rej}, True)
        except (ValueError, OSError) as e:
            return emit({"ok": False, "error": _why(e)}, True)

    p.set_defaults(fn=command)
