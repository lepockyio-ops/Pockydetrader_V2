"""v2.65 交易计划周报。只读执行库、两个 freqtrade 交易库和决策记录，不改任何状态。

- 计划交易：AgentPlan 已平仓交易的每笔 R、胜率、最大回撤（按 R 累计），按多空和交易对分；计划成交率（成交 / 提交）。
- 对照组：同一时间段、同一批交易对上默认策略的同样指标。两边账户、资金和名额不同，只比每笔 R 和回撤，不比总盈亏。
  默认 bot 没有交易时写“无数据”，不估算。
- 费用分项：开仓手续费、平仓手续费、资金费取自交易记录；价格盈亏 = 净盈亏 + 手续费 - 资金费（倒推），三项加总等于净盈亏。
- 决策统计、规则遵守、调用成本：来自 s03-hermes-plan 的 plan-decisions.jsonl 和执行库的管理请求表。
- R 沿用 v2.63 口径：净盈亏 / 交易库记录的初始风险 fw_init_risk。收紧止损不改变这个分母。
- 路线图门槛“8 周且 30 笔已平仓”只显示进度，不自动判定。
"""
from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

EXECUTION = Path("/var/lib/s03-ft-agent/execution.sqlite")
TRADES = Path("/var/lib/s03-ft-agent/tradesv3.agent-testnet.sqlite")
CONTROL = Path("/var/lib/s03-ft/tradesv3.sqlite")
DECISIONS = Path.home() / ".local/state/s03/plan-decisions.jsonl"
ROADMAP = {"weeks": 8, "closed_trades": 30}     # 路线图原文的门槛（用户设定，仅显示进度）


def _ro(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    return db


def _utc(text):
    t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def _day(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def _num(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _trades(path, strategy, since, until, pairs=None):
    """已平仓交易（平仓时间落在 [since, until)）。strategy=None 时取 AgentPlan 以外的所有策略（默认 bot）。"""
    with closing(_ro(path)) as db:
        cond, args = ("strategy=?", [strategy]) if strategy else ("strategy<>?", ["AgentPlan"])
        rows = db.execute(f"""SELECT id,pair,strategy,is_short,close_date,stake_currency,close_profit_abs,
                                     fee_open_cost,fee_close_cost,funding_fees,enter_tag FROM trades
                              WHERE is_open=0 AND {cond} ORDER BY close_date,id""", args).fetchall()
        risk = {r[0]: _num(r[1]) for r in db.execute(
            "SELECT ft_trade_id,cd_value FROM trade_custom_data WHERE cd_key='fw_init_risk'")}
        entry = {r["id"]: ("sell" if r["is_short"] else "buy") for r in rows}
        exits = Counter()
        if _has(db, "orders"):
            for tid, side, status in db.execute("SELECT ft_trade_id,ft_order_side,status FROM orders"):
                if tid in entry and status == "closed" and side != entry[tid]:
                    exits[tid] += 1
    out = []
    for r in rows:
        closed = _utc(r["close_date"])
        if not since <= closed < until or (pairs is not None and r["pair"] not in pairs):
            continue
        net = _num(r["close_profit_abs"])
        fo, fc, fund = (_num(r[k]) or 0.0 for k in ("fee_open_cost", "fee_close_cost", "funding_fees"))
        init = risk.get(r["id"])
        init = init if init and init > 0 else None
        out.append(dict(trade_id=r["id"], pair=r["pair"], side="short" if r["is_short"] else "long",
                        closed_at=closed.isoformat(), currency=r["stake_currency"], net_pnl=net,
                        fee_open=fo, fee_close=fc, funding=fund,
                        price_pnl=None if net is None else net + fo + fc - fund,
                        initial_risk=init, net_r=net / init if net is not None and init else None,
                        exit_orders=exits.get(r["id"], 0)))
    return out


def _has(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _stats(rows):
    if not rows:
        return {"n": 0, "no_data": True}
    rs = [r["net_r"] for r in rows if r["net_r"] is not None]
    peak = cum = dd = 0.0
    for x in rs:
        cum += x
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    fees = defaultdict(lambda: defaultdict(float))
    for r in rows:
        if r["net_pnl"] is None:
            continue
        f = fees[r["currency"]]
        for k in ("price_pnl", "fee_open", "fee_close", "funding", "net_pnl"):
            f[k] += r[k]
    known_r = [r for r in rows if r["net_r"] is not None]
    fee_r = [(r["fee_open"] + r["fee_close"]) / r["initial_risk"] for r in known_r]
    fund_r = [r["funding"] / r["initial_risk"] for r in known_r]
    return dict(n=len(rows), no_data=False, r_known=len(rs), r_unknown=len(rows) - len(rs),
                mean_r=math.fsum(rs) / len(rs) if rs else None, sum_r=math.fsum(rs) if rs else None,
                win_rate=sum(x > 0 for x in rs) / len(rs) if rs else None, max_drawdown_r=dd if rs else None,
                mean_fee_r=math.fsum(fee_r) / len(fee_r) if fee_r else None,
                mean_funding_r=math.fsum(fund_r) / len(fund_r) if fund_r else None,
                pnl_unknown=sum(r["net_pnl"] is None for r in rows),
                multi_exit=sum(r["exit_orders"] > 1 for r in rows),
                breakdown={c: {k: round(v, 10) for k, v in f.items()} for c, f in sorted(fees.items())})


def _group(rows, key):
    by = defaultdict(list)
    for r in rows:
        by[r[key]].append(r)
    return {k: _stats(v) for k, v in sorted(by.items())}


def _plans(path, since, until):
    with closing(_ro(path)) as db:
        rows = [dict(r) for r in db.execute("SELECT id,pair,state,submitted FROM execution")]
        filled = {r[0] for r in db.execute(
            "SELECT DISTINCT id FROM order_history WHERE phase IN ('protected','reduced','closed')")}
        first = min((_utc(r["submitted"]) for r in rows), default=None)
        manage = Counter()
        if _has(db, "manage_request"):
            for r in db.execute("""SELECT r.kind, o.outcome, r.at FROM manage_request r
                                   LEFT JOIN manage_outcome o ON o.seq=r.seq"""):
                if since <= _utc(r["at"]) < until:
                    manage[f"{r['kind']}:{r['outcome'] or 'pending'}"] += 1
    window = [r for r in rows if since <= _utc(r["submitted"]) < until]
    n_filled = sum(r["id"] in filled for r in window)
    return dict(submitted=len(window), filled=n_filled, fill_rate=n_filled / len(window) if window else None,
                states=dict(Counter(r["state"] for r in window)), pairs=sorted({r["pair"] for r in rows}),
                first_submitted=first.isoformat() if first else None, manage_requests=dict(sorted(manage.items())))


def _decisions(path, since, until):
    events, actions, gate_errors, model = Counter(), Counter(), Counter(), defaultdict(list)
    skips = []
    bad = 0
    try:
        lines = Path(path).read_text("utf-8").splitlines()
    except FileNotFoundError:
        return {"available": False}
    for line in lines:
        try:
            row = json.loads(line)
            at = _utc(row["at"])
        except (ValueError, KeyError, TypeError):
            bad += 1
            continue
        if not since <= at < until:
            continue
        ev = row.get("event")
        events[ev] += 1
        if ev == "trader":
            actions[f"{row.get('mode')}:{row.get('action')}"] += 1
            if row.get("action") == "skip":
                skips.append({"wake_id": row.get("wake_id"), "pair": row.get("pair"), "reason": row.get("reason")})
        if ev in ("observer", "trader", "trader_invalid"):
            role = "observer" if ev == "observer" else "trader"
            model[role].append((row.get("exit_code"), _num(row.get("elapsed_s"))))
        if str(ev).startswith("gate_") and not row.get("ok"):
            gate_errors[f"{ev}:{row.get('kind') or row.get('error')}"] += 1
    cost = {k: dict(calls=len(v), failed=sum(rc not in (0, None) for rc, _ in v),
                    mean_elapsed_s=(math.fsum(e for _, e in v if e is not None) / max(1, sum(e is not None for _, e in v))))
            for k, v in sorted(model.items())}
    return dict(available=True, unreadable_lines=bad, events=dict(sorted(events.items())),
                trader_actions=dict(sorted(actions.items())), skips=skips[-20:],
                gate_refused=dict(sorted(gate_errors.items())), model_calls=cost)


def build(since, until, execution=EXECUTION, trades=TRADES, control=CONTROL, decisions=DECISIONS, pairs=None):
    s, u = _day(since), _day(until)
    if u <= s:
        raise ValueError("结束日期须晚于开始日期")
    plans = _plans(execution, s, u)
    pairs = sorted(pairs) if pairs else plans["pairs"]
    agent = _trades(trades, "AgentPlan", s, u)
    try:
        ctrl = _trades(control, None, s, u, set(pairs))
        ctrl_note = None
    except (sqlite3.Error, OSError) as e:
        ctrl, ctrl_note = [], f"读不到默认 bot 交易库：{type(e).__name__}"
    total = _trades(trades, "AgentPlan", datetime.min.replace(tzinfo=timezone.utc), u)
    weeks = None
    if plans["first_submitted"]:
        weeks = (u - _utc(plans["first_submitted"])) / timedelta(weeks=1)
    return dict(version="2.65", executable=False, since=since, until=until, pairs=pairs,
                plan_trades=dict(total=_stats(agent), by_side=_group(agent, "side"), by_pair=_group(agent, "pair")),
                plans=plans,
                control=dict(total=_stats(ctrl), by_side=_group(ctrl, "side"), note=ctrl_note,
                             comparison="只比每笔 R、胜率和回撤；两个账户的资金和名额不同，不比总盈亏"),
                decisions=_decisions(decisions, s, u),
                roadmap=dict(threshold=ROADMAP, weeks_since_first_plan=round(weeks, 2) if weeks is not None else None,
                             closed_plan_trades=len(total), auto_judged=False),
                trades=agent)


def _f(x, pct=False, nd=2):
    if x is None:
        return "—"
    return f"{x * 100:.1f}%" if pct else f"{x:.{nd}f}"


def markdown(r):
    a, c, p, d, m = (r["plan_trades"]["total"], r["control"]["total"], r["plans"], r["decisions"], r["roadmap"])

    def line(name, s):
        if s["no_data"]:
            return f"| {name} | 0 | 无数据 | — | — | — |"
        return (f"| {name} | {s['n']} | {_f(s['mean_r'])} | {_f(s['win_rate'], True)} | {_f(s['max_drawdown_r'])} | "
                f"{_f(s['mean_fee_r'], nd=3)} |")

    out = [f"# 交易计划周报 {r['since']} 至 {r['until']}（UTC，不含结束日）", "",
           "全部数字由 s03ft agent report 从执行库、交易库和决策记录读出（已核验事实），不含预测。", "",
           "## 计划交易与对照组", "", "| 组 | 已平仓 | 平均 R | 胜率 | 最大回撤 R | 平均手续费 R |", "|---|---|---|---|---|---|",
           line("计划交易（AgentPlan）", a), line("对照组（默认策略，同交易对）", c), "",
           f"对照说明：{r['control']['comparison']}。" + (f" {r['control']['note']}。" if r["control"]["note"] else ""), ""]
    for side, s in r["plan_trades"]["by_side"].items():
        out.append(f"- 计划 {side}：{s['n']} 笔，平均 R {_f(s['mean_r'])}，胜率 {_f(s['win_rate'], True)}")
    if not a["no_data"]:
        out += ["", "## 费用分项（计划交易）", ""]
        for cur, f in a["breakdown"].items():
            out.append(f"- {cur}：价格盈亏 {f['price_pnl']:.4f}，开仓手续费 -{f['fee_open']:.4f}，"
                       f"平仓手续费 -{f['fee_close']:.4f}，资金费 {f['funding']:+.4f}，净盈亏 {f['net_pnl']:.4f}")
        if a["multi_exit"]:
            out.append(f"- 其中 {a['multi_exit']} 笔分批平仓：平仓手续费取交易记录字段，价格盈亏为倒推值。")
    out += ["", "## 计划与决策", "",
            f"- 提交 {p['submitted']} 份，成交 {p['filled']} 份，成交率 {_f(p['fill_rate'], True)}；状态 {p['states']}",
            f"- 成交后管理请求：{p['manage_requests'] or '无'}"]
    if d.get("available"):
        out += [f"- 唤醒事件：{d['events']}", f"- 交易员决定：{d['trader_actions']}",
                f"- 代理拒绝：{d['gate_refused'] or '无'}", f"- 模型调用：{d['model_calls']}"]
        for sk in d["skips"][-5:]:
            out.append(f"  - 放弃 {sk['pair']}：{sk['reason']}")
    else:
        out.append("- 没有找到决策记录（plan-decisions.jsonl）")
    out += ["", "## 路线图进度（只显示，不判定）", "",
            f"- 门槛（路线图原文）：{m['threshold']['weeks']} 周且 {m['threshold']['closed_trades']} 笔已平仓；"
            f"目前 {_f(m['weeks_since_first_plan'], nd=1)} 周、{m['closed_plan_trades']} 笔。是否进入下一步由你决定。", ""]
    return "\n".join(out)


def summary(r):
    a, c, p = r["plan_trades"]["total"], r["control"]["total"], r["plans"]
    return (f"{r['since']}～{r['until']}：计划提交 {p['submitted']}、成交 {p['filled']}；"
            f"计划已平仓 {a['n']} 笔，平均 R {_f(a.get('mean_r'))}；对照组 "
            + ("无数据" if c["no_data"] else f"{c['n']} 笔，平均 R {_f(c['mean_r'])}") + "。")


def add_parser(sub, emit):
    def command(a):
        try:
            r = build(a.since, a.until, a.execution_db, a.trades_db, a.control_db, a.decisions, a.pairs)
            body = {"ok": True, **r, "summary": summary(r)}
            if a.out_dir:
                out = Path(a.out_dir)
                out.mkdir(parents=True, exist_ok=True)
                stem = f"agent-plan-{a.since}_{a.until}"
                (out / f"{stem}.json").write_text(json.dumps(r, ensure_ascii=False, indent=2), "utf-8")
                (out / f"{stem}.md").write_text(markdown(r), "utf-8")
                body["markdown_path"] = str(out / f"{stem}.md")
            return emit(body, True)
        except (ValueError, TypeError, KeyError, OverflowError, OSError, sqlite3.Error) as exc:
            msg = str(exc) if type(exc) is ValueError else type(exc).__name__
            return emit({"ok": False, "executable": False, "error": msg}, True)

    p = sub.add_parser("agent", help="v2.65 交易计划周报 / v2.71 第二步运营评估（只读）")
    acts = p.add_subparsers(dest="action", required=True)
    r = acts.add_parser("report")
    r.add_argument("--since", required=True, help="开始日期（UTC，含）YYYY-MM-DD")
    r.add_argument("--until", required=True, help="结束日期（UTC，不含）YYYY-MM-DD")
    r.add_argument("--execution-db", type=Path, default=EXECUTION)
    r.add_argument("--trades-db", type=Path, default=TRADES)
    r.add_argument("--control-db", type=Path, default=CONTROL)
    r.add_argument("--decisions", type=Path, default=DECISIONS)
    r.add_argument("--pairs", nargs="+", help="对照组交易对（默认取执行库里出现过的交易对）")
    r.add_argument("--out-dir", type=Path, help="写 JSON 和 Markdown 周报的目录")
    r.set_defaults(fn=command)
    from s03ft import operator_report                                   # v2.71：第二步运营评估
    operator_report.add_parser(acts, emit)
