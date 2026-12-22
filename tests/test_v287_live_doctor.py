"""v2.87（第三阶段模块 A）：影子模式上线体检。临时目录模拟服务器的文件布局，不切换账号、不联网、不改系统文件。"""
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest

from s03ft import cli, live, live_doctor as doc  # noqa: F401
from test_v277_live import BTC, ETH, NOW, NVDA, bounds, write_bars

AGENT = 54321                                       # 一个不存在的 uid：按“其他用户”的权限位判断


def agent(gids=()):
    a = doc.Account.__new__(doc.Account)
    a.name, a.uid, a.gids = "agent", AGENT, set(gids)
    return a


@pytest.fixture
def server(tmp_path, monkeypatch):
    """一套全部就绪的影子模式布局。文件都归运行测试的账号（CI 上不是 root），agent 按“其他用户”判断。"""
    monkeypatch.setattr(live, "OWNER_UID", os.getuid())
    r = tmp_path
    os.chmod(r, 0o755)
    live_dir = r / "etc/s03/agent-live"
    live_dir.mkdir(parents=True)
    (live_dir / "bounds.json").write_text(json.dumps(bounds(earnings_block_h=24)), "utf-8")
    (live_dir / "agent-level").write_text("3", "utf-8")
    data = r / "var/lib/s03-live/data/futures"
    for pair, px in ((BTC, 100.0), (ETH, 50.0), (NVDA, 200.0)):
        write_bars(data, pair, "1h", [px] * 10, NOW.replace(minute=0))
    events = r / "var/lib/s03-events/equity_events.json"
    events.parent.mkdir(parents=True)
    events.write_text(json.dumps({"generated_at": NOW.isoformat(), "events": []}), "utf-8")
    news = r / "var/lib/s03-news/news_blocks.json"
    news.parent.mkdir(parents=True)
    news.write_text(json.dumps({"generated_at": NOW.isoformat(), "sources": {}}), "utf-8")
    env = r / "etc/s03/live.env"
    env.write_text("S03_LIVE_DIR=/etc/s03/agent-live\nS03_LIVE_DB=/var/lib/s03-live/shadow.sqlite\n"
                   "S03_LIVE_DATA_DIR=/var/lib/s03-live/data/futures\nS03_LIVE_TF=15m 1h 4h 1d\n"
                   "S03_EQUITY_EVENTS_FILE='/var/lib/s03-events/equity_events.json'\n"
                   "S03_NEWS_FILE=/var/lib/s03-news/news_blocks.json\n", "utf-8")
    script = r / doc.WAKE_SCRIPT.lstrip("/")
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n")
    role = r / doc.ROLE.lstrip("/")
    role.parent.mkdir(parents=True)
    role.write_text("role")
    units = r / "etc/systemd/system"
    (units / "timers.target.wants").mkdir(parents=True)
    for u in ("s03-wake-live.service", "s03-wake-live.timer"):
        (units / u).write_text("[Unit]")
    for d, _, files in os.walk(r):
        os.chmod(d, 0o755)
        for f in files:
            os.chmod(Path(d) / f, 0o644)
    os.chmod(script, 0o755)
    os.chmod(r / "var/lib/s03-live", 0o777)                          # agent 可写（真实部署是 agent 拥有、0750）
    return r


def run(server, a=None, **kw):
    d = doc.Doctor(a or agent(), "/etc/s03/live.env", NOW + timedelta(minutes=5), root=str(server),
                   unit_dir="/etc/systemd/system", **kw)
    return d.run()


def status(r):
    return {c["item"]: c["status"] for c in r["checks"]}


def test_all_ready_passes_and_reports_timer_off(server):
    r = run(server)
    s = status(r)
    assert r["ok"], [c for c in r["checks"] if c["status"] != "pass"]
    assert s["定时器启用"] == "warn" and s["财报文件"] == "pass" and s["新闻文件"] == "pass"
    (server / "etc/systemd/system/timers.target.wants/s03-wake-live.timer").write_text("")
    assert status(run(server))["定时器启用"] == "pass"


def test_unreadable_earnings_file_is_caught(server):
    """v2.81.3 发现的情况：财报文件 0640、agent 账号不在属组 → 影子模式的财报检查读不到。"""
    f = server / "var/lib/s03-events/equity_events.json"
    os.chmod(f, 0o640)
    r = run(server)
    assert not r["ok"]
    bad = next(c for c in r["checks"] if c["item"] == "agent 账号能读财报文件")
    assert bad["status"] == "fail" and "UMask=0022" in bad["fix"]
    assert run(server, agent(gids={f.stat().st_gid}))["ok"]           # 在属组里就能读


def test_earnings_required_only_when_bounds_use_it(server):
    env = server / "etc/s03/live.env"
    env.write_text(env.read_text("utf-8").replace("S03_EQUITY_EVENTS_FILE='/var/lib/s03-events/equity_events.json'",
                                                  "S03_EQUITY_EVENTS_FILE="), "utf-8")
    assert status(run(server))["财报文件"] == "fail"
    b = server / "etc/s03/agent-live/bounds.json"
    cfg = json.loads(b.read_text("utf-8"))
    cfg["pair_pool"].pop("us_equity")
    b.write_text(json.dumps(cfg), "utf-8")
    assert status(run(server))["财报文件"] == "pass"


def test_stale_or_invalid_earnings(server):
    f = server / "var/lib/s03-events/equity_events.json"
    f.write_text(json.dumps({"generated_at": (NOW - timedelta(days=4)).isoformat(), "events": []}), "utf-8")
    assert status(run(server))["财报文件"] == "fail"
    f.write_text("{", "utf-8")
    assert status(run(server))["财报文件"] == "fail"


def test_news_required_when_wake_event(server):
    f = server / "var/lib/s03-news/news_blocks.json"
    f.write_text(json.dumps({"generated_at": (NOW - timedelta(hours=2)).isoformat(), "sources": {}}), "utf-8")
    assert status(run(server))["新闻文件"] == "fail"                    # 过期
    env = server / "etc/s03/live.env"
    env.write_text(env.read_text("utf-8").replace("S03_NEWS_FILE=/var/lib/s03-news/news_blocks.json", "S03_NEWS_FILE="),
                   "utf-8")
    b = server / "etc/s03/agent-live/bounds.json"
    cfg = json.loads(b.read_text("utf-8"))
    assert "news" in cfg["wake"]["events"]
    assert status(run(server))["新闻文件"] == "fail"                    # 唤醒事件要用，却没配置
    cfg["wake"]["events"] = [e for e in cfg["wake"]["events"] if e != "news"]
    b.write_text(json.dumps(cfg), "utf-8")
    assert status(run(server))["新闻文件"] == "pass"


def test_level_bounds_and_permissions(server):
    (server / "etc/s03/agent-live/agent-level").write_text("2", "utf-8")
    assert status(run(server))["档位与边界文件"] == "fail"
    (server / "etc/s03/agent-live/agent-level").write_text("3", "utf-8")
    os.chmod(server / "etc/s03/agent-live/bounds.json", 0o666)          # 其他人可写
    got = next(c for c in run(server)["checks"] if c["item"] == "档位与边界文件")
    assert got["status"] == "fail" and "chown root:root" in got["fix"]


def test_missing_env_and_missing_1h(server):
    env = server / "etc/s03/live.env"
    env.write_text(env.read_text("utf-8").replace("S03_LIVE_TF=15m 1h 4h 1d", "S03_LIVE_TF=15m 4h"), "utf-8")
    assert status(run(server))["行情周期"] == "fail"
    env.unlink()
    r = run(server)
    assert not r["ok"] and status(r)["live.env"] == "fail"


def test_stale_market_data_warns_with_download_fails_without(server):
    later = NOW + timedelta(hours=5)
    d = doc.Doctor(agent(), "/etc/s03/live.env", later, root=str(server), unit_dir="/etc/systemd/system")
    assert status(d.run())["行情新鲜"] == "warn"
    env = server / "etc/s03/live.env"
    env.write_text(env.read_text("utf-8") + "S03_LIVE_DOWNLOAD=0\n", "utf-8")
    d = doc.Doctor(agent(), "/etc/s03/live.env", later, root=str(server), unit_dir="/etc/systemd/system")
    assert status(d.run())["行情新鲜"] == "fail"


def test_ledger_dir_must_be_writable(server):
    os.chmod(server / "var/lib/s03-live", 0o755)
    assert status(run(server))["影子账本目录"] == "fail"


def test_not_installed(server):
    (server / doc.WAKE_SCRIPT.lstrip("/")).unlink()
    (server / "etc/systemd/system/s03-wake-live.timer").unlink()
    s = status(run(server))
    assert s["唤醒脚本"] == "fail" and s["定时器单元"] == "fail" and "定时器启用" not in s


def test_parent_dir_blocks_access(server):
    os.chmod(server / "var/lib/s03-events", 0o700)
    bad = next(c for c in run(server)["checks"] if c["item"] == "agent 账号能读财报文件")
    assert bad["status"] == "fail" and "进不了目录" in bad["detail"]


def test_read_env_parsing(tmp_path):
    f = tmp_path / "e"
    f.write_text("# c\nA=1\nB = \"x y\"\nbad line\nC=\n", "utf-8")
    assert doc.read_env(f) == {"A": "1", "B": "x y", "C": ""}


def test_text_and_cli(server, monkeypatch, capsys):
    text = doc.text(run(server))
    assert text.startswith("影子模式上线体检") and "可以启用影子模式" in text and "! 定时器启用" in text
    assert cli.main(["live-doctor", "--agent-user", "no-such-user-xyz"]) == 1
    assert "没有账号" in json.loads(capsys.readouterr().out)["error"]


def test_doctor_is_read_only(server):
    before = {p: (p.stat().st_mtime_ns, p.stat().st_mode) for p in server.rglob("*")}
    run(server)
    after = {p: (p.stat().st_mtime_ns, p.stat().st_mode) for p in server.rglob("*")}
    assert before == after and not (server / "var/lib/s03-live/shadow.sqlite").exists()
