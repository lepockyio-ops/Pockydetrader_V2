"""AI 因子交易员的评估（v2.106，`s03ft ai report`）。规格见 docs/AI_FACTOR.md。

登记的 12 周没结束时只给进度，不算盈亏和打分好坏，避免看着结果中途改规则或提前停。
结束并再过 7 天后计算一次，写进 result.json，之后只读这份结果。两条都满足才算通过：
  1. 模拟盘在这 12 周里开的单，扣手续费和资金费率后合计赚钱（没平的按结束时价格计）；
  2. LLM 打分和之后 7 天涨跌的排序相关，平均高于“只按因子总分排名”，并且差值的单侧 80% 下限大于 0。
"""
from __future__ import annotations

import json
import random
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

from s03ft import ai

ROUNDS = 5000                     # 重抽样次数
BLOCK = 7                         # 相邻几天的 7 天涨跌互相重叠，所以整周整周地抽


def rank_corr(x: list, y: list) -> float:
    """排序相关系数。有一边全部相同 = 没有看法，记 0。"""
    try:
        return statistics.correlation(x, y, method="ranked")
    except statistics.StatisticsError:
        return 0.0


def lower_bound(diff: list[float], conf: float, rounds: int = ROUNDS) -> float:
    """平均差值的单侧下限：按周整块重抽样（首尾相接），取 1 − conf 分位。"""
    n, rng, means = len(diff), random.Random(20270101), []
    for _ in range(rounds):
        x = []
        while len(x) < n:
            s = rng.randrange(n)
            x += [diff[(s + i) % n] for i in range(BLOCK)]
        means.append(sum(x[:n]) / n)
    return sorted(means)[int((1 - conf) * rounds)]


def load_days(p: ai.Paths, reg: dict) -> list[dict]:
    """登记期内、用同一份登记写出的决定。"""
    out, want = [], ai.sha(reg)
    for f in sorted(p.days.glob("*.json")):
        d = json.loads(f.read_text("utf-8"))
        if not d["trial"] and reg["start"] <= d["day"] < reg["end"] and d["register_sha256"] == want:
            out.append(d)
    return out


def models(days: list[dict]) -> dict[str, int]:
    """{实际做判断的模型: 有效回答次数}。做判断的是子 agent，查不到它时算主 agent 的。"""
    n: dict[str, int] = {}
    for d in days:
        for v in d["votes"]:
            if v["ok"]:
                m = v.get("models") or {}
                k = " + ".join(m.get("sub") or m.get("main") or ["未知"])
                n[k] = n.get(k, 0) + 1
    return dict(sorted(n.items(), key=lambda x: -x[1]))


def progress(days: list[dict], trades: list[dict], reg: dict, now: datetime) -> dict:
    """只有次数，没有盈亏。agreement：同一天几次回答之间打分的平均排序相关，越高说明 LLM 越稳定。"""
    start, end = (datetime.strptime(reg[k], "%Y-%m-%d").replace(tzinfo=timezone.utc) for k in ("start", "end"))
    passed = max(0, min((now - start).days + (now >= start), (end - start).days))
    agree = []
    for d in days:
        v = [x["scores"] for x in d["votes"] if x["ok"]]
        agree += [rank_corr([a[c] for c in a], [b[c] for c in a]) for i, a in enumerate(v) for b in v[i + 1:]]
    return {"start": reg["start"], "end": reg["end"], "models": models(days), "total_days": (end - start).days, "passed_days": passed, "valid_days": len(days),
            "invalid_votes": sum(not x["ok"] for d in days for x in d["votes"]), "dropped_items": sum(len(x.get("dropped", [])) for d in days for x in d["votes"]),
            "open_decisions": sum(len(d["open"]) for d in days), "close_decisions": sum(len(d["close"]) for d in days), "trades": len(trades),
            "agreement": round(statistics.fmean(agree), 2) if agree else None}


def window_trades(p: ai.Paths, reg: dict) -> list[dict]:
    """登记期内的决定所开的单（按决定编号里的日期）。"""
    a, b = reg["start"].replace("-", ""), reg["end"].replace("-", "")
    return [t for t in ai.trades(p.db) if a <= t["id"].split("-")[1] < b]


def score_days(days: list[dict], closes: dict, horizon: int) -> list[dict]:
    """每天一行：LLM 打分、因子总分各自和之后 horizon 天涨跌的排序相关。closes：{币: {日期: 那天 00:00 UTC 的价格}}。"""
    out = []
    for d in days:
        later = (datetime.strptime(d["day"], "%Y-%m-%d") + timedelta(days=horizon)).strftime("%Y-%m-%d")
        rows = [(d["scores"][r["coin"]], r["total"], closes[r["coin"]][later] / closes[r["coin"]][d["day"]] - 1) for r in d["input"]["coins"]
                if r["in_pool"] and r["total"] is not None and {d["day"], later} <= set(closes.get(r["coin"], ()))]
        if len(rows) >= 10:
            llm, fac, ret = zip(*rows)
            out.append({"day": d["day"], "coins": len(rows), "llm": rank_corr(llm, ret), "factor": rank_corr(fac, ret)})
    return out


def net_profit(trades: list[dict], closes: dict, end: str) -> float:
    """扣成本后的合计盈亏（USDT）。结束时还没平的，按结束时的价格算，并扣掉平仓手续费。"""
    stop, total = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=timezone.utc), 0.0
    for t in trades:
        if t["close_date"] is not None and t["close_date"] < stop:
            total += t["close_profit_abs"]
            continue
        px = closes[t["coin"]][end]
        fee = t["amount"] * (t["open_rate"] * (t["fee_open"] or 0) + px * (t["fee_close"] or 0))
        total += t["side"] * (px - t["open_rate"]) * t["amount"] - fee + (t["funding_fees"] or 0)
    return total


def judge(days: list[dict], trades: list[dict], closes: dict, reg: dict) -> dict:
    j = reg["rules"]["judge"]
    rows = score_days(days, closes, j["horizon_days"])
    total = j["weeks"] * 7
    out = {"scored_days": len(rows), "need_days": round(j["min_days"] * total), "trades": len(trades), "days": rows}
    if len(rows) < j["min_days"] * total:
        return {**out, "verdict": "数据不足", "why": f"有效 {len(rows)} 天，少于 {out['need_days']} 天，不能判断，按没有通过处理"}
    diff = [r["llm"] - r["factor"] for r in rows]
    net, low = net_profit(trades, closes, reg["end"]), lower_bound(diff, j["lower_bound"])
    out |= {"net_usdt": round(net, 2), "llm_corr": round(statistics.fmean(r["llm"] for r in rows), 4), "factor_corr": round(statistics.fmean(r["factor"] for r in rows), 4),
            "diff": round(statistics.fmean(diff), 4), "diff_low": round(low, 4), "profit_ok": net > 0, "better_ok": low > 0}
    return {**out, "verdict": "通过" if out["profit_ok"] and out["better_ok"] else "没有通过"}


def fetch_closes(coins: set[str], now: datetime) -> dict:
    """{币: {日期: 那天 00:00 UTC 的价格}}：D 日 00:00 的价格 = D−1 日线的收盘。"""
    todo = sorted(coins)
    got = ai._each(lambda c: ai.candles(c, now, last_only=False), todo, 15)
    return {c: {(t + timedelta(days=1)).strftime("%Y-%m-%d"): float(x) for t, x in f["close"].items()} for c, f in zip(todo, got) if f is not None}


def report(home: Path, now: datetime | None = None, closes=fetch_closes) -> dict:
    p, now = ai.Paths(home), now or datetime.now(timezone.utc)
    reg = ai.registration(p)
    if reg is None:
        return {"ok": True, "status": "unregistered", "trial_days": len(list(p.days.glob("*.json")))}
    if p.result.exists():
        return {"ok": True, "status": "done", **json.loads(p.result.read_text("utf-8"))}
    days, trades = load_days(p, reg), window_trades(p, reg)
    out = {"ok": True, "status": "running", "changed": ai.changed(p, reg), "progress": progress(days, trades, reg, now)}
    ready = datetime.strptime(reg["end"], "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=reg["rules"]["judge"]["horizon_days"])
    out["judge_from"] = ready.strftime("%Y-%m-%d")
    if now < ready:
        return out
    if out["changed"]:
        raise RuntimeError(f"登记之后这些文件有改动，不能判断：{out['changed']}。恢复原文件后再运行")
    coins = {r["coin"] for d in days for r in d["input"]["coins"]} | {t["coin"] for t in trades}
    px = closes(coins, now)
    lost = sorted(c for c in coins if c not in px)
    need = {t["coin"] for t in trades if t["close_date"] is None or t["close_date"].strftime("%Y-%m-%d") >= reg["end"]}
    if need & set(lost) or len(lost) > 0.1 * len(coins):
        raise RuntimeError(f"取不到这些币的日线：{lost}，稍后重试，还没有做判断")
    body = {"progress": out["progress"], "result": {**judge(days, trades, px, reg), "no_data": lost}, "judged": now.isoformat(), "register_sha256": ai.sha(reg)}
    ai.write_json(p.result, body, new=True)
    return {"ok": True, "status": "done", **body}


def text(r: dict) -> str:
    if r["status"] == "unregistered":
        return f"还没有登记正式测试。已有 {r['trial_days']} 天试运行，不计入测试"
    g = r["progress"]
    out = [f"测试 {g['start']} 至 {g['end']}（UTC）",
           "实际用的模型（agent 自己选）：" + ("、".join(f"{k} {n} 次" for k, n in g["models"].items()) or "还没有记录"),
           f"已过 {g['passed_days']} / {g['total_days']} 天，有效 {g['valid_days']} 天；开仓决定 {g['open_decisions']} 个，平仓决定 {g['close_decisions']} 个，实际成交 {g['trades']} 笔",
           f"无效回答 {g['invalid_votes']} 次，去掉的单条 {g['dropped_items']} 条；几次回答的一致程度 {'-' if g['agreement'] is None else g['agreement']}（1 = 完全一致）"]
    if r["status"] == "running":
        if r["changed"]:
            out.append(f"注意：登记后有文件改动，每天的决定已停止：{r['changed']}")
        return "\n".join([*out, f"{r['judge_from']} 起给出唯一一次判断，在那之前不显示盈亏"])
    j = r["result"]
    if "why" in j:
        return "\n".join([*out, f"结论：{j['verdict']}。{j['why']}"])
    return "\n".join([*out, f"扣成本后盈亏 {j['net_usdt']:+.2f} USDT：{'满足' if j['profit_ok'] else '不满足'}",
                      f"和之后涨跌的排序相关：LLM {j['llm_corr']:+.4f}，只按因子 {j['factor_corr']:+.4f}，差 {j['diff']:+.4f}，下限 {j['diff_low']:+.4f}：{'满足' if j['better_ok'] else '不满足'}",
                      f"结论：{j['verdict']}"])
