"""v2.85（第三阶段模块 A 改进）：影子结束后跟随、执行库异常告警、对账汇总、逐笔导出。沿用 v2.79 / v2.80 的离线夹具。"""
import json
import sqlite3
import sys
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from s03ft import cli, live, live_order as book
from test_v277_live import BTC, manage
from test_v279_live_orders import NOW, confirm, env, signal, submit  # noqa: F401
from test_v280_live_manage import ask, filled, gate

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "monitor"))
import alerts_core  # noqa: E402
import binance_monitor  # noqa: E402

pytestmark = pytest.mark.real_defaults
LATER = NOW + timedelta(seconds=book.STUCK_S + 5)


def shadow_exit(env, pid, wake="sx"):
    """只在影子账本里平仓（模拟影子止损或交易员平仓后没转给代理）。"""
    assert ask(env, wake, manage("exit", pid))


def pid_of(did):
    with closing(live.connect(live.LIVE_DB)) as con:
        return con.execute("select id from positions where decision_id = ?", (did,)).fetchone()[0]


# ------------------------------------------------------------------ 1 跟随影子
def test_shadow_close_requests_live_exit_once(env):
    oid, pid, t = filled(env)
    assert env.service.handle({"op": "sync"})["synced"] == []          # 影子还开着：什么都不做
    shadow_exit(env, pid)
    got = env.service.handle({"op": "sync"})
    assert got["ok"] and [(d["id"], d["action"], d["shadow"]) for d in got["synced"]] == [(oid, "exit_requested", "closed")]
    assert env.service.handle({"op": "sync"})["synced"] == []          # 只记一次
    assert book.show(oid, NOW)["requests"] == []                       # 不混进交易员的请求（模块 C 逐条核对那张表）
    assert env.s.strategy_exit(BTC, t, NOW, 100.6, None) == "al_shadow_exit"
    assert env.s.strategy_exit(BTC, t, NOW, 100.6, None) == "al_shadow_exit"         # 发出后保持
    f = book.show(oid, NOW)["shadow_follow"]
    assert f["shadow_status"] == "closed" and f["outcome"] == "exit_signalled"
    did, = ask(env, "m9", manage("tighten", pid, stop=99.0)) or [None]
    assert did is None                                                  # 影子已平仓，交易员也不能再管理


def test_trader_exit_forwarded_first_then_sync_skips(env):
    oid, pid, t = filled(env)
    did, = ask(env, "m1", manage("exit", pid))
    assert gate(env, did, "m1")["ok"]
    assert env.service.handle({"op": "sync"})["synced"] == []
    assert [r["wake_id"] for r in book.show(oid, NOW)["requests"]] == ["m1"]


def test_shadow_close_cancels_waiting_and_claimed_orders(env):
    did = submit(env)
    shadow_exit(env, pid_of(did))
    got = env.service.handle({"op": "sync"})["synced"]
    assert [(d["id"], d["action"]) for d in got] == [(did, "cancelled")]
    assert book.show(did, NOW)["state"] == "cancelled"


def test_shadow_close_moves_claimed_to_cancelling(env):
    did = submit(env)
    assert confirm(env, signal(env))
    shadow_exit(env, pid_of(did))
    got = env.service.handle({"op": "sync"})["synced"]
    assert [(d["id"], d["action"]) for d in got] == [(did, "cancelling")]
    assert book.show(did, NOW)["state"] == "cancelling"


def test_sync_works_without_authorization(env):
    oid, pid, t = filled(env)
    shadow_exit(env, pid)
    book.HOLD.touch()                                                   # 已暂停：减少风险的动作照样执行
    assert [d["action"] for d in env.service.handle({"op": "sync"})["synced"]] == ["exit_requested"]


# ------------------------------------------------------------------ 2 异常
def test_issues_stop_missing_and_manage_pending_after_grace(env):
    did = submit(env)
    tag = signal(env)
    assert confirm(env, tag)
    from test_v279_live_orders import trade
    t = trade(tag)                                                      # 已成交但没有交易所止损
    env.s.record_plan_fill(BTC, t, t.orders[0], NOW)
    assert book.issues(NOW) == []                                       # 还在宽限期内
    got = book.issues(LATER)
    assert [(i["id"], i["kind"]) for i in got] == [(did, "stop_missing")] and got[0]["age_s"] >= book.STUCK_S


def test_issues_unverified_claim(env):
    did = submit(env)
    assert confirm(env, signal(env))                                    # 已占用，还没有订单证据
    assert [i["kind"] for i in book.issues(LATER)] == ["unverified"]
    assert book.issues(NOW) == []


def test_issues_follow_pending(env):
    oid, pid, t = filled(env)
    shadow_exit(env, pid)
    env.service.handle({"op": "sync"})
    assert [i["kind"] for i in book.issues(LATER)] == ["follow_pending"]
    env.rpc.get.side_effect = lambda ep: []
    assert env.service.handle({"op": "status"})["pending_follow"] == [oid]
    env.s.strategy_exit(BTC, t, NOW, 100.6, None)
    assert book.issues(LATER) == []


def test_follow_table_added_to_existing_v2_book(env):
    path = book.ROOT / "execution.sqlite"
    with closing(sqlite3.connect(path)) as db, db:
        for name in ("follow_outcome", "shadow_follow"):
            for trig in ("fixed", "kept"):
                db.execute(f"DROP TRIGGER {name}_{trig}")
            db.execute(f"DROP TABLE {name}")
    assert book.issues(NOW) == []                                       # 读的一方：表不存在当作没有记录
    oid, pid, t = filled(env)                                          # 首次写事务时补上
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='shadow_follow'").fetchone()
        db.execute("INSERT INTO shadow_follow VALUES('x','t','closed',NULL)")
        with pytest.raises(sqlite3.DatabaseError):                     # 只追加
            db.execute("DELETE FROM shadow_follow")


def test_issues_manage_pending(env):
    oid, pid, t = filled(env)
    did, = ask(env, "m1", manage("tighten", pid, stop=99.0))
    assert gate(env, did, "m1")["ok"]
    assert [i["kind"] for i in book.issues(LATER)] == ["manage_pending"]
    t.set_custom_data("stop_px", 98.5)
    env.s.manage_plan_stop(t, 100.6, NOW)
    assert book.issues(LATER) == []


def test_monitor_alerts_on_live_book_issues(tmp_path):
    eng = alerts_core.AlertEngine(clock=lambda: 1000.0)
    issue = {"id": "0123456789ab", "pair": BTC, "kind": "verify_cancel", "since": "x", "age_s": 130.0}
    a, = eng.check_live_book([issue])
    assert a.rule == "live_book_stuck" and a.severity == alerts_core.SEV_CRIT and "零成交" in a.detail
    assert eng.check_live_book([issue]) == []                           # 冷却
    off = alerts_core.AlertEngine(alerts_core.AlertConfig(rules_enabled=("stop_missing",)))
    assert off.check_live_book([issue]) == []


def test_monitor_reads_book_and_survives_errors(env, tmp_path):
    cfg = binance_monitor.load_config(None)
    assert cfg.live_book == ""
    path = tmp_path / "m.toml"
    path.write_text(f'live_book = "{book.ROOT / "execution.sqlite"}"\n', "utf-8")
    cfg = binance_monitor.load_config(str(path))
    journal = NS(rows=[], write=lambda kind, **kw: journal.rows.append((kind, kw)))
    m = NS(cfg=cfg, engine=alerts_core.AlertEngine(), journal=journal)
    assert binance_monitor.BinanceMonitor.live_book_issues(m, NOW.timestamp()) == []
    m.cfg = binance_monitor.MonitorConfig(live_book=str(tmp_path / "missing.sqlite"))
    assert binance_monitor.BinanceMonitor.live_book_issues(m, NOW.timestamp()) == []
    assert journal.rows[-1][1]["where"] == "live_book"
    example = (Path(__file__).resolve().parents[1] / "deploy/agent-live/monitor.example.toml").read_text("utf-8")
    assert 'live_book = "/var/lib/s03-ft-live/execution.sqlite"' in example and '"live_book_stuck"' in example


# ------------------------------------------------------------------ 3 对账汇总
def test_reconcile_lists_both_directions():
    orders = [{"id": "0123456789ab", "pair": BTC, "state": "filled"},
              {"id": "0123456789ac", "pair": "ETH/USDT:USDT", "state": "filled"},
              {"id": "0123456789ad", "pair": "SOL/USDT:USDT", "state": "claimed"}]
    trades = [{"trade_id": 1, "pair": BTC, "enter_tag": "al-0123456789ab|x", "is_open": True},
              {"trade_id": 2, "pair": "XRP/USDT:USDT", "enter_tag": "manual", "is_open": True},
              {"trade_id": 3, "pair": "SOL/USDT:USDT", "enter_tag": "al-0123456789ad", "is_open": True}]
    got = book.reconcile(orders, trades)
    assert got == [{"kind": "trade_without_order", "pair": "XRP/USDT:USDT", "trade_id": 2, "id": None},
                   {"kind": "order_without_trade", "pair": "ETH/USDT:USDT", "id": "0123456789ac"}]


def test_gate_status_summary(env):
    oid, pid, t = filled(env)
    cfg = env.rpc.get.return_value
    env.rpc.get.side_effect = lambda ep: [] if ep == "status" else cfg
    got = env.service.handle({"op": "status"})
    assert got["ok"] and got["entry_blocked"] is None and [o["id"] for o in got["orders"]] == [oid]
    assert got["mismatches"] == [{"kind": "order_without_trade", "pair": BTC, "id": oid}]
    assert got["issues"] == [] and got["pending_requests"] == []
    book.HOLD.touch()
    assert "暂停" in env.service.handle({"op": "status"})["entry_blocked"]
    env.rpc.get.side_effect = OSError
    got = env.service.handle({"op": "status"})
    assert got["ok"] and got["mismatches"] is None and "不可用" in got["freqtrade"]
    assert not env.service.handle({"op": "status", "extra": 1})["ok"]


def test_gate_status_includes_risk_module(env, monkeypatch):
    import live_gate
    fake = NS(status=lambda now: {"risk": None, "entry_blocked": ["没有 risk.json（风控未设定，不开仓）"]})
    monkeypatch.setattr(live_gate, "live_risk", fake)
    env.rpc.get.side_effect = lambda ep: []
    got = env.service.handle({"op": "status"})
    assert got["risk"]["set"] is False and got["risk"]["entry_blocked"]


# ------------------------------------------------------------------ 4 逐笔导出
def trades_db(path, rows, risks):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE trades(id INTEGER PRIMARY KEY, pair TEXT, is_short INTEGER, open_rate REAL, close_rate REAL,"
                   " is_open INTEGER, close_profit_abs REAL, open_date TEXT, close_date TEXT, exit_reason TEXT)")
        db.execute("CREATE TABLE trade_custom_data(id INTEGER PRIMARY KEY, ft_trade_id INTEGER, cd_key TEXT, cd_value TEXT)")
        db.executemany("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
        db.executemany("INSERT INTO trade_custom_data(ft_trade_id,cd_key,cd_value) VALUES(?,?,?)", risks)


def test_export_pairs_decision_shadow_and_trade(env, capsys):
    oid, pid, t = filled(env)
    other = submit(env, "lv2", pair="ETH/USDT:USDT", stop=49.3)        # 还在等待，没有交易
    trades_db(book.ROOT / "tradesv3.agent-live-testnet.sqlite",
              [(1, BTC, 0, 100.15, 101.0, 0, 1.7, "2026-01-01", "2026-01-02", "al_agent_exit")],
              [(1, "fw_init_risk", "1.65")])
    shadow_exit(env, pid)
    rows = {r["decision_id"]: r for r in book.export()}                  # 同一时刻提交时按编号排序，这里按编号取
    assert set(rows) == {oid, other}
    first, second = rows[oid], rows[other]
    ref = 100 * (1 + env.b["max_slippage_bp"] / 1e4)
    assert first["decision_id"] == oid and first["side"] == "long" and first["order_type"] == "ioc"
    assert first["shadow"]["status"] == "closed" and first["shadow"]["entry_price"] == pytest.approx(ref)
    assert first["shadow_follow"] is None and first["manage"] == []
    assert first["live"]["trade_id"] == 1 and first["live"]["r"] == pytest.approx(1.7 / 1.65)
    assert first["slippage_bp_vs_shadow"] == pytest.approx(round((100.15 - ref) / ref * 1e4, 2))
    assert second["decision_id"] == other and second["live"] is None and second["state"] == "waiting"
    assert cli.main(["live-order", "export"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] and len(out["rows"]) == 2


def test_export_refuses_tampered_book_and_mismatched_trade(env, capsys):
    oid, pid, t = filled(env)
    trades_db(book.ROOT / "tradesv3.agent-live-testnet.sqlite",
              [(1, BTC, 1, 100.15, None, 1, None, "2026-01-01", None, None)], [])
    with pytest.raises(ValueError):                                      # 方向不符
        book.export()
    assert cli.main(["live-order", "export", "--trades", str(book.ROOT / "nope.sqlite")]) == 1
    assert "导出失败" in json.loads(capsys.readouterr().out)["error"]


def test_cli_routes_sync_and_status_to_gate(monkeypatch, capsys):
    monkeypatch.setenv("S03FT_DRY_RUN", "1")
    for action in ("sync", "status"):
        assert cli.main(["live-order", action, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["op"] == action
