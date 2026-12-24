"""v2.90：影子结算计入止损滑点和资金费，限价要被价格穿过才成交；live.py 纳入评估版本校验。离线。"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest

from s03ft import live
from test_v277_live import BTC, NOW, bounds, con, data, enter, manage, rec, write_bars  # noqa: F401
import test_v282_live_eval as v282

END = NOW.replace(minute=0)                                       # 15:00
T0 = datetime(2026, 12, 21, tzinfo=timezone.utc)


def rates(d, times, rate=0.001, tf="1h", col="open"):
    df = pd.DataFrame({"date": pd.to_datetime(times, utc=True), col: rate})
    df.to_feather(d / f"BTC_USDT_USDT-{tf}-funding_rate.feather")


def every(h, start, n):
    return [start + timedelta(hours=h * i) for i in range(n)]


def pos(con, pid):
    return dict(con.execute("select * from positions where id = ?", (pid,)).fetchone())


def costs(con, pid):
    return [dict(r) for r in con.execute("select * from settlements where position_id = ? order by seq", (pid,))]


@pytest.mark.parametrize("low,filled", [(99.5, False), (99.49, True)])
def test_limit_needs_trade_through(con, data, low, filled):
    b = bounds(limit_valid_min=600)
    pid = rec(b, con, data, [enter(order_type="limit", limit_price=99.5)])["results"][0]["position_id"]
    write_bars(data, BTC, "1h", [100.0] * 202, END + timedelta(hours=2), lows=[99.9] * 201 + [low])
    out = live.update(b, con, END + timedelta(hours=2, minutes=1), data)
    assert (out["filled"] == [pid]) is filled


@pytest.mark.parametrize("high,filled", [(100.5, False), (100.51, True)])
def test_short_limit_needs_trade_through(con, data, high, filled):
    b = bounds(limit_valid_min=600)
    pid = rec(b, con, data, [enter(action="enter_short", stop=105.0, order_type="limit", limit_price=100.5)]
              )["results"][0]["position_id"]
    write_bars(data, BTC, "1h", [100.0] * 202, END + timedelta(hours=2), highs=[100.1] * 201 + [high])
    out = live.update(b, con, END + timedelta(hours=2, minutes=1), data)
    assert (out["filled"] == [pid]) is filled


@pytest.mark.parametrize("action,stop,side", [("enter_long", 98.0, 1), ("enter_short", 102.0, -1)])
def test_stop_pays_slippage_fee_and_funding(con, data, action, stop, side):
    b = bounds()
    pid = rec(b, con, data, [enter(action=action, stop=stop)])["results"][0]["position_id"]
    t = END + timedelta(hours=6)
    write_bars(data, BTC, "1h", [100.0] * 206, t, lows=[99.9] * 205 + ([97.9] if side > 0 else [99.9]),
               highs=[100.1] * 205 + ([102.1] if side < 0 else [100.1]))
    rates(data, every(4, T0, 40))                                 # 持仓期间只结算 16:00、20:00 两次
    assert live.update(b, con, t + timedelta(minutes=1), data)["stopped"] == [pid]
    p, (c,) = pos(con, pid), costs(con, pid)
    slip = b["max_slippage_bp"] / 1e4
    entry, px = 100 * (1 + side * slip), stop * (1 - side * slip)
    risk = abs(entry - stop)
    assert p["entry_price"] == pytest.approx(entry) and c["price"] == pytest.approx(px)
    assert c["slip_r"] == pytest.approx(stop * slip / risk)
    assert c["fee_r"] == pytest.approx(b["shadow"]["fee_bp"] / 1e4 * (entry + px) / risk)
    assert c["funding_r"] == pytest.approx(side * 0.002 * entry / risk)          # 多头付、空头收
    assert p["realized_r"] == pytest.approx(side * (px - entry) / risk - c["fee_r"] - c["funding_r"])


def test_missing_funding_is_flagged_then_filled_once(con, data):
    b = bounds()
    pid = rec(b, con, data, [enter()])["results"][0]["position_id"]
    later = NOW + timedelta(hours=2)
    write_bars(data, BTC, "1h", [100.0] * 202, END + timedelta(hours=2))
    rec(b, con, data, [manage("exit", pid)], wake_id="w2", now=later)
    assert costs(con, pid)[0]["funding_r"] is None
    r = live.report(con)
    assert r["costs"]["funding_missing"] == 1
    before = pos(con, pid)["realized_r"]
    rates(data, every(8, T0, 20))
    assert live.update(b, con, later, data)["funding_filled"] == [pid]
    fund = costs(con, pid)[0]["funding_r"]
    assert fund > 0 and pos(con, pid)["realized_r"] == pytest.approx(before - fund)
    assert live.update(b, con, later, data)["funding_filled"] == []
    assert live.report(con)["costs"]["funding_missing"] == 0


def test_partial_exits_split_costs(con, data):
    b = bounds()
    pid = rec(b, con, data, [enter()])["results"][0]["position_id"]
    rates(data, every(8, T0, 20))
    rec(b, con, data, [manage("reduce", pid, fraction=0.5)], wake_id="w2")
    rec(b, con, data, [manage("exit", pid)], wake_id="w3")
    rows = costs(con, pid)
    assert [r["fraction"] for r in rows] == [0.5, 0.5] and all(r["funding_r"] == 0 for r in rows)
    assert rows[0]["fee_r"] == pytest.approx(rows[1]["fee_r"])


def _p(entry, side=1):
    return {"side": side, "entry_at": live._iso(entry), "entry_price": 100.0, "stop0": 98.0}


def test_funding_coverage_rules():
    entry, full = T0 + timedelta(hours=1), [(t, 0.001) for t in every(8, T0, 10)]
    f = lambda at, r: live._funding_r(_p(entry), 1.0, at, r)       # noqa: E731
    assert f(T0 + timedelta(hours=7), full) == 0                   # 确实没有结算
    assert f(T0 + timedelta(hours=8), full) == 0                   # 结算时刻已平仓，不付
    assert f(T0 + timedelta(hours=9), full) == pytest.approx(0.05)
    assert f(T0 + timedelta(hours=9), []) is None
    assert f(T0 + timedelta(hours=9), full[1:]) is None            # 入场之前没有记录：不知道漏没漏
    assert f(T0 + timedelta(hours=9), full[:1]) is None            # 08:00 那次还没下载到
    assert f(T0 + timedelta(hours=30), full[:2] + full[3:]) is None  # 中间缺一次


def test_rates_merge_files_and_millisecond_jitter(tmp_path):
    rates(tmp_path, [T0 + timedelta(milliseconds=7), T0 + timedelta(hours=8)], tf="8h")
    rates(tmp_path, [T0], tf="1h", col="funding_rate")
    assert [t for t, _ in live._load_rates(tmp_path, BTC)] == [T0, T0 + timedelta(hours=8)]
    (tmp_path / "BTC_USDT_USDT-4h-funding_rate.feather").write_bytes(b"broken")
    assert len(live._load_rates(tmp_path, BTC)) == 2


def test_old_ledger_opens_and_is_not_mixed(tmp_path, data):
    """v2.90 之前的账本：自动补建明细表，旧口径的平仓单独列出。"""
    path = tmp_path / "old.sqlite"
    with closing(live.connect(path)) as c, c:
        pid = rec(bounds(), c, data, [enter()])["results"][0]["position_id"]
        c.execute("update positions set status = 'closed', remaining = 0, realized_r = 5, closed_at = ? where id = ?",
                  (live._iso(NOW), pid))
        c.execute("drop table settlements")
        assert live.report(c)["closed_before_v290"]["n"] == 1       # 只读快照里没有这张表也能汇总
    with closing(live.connect(path)) as c:
        r = live.report(c)
        assert r["closed"]["n"] == 0 and r["closed_before_v290"]["avg_r"] == 5


@pytest.fixture
def study():
    """借用 v2.82 的登记夹具。"""
    case = v282.Evaluation()
    case.setUp()
    case.position()
    yield case
    case.doCleanups()


def test_settlement_code_is_frozen(study, tmp_path):
    receipt = study.register()
    other = tmp_path / "live.py"
    other.write_text("# changed", encoding="utf-8")
    with patch.object(live, "__file__", str(other)), pytest.raises(ValueError, match="影子结算代码"):
        study.settle(receipt)
    assert study.settle(receipt)["groups"]["shadow"]["issues"] == []


@pytest.mark.parametrize("stmt,issue", [("UPDATE settlements SET funding_r=NULL", "有影子平仓缺资金费数据"),
                                        ("DELETE FROM settlements", "有影子平仓按 v2.90 之前的口径结算"),
                                        ("DROP TABLE settlements", "有影子平仓按 v2.90 之前的口径结算")])
def test_incomplete_costs_are_insufficient(study, stmt, issue):
    receipt = study.register()
    study.sql(stmt)
    got = study.settle(receipt)["groups"]["shadow"]
    assert issue in got["issues"] and got["criteria"] == "证据不足"
