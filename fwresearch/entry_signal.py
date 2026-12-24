"""单独检验入场信号（v2.94，用户决定 2026-12-24）：只看入场时机，不看止损、止盈、仓位和手续费。

问题：信号出现后 1、3、7、14 天（示例值）的涨跌，是不是比“同一个币、同一个方向、同一段数据里随便挑个时间入场”更好？

- 入场价 = 信号 K 线的下一根开盘价；连续多根都有信号时只算第一根。
- 每个信号的收益减去同币、同方向在整段样本内的平均收益，得到超额收益。行情本来就在涨的部分因此被扣掉。
- 随机对照：把全部信号整体循环平移一段随机时间，所有币用同一个平移量。信号的聚集、币与币同涨同跌都保留，
  所以一波行情里连着出现的信号不会被当成很多个独立证据。
- 一次看多个持有时间，用最大统计量法校正（同一次平移算出全部持有时间，和其中偏离最大的比）。

为什么不和“同一个月”比：突破类信号出现在上涨之后，同月里更早的时间点吃到了这段上涨，信号却吃不到，
于是毫无预测力的突破信号会被误判成“差于随机”，抄底类信号则被误判成“优于随机”。拉长到整段后这个偏差很小。

只报告，不参与上线判定。“先检验信号、再写完整策略”的思路参考 jesse（MIT）的 rule significance testing，代码自写，见 NOTICE.md。
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

HORIZONS = (1, 3, 7, 14)         # 示例值：入场后多少天
MIN_SIGNALS = 30                 # 示例值：少于这么多次入场不下结论
MIN_MONTHS = 12                  # 示例值：信号分布少于这么多个月不下结论
MIN_PAIR_DAYS = 180              # 示例值：数据比这短的币不参与（样本短时上面的偏差仍然明显）
N_PERM = 2000
MAX_P = 0.05                     # 示例值
BETTER, WORSE, UNCLEAR, INSUFFICIENT = "优于随机入场", "差于随机入场", "分不出高下", "样本不足"


def _starts(on: np.ndarray) -> np.ndarray:
    return on & ~np.r_[False, on[:-1]]


def _panel(signals: dict[str, pd.DataFrame], step: pd.Timedelta, horizons):
    """各币对齐到同一条时间轴。返回 (入场时间轴, {币: (方向, {持有天数: 收益})})。"""
    frames = {p: d.assign(date=pd.to_datetime(d["date"], utc=True)).drop_duplicates("date").set_index("date").sort_index()
              for p, d in signals.items() if len(d)}
    if not frames:
        return None, {}
    grid = pd.date_range(min(f.index[0] for f in frames.values()), max(f.index[-1] for f in frames.values()), freq=step)
    out = {}
    for p, f in frames.items():
        f = f.reindex(grid)
        long, short = (_starts(f[c].fillna(0).to_numpy(float) == 1) for c in ("enter_long", "enter_short"))
        side = np.where(long & ~short, 1, np.where(short & ~long, -1, 0))
        px = f["open"].to_numpy(float)
        entry = np.r_[px[1:], np.nan]                              # 下标 = 信号 K 线，成交在下一根开盘
        fwd = {}
        for h in horizons:
            k = int(round(pd.Timedelta(days=h) / step))
            if k < 1:
                raise ValueError(f"持有 {h} 天短于一根 K 线")
            later = np.full(len(px), np.nan)
            if k < len(entry):
                later[:-k] = entry[k:]
            fwd[h] = later / entry - 1
        out[p] = (side, fwd)
    return grid + step, out


def entry_signal_test(signals: dict[str, pd.DataFrame], step, horizons=HORIZONS, n_perm: int = N_PERM,
                      max_p: float = MAX_P, seed: int = 42) -> dict[str, Any]:
    """signals：{交易对: DataFrame(date, open, enter_long, enter_short)}；step：K 线周期。"""
    step, horizons = pd.Timedelta(step), tuple(horizons)
    when, panel = _panel(signals, step, horizons)
    if when is None:
        return {"status": INSUFFICIENT, "reason": "没有数据", "horizons": {}}
    month = (when.year * 12 + when.month).to_numpy()
    size, nh = len(when), len(horizons)
    shifts = np.r_[0, np.random.default_rng(seed).integers(1, max(size, 2), n_perm)]     # 第 0 个是真实位置
    total, valid = np.zeros((n_perm + 1, nh)), np.zeros((n_perm + 1, nh))
    picks = {h: [] for h in horizons}                              # (方向, 原始收益, 超额收益)
    n_side, months, used, short_history = {1: 0, -1: 0}, set(), 0, []
    for pair, (side, fwd) in panel.items():
        idx = np.flatnonzero(side)
        if not len(idx):
            continue
        if np.isfinite(fwd[horizons[0]]).sum() * step < pd.Timedelta(days=MIN_PAIR_DAYS):
            short_history.append(pair)
            continue
        used += 1
        d = side[idx].astype(float)
        n_side[1] += int((d > 0).sum())
        n_side[-1] += int((d < 0).sum())
        months |= set(month[idx].tolist())
        at = (idx[None, :] + shifts[:, None]) % size
        for j, h in enumerate(horizons):
            r = fwd[h]
            ok = np.isfinite(r)
            if not ok.any():
                continue
            ex = np.where(ok, r - r[ok].mean(), 0.0)
            total[:, j] += (ex[at] * d).sum(axis=1)
            valid[:, j] += ok[at].sum(axis=1)
            keep = ok[idx]
            picks[h] += list(zip(d[keep], (d * r[idx])[keep], (d * ex[idx])[keep]))
    obs, cnt, perm, pcnt = total[0], valid[0], total[1:], valid[1:]
    n = n_side[1] + n_side[-1]
    out: dict[str, Any] = {"n_signals": n, "n_long": n_side[1], "n_short": n_side[-1], "n_months": len(months),
                           "n_pairs": used, "short_history": short_history, "n_perm": n_perm, "max_p": max_p,
                           "range": [str(when[0]), str(when[-1])], "horizons": {}}
    enough = n >= MIN_SIGNALS and len(months) >= MIN_MONTHS
    if not enough:
        out["reason"] = f"{n} 次入场、{len(months)} 个月（至少 {MIN_SIGNALS} 次、{MIN_MONTHS} 个月，示例值）"
    mean = obs / np.maximum(cnt, 1)
    null = perm / np.maximum(pcnt, 1)
    sd = null.std(axis=0)
    usable = (cnt >= MIN_SIGNALS) & (sd > 0)
    center = null.mean(axis=0)
    z = np.where(usable, (mean - center) / np.where(sd > 0, sd, 1), 0.0)
    zn = np.where(usable, (null - center) / np.where(sd > 0, sd, 1), 0.0)
    worst = np.abs(zn).max(axis=1)
    for j, h in enumerate(horizons):
        rows = np.array(picks[h], float).reshape(-1, 3)
        res: dict[str, Any] = {"n": len(rows)}
        if len(rows):
            res.update(mean_return_pct=round(100 * rows[:, 1].mean(), 3), excess_pct=round(100 * rows[:, 2].mean(), 3),
                       win_rate=round(float((rows[:, 1] > 0).mean()), 3),
                       **{f"excess_{name}_pct": round(100 * rows[rows[:, 0] == d, 2].mean(), 3)
                          for d, name in ((1, "long"), (-1, "short")) if (rows[:, 0] == d).any()})
        if not enough or not usable[j]:
            res["status"] = INSUFFICIENT
        else:
            p = float((1 + (worst >= abs(z[j])).sum()) / (1 + n_perm))
            res.update(p_adj=round(p, 4), status=UNCLEAR if p > max_p else BETTER if z[j] > 0 else WORSE)
        out["horizons"][str(h)] = res
    got = [r["status"] for r in out["horizons"].values()]
    out["status"] = next((s for s in (BETTER, WORSE, UNCLEAR) if s in got), INSUFFICIENT)
    if BETTER in got and WORSE in got:
        out["status"] = "不同持有时间结论相反"
    return out


def entry_signal_md(res: dict[str, Any]) -> str:
    r = res["result"]
    lines = ["# 入场信号检验（程序生成，只报告、不影响判定）", "",
             f"- 想法：{res.get('idea')}；策略：{res.get('strategy')}",
             f"- 数据：{res.get('timerange')}（样本外起点 {res.get('holdout_start')} 之后的 K 线没有读取）",
             f"- 结论：**{r['status']}**" + (f"（{r['reason']}）" if r.get("reason") else "")]
    if "n_signals" in r:
        lines.append(f"- 入场 {r['n_signals']} 次（多 {r['n_long']}、空 {r['n_short']}），{r['n_pairs']} 个交易对，{r['n_months']} 个月")
    if r.get("short_history"):
        lines.append(f"- 数据不足 {MIN_PAIR_DAYS} 天、没有参与：{'、'.join(r['short_history'])}")
    lines += [f"- 版本指纹：{res.get('fingerprint')}", "",
              "| 持有 | 次数 | 平均收益 % | 比随机入场多 % | 多单 | 空单 | 校正后 p | 结果 |", "|---|---|---|---|---|---|---|---|"]
    for h, x in r["horizons"].items():
        lines.append(f"| {h} 天 | {x['n']} | " + " | ".join(
            str(x.get(k, "—")) for k in ("mean_return_pct", "excess_pct", "excess_long_pct", "excess_short_pct", "p_adj", "status")) + " |")
    lines += ["", "## 怎么读", "",
              "- 随机入场 = 同一个币、同一个方向，在这段数据里随便挑时间。“比随机入场多”才是入场时机的贡献。",
              "- 收益没有扣手续费、滑点和资金费。多出来的部分小于一次来回的成本，就没有用处。",
              "- “分不出高下”不等于信号无效，也可能是次数太少。",
              "- “优于随机入场”只说明时机有用，还要通过预验证、组合回测和上线判定。",
              "- 只在大行情阶段出现的信号也可能显得有用，要另看它在不同年份是否稳定（预验证的滚动前推）。",
              f"- {MIN_SIGNALS} 次、{MIN_MONTHS} 个月、p ≤ {r.get('max_p', MAX_P)} 和持有天数都是示例值。"]
    return "\n".join(lines) + "\n"
