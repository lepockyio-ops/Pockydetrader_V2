"""v2.26：官方模拟盘交易对体检（固定白名单）与只读对账。"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from s03ft import testnet_ops as T  # noqa: E402

NOW = 1_800_000_000_000.0


def candles(age_h=0.5, vol=1.0, n=24):
    end = NOW - age_h * 3.6e6
    return [[end - (n - 1 - i) * 3.6e6, 1, 1, 1, 10.0, vol] for i in range(n)]


class FakeApi:
    def __init__(self, markets, ohlcv, fail=()):
        self.markets, self.ohlcv, self.fail, self.calls = markets, ohlcv, set(fail), {}

    def load_markets(self):
        return self.markets

    def fetch_ohlcv(self, s, tf, limit):
        self.calls[s] = self.calls.get(s, 0) + 1
        if s in self.fail:
            raise RuntimeError("502 Bad Gateway")
        return self.ohlcv.get(s, [])


def m(active=True, settle="USDC", swap=True):
    return {"swap": swap, "active": active, "settle": settle, "quote": settle}


def test_pairs_health_filters_dead_testnet_markets():
    markets = {"BTC/USDC:USDC": m(), "ETH/USDC:USDC": m(), "OLD/USDC:USDC": m(), "ZERO/USDC:USDC": m(),
               "GONE/USDC:USDC": m(active=False), "XYZ-GOLD/USDC:USDC": m(), "ERR/USDC:USDC": m(),
               "SPOT/USDC": m(swap=False), "BTC/USDT:USDT": m(settle="USDT")}
    ohlcv = {"BTC/USDC:USDC": candles(vol=100), "ETH/USDC:USDC": candles(vol=5), "OLD/USDC:USDC": candles(age_h=5),
             "ZERO/USDC:USDC": candles(vol=0)}
    api = FakeApi(markets, ohlcv, fail={"ERR/USDC:USDC"})
    r = T.build_pairs(api, "USDC", ["XYZ-GOLD/.*"], sleep=0, now_ms=NOW)
    assert r["pairs"] == ["BTC/USDC:USDC", "ETH/USDC:USDC"]                          # 按成交额排序
    ex = r["excluded"]
    assert ex["GONE/USDC:USDC"] == "交易所标为不可交易" and ex["XYZ-GOLD/USDC:USDC"] == "黑名单"
    assert "小时前" in ex["OLD/USDC:USDC"] and ex["ZERO/USDC:USDC"] == "24 小时没有成交"
    assert ex["ERR/USDC:USDC"].startswith("请求失败") and api.calls["ERR/USDC:USDC"] == 2      # 重试一次
    assert "SPOT/USDC" not in ex and "BTC/USDT:USDT" not in ex                          # 不是候选，不列
    assert T.build_pairs(api, "USDC", [], max_pairs=1, sleep=0, now_ms=NOW)["pairs"] == ["BTC/USDC:USDC"]


def make_db(path, trades, orders):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE trades (id INTEGER, pair TEXT, is_short INTEGER, amount REAL, open_rate REAL, is_open INTEGER)")
    con.execute("CREATE TABLE orders (ft_trade_id INTEGER, ft_pair TEXT, order_id TEXT, ft_order_side TEXT, order_type TEXT, "
                "status TEXT, amount REAL, stop_price REAL, ft_is_open INTEGER)")
    con.executemany("INSERT INTO trades VALUES (?,?,?,?,?,1)", trades)
    con.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,1)", orders)
    con.commit()
    con.close()


def test_reconcile_finds_every_kind_of_mismatch(tmp_path):
    db = tmp_path / "t.sqlite"
    make_db(db, [(1, "BTC/USDC:USDC", 0, 0.01, 100.0), (2, "ETH/USDC:USDC", 1, 1.0, 10.0), (3, "SOL/USDC:USDC", 0, 2.0, 5.0)],
            [(1, "BTC/USDC:USDC", "s1", "stoploss", "market", "open", 0.01, 90.0),
             (3, "SOL/USDC:USDC", "s3", "stoploss", "market", "open", 2.0, 4.0)])
    positions = [{"symbol": "BTC/USDC:USDC", "contracts": 0.01}, {"symbol": "ETH/USDC:USDC", "contracts": 2.0},
                 {"symbol": "DOGE/USDC:USDC", "contracts": 50}, {"symbol": "ADA/USDC:USDC", "contracts": 0}]
    orders = [{"id": "s1", "symbol": "BTC/USDC:USDC", "type": "stop", "side": "sell"},
              {"id": "x9", "symbol": "DOGE/USDC:USDC", "type": "limit", "side": "buy"}]
    r = T.reconcile(T.db_state(db), positions, orders, stoploss_on_exchange=True)
    kinds = {(i["kind"], i["pair"]) for i in r["issues"]}
    assert ("position_not_in_db", "DOGE/USDC:USDC") in kinds
    assert ("amount_mismatch", "ETH/USDC:USDC") in kinds
    assert ("trade_without_position", "SOL/USDC:USDC") in kinds
    assert ("order_not_in_db", "DOGE/USDC:USDC") in kinds
    assert ("db_order_not_on_exchange", "SOL/USDC:USDC") in kinds
    assert ("no_exchange_stop", "ETH/USDC:USDC") in kinds
    assert not any(p == "BTC/USDC:USDC" for _, p in kinds) and not r["ok"]


def test_reconcile_clean_and_read_only(tmp_path):
    db = tmp_path / "模拟 账户#1.sqlite"
    make_db(db, [(1, "BTC/USDC:USDC", 0, 0.01, 100.0)], [(1, "BTC/USDC:USDC", "s1", "stoploss", "market", "open", 0.01, 90.0)])
    before = db.read_bytes()
    r = T.reconcile(T.db_state(db), [{"symbol": "BTC/USDC:USDC", "contracts": 0.01}],
                    [{"id": "s1", "symbol": "BTC/USDC:USDC"}], True)
    assert r["ok"] and db.read_bytes() == before


def test_fetch_exchange_tolerates_unsupported_trigger_queries():
    class Api:
        def fetch_positions(self):
            return []

        def fetch_open_orders(self, params=None):
            if params and "stop" in params:
                raise ValueError("unsupported")
            return [{"id": "a"}] if not params else [{"id": "t1"}, {"id": "a"}]

    pos, orders, notes = T.fetch_exchange(Api())
    assert {o["id"] for o in orders} == {"a", "t1"} and len(notes) == 1
