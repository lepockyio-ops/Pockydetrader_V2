"""agent 代你交易·第一阶段（v2.54，限 dry-run）：agent 只能在你写好的方案之间切换。

  方案清单（你维护）：/etc/s03/agent-presets.json（S03_AGENT_PRESETS），root 拥有、交易用户只读
  叠加配置（本模块写）：/var/lib/s03-ft/agent-overlay.json（S03_AGENT_OVERLAY），freqtrade 启动时最后一个 -c
  切换记录：/var/lib/s03-ft/agent-policy-state.json（S03_AGENT_POLICY_STATE）
  你的“别动”标记：/etc/s03/agent-hold（S03_AGENT_HOLD）：存在时 agent 不能切换方案，也不能恢复暂停

这里只有纯逻辑（读写文件、判断能不能做），由白名单代理（monitor/gate.py）调用；agent 通过 `s03ft gate preset|resume|policy` 使用。
用户确认的 5 条（2026-12-18，都是示例值，写在方案清单的 limits 里可改）：
  1 只在模拟环境允许使用清单中未验证的方案，记录里标注“未经验证”（verified: false）；
  2 agent 只能调低风险：单笔与总在险风险 × risk_scale，范围 [risk_scale_min（0.25）, 1]；
  3 两次切换至少隔 min_interval_h（24）小时（告警触发的切换也算）；
  4 换策略（strategy / fw_router）只在没有持仓和挂单时允许；gate、方向、槽位、风险系数随时可切（只影响新开仓）；
  5 恢复暂停：只恢复监控“关键告警自动暂停”的那一次，原因消失 ≥ resume_clear_min（30）分钟；
    总开关触发、你手动暂停（含重启后的 initial_state 暂停）、有“别动”标记时一律不恢复。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import math
import sys
import threading
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "user_data" / "strategies"))
import fw_venue as V  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agent_bounds as AB  # noqa: E402

LEVEL_PATH = os.environ.get("S03_AGENT_LEVEL", "/etc/s03/agent-level")
PRESETS_PATH = os.environ.get("S03_AGENT_PRESETS", "/etc/s03/agent-presets.json")
OVERLAY_PATH = os.environ.get("S03_AGENT_OVERLAY", "/var/lib/s03-ft/agent-overlay.json")
STATE_PATH = os.environ.get("S03_AGENT_POLICY_STATE", "/var/lib/s03-ft/agent-policy-state.json")
HOLD_PATH = os.environ.get("S03_AGENT_HOLD", "/etc/s03/agent-hold")

# 方案里允许出现的配置项（第一阶段）。风险上限、总开关、dry_run、交易对、选币阈值以外的交易配置一律不允许。
PRESET_KEYS = ("strategy", "fw_trade_direction", "fw_regime", "fw_router", "fw_selection")
STRATEGY_KEYS = ("strategy", "fw_router")          # 换策略：只在没有持仓和挂单时
LIMIT_DEFAULTS = {"min_interval_h": 24.0, "risk_scale_min": 0.25, "resume_clear_min": 30.0}   # 示例值（用户确认 2026-12-18）
RESUME_RULES = ("stop_missing", "entry_partial_stuck")


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _ts(s) -> _dt.datetime | None:
    if s is None:
        return None
    try:
        if isinstance(s, (int, float)):
            return _dt.datetime.fromtimestamp(float(s), _dt.timezone.utc)
        t = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=_dt.timezone.utc)
    except (ValueError, OSError, OverflowError):
        return None


def read_level(path: str | Path) -> int:
    """0 观察、1 第一步（切换方案）、2 第二步（全权运营，v2.66，包含第一步）。缺失、不可读、未知的档位均退回观察。"""
    try:
        return {"1": 1, "2": 2}.get(Path(path).read_text("utf-8").strip(), 0)
    except (OSError, UnicodeError):
        return 0


def load_presets(path: str | Path = PRESETS_PATH) -> dict:
    """读取并校验方案清单。返回 {"enabled", "limits", "presets": {名: {"overlay", "verified", "note"}}}。
    文件不存在 = 功能关闭（enabled False）；内容无效 ValueError（不让 agent 按半份清单切换）。"""
    p = Path(path)
    if not p.exists():
        return {"enabled": False, "limits": dict(LIMIT_DEFAULTS), "presets": {}}
    raw = json.loads(p.read_text("utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("方案清单必须是 JSON 对象")
    unknown = set(raw) - {"enabled", "allow_resume", "testnet_target", "limits", "presets", "_说明"}
    if unknown:
        raise ValueError(f"方案清单含未知字段：{sorted(unknown)}")
    target = raw.get("testnet_target")
    if target is not None and not V.valid_target(target):
        raise ValueError("testnet_target 必须为 null 或包含受支持的 exchange 和 bot_name")
    for key in ("enabled", "allow_resume"):
        if type(raw.get(key, False)) is not bool:
            raise ValueError(f"{key} 必须为布尔值")
    if not isinstance(raw.get("limits", {}), dict) or not isinstance(raw.get("presets", {}), dict):
        raise ValueError("limits 和 presets 必须为对象")
    lim = {**LIMIT_DEFAULTS, **raw.get("limits", {})}
    if set(lim) - set(LIMIT_DEFAULTS):
        raise ValueError(f"limits 只能含 {list(LIMIT_DEFAULTS)}")
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in lim.values()):
        raise ValueError("limits 必须为有限数字")
    lim = {k: float(v) for k, v in lim.items()}
    if not 0 < lim["risk_scale_min"] <= 1:
        raise ValueError("limits.risk_scale_min 必须在 (0, 1] 之间（agent 只能调低风险）")
    if lim["min_interval_h"] < 0 or lim["resume_clear_min"] < 0:
        raise ValueError("limits 的间隔不能为负")
    presets = {}
    for name, pr in (raw.get("presets") or {}).items():
        if not isinstance(name, str) or not name or len(name) > 40 or not all(c.isalnum() or c in "-_" for c in name):
            raise ValueError(f"方案名 {name!r} 只能用字母、数字、- 和 _（≤ 40 字）")
        if not isinstance(pr, dict) or set(pr) - {"overlay", "verified", "note"}:
            raise ValueError(f"方案 {name} 只能含 overlay / verified / note")
        if type(pr.get("verified", False)) is not bool:
            raise ValueError("verified 必须为布尔值")
        ov = pr.get("overlay", {})
        if not isinstance(ov, dict):
            raise ValueError(f"方案 {name}：overlay 必须是对象")
        bad = set(ov) - set(PRESET_KEYS)
        if bad:
            raise ValueError(f"方案 {name}：不允许的配置项 {sorted(bad)}（第一阶段只允许 {list(PRESET_KEYS)}）")
        if "strategy" in ov and not isinstance(ov["strategy"], str):
            raise ValueError(f"方案 {name}：strategy 必须是策略类名")
        presets[name] = {"overlay": ov, "verified": bool(pr.get("verified", False)), "note": str(pr.get("note", ""))[:300]}
    return {"enabled": raw.get("enabled", False), "allow_resume": raw.get("allow_resume", False),
            "testnet_target": target, "limits": lim, "presets": presets}


def load_state(path: str | Path = STATE_PATH) -> dict:
    try:
        obj = json.loads(Path(path).read_text("utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(obj, dict):
        raise ValueError("状态文件必须为对象")
    return obj


def write_json(path: str | Path, obj: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, p)


def _changes_strategy(cur_overlay: dict, new_overlay: dict) -> bool:
    return any(cur_overlay.get(k) != new_overlay.get(k) for k in STRATEGY_KEYS)


def plan_apply(cfg: dict, name: str, risk_scale: float, state: dict, cur_overlay: dict, n_open: int,
               hold: bool, now: _dt.datetime | None = None, others: float | None = None) -> tuple[bool, str, dict | None]:
    """能不能切到方案 name（风险系数 risk_scale）。返回 (可以, 原因, 新的叠加配置)。
    n_open：持仓加挂着的入场单数（换策略时必须为 0）。
    others：交易计划和临场单已占的风险份额（v2.102）；None = 没有分配过，不检查合计。"""
    now = now or _now()
    if not cfg["enabled"]:
        return False, "方案切换没有启用（方案清单不存在或 enabled 为 false）", None
    if hold:
        return False, "你设了“别动”标记（agent-hold），agent 不能切换方案", None
    pr = cfg["presets"].get(name)
    if pr is None:
        return False, f"清单里没有方案 {name}（可用：{sorted(cfg['presets'])}）", None
    lim = cfg["limits"]
    try:
        rs = float(risk_scale)
    except (TypeError, ValueError):
        return False, "风险系数必须是数字", None
    if isinstance(risk_scale, bool) or not lim["risk_scale_min"] <= rs <= 1.0:
        return False, f"风险系数 {rs:g} 超出范围 [{lim['risk_scale_min']:g}, 1]（agent 只能调低风险）", None
    if others is not None and rs + others > 1 + 1e-12:
        return False, f"风险系数 {rs:g} 加上其他账户已占的份额 {others:g} 超过 1", None
    last = _ts(state.get("last_apply_at"))
    if "last_apply_at" in state and last is None:
        return False, "上次切换时间无效", None
    if last is not None and (now - last).total_seconds() < lim["min_interval_h"] * 3600:
        nxt = last + _dt.timedelta(hours=lim["min_interval_h"])
        return False, f"距上次切换不到 {lim['min_interval_h']:g} 小时（最早 {nxt.isoformat(timespec='minutes')} 可再切换）", None
    current = cur_overlay.get("fw_agent", {}).get("risk_scale", 1.0)
    if type(current) not in (int, float) or not 0 < current <= 1:      # v2.56：系数可在 [下限, 1] 内回升（恢复 v2.53 规则）
        return False, "当前叠加配置的风险系数无效，需人工核对", None
    if _changes_strategy(cur_overlay, pr["overlay"]) and n_open > 0:
        return False, f"这个方案会换策略，但还有 {n_open} 笔持仓或挂单：只能在空仓时换策略", None
    ov = json.loads(json.dumps(pr["overlay"]))
    ov["fw_agent"] = {"preset": name, "risk_scale": rs, "verified": pr["verified"],
                      "applied_at": now.isoformat(timespec="seconds")}
    if cfg.get("testnet_target"):
        ov["fw_agent"]["testnet_target"] = cfg["testnet_target"]
    tag = "" if pr["verified"] else "（未经验证）"
    return True, f"可以切换到 {name}{tag}，风险 × {rs:g}", ov


def safety_issue(trades: list[dict], records: list[dict], now: _dt.datetime, minutes: float) -> str:
    """所有恢复路径都检查持仓和最近告警，不能只看引发暂停的那一项。"""
    for t in trades:
        if t.get("is_open"):
            if t.get("partial_stuck"):
                return "仍有部分成交卡住的入场单"
            if not t.get("exchange_stop"):
                return "仍有持仓没有交易所止损单"
    for r in records:
        if r.get("kind") in ("auto_pause", "auto_pause_error") or (
            r.get("kind") == "alert" and (r.get("severity") == "critical" or r.get("rule") in RESUME_RULES)
        ) or r.get("kind") == "journal_damaged":                     # v2.101：损坏的行可能就是关键告警
            when = _ts(r.get("ts"))
            if when is None or (now - when).total_seconds() < minutes * 60:
                return "关键告警时间不明或仍在观察期"
    return ""


def plan_resume(cfg: dict, records: list[dict], ft_state: str | None, bot_start, open_trades: list[dict],
                hold: bool, killed: bool, state: dict, now: _dt.datetime | None = None) -> tuple[bool, str]:
    """能不能恢复新开仓。records：监控日志（含 auto_pause、alert）；bot_start：freqtrade 这次启动的时间。"""
    now = now or _now()
    lim = cfg["limits"]
    if not cfg["enabled"]:
        return False, "方案切换没有启用"
    if str(ft_state or "").lower() != "paused":
        return False, f"freqtrade 当前不是暂停状态（{ft_state}）"
    if hold:
        return False, "你设了“别动”标记（agent-hold），agent 不能恢复"
    if killed:
        return False, "总开关已触发：只能由你解除"
    pauses = [r for r in records if r.get("kind") in ("auto_pause", "gate_pause", "auto_pause_error", "agent_resume_intent")]
    if not pauses:
        return False, "这次暂停不是监控的关键告警自动暂停（可能是你手动暂停或重启后的初始暂停）：不能恢复"
    ap = pauses[-1]
    if ap.get("kind") != "auto_pause" or ap.get("rule") not in RESUME_RULES or ap.get("was_running") is not True:
        return False, "无法确认当前暂停由运行中的监控触发，需人工处理"
    t_ap, t_start = _ts(ap.get("ts")), _ts(bot_start)
    if t_ap is None or t_start is None or t_ap < t_start:
        return False, "freqtrade 在自动暂停之后重启过（或时间不明）：现在的暂停算初始暂停，不能恢复"
    t_res = _ts(state.get("last_resume_at"))
    if "last_resume_at" in state and t_res is None:
        return False, "恢复记录无效"
    if t_res is not None and t_res >= t_ap:
        return False, "这次自动暂停之后已经恢复过一次；之后的暂停不是自动暂停：不能恢复"
    issue = safety_issue(open_trades, records, now, lim["resume_clear_min"])
    if issue:
        return False, issue
    return True, f"可以恢复：{ap['rule']} 已过观察期"


# ---------------------------------------------------------------------- 白名单代理用的服务
def trade_views(trades: list[dict]) -> list[dict]:
    """freqtrade /status → 恢复判断要看的字段：是否有交易所止损单、是否有部分成交卡住的入场单。"""
    out = []
    if not isinstance(trades, list):
        raise ValueError("持仓数据缺失")
    for t in trades:
        if type(t.get("is_open")) is not bool:
            raise ValueError("持仓状态未知")
        if not t.get("is_open"):
            continue
        side = "sell" if t.get("is_short") else "buy"
        orders = t.get("orders")
        amount = float(t["amount"])
        if not isinstance(orders, list) or not math.isfinite(amount) or amount < 0 or isinstance(t["amount"], bool):
            raise ValueError("持仓数据无效")
        held = amount > 0
        for o in orders:
            if type(o.get("is_open")) is not bool or not o.get("ft_order_side"):
                raise ValueError("订单状态不明确")
            if o["is_open"] and o["ft_order_side"] == side and (
                    not math.isfinite(float(o["filled"])) or float(o["filled"]) < 0):
                raise ValueError("成交数量无效")
        has_stop = any(o.get("ft_order_side") == "stoploss" and o.get("is_open") for o in orders)
        partial = any(o.get("ft_order_side") == side and o.get("is_open") and float(o.get("filled") or 0) > 0 for o in orders)
        out.append({"pair": t.get("pair"), "is_open": True, "exchange_stop": has_stop or not held, "partial_stuck": partial})
    return out


class PolicyService:
    """ft：有 get(path) / post(path) 的 freqtrade API 客户端；journal：有 write / read 的监控日志。"""

    def __init__(self, ft, journal, presets_path=None, overlay_path=None, state_path=None, hold_path=None,
                 kill_path=None, wait_s: float = 90.0, sleep=None, level_path=None,
                 bounds_path=None, bounds_state_path=None, bounds_owner_uid: int = 0, strategies_dir=None,
                 allocation_path=None, lock_path=None, baseline_path=None, plan_kill_path=None):
        import time as _time
        self.ft, self.j = ft, journal
        self.level_path = level_path or LEVEL_PATH
        self.lock = threading.Lock()
        self.presets_path = presets_path or PRESETS_PATH
        self.overlay_path = overlay_path or OVERLAY_PATH
        self.state_path = state_path or STATE_PATH
        self.hold_path = hold_path or HOLD_PATH
        self.kill_path = kill_path or os.environ.get("S03_KILL_FILE", "/var/lib/s03-ft/user_data/fw_kill.json")
        self.wait_s, self.sleep = wait_s, sleep or _time.sleep
        self.bounds_path = bounds_path or AB.BOUNDS_PATH                   # v2.66：第二步边界文件
        # 第二步状态默认放在第一步状态文件旁边（生产环境同为 /var/lib/s03-ft）
        self.bounds_state_path = bounds_state_path or (Path(state_path).parent / "agent-bounds-state.json"
                                                       if state_path else AB.BOUNDS_STATE_PATH)
        self.bounds_owner_uid, self.strategies_dir = bounds_owner_uid, strategies_dir or AB.STRATEGIES_DIR
        self.allocation_path, self.lock_path = allocation_path or AB.ALLOCATION_PATH, lock_path or AB.LOCK_PATH
        self.baseline_path, self.plan_kill_path = baseline_path or AB.BASELINE_PATH, plan_kill_path or AB.PLAN_KILL_PATH

    def _write_overlay(self, ov: dict) -> None:
        """叠加配置只经这里写入，同时记下哈希；v2.70 的自动回退检查发现哈希对不上就回退（有人绕过代理改了配置）。"""
        write_json(self.overlay_path, ov)
        try:
            st = load_state(self.bounds_state_path)
        except (OSError, ValueError):
            st = {}
        st["overlay_sha"] = AB.sha(ov)
        try:
            write_json(self.bounds_state_path, st)
        except OSError:                                              # 只影响第二步的哈希核对：核对不上时回退检查会锁定第二步
            pass

    def _hold(self) -> bool:
        try:
            Path(self.hold_path).lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return True

    def _killed(self) -> bool:
        try:
            obj = json.loads(Path(self.kill_path).read_text("utf-8"))
            # v2.56：框架平时写的状态文件没有 killed 字段（只有日期、起始权益等），只有 killed 为真才算触发；
            # 文件损坏或不是对象仍按已触发处理。
            return not isinstance(obj, dict) or bool(obj.get("killed"))
        except FileNotFoundError:
            return False
        except (OSError, ValueError):
            return True

    def _overlay(self) -> dict:
        return load_state(self.overlay_path)

    def status(self) -> dict:
        try:
            cfg = load_presets(self.presets_path)
        except (ValueError, OSError) as e:
            return {"ok": False, "error": f"方案清单无效：{e}"}
        try:
            st, ov = load_state(self.state_path), self._overlay()
        except (OSError, ValueError):
            return {"ok": False, "error": "状态文件不可读"}
        level = read_level(self.level_path)
        try:
            show = self.ft.get("show_config")
            ft_state = str(show.get("state") or "").lower()
        except Exception:                                            # noqa: BLE001
            ft_state, show = None, {}
        aps = [r for r in self.j.read() if r.get("kind") in ("auto_pause", "gate_pause", "auto_pause_error", "agent_resume_intent")]
        t_res = _ts(st.get("last_resume_at"))
        issue = self._guard(cfg, show)
        allowed = not issue and ft_state in ("running", "paused")
        pending = bool(allowed and cfg.get("allow_resume") and ft_state == "paused" and aps
                       and aps[-1].get("kind") == "auto_pause" and aps[-1].get("was_running") is True
                       and (t_res is None or (_ts(aps[-1].get("ts")) or t_res) > t_res))
        return {"ok": True, "enabled": cfg["enabled"], "hold": self._hold(), "limits": cfg["limits"],
                "ft_state": ft_state, "auto_pause_pending": pending, "agent_level": level,
                "environment": V.environment(show), "blocked_reason": issue or ("" if allowed else "运行状态不明"),
                "can_apply": bool(allowed),
                "allow_resume": bool(allowed and cfg.get("allow_resume")),
                "last_auto_pause": {k: aps[-1].get(k) for k in ("ts", "rule", "coin")} if aps else None,
                "presets": {k: {"verified": v["verified"], "note": v["note"], "keys": sorted(v["overlay"])}
                            for k, v in cfg["presets"].items()},
                "current": ov.get("fw_agent"), "last_apply_at": st.get("last_apply_at"), "last_resume_at": st.get("last_resume_at")}

    def _environment_issue(self, cfg: dict, show: dict) -> str:
        if show.get("strategy") == "AgentPlan" or show.get("bot_name") == "s03-freqtrade-agent":
            return "独立计划实例不能使用方案切换或自动恢复"
        env, target = V.environment(show), cfg.get("testnet_target")
        if target is None:
            return "" if env == "DRY_RUN" else "未授权官方模拟盘，仅允许明确的本地模拟盘"
        if env != "TESTNET" or any(show.get(k) != v for k, v in target.items()):
            return "官方模拟盘环境、交易所或 bot 与授权不符"
        if show.get("stoploss_on_exchange") is not True or show.get("force_entry_enable") is not False:
            return "交易所止损或强制入场设置不合规"
        try:
            overlay = self._overlay()
            agent = overlay.get("fw_agent", {})
        except (ValueError, OSError):
            return "无法核对官方模拟盘叠加配置"
        if (not isinstance(agent, dict) or (overlay and agent.get("testnet_target") != target)
                or ("strategy" in overlay and overlay["strategy"] != show.get("strategy"))
                or show["strategy_version"] != V.testnet_version(target, agent, paused=True)):
            return "官方模拟盘须以暂停状态启动，且已加载的方案须与本机一致"
        return ""

    def _guard(self, cfg: dict, show: dict, resume: bool = False, levels=(1, 2)) -> str:
        if not cfg["enabled"] or read_level(self.level_path) not in levels:
            return "当前只允许观察"
        if self._hold() or self._killed():
            return "别动标记或总开关阻止操作"
        issue = self._environment_issue(cfg, show)
        if issue:
            return issue
        if not self.j.fresh(_now().timestamp()):
            return "监控或行情过期，需人工核对"
        if resume and not cfg.get("allow_resume"):
            return "未单独授权恢复"
        return ""

    def decide(self, action: str, body: dict, now: _dt.datetime | None = None) -> dict:
        """唯一写入口。先记请求，完成后按同一 id 记结果。代理是单进程多线程。"""
        reason = body.get("reason")
        confidence = body.get("confidence")
        evidence = body.get("evidence", "")
        wake = body.get("wake_id", "")
        if action != "wake" and (not isinstance(evidence, str) or not evidence.strip() or confidence is None):
            return {"ok": False, "error": "唤醒决策须填写依据和置信度"}
        if (action not in ("preset", "resume", "maintain", "wake")
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 300
                or not isinstance(evidence, str) or len(evidence) > 600
                or not isinstance(wake, str) or not wake.strip() or len(wake) > 64
                or (confidence is not None and (type(confidence) not in (int, float) or not 0 <= confidence <= 1))):
            return {"ok": False, "error": "决策参数无效"}
        name, risk = body.get("name", ""), body.get("risk_scale", 1.0)
        if not isinstance(name, str) or len(name) > 40 or type(risk) not in (int, float) or not 0 < risk <= 1:
            return {"ok": False, "error": "方案或风险系数无效"}
        uid = uuid.uuid4().hex
        with self.lock:
            try:
                self.j.write("agent_wake" if action == "wake" else "agent_decision",
                             decision_id=uid, wake_id=wake, action=action, agent_level=read_level(self.level_path),
                             reason=reason.strip(), evidence=evidence, confidence=confidence,
                             preset=name or None, risk_scale=risk if action == "preset" else None)
                if action == "wake":
                    return {"ok": True, "wake_id": wake}
                if action == "preset":
                    result = self._apply(name, risk, reason, now)
                elif action == "resume":
                    result = self._resume(reason, now)
                else:
                    result = {"ok": True, "note": "维持"}
            except Exception as exc:
                result = {"ok": False, "error": f"操作中断，需核对状态：{type(exc).__name__}"}
            try:
                self.j.write("agent_decision_result", decision_id=uid, wake_id=wake, ok=result["ok"],
                             detail=result.get("error") or result.get("note", ""))
            except (ValueError, OSError):
                return {"ok": False, "error": "审计日志异常，请核对状态，禁止自动重试"}
            return {**result, "decision_id": uid}

    def _apply(self, name: str, risk_scale: float, reason: str, now: _dt.datetime | None = None) -> dict:
        try:
            cfg = load_presets(self.presets_path)
        except (ValueError, OSError) as e:
            return {"ok": False, "error": f"方案清单无效：{e}"}
        try:
            show, trades = self.ft.get("show_config"), self.ft.get("status")
        except Exception as e:                                       # noqa: BLE001
            return {"ok": False, "error": f"freqtrade API 不可用：{type(e).__name__}"}
        prev_state = str(show.get("state") or "").lower()
        issue = self._guard(cfg, show)
        if issue or prev_state not in ("running", "paused"):
            return {"ok": False, "error": issue or "当前状态不可切换"}
        views = trade_views(trades)
        n_open = len(views)
        if prev_state == "running":
            issue = safety_issue(views, self.j.read(), now or _now(), cfg["limits"]["resume_clear_min"])
            if issue:
                return {"ok": False, "error": issue}
        st, cur = load_state(self.state_path), self._overlay()
        try:
            others = self._others_share()
        except (OSError, ValueError) as e:
            return {"ok": False, "error": f"分配文件无效：{e}"}
        ok, why, ov = plan_apply(cfg, name, risk_scale, st, cur, n_open, self._hold(), now, others)
        if not ok:
            self.j.write("agent_preset_refused", preset=name, risk_scale=risk_scale, reason=reason, why=why)
            return {"ok": False, "error": why}
        current = self.ft.get("show_config")
        if (load_presets(self.presets_path) != cfg or current.get("state") != prev_state
                or self._guard(cfg, current)):
            return {"ok": False, "error": "权限已变更"}
        self._write_overlay(ov)
        now = now or _now()
        st.update(last_apply_at=now.isoformat(timespec="seconds"), last_preset=name, previous_overlay=cur)
        write_json(self.state_path, st)
        self.j.write("agent_preset", preset=name, risk_scale=float(risk_scale), verified=ov["fw_agent"]["verified"],
                     reason=reason, previous=(cur.get("fw_agent") or {}).get("preset"), prev_state=prev_state)
        back = self._reload(prev_state, cfg, ov)
        if not back["ok"] and not back.get("paused"):  # 新配置没能起来：退回上一份叠加配置
            self._write_overlay(cur)
            self.j.write("agent_preset_rollback", preset=name, error=back["error"])
            if cfg.get("testnet_target"):
                return {"ok": False, "error": f"已还原文件，官方模拟盘状态未知，不重复重载，请人工核对：{back['error']}"}
            rollback = self._reload("paused", cfg, cur)
            msg = "已退回上一份方案并暂停" if rollback["ok"] else "已还原文件，运行状态未知，需人工核对"
            return {"ok": False, "error": f"{msg}：{back['error']}"}
        if not back["ok"]:
            return back
        return {"ok": True, "note": why, "state": back.get("state")}

    def _reload(self, prev_state: str, original: dict, expected: dict, loader=None) -> dict:
        """重新加载配置（freqtrade 重载后按 initial_state 起来），然后恢复成切换前的状态：
        原来在运行 → /start；原来暂停 → /stopentry（不能借切换方案解除暂停）。
        loader：重新读取授权（第一步为方案清单，第二步为边界文件），授权在重载期间变化时保持暂停。"""
        loader = loader or (lambda: load_presets(self.presets_path))
        levels = (2,) if original.get("step") == 2 else (1, 2)
        try:
            self.ft.post("reload_config")
        except Exception as e:                                       # noqa: BLE001
            return {"ok": False, "error": f"reload_config 失败：{type(e).__name__}"}
        waited, state = 0.0, None
        while waited <= self.wait_s:
            self.sleep(3)
            waited += 3
            try:
                loaded = self.ft.get("show_config")
                state = str(loaded.get("state") or "").lower()
            except Exception:                                        # noqa: BLE001
                continue
            if state and state != "reload_config":
                break
        else:
            return {"ok": False, "error": f"{self.wait_s:g} 秒内没有重新起来"}
        try:
            if state not in ("running", "paused"):
                return {"ok": False, "error": "重载状态未知"}
            if original.get("testnet_target"):
                if state == "running":
                    self.ft.post("stopentry")
                    return {"ok": False, "paused": True, "error": "官方模拟盘重载后意外运行，已请求暂停入场"}
                issue = self._environment_issue(original, loaded)
                if issue or self._overlay() != expected or loader() != original:
                    return {"ok": False, "paused": True, "error": issue or "重载期间授权变更，保持暂停"}
            if prev_state == "paused":
                if state == "running":
                    self.ft.post("stopentry")
            else:
                views = trade_views(self.ft.get("status"))
                records = self.j.read()
                show = self.ft.get("show_config")
                # 查询持仓时也可能发生状态变更或撤权，恢复前以最后一次读取为准。
                if original.get("testnet_target") and show.get("state") != "paused":
                    if show.get("state") == "running":
                        self.ft.post("stopentry")
                        return {"ok": False, "paused": True, "error": "复查时已运行，已请求暂停入场，请人工核对"}
                    return {"ok": False, "error": "复查时官方模拟盘状态未知"}
                cfg = loader()
                issue = safety_issue(views, records, _now(), cfg["limits"]["resume_clear_min"])
                last = next((r for r in reversed(records) if r.get("kind") in
                             ("agent_preset", "agent_operate_applied", "agent_rollback", "gate_pause", "auto_pause",
                              "auto_pause_error")), {})
                if last.get("kind") not in ("agent_preset", "agent_operate_applied", "agent_rollback") or show.get("state") != state:
                    issue = "重载期间发生暂停或状态变化"
                # v2.56：切换后回到切换前的运行状态不算“恢复暂停”，不要求 allow_resume（恢复 v2.53 规则）；其余检查照旧。
                if cfg != original or (original.get("testnet_target") and self._overlay() != expected):
                    issue = "重载期间授权变更"
                issue = self._guard(cfg, show, levels=levels) or issue
                if issue:
                    if state == "running":
                        self.ft.post("stopentry")
                    return {"ok": False, "paused": True, "error": "新配置已加载，保持暂停：" + issue}
                if state == "paused":
                    self.ft.post("start")
        except Exception as e:                                       # noqa: BLE001
            return {"ok": False, "error": f"恢复切换前的状态失败：{type(e).__name__}"}
        return {"ok": True, "state": prev_state or state}

    def _resume(self, reason: str, now: _dt.datetime | None = None) -> dict:
        try:
            cfg = load_presets(self.presets_path)
        except (ValueError, OSError) as e:
            return {"ok": False, "error": f"方案清单无效：{e}"}
        try:
            show, trades, health = self.ft.get("show_config"), self.ft.get("status"), self.ft.get("health")
        except Exception as e:                                       # noqa: BLE001
            return {"ok": False, "error": f"freqtrade API 不可用：{type(e).__name__}"}
        issue = self._guard(cfg, show, resume=True)
        if issue:
            return {"ok": False, "error": issue}
        st = load_state(self.state_path)
        ok, why = plan_resume(cfg, self.j.read(), show.get("state"), health.get("bot_startup_ts"), trade_views(trades),
                              self._hold(), self._killed(), st, now)
        if not ok:
            self.j.write("agent_resume_refused", reason=reason, why=why)
            return {"ok": False, "error": why}
        current = self.ft.get("show_config")
        if (current.get("state") != "paused" or load_presets(self.presets_path) != cfg
                or self._guard(cfg, current, resume=True)):
            return {"ok": False, "error": "权限或运行状态已变更"}
        self.j.write("agent_resume_intent", reason=reason)
        try:
            self.ft.post("start")
        except Exception as e:                                       # noqa: BLE001
            return {"ok": False, "error": f"start 失败：{type(e).__name__}"}
        now = now or _now()
        st["last_resume_at"] = now.isoformat(timespec="seconds")
        write_json(self.state_path, st)
        self.j.write("agent_resume", reason=reason, note=why)
        return {"ok": True, "note": why}

    # ------------------------------------------------------------ 第二步（全权运营，v2.66–v2.68）
    def _bounds(self) -> dict:
        return AB.load_bounds(self.bounds_path, self.bounds_owner_uid)

    def bounds_status(self) -> dict:
        """v2.66：只读。边界文件摘要、当前档位、运营状态、最近的变更。"""
        try:
            b = self._bounds()
        except (ValueError, OSError) as e:
            return {"ok": False, "error": f"边界文件无效：{e}"}
        try:
            st, ov = load_state(self.bounds_state_path), self._overlay()
        except (OSError, ValueError):
            return {"ok": False, "error": "状态文件不可读"}
        try:
            show = self.ft.get("show_config")
        except Exception:                                            # noqa: BLE001
            show = {}
        issue = self._guard(AB.as_policy_cfg(b), show, levels=(2,))
        return {"ok": True, "agent_level": read_level(self.level_path), "hold": self._hold(),
                "bounds": AB.summary(b), "blocked_reason": issue,
                "current": {k: ov.get(k) for k in ("strategy", *AB.PARAM_KEYS) if k in ov} | {"fw_agent": ov.get("fw_agent")},
                "changes_7d": len([t for t in (AB._ts(x) for x in st.get("changes", []))
                                   if t is not None and _now() - t < _dt.timedelta(days=7)]),
                "last_change": st.get("last"), "allocation": self._allocation_or_error(),
                "locked": self._lock(), "last_guard": st.get("guard")}

    def _lock(self):
        try:
            return json.loads(Path(self.lock_path).read_text("utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {"reason": "锁定文件不可读"}

    def _others_share(self) -> float | None:
        """v2.102：默认策略以外各方已占的份额，方案切换时也要保证合计不超过 1。
        份额文件在第二步停用后仍然生效，所以边界文件读不到时按份额文件里写的算。"""
        alloc = AB.load_allocation(self.allocation_path)
        if not alloc:
            return None
        try:
            got = AB.others_share(self._bounds(), alloc)
        except (OSError, ValueError):
            got = None
        return got if got is not None else float(alloc["plan"]) + float(alloc.get("live", 0.0))

    def _allocation_or_error(self):
        try:
            return AB.load_allocation(self.allocation_path)
        except (OSError, ValueError) as e:
            return {"error": str(e)}

    def operate(self, action: str, body: dict, now: _dt.datetime | None = None) -> dict:
        """v2.67 tune / v2.68 strategy 的唯一写入口。与第一步相同：先记请求，完成后按同一 id 记结果。"""
        reason, confidence = body.get("reason"), body.get("confidence")
        evidence, wake = body.get("evidence", ""), body.get("wake_id", "")
        if (action not in ("tune", "strategy", "allocate")
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 300
                or not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 600
                or not isinstance(wake, str) or not wake.strip() or len(wake) > 64
                or type(confidence) not in (int, float) or not 0 <= confidence <= 1):
            return {"ok": False, "error": "运营变更须写明理由、依据、置信度（0–1）和唤醒编号"}
        allowed = {"tune": {"pairs", "risk_scale", "params"}, "strategy": {"name"}, "allocate": set(AB.SHARES)}[action]
        change = {k: v for k, v in body.items() if k not in ("reason", "confidence", "evidence", "wake_id")}
        if set(change) - allowed or (action == "strategy" and not isinstance(change.get("name"), str)):
            return {"ok": False, "error": "变更内容含不允许的字段"}
        uid = uuid.uuid4().hex
        with self.lock:
            try:
                self.j.write("agent_operate", decision_id=uid, wake_id=wake, action=action,
                             agent_level=read_level(self.level_path), reason=reason.strip(), evidence=evidence,
                             confidence=confidence, change=change)
                result = self._operate(action, change, uid, now)
            except Exception as exc:                                 # noqa: BLE001
                result = {"ok": False, "error": f"操作中断，需核对状态：{type(exc).__name__}"}
            try:
                self.j.write("agent_operate_result", decision_id=uid, wake_id=wake, ok=result["ok"],
                             detail=result.get("error") or result.get("note", ""))
            except (ValueError, OSError):
                return {"ok": False, "error": "审计日志异常，请核对状态，禁止自动重试"}
            return {**result, "decision_id": uid}

    def _operate(self, action: str, change: dict, uid: str, now: _dt.datetime | None = None) -> dict:
        try:
            b = self._bounds()
        except (ValueError, OSError) as e:
            return {"ok": False, "error": f"边界文件无效：{e}"}
        cfg = AB.as_policy_cfg(b)
        loader = lambda: AB.as_policy_cfg(self._bounds())            # noqa: E731
        if self._lock() is not None:                                 # v2.70：自动回退后只能由你解锁
            return {"ok": False, "error": "第二步已自动回退并锁定，解锁只能由你操作"}
        try:
            st0 = load_state(self.bounds_state_path)
            alloc = AB.load_allocation(self.allocation_path)
        except (OSError, ValueError) as e:
            return {"ok": False, "error": f"状态或分配文件无效：{e}"}
        rb = b.get("rollback")
        g = AB._ts((st0.get("guard") or {}).get("at"))
        if rb and b.get("enabled") and (g is None or (now or _now()) - g > _dt.timedelta(minutes=rb["max_sample_age_min"])):
            return {"ok": False, "error": "自动回退检查没有按时运行（s03-agent-guard.timer），拒绝变更"}
        try:
            show, trades = self.ft.get("show_config"), self.ft.get("status")
        except Exception as e:                                       # noqa: BLE001
            return {"ok": False, "error": f"freqtrade API 不可用：{type(e).__name__}"}
        prev_state = str(show.get("state") or "").lower()
        issue = self._guard(cfg, show, levels=(2,))
        if issue or prev_state not in ("running", "paused"):
            return {"ok": False, "error": issue or "当前状态不可变更"}
        views = trade_views(trades)
        now = now or _now()
        if prev_state == "running":
            issue = safety_issue(views, self.j.read(), now, cfg["limits"]["resume_clear_min"])
            if issue:
                return {"ok": False, "error": issue}
        st, cur = load_state(self.bounds_state_path), self._overlay()
        new_alloc = None
        if action == "tune":
            ok, why, ov = AB.plan_tune(b, change, st, cur, self._hold(), now, AB.others_share(b, alloc))
        elif action == "allocate":
            ok, why, ov, new_alloc = AB.plan_allocate(b, change, st, cur, alloc, self._hold(), now)
        else:
            ok, why, ov = AB.plan_strategy(b, change["name"], st, cur, len(views), self._hold(), now, self.strategies_dir)
        if not ok:
            self.j.write("agent_operate_refused", decision_id=uid, action=action, why=why)
            return {"ok": False, "error": why}
        reload_needed = ov != cur
        if reload_needed:
            if cfg["testnet_target"]:
                ov["fw_agent"]["testnet_target"] = cfg["testnet_target"]
            ov["fw_agent"]["change_id"] = uid
        current = self.ft.get("show_config")
        if (self._bounds() != b or current.get("state") != prev_state or self._guard(cfg, current, levels=(2,))
                or self._lock() is not None):
            return {"ok": False, "error": "权限已变更"}
        if new_alloc is not None:
            write_json(self.allocation_path, {**new_alloc, "decision_id": uid})
        if reload_needed:
            self._write_overlay(ov)
            st = load_state(self.bounds_state_path)
        st.setdefault("changes", []).append(now.isoformat(timespec="seconds"))
        st["changes"] = st["changes"][-200:]
        st["last"] = {"at": now.isoformat(timespec="seconds"), "action": action, "decision_id": uid, "note": why}
        st["previous_overlay"] = cur
        write_json(self.bounds_state_path, st)
        self.j.write("agent_operate_applied", decision_id=uid, action=action, note=why, prev_state=prev_state,
                     overlay=ov, overlay_sha=AB.sha(ov), allocation=new_alloc)   # v2.71：评估报告追溯生效配置
        if not reload_needed:                                        # 只改了交易计划或临场单的份额：对方下一次入场时读取
            return {"ok": True, "note": why, "state": prev_state}
        back = self._reload(prev_state, cfg, ov, loader)
        if not back["ok"] and not back.get("paused"):                # 新配置没能起来：退回上一份叠加配置
            self._write_overlay(cur)
            if new_alloc is not None:
                if alloc:
                    write_json(self.allocation_path, alloc)
                else:
                    Path(self.allocation_path).unlink(missing_ok=True)
            self.j.write("agent_operate_rollback", decision_id=uid, action=action, error=back["error"])
            if cfg.get("testnet_target"):
                return {"ok": False, "error": f"已还原文件，官方模拟盘状态未知，不重复重载，请人工核对：{back['error']}"}
            rollback = self._reload("paused", cfg, cur, loader)
            msg = "已退回上一份配置并暂停" if rollback["ok"] else "已还原文件，运行状态未知，需人工核对"
            return {"ok": False, "error": f"{msg}：{back['error']}"}
        if not back["ok"]:
            return back
        return {"ok": True, "note": why, "state": back.get("state")}

    # ------------------------------------------------------------ v2.70 自动回退
    def guard(self, now: _dt.datetime | None = None) -> dict:
        """由 s03-agent-guard.timer 定时调用（s03ft gate guard）。只会把权限往回收，任何持有代理令牌的调用都无害。
        触发任一条件就回退：两个账户任一边回看窗口内回撤超过阈值、总开关触发、监控过期、新的止损缺失告警、
        叠加配置被绕过代理改动、读不到权益。回退：写锁定标记（第二步全部拒绝，第一步照常），叠加配置换成你确认的基准配置，
        交易计划份额改为基准里的值（没写就保持当前值，不会调高），重载并恢复原运行状态。不平仓、不动交易所止损。"""
        with self.lock:
            now = now or _now()                                      # v2.101：拿到锁之后再取时间，等锁期间写的心跳不算“来自未来”
            try:
                b = self._bounds()
            except (ValueError, OSError) as e:
                return {"ok": False, "error": f"边界文件无效：{e}"}
            rb = b.get("rollback")
            if not b.get("enabled") or read_level(self.level_path) != 2 or not rb:
                return {"ok": True, "skipped": "第二步未启用"}
            try:
                st = load_state(self.bounds_state_path)
            except (OSError, ValueError):
                st = {}
            if self._lock() is not None:
                if st:                                               # v2.101：锁定期间的告警已经在处理，解锁后不再为它们回退
                    st["guard"] = {**(st.get("guard") or {}), "at": now.isoformat(timespec="seconds")}
                    write_json(self.bounds_state_path, st)
                return {"ok": True, "skipped": "已锁定", "locked": self._lock()}
            reasons = []
            if self._killed():
                reasons.append("默认账户总开关已触发")
            if not self.j.fresh(now.timestamp()):
                reasons.append("监控心跳过期")
            since = AB._ts((st.get("guard") or {}).get("at")) or now - _dt.timedelta(minutes=rb["max_sample_age_min"])
            for r in self.j.read():                                  # 时间只到秒：同一秒也算，宁可多报
                t = _ts(r.get("ts"))
                if r.get("kind") == "alert" and r.get("rule") == "stop_missing" and t is not None and t >= since:
                    reasons.append(f"止损缺失告警：{r.get('coin') or r.get('pair') or ''}".rstrip("："))
                    break
                if r.get("kind") == "journal_damaged" and (t is None or t >= since):
                    reasons.append("监控日志有损坏的行，无法确认有没有止损缺失告警")
                    break
            try:
                if st.get("overlay_sha") and AB.sha(self._overlay()) != st["overlay_sha"]:
                    reasons.append("叠加配置与代理写入的不一致")
            except (OSError, ValueError):
                reasons.append("叠加配置不可读")
            dd = {}
            try:
                bal = self.ft.get("balance")
                eq = float(bal.get("total_bot", bal.get("total")))
                if not eq > 0:
                    raise ValueError
                dd["default"] = round(AB.add_sample(st, "default", eq, now, rb["window_days"]), 4)
            except Exception:                                        # noqa: BLE001
                reasons.append("读不到默认账户的权益")
            try:
                allocated = bool(AB.load_allocation(self.allocation_path))
            except (OSError, ValueError):
                allocated = True                                     # 分配文件坏了：按已分配处理，核对计划账户
                reasons.append("分配文件无效")
            if b.get("allocation") and allocated:                    # 分配过份额后，交易计划账户也算进来
                peq, killed, issue = AB.plan_equity(self.plan_kill_path, now, rb["max_sample_age_min"])
                if killed:
                    reasons.append("交易计划账户总开关已触发")
                elif issue:
                    reasons.append(issue)
                else:
                    dd["plan"] = round(AB.add_sample(st, "plan", peq, now, rb["window_days"]), 4)
            for side, v in dd.items():
                if v > rb["max_dd_pct"]:
                    reasons.append(f"{'默认' if side == 'default' else '交易计划'}账户 {rb['window_days']:g} 天内回撤 "
                                   f"{v:.2f}% 超过 {rb['max_dd_pct']:g}%")
            st["guard"] = {"at": now.isoformat(timespec="seconds"), "drawdown_pct": dd, "reasons": reasons}
            write_json(self.bounds_state_path, st)
            if not reasons:
                return {"ok": True, "rolled_back": False, "drawdown_pct": dd}
            return self._rollback(b, reasons, now)

    def _rollback(self, b: dict, reasons: list, now: _dt.datetime) -> dict:
        uid = uuid.uuid4().hex
        write_json(self.lock_path, {"at": now.isoformat(timespec="seconds"), "reasons": reasons, "decision_id": uid,
                                    "unlock": f"由你确认后用 root 删除 {self.lock_path}"})
        try:
            base, share = AB.load_baseline(self.baseline_path, self.bounds_owner_uid)
        except (ValueError, OSError) as e:                           # 基准配置无效：清空叠加配置，回到 ft-config.json
            base, share = {}, {}
            reasons = [*reasons, f"基准配置无效，已改为清空叠加配置：{e}"]
        try:
            alloc = AB.load_allocation(self.allocation_path)
        except (OSError, ValueError):
            alloc = {}
        shares = {**{k: float(alloc[k]) for k in ("plan", "live") if k in alloc}, **share}      # 没写进基准的保持当前值
        if shares:
            write_json(self.allocation_path, {"default": float((base.get("fw_agent") or {}).get("risk_scale", 1.0)),
                                              "plan": 1.0, **shares,
                                              "applied_at": now.isoformat(timespec="seconds"), "decision_id": uid,
                                              "rollback": True})
        try:
            cur = self._overlay()
        except (OSError, ValueError):
            cur = None
        self.j.write("agent_rollback", decision_id=uid, reasons=reasons, baseline=bool(base), overlay=base,
                     overlay_sha=AB.sha(base))
        if cur == base:
            return {"ok": True, "rolled_back": True, "reasons": reasons, "reload": "叠加配置已是基准，无需重载"}
        self._write_overlay(base)
        try:
            show = self.ft.get("show_config")
            prev = str(show.get("state") or "").lower()
        except Exception:                                            # noqa: BLE001
            prev = ""
        if prev not in ("running", "paused"):
            return {"ok": True, "rolled_back": True, "reasons": reasons,
                    "reload": "freqtrade 不可用，叠加配置已写入，下次启动生效"}
        cfg = AB.as_policy_cfg(b)
        back = self._reload(prev, {**cfg, "rollback": True}, base, lambda: {**AB.as_policy_cfg(self._bounds()), "rollback": True})
        if not back["ok"]:
            try:
                self.ft.post("stopentry")
            except Exception:                                        # noqa: BLE001
                pass
            self.j.write("agent_rollback_reload_failed", decision_id=uid, error=back.get("error"))
            return {"ok": True, "rolled_back": True, "reasons": reasons, "reload": f"重载未完成，已请求暂停入场：{back.get('error')}"}
        return {"ok": True, "rolled_back": True, "reasons": reasons, "state": back.get("state")}
