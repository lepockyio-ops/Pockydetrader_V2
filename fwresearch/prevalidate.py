"""预验证关卡（v2.75）：组合回测之前，先看策略是不是“在噪声里也能赚钱”或“只在一个参数点上赚钱”。

三项检查（用户决定 2026-12-21，按推荐）：
- mcpt：蒙特卡洛排列检验（Masters 的 K 线打乱法）。把开发段每个交易对的 K 线打乱（K 线内部形状与跳空分别打乱，
  保留收益分布、破坏时间结构），重跑回测 n 次；真实盈亏不比打乱后好的比例就是 p 值。
- plateau：参数平原。以策略当前参数为中心，每个参数各往上、往下挪一步（默认 ±20%，示例值），其余参数不动；
  邻居的盈亏要接近中心、且大多为正，说明不是“孤峰”。
- walk_forward：滚动前推。把开发段按时间切成 n 段；第 k 段用“前 k−1 段里累计最好的那组参数”（只看过去），
  记下它在第 k 段的盈亏。没有参数网格时退化为中心参数的分段一致性。

只用开发段（样本外起点之前）的数据：打乱的数据目录里根本不放样本外的 K 线。
阈值：用户写进 user_data/fw_prevalidate.json 之后才是“关卡”（不通过时命令返回非零）；
没有这个文件时用下面的示例值，只出报告、不拦截。agent 不写这个文件。
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

THRESHOLDS_FILE = Path("user_data/fw_prevalidate.json")
EXAMPLE = {                                       # 示例值（用户 2026-12-21 采纳推荐：填好前只报告不拦截）
    "mcpt": {"n_perm": 100, "max_p": 0.05},
    "plateau": {"step_pct": 0.2, "min_neighbor_ratio": 0.5, "min_positive_share": 0.75},
    "walk_forward": {"n_windows": 5, "min_positive_share": 0.6},
}
CHECKS = ("mcpt", "plateau", "walk_forward")
PASS, FAIL, INSUFFICIENT, SKIPPED = "通过", "不通过", "证据不足", "未运行"


# ------------------------------------------------------------------ 阈值
def load_thresholds(path: str | Path = THRESHOLDS_FILE) -> dict[str, Any]:
    """返回 {"values", "enforce", "label", "path"}。文件存在 = 用户设定（关卡）；不存在 = 示例值（只报告）。"""
    p = Path(path)
    if not p.exists():
        return {"values": json.loads(json.dumps(EXAMPLE)), "enforce": False, "path": str(p),
                "label": "示例值（阈值文件不存在：只出报告，不拦截）"}
    raw = json.loads(p.read_text("utf-8"))
    vals = check_thresholds(raw)
    return {"values": vals, "enforce": True, "path": str(p),
            "label": f"用户设定（{p}{'，' + str(raw.get('set_at')) if raw.get('set_at') else ''}）"}


def check_thresholds(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("预验证阈值文件必须是 JSON 对象")
    out = {}
    for sec, keys in EXAMPLE.items():
        d = raw.get(sec)
        if not isinstance(d, dict) or set(d) != set(keys):
            raise ValueError(f"预验证阈值 {sec} 必须正好包含 {sorted(keys)}")
        for k, v in d.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"预验证阈值 {sec}.{k} 必须是数字")
        if not 10 <= d.get("n_perm", 10) <= 10000 or not 2 <= d.get("n_windows", 2) <= 20:
            raise ValueError("n_perm 须在 10–10000，n_windows 须在 2–20")
        for k in ("max_p", "min_positive_share", "step_pct", "min_neighbor_ratio"):
            if k in d and not 0 < d[k] <= 1:
                raise ValueError(f"预验证阈值 {sec}.{k} 须在 (0, 1]")
        out[sec] = {k: (int(v) if k in ("n_perm", "n_windows") else float(v)) for k, v in d.items()}
    return out


# ------------------------------------------------------------------ MCPT：K 线打乱
def permute_bars(df: pd.DataFrame, rng: np.random.Generator, start: int = 1) -> pd.DataFrame:
    """Masters 的 K 线打乱：对数价格下，把“开盘相对上一根收盘的跳空”和“K 线内部（高、低、收相对开盘）”分别打乱。
    第 start 根之前（含第一根）不动，所以价格起点相同；收益分布、K 线形状、成交量随 K 线一起保留，时间顺序被破坏。"""
    out = df.copy()
    n = len(df)
    if n - start < 3:
        return out
    lo_, hi_, op, cl = (np.log(df[c].to_numpy(float)) for c in ("low", "high", "open", "close"))
    gap = op[start:] - cl[start - 1:-1]
    r_h, r_l, r_c = hi_[start:] - op[start:], lo_[start:] - op[start:], cl[start:] - op[start:]
    m = n - start
    p_in = rng.permutation(m)                      # K 线内部（含成交量）一起打乱
    p_gap = rng.permutation(m)                     # 跳空单独打乱
    r_h, r_l, r_c = r_h[p_in], r_l[p_in], r_c[p_in]
    gap = gap[p_gap]
    new_o, new_c = np.empty(m), np.empty(m)
    prev = cl[start - 1]
    for i in range(m):
        new_o[i] = prev + gap[i]
        new_c[i] = new_o[i] + r_c[i]
        prev = new_c[i]
    out.loc[out.index[start:], "open"] = np.exp(new_o)
    out.loc[out.index[start:], "close"] = np.exp(new_c)
    out.loc[out.index[start:], "high"] = np.exp(new_o + r_h)
    out.loc[out.index[start:], "low"] = np.exp(new_o + r_l)
    if "volume" in out:
        out.loc[out.index[start:], "volume"] = df["volume"].to_numpy()[start:][p_in]
    return out


def resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """把打乱后的基础周期 K 线合成更长周期（保证日线等信息周期与基础周期一致）。df 有 date 列（UTC）。"""
    g = df.set_index("date").resample(rule, label="left", closed="left")
    out = pd.DataFrame({"open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(), "close": g["close"].last(),
                        "volume": g["volume"].sum()}).dropna(subset=["open", "close"])
    return out.reset_index()


def mcpt_check(real: float | None, perms: list[float], th: dict) -> dict[str, Any]:
    """p = (1 + 打乱后盈亏 ≥ 真实盈亏的次数) / (1 + 次数)。"""
    vals = [float(x) for x in perms if x is not None and math.isfinite(x)]
    if real is None or not math.isfinite(real):
        return {"status": INSUFFICIENT, "reason": "真实回测没有结果"}
    if len(vals) < th["n_perm"]:
        return {"status": INSUFFICIENT, "reason": f"只完成 {len(vals)} / {th['n_perm']} 次打乱", "n_done": len(vals),
                "real": round(real, 4)}
    k = sum(v >= real for v in vals)
    p = (1 + k) / (1 + len(vals))
    return {"status": PASS if p <= th["max_p"] else FAIL, "p_value": round(p, 4), "real": round(real, 4),
            "n_perm": len(vals), "perm_median": round(float(np.median(vals)), 4),
            "perm_p95": round(float(np.quantile(vals, 0.95)), 4), "max_p": th["max_p"]}


# ------------------------------------------------------------------ 参数平原
def plateau_points(spec: dict, step_pct: float, keys: list[str] | None = None) -> list[dict]:
    """中心（{}）+ 每个数值参数上下各一步。整数参数至少挪 1；越过声明的范围就不要那一侧。"""
    pts: list[dict] = [{}]
    for k, d in spec.items():
        if "choices" in d or (keys and k not in keys):
            continue
        base, t = d["base"], d.get("type", float)
        is_int = t is int or t == "int"
        if isinstance(base, bool) or not isinstance(base, (int, float)):
            continue
        step = abs(base) * step_pct
        for sign in (-1, 1):
            if is_int:
                v = int(base + sign * max(1, round(step)))
            else:
                v = round(base + sign * (step if step > 0 else step_pct), 10)
            if d.get("min", -math.inf) <= v <= d.get("max", math.inf) and v != base:
                pts.append({k: v})
    return pts


def plateau_check(results: list[dict], th: dict) -> dict[str, Any]:
    """results：[{"params": {}, "pnl": 数, "status": "ok"}, …]，第一项为中心。"""
    if not results or results[0].get("status") != "ok":
        return {"status": INSUFFICIENT, "reason": "中心参数没有回测结果"}
    center = float(results[0]["pnl"])
    nb = [r for r in results[1:] if r.get("status") == "ok"]
    failed = [r["params"] for r in results[1:] if r.get("status") != "ok"]
    if not nb:
        return {"status": INSUFFICIENT, "reason": "没有可比较的邻居参数（策略没有声明数值型 regime_params，或回测失败）",
                "center": round(center, 4), "failed": failed}
    pos = sum(float(r["pnl"]) > 0 for r in nb) / len(nb)
    ratio = min(float(r["pnl"]) for r in nb) / center if center > 0 else None
    ok = center > 0 and ratio is not None and ratio >= th["min_neighbor_ratio"] and pos >= th["min_positive_share"]
    worst = min(nb, key=lambda r: float(r["pnl"]))
    return {"status": INSUFFICIENT if failed else (PASS if ok else FAIL), "center": round(center, 4),
            "neighbors": [{"params": r["params"], "pnl": round(float(r["pnl"]), 4)} for r in nb],
            "worst": {"params": worst["params"], "pnl": round(float(worst["pnl"]), 4)},
            "min_neighbor_ratio": None if ratio is None else round(ratio, 4), "positive_share": round(pos, 4),
            "failed": failed, "thresholds": th,
            **({"reason": "中心参数本身不赚钱"} if center <= 0 else {}),
            **({"reason": f"{len(failed)} 组邻居参数回测失败"} if failed else {})}


# ------------------------------------------------------------------ 滚动前推
def _window_pnl(trades: pd.DataFrame, edges: pd.DatetimeIndex) -> np.ndarray:
    t = pd.to_datetime(trades["time"], utc=True) if len(trades) else pd.Series([], dtype="datetime64[ns, UTC]")
    pnl = trades["pnl"].astype(float).to_numpy() if len(trades) else np.array([])
    out = np.zeros(len(edges) - 1)
    for i in range(len(edges) - 1):
        m = ((t >= edges[i]) & (t < edges[i + 1])).to_numpy() if len(trades) else np.array([], bool)
        out[i] = pnl[m].sum() if m.any() else 0.0
    return out


def walk_forward_check(trades_by_point: dict[str, pd.DataFrame], center: str, start, end, th: dict) -> dict[str, Any]:
    """按时间切 n 段；有多组参数时第 k 段用前 k−1 段累计最好的参数（锚定），只用中心时看分段一致性。"""
    n = th["n_windows"]
    if center not in trades_by_point:
        return {"status": INSUFFICIENT, "reason": "中心参数没有逐笔记录"}
    s, e = pd.Timestamp(start, tz="UTC") if pd.Timestamp(start).tzinfo is None else pd.Timestamp(start), \
        pd.Timestamp(end, tz="UTC") if pd.Timestamp(end).tzinfo is None else pd.Timestamp(end)
    edges = pd.DatetimeIndex(pd.date_range(s, e, periods=n + 1))
    per = {k: _window_pnl(v, edges) for k, v in trades_by_point.items()}
    if len(per) == 1:
        w = per[center]
        share = float((w > 0).mean())
        return {"status": PASS if share >= th["min_positive_share"] else FAIL, "kind": "分段一致性（只有中心参数）",
                "windows": [round(x, 4) for x in w], "positive_share": round(share, 4), "thresholds": th}
    chosen, oos = [], []
    for k in range(1, n):
        past = {p: v[:k].sum() for p, v in per.items()}
        best = max(sorted(past), key=lambda p: past[p])
        chosen.append(best)
        oos.append(float(per[best][k]))
    share = float(np.mean([x > 0 for x in oos]))
    total = float(np.sum(oos))
    ok = total > 0 and share >= th["min_positive_share"]
    return {"status": PASS if ok else FAIL, "kind": "锚定滚动前推（每段用此前累计最好的参数）",
            "oos_windows": [round(x, 4) for x in oos], "chosen": chosen, "oos_total": round(total, 4),
            "positive_share": round(share, 4), "center_windows": [round(x, 4) for x in per[center]],
            "switches": int(sum(a != b for a, b in zip(chosen, chosen[1:]))), "thresholds": th,
            **({"reason": "前推段合计不赚钱"} if total <= 0 else {})}


# ------------------------------------------------------------------ 汇总与报告
def overall(checks: dict[str, dict], enforce: bool) -> dict[str, Any]:
    st = {k: (v or {}).get("status", SKIPPED) for k, v in checks.items()}
    failed = [k for k, v in st.items() if v == FAIL]
    missing = [k for k, v in st.items() if v in (INSUFFICIENT, SKIPPED)]
    verdict = FAIL if failed else (INSUFFICIENT if missing else PASS)
    return {"verdict": verdict, "failed": failed, "missing": missing, "enforce": enforce,
            "blocks": bool(enforce and verdict != PASS),
            "mode": "关卡（阈值由用户设定）" if enforce else "仅报告（阈值未由用户设定，不拦截）"}


def prevalidate_md(res: dict[str, Any]) -> str:
    o = res["overall"]
    lines = ["# 预验证报告（程序生成）", "",
             f"- 想法：{res.get('idea')}；策略：{res.get('strategy')}；开发段 {res.get('timerange')}（样本外起点 {res.get('holdout_start')} 之后的数据不使用）",
             f"- 结论：**{o['verdict']}**；模式：{o['mode']}" + (f"；不通过：{', '.join(o['failed'])}" if o["failed"] else "")
             + (f"；缺：{', '.join(o['missing'])}" if o["missing"] else ""),
             f"- 阈值：{res['thresholds']['label']}", f"- 版本指纹：{res.get('fingerprint')}", ""]
    names = {"mcpt": "蒙特卡洛排列检验（K 线打乱重跑回测）", "plateau": "参数平原", "walk_forward": "滚动前推"}
    for k in CHECKS:
        c = res["checks"].get(k) or {"status": SKIPPED}
        lines += [f"## {names[k]}：{c.get('status')}", ""]
        if c.get("reason"):
            lines.append(f"- 原因：{c['reason']}")
        for kk, vv in c.items():
            if kk in ("status", "reason", "thresholds"):
                continue
            lines.append(f"- {kk}：{json.dumps(vv, ensure_ascii=False, default=str)}")
        lines.append("")
    lines += ["## 怎么读", "",
              "- 预验证只回答“是不是噪声、是不是孤峰、换个时间段还行不行”，不代替上线判定（research verdict）。",
              "- MCPT 的打乱数据只有基础周期（更长周期由它合成），不用更细的成交周期；资金费率用原始数据。",
              "  每个交易对各自打乱，币与币之间的相关被破坏，按 β 折算的同方向敞口限制在打乱数据上会更宽松。",
              "- 参数平原和滚动前推的每组参数都是一次尝试，已记入想法登记簿，会提高上线判定的尝试次数（更保守）。",
              "- 不要为了通过而改阈值、挑时间段或删参数；不通过就如实记录。"]
    return "\n".join(lines) + "\n"
