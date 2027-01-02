"""v2.77–v2.78：第三阶段准备。档位 3 与临场边界文件、决策记录核对、事件扫描、影子模式纸面成交与结算、唤醒脚本。
全部离线：合成 K 线、假的子进程。没有任何下单接口。"""
from __future__ import annotations

import copy
import io
import json
import os
import re
import importlib.util
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from s03ft import live

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc
NOW = datetime(2026, 12, 22, 15, 5, tzinfo=UTC)          # 周二，美股开盘后 35 分钟
BTC, ETH, NVDA = "BTC/USDT:USDT", "ETH/USDT:USDT", "NVDA/USDT:USDT"


def _load(name, rel):
    loader = SourceFileLoader(name, str(ROOT / rel))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


wake = _load("s03_hermes_wake_v278", "deploy/bin/s03-hermes-wake")
driver = _load("s03_hermes_live", "deploy/bin/s03-hermes-live")


def bounds(**kw):
    b = json.loads((ROOT / "deploy/agent-live/bounds.example.json").read_text("utf-8"))
    b.update(enabled=True, pair_pool={"crypto": [BTC, ETH], "us_equity": [NVDA]})
    for k, v in kw.items():
        if k in b["wake"] and k not in b:
            b["wake"][k] = v
        else:
            b[k] = v
    return live.check_bounds(b)


def write_bars(d: Path, pair: str, tf: str, closes, end: datetime, highs=None, lows=None, opens=None):
    """以 end 为最后一根 K 线的收盘时间，往前排。"""
    step = {"1h": timedelta(hours=1), "1d": timedelta(days=1)}[tf]
    n = len(closes)
    starts = [end - step * (n - i) for i in range(n)]
    c = np.asarray(closes, float)
    o = np.asarray(opens if opens is not None else np.r_[c[0], c[:-1]], float)
    h = np.asarray(highs if highs is not None else np.maximum(o, c) * 1.001, float)
    lo = np.asarray(lows if lows is not None else np.minimum(o, c) * 0.999, float)
    df = pd.DataFrame({"date": pd.to_datetime(starts, utc=True), "open": o, "high": h, "low": lo, "close": c, "volume": 1.0})
    d.mkdir(parents=True, exist_ok=True)
    stem = pair.replace("/", "_").replace(":", "_")
    df.to_feather(d / f"{stem}-{tf}-futures.feather")


@pytest.fixture
def data(tmp_path):
    d = tmp_path / "futures"
    end = NOW.replace(minute=0)                               # 15:00 收盘的那根是最新一根
    for pair, px in ((BTC, 100.0), (ETH, 50.0), (NVDA, 200.0)):
        write_bars(d, pair, "1h", [px] * 200, end)
        write_bars(d, pair, "1d", [px] * 30, end.replace(hour=0))
    return d


@pytest.fixture
def con(tmp_path):
    c = live.connect(tmp_path / "shadow.sqlite")
    yield c
    c.close()


def enter(pair=BTC, action="enter_long", **kw):
    d = {"pair": pair, "action": action, "reason": "日线突破", "evidence": ["snapshot x 1d close"], "confidence": 0.7,
         "stop": 95.0 if action == "enter_long" else 105.0, "risk_scale": 0.5, "order_type": "ioc",
         "invalidation": "跌回区间", "expected_hold_days": 2}
    d.update(kw)
    if d["order_type"] == "ioc":
        d.pop("limit_price", None)
    return d


def manage(action, pid, pair=BTC, **kw):
    d = {"pair": pair, "action": action, "reason": "管理", "evidence": ["持仓"], "confidence": 0.7, "position_id": pid, **kw}
    return d


def rec(b, con, data, decisions, wake_id="w1", now=NOW, events=None, status="ok"):
    payload = {"wake_id": wake_id, "events": events or {}, "decisions": decisions, "status": status}
    return live.record(b, "3", payload, con, now, data, news_file="", events_file="")


# ------------------------------------------------------------------ v2.77 边界与档位
def test_example_bounds_parse_and_ship_disabled():
    raw = json.loads((ROOT / "deploy/agent-live/bounds.example.json").read_text("utf-8"))
    assert live.check_bounds(copy.deepcopy(raw))["enabled"] is False and raw["mode"] == "shadow"


@pytest.mark.parametrize("change,msg", [
    (lambda b: b.pop("max_open"), "缺"),
    (lambda b: b.update(extra=1), "多"),
    (lambda b: b.update(mode="live"), "mode"),
    (lambda b: b.update(order_types=["market"]), "市价"),
    (lambda b: b.update(max_risk_scale=1.5), "max_risk_scale"),
    (lambda b: b.update(pair_pool={"crypto": ["btc"]}), "交易对格式"),
    (lambda b: b.update(pair_pool={"crypto": [BTC], "us_equity": [BTC]}), "重复"),
    (lambda b: b["wake"].update(events=["interval", "moon"]), "wake.events"),
    (lambda b: b.update(authorized_from="2026-12-22T00:00:00"), "时区"),
    (lambda b: b.update(max_new_per_day=True), "max_new_per_day"),
])
def test_bounds_rejects_bad_fields(change, msg):
    b = json.loads((ROOT / "deploy/agent-live/bounds.example.json").read_text("utf-8"))
    change(b)
    with pytest.raises(ValueError, match=msg):
        live.check_bounds(b)


def test_level_and_bounds_files_must_be_protected(tmp_path):
    d = tmp_path / "agent-live"
    d.mkdir()
    uid = os.getuid()
    assert live.load_bounds(d, uid) is None and live.read_level(d, uid) is None
    (d / "bounds.json").write_text((ROOT / "deploy/agent-live/bounds.example.json").read_text("utf-8"))
    (d / "agent-level").write_text("3\n")
    os.chmod(d / "bounds.json", 0o644)
    os.chmod(d / "agent-level", 0o644)
    assert live.load_bounds(d, uid)["mode"] == "shadow" and live.read_level(d, uid) == "3"
    os.chmod(d / "bounds.json", 0o664)
    with pytest.raises(ValueError, match="不可写"):
        live.load_bounds(d, uid)
    with pytest.raises(ValueError, match="不可写"):
        live.read_level(d, uid + 1)                               # 不是指定的拥有者
    os.chmod(d / "bounds.json", 0o644)
    (d / "bounds.json").write_text('{"enabled": true, "enabled": false}')
    with pytest.raises(ValueError, match="重复"):
        live.load_bounds(d, uid)


def test_blocked_reason():
    b = bounds()
    assert live.blocked_reason(None, "3", NOW).startswith("没有边界文件")
    assert "enabled" in live.blocked_reason({**b, "enabled": False}, "3", NOW)
    assert "档位" in live.blocked_reason(b, "2", NOW)
    assert "authorized_from" in live.blocked_reason({**b, "authorized_from": "2027-01-01T00:00:00+00:00"}, "3", NOW)
    assert live.blocked_reason(b, "3", NOW) is None
    with pytest.raises(ValueError, match="未授权"):
        live.record(b, "2", {"wake_id": "w"}, None, NOW, ".")


@pytest.mark.parametrize("d,msg", [
    ({**enter(), "action": "buy"}, "action"),
    ({**enter(), "size_usd": 100}, "字段"),
    (enter(order_type="limit"), "字段"),                           # 限价单缺 limit_price
    (enter(order_type="market"), "order_type"),
    ({**enter(), "reason": "a\nb"}, "reason"),
    ({**enter(), "evidence": []}, "evidence"),
    ({**enter(), "confidence": 1.2}, "confidence"),
    (manage("reduce", "0123456789ab", fraction=1), "fraction"),
    (manage("exit", "xyz"), "position_id"),
])
def test_shape_rejects(d, msg):
    with pytest.raises(ValueError, match=msg):
        live.shape(d)


# ------------------------------------------------------------------ v2.78 影子模式：记录
def test_ioc_entry_is_paper_filled_at_worst_slippage(con, data):
    b = bounds()
    r = rec(b, con, data, [enter()])["results"][0]
    assert r["accepted"] and r["paper_fill"] == pytest.approx(100 * (1 + b["max_slippage_bp"] / 1e4))
    pos = live.positions(con)
    assert len(pos) == 1 and pos[0]["status"] == "open" and pos[0]["stop0"] == 95.0
    with pytest.raises(ValueError, match="已经记录过"):
        rec(b, con, data, [])


def test_entry_checks_collect_every_reason(con, data):
    b = bounds(directions=["long"], min_confidence=0.8)
    bad = enter(action="enter_short", risk_scale=0.9, confidence=0.5, expected_hold_days=30, stop=99.0)
    r = rec(b, con, data, [bad, enter(pair="DOGE/USDT:USDT")])["results"]
    rej = " ".join(r[0]["rejections"])
    for word in ("directions", "max_risk_scale", "min_confidence", "max_hold_days", "错误的一侧"):
        assert word in rej
    assert r[1]["rejections"][0] == "交易对不在 pair_pool"
    assert live.positions(con) == []


def test_entry_limits_open_daily_pair_and_cooldown(con, data):
    b = bounds(max_open=2, max_new_per_day=2, pair_cooldown_h=12)
    r = rec(b, con, data, [enter(), enter(), enter(pair=ETH, stop=45.0), enter(pair=NVDA, stop=190.0)])["results"]
    assert [x["accepted"] for x in r] == [True, False, True, False]
    assert "已有持仓" in " ".join(r[1]["rejections"]) and "max_open" in " ".join(r[3]["rejections"])
    pid = r[0]["position_id"]
    assert rec(b, con, data, [manage("exit", pid)], wake_id="w2")["results"][0]["accepted"]
    r = rec(b, con, data, [enter()], wake_id="w3")["results"][0]
    assert "冷却" in " ".join(r["rejections"]) and "max_new_per_day" in " ".join(r["rejections"])


def test_stale_price_and_limit_chasing_rejected(con, data):
    b = bounds()
    late = NOW + timedelta(hours=3)
    r = rec(b, con, data, [enter()], now=late)["results"][0]
    assert "行情过期" in " ".join(r["rejections"])
    r = rec(b, con, data, [enter(order_type="limit", limit_price=101.0)], wake_id="w2")["results"][0]
    assert "追价" in " ".join(r["rejections"])


def test_us_equity_closed_market_and_earnings(con, data, tmp_path):
    b = bounds()
    sat = datetime(2026, 12, 26, 15, 5, tzinfo=UTC)
    write_bars(data, NVDA, "1h", [200.0] * 50, sat.replace(minute=0))
    r = rec(b, con, data, [enter(pair=NVDA, stop=190.0)], now=sat)["results"][0]
    assert "休市" in " ".join(r["rejections"])
    ev = tmp_path / "events.json"
    ev.write_text(json.dumps({"generated_at": "2026-12-22T00:00:00Z",
                              "events": [{"symbol": "NVDA", "time_utc": "2026-12-22T21:00:00Z", "type": "earnings"}]}))
    payload = {"wake_id": "w2", "events": {}, "decisions": [enter(pair=NVDA, stop=190.0)]}
    r = live.record(b, "3", payload, con, NOW, data, news_file="", events_file=str(ev))["results"][0]
    assert "财报" in " ".join(r["rejections"])


def test_unusable_earnings_data_blocks_us_entries_only(con, data, tmp_path):
    """v2.81.3：财报文件不可用时不能当作“没有财报”。"""
    now = datetime(2026, 12, 22, 16, 5, tzinfo=UTC)                          # 周二盘中
    write_bars(data, NVDA, "1h", [200.0] * 50, now.replace(minute=0))
    n = iter(range(1, 100))

    def why(path, b=None, pair=NVDA):
        payload = {"wake_id": f"u{next(n)}", "events": {}, "decisions": [enter(pair=pair, stop=190.0 if pair == NVDA else 95.0)]}
        r = live.record(b or bounds(), "3", payload, con, now, data, news_file="", events_file=str(path))["results"][0]
        return " ".join(r["rejections"])

    def cal(name, generated):
        p = tmp_path / name
        p.write_text(json.dumps({"generated_at": generated, "events": []}))
        return p
    bad = tmp_path / "bad.json"
    bad.write_text("坏的", "utf-8")
    assert "未配置" in why("") and "不存在" in why(tmp_path / "none.json") and "无效" in why(bad)
    assert "过期" in why(cal("old.json", "2026-12-19T16:00:00Z"))
    assert "财报" not in why("", pair=BTC)
    assert "财报" not in why("", bounds(earnings_block_h=0))
    assert "财报" not in why(cal("ok.json", "2026-12-22T06:40:00Z"))


def test_earnings_file_is_readable_by_agent_account(tmp_path):
    """v2.81.3：财报文件由 s03trader 生成、影子模式的 agent 账号读取，所以目录要能进入、文件要对其他用户可读。"""
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[1]
    unit = (root / "deploy/systemd/s03-equity-events.service").read_text("utf-8")
    conf = dict(x.split("=", 1) for x in unit.splitlines() if "=" in x and not x.startswith("#"))
    assert conf["StateDirectory"] == "s03-events" and int(conf["StateDirectoryMode"], 8) & 0o005 == 0o005
    out = tmp_path / "equity_events.json"
    code = f"import os, equity_events as e; os.umask(0o{conf['UMask']}); e.write_atomic({str(out)!r}, {{'events': []}})"
    subprocess.run([sys.executable, "-c", code], cwd=root / "monitor", check=True)
    mode = os.stat(out).st_mode & 0o777
    assert mode & 0o004 and not mode & 0o022                                # 其他用户可读，但只有属主能写


def test_tighten_reduce_exit(con, data):
    b = bounds()
    pid = rec(b, con, data, [enter()])["results"][0]["position_id"]
    r = rec(b, con, data, [manage("tighten", pid, stop=94.0), manage("tighten", pid, stop=101.0)], wake_id="w2")["results"]
    assert "更紧" in " ".join(r[0]["rejections"]) and "越过" in " ".join(r[1]["rejections"])
    assert rec(b, con, data, [manage("tighten", pid, stop=97.0)], wake_id="w3")["results"][0]["accepted"]
    assert rec(b, con, data, [manage("reduce", pid, fraction=0.5)], wake_id="w4")["results"][0]["fraction"] == 0.5
    assert rec(b, con, data, [manage("exit", pid)], wake_id="w5")["results"][0]["fraction"] == 0.5
    pos = dict(con.execute("select * from positions where id = ?", (pid,)).fetchone())
    assert pos["status"] == "closed" and pos["close_reason"] == "agent_exit"
    assert pos["realized_r"] < 0                                     # 进出都按最不利滑点，再扣费用
    r = rec(b, con, data, [manage("hold", pid)], wake_id="w6")["results"][0]
    assert "closed" in r["rejections"][0]
    r = rec(b, con, data, [manage("exit", pid, pair=ETH)], wake_id="w7")["results"][0]
    assert not r["accepted"]


def test_invalid_trader_output_still_records_the_wake(con, data):
    out = rec(bounds(), con, data, [], status="trader_invalid", events={BTC: [{"event": "breakout", "detail": "x"}]})
    assert out["results"] == []
    assert con.execute("select status from wakes").fetchone()[0] == "trader_invalid"
    assert con.execute("select event from fired").fetchone()[0] == "breakout"
    r = rec(bounds(), con, data, [{"action": "enter_long"}, "x"], wake_id="w2")["results"]
    assert all(x["accepted"] is False and x["rejections"][0].startswith("格式") for x in r)


# ------------------------------------------------------------------ v2.78 影子模式：结算
def test_stop_settles_on_later_bar_with_gap_at_open(con, data):
    b = bounds()
    pid = rec(b, con, data, [enter()])["results"][0]["position_id"]
    end = NOW.replace(minute=0)
    later = [100.0] * 200 + [99.0, 93.0]
    write_bars(data, BTC, "1h", later, end + timedelta(hours=2), opens=[100.0] * 200 + [100.0, 94.0])
    out = live.update(b, con, end + timedelta(hours=2, minutes=1), data)
    assert out["stopped"] == [pid]
    pos = dict(con.execute("select * from positions where id = ?", (pid,)).fetchone())
    fill = 100 * (1 + b["max_slippage_bp"] / 1e4)
    px = 94.0 * (1 - b["max_slippage_bp"] / 1e4)                      # v2.90：止损再计入滑点上限
    expect = (px - fill) / (fill - 95.0) - b["shadow"]["fee_bp"] / 1e4 * (fill + px) / (fill - 95.0)
    assert pos["status"] == "closed" and pos["close_reason"] == "stop" and pos["realized_r"] == pytest.approx(expect)


def test_limit_fills_only_after_decision_then_expires(con, data):
    b = bounds(limit_valid_min=120)
    end = NOW.replace(minute=0)
    pend = rec(b, con, data, [enter(order_type="limit", limit_price=99.5)])["results"][0]
    assert "pending_until" in pend
    # 决定之前那根（14:00–15:00）跌到 99 也不算成交
    write_bars(data, BTC, "1h", [100.0] * 199 + [99.2], end, lows=[99.9] * 199 + [99.0])
    assert live.update(b, con, NOW + timedelta(minutes=1), data)["filled"] == []
    # 决定所在那根（15:00–16:00）也不算；16:00 开始的那根触及限价才成交
    write_bars(data, BTC, "1h", [100.0] * 199 + [99.2, 99.8, 99.8], end + timedelta(hours=2),
               lows=[99.9] * 199 + [99.0, 99.0, 99.4])                # 99.4 < 99.5：穿过
    out = live.update(b, con, end + timedelta(hours=2, minutes=1), data)
    assert out["filled"] == [pend["position_id"]]
    assert live.positions(con)[0]["entry_price"] == 99.5
    pend2 = rec(b, con, data, [enter(pair=ETH, stop=45.0, order_type="limit", limit_price=49.0)], wake_id="w2",
                now=end + timedelta(hours=1, minutes=5))
    pid2 = pend2["results"][0]["position_id"]
    write_bars(data, ETH, "1h", [50.0] * 204, end + timedelta(hours=4))
    out = live.update(b, con, end + timedelta(hours=4, minutes=1), data)
    assert pid2 in out["expired"]


def test_report_summarises_without_thresholds(con, data):
    b = bounds()
    pid = rec(b, con, data, [enter(), enter(pair=ETH, confidence=0.9, stop=45.0)],
              events={BTC: [{"event": "breakout", "detail": "x"}]})["results"][0]["position_id"]
    rec(b, con, data, [manage("exit", pid), enter(pair="X/USDT:USDT")], wake_id="w2")
    r = live.report(con)
    assert r["mode"] == "shadow" and r["closed"]["n"] == 1 and r["positions"]["open"] == 1
    assert "breakout" in r["by_event"] and r["rejections"]["交易对不在"] == 1
    assert r["wakes"] == {"ok": 2} and "不是上线判定" in " ".join(r["notes"])


# ------------------------------------------------------------------ v2.78 唤醒
def test_scan_interval_events_and_cooldown(con, data):
    b = bounds(interval_h=4, event_cooldown_h=4, us_window_min=60)
    end = NOW.replace(minute=0)
    s = live.scan(b, data, NOW, con, news_file="", events_file="")
    assert s["due"] and s["interval_due"] and s["pairs"].get(NVDA, [{}])[0].get("event") == "us_open"
    write_bars(data, BTC, "1d", [100.0] * 29 + [110.0], end.replace(hour=0))
    hi = [50.0] * 200
    write_bars(data, ETH, "1h", hi, end, highs=[50.05] * 199 + [60.0], lows=[49.95] * 199 + [49.0])
    rec(b, con, data, [], events={BTC: [{"event": "breakout", "detail": "x"}]})
    s = live.scan(b, data, NOW + timedelta(minutes=15), con, news_file="", events_file="")
    assert not s["interval_due"] and BTC not in s["pairs"]                     # 突破在冷却中
    assert [e["event"] for e in s["pairs"][ETH]] == ["vol_spike"]
    s = live.scan(b, data, NOW + timedelta(hours=4, minutes=1), con, news_file="", events_file="")
    assert s["interval_due"]


# ------------------------------------------------------------------ 唤醒脚本与角色
class Fake:
    def __init__(self, bounds_body, scan_body, trader_out=None):
        self.calls, self.b, self.s, self.t = [], bounds_body, scan_body, trader_out
        self.recorded = None

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if cmd[0].endswith("freqtrade"):
            assert Path(cmd[cmd.index("--userdir") + 1]).is_dir()             # v2.108：目录不存在时真的 freqtrade 会报错退出
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[0] == driver.WAKE:
            body = json.loads(kw["input"])
            out = self.t(body) if callable(self.t) else self.t
            return SimpleNamespace(returncode=0, stdout=out if isinstance(out, str) else json.dumps(out), stderr="")
        sub = cmd[1:3]
        body = {"ok": True}
        if sub == ["live", "bounds"]:
            body = self.b
        elif sub == ["live", "scan"]:
            body = self.s
        elif sub == ["live", "positions"]:
            body = {"ok": True, "positions": []}
        elif sub == ["market", "snapshot"]:
            pair = cmd[cmd.index("--pair") + 1]
            body = {"ok": True, "snapshot_id": "s-" + pair, "snapshot": {"pair": pair, "executable": False}}
        elif sub == ["live", "record"]:
            self.recorded = json.loads(kw["input"])
            body = {"ok": True, "results": []}
        return SimpleNamespace(returncode=0, stdout=json.dumps(body), stderr="")

    def names(self):
        return [c[0][0] if c[0][0] in (driver.WAKE,) or c[0][0].endswith("freqtrade") else " ".join(c[0][1:3]) for c in self.calls]


def _env(tmp_path):
    return {"S03_LIVE_DATA_DIR": str(tmp_path / "futures"), "S03_LIVE_LOG": str(tmp_path / "log.jsonl"), "HOME": str(tmp_path)}


def _bounds_body():
    return {"ok": True, "blocked_reason": None, "bounds": bounds()}


def test_driver_skips_when_blocked(tmp_path):
    f = Fake({"ok": True, "blocked_reason": "档位不是 3", "bounds": bounds()}, {})
    assert driver.main(["scan"], run=f, env=_env(tmp_path)) == 0
    assert f.names() == ["live bounds"]
    assert json.loads((tmp_path / "log.jsonl").read_text().splitlines()[-1])["event"] == "skipped"


def test_driver_not_due_never_wakes_trader(tmp_path):
    f = Fake(_bounds_body(), {"ok": True, "due": False, "pairs": {}})
    assert driver.main(["scan"], run=f, env=_env(tmp_path)) == 0
    assert driver.WAKE not in f.names() and "live record" not in f.names()
    assert f.names()[:4] == ["live bounds", f.calls[1][0][0], "live update", "live scan"]


def test_driver_event_wake_records_trader_decisions(tmp_path):
    scan = {"ok": True, "due": True, "interval_due": False, "pairs": {ETH: [{"event": "vol_spike", "detail": "x"}]},
            "us_session": {}}
    seen = {}

    def trader(body):
        seen.update(body)
        return {"wake_id": body["wake_id"], "decisions": [enter(pair=ETH, stop=45.0)]}
    f = Fake(_bounds_body(), scan, trader)
    now = lambda: NOW                                                       # noqa: E731
    assert driver.main(["scan"], run=f, env=_env(tmp_path), now=now) == 0
    assert list(seen["snapshots"]) == [ETH] and seen["mode"] == "live" and seen["positions"] == []
    assert "pair_pool" in seen["bounds"] and "authorized_from" not in seen["bounds"]
    assert f.recorded["status"] == "ok" and f.recorded["decisions"][0]["pair"] == ETH
    assert f.recorded["wake_id"] == seen["wake_id"] and re.fullmatch(r"lv\d{14}", seen["wake_id"])
    wake_cmd = next(c for c in f.calls if c[0][0] == driver.WAKE)[0]
    assert wake_cmd[1:] == ["s03-live-trader", "live"]


@pytest.mark.parametrize("out", ["不是 JSON", {"wake_id": "other", "decisions": []}, {"wake_id": None, "decisions": [], "x": 1}])
def test_driver_invalid_trader_output_recorded_as_invalid(tmp_path, out):
    scan = {"ok": True, "due": True, "interval_due": True, "pairs": {}, "us_session": {}}
    f = Fake(_bounds_body(), scan, out)
    assert driver.main(["scan"], run=f, env=_env(tmp_path), now=lambda: NOW) == 1
    assert f.recorded["status"] == "trader_invalid" and f.recorded["decisions"] == []
    assert set(f.recorded["events"]) == {BTC, ETH, NVDA}                       # 定时唤醒：整个合约池


def test_driver_needs_data_dir_and_1h(tmp_path):
    f = Fake(_bounds_body(), {})
    assert driver.main(["scan"], run=f, env={"S03_LIVE_LOG": str(tmp_path / "l")}) == 0 and f.calls == []
    env = {**_env(tmp_path), "S03_LIVE_TF": "15m 4h"}
    assert driver.main(["scan"], run=f, env=env) == 0 and f.calls == []
    assert driver.main(["trade"], run=f, env=_env(tmp_path)) == 2


def test_wake_live_trader_only_delegation(tmp_path, capsys):
    roles = tmp_path / "roles"
    roles.mkdir()
    (roles / "s03-live-trader.md").write_text("临场说明", "utf-8")
    env = {"S03_HERMES_WORKDIR": str(tmp_path), "S03_ROLES_DIR": str(roles), "S03_HERMES_DELIVER": "telegram"}
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"wake_id": "lv1", "decisions": []}), stderr="")
    body = {"mode": "live", "wake_id": "lv1", "snapshots": {"x": "y" * 100000}}          # 超过计划交易员的 64 KB 上限
    assert wake.main(["s03-live-trader", "live"], env=env, run=run, stdin=io.StringIO(json.dumps(body))) == 0
    cmd, kw = calls[0]
    assert cmd[cmd.index("--toolsets") + 1] == "delegation" and "临场说明" in kw["input"] and "外部数据" in kw["input"]
    assert wake.main(["s03-live-trader", "trade"], env=env, run=run, stdin=io.StringIO("{}")) == 2


def test_role_docs_units_and_no_order_interface():
    role = (ROOT / "deploy/hermes/roles/s03-live-trader.md").read_text("utf-8")
    assert "禁止执行命令" in role and "不放宽止损" in role and "影子模式" in role and "外部数据" in role
    assert "`s03-live-trader`" in (ROOT / "deploy/hermes/AGENTS.md").read_text("utf-8")
    unit = (ROOT / "deploy/hermes/systemd/s03-wake-live.service").read_text("utf-8")
    assert "s03-hermes-live scan" in unit and "@AGENT_USER@" in unit
    inst = (ROOT / "deploy/install.sh").read_text("utf-8")
    assert "s03-hermes-live" in inst and "enable --now s03-wake-live" not in inst.replace("由你 systemctl enable --now s03-wake-live", "")
    for p in ("s03ft/live.py", "deploy/bin/s03-hermes-live"):
        src = (ROOT / p).read_text("utf-8")
        assert not re.search(r"forceenter|forceexit|create_order|ccxt|/api/v1/", src.replace("forceenter / forceexit", ""))


def test_cli_bounds_and_record(monkeypatch, tmp_path, data, capsys):
    import importlib

    import s03ft.cli as c
    importlib.reload(c)
    d = tmp_path / "agent-live"
    d.mkdir()
    (d / "bounds.json").write_text(json.dumps(bounds()))
    (d / "agent-level").write_text("3")
    monkeypatch.setattr(live, "LIVE_DIR", str(d))
    monkeypatch.setattr(live, "LIVE_DB", str(tmp_path / "db.sqlite"))
    monkeypatch.setattr(live, "OWNER_UID", os.getuid())
    monkeypatch.setenv("S03_LIVE_NOW", NOW.isoformat())
    monkeypatch.setenv("S03_NEWS_FILE", "")
    monkeypatch.setenv("S03_EQUITY_EVENTS_FILE", "")
    assert c.main(["live", "bounds"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["blocked_reason"] is None and out["agent_level"] == "3" and "无" in out["orders"]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"wake_id": "c1", "decisions": [enter()]})))
    assert c.main(["live", "record", "--data-dir", str(data)]) == 0
    assert json.loads(capsys.readouterr().out)["results"][0]["accepted"]
    assert c.main(["live", "record"]) == 1 and "data-dir" in capsys.readouterr().out
    assert c.main(["live", "positions"]) == 0 and len(json.loads(capsys.readouterr().out)["positions"]) == 1
    (d / "agent-level").write_text("2")
    assert c.main(["live", "scan", "--data-dir", str(data)]) == 0
    assert "档位" in json.loads(capsys.readouterr().out)["blocked_reason"]
