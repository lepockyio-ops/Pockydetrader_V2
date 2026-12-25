"""v2.101 审核修复（监控侧）：心跳误报过期、告警转发写日志出错、自动回退看不到止损缺失告警、日志有坏行。

这些测试用真实的 Journal 和通知模块，不用假日志对象：以前的测试都把日志换成了假的，所以没发现。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "monitor"))
sys.path.insert(0, str(ROOT / "user_data" / "strategies"))
sys.path.insert(0, str(ROOT / "tests"))
import agent_policy as AP  # noqa: E402
from agent_spool import SpoolConfig, SpoolNotifier  # noqa: E402
from alerts_core import Alert, AlertConfig  # noqa: E402
from binance_monitor import AutoPauseConfig, BinanceMonitor, Journal, MonitorConfig  # noqa: E402
from openclaw_notify import OpenClawConfig  # noqa: E402
from test_v253_agent_policy import NOW, iso  # noqa: E402
from test_v269_allocate_guard import BalFt, _tuned, alerts as runner, fresh_guard  # noqa: E402


class Stop(BaseException):
    pass


def alert(coin="BTC", rule="stop_missing", ts=None):
    return Alert(coin, rule, "critical", None, None, ts or time.time(), "测试")


# ------------------------------------------------------------------ 心跳
def test_heartbeat_survives_prices_arriving_during_api_read(tmp_path, monkeypatch):
    m = BinanceMonitor(MonitorConfig(pairs=("BTC/USDT:USDT",), venue="okx", journal_path=str(tmp_path / "a.jsonl"), webhook_port=0))

    class Ft:
        def get(self, path):
            time.sleep(0.02)
            m.engine.on_price("BTC", 100.0)                          # 读 API 期间到达的行情，晚于本轮开始时间
            return {"exchange": "okx", "state": "running"} if path == "show_config" else []

    m.ft = Ft()
    for name in ("seed", "start_ws", "start_webhook_server"):
        monkeypatch.setattr(m, name, lambda *a, **k: None)
    monkeypatch.setattr(m, "_make_feed", lambda n: SimpleNamespace(last_price=lambda p: 100.0))
    real, rounds = time.sleep, []

    def sleep(s):
        if s != m.cfg.poll_s:
            return real(s)
        if rounds:
            raise Stop
        rounds.append(1)

    monkeypatch.setattr("binance_monitor.time.sleep", sleep)
    with pytest.raises(Stop):
        m.run_forever()
    assert m.journal.fresh(time.time())
    assert not [r for r in m.journal.read() if r["kind"] == "error"]


def test_health_still_rejects_updates_after_they_were_read(tmp_path):
    j = Journal(str(tmp_path / "a.jsonl"))
    j.update_health(100, [100.3, 90], True, AlertConfig(feed_stale_s=30), 100.5)
    assert j.fresh(100) and j.fresh(119) and not j.fresh(120)          # 到期时间仍按最早的行情算
    j.update_health(100, [100.6, 90], True, AlertConfig(feed_stale_s=30), 100.5)
    assert not j.fresh(100)                                          # 晚于读取时间：时钟有问题


# ------------------------------------------------------------------ 告警转发
def test_spool_forwards_every_alert_in_a_batch(tmp_path):
    m = BinanceMonitor(MonitorConfig(pairs=("BTC/USDT:USDT",), journal_path=str(tmp_path / "a.jsonl"),
                                     agent_spool=SpoolConfig(enabled=True, dir=str(tmp_path / "sp"))))
    m.notifier.start()
    m.handle([alert("BTC"), alert("ETH")])
    assert len(list((tmp_path / "sp").glob("*.md"))) == 2
    kinds = [r["kind"] for r in m.journal.read()]
    assert kinds.count("alert") == 2 and kinds.count("spool_written") == 2


def test_openclaw_worker_survives_first_success(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCLAW_HOOKS_TOKEN", "x" * 32)
    m = BinanceMonitor(MonitorConfig(pairs=("BTC/USDT:USDT",), journal_path=str(tmp_path / "a.jsonl"),
                                     openclaw=OpenClawConfig(enabled=True)))
    posted = []
    m.notifier.session = SimpleNamespace(
        post=lambda *a, **k: posted.append(k["headers"]["Idempotency-Key"]) or SimpleNamespace(status_code=200, headers={}))
    m.notifier.start()
    for c in ("BTC", "ETH", "SOL"):
        m.handle([alert(c)])
    for _ in range(100):
        if len(posted) == 3:
            break
        time.sleep(0.02)
    assert len(posted) == 3 and m.notifier._t.is_alive()


def test_notify_log_failure_does_not_escape(tmp_path, monkeypatch):
    m = BinanceMonitor(MonitorConfig(journal_path=str(tmp_path / "a.jsonl")))

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(m.journal, "write", full)
    m._notify_log({"kind": "openclaw_error", "id": "x"})


# ------------------------------------------------------------------ 日志格式
def test_alert_time_is_text_and_damaged_lines_are_marked(tmp_path):
    p = tmp_path / "a.jsonl"
    j = Journal(str(p))
    j.write("alert", **alert(ts=1_800_000_000.9).to_dict(), to_openclaw=False)
    rec = j.read()[0]
    assert rec["ts"] == "2027-01-15T08:00:00Z" and rec["kind"] == "alert" and rec["rule"] == "stop_missing"
    with p.open("a", encoding="utf-8") as f:
        f.write('{"ts": "2027-01-15T08:0')                           # 写到一半断电
    assert [r["kind"] for r in j.read()] == ["alert"]                 # 末尾半行可能正在写
    j.write("error", where="x")
    recs = j.read()
    assert [r["kind"] for r in recs] == ["alert", "journal_damaged", "error"]
    assert recs[1]["ts"] == recs[2]["ts"]                            # 时间取后面第一条好记录
    p.write_bytes(p.read_bytes() + b"[1]\n\xff\xfe\n")
    assert [(r["kind"], r["ts"]) for r in j.read()[-2:]] == [("journal_damaged", None)] * 2


# ------------------------------------------------------------------ 自动回退
def _service(tmp_path):
    s = _tuned(tmp_path, BalFt("running"))
    assert not s.guard(NOW)["rolled_back"]
    later = NOW + dt.timedelta(minutes=5)
    j = Journal(str(tmp_path / "real.jsonl"))
    s.j.read = j.read
    return s, j, later


def test_guard_rolls_back_on_alert_written_by_real_monitor(tmp_path):
    s, j, later = _service(tmp_path)
    j.write("alert", **alert(ts=(later - dt.timedelta(minutes=1)).timestamp()).to_dict(), to_openclaw=False)
    r = s.guard(later)
    assert r["rolled_back"] and "止损缺失告警：BTC" in r["reasons"]


def test_guard_ignores_alerts_before_last_check(tmp_path):
    s, j, later = _service(tmp_path)
    j.write("alert", **alert(ts=(NOW - dt.timedelta(minutes=1)).timestamp()).to_dict(), to_openclaw=False)
    assert s.guard(later) == {"ok": True, "rolled_back": False, "drawdown_pct": {"default": 0.0}}


@pytest.mark.parametrize("tail,rolled", [('{"ts": "%s", "kind": "x"}\n', False), ("", True)])
def test_guard_does_not_crash_on_damaged_journal(tmp_path, tail, rolled):
    s, j, later = _service(tmp_path)
    old = iso(NOW - dt.timedelta(hours=1))
    j.path.write_text('{"ts": "2026-1\n' + (tail % old if tail else ""), "utf-8")
    r = s.guard(later)
    assert r["rolled_back"] is rolled                                # 旧的坏行不管；时间不明的坏行按可能漏掉告警处理
    if rolled:
        assert any("损坏" in x for x in r["reasons"])


def test_alerts_during_lock_do_not_relock_after_unlock(tmp_path):
    s, j, later = _service(tmp_path)
    j.write("alert", **alert(ts=later.timestamp()).to_dict(), to_openclaw=False)
    assert s.guard(later)["rolled_back"]
    during = later + dt.timedelta(minutes=15)
    j.write("alert", **alert(ts=during.timestamp() - 60).to_dict(), to_openclaw=False)
    assert s.guard(during)["skipped"] == "已锁定"
    (tmp_path / "lock.json").unlink()                                # 用户核对后解锁
    after = during + dt.timedelta(minutes=15)
    fresh_guard(tmp_path, after)
    assert not s.guard(after).get("rolled_back")


def test_safety_issue_treats_recent_damaged_line_as_unknown():
    now = NOW
    old = {"ts": iso(now - dt.timedelta(hours=2)), "kind": "journal_damaged"}
    new = {"ts": iso(now - dt.timedelta(minutes=5)), "kind": "journal_damaged"}
    assert AP.safety_issue([], [old], now, 30) == ""
    assert AP.safety_issue([], [new], now, 30) and AP.safety_issue([], [{**new, "ts": None}], now, 30)


# ------------------------------------------------------------------ 其他真实日志用法
def test_live_gate_manage_reports_success_with_real_journal(tmp_path, monkeypatch):
    import live_gate

    j = Journal(str(tmp_path / "a.jsonl"))
    g = live_gate.LiveGate(None, j)
    monkeypatch.setattr(live_gate.book, "policy", lambda now, reducing=False: {"exchange": "okx"})
    monkeypatch.setattr(g, "_target_ok", lambda b, states: "running")
    monkeypatch.setattr(live_gate.book, "request_manage",
                        lambda *a, **k: {"id": "o1", "kind": "exit", "seq": 1, "duplicate": False})
    r = g.handle({"op": "manage", "decision_id": "a" * 12, "wake_id": "w1"})
    assert r["ok"] and r["kind"] == "exit"
    assert json.loads(j.path.read_text("utf-8"))["request"] == "exit"


# ------------------------------------------------------------------ 自动暂停重试、暂停前是否在运行
class PauseFt:
    def __init__(self, fail=0):
        self.fail, self.calls = fail, 0

    def stopentry(self):
        self.calls += 1
        if self.calls <= self.fail:
            raise OSError("down")

    def get(self, path):
        return {"exchange": "okx", "state": "running"} if path == "show_config" else []


def _pausing(tmp_path, fail=0):
    m = BinanceMonitor(MonitorConfig(pairs=("BTC/USDT:USDT",), venue="okx", journal_path=str(tmp_path / "a.jsonl"),
                                     webhook_port=0, auto_pause=AutoPauseConfig(enabled=True)))
    m.ft = PauseFt(fail)
    return m


def test_failed_auto_pause_is_retried_until_it_works(tmp_path):
    m = _pausing(tmp_path, fail=2)
    a = alert(ts=1000.0)
    m.handle([a])
    assert "auto_paused" not in a.context and m.ft.calls == 1
    m.retry_auto_pause(1010.0)
    m.retry_auto_pause(1020.0)
    m.retry_auto_pause(1030.0)                                       # 已成功，不再调用
    assert m.ft.calls == 3 and not m._pause_failed
    kinds = [r["kind"] for r in m.journal.read()]
    assert kinds.count("auto_pause_error") == 1 and kinds.count("auto_pause") == 1
    assert not m.auto_pause(alert(ts=1100.0)) and m.ft.calls == 3     # 成功后才开始冷却


def test_auto_pause_retry_gives_up_after_cooldown(tmp_path):
    m = _pausing(tmp_path, fail=99)
    m.handle([alert(ts=1000.0)])
    m.retry_auto_pause(1000.0 + 3599)
    m.retry_auto_pause(1000.0 + 3600)
    m.retry_auto_pause(1000.0 + 3610)
    assert m.ft.calls == 2 and m.journal.read()[-1]["where"] == "auto_pause_gave_up"


def test_was_running_is_known_in_every_round(tmp_path, monkeypatch):
    m = _pausing(tmp_path)
    for name in ("seed", "start_ws", "start_webhook_server"):
        monkeypatch.setattr(m, name, lambda *a, **k: None)
    monkeypatch.setattr(m, "_make_feed", lambda n: SimpleNamespace(last_price=lambda p: 100.0))
    real, rounds = time.sleep, []

    def sleep(s):
        if s != m.cfg.poll_s:
            return real(s)
        if len(rounds) == 3:
            raise Stop
        rounds.append(1)

    monkeypatch.setattr("binance_monitor.time.sleep", sleep)
    monkeypatch.setattr(m.engine, "check_positions",                  # 第 3 轮才出现止损缺失，离上次读状态不到 ref_every_s
                        lambda pos, now: [alert()] if len(rounds) == 3 else [])
    with pytest.raises(Stop):
        m.run_forever()
    assert [r["was_running"] for r in m.journal.read() if r["kind"] == "auto_pause"] == [True]


# ------------------------------------------------------------------ Hermes 告警队列
def test_alert_files_always_sort_after_existing_ones(tmp_path):
    n = SpoolNotifier(SpoolConfig(enabled=True, dir=str(tmp_path)), log=lambda d: None)
    ahead = tmp_path / f"{int(time.time() * 1000) + 86_400_000:013d}-old.md"     # 时钟曾经走快一天
    ahead.write_text("x", "utf-8")
    seen = {ahead.name}
    for c in ("ZEC", "BTC", "ADA"):
        n.send(alert(c, ts=1_700_000_000.0))                         # 同一轮的告警时间相同
        new = {p.name for p in tmp_path.glob("*.md")} - seen
        assert len(new) == 1 and min(new) > max(seen)
        seen |= new


def test_alerts_arriving_while_agent_runs_are_handled(tmp_path):
    q = tmp_path / "q"
    q.mkdir()
    (q / f"{1:013d}-a.md").write_text("x", "utf-8")
    seen = []

    def run(cmd, env=None):
        seen.append(Path(cmd[2][1:]).name)
        if len(seen) == 1:
            (q / f"{2:013d}-b.md").write_text("x", "utf-8")
        return SimpleNamespace(returncode=0)

    runner.main(env={"S03_AGENT_SPOOL": str(q), "S03_AGENT_SPOOL_STATE": str(tmp_path / "last")}, run=run)
    assert seen == [f"{1:013d}-a.md", f"{2:013d}-b.md"]


def test_installer_ships_alert_timer():
    text = (ROOT / "deploy/install.sh").read_text("utf-8")
    assert "systemctl enable s03-hermes-alerts.path s03-hermes-alerts.timer" in text
    assert "OnUnitInactiveSec" in (ROOT / "deploy/hermes/systemd/s03-hermes-alerts.timer").read_text("utf-8")


# ------------------------------------------------------------------ 回撤样本、代理时间
def test_drawdown_peak_survives_a_long_window():
    from agent_bounds import add_sample
    from s03ft import live_guard

    st, st2, t0 = {}, {}, NOW
    values = [1000.0] + [900.0 + (i % 7) for i in range(200)]
    for i, v in enumerate(values):
        now = t0 + dt.timedelta(hours=i)
        want = (1000.0 - v) / 1000.0 * 100
        assert add_sample(st, "default", v, now, 365) == pytest.approx(want)
        assert live_guard._drawdown(st2, v, now, 365) == pytest.approx(want)
    assert len(st["equity"]["default"]) < 10 and len(st2["equity"]) < 10
    late = t0 + dt.timedelta(days=365, hours=1)                      # 最高点移出窗口
    assert add_sample(st, "default", 900.0, late, 365) == pytest.approx(6 / 906 * 100)
    assert live_guard._drawdown(st2, 900.0, late, 365) == pytest.approx(6 / 906 * 100)


def test_live_gate_takes_time_after_reading_freqtrade(tmp_path, monkeypatch):
    import live_gate

    g = live_gate.LiveGate(None, Journal(str(tmp_path / "a.jsonl")))
    monkeypatch.setattr(live_gate.book, "policy", lambda now, reducing=False: {"exchange": "okx"})
    read_at = []
    monkeypatch.setattr(g, "_target_ok",
                        lambda b, states: time.sleep(0.01) or read_at.append(dt.datetime.now(dt.timezone.utc)) or "running")
    monkeypatch.setattr(live_gate.book, "request_manage",
                        lambda d, w, now, b, paused: {"id": "o1", "kind": "exit", "duplicate": now < read_at[0]})
    r = g.handle({"op": "manage", "decision_id": "a" * 12, "wake_id": "w1"})
    assert r["ok"] and not r["duplicate"]
