"""v2.63 独立模拟盘归因。只读同一批次的三个 SQLite 副本。"""
from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from s03ft import market, plan_execution


def _read_only(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("BEGIN")
    return db


def _closed(ft, ledger, pid, snap, decision, submitted):
    event = ledger.execute("SELECT phase,detail FROM order_history WHERE id=? ORDER BY seq DESC LIMIT 1",
                           (pid,)).fetchone()
    if not event:
        return {"outcome": "missing_order_history"}
    detail = json.loads(event["detail"], object_pairs_hook=market._unique)
    tag = detail["tag"]
    if (event["phase"] != "closed" or detail["phase"] != "closed" or detail["exchange"] != snap["venue"]
            or not isinstance(tag, str) or not tag.endswith("|u=ap-" + pid) or detail["entry"] not in detail["orders"]):
        raise ValueError("平仓记录与计划不一致")
    side = "sell" if decision["view"] == "short" else "buy"
    entered = exited = 0.
    for oid, (kind, status, qty, size) in detail["orders"].items():
        if (status not in {"closed", "canceled", "cancelled", "expired", "rejected"}
                or kind not in ("buy", "sell", "stoploss") or (kind == side) != (oid == detail["entry"])
                or not 0 <= market._number(qty) <= market._number(size)):
            raise ValueError("平仓订单证据异常")
        if kind == side:
            entered += qty
        else:
            exited += qty
    if entered <= 0 or not math.isclose(entered, exited, rel_tol=1e-9):
        raise ValueError("成交量未核平")
    trade = ft.execute("""SELECT id, enter_tag, pair, exchange, strategy, is_short, is_open, close_date,
                          stake_currency, close_profit_abs, exit_reason, open_rate FROM trades WHERE id=?""",
                       (detail["trade"],)).fetchone()
    if not trade:
        return {"outcome": "missing_trade"}
    if (trade["strategy"] != "AgentPlan" or trade["enter_tag"] != tag or trade["exchange"] != snap["venue"]
            or trade["pair"] != snap["pair"] or trade["is_open"] != 0
            or trade["is_short"] != int(decision["view"] == "short")):
        raise ValueError("交易与执行库不一致")
    closed = datetime.fromisoformat(trade["close_date"])
    if closed.tzinfo is None:  # Freqtrade SQLite 用无时区的 UTC 时间
        closed = closed.replace(tzinfo=timezone.utc)
    if closed < market._utc(submitted):
        raise ValueError("平仓早于提交")
    pnl = trade["close_profit_abs"]
    if pnl is not None:
        pnl = market._number(pnl)
    risk_rows = ft.execute("""SELECT cd_value FROM trade_custom_data
        WHERE ft_trade_id=? AND cd_key='fw_init_risk'""", (trade["id"],)).fetchall()
    try:
        risk = float(risk_rows[0][0]) if len(risk_rows) == 1 else None
    except (ValueError, TypeError):
        risk = None
    if risk is not None and (not math.isfinite(risk) or risk <= 0):
        risk = None
    fill = market._number(trade["open_rate"])
    if fill <= 0:
        raise ValueError("入场均价无效")
    deviation = (fill / decision["entry_price"] - 1) * (10000 if side == "buy" else -10000)
    return dict(outcome="closed", trade_id=trade["id"], closed_at=closed.astimezone(timezone.utc).isoformat(),
                entry_price=decision["entry_price"], fill_price=fill, adverse_entry_bps=market._number(deviation),
                currency=trade["stake_currency"], net_pnl=pnl, initial_risk=risk,
                net_r=market._number(pnl / risk) if pnl is not None and risk else None, exit_reason=trade["exit_reason"])


def _stats(rows):
    closed = [r for r in rows if r["outcome"] == "closed"]
    rs = [r["net_r"] for r in closed if r["net_r"] is not None]
    money = defaultdict(list)
    for r in closed:
        if r["net_pnl"] is not None:
            money[r["currency"]].append(r["net_pnl"])
    return dict(n=len(rows), outcomes=dict(Counter(r["outcome"] for r in rows)), closed=len(closed),
                net_pnl={k: math.fsum(v) for k, v in money.items()},
                pnl_unknown=sum(r["net_pnl"] is None for r in closed), r_known=len(rs),
                r_unknown=len(closed)-len(rs), mean_r=math.fsum(rs)/len(rs) if rs else None)


def review(observations, execution, trades):
    rows, decisions, linked, trade_ids = [], [], set(), set()
    skipped = 0
    by_source = defaultdict(list)
    by_usage = defaultdict(list)
    with (closing(_read_only(observations)) as obs, closing(_read_only(execution)) as ledger,
          closing(_read_only(trades)) as ft):
        plans = {r["id"]: r for r in ledger.execute("SELECT * FROM execution")}
        for row in obs.execute("SELECT snapshot_id,snapshot,decision,decision_hash FROM observations ORDER BY snapshot_id"):
            rec = market._read(row)
            snap, dec, pid = rec["snapshot"], rec["decision"], rec["decision_hash"]
            if snap["mode"] == "replay":
                skipped += 1
                continue
            if snap["mode"] != "forward" or snap["executable"] is not False or snap["as_of"] != snap["captured_at"]:
                raise ValueError("观察来源异常")
            item = dict(snapshot_id=rec["snapshot_id"], decision_hash=pid, pair=snap["pair"], venue=snap["venue"],
                        as_of=snap["as_of"], sources=snap.get("sources", ["market"]), outcome="missing_decision")
            rows.append(item)
            if not dec:
                continue
            d, recorded = dec["input"], market._utc(dec["recorded_at"])
            if dec["mode"] != "forward" or dec["executable"] is not False:
                raise ValueError("判断来源异常")
            market.validate(d, snap, recorded)
            decisions.append(rec)
            refs = {v["view_id"]: v for v in snap.get("research", [])}
            views = [dict(view_id=v["view_id"], stance=v["stance"], source=refs[v["view_id"]]["source"],
                          doc_sha256=refs[v["view_id"]]["doc_sha256"]) for v in d.get("report_views", [])]
            item.update(direction=d["view"], model=d["model"], prompt_version=d["prompt_version"],
                        views=views, outcome="wait" if d["view"] == "wait" else "not_submitted")
            if pid in plans:
                p = plans[pid]
                audit = ledger.execute("SELECT at,state FROM audit WHERE id=? ORDER BY seq DESC LIMIT 1",
                                       (pid,)).fetchone()
                if (not audit or tuple(audit) != (p["updated"], p["state"]) or p["snapshot"] != rec["snapshot_id"]
                        or plan_execution._read(p) != d or d["view"] == "wait" or market._utc(p["submitted"]) < recorded):
                    raise ValueError("计划、审计与判断不匹配")
                linked.add(pid)
                item.update(plan_state=p["state"], outcome=p["state"])
                if p["state"] == "closed":
                    item.update(_closed(ft, ledger, pid, snap, d, p["submitted"]))
                    if "trade_id" in item:
                        if item["trade_id"] in trade_ids:
                            raise ValueError("同一笔交易不能重复归因")
                        trade_ids.add(item["trade_id"])
            for key in sorted({(v["source"], v["stance"]) for v in views}):
                by_source[key].append(item)
            usage = "adopted" if any(v["stance"] == "adopted" for v in views) else "reviewed" if views else "no_views"
            by_usage[usage].append(item)
        unlinked = sorted(plans.keys() - linked)
        unknown_trades = sorted(r[0] for r in ft.execute(
            "SELECT id FROM trades WHERE strategy='AgentPlan' AND is_open=0") if r[0] not in trade_ids)
    return dict(version="2.63", executable=False, skipped_replay=skipped, unlinked_plans=unlinked,
                unlinked_closed_trades=unknown_trades, total=_stats(rows), report_usage=market.usage(decisions),
                by_usage={k: _stats(v) for k, v in sorted(by_usage.items())},
                by_source_stance=[dict(source=s, stance=k, **_stats(v)) for (s, k), v in sorted(by_source.items())],
                records=rows)


def add_parser(sub, emit):
    def command(a):
        try:
            return emit({"ok": True, **review(a.observations_db, a.execution_db, a.trades_db)}, True)
        except (ValueError, TypeError, KeyError, IndexError, OverflowError, OSError, sqlite3.Error) as exc:
            return emit({"ok": False, "executable": False, "error": type(exc).__name__}, True)

    p = sub.add_parser("attribution", help="只读核对前向判断、独立模拟计划和已平仓交易")
    for name in ("observations", "execution", "trades"):
        p.add_argument(f"--{name}-db", required=True, type=Path)
    p.set_defaults(fn=command)
