"""v2.97：临场单的自动回退与锁定（用户决定 2026-12-24，按推荐）。**只会停止开新仓，没有任何下单、平仓或解锁接口。**

- 设定文件 `/etc/s03/agent-live/guard.json`：你写、root 拥有。字段全部必填，代码不预设数值（示例见 deploy/agent-live/guard.example.json）。
  文件不存在或 enabled = false：不检查，行为和以前一样。文件无效：拒绝开新仓。
- 检查由临场代理执行（`s03ft live-order guard`，s03-live-guard.timer 定时调用），只会收回权限，重复调用无害。
  立即锁定：AgentLive 账户在 window_days 天内的回撤超过 max_dd_pct；持仓缺少交易所止损。
  连续两次检查都在才锁定：执行库其他异常、执行库与 freqtrade 对不上（第一次只拦开新仓，避免把正在处理的单当成异常）。
- 锁定 = 写标记文件，之后 AgentLive 不再开新仓、撤掉没成交的入场单；已有持仓不平，收紧止损、减仓、平仓照常。只由你删除标记文件解锁。
- 启用后，检查太久没跑、上次检查没通过或读不到结果，也不开新仓。
默认策略和交易计划不受影响，它们的回退在 monitor/agent_policy.py。
"""
from __future__ import annotations

import datetime as _dt
import fcntl
import json
import os
from pathlib import Path

from s03ft import live as L

_DIR = Path(os.environ.get("S03_LIVE_RISK_DIR", "/var/lib/s03-live-risk"))      # 目录归 s03trader，agent 只读
STATE_PATH = _DIR / "guard-state.json"
LOCK_PATH = _DIR / "guard-lock.json"
FIELDS = {"enabled", "window_days", "max_dd_pct", "max_data_age_min", "max_check_age_min"}
CLOCK_SKEW = _dt.timedelta(seconds=5)
KIND_TEXT = {"stop_missing": "缺少交易所止损", "verify_cancel": "撤单待核对", "unverified": "已占用但没有订单证据",
             "cancel_pending": "撤单中挂单还在", "manage_pending": "管理请求没人执行", "follow_pending": "跟随平仓没人执行",
             "trade_without_order": "有持仓但执行库没有对应的单", "order_without_trade": "执行库有单但没有持仓"}


# ------------------------------------------------------------------ 设定文件
def check_settings(g: dict) -> dict:
    if not isinstance(g, dict) or set(g) != FIELDS:
        raise ValueError(f"guard.json 须含且只含 {sorted(FIELDS)}")
    if not isinstance(g["enabled"], bool):
        raise ValueError("enabled 须为 true / false")
    L._num(g["window_days"], "window_days", 0, 365, lo_open=True)
    if L._num(g["max_dd_pct"], "max_dd_pct", 0, 100, lo_open=True) == 100:
        raise ValueError("max_dd_pct 须小于 100")
    for k in ("max_data_age_min", "max_check_age_min"):
        L._num(g[k], k, 0, 1440, lo_open=True)
    return g


def load_settings() -> dict | None:
    """文件不存在 = None；格式或权限有问题 = ValueError。"""
    try:
        text = L._protected_text(Path(L.LIVE_DIR) / "guard.json", L.OWNER_UID)
    except FileNotFoundError:
        return None
    return check_settings(json.loads(text, object_pairs_hook=L._unique))


def _why(e: Exception) -> str:
    return str(e)[:200] if type(e) is ValueError else type(e).__name__


# ------------------------------------------------------------------ 开新仓前调用（只读）
def locked() -> bool:
    """标记文件存在就是锁定，内容读不懂也算。"""
    return os.path.lexists(LOCK_PATH)


def entry_problems(now: _dt.datetime) -> list[str]:
    """不能开新仓的原因，空列表 = 放行。不抛异常。"""
    try:
        if locked():
            return ["临场单已自动锁定，核对原因后由用户解锁"]
        g = load_settings()
        if g is None or not g["enabled"]:
            return []
        last = _read_state().get("last") or {}
        if not last:
            return ["自动回退检查还没有运行（s03-live-guard.timer）"]
        age = now - L._utc(last["at"])
        if age > _dt.timedelta(minutes=g["max_check_age_min"]) or age < -CLOCK_SKEW:
            return [f"自动回退检查超过 {g['max_check_age_min']:g} 分钟没有运行（s03-live-guard.timer）"]
        return [f"自动回退检查没通过：{x}" for x in last["problems"]]
    except Exception as e:                                       # noqa: BLE001  读不懂不能放行
        return [f"自动回退设定或状态不可用：{_why(e)}"]


# ------------------------------------------------------------------ 状态
def _read_state() -> dict:
    try:
        st = json.loads(STATE_PATH.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(st, dict):
        raise ValueError("自动回退状态文件不是对象")
    return st


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _equity(path, now: _dt.datetime, max_age_min: float) -> float:
    """AgentLive 总开关逐轮写入的权益（含浮动盈亏）。总开关触发后文件不再更新，但触发时的权益仍有效。"""
    st = json.loads(Path(path).read_text("utf-8"))
    if not st.get("killed"):
        age = now - L._utc(st["updated"])
        if age > _dt.timedelta(minutes=max_age_min) or age < -CLOCK_SKEW:
            raise ValueError(f"权益数据不在 {max_age_min:g} 分钟以内")
    return L._num(st["last_equity"], "last_equity", 0, lo_open=True)


def _drawdown(st: dict, equity: float, now: _dt.datetime, window_days: float) -> float:
    """记一次权益，返回窗口内相对最高点的回撤（%）。存款和取款也会被当成盈亏。
    v2.101：只保留比现在高的旧样本（窗口最高点只可能是它们或现在），结果和全部保留时相同；
    以前按条数截断，5 分钟一次时只够约 69 天，window_days 设得更长时最高点会丢。"""
    since = now - _dt.timedelta(days=window_days)
    keep = [x for x in st.get("equity", []) if L._utc(x[0]) >= since and x[1] > equity]
    keep.append([L._iso(now), equity])
    st["equity"] = keep
    peak = max(v for _, v in keep)
    return (peak - equity) / peak * 100


# ------------------------------------------------------------------ 检查（只由临场代理调用）
def check(now: _dt.datetime, kill_file, anomalies) -> dict:
    """做一次检查。anomalies()：返回当前异常 [{kind, pair, id?}]，读不到时抛异常。
    返回 {skipped} 或 {locked, new, reasons, problems, drawdown_pct}。"""
    g = load_settings()
    if g is None or not g["enabled"]:
        return {"skipped": "没有 guard.json" if g is None else "guard.json enabled = false", "locked": locked()}
    with open(STATE_PATH.with_suffix(".flock"), "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        st = _read_state()
        if locked():
            if not st.get("locked"):
                _write(STATE_PATH, {**st, "locked": True})
            return {"skipped": "已锁定", "locked": True}
        if st.get("locked"):                                     # 你已解锁：回撤和异常从现在重新算，否则会马上再锁上
            st = {}
        reasons, problems, dd, found = [], [], None, []
        try:
            dd = round(_drawdown(st, _equity(kill_file, now, g["max_data_age_min"]), now, g["window_days"]), 4)
            if dd > g["max_dd_pct"]:
                reasons.append(f"临场单账户 {g['window_days']:g} 天内回撤 {dd:.2f}% 超过 {g['max_dd_pct']:g}%")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            problems.append(f"读不到临场单账户权益：{_why(e)}")
        try:
            found = [{k: a.get(k) for k in ("kind", "pair", "id")} for a in anomalies()]
        except Exception as e:                                   # noqa: BLE001
            problems.append(f"读不到执行库或 freqtrade，无法对账：{type(e).__name__}")
            found = None
        before = st.get("anomalies", [])
        for a in found or []:
            text = f"{a['pair']} {KIND_TEXT.get(a['kind'], a['kind'])}"
            if a["kind"] == "stop_missing" or a in before:
                reasons.append(text)
            else:
                problems.append(text)
        if found is not None:                                    # 这次没读到就保留上次的，不当作已恢复
            st["anomalies"] = found
        if reasons:                                              # 先写锁定标记，后写状态：中途出错也是锁定
            _write(LOCK_PATH, {"at": L._iso(now), "reasons": reasons, "unlock": f"由你核对后用 root 删除 {LOCK_PATH}"})
            st["locked"] = True
        st["last"] = {"at": L._iso(now), "drawdown_pct": dd, "reasons": reasons, "problems": problems}
        _write(STATE_PATH, st)
    return {"locked": bool(reasons), "new": bool(reasons), "reasons": reasons, "problems": problems, "drawdown_pct": dd}


def status(now: _dt.datetime) -> dict:
    """只读摘要，给 live-order status 和监控用。"""
    out = {"locked": None, "entry_blocked": entry_problems(now)}
    if locked():
        try:
            d = json.loads(LOCK_PATH.read_text("utf-8"))
            out["locked"] = {"at": str(d["at"]), "reasons": [str(x) for x in d["reasons"]]}
        except (OSError, ValueError, KeyError, TypeError):
            out["locked"] = {"at": None, "reasons": ["锁定标记读不懂"]}
    try:
        out["last"] = _read_state().get("last")
    except (OSError, ValueError):
        out["last"] = None
    return out
