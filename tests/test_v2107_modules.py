"""九个模块默认开启（v2.107 六个，v2.108 加理由核对员和自检，v2.109 加策略研究员）：全部在假根目录里跑，systemd 命令只记录不执行。"""
import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from s03ft import live, plan_execution as book, plan_preflight

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/bin/s03-modules"
NOW = dt.datetime(2027, 1, 3, 5, tzinfo=dt.timezone.utc)
MARCH = dt.datetime(2027, 3, 1, 0, 0, 20, tzinfo=dt.timezone.utc)
E = "etc/s03"


def _load():
    loader = importlib.machinery.SourceFileLoader("s03_modules", str(SCRIPT))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader("s03_modules", loader))
    loader.exec_module(m)
    return m


m = _load()


class Host:
    """假的服务器：记录命令；active 里的服务算在运行，twin 是另一份正在跑的策略。"""

    def __init__(self, root, active=(), twin="", doctor=0, broken=""):
        self.root, self.active, self.twin, self.doctor, self.broken, self.calls = root, set(active), twin, doctor, broken, []

    def __call__(self, cmd, **kw):
        line = " ".join(cmd)
        self.calls.append(line)
        rc, out = 0, ""
        if cmd[:2] == ["systemctl", "is-active"]:
            rc = 0 if cmd[-1] in self.active else 3
        elif cmd[0] == "pgrep":
            rc = 0 if self.twin and self.twin in line else 1
        elif "live-doctor" in cmd:
            rc = self.doctor
            out = json.dumps({"checks": [{"item": "财报文件", "status": "fail", "detail": "不存在", "fix": "查定时器"},
                                         {"item": "其他", "status": "pass", "detail": "x", "fix": ""}]}) if rc else "{}"
        elif "init_book" in line:
            (self.root / "var/lib/s03-ft-agent/execution.sqlite").touch()
        if cmd[:3] == ["systemctl", "enable", "--now"]:
            self.active |= set(cmd[3:])
        if self.broken and self.broken in line:
            rc, out = 1, "坏了"
        return subprocess.CompletedProcess(cmd, rc, out, "")

    def did(self, text):
        return [i for i, c in enumerate(self.calls) if text in c]


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    """install.sh 装好、还没开模块的服务器。"""
    if shutil.which("bash") is None:
        pytest.skip("需要 bash")
    fr = tmp_path_factory.mktemp("base") / "root"
    r = subprocess.run(["bash", str(ROOT / "deploy/install.sh"), "--prefix", str(fr), "--no-modules"], capture_output=True, text=True,
                       env={**os.environ, "SUDO_USER": "pocky"})
    assert r.returncode == 0, r.stderr[-2000:]
    assert "s03-modules on" not in r.stdout.split("== 8/8")[0] and not (fr / E / "modules.json").exists()
    shutil.rmtree(fr / "opt/s03/ft-s03")
    shutil.rmtree(fr / "srv/s03-research")
    return fr


@pytest.fixture
def fr(base, tmp_path, monkeypatch):
    root = tmp_path / "root"
    shutil.copytree(base, root, symlinks=True)
    monkeypatch.setattr(m.Box, "own_copy", _light_copy)
    return root


REAL_COPY = m.Box.own_copy


def _light_copy(self, dst, needs, owner):
    """除了专门测复制的用例，其余只建一个小目录，省时间。"""
    if self.p(dst).exists():
        return REAL_COPY(self, dst, needs, owner)
    (self.p(dst) / needs).parent.mkdir(parents=True)
    (self.p(dst) / needs).touch()
    return True


def on(root, *names, host=None, now=NOW, without=(), when=None, scheduled=False):
    host = host or Host(root)
    b = m.Box(ROOT, str(root), "pocky", now=now, run=host)
    return m.turn_on(b, list(names), list(without), when, scheduled), host


def keys(root):
    f = root / E / "agent-plan/testnet.env"
    f.write_text("".join(x + ("demo\n" if x.endswith("KEY=") or x.endswith("SECRET=") or x.endswith("PASSWORD=") else "\n")
                         for x in f.read_text("utf-8").splitlines()), "utf-8")


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in (root / E).rglob("*") if p.is_file() and p.name != "modules.json"}


# ------------------------------------------------------------------ 全新安装
def test_first_run_opens_what_it_can_and_explains_the_rest(fr, capsys):
    rc, host = on(fr)
    out = capsys.readouterr().out
    assert rc == 0
    for name, tag in (("plan", "跳过"), ("research", "跳过"), ("live", "开启"), ("operator", "等待"), ("follow", "开启"), ("ai", "开启"),
                      ("thesis", "开启"), ("selfcheck", "开启"), ("track", "开启")):
        assert f"[{tag}] {m.NAMES[name]}（{name}）" in out, out
    assert "testnet.env" in out and "S03_FORWARD_EXPERIMENT" in out and "8 周实测期间不接入" in out
    started = " ".join(c for c in host.calls if c.startswith("systemctl") and ("--now" in c or " start " in c))
    assert "s03-follow-0x9e8b.service" in started and "s03-ai-factor-run.timer" in started and "s03-wake-live.timer" in started
    for never in ("s03-freqtrade.service", "s03-freqtrade-live", "s03-freqtrade-agent", "s03-live-guard", "s03-wake-trader",
                  "s03-wake-operator", "s03-agent-guard", "s03-wake-plan", "s03-wake-forward"):
        assert never not in started, never
    for secret in (fr / E / "agent-plan/gate.token").read_text().split():
        assert secret not in out


def test_second_run_changes_no_file(fr):
    on(fr)
    before = tree(fr)
    on(fr, now=NOW + dt.timedelta(days=3))
    assert tree(fr) == before


def test_follow_uses_the_numbers_the_user_set(fr):
    on(fr, "follow")
    d = json.loads((fr / E / "follow-0x9e8b-limits.json").read_text("utf-8"))
    assert d["fw_limits"] == {"risk_per_trade": 0.002, "max_open_risk": 0.02} and "用户设定" in d["_说明"]


def test_live_is_shadow_only_and_valid(fr):
    on(fr, "live")
    d = json.loads((fr / E / "agent-live/bounds.json").read_text("utf-8"))
    b = live.check_bounds(d)
    assert b["mode"] == "shadow" and "news" not in b["wake"]["events"]              # 没配新闻文件
    level = (fr / E / "agent-live/agent-level").read_text("utf-8").strip()
    assert live.blocked_reason(b, level, NOW + dt.timedelta(minutes=1)) is None
    assert (fr / "var/lib/s03-live/data/futures").is_dir()                          # 体检要求目录存在
    assert not (fr / E / "agent-live/risk.json").exists()                           # 下单那部分没有开


def test_live_stays_off_when_doctor_fails(fr, capsys):
    _, host = on(fr, "live", host=Host(fr, doctor=1))
    out = capsys.readouterr().out
    assert "[跳过]" in out and "财报文件：不存在（查定时器）" in out and "其他" not in out
    assert not host.did("enable --now s03-wake-live.timer")


# ------------------------------------------------------------------ 交易计划
@pytest.mark.real_defaults
def test_generated_plan_instance_passes_the_real_checks(fr, monkeypatch, tmp_path):
    sys.path.insert(0, str(ROOT / "monitor"))
    import AgentPlan as strategy
    from binance_monitor import load_config
    from freqtrade.enums import RunMode

    from s03ft import testnet

    _, host = on(fr, "plan")
    assert not host.did("systemctl start")                                          # 没填密钥不启动
    a = fr / E / "agent-plan"
    for f in ("testnet.env", "gate.env", "monitor.env"):
        assert stat.S_IMODE((a / f).stat().st_mode) == 0o600, f
    assert stat.S_IMODE((a / "gate.token").stat().st_mode) == 0o400
    env = m.Box(ROOT, str(fr), "pocky", run=host).env
    g, t, mo = (env(f"/{E}/agent-plan/{f}") for f in ("gate.env", "testnet.env", "monitor.env"))
    assert g["S03_PLAN_GATE_TOKEN"] == (a / "gate.token").read_text().strip()
    assert g["FT_API_PASS"] == t["FREQTRADE__API_SERVER__PASSWORD"] == mo["FT_API_PASS"] and not t["FREQTRADE__EXCHANGE__KEY"]
    # 用真实的启动预检、策略自检和授权检查核对生成的文件
    cfg = json.loads((a / "ft-config.json").read_text("utf-8"))
    assert cfg["dry_run"] is False and cfg["fw_testnet_only"] is True and cfg["initial_state"] == "paused"
    assert cfg["fw_limits"]["risk_per_trade"] == 0.00406 and cfg["fw_limits"]["max_open_risk"] == 0.0203
    monkeypatch.setattr(book, "ADMIN", a)
    monkeypatch.setattr(book, "_protected", lambda p: p.read_text("utf-8"))
    for k in [k for k in os.environ if k.startswith("FREQTRADE__")]:
        monkeypatch.delenv(k)
    for k, v in t.items():
        monkeypatch.setenv(k, v)
    (fr / "var/lib/s03-ft-agent/execution.sqlite").touch()
    real = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda p: True if p == book.ROOT / "execution.sqlite" else real(p))
    plan_preflight.check(ROOT)
    s = strategy.AgentPlan.__new__(strategy.AgentPlan)
    s.config = {**cfg, "runmode": RunMode.LIVE, "user_data_dir": book.ROOT / "user_data"}
    s.dp = NS(runmode=RunMode.LIVE, _exchange=NS(_api=testnet.offline_api(cfg["exchange"]), _api_async=testnet.offline_api(cfg["exchange"]),
                                                _exchange_ws=None))
    s.order_types = cfg["order_types"]
    s.validate_settings()
    mc = load_config(str(a / "monitor.toml"))
    assert mc.venue == "okx" and list(mc.pairs) == m.CRYPTO and mc.auto_pause.enabled and mc.ft_api_url.endswith(":8081")
    monkeypatch.setattr(book, "ROOT", tmp_path)
    monkeypatch.setattr(book, "HOLD", tmp_path / "hold")
    (tmp_path / "user_data").mkdir()
    (tmp_path / "alerts.health.json").write_text(json.dumps({"checked": NOW.timestamp(), "expires": NOW.timestamp() + 99}))
    (tmp_path / "user_data/fw_kill.json").write_text(json.dumps({"day": "2027-01-03", "start_equity": 1}))
    assert book.policy(NOW)["pairs"] == m.CRYPTO
    pe = env(f"/{E}/plan.env")
    assert (pe["S03_PLAN_EXCHANGE"], pe["S03_PLAN_PAIRS"].split(), pe["S03_PLAN_SOURCES"]) == ("okx", m.CRYPTO, "market derivs")


def test_plan_starts_once_keys_are_in(fr, capsys):
    on(fr, "plan")
    keys(fr)
    _, host = on(fr, "plan")
    assert "[开启] 交易计划" in capsys.readouterr().out
    book_, start, timers = (host.did(x)[0] for x in ("init_book", "systemctl start", "enable --now s03-wake-plan.timer"))
    assert book_ < start < timers and host.calls[book_].startswith("runuser -u s03trader")
    assert (fr / "etc/systemd/system/s03-freqtrade-agent.service").exists()
    _, host = on(fr, "plan")
    assert not host.did("init_book")                                                # 执行库只建一次


def test_plan_never_rebuilds_over_old_records(fr, capsys):
    (fr / "var/lib/s03-ft-agent").mkdir(parents=True)
    (fr / "var/lib/s03-ft-agent/tradesv3.agent-testnet.sqlite").touch()
    _, host = on(fr, "plan")
    assert "以前的记录" in capsys.readouterr().out and not (fr / E / "agent-plan").exists() and not host.did("init_book")


def test_plan_leaves_a_running_instance_alone(fr, capsys):
    """你服务器上已有的实例：文件一个字节不动，只启动和打开定时器。"""
    on(fr, "plan")
    keys(fr)
    a = fr / E / "agent-plan"
    d = json.loads((a / "policy.json").read_text("utf-8"))
    (a / "policy.json").write_text(json.dumps({**d, "max_daily": 1, "authorized_from": "2027-01-04T00:00:00Z"}), "utf-8")
    (fr / E / "plan.env").write_text("S03_PLAN_EXCHANGE=okx\nS03_PLAN_PAIRS=BTC/USDT:USDT\n", "utf-8")
    (fr / "var/lib/s03-ft-agent/execution.sqlite").touch()
    before = tree(fr)
    _, host = on(fr, "plan")
    now = tree(fr)
    assert b"S03_THESIS_KINDS=plan\n" in now.pop(f"{E}/thesis.env") and before.pop(f"{E}/thesis.env")     # 只有核对范围跟着更新（v2.108）
    assert now == before and not host.did("restart") and not host.did("init_book")
    (a / "policy.json").write_text(json.dumps({**d, "enabled": False}), "utf-8")
    _, host = on(fr, "plan")
    assert "没有改动" in capsys.readouterr().out and not host.did("systemctl start")


# ------------------------------------------------------------------ 研究
def test_research_opens_each_half_on_its_own(fr, capsys):
    f = fr / E / "forward.env"
    f.write_text(f.read_text("utf-8").replace("S03_FORWARD_EXPERIMENT=", "S03_FORWARD_EXPERIMENT=plan15_2027q1"), "utf-8")
    _, host = on(fr, "research")
    out = capsys.readouterr().out
    assert "[开启] 研究" in out and "没开 机构周报" in out
    assert host.did("enable --now s03-wake-forward.timer")
    after = MARCH + dt.timedelta(days=1)
    assert not on(fr, "research", now=after)[1].did("enable --now s03-reports-fetch") and "Google" in capsys.readouterr().out
    r = fr / E / "reports.env"
    r.write_text(r.read_text("utf-8").replace("S03_GDRIVE_FOLDER_ID=", "S03_GDRIVE_FOLDER_ID=abc"), "utf-8")
    assert not on(fr, "research", now=after)[1].did("enable --now s03-reports-fetch")       # 有编号没令牌
    (fr / E / "gdrive-token.json").write_text("{}")
    assert on(fr, "research", now=after)[1].did("enable --now s03-reports-fetch.timer")


def test_reports_stay_out_of_the_8_weeks(fr, capsys):
    """用户决定 2027-01-02：实测期间不接周报，已经打开的也关掉；交易计划的来源里也不带。"""
    r = fr / E / "reports.env"
    r.write_text(r.read_text("utf-8").replace("S03_GDRIVE_FOLDER_ID=", "S03_GDRIVE_FOLDER_ID=abc"), "utf-8")
    (fr / E / "gdrive-token.json").write_text("{}")
    _, host = on(fr, "research", "plan")
    assert host.did("disable --now s03-reports-fetch.timer") and not host.did("enable --now s03-reports-fetch")
    assert "2027-03-01 之后" in capsys.readouterr().out
    assert "S03_PLAN_SOURCES=market derivs\n" in (fr / E / "plan.env").read_text("utf-8")


def test_reports_wait_for_the_new_main_program(fr, capsys):
    (fr / E / "reports.env").write_text("S03_GDRIVE_FOLDER_ID=abc\n", "utf-8")
    (fr / E / "gdrive-token.json").write_text("{}")
    u = fr / "etc/systemd/system/s03-reports-fetch.service"
    u.write_text(u.read_text("utf-8").replace("[Unit]\n", "[Unit]\nOnSuccess=s03-reports-extract.service\n"), "utf-8")
    _, host = on(fr, "research", now=MARCH)
    assert "先更新主程序" in capsys.readouterr().out and not host.did("s03-reports-fetch")


# ------------------------------------------------------------------ 策略研究员
def test_researcher_runs_from_its_own_folder(fr, monkeypatch):
    """8 周实测期间也能开：只用自己的目录，不碰主程序；再开一次不换代码。"""
    monkeypatch.setattr(m.Box, "own_copy", REAL_COPY)
    _, host = on(fr, "track")
    d, sd = fr / "srv/s03-research-track", fr / "etc/systemd/system"
    assert (d / "s03ft/track.py").exists() and (d / "deploy/hermes/roles/s03-research-weekly.md").exists() and not (d / "user_data/factor_track").exists()
    s, t = ((sd / f"s03-research-track.{x}").read_text("utf-8") for x in ("service", "timer"))
    assert "User=pocky" in s and "WorkingDirectory=/srv/s03-research-track" in s and "CPUQuota=50%" in s and "@" not in s
    assert "OnCalendar=Sun *-*-* 03" in t and host.did("enable --now s03-research-track.timer")
    assert not (fr / "opt/s03/ft-s03").exists()
    (d / "s03ft/track.py").write_text("old")
    on(fr, "track")
    assert (d / "s03ft/track.py").read_text() == "old"
    old = fr / "old-main"                                                           # 之后用主程序（还是 v2.108）再开一次，不出错
    (old / "deploy/hermes/systemd").mkdir(parents=True)
    b = m.Box(old, str(fr), "pocky", now=NOW, run=Host(fr))
    assert m.turn_on(b, ["track"], [], None) == 0 and (sd / "s03-research-track.timer").read_text("utf-8") == t


# ------------------------------------------------------------------ 运营者
def test_operator_touches_nothing_during_the_8_weeks(fr):
    """8 周实测手册 1.4：档位不是 2、没有边界文件、回退检查和运营者定时器没有启用。"""
    _, host = on(fr, "operator")
    assert (fr / E / "agent-level").read_text().strip() == "0" and not (fr / E / "agent-bounds.json").exists()
    assert not host.did("s03-agent-guard") and not host.did("s03-wake-operator") and not host.did("s03-ft-gate")
    assert host.did("enable s03-operator-on.timer")
    t = (fr / "etc/systemd/system/s03-operator-on.timer").read_text("utf-8")
    assert "OnCalendar=2027-03-01 00:00:00 UTC" in t and "Persistent=true" in t
    s = (fr / "etc/systemd/system/s03-operator-on.service").read_text("utf-8")
    assert "ExecStart=/usr/local/sbin/s03-modules on operator --scheduled --agent-user pocky" in s
    on(fr, "operator", when="2027-03-08")                                           # 实测延期
    assert "2027-03-08 00:00:00 UTC" in (fr / "etc/systemd/system/s03-operator-on.timer").read_text("utf-8")
    assert not on(fr, "operator", now=MARCH)[1].did("s03-agent-guard")              # 延期后 3 月 1 日不动


def test_operator_turns_on_after_the_date(fr, monkeypatch):
    sys.path.insert(0, str(ROOT / "monitor"))
    import agent_bounds

    on(fr)
    _, host = on(fr, "operator", now=MARCH, scheduled=True)
    b = agent_bounds.load_bounds(fr / E / "agent-bounds.json", os.getuid())
    assert b["enabled"] is True and b["rollback"] and b["strategies"] == {} and b["testnet_target"] is None
    assert "示例值" in json.loads((fr / E / "agent-bounds.json").read_text("utf-8"))["_说明"]
    assert (fr / E / "agent-level").read_text().strip() == "2"
    guard, gate, wake = (host.did(x)[0] for x in ("s03-agent-guard.timer", "restart s03-ft-gate", "s03-wake-operator.timer"))
    assert guard < gate < wake                                                      # 回退检查先开
    _, host = on(fr, "operator", now=MARCH + dt.timedelta(days=1))
    assert not host.did("restart s03-ft-gate")                                      # 已开的不重启


def test_operator_respects_off_lock_and_existing_file(fr, capsys):
    on(fr)
    m.turn_off(m.Box(ROOT, str(fr), run=Host(fr)), ["operator"])
    rc, host = on(fr, "operator", now=MARCH, scheduled=True)                        # 关掉以后，到点也不开
    assert rc == 0 and not host.calls and (fr / E / "agent-level").read_text().strip() == "0"
    (fr / E / "agent-bounds.json").write_text('{"enabled": false}')
    _, host = on(fr, "operator", now=MARCH)
    assert "没有改动" in capsys.readouterr().out and (fr / E / "agent-level").read_text().strip() == "0" and not host.did("--now")
    (fr / E / "agent-bounds.json").unlink()
    (fr / "var/lib/s03-ft").mkdir(parents=True)
    (fr / "var/lib/s03-ft/agent-step2-lock.json").write_text("{}")
    on(fr, "operator", now=MARCH)
    assert "锁定" in capsys.readouterr().out and not (fr / E / "agent-bounds.json").exists()


# ------------------------------------------------------------------ 单独关掉、不重复、出错隔离
def test_without_and_off_are_remembered(fr, capsys):
    _, host = on(fr, without=["follow"])
    assert not host.did("0x9e8b") and not (fr / "srv/s03-follow").exists() and "[已关闭] 0x9e8b" in capsys.readouterr().out
    assert not on(fr)[1].did("0x9e8b")                                              # 以后重装也不开
    assert on(fr, "follow")[1].did("enable --now s03-follow-0x9e8b.service")
    host = Host(fr)
    m.turn_off(m.Box(ROOT, str(fr), run=host), ["follow", "plan"])
    assert host.did("disable --now s03-follow-0x9e8b.service") and host.did("disable --now s03-wake-plan.timer")
    assert not host.did("s03-freqtrade-agent")                                      # 关交易计划不停 bot，已有持仓照常管理
    assert json.loads((fr / E / "modules.json").read_text())["off"] == ["follow", "plan"]
    assert m._names(["0x9e8b,ai"]) == ["follow", "ai"]
    with pytest.raises(SystemExit):
        m._names(["nope"])


def test_off_operator_lowers_the_level(fr):
    on(fr, "operator", now=MARCH)
    host = Host(fr)
    m.turn_off(m.Box(ROOT, str(fr), run=host), ["operator"])
    assert (fr / E / "agent-level").read_text().strip() == "0" and host.did("disable --now s03-wake-operator.timer")


def test_no_second_copy_of_the_same_strategy(fr, capsys):
    _, host = on(fr, "follow", host=Host(fr, twin="Follow0x9e8b"))
    assert "另一份 Follow0x9e8b" in capsys.readouterr().out and not host.did("enable")
    _, host = on(fr, "follow", host=Host(fr, active={"s03-follow-0x9e8b.service"}, twin="Follow0x9e8b"))
    assert host.did("enable --now s03-follow-0x9e8b.service")                       # 在跑的就是我们自己的服务


def test_registered_ai_directory_is_never_replaced(fr, capsys):
    home = fr / "srv/s03-ai-factor"
    (home / "user_data/strategies").mkdir(parents=True)
    (home / "user_data/strategies/AgentFactor.py").write_text("旧版本")
    (home / "user_data/ai_factor").mkdir()
    (home / "user_data/ai_factor/register.json").write_text("{}")
    on(fr, "ai")
    assert (home / "user_data/strategies/AgentFactor.py").read_text() == "旧版本" and "已登记" in capsys.readouterr().out
    u = (fr / "etc/systemd/system/s03-ai-factor-run.service").read_text("utf-8")
    assert "User=pocky\nGroup=pocky\n" in u and "User=CHANGE_ME" not in u


def test_own_copy_is_complete_and_clean(fr):
    b = m.Box(ROOT, str(fr), "pocky", now=NOW, run=Host(fr))
    REAL_COPY(b, "/srv/x", "s03ft/ai.py", "pocky:pocky")
    got = {p.relative_to(fr / "srv/x").as_posix() for p in (fr / "srv/x").rglob("*") if p.is_file()}
    want = set(subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.split("\n")) - {""}
    want = {w for w in want if (ROOT / w).exists() and '"' not in w}
    assert want <= got, sorted(want - got)[:5]
    assert not any(p.startswith((".git/", "user_data/data/", "user_data/ai_factor/")) or ".sqlite" in p or "config-private.json" in p for p in got)
    assert not (fr / "srv/x.new").exists()
    with pytest.raises(m.Skip):
        b.own_copy.__func__(b, "/srv/x", "没有这个文件", "pocky:pocky")


def test_one_failure_does_not_stop_the_others(fr, capsys):
    rc, _ = on(fr, host=Host(fr, broken="enable --now s03-follow-0x9e8b"))
    out = capsys.readouterr().out
    assert rc == 1 and "[出错] 0x9e8b" in out and "坏了" in out and "[开启] AI 因子交易员" in out


# ------------------------------------------------------------------ 理由核对员、自检（v2.108）
def test_thesis_follows_whatever_is_running(fr, capsys):
    env = fr / E / "thesis.env"
    _, host = on(fr, "thesis")
    assert "没有持仓可核对" in capsys.readouterr().out and not host.did("enable")
    _, host = on(fr, "live")                                                        # 补开临场交易员，核对员跟着打开
    assert host.did("enable --now s03-wake-thesis.timer") and "S03_THESIS_KINDS=live\n" in env.read_text("utf-8")
    on(fr, "plan")
    keys(fr)
    on(fr, "plan", host=host)
    assert "S03_THESIS_KINDS=live plan\n" in env.read_text("utf-8")
    env.write_text("S03_THESIS_KINDS=live\n", "utf-8")                              # 你改过的不动，只提示
    on(fr, "thesis", host=host)
    assert env.read_text("utf-8") == "S03_THESIS_KINDS=live\n" and "交易计划不在核对范围里" in capsys.readouterr().out
    m.turn_off(m.Box(ROOT, str(fr), run=Host(fr)), ["thesis"])
    assert not on(fr, "live")[1].did("s03-wake-thesis")                             # 关掉以后不会被带着打开


def test_old_thesis_timer_is_moved_off_the_daily_plan_run(fr):
    """v2.99 装的定时器在 00:20、12:20：和每天的计划分析重叠，12:20 时交易计划的行情也已过期。"""
    t = fr / "etc/systemd/system/s03-wake-thesis.timer"
    t.write_text("[Timer]\nOnCalendar=*-*-* 00,12:20:00 UTC\n", "utf-8")
    _, host = on(fr, "live")
    assert "OnCalendar=*-*-* 04,16:10:00 UTC" in t.read_text("utf-8")
    assert host.did("daemon-reload")[-1] < host.did("enable --now s03-wake-thesis.timer")[0]


def test_selfcheck_is_installed_and_runs_as_the_agent(fr):
    old = fr / "usr/local/lib/s03/s03-hermes-check"
    old.write_text("旧版本", "utf-8")
    for u in ("s03-selfcheck.service", "s03-selfcheck.timer"):
        (fr / "etc/systemd/system" / u).unlink()                                    # 从新克隆的目录运行、主程序还是旧版
    _, host = on(fr, "selfcheck")
    s = (fr / "etc/systemd/system/s03-selfcheck.service").read_text("utf-8")
    assert "User=pocky\n" in s and "--scheduled" in s and "@AGENT" not in s and "--scheduled" in old.read_text("utf-8")
    assert host.did("enable --now s03-selfcheck.timer") and os.access(old, os.X_OK)


# ------------------------------------------------------------------ 安装脚本与规则
def test_install_opens_modules_by_default(tmp_path):
    fr = tmp_path / "root"
    r = subprocess.run(["bash", str(ROOT / "deploy/install.sh"), "--prefix", str(fr), "--without", "0x9e8b,ai"], capture_output=True, text=True,
                       env={**os.environ, "SUDO_USER": "pocky"})
    assert r.returncode == 0, r.stderr[-2000:]
    assert "[开启] 临场交易员（live）" in r.stdout and "[已关闭] AI 因子交易员（ai）" in r.stdout and "[已关闭] 0x9e8b" in r.stdout
    assert os.access(fr / "usr/local/sbin/s03-modules", os.X_OK)
    assert (fr / E / "agent-level").read_text().strip() == "0" and not (fr / "srv/s03-follow").exists()
    s = subprocess.run([sys.executable, str(fr / "usr/local/sbin/s03-modules"), "status", "--prefix", str(fr)], capture_output=True, text=True)
    assert s.returncode == 0 and "0x9e8b 跟随（follow）：已关闭" in s.stdout
    # v2.108：重装（升级）后 agent 账号还读得到这几个不含密钥的文件；以前变成 0600，临场交易员的体检不通过
    r = subprocess.run(["bash", str(ROOT / "deploy/install.sh"), "--prefix", str(fr)], capture_output=True, text=True,
                       env={**os.environ, "SUDO_USER": "pocky"})
    assert r.returncode == 0, r.stderr[-2000:]
    mode = {f.name: f.stat().st_mode & 0o777 for f in (fr / E).glob("*.env")}
    assert {mode[f"{n}.env"] for n in ("plan", "live", "forward", "thesis", "hermes")} == {0o644} and mode["reports.env"] == 0o640
    assert {mode[f"{n}.env"] for n in ("ft-trader", "ft-monitor", "heartbeat", "openclaw-gate")} == {0o600}


def test_agents_cannot_switch_modules():
    """on / off 只由用户以 root 运行：sudoers 不放行，规则里写明。"""
    assert "s03-modules" not in (ROOT / "deploy/sudoers/s03-openclaw").read_text("utf-8")
    assert "s03-modules on" in (ROOT / "AGENTS.md").read_text("utf-8")
    assert "s03-modules" in (ROOT / "deploy/hermes/AGENTS.md").read_text("utf-8")
    src = SCRIPT.read_text("utf-8")
    assert "forceenter" not in src and "forceexit" not in src and "sim dryrun" not in src
    if os.geteuid() != 0:
        with pytest.raises(SystemExit):
            m.main(["on"])
