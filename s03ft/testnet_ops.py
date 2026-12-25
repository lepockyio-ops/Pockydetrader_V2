"""官方模拟盘的两个运维工具（v2.26）：

1. 交易对体检（`s03ft testnet pairs`）：测试网的成交量和行情跟主网不同。2026-12-05 实测 Hyperliquid testnet 有 231 个永续市场：
   56 个标为不可交易；逐个取最近 24 根 1 小时 K 线，只有 70 个有新鲜行情和成交量，45 个行情停滞（最新 K 线超过 2 小时或 24 小时
   成交量为 0），51 个没有任何 K 线，65 个请求出错。VolumePairList 按测试网成交量排序后仍会选进大量停滞市场，
   freqtrade 每轮循环对每个停滞交易对记一次“Outdated history”警告，被过滤的交易对每次刷新列表都记一次。
   这里按“活跃 + 计价币一致 + 不在黑名单 + 最近有新鲜 K 线且有成交量”算出固定白名单，`testnet run` 默认使用它。
2. 对账（`s03ft testnet reconcile`）：**只读**。对比交易所测试环境的持仓、挂单与 freqtrade 数据库里的未平交易和未完成订单，
   列出“交易所有、数据库没有”“数据库有、交易所没有”“持仓没有交易所端止损单”等差异。不撤单、不下单、不改数据库；
   凭据只从 env 文件读，不打印。恢复运行前先跑一次。
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path


# ------------------------------------------------------------------ 交易对体检
def candidates(markets: dict, stake: str, blacklist: list[str]) -> tuple[list[str], dict[str, str]]:
    """永续、可交易（active 不是 False）、结算币 = stake、不在黑名单（正则，与 freqtrade 相同的整段匹配）。"""
    pats = [re.compile(p) for p in blacklist or []]
    keep, drop = [], {}
    for s, m in sorted(markets.items()):
        if not m.get("swap"):
            continue
        if m.get("active") is False:
            drop[s] = "交易所标为不可交易"
        elif (m.get("settle") or m.get("quote")) != stake:
            continue
        elif any(p.fullmatch(s) for p in pats):
            drop[s] = "黑名单"
        else:
            keep.append(s)
    return keep, drop


def health(rows: list | None, now_ms: float, max_stale_h: float) -> tuple[bool, str, float]:
    """最近 K 线 → (健康, 原因, 24 小时成交额估计)。rows：ccxt OHLCV [[ts, o, h, l, c, v], ...]。"""
    if not rows:
        return False, "没有 K 线", 0.0
    age_h = (now_ms - rows[-1][0]) / 3.6e6
    qv = sum(float(r[5] or 0) * float(r[4] or 0) for r in rows)
    if age_h > max_stale_h:
        return False, f"最新 K 线已是 {age_h:.1f} 小时前", qv
    if qv <= 0:
        return False, "24 小时没有成交", qv
    return True, "", qv


def build_pairs(api, stake: str, blacklist: list[str], max_pairs: int | None = None, max_stale_h: float = 2.0,
                sleep: float = 0.15, now_ms: float | None = None, log=None) -> dict:
    """api：带 load_markets / fetch_ohlcv 的 ccxt 对象。返回 {pairs, excluded, counts}。请求出错重试一次，仍失败就排除并记原因。"""
    markets = api.load_markets()
    keep, drop = candidates(markets, stake, blacklist)
    now_ms = now_ms or time.time() * 1000
    ok: list[tuple[str, float]] = []
    for i, s in enumerate(keep):
        rows, err = None, ""
        for attempt in range(2):
            try:
                rows = api.fetch_ohlcv(s, "1h", limit=24)
                err = ""
                break
            except Exception as e:                       # noqa: BLE001  测试网常见 502 / 限频：重试一次
                err = f"请求失败：{type(e).__name__}"
                time.sleep(max(sleep, 1.0) * (attempt + 1))
        if err:
            drop[s] = err
        else:
            good, why, qv = health(rows, now_ms, max_stale_h)
            if good:
                ok.append((s, qv))
            else:
                drop[s] = why
        if log and (i + 1) % 25 == 0:
            log(f"已检查 {i + 1}/{len(keep)}")
        time.sleep(sleep)
    ok.sort(key=lambda x: -x[1])
    pairs = [s for s, _ in ok][: max_pairs or None]
    for s, _ in ok[len(pairs):]:
        drop[s] = "超过数量上限"
    counts: dict[str, int] = {}
    for why in drop.values():
        k = why.split("：")[0] if why.startswith("请求失败") else ("行情停滞" if "小时前" in why else why)
        counts[k] = counts.get(k, 0) + 1
    return {"pairs": pairs, "excluded": dict(sorted(drop.items())), "counts": {"可用": len(pairs), **counts},
            "max_stale_h": max_stale_h, "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def pairs_file(home: Path, exchange: str) -> Path:
    return home / "user_data" / "pairs" / f"testnet-{exchange}.json"


def static_overlay(home: Path, exchange: str, pairs: list[str]) -> Path:
    f = home / "user_data" / "pairs" / f"testnet-{exchange}.static.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"pairlists": [{"method": "StaticPairList"}], "exchange": {"pair_whitelist": pairs}}), "utf-8")
    return f


# ------------------------------------------------------------------ 对账（只读）
def db_state(db_path: str | Path) -> dict:
    """freqtrade 数据库 → 未平交易与未完成订单（只读打开）。"""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        trades = [dict(r) for r in con.execute("SELECT id, pair, is_short, amount, open_rate FROM trades WHERE is_open = 1")]
        orders = [dict(r) for r in con.execute(
            "SELECT ft_trade_id, ft_pair, order_id, ft_order_side, order_type, status, amount, stop_price "
            "FROM orders WHERE ft_is_open = 1")]
    finally:
        con.close()
    return {"trades": trades, "orders": orders}


def _amount(p: dict) -> float:
    """持仓数量（币）。交易所给的是张数，要乘合约面值（v2.103）：OKX 的 BTC 一张是 0.01 个，以前直接比会误报数量不一致。"""
    for k, size in (("contracts", p.get("contractSize")), ("amount", 1)):
        v = p.get(k)
        if v not in (None, ""):
            try:
                return abs(float(v)) * float(size or 1)
            except (TypeError, ValueError):
                pass
    return 0.0


def reconcile(db: dict, positions: list[dict], open_orders: list[dict], stoploss_on_exchange: bool, rel_tol: float = 0.01) -> dict:
    """纯函数：比较两边，返回差异。positions / open_orders 是 ccxt 结构。"""
    pos = {p["symbol"]: p for p in positions if _amount(p) > 0}
    trades = {t["pair"]: t for t in db["trades"]}
    ex_ids = {str(o.get("id")) for o in open_orders}
    db_ids = {str(o["order_id"]) for o in db["orders"] if o.get("order_id")}
    issues = []
    for s, p in sorted(pos.items()):
        t = trades.get(s)
        if not t:
            issues.append({"kind": "position_not_in_db", "pair": s, "detail": f"交易所有持仓 {_amount(p)}，数据库没有未平交易"})
        elif abs(_amount(p) - float(t["amount"] or 0)) > rel_tol * max(float(t["amount"] or 0), 1e-12):
            issues.append({"kind": "amount_mismatch", "pair": s, "detail": f"交易所 {_amount(p)}，数据库 {t['amount']}"})
    for s, t in sorted(trades.items()):
        if s not in pos:
            issues.append({"kind": "trade_without_position", "pair": s, "detail": f"数据库交易 #{t['id']} 未平，交易所没有持仓"})
    for o in open_orders:
        if str(o.get("id")) not in db_ids:
            issues.append({"kind": "order_not_in_db", "pair": o.get("symbol"),
                           "detail": f"交易所挂单 {o.get('id')}（{o.get('type')} {o.get('side')}）不在数据库里（残单？）"})
    for o in db["orders"]:
        if o.get("order_id") and str(o["order_id"]) not in ex_ids:
            issues.append({"kind": "db_order_not_on_exchange", "pair": o["ft_pair"],
                           "detail": f"数据库订单 {o['order_id']}（{o['ft_order_side']} {o['order_type']}）在交易所没有挂着"})
    if stoploss_on_exchange:
        stops_by_pair = {o["ft_pair"] for o in db["orders"] if o["ft_order_side"] == "stoploss" and str(o.get("order_id")) in ex_ids}
        for s in sorted(set(trades) & set(pos)):
            if s not in stops_by_pair:
                issues.append({"kind": "no_exchange_stop", "pair": s, "detail": "有持仓，但交易所上没有这笔交易的止损单"})
    return {"ok": not issues, "positions": len(pos), "open_orders": len(open_orders), "db_open_trades": len(trades),
            "db_open_orders": len(db["orders"]), "issues": issues}


def fetch_exchange(api) -> tuple[list[dict], list[dict], list[str]]:
    """交易所的持仓与挂单（只读）。部分交易所的条件单（止损）要单独查，查不到时记一条说明，不报错。"""
    notes = []
    positions = api.fetch_positions()
    if isinstance(getattr(api, "options", None), dict):      # v2.103：Binance 不指定交易对时 ccxt 默认报错，只是提醒限频
        api.options["warnOnFetchOpenOrdersWithoutSymbol"] = False
    orders = {str(o.get("id")): o for o in api.fetch_open_orders()}
    # v2.103：OKX 的止损单要按 ordType = conditional 查，不写时 ccxt 查的是另一种（trigger），会误报没有止损
    for params in ({"trigger": True}, {"stop": True, "ordType": "conditional"} if getattr(api, "id", "") == "okx" else {"stop": True}):
        try:
            for o in api.fetch_open_orders(params=params):
                orders.setdefault(str(o.get("id")), o)
        except Exception as e:                           # noqa: BLE001  不支持这种参数的交易所
            notes.append(f"条件单查询 {params} 不可用：{type(e).__name__}")
    return positions, list(orders.values()), notes
