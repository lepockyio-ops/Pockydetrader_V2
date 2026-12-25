"""运行期记录与总开关（v2.21）。只依赖标准库，框架调用。

1. 版本与参数快照（外部建议 #7 轻量版）：启动时算出代码文件哈希、最终生效参数及其哈希，写日志；每笔交易成交时写进
   custom data（fw_version），实盘与研究用的是否同一套代码和参数可以直接比对。
2. 计划快照（外部建议 #2 轻量版）：成交时把 enter_tag 解析出的完整计划 + 实际下单方式 + 生效的风险参数写进 custom data
   （fw_plan）。enter_tag 协议不变（信号到订单之间 freqtrade 只携带这一个字段）。
3. 执行质量（外部建议 #6 轻量版）：入场与离场成交时记录信号价、下单价、成交价、止损价与滑点（custom data exec_entry /
   exec_exit；设置了 S03_EXEC_LOG 时再追加一行 JSON）。只记录，不改变研究的压力假设。
4. 总开关（审计 M3，可选，默认关闭）：配置 fw_kill_switch。当日权益回撤超过阈值时，对所有持仓发 fw_kill 市价离场、
   拒绝一切新开仓；状态写进文件，重启后仍然生效，只能由你删除文件或把 killed 改成 false 来解除。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

CODE_FILES = ("framework_base.py", "fw_assets.py", "fw_entry.py", "fw_sessions.py", "fw_venue.py", "fw_ops.py", "fw_news.py",
              "fw_regime.py", "fw_selection.py", "fw_router.py")
SECRET_KEYS = {"key", "secret", "password", "uid", "apikey", "api_key", "walletaddress", "wallet_address", "privatekey",
               "private_key", "jwt_secret_key", "token", "username", "ws_token", "account_id", "accountid"}
CONFIG_KEYS = ("dry_run", "trading_mode", "margin_mode", "max_open_trades", "stake_currency", "stake_amount",
               "tradable_balance_ratio", "initial_state", "unfilledtimeout", "entry_pricing", "exit_pricing", "order_types",
               "order_time_in_force", "custom_price_max_distance_ratio", "fw_trade_direction", "fw_pair_directions",
               "fw_asset_classes", "fw_entry", "fw_kill_switch", "fw_news", "fw_limits", "fw_risk_scaling", "fw_sim_only", "fw_testnet_only", "fw_tradfi_markers",
               "pairlists", "timeframe", "fw_regime", "fw_selection", "fw_router")
RISK_KEYS = ("risk_per_trade", "max_open_risk", "stop_min_pct", "stop_max_pct", "stop_min_mode", "liq_to_stop_multiple",
             "max_position_leverage", "round_trip_cost", "funding_est", "better_fill_policy", "max_hold_days", "max_positions")


def _sha(path: str) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def scrub(obj):
    """去掉凭据类字段（键名不区分大小写）。"""
    if isinstance(obj, dict):
        return {k: scrub(v) for k, v in obj.items() if str(k).lower() not in SECRET_KEYS}
    if isinstance(obj, list):
        return [scrub(v) for v in obj]
    return obj


def canonical_hash(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def version_snapshot(strategy_file, fw: dict, config: dict) -> dict:
    """{code: {文件: sha256}, params: 生效参数, params_hash, code_hash}。strategy_file：一个文件或文件列表（v2.40：策略路由含子策略）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    code = {f: _sha(os.path.join(here, f)) for f in CODE_FILES}
    for sf in ([strategy_file] if isinstance(strategy_file, str) else (strategy_file or [])):
        if sf:
            code["strategy:" + os.path.basename(sf)] = _sha(sf)
    cfg = config or {}
    params = {"fw": fw, "config": scrub({k: cfg.get(k) for k in CONFIG_KEYS if k in cfg}),
              "exchange": scrub({k: v for k, v in (cfg.get("exchange") or {}).items()
                                 if k not in ("pair_whitelist", "pair_blacklist")}),
              "pair_whitelist_hash": canonical_hash((cfg.get("exchange") or {}).get("pair_whitelist") or [])}
    return {"code": code, "code_hash": canonical_hash(code), "params": params, "params_hash": canonical_hash(params)}


def short(snap: dict) -> dict:
    """写进每笔交易的精简版本：代码与参数的哈希（12 位）。"""
    return {"code_hash": snap["code_hash"][:12], "params_hash": snap["params_hash"][:12],
            "files": {k: (v or "")[:12] for k, v in snap["code"].items()}}


def plan_snapshot(plan: dict | None, mode: str, fw_pair: dict, params_hash: str) -> dict:
    return {"plan": plan, "entry_mode": mode, "risk": {k: fw_pair.get(k) for k in RISK_KEYS}, "params_hash": params_hash[:12]}


# ------------------------------------------------------------------ 执行质量
def adverse_pct(side_short: bool, ref: float | None, fill: float | None, closing: bool) -> float | None:
    """成交相对参考价的不利程度（百分比，正 = 更差）。入场：多单买贵为正；离场：多单卖便宜为正。空单相反。"""
    if not ref or not fill:
        return None
    buy = (not side_short) != closing           # 多单入场 / 空单离场 是买
    return round(((fill - ref) / ref if buy else (ref - fill) / ref) * 100, 5)


def exec_record(kind: str, trade, order, extra: dict) -> dict:
    g = lambda o, k: getattr(o, k, None)
    short_ = bool(g(trade, "is_short"))
    fill = g(order, "safe_price") or g(order, "average") or g(order, "price")
    req = g(order, "ft_price") or g(order, "price")
    rec = {"kind": kind, "pair": g(trade, "pair"), "trade_id": g(trade, "id"), "is_short": short_,
           "order_side": g(order, "ft_order_side"), "order_type": g(order, "order_type"),
           "order_price": req, "stop_price": g(order, "stop_price"), "fill": fill, "filled": g(order, "filled"),
           "order_date": str(g(order, "order_date_utc") or g(order, "order_date") or ""),
           "fill_date": str(g(order, "order_filled_utc") or g(order, "order_filled_date") or ""),
           "slip_vs_order_pct": adverse_pct(short_, req, fill, kind == "exit"), **extra}
    return rec


def append_jsonl(path: str, rec: dict) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


# ------------------------------------------------------------------ 总开关
KILL_DEFAULTS = {"enabled": False, "daily_dd_pct": 3.0, "state_file": "fw_kill.json",
                 "check_interval_s": 15, "write_interval_s": 60}   # v2.51：检查与写状态文件的间隔（秒，示例值）


def kill_settings(config: dict) -> dict:
    raw = (config or {}).get("fw_kill_switch") or {}
    if not isinstance(raw, dict):
        raise ValueError("fw_kill_switch 必须是对象")
    unknown = set(raw) - set(KILL_DEFAULTS)
    if unknown:
        raise ValueError(f"fw_kill_switch 含未知字段：{sorted(unknown)}")
    c = {**KILL_DEFAULTS, **raw}
    if c["enabled"] and not (0 < float(c["daily_dd_pct"]) < 100):
        raise ValueError("fw_kill_switch.daily_dd_pct 必须在 0 到 100 之间")
    for k, hi in (("check_interval_s", 300), ("write_interval_s", 3600)):
        try:
            v = float(c[k])
        except (TypeError, ValueError):
            raise ValueError(f"fw_kill_switch.{k} 必须是数字（秒）") from None
        if not 0 <= v <= hi:
            raise ValueError(f"fw_kill_switch.{k} 必须在 0 到 {hi} 秒之间")
        c[k] = v
    return c


def kill_state_path(config: dict, settings: dict) -> Path:
    p = Path(settings["state_file"])
    if not p.is_absolute():
        p = Path((config or {}).get("user_data_dir") or "user_data") / p
    return p


def load_kill_state(path: Path) -> dict:
    """文件不存在 = {}（从没触发过）。存在但读不懂 = {"unreadable": True}（v2.102）：不知道是否触发过，不能当成没触发。"""
    try:
        st = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        st = None
    return st if isinstance(st, dict) else {"unreadable": True, "reason": "状态文件读不懂"}


def kill_blocks_entry(state: dict) -> bool:
    """触发过，或读不懂状态文件：不开新仓。只有真的触发才平掉持仓。"""
    return bool(state.get("killed") or state.get("unreadable"))


def update_kill_state(state: dict, equity: float, now: datetime, dd_limit_pct: float) -> tuple[dict, bool]:
    """按 UTC 日记录当日起始权益；回撤超过阈值时 killed = True（一旦触发不会自动解除）。返回 (新状态, 是否本次刚触发)。"""
    day = now.astimezone(timezone.utc).strftime("%Y-%m-%d")
    st = dict(state or {})
    if st.get("killed"):
        return st, False
    if st.get("day") != day or not st.get("start_equity"):
        st.update(day=day, start_equity=float(equity))
    start = float(st["start_equity"])
    dd = (start - equity) / start * 100 if start > 0 else 0.0
    st["last_equity"], st["last_dd_pct"], st["updated"] = float(equity), round(dd, 4), now.isoformat()
    if dd >= float(dd_limit_pct):
        st.update(killed=True, killed_at=now.isoformat(),
                  reason=f"当日权益回撤 {dd:.2f}% ≥ {float(dd_limit_pct):g}%（起始 {start:.2f}，现在 {equity:.2f}）")
        return st, True
    return st, False


# ------------------------------------------------------------------ 弹性风险（v2.24）
SCALE_DEFAULTS = {"enabled": False, "max_dd_pct": None, "tiers": [[0.33, 0.75], [0.5, 0.5], [0.67, 0.25]], "lookback_days": None}


def scale_settings(*layers) -> dict:
    """弹性风险设置：按顺序合并（框架默认 < 策略 risk_scaling < 配置 fw_risk_scaling），并校验。
    tiers：[[回撤占 max_dd_pct 的比例, 单笔风险与总在险风险的缩放系数], ...]，比例递增、系数不增（示例值）。"""
    c = dict(SCALE_DEFAULTS)
    for raw in layers:
        if raw is None:
            continue
        if not isinstance(raw, dict):
            raise ValueError("fw_risk_scaling 必须是对象")
        unknown = set(raw) - set(SCALE_DEFAULTS) - {"_说明"}
        if unknown:
            raise ValueError(f"fw_risk_scaling 含未知字段：{sorted(unknown)}")
        c.update({k: v for k, v in raw.items() if k != "_说明"})
    if not isinstance(c["enabled"], bool):
        raise ValueError("fw_risk_scaling.enabled 必须是 true 或 false")
    if c["enabled"]:
        m = c["max_dd_pct"]
        if isinstance(m, bool) or not isinstance(m, (int, float)) or not (0 < float(m) < 100):
            raise ValueError("fw_risk_scaling.max_dd_pct 必须在 0 到 100 之间（你可接受的最大回撤，权益 %）")
        tiers = c["tiers"]
        if not isinstance(tiers, list) or not tiers:
            raise ValueError("fw_risk_scaling.tiers 必须是非空列表")
        last_frac, last_fac = 0.0, 1.0
        for t in tiers:
            if not (isinstance(t, (list, tuple)) and len(t) == 2):
                raise ValueError("fw_risk_scaling.tiers 每一档是 [回撤比例, 缩放系数]")
            frac, fac = float(t[0]), float(t[1])
            if not (frac > last_frac and 0 < fac <= last_fac):
                raise ValueError("fw_risk_scaling.tiers：回撤比例必须递增、缩放系数在 (0, 1] 且不增")
            last_frac, last_fac = frac, fac
        lb = c["lookback_days"]
        if lb is not None and (isinstance(lb, bool) or not isinstance(lb, (int, float)) or float(lb) <= 0):
            raise ValueError("fw_risk_scaling.lookback_days 必须为正数或 null（全部历史）")
    return c


def realized_drawdown_pct(closed: list[tuple], equity_now: float) -> float:
    """已平仓盈亏曲线上，当前权益距最高点的回撤（%）。closed：[(平仓时间, 盈亏), ...]。
    起点权益 = 当前权益 − 已平仓盈亏合计（只看已实现盈亏，不含持仓浮盈浮亏）。"""
    if equity_now <= 0:
        return 0.0
    pnl = [float(p or 0) for _, p in sorted(closed, key=lambda x: x[0])]
    base = equity_now - sum(pnl)
    peak = eq = base
    for p in pnl:
        eq += p
        peak = max(peak, eq)
    return max(0.0, (peak - equity_now) / peak * 100) if peak > 0 else 0.0


def scale_factor(dd_pct: float, settings: dict) -> float:
    if not settings.get("enabled"):
        return 1.0
    f = 1.0
    for frac, fac in settings["tiers"]:
        if dd_pct >= float(frac) * float(settings["max_dd_pct"]) - 1e-12:
            f = float(fac)
    return f


def pnl_stats(pnls) -> tuple[float, float]:
    """按平仓时间排好的已实现盈亏 → (合计, 最高累计值 ≥ 0)。弹性风险的增量计算用（v2.29，审查低 2）。"""
    total = peak = 0.0
    for p in pnls:
        total += float(p or 0)
        peak = max(peak, total)
    return total, peak


def drawdown_from_stats(total: float, peak: float, equity_now: float) -> float:
    """与 realized_drawdown_pct 相同的结果：起点 = 当前权益 − 合计，最高点 = 起点 + 最高累计值。"""
    top = equity_now - total + peak
    return max(0.0, (peak - total) / top * 100) if top > 0 and equity_now > 0 else 0.0
