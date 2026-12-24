"""v2.71 第二步（全权运营）评估报告：s03ft agent operator-report。只读监控日志和交易库，不改任何状态。

用户决定 2026-12-21（3 项均按建议）：
- 每次运营变更前后各取一段同样长的时间（不越过上一次、下一次变更和报告区间），比较已平仓交易的每笔 R、胜率、最大回撤（按 R 累计）。
  任一边少于 --min-trades 笔就写“样本不足”，不下结论。--min-trades 没有默认值，由你给出。
- “不做任何变更、维持你确认的配置”这个基准没有影子 bot，报告不自动回测：每次变更给出一条用基准配置回测变更后那段时间的命令，
  由验收的 agent 按手册运行后对照。
- 统计代理拒绝（原因）、自动回退（原因）；每次变更列出唤醒编号、理由、依据、置信度、变更内容、生效配置的哈希。
默认策略的交易来自默认 bot 交易库；分配（allocate）的变更另看交易计划（AgentPlan）交易库。R 口径同 v2.65：净盈亏 / fw_init_risk。
平仓时间落在窗口内的交易计入该窗口，所以变更后的窗口可能包含变更前开的仓（报告里注明）。
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from s03ft import agent_report as AR

JOURNAL = Path("/var/lib/s03-ft/monitor/var/alerts.jsonl")
LIVE_TRADES = Path("/var/lib/s03-ft-live/tradesv3.agent-live-testnet.sqlite")
SIDES = {"default": "默认策略", "plan": "交易计划", "live": "临场单"}
BASELINE = Path("/etc/s03/agent-baseline.json")
KINDS = ("agent_operate", "agent_operate_applied", "agent_operate_refused", "agent_operate_result",
         "agent_operate_rollback", "agent_rollback")


def _read_journal(path):
    out, bad = [], 0
    for line in Path(path).read_text("utf-8").splitlines():
        try:
            r = json.loads(line)
            if r.get("kind") in KINDS:
                r["_t"] = AR._utc(r["ts"])
                out.append(r)
        except (ValueError, KeyError, TypeError):
            bad += 1
    return sorted(out, key=lambda r: r["_t"]), bad


def _stats(rows, min_trades):
    s = AR._stats(rows)
    keep = {k: s.get(k) for k in ("n", "r_known", "mean_r", "win_rate", "max_drawdown_r")}
    keep["enough"] = (s.get("r_known") or 0) >= min_trades
    return keep


def _verdict(before, after):
    if not before["enough"] or not after["enough"]:
        return "样本不足"
    parts = []
    for k, name in (("mean_r", "平均 R"), ("win_rate", "胜率")):
        if before[k] is not None and after[k] is not None:
            parts.append(f"{name}{'上升' if after[k] > before[k] else '下降' if after[k] < before[k] else '持平'}")
    if before["max_drawdown_r"] is not None and after["max_drawdown_r"] is not None:
        d = after["max_drawdown_r"] - before["max_drawdown_r"]
        parts.append("最大回撤" + ("变大" if d > 0 else "变小" if d < 0 else "持平"))
    return "，".join(parts) + "（只是描述，不代表因果）"


def _ymd(t):
    return t.strftime("%Y%m%d")


def build(since, until, min_trades, journal=JOURNAL, control=AR.CONTROL, plan_trades=AR.TRADES, baseline=BASELINE, live_trades=LIVE_TRADES):
    if type(min_trades) is not int or min_trades <= 0:
        raise ValueError("--min-trades 须为正整数（由你给出，没有默认值）")
    s, u = AR._day(since), AR._day(until)
    if u <= s:
        raise ValueError("结束日期须晚于开始日期")
    recs, bad = _read_journal(journal)
    req = {r.get("decision_id"): r for r in recs if r["kind"] == "agent_operate"}
    applied = [r for r in recs if r["kind"] == "agent_operate_applied"]
    results = {r.get("decision_id"): r for r in recs if r["kind"] == "agent_operate_result"}
    rolled = {r.get("decision_id") for r in recs if r["kind"] == "agent_operate_rollback"}
    rollbacks = [r for r in recs if r["kind"] == "agent_rollback"]
    # 变更点：成功生效的运营变更和自动回退（回退也改变配置，作为窗口边界）
    points = sorted([r["_t"] for r in applied if results.get(r.get("decision_id"), {}).get("ok") and r.get("decision_id") not in rolled]
                    + [r["_t"] for r in rollbacks])
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    try:
        ctrl = AR._trades(control, None, epoch, u + timedelta(days=1))
        ctrl_note = None
    except (sqlite3.Error, OSError) as e:
        ctrl, ctrl_note = [], f"读不到默认 bot 交易库：{type(e).__name__}"
    try:
        plan = AR._trades(plan_trades, "AgentPlan", epoch, u + timedelta(days=1))
        plan_note = None
    except (sqlite3.Error, OSError) as e:
        plan, plan_note = [], f"读不到交易计划交易库：{type(e).__name__}"
    live, live_note = [], None
    if any("live" in (rq.get("change") or {}) for rq in req.values()):         # v2.96：分过临场单份额才读
        try:
            live = AR._trades(live_trades, "AgentLive", epoch, u + timedelta(days=1))
        except (sqlite3.Error, OSError) as e:
            live_note = f"读不到临场单交易库：{type(e).__name__}"

    def window(rows, a, b):
        return [x for x in rows if a <= AR._utc(x["closed_at"]) < b]

    changes = []
    for r in applied:
        t, did = r["_t"], r.get("decision_id")
        if not s <= t < u:
            continue
        res = results.get(did, {})
        rq = req.get(did, {})
        row = dict(decision_id=did, at=t.isoformat(), action=r.get("action"), wake_id=rq.get("wake_id"),
                   reason=rq.get("reason"), evidence=rq.get("evidence"), confidence=rq.get("confidence"),
                   change=rq.get("change"), note=r.get("note"), overlay_sha=r.get("overlay_sha"),
                   ok=bool(res.get("ok")), result=res.get("detail"), rolled_back_on_reload=did in rolled)
        if row["ok"] and not row["rolled_back_on_reload"]:
            prev = max((p for p in points if p < t), default=s)
            nxt = min((p for p in points if p > t), default=u)
            length = min(t - max(prev, s), min(nxt, u) - t)
            row["window_days"] = round(length / timedelta(days=1), 3)
            if length <= timedelta(0):
                row["comparison"] = {"default": "无窗口（同一时刻有多次变更）"}
            else:
                cmp = {}
                for side, rows in (("default", ctrl),) + ((("plan", plan),) if r.get("action") == "allocate" else ()) \
                        + ((("live", live),) if "live" in (rq.get("change") or {}) else ()):
                    b, a = _stats(window(rows, t - length, t), min_trades), _stats(window(rows, t, t + length), min_trades)
                    cmp[side] = dict(before=b, after=a, verdict=_verdict(b, a))
                row["comparison"] = cmp
                row["baseline_backtest"] = dict(
                    timerange=f"{_ymd(t)}-{_ymd(t + length)}",
                    command=(f"freqtrade backtesting -c $S03_FT_CONFIG -c user_data/pairs/<冻结的交易对>.static.json "
                             f"-c <{baseline} 去掉 allocation 后的副本> --timerange {_ymd(t)}-{_ymd(t + length)} --export trades"),
                    compare_with="变更后窗口的实际每笔 R、胜率、最大回撤（同一时段、基准配置）")
        changes.append(row)
    in_range = [r for r in recs if s <= r["_t"] < u]
    refused = Counter(r.get("why") for r in in_range if r["kind"] == "agent_operate_refused")
    failed = Counter(r.get("detail") for r in in_range if r["kind"] == "agent_operate_result" and not r.get("ok"))
    rb = [dict(at=r["_t"].isoformat(), decision_id=r.get("decision_id"), reasons=r.get("reasons"),
               baseline=r.get("baseline"), overlay_sha=r.get("overlay_sha")) for r in rollbacks if s <= r["_t"] < u]
    requests = sum(r["kind"] == "agent_operate" for r in in_range)
    return dict(version="2.71", executable=False, since=since, until=until, min_trades=min_trades,
                requests=requests, applied=sum(c["ok"] for c in changes), changes=changes,
                refused=dict(refused.most_common()), failed=dict(failed.most_common()),
                bounds_refusals=sum(n for why, n in refused.items() if why and ("边界" in why or "候选池" in why
                                                                                 or "不允许" in why or "超过" in why)),
                rollbacks=rb, unreadable_lines=bad, notes=[x for x in (ctrl_note, plan_note, live_note) if x],
                caveat="平仓时间落在窗口内的交易计入该窗口，变更后窗口可能含变更前开的仓；前后对比只是描述，不代表因果")


def _f(x, pct=False):
    return AR._f(x, pct)


def markdown(r):
    out = [f"# 第二步运营评估 {r['since']} 至 {r['until']}（UTC，不含结束日）", "",
           "数字由 s03ft agent operator-report 从监控日志和交易库读出（已核验事实），不含预测。"
           f"每边少于 {r['min_trades']} 笔（你给出的值）写“样本不足”。", "",
           f"- 运营请求 {r['requests']} 次，生效 {r['applied']} 次；代理拒绝 {sum(r['refused'].values())} 次"
           f"（其中与边界有关 {r['bounds_refusals']} 次）；自动回退 {len(r['rollbacks'])} 次", ""]
    if r["notes"]:
        out += [f"- {n}" for n in r["notes"]] + [""]
    out += ["## 每次变更", ""]
    for c in r["changes"]:
        out.append(f"### {c['at']} · {c['action']} · {'生效' if c['ok'] else '未生效'}")
        out.append(f"- 唤醒 {c['wake_id']}，置信度 {c['confidence']}，理由：{c['reason']}")
        out.append(f"- 依据：{c['evidence']}")
        out.append(f"- 变更：{json.dumps(c['change'], ensure_ascii=False)}；生效配置哈希 {c['overlay_sha']}")
        if not c["ok"] or c["rolled_back_on_reload"]:
            out.append(f"- 结果：{c['result'] or '重载失败已退回'}")
        for side, cmp in (c.get("comparison") or {}).items():
            if isinstance(cmp, str):
                out.append(f"- {cmp}")
                continue
            b, a = cmp["before"], cmp["after"]
            out.append(f"- {SIDES[side]}（前后各 {c['window_days']} 天）："
                       f"前 {b['n']} 笔 / 平均 R {_f(b['mean_r'])} / 胜率 {_f(b['win_rate'], True)} / 回撤 {_f(b['max_drawdown_r'])} R；"
                       f"后 {a['n']} 笔 / 平均 R {_f(a['mean_r'])} / 胜率 {_f(a['win_rate'], True)} / 回撤 {_f(a['max_drawdown_r'])} R。"
                       f"{cmp['verdict']}")
        if c.get("baseline_backtest"):
            out.append(f"- 基准对照（按手册运行）：`{c['baseline_backtest']['command']}`")
        out.append("")
    out += ["## 代理拒绝", ""] + ([f"- {k}：{v} 次" for k, v in r["refused"].items()] or ["- 无"])
    out += ["", "## 自动回退", ""] + ([f"- {x['at']}：{'；'.join(x['reasons'] or [])}" for x in r["rollbacks"]] or ["- 无"])
    out += ["", f"说明：{r['caveat']}。", ""]
    return "\n".join(out)


def summary(r):
    return (f"{r['since']}～{r['until']}：运营请求 {r['requests']}、生效 {r['applied']}、拒绝 {sum(r['refused'].values())}、"
            f"自动回退 {len(r['rollbacks'])}。")


def add_parser(acts, emit):
    def command(a):
        try:
            r = build(a.since, a.until, a.min_trades, a.journal, a.control_db, a.trades_db, a.baseline, a.live_trades_db)
            body = {"ok": True, **r, "summary": summary(r)}
            if a.out_dir:
                out = Path(a.out_dir)
                out.mkdir(parents=True, exist_ok=True)
                stem = f"agent-operator-{a.since}_{a.until}"
                (out / f"{stem}.json").write_text(json.dumps(r, ensure_ascii=False, indent=2), "utf-8")
                (out / f"{stem}.md").write_text(markdown(r), "utf-8")
                body["markdown_path"] = str(out / f"{stem}.md")
            return emit(body, True)
        except (ValueError, TypeError, KeyError, OverflowError, OSError, sqlite3.Error) as exc:
            msg = str(exc) if type(exc) is ValueError else type(exc).__name__
            return emit({"ok": False, "executable": False, "error": msg}, True)

    r = acts.add_parser("operator-report", help="v2.71 第二步运营评估（只读）")
    r.add_argument("--since", required=True, help="开始日期（UTC，含）YYYY-MM-DD")
    r.add_argument("--until", required=True, help="结束日期（UTC，不含）YYYY-MM-DD")
    r.add_argument("--min-trades", type=int, required=True, help="每个窗口至少几笔已平仓交易才比较（由你给出）")
    r.add_argument("--journal", type=Path, default=JOURNAL, help="默认监控日志 alerts.jsonl")
    r.add_argument("--control-db", type=Path, default=AR.CONTROL, help="默认 bot 交易库")
    r.add_argument("--trades-db", type=Path, default=AR.TRADES, help="交易计划（AgentPlan）交易库")
    r.add_argument("--live-trades-db", type=Path, default=LIVE_TRADES, help="临场单（AgentLive）交易库，分过 live 份额才读")
    r.add_argument("--baseline", type=Path, default=BASELINE, help="你确认的基准配置（只用于生成回测命令）")
    r.add_argument("--out-dir", type=Path, help="写 JSON 和 Markdown 的目录")
    r.set_defaults(fn=command)
