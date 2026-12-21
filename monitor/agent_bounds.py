"""第二步（全权运营）v2.66–v2.68：agent 在你写的边界文件内运营默认 bot（限本地模拟或已授权的官方模拟盘）。

  边界文件（你维护）：/etc/s03/agent-bounds.json（S03_AGENT_BOUNDS），root 拥有，组和其他用户不可写，agent 只读
  变更记录：/var/lib/s03-ft/agent-bounds-state.json（S03_AGENT_BOUNDS_STATE）
  叠加配置：与第一步相同（agent_policy.OVERLAY_PATH），由白名单代理写入，agent 不直接写任何配置
  档位：/etc/s03/agent-level 为 2 才允许第二步的变更；0 / 1 / 缺失一律拒绝。`agent-hold` 照常生效

这里只有纯逻辑（读边界文件、判断一次变更能不能做），由 agent_policy.PolicyService 调用；agent 通过
`s03ft gate bounds|tune|strategy` 使用。
  v2.66：边界文件格式与校验、档位 2、只读查询
  v2.67：tune：在候选池内选交易对（框架只在这些交易对上开新仓）、在区间内调风险系数、从允许的取值里换参数
  v2.68：strategy：只能启用边界清单里、上线判定通过、代码哈希与登记一致的策略；须空仓
仍然没有下单、平仓、改风险上限（fw_limits）、dry_run、交易所、密钥、总开关的接口。边界里的数值都由你填写，代码不预设。
"""
from __future__ import annotations

import copy
import datetime as _dt
import hashlib
import json
import math
import os
import re
import stat
from pathlib import Path

BOUNDS_PATH = os.environ.get("S03_AGENT_BOUNDS", "/etc/s03/agent-bounds.json")
BOUNDS_STATE_PATH = os.environ.get("S03_AGENT_BOUNDS_STATE", "/var/lib/s03-ft/agent-bounds-state.json")
STRATEGIES_DIR = os.environ.get("S03_STRATEGIES_DIR", "/opt/s03/ft-s03/user_data/strategies")

FIELDS = {"enabled", "authorized_from", "testnet_target", "pair_pool", "max_pairs", "risk_scale", "params",
          "strategies", "change_limits"}
LIMIT_FIELDS = {"min_interval_h", "max_per_week", "max_risk_step", "safety_clear_min"}
PARAM_KEYS = ("fw_trade_direction", "fw_regime", "fw_router", "fw_selection")   # 与第一步方案允许的键相同（strategy 单独走 v2.68）
STRATEGY_FIELDS = {"idea", "verdict_file", "verdict_sha256", "code_file", "code_sha256"}
NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
PAIR_RE = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,30}/[A-Z0-9]{1,12}(:[A-Z0-9]{1,12})?")
HEX64 = re.compile(r"[0-9a-f]{64}")
DISABLED = {"enabled": False}


def _unique(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"重复的键：{k}")
        out[k] = v
    return out


def _utc(text) -> _dt.datetime:
    t = _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("时间须含时区")
    return t.astimezone(_dt.timezone.utc)


def _num(x, what) -> float:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
        raise ValueError(f"{what} 须为有限数字")
    return float(x)


def _protected_text(path: Path, owner_uid: int) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or info.st_mode & 0o022:
        raise ValueError("边界文件须为 root 拥有、组和其他用户不可写的普通文件")
    return path.read_text("utf-8")


def load_bounds(path: str | Path = BOUNDS_PATH, owner_uid: int = 0) -> dict:
    """读取并校验边界文件。文件不存在 = 未启用；格式或权限有问题 = ValueError（代理拒绝一切第二步变更）。"""
    p = Path(path)
    try:
        raw = _protected_text(p, owner_uid)
    except FileNotFoundError:
        return dict(DISABLED)
    d = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(d, dict):
        raise ValueError("边界文件须为 JSON 对象")
    d = {k: v for k, v in d.items() if not k.startswith("_")}          # 以 _ 开头的键是说明文字
    if set(d) != FIELDS:
        raise ValueError(f"边界文件须且只能含 {sorted(FIELDS)}（以 _ 开头的说明键除外）")
    if type(d["enabled"]) is not bool:
        raise ValueError("enabled 须为布尔值")
    _utc(d["authorized_from"])
    tt = d["testnet_target"]
    if tt is not None and (not isinstance(tt, dict) or set(tt) != {"exchange", "bot_name"}
                           or not all(isinstance(v, str) and v for v in tt.values())):
        raise ValueError("testnet_target 须为 null 或 {exchange, bot_name}")
    pool = d["pair_pool"]
    if (not isinstance(pool, list) or not pool or len(set(pool)) != len(pool)
            or not all(isinstance(x, str) and PAIR_RE.fullmatch(x) for x in pool)):
        raise ValueError("pair_pool 须为不重复的交易对列表，例如 BTC/USDT:USDT")
    if type(d["max_pairs"]) is not int or not 0 < d["max_pairs"] <= len(pool):
        raise ValueError("max_pairs 须为正整数且不超过候选池大小")
    rs = d["risk_scale"]
    if not isinstance(rs, list) or len(rs) != 2:
        raise ValueError("risk_scale 须为 [下限, 上限]")
    lo, hi = (_num(x, "risk_scale") for x in rs)
    if not 0 < lo <= hi <= 1:
        raise ValueError("risk_scale 须满足 0 < 下限 ≤ 上限 ≤ 1（上限 1 = 配置里 fw_limits 的值，不能超过）")
    params = d["params"]
    if not isinstance(params, dict) or set(params) - set(PARAM_KEYS):
        raise ValueError(f"params 只能含 {PARAM_KEYS}")
    for k, opts in params.items():
        if not isinstance(opts, list) or not opts or len(opts) > 20:
            raise ValueError(f"params.{k} 须为 1–20 个允许的取值")
        if k == "fw_trade_direction" and not all(o in ("both", "long", "short") for o in opts):
            raise ValueError("params.fw_trade_direction 只能是 both / long / short")
        if k != "fw_trade_direction" and not all(isinstance(o, dict) for o in opts):
            raise ValueError(f"params.{k} 的每个取值须为对象")
    strategies = d["strategies"]
    if not isinstance(strategies, dict):
        raise ValueError("strategies 须为对象")
    for name, e in strategies.items():
        if not NAME_RE.fullmatch(name) or not isinstance(e, dict) or set(e) != STRATEGY_FIELDS:
            raise ValueError(f"strategies.{name} 须且只能含 {sorted(STRATEGY_FIELDS)}")
        if (not all(isinstance(e[k], str) and e[k] for k in STRATEGY_FIELDS)
                or not HEX64.fullmatch(e["verdict_sha256"]) or not HEX64.fullmatch(e["code_sha256"])
                or "/" in e["code_file"] or not e["code_file"].endswith(".py") or not os.path.isabs(e["verdict_file"])):
            raise ValueError(f"strategies.{name}：哈希须为 64 位小写十六进制，code_file 为策略目录下的文件名，verdict_file 为绝对路径")
    lim = d["change_limits"]
    if not isinstance(lim, dict) or set(lim) != LIMIT_FIELDS:
        raise ValueError(f"change_limits 须且只能含 {sorted(LIMIT_FIELDS)}")
    if type(lim["max_per_week"]) is not int or lim["max_per_week"] <= 0:
        raise ValueError("change_limits.max_per_week 须为正整数")
    for k in ("min_interval_h", "max_risk_step", "safety_clear_min"):
        if _num(lim[k], k) <= 0:
            raise ValueError(f"change_limits.{k} 须为正数")
    d["risk_scale"] = [lo, hi]
    d["change_limits"] = {**lim, **{k: float(lim[k]) for k in ("min_interval_h", "max_risk_step", "safety_clear_min")}}
    return d


def as_policy_cfg(b: dict) -> dict:
    """给 PolicyService 的环境检查和重载用的最小配置（与第一步的方案清单同形）。"""
    clear = (b.get("change_limits") or {}).get("safety_clear_min", 30.0)
    return {"enabled": bool(b.get("enabled")), "testnet_target": b.get("testnet_target"), "allow_resume": False,
            "limits": {"resume_clear_min": clear}, "step": 2}


def summary(b: dict) -> dict:
    """只读查询：agent 选参数时用的编号就是这里列表的下标。"""
    if not b.get("enabled"):
        return {"enabled": False}
    return {"enabled": True, "authorized_from": b["authorized_from"], "testnet_target": b["testnet_target"],
            "pair_pool": b["pair_pool"], "max_pairs": b["max_pairs"], "risk_scale": b["risk_scale"],
            "params": {k: list(enumerate(v)) for k, v in b["params"].items()},
            "strategies": {k: {"idea": v["idea"]} for k, v in b["strategies"].items()},
            "change_limits": b["change_limits"]}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_strategy(name: str, entry: dict, strategies_dir: str | Path = STRATEGIES_DIR) -> str:
    """v2.68：上线判定文件与策略代码都要和边界文件登记的哈希一致，判定结果为“通过”。返回问题描述，空串为通过。"""
    try:
        vpath = Path(entry["verdict_file"])
        if _sha256(vpath) != entry["verdict_sha256"]:
            return "上线判定文件与登记的哈希不一致"
        v = json.loads(vpath.read_text("utf-8"))
        if not isinstance(v, dict) or v.get("verdict") != "通过":
            return "上线判定结果不是“通过”"
        if v.get("idea") != entry["idea"]:
            return "上线判定属于别的想法"
        man = v.get("manifest") or {}
        if man.get("strategy") != name:
            return "上线判定的策略名与登记不一致"
        code = Path(strategies_dir) / entry["code_file"]
        if code.is_symlink() or _sha256(code) != entry["code_sha256"]:
            return "已安装的策略代码与登记的哈希不一致（未合并、被改过或版本不同）"
    except (OSError, ValueError, KeyError, TypeError):
        return "读不到上线判定或策略代码"
    return ""


def _ts(s):
    try:
        return _utc(s)
    except (ValueError, TypeError):
        return None


def rate_issue(b: dict, state: dict, now: _dt.datetime) -> str:
    """变更频率：两次变更的最小间隔、最近 7 天的次数（tune 和 strategy 合计）。"""
    lim = b["change_limits"]
    times = [t for t in (_ts(x) for x in state.get("changes", [])) if t is not None]
    if times and now - max(times) < _dt.timedelta(hours=lim["min_interval_h"]):
        return f"距上次变更不足 {lim['min_interval_h']:g} 小时"
    if sum(now - t < _dt.timedelta(days=7) for t in times) >= lim["max_per_week"]:
        return f"最近 7 天已变更 {lim['max_per_week']} 次"
    return ""


def _base(b: dict, state: dict, now: _dt.datetime, hold: bool) -> str:
    if not b.get("enabled"):
        return "边界文件未启用"
    if hold:
        return "别动标记阻止操作"
    if now < _utc(b["authorized_from"]):
        return "边界授权尚未生效"
    return rate_issue(b, state, now)


def _strip(overlay: dict) -> dict:
    o = copy.deepcopy(overlay)
    if isinstance(o.get("fw_agent"), dict):
        o["fw_agent"].pop("applied_at", None)
    return o


def _agent(cur_overlay: dict) -> dict:
    ag = cur_overlay.get("fw_agent")
    return dict(ag) if isinstance(ag, dict) else {}


def plan_tune(b: dict, change: dict, state: dict, cur_overlay: dict, hold: bool, now: _dt.datetime):
    """v2.67：返回 (可以, 原因, 新的叠加配置)。change 可含 pairs（列表）、risk_scale（数字）、params（{键: 取值编号}）。"""
    why = _base(b, state, now, hold)
    if why:
        return False, why, None
    if not isinstance(change, dict) or not change or set(change) - {"pairs", "risk_scale", "params"}:
        return False, "变更只能含 pairs / risk_scale / params，且至少一项", None
    ag = _agent(cur_overlay)
    ov = copy.deepcopy(cur_overlay)
    pairs = change.get("pairs", ag.get("pairs"))
    if pairs is None:
        return False, "第一次调整须指定交易对（候选池的子集）", None
    if (not isinstance(pairs, list) or not pairs or len(set(pairs)) != len(pairs)
            or not all(isinstance(x, str) for x in pairs)):
        return False, "交易对须为不重复的列表", None
    if set(pairs) - set(b["pair_pool"]):
        return False, f"交易对不在候选池内：{sorted(set(pairs) - set(b['pair_pool']))}", None
    if len(pairs) > b["max_pairs"]:
        return False, f"交易对最多 {b['max_pairs']} 个", None
    cur_rs = ag.get("risk_scale", 1.0)
    rs = change.get("risk_scale", cur_rs)
    if isinstance(rs, bool) or not isinstance(rs, (int, float)) or not math.isfinite(float(rs)):
        return False, "风险系数须为数字", None
    lo, hi = b["risk_scale"]
    if not lo <= float(rs) <= hi:
        return False, f"风险系数 {float(rs):g} 不在边界 [{lo:g}, {hi:g}] 内", None
    if abs(float(rs) - float(cur_rs)) > b["change_limits"]["max_risk_step"] + 1e-12:
        return False, f"单次调幅超过 {b['change_limits']['max_risk_step']:g}", None
    params = change.get("params", {})
    if not isinstance(params, dict):
        return False, "params 须为 {键: 取值编号}", None
    for k, idx in params.items():
        opts = b["params"].get(k)
        if opts is None:
            return False, f"边界不允许调整 {k}", None
        if type(idx) is not int or not 0 <= idx < len(opts):
            return False, f"{k} 的取值编号须在 0–{len(opts) - 1}", None
        ov[k] = copy.deepcopy(opts[idx])
    ov["fw_agent"] = {"mode": "bounds", "risk_scale": float(rs), "pairs": list(pairs),
                      "applied_at": now.isoformat(timespec="seconds"),
                      **({"strategy_idea": ag["strategy_idea"]} if "strategy_idea" in ag else {})}
    if _strip(ov) == _strip(cur_overlay):
        return False, "变更后与当前配置相同", None
    return True, f"交易对 {len(pairs)} 个，风险 × {float(rs):g}" + (f"，参数 {sorted(params)}" if params else ""), ov


def plan_strategy(b: dict, name: str, state: dict, cur_overlay: dict, n_open: int, hold: bool, now: _dt.datetime,
                  strategies_dir: str | Path = STRATEGIES_DIR):
    """v2.68：返回 (可以, 原因, 新的叠加配置)。只能启用边界清单里、判定通过、代码哈希一致的策略；须空仓无挂单。"""
    why = _base(b, state, now, hold)
    if why:
        return False, why, None
    entry = b["strategies"].get(name) if isinstance(name, str) else None
    if entry is None:
        return False, "策略不在边界清单内", None
    if cur_overlay.get("strategy") == name:
        return False, "已在使用这个策略", None
    if n_open > 0:
        return False, "有持仓或挂单，不能换策略（须空仓）", None
    issue = verify_strategy(name, entry, strategies_dir)
    if issue:
        return False, issue, None
    ag = _agent(cur_overlay)
    if "pairs" not in ag:
        return False, "先用 tune 指定交易对（候选池的子集）", None
    ov = copy.deepcopy(cur_overlay)
    ov["strategy"] = name
    ov.pop("fw_router", None)                     # 路由挂的子策略属于原策略；需要时再用 tune 从允许的取值里选
    ov["fw_agent"] = {"mode": "bounds", "risk_scale": float(ag.get("risk_scale", 1.0)), "pairs": list(ag["pairs"]),
                      "strategy_idea": entry["idea"], "applied_at": now.isoformat(timespec="seconds")}
    lo, hi = b["risk_scale"]
    if not lo <= ov["fw_agent"]["risk_scale"] <= hi:
        return False, "当前风险系数不在边界内，先用 tune 调整", None
    return True, f"启用策略 {name}（想法 {entry['idea']}）", ov
