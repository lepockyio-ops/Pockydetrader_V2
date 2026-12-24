"""v2.91：恢复 Vibe-Trading 的 MCP 研究工具：白名单代理、唤醒脚本、配置片段、安装脚本。离线（真实安装的自检另设 VT_PYTHON）。"""
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import pytest

from fwresearch.mcp_guard import DEFAULT_ALLOW, UPSTREAM_DENY, allowed, child_env, load_allow

ROOT = Path(__file__).resolve().parents[1]
FAKE = textwrap.dedent("""
    import json, os, sys
    for line in sys.stdin:
        m = json.loads(line)
        if m.get("method") == "tools/list":
            tools = [{"name": n} for n in ("factor_analysis", "trading_account", "backtest", "write_file", "paper_trade", "new_tool")]
            print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"tools": tools}}), flush=True)
        elif "id" in m:
            print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"got": m, "env": dict(os.environ)}}), flush=True)
""")
# 不该放行的上游工具（v0.1.21）
FORBIDDEN = ("trading_connections", "trading_select_connection", "trading_account", "trading_orders", "paper_account",
             "paper_trade", "project_write", "write_file", "edit_file", "reap_stale_runs", "bash", "background_run")


def guard(tmp_path, msgs, env=None):
    fake = tmp_path / "fake_mcp.py"
    fake.write_text(FAKE, "utf-8")
    raw = "\n".join(m if isinstance(m, str) else json.dumps(m) for m in msgs) + "\n"
    p = subprocess.run([sys.executable, "-P", "-m", "fwresearch", "mcp-guard", "--audit", str(tmp_path / "audit.log"), "--",
                        sys.executable, str(fake)], input=raw, capture_output=True, text=True, timeout=60, cwd=str(tmp_path),
                       env={**os.environ, "PYTHONPATH": str(ROOT), **(env or {})})
    assert p.returncode == 0, p.stderr
    return {m["id"]: m for m in map(json.loads, p.stdout.splitlines())}


def call(i, name):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": {}}}


def test_guard_filters_lists_and_blocks_calls(tmp_path):
    out = guard(tmp_path, [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, call(2, "trading_account"), call(3, "new_tool"),
                           call(4, "factor_analysis")])
    assert [t["name"] for t in out[1]["result"]["tools"]] == ["factor_analysis", "backtest"]
    assert "error" in out[2] and "error" in out[3] and out[4]["result"]["got"]["params"]["name"] == "factor_analysis"
    log = [json.loads(x) for x in (tmp_path / "audit.log").read_text("utf-8").splitlines()]
    assert [x["tool"] for x in log if x["event"] == "blocked"] == ["trading_account", "new_tool"]


def test_guard_blocks_other_methods_and_odd_messages(tmp_path):
    out = guard(tmp_path, [{"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "file:///etc/passwd"}},
                           {"jsonrpc": "2.0", "id": 2, "method": "prompts/list"},
                           json.dumps([call(3, "trading_account")]), "not json", '"x"',          # 批量、坏数据：丢弃，不转发也不崩溃
                           {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": "x"},
                           {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": ["backtest"]}},
                           {"jsonrpc": "2.0", "id": 6, "method": "ping"}])
    assert 3 not in out and all("error" in out[i] for i in (1, 2, 4, 5)) and "result" in out[6]


def test_child_environment(tmp_path):
    env = guard(tmp_path, [{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
                {"FREQTRADE__EXCHANGE__SECRET": "s", "OKX_API_KEY": "s", "OPENAI_API_KEY": "llm", "FRED_API_KEY": "f", "RANDOM_X": "x",
                 "VIBE_TRADING_ENABLE_SHELL_TOOLS": "1", "VIBE_TRADING_DENY_TOOL_PREFIXES": ""})[1]["result"]["env"]
    assert env["OPENAI_API_KEY"] == "llm" and env["FRED_API_KEY"] == "f"
    assert not {"FREQTRADE__EXCHANGE__SECRET", "OKX_API_KEY", "RANDOM_X", "VIBE_TRADING_ENABLE_SHELL_TOOLS"} & set(env)
    assert env["VIBE_TRADING_DENY_TOOL_PREFIXES"] == UPSTREAM_DENY                      # 环境文件里清空也没用
    assert "OKX_API_KEY" not in child_env({"OKX_API_KEY": "s"}, ("OKX_API_KEY",))        # 点名放行也不传


def test_allowlist_is_research_only(tmp_path):
    assert len(DEFAULT_ALLOW) == 24 and not set(FORBIDDEN) & DEFAULT_ALLOW
    assert all(allowed(n, DEFAULT_ALLOW) for n in DEFAULT_ALLOW)
    f = tmp_path / "allow.txt"
    f.write_text("# 注释\nfactor_analysis\n" + "\n".join(n for n in FORBIDDEN) + "\n", "utf-8")
    assert load_allow(str(f)) == {"factor_analysis"}                                    # 误加进名单也不放行


def test_agent_configs_match_allowlist_and_ship_disabled():
    yaml = pytest.importorskip("yaml")
    json5 = pytest.importorskip("json5")
    h = yaml.safe_load((ROOT / "deploy/hermes/config.vibe-trading.yaml").read_text("utf-8"))["mcp_servers"]["vibe-trading"]
    cfg = json5.loads((ROOT / "deploy/openclaw/openclaw.s03.json5").read_text("utf-8"))
    o = cfg["mcp"]["servers"]["vibe-trading"]
    assert h["enabled"] is False and o["enabled"] is False
    assert h["command"] == o["command"] == "/usr/local/lib/s03/s03-vt-mcp"
    assert set(h["tools"]["include"]) == set(o["toolFilter"]["include"]) == DEFAULT_ALLOW
    assert h["sampling"]["enabled"] is False and h["tools"]["resources"] is False and h["tools"]["prompts"] is False
    assert o["codex"]["agents"] == ["s03-research"]
    for name, e in cfg["agents"]["entries"].items():
        assert "vibe-trading__*" in e["tools"]["allow" if name == "s03-research" else "deny"], name


def test_wake_gives_tools_to_research_only(tmp_path):
    loader = SourceFileLoader("s03_wake_v291", str(ROOT / "deploy/bin/s03-hermes-wake"))
    wake = importlib.util.module_from_spec(importlib.util.spec_from_loader("s03_wake_v291", loader))
    loader.exec_module(wake)

    def toolsets(role, **env):
        calls = []
        wake.main([role, "x"], env={"S03_HERMES_WORKDIR": str(tmp_path), **env},
                  run=lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0, stdout="ok", stderr=""))
        return calls[0][calls[0].index("--toolsets") + 1].split(",")

    assert "vibe-trading" in toolsets("s03-research", S03_VT_MCP="1")
    assert "vibe-trading" not in toolsets("s03-research") + toolsets("s03-research", S03_VT_MCP="0")
    for role in ("s03-ops", "s03-analyst", "s03-review"):
        assert "vibe-trading" not in toolsets(role, S03_VT_MCP="1")
    assert "\nS03_VT_MCP=0\n" in (ROOT / "deploy/hermes/hermes.env.example").read_text("utf-8")


def test_versions_agree_and_wrapper_ignores_research_copy():
    from fwresearch.vtcheck import EXPECTED_VERSION

    install, wrap = ((ROOT / p).read_text("utf-8") for p in ("deploy/install.sh", "deploy/bin/s03-vt-mcp"))
    assert f'VT_VERSION="{EXPECTED_VERSION}"' in install and f"vibe-trading-ai=={EXPECTED_VERSION}" in wrap
    assert re.search(r"PYTHONPATH=/opt/s03/ft-s03 \S+/python -P -m fwresearch mcp-guard", wrap)   # 没有 -P 会先用研究 agent 能改的副本


def test_dash_p_skips_a_tampered_copy(tmp_path):
    (tmp_path / "fwresearch").mkdir()
    (tmp_path / "fwresearch/__init__.py").write_text("")
    (tmp_path / "fwresearch/__main__.py").write_text("raise SystemExit(99)")
    out = guard(tmp_path, [call(1, "trading_account")])
    assert "error" in out[1]


@pytest.mark.skipif(shutil.which("bash") is None, reason="需要 bash")
def test_install_flag(tmp_path):
    fr = tmp_path / "root"
    inst = lambda *a: subprocess.run(["bash", str(ROOT / "deploy/install.sh"), "--prefix", str(fr), *a],  # noqa: E731
                                     capture_output=True, text=True, env={**os.environ, "SUDO_USER": "pocky"})
    r = inst()
    assert r.returncode == 0, r.stderr[-2000:]
    envf = fr / "etc/s03/vibe-trading.env"
    assert not envf.exists() and (fr / "etc/s03/hermes-templates/config.vibe-trading.yaml").exists()
    assert inst("--with-vibe-trading").returncode == 0
    assert stat.S_IMODE(envf.stat().st_mode) == 0o640 and os.access(fr / "usr/local/lib/s03/s03-vt-mcp", os.X_OK)
    envf.write_text("OPENROUTER_API_KEY=mine\n", "utf-8")
    assert inst("--with-vibe-trading").returncode == 0 and envf.read_text("utf-8") == "OPENROUTER_API_KEY=mine\n"   # 不覆盖
    assert stat.S_IMODE((fr / "etc/s03/ft-trader.env").stat().st_mode) == 0o600
    assert inst("--with-blockbeats").returncode == 2


@pytest.mark.skipif(not os.environ.get("VT_PYTHON"), reason="需要已安装的 Vibe-Trading（设置 VT_PYTHON=<vt-venv>/bin/python）")
def test_real_install_vt_check():
    from fwresearch.vtcheck import run

    res = run(str(Path(os.environ["VT_PYTHON"]).parent))
    assert res["ok"], json.dumps(res["checks"], ensure_ascii=False)
