"""AgentPlan 的订单证据。交易所查询由策略在执行库事务之外完成。"""
from __future__ import annotations

import json
import math

from s03ft import market, plan_execution as book

CANCELLED = {"cancelled", "canceled", "expired", "rejected"}


def _latest(db, pid):
    row = db.execute("SELECT detail FROM order_history WHERE id=? ORDER BY seq DESC LIMIT 1",
                     (pid,)).fetchone()
    return json.loads(row["detail"]) if row else None


def active(now):
    with book._write(now) as (db, _):
        return {r["id"]: (r["pair"], r["submitted"], _latest(db, r["id"]))
                for r in db.execute("SELECT * FROM execution WHERE state IN ('claimed','cancelling','filled')")}


def _snapshot(t):
    """只认单笔入场。即使撤单成功，已成交的那部分仍是持仓。"""
    if type(t.id) is not int or t.id <= 0 or type(t.is_open) is not bool or type(t.is_short) is not bool:
        raise ValueError("交易标识或状态无效")
    side = "sell" if t.is_short else "buy"
    orders = {}
    entries = []
    exited = 0.0
    protected = False
    for o in t.orders:
        oid, kind = o.order_id, o.ft_order_side
        if (not isinstance(oid, str) or not oid or oid in orders or o.ft_pair != t.pair
                or kind not in ("buy", "sell", "stoploss") or o.status not in CANCELLED | {"open", "closed"}
                or o.ft_is_open is not (o.status == "open")):
            raise ValueError("订单标识或状态不一致")
        qty = market._number(o.filled)
        if not 0 <= qty <= market._number(o.ft_amount) or o.ft_amount <= 0:
            raise ValueError("成交数量不一致")
        orders[oid] = [kind, o.status, qty, o.ft_amount]
        if kind == side:
            entries.append(oid)
        else:
            exited += qty
            if kind == "stoploss" and o.ft_is_open and o.ft_amount - qty >= t.amount:
                protected = True
    if len(entries) != 1:
        raise ValueError("必须能唯一匹配入场单")
    oid = entries[0]
    _, status, filled, _ = orders[oid]
    if status == "open":
        if not t.is_open or exited or len(orders) != 1:
            raise ValueError("入场挂单与交易状态冲突")
        phase = "partial" if filled else "pending"
    elif not filled:
        # Freqtrade 可能删除零成交交易，必须等独立的交易所终态证明。
        if status not in CANCELLED or len(orders) != 1 or t.amount != 0:
            raise ValueError("零成交证据不一致")
        phase = "verify_cancel"
    elif not t.is_open:
        if any(o.ft_is_open for o in t.orders) or not math.isclose(filled, exited, rel_tol=1e-9):
            raise ValueError("离场数量未核平或仍有挂单")
        phase = "closed"
    else:
        if market._number(t.amount) <= 0 or not math.isclose(filled - exited, t.amount, rel_tol=1e-9):
            raise ValueError("持仓和成交量不符")
        phase = ("reduced" if exited else "protected") if protected else "stop_missing"
    return dict(trade=t.id, entry=oid, orders=orders, phase=phase, exchange=t.exchange, tag=t.enter_tag)


def _append(db, at, row, data, state):
    pid = row["id"]
    old = _latest(db, pid)
    if old == data:
        return
    if old:
        if any(data[k] != old[k] for k in ("trade", "entry", "exchange", "tag")):
            raise ValueError("禁止重绑交易或入场单")
        for oid, (kind, status, qty, size) in old["orders"].items():
            new = data["orders"].get(oid)
            if (not new or new[0] != kind or new[2] < qty or new[3] != size
                    or (status != "open" and new != old["orders"][oid])):
                raise ValueError("订单丢失、成交量回退或终态冲突")
    db.execute("INSERT INTO order_history(id,at,phase,detail) VALUES(?,?,?,?)",
               (pid, at, data["phase"], market._json(data)))
    if state != row["state"]:
        book._move(db, pid, state, at)


def observe(pid, plan, trade, now):
    """成交回调、轮询、重启恢复共用同一条幂等路径。"""
    data = _snapshot(trade)
    with book._write(now) as (db, at):
        row = db.execute("SELECT * FROM execution WHERE id=? AND pair=?", (pid, trade.pair)).fetchone()
        if not row or row["state"] not in ("claimed", "cancelling", "filled", "closed"):
            raise ValueError("交易没有对应的已占用计划")
        d = book._read(row)
        request = db.execute("SELECT * FROM entry_request WHERE id=?", (pid,)).fetchone()
        entry = next(o for o in trade.orders if o.order_id == data["entry"])
        if not request or entry.order_type != "limit":
            raise ValueError("未找到限价单对应的占用请求")
        if request["tag"] is not None and (
                request["tag"] != trade.enter_tag or not math.isclose(request["amount"], entry.ft_amount, rel_tol=1e-9)
                or not math.isclose(request["rate"], entry.ft_price, rel_tol=1e-9)):
            raise ValueError("入场单与占用请求不符")
        if (trade.strategy != "AgentPlan" or trade.exchange != json.loads(row["source"])["snapshot"]["venue"]
                or trade.is_short != (d["view"] == "short") or plan["user"] != "ap-" + pid
                or plan["stop"] != d["stop"] or plan["entry"] != d["entry_price"]
                or plan["cap"] != d["entry_price"] or plan["mode"] != "limit"):
            raise ValueError("交易与来源计划不符")
        phase = data["phase"]
        state = row["state"]
        if state == "closed" and data != _latest(db, pid):
            raise ValueError("已平仓记录不可覆盖")
        if phase == "closed":
            state = "closed"
        elif phase in ("protected", "stop_missing", "reduced"):
            state = "filled"
        elif state == "filled":
            raise ValueError("成交状态不可回退")
        elif phase in ("partial", "verify_cancel"):
            state = "cancelling"
        _append(db, at, row, data, state)
        return d["targets"], phase


def confirm_empty(pid, previous, receipt, now):
    """仅处理本地交易消失、曾记录入场单且交易所明确零成交撤销的情况。"""
    oid = previous["entry"]
    side, _, qty, size = previous["orders"][oid]
    if (qty != 0 or len(previous["orders"]) != 1 or receipt["id"] != oid or receipt["side"] != side
            or receipt["status"] not in CANCELLED or market._number(receipt["filled"]) != 0
            or market._number(receipt["amount"]) != size or receipt.get("type") != "limit"):
        raise ValueError("未证实零成交撤单")
    with book._write(now) as (db, at):
        row = db.execute("SELECT * FROM execution WHERE id=? AND pair=?", (pid, receipt["symbol"])).fetchone()
        if not row or row["state"] not in ("claimed", "cancelling") or _latest(db, pid) != previous:
            raise ValueError("核对期间计划已变化")
        book._read(row)
        data = dict(previous, phase="cancelled", orders={oid: [side, receipt["status"], 0, size]})
        _append(db, at, row, data, "cancelled")
