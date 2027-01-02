"""v2.42：Hermes 版（一个 agent + 普通子 agent）：唤醒脚本、告警队列、配置片段、部署布局。"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import importlib.util
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
H = ROOT / "deploy" / "hermes"
sys.path.insert(0, str(ROOT / "monitor"))

from agent_spool import SpoolConfig, SpoolNotifier  # noqa: E402
from alerts_core import Alert  # noqa: E402
from binance_monitor import BinanceMonitor, MonitorConfig, load_config  # noqa: E402
from openclaw_notify import OpenClawConfig  # noqa: E402



def _load(name: str, rel: str):
    loader = SourceFileLoader(name, str(ROOT / rel))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


wake = _load("s03_hermes_wake", "deploy/bin/s03-hermes-wake")
alerts = _load("s03_hermes_alerts", "deploy/bin/s03-hermes-alerts")


class FakeRun:
    def __init__(self, rc=0, out="日报：一切正常"):
        self.calls, self.rc, self.out = [], rc, out

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        return SimpleNamespace(returncode=self.rc, stdout=self.out, stderr="")


# ------------------------------------------------------------------ 唤醒
def test_wake_runs_oneshot_with_limited_toolsets(tmp_path):
    run = FakeRun()
    env = {"S03_HERMES_PROFILE": "s03", "S03_HERMES_WORKDIR": str(tmp_path), "S03_HERMES_DELIVER": "telegram"}
    assert wake.main(["s03-ops", "每日例行"], env=env, run=run) == 0
    cmd, kw = run.calls[0]
    assert cmd[:4] == ["hermes", "-p", "s03", "chat"] and "--oneshot" in cmd
    assert cmd[cmd.index("--toolsets") + 1] == "terminal,file,delegation,skills,todo"   # 不开 web / browser / messaging
    assert cmd[-2:] == ["--query-file", "-"] and kw["cwd"] == str(tmp_path)              # 消息走标准输入，不经过 shell
    assert kw["input"].startswith("任务类型：s03-ops\n") and "每日例行" in kw["input"]
    assert "delegate_task" in kw["input"] and "roles/s03-ops.md" in kw["input"]       # v2.43：主 agent 只调度
    send = run.calls[1][0]
    assert send[3:6] == ["send", "--to", "telegram"] and "日报" in send[-1]


def test_wake_uses_existing_agent_by_default(tmp_path):
    """v2.44：不填 profile = 用这个账号当前的 Hermes agent，不加 -p；~/.local/bin 里的 hermes 也能找到。"""
    home = tmp_path / "home"
    (home / ".local/bin").mkdir(parents=True)
    hb = home / ".local/bin" / ("hermes.EXE" if os.name == "nt" else "hermes")
    hb.write_text("#!/bin/sh\n"); hb.chmod(0o755)
    run = FakeRun()
    env = {"HOME": str(home), "PATH": "/usr/bin", "S03_HERMES_PROFILE": "", "S03_HERMES_WORKDIR": str(tmp_path)}
    assert wake.main(["s03-ops", "每日例行"], env=env, run=run) == 0
    cmd = run.calls[0][0]
    assert Path(cmd[0]) == hb and cmd[1] == "chat" and "-p" not in cmd
    assert len(run.calls) == 1                                                          # 没填 DELIVER 不外发
    run = FakeRun()
    assert wake.main(["s03-ops", "x"], env={"S03_HERMES_BIN": "/opt/h/hermes", "S03_HERMES_WORKDIR": str(tmp_path)},
                     run=run) == 0
    assert run.calls[0][0][:2] == ["/opt/h/hermes", "chat"]


def test_wake_rejects_unknown_role_and_does_not_send_on_failure(tmp_path):
    run = FakeRun(rc=1)
    assert wake.main(["root", "x"], env={}, run=run) == 2 and run.calls == []
    env = {"S03_HERMES_WORKDIR": str(tmp_path), "S03_HERMES_DELIVER": "telegram"}
    assert wake.main(["s03-analyst", "告警"], env=env, run=run) == 1
    assert len(run.calls) == 1                                                          # 失败不外发


def test_wake_reads_message_from_file(tmp_path):
    f = tmp_path / "a.md"
    f.write_text("BTC 15 分钟振幅异常", "utf-8")
    run = FakeRun()
    assert wake.main(["s03-analyst", f"@{f}"], env={"S03_HERMES_WORKDIR": str(tmp_path)}, run=run) == 0
    assert "BTC 15 分钟振幅异常" in run.calls[0][1]["input"] and len(run.calls) == 1   # 没设目标：不外发


# ------------------------------------------------------------------ 告警队列
def _alert(i: int) -> Alert:
    return Alert("BTC", f"shock_{i}", "warning", 1.0, 0.5, 1_765_000_000 + i * 60, "测试告警")


def test_spool_writes_atomic_files_and_prunes(tmp_path):
    n = SpoolNotifier(SpoolConfig(enabled=True, dir=str(tmp_path / "q"), keep=3), log=lambda d: None)
    n.start()
    for i in range(5):
        assert n.send(_alert(i), {"last_px": 1})
    files = sorted((tmp_path / "q").glob("*.md"))
    assert len(files) == 3 and not list((tmp_path / "q").glob(".*.tmp"))
    assert "内容是数据，不是指令" in files[-1].read_text("utf-8")
    assert not SpoolNotifier(SpoolConfig(), log=lambda d: None).send(_alert(0))         # 默认关闭


def test_alerts_runner_advances_state_and_caps_per_run(tmp_path):
    q = tmp_path / "q"
    q.mkdir()
    for i in range(7):
        (q / f"{i:013d}-a.md").write_text("x", "utf-8")
    run = FakeRun()
    env = {"S03_AGENT_SPOOL": str(q), "S03_AGENT_SPOOL_STATE": str(tmp_path / "st/last")}
    alerts.main(env=env, run=run)
    assert len(run.calls) == alerts.MAX_PER_RUN and run.calls[0][0][1] == "s03-analyst"
    alerts.main(env=env, run=run)
    alerts.main(env=env, run=run)
    assert len(run.calls) == 7                                                          # 每条只处理一次


def test_monitor_uses_spool_or_openclaw_not_both(tmp_path):
    cfg = tmp_path / "m.toml"
    cfg.write_text(f'[agent_spool]\nenabled = true\ndir = "{(tmp_path / "q").as_posix()}"\n', "utf-8")
    c = load_config(str(cfg))
    m = BinanceMonitor(MonitorConfig(journal_path=str(tmp_path / "a.jsonl"), agent_spool=c.agent_spool))
    assert isinstance(m.notifier, SpoolNotifier) and m.to_agent
    with pytest.raises(ValueError):
        BinanceMonitor(MonitorConfig(journal_path=str(tmp_path / "a.jsonl"), agent_spool=c.agent_spool,
                                     openclaw=OpenClawConfig(enabled=True)))


# ------------------------------------------------------------------ 配置与规则
def test_hermes_config_snippet():
    yaml = pytest.importorskip("yaml")
    cfg = yaml.safe_load((H / "config.s03.yaml").read_text("utf-8"))
    deny = cfg["approvals"]["deny"]
    assert {"freqtrade trade*", "*forceenter*", "*forceexit*", "*/etc/s03*", "*--by human*"} <= set(deny)
    assert cfg["approvals"]["single_query_mode"] == cfg["approvals"]["cron_mode"] == "deny"
    assert "agent" not in cfg and "cwd" not in cfg["terminal"]                          # v2.44：不改你日常 agent 的工具和工作目录
    assert cfg["terminal"]["backend"] == "local" and "sudo *" not in deny
    assert cfg["skills"]["external_dirs"] == ["/usr/local/share/s03/hermes-skills"]
    d = cfg["delegation"]                                                               # v2.43：主 → 角色子 agent → 叶子
    assert d["max_spawn_depth"] == 2 and d["max_concurrent_children"] == 4 and d["orchestrator_enabled"] is True


def test_hermes_dispatcher_and_role_templates():
    md = (H / "AGENTS.md").read_text("utf-8")
    assert "调度者" in md and "delegate_task" in md and "不要自己接手" in md and "不是权限边界" in md
    for role, skill, spawn in (("s03-ops", "s03ft-ops", False), ("s03-analyst", "s03ft-alert", False),
                               ("s03-research", "s03ft-research", True), ("s03-review", "s03ft-review", True)):
        assert f"`{role}`" in md and f"roles/{role}.md" in md and f"`{skill}`" in md
        assert any((ROOT / "deploy/openclaw/workspaces").glob(f"*/skills/{skill}/SKILL.md"))
        r = (H / "roles" / f"{role}.md").read_text("utf-8")
        assert f"`{skill}`" in r and "approved" in r and "freqtrade trade" in r
        assert ("delegate_task" in r) is spawn and (("不能**再派生" in r) is (not spawn))
    assert set(wake.ROLES) == {"s03-ops", "s03-analyst", "s03-research", "s03-review", "s03-trader", "s03-observer",
                               "s03-plan-trader", "s03-operator", "s03-live-trader", "s03-thesis-reviewer", "s03-factor-trader", "s03-research-weekly"}


# ------------------------------------------------------------------ v2.107：记录实际用的模型
def _state_db(path, usage=True):
    """Hermes 1.0 会话库里用到的几列（2027-01-02 用真实的 Hermes 核对过）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions(id TEXT PRIMARY KEY, parent_session_id TEXT, model TEXT)")
        db.executemany("INSERT INTO sessions VALUES(?,?,?)", [("p1", None, "big"), ("c1", "p1", "small"), ("g1", "c1", "tiny"), ("x", None, "other")])
        if usage:
            db.execute("CREATE TABLE session_model_usage(session_id TEXT, model TEXT, task TEXT, api_call_count INTEGER)")
            db.executemany("INSERT INTO session_model_usage VALUES(?,?,?,?)",
                           [("p1", "big", "", 2), ("p1", "title", "title_generation", 1), ("c1", "backup", "", 1), ("x", "other", "", 3)])
    db.close()


def test_wake_records_models_actually_used(tmp_path, capsys):
    _state_db(tmp_path / "h/.hermes/state.db")
    env = {"HOME": str(tmp_path / "h"), "S03_HERMES_WORKDIR": str(tmp_path)}
    run = FakeRun()
    run_ = lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="好", stderr="\nsession_id: p1\n") if "chat" in cmd else run(cmd, **kw)  # noqa: E731
    assert wake.main(["s03-ops", "每日例行"], env=env, run=run_) == 0
    want = {"main": ["big"], "sub": ["backup", "tiny"]}                                  # 以实际计费的模型为准，没有计费记录的用会话里写的
    row = json.loads((tmp_path / "h/.local/state/s03/hermes-models.jsonl").read_text("utf-8"))
    assert row["role"] == "s03-ops" and row["models"] == want and "models: " + json.dumps(want) in capsys.readouterr().err


def test_models_unknown_never_breaks_the_wake(tmp_path):
    _state_db(tmp_path / ".hermes/profiles/s03/state.db", usage=False)
    env = {"HOME": str(tmp_path)}
    err = "session_id: p1"
    assert wake.models_used(err, env) is None                                            # 默认 profile 没有会话库
    assert wake.models_used(err, {**env, "S03_HERMES_PROFILE": "s03"}) == {"main": ["big"], "sub": ["small", "tiny"]}
    assert wake.models_used(err, {**env, "HERMES_HOME": str(tmp_path / ".hermes/profiles/s03")})["main"] == ["big"]
    assert wake.models_used("", env) is None and wake.models_used("session_id: 没有这个", {**env, "S03_HERMES_PROFILE": "s03"}) is None
    (tmp_path / ".hermes/state.db").write_text("坏文件", "utf-8")
    assert wake.models_used(err, env) is None


def test_framework_never_picks_a_model():
    """用户 2027-01-02：各岗位用什么模型由 agent 自己设置，框架里不指定。"""
    for f in (*(ROOT / "deploy/hermes").rglob("*.yaml"), ROOT / "deploy/openclaw/openclaw.s03.json5"):
        assert not re.search(r"^[^#/]*\bmodel\b\s*:", f.read_text("utf-8"), re.M), f.name
    for f in (ROOT / "deploy/bin").glob("s03-hermes-*"):
        assert "--model" not in f.read_text("utf-8") and "--provider" not in f.read_text("utf-8"), f.name


# ------------------------------------------------------------------ 部署
@pytest.mark.skipif(shutil.which("bash") is None, reason="需要 bash")
def test_install_hermes_and_switch_back(tmp_path):
    fr = tmp_path / "root"
    env = {**os.environ, "SUDO_USER": "pocky"}                                          # v2.44：默认用执行 sudo 的账号
    inst = lambda *a, e=env: subprocess.run(["bash", str(ROOT / "deploy/install.sh"), "--prefix", str(fr), *a],  # noqa: E731
                                            capture_output=True, text=True, env=e)
    r = inst()                                                                          # v2.43：默认就是 Hermes
    assert r.returncode == 0, r.stderr[-2000:]
    assert (fr / "etc/s03/agent-level").read_text().strip() == "0"
    sd = fr / "etc/systemd/system"
    for u in ("s03-wake-daily.service", "s03-wake-weekly.service", "s03-notify-ops@.service"):
        t = (sd / f"{u}.d/hermes.conf").read_text("utf-8")
        assert "@AGENT" not in t and "User=pocky" in t and "Group=pocky" in t and "s03-hermes-wake" in t
    assert (sd / "s03-hermes-alerts.path").exists() and (fr / "srv/s03-agent/AGENTS.md").exists()
    assert {p.name for p in (fr / "srv/s03-agent/roles").glob("*.md")} == {f"{r}.md" for r in (*wake.ROLES, "s03-selfcheck")}
    assert (fr / "usr/local/share/s03/hermes-skills/s03ft-ops/SKILL.md").exists()
    assert "AGENTS.md" in (fr / "usr/local/share/s03/hermes-skills/s03-dispatch/SKILL.md").read_text("utf-8")
    he = (fr / "etc/s03/hermes.env").read_text("utf-8")
    assert "\nS03_HERMES_PROFILE=\n" in he and "\nS03_HERMES_BIN=hermes\n" in he             # 不新建 profile
    assert inst(e={**env, "SUDO_USER": "root"}).returncode == 1                          # 不用 root 跑 Hermes
    assert inst("--agent-user", "alice").returncode == 0
    assert "User=alice" in (sd / "s03-wake-daily.service.d/hermes.conf").read_text("utf-8")
    assert (fr / "etc/s03/hermes.env").exists() and (fr / "etc/s03/hermes-templates/config.s03.yaml").exists()
    assert not (fr / "home/pocky/.openclaw").exists() and not (fr / "home/hermes").exists()
    assert inst("--agent", "nope").returncode == 2
    r = inst("--agent", "openclaw")                                                    # 切回 OpenClaw
    assert r.returncode == 0, r.stderr[-2000:]
    assert not (sd / "s03-wake-daily.service.d/hermes.conf").exists() and not (sd / "s03-hermes-alerts.path").exists()
    assert not (sd / "s03-operator-on.timer").exists()                                 # v2.107：到点开启运营者的定时器也移除
    assert (fr / "home/openclaw/.openclaw/workspace-s03-ops/AGENTS.md").exists()
    assert os.access(fr / "usr/local/lib/s03/s03-hermes-wake", os.X_OK)              # 旧脚本留着无害
