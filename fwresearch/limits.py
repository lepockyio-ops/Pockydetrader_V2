"""按导入的策略推导交易限制（v2.23）：读一次 freqtrade 回测结果，给出持仓数、杠杆、持仓时长、风险的实测分布，
以及在你给定的“可接受最大回撤”下的 fw_limits 候选值。

这里不替你决定风险偏好：
- 单笔风险（risk_per_trade）只在你给了 --max-dd-pct 时才计算：risk_per_trade = 你可接受的最大回撤 ÷ 回测最大回撤（R）。
  回测最大回撤只是这段历史里出现过的，未来可能更大；工具不另加安全系数，要不要再打折由你决定。
- 其余项（同时持仓数、最长持仓、总在险风险）只给“在这段回测里从未被触发”的值，标注为“经数据验证（本次回测样本）”，
  样本外没有保证。
测量用的回测要让限制不起作用（research/limits-measure.json），否则测到的是限制本身。

用法：
  freqtrade backtesting -c <配置> -c research/limits-measure.json --strategy <策略> --timerange <区间> --export trades ...
  python -m fwresearch limits --backtest <结果 zip> [--max-dd-pct 10] [--out user_data/fw_limits.candidate.json]
"""
from __future__ import annotations

import json
import math
from pathlib import Path


def _plan_stop(tag) -> float | None:
    if not isinstance(tag, str) or not tag.startswith("fw|"):
        return None
    for part in tag[3:].split("|"):
        k, _, v = part.partition("=")
        if k == "s":
            try:
                x = float(v)
                return x if x > 0 else None
            except ValueError:
                return None
        if k == "u":
            break
    return None


def _q(s, q):
    s = [x for x in s if x is not None and x == x]
    if not s:
        return None
    s = sorted(s)
    return s[min(len(s) - 1, max(0, math.ceil(q * len(s)) - 1))]


def analyze(trades, starting_balance: float, max_dd_pct: float | None = None) -> dict:
    """trades：freqtrade load_backtest_data 的 DataFrame。返回实测指标与候选 fw_limits。"""
    t = trades.sort_values("open_date").reset_index(drop=True)
    n = len(t)
    if n == 0:
        return {"n": 0, "note": "回测没有交易，无法推导"}
    stop = [_plan_stop(x) for x in t["enter_tag"]]
    risk = [float(a) * abs(float(o) - s) if s else None for a, o, s in zip(t["amount"], t["open_rate"], stop)]
    R = [float(p) / r if r else None for p, r in zip(t["profit_abs"], risk)]
    stop_pct = [abs(float(o) - s) / float(o) * 100 if s else None for o, s in zip(t["open_rate"], stop)]
    notional_frac = [float(a) * float(o) / starting_balance for a, o in zip(t["amount"], t["open_rate"])]
    hold_d = [(c - o).total_seconds() / 86400 for o, c in zip(t["open_date"], t["close_date"])]
    # 同时持仓数（开仓 +1、平仓 −1，同一时刻先平后开）
    ev = sorted([(o, 1) for o in t["open_date"]] + [(c, -1) for c in t["close_date"]], key=lambda x: (x[0], x[1]))
    cur = peak = 0
    for _, d in ev:
        cur += d
        peak = max(peak, cur)
    # R 序列的最大回撤（按平仓时间）与最长连亏
    rr = [r for _, r in sorted(zip(t["close_date"], R), key=lambda x: x[0]) if r is not None]
    eq = hi = dd = 0.0
    streak = worst = 0
    for r in rr:
        eq += r
        hi = max(hi, eq)
        dd = max(dd, hi - eq)
        streak = streak + 1 if r < 0 else 0
        worst = max(worst, streak)
    lev = [float(x) for x in t["leverage"]]
    res = {
        "n": n, "from": str(t["open_date"].min()), "to": str(t["close_date"].max()),
        "r_known": len(rr), "total_R": round(sum(rr), 2), "max_drawdown_R": round(dd, 2), "max_losing_streak": worst,
        "peak_concurrent_positions": peak,
        "stop_pct": {"p5": _q(stop_pct, 0.05), "median": _q(stop_pct, 0.5), "p95": _q(stop_pct, 0.95)},
        "leverage_used": {"median": _q(lev, 0.5), "max": max(lev)},
        "notional_per_equity_at_measure_risk": {"median": _q(notional_frac, 0.5), "max": max(notional_frac)},
        "hold_days": {"median": round(_q(hold_d, 0.5), 2), "p95": round(_q(hold_d, 0.95), 2), "max": round(max(hold_d), 2)},
        "labels": {"实测项": "经数据验证（本次回测样本，样本外没有保证）"},
    }
    cand = {"risk_per_trade": None, "max_open_risk": None, "corr_threshold": None,
            "max_hold_days": math.ceil(max(hold_d))}
    notes = ["max_hold_days：回测里最长一笔持仓向上取整，设得更短会提前平掉回测里存在的交易、改变策略结果；null 表示不限",
             "corr_threshold：工具不推导，保持关闭（null）；要启用请自己设定并重新回测",
             f"同时持仓数：回测峰值 {peak} 笔；框架默认不限，只由总在险风险约束"]
    if max_dd_pct:
        if dd <= 0:
            notes.append("回测没有回撤（R），无法按最大回撤推导单笔风险")
        else:
            rpt = max_dd_pct / 100 / dd
            cand["risk_per_trade"] = round(rpt, 5)
            cand["max_open_risk"] = round(rpt * max(peak, 1), 5)
            notes.append(f"risk_per_trade = 你的可接受最大回撤 {max_dd_pct}% ÷ 回测最大回撤 {dd:.2f}R（用户设定 + 本次回测样本；"
                         "历史最大回撤是下限，未来可能更大）")
            notes.append(f"max_open_risk = 单笔风险 × 回测同时持仓峰值 {peak}（这段回测里从未触发）")
            if dd < 5 or len(rr) < 30:
                notes.append(f"样本少（{len(rr)} 笔已知 R）或回撤很小：按它推导的单笔风险可能过大，建议补充更长回测再定")
            res["at_candidate_risk"] = {"notional_per_equity_max": round(max(notional_frac) * rpt / MEASURE_RISK, 4),
                                        "total_notional_at_peak_est": round(max(notional_frac) * rpt / MEASURE_RISK * peak, 4)}
    else:
        notes.append("没有给 --max-dd-pct：单笔风险与总在险风险不推导（风险偏好由你决定）")
    res["candidate_fw_limits"] = cand
    res["notes"] = notes
    return res


MEASURE_RISK = 0.001        # research/limits-measure.json 的单笔风险（只用于测量；名义价值随单笔风险线性放大）


def main(backtest: str, max_dd_pct: float | None, out: str | None) -> dict:
    from freqtrade.data.btanalysis import load_backtest_data, load_backtest_stats

    trades = load_backtest_data(Path(backtest))
    stats = load_backtest_stats(Path(backtest))
    s = list(stats["strategy"].values())[0]
    res = analyze(trades, float(s.get("starting_balance") or 0) or 1.0, max_dd_pct)
    res["strategy"] = list(stats["strategy"].keys())[0]
    if out:
        Path(out).write_text(json.dumps({"fw_limits": {"_说明": "fwresearch limits 生成的候选值，见同名 .report.json；"
                                                       "启用前由你审核，并用它重新回测", **res["candidate_fw_limits"]}},
                                        ensure_ascii=False, indent=2), "utf-8")
        Path(out).with_suffix(".report.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), "utf-8")
    return res
