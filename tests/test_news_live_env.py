"""实时运行（sim dryrun / testnet run）把新闻守卫文件路径传给 freqtrade：之前从终端启动拿不到 S03_NEWS_*，守卫从不生效。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from s03ft import cli, sim, testnet  # noqa: E402
from test_testnet import ADDR, PK, env_file  # noqa: E402

KEYS = ("S03_NEWS_FILE", "S03_NEWS_EVENTS_FILE")


def fake_defaults(tmp_path, monkeypatch, make=KEYS):
    d = {k: str(tmp_path / f"{k.lower()}.json") for k in KEYS}
    for k in make:
        Path(d[k]).write_text("{}", "utf-8")
    monkeypatch.setattr(sim, "NEWS_DEFAULTS", d)
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("S03_FT_EXTRA_CONFIG", raising=False)
    return d


def test_news_env_fills_only_missing_existing_files(tmp_path, monkeypatch):
    d = fake_defaults(tmp_path, monkeypatch, make=("S03_NEWS_FILE",))
    env = sim.news_env({"S03_NEWS_EVENTS_FILE": ""})
    assert env["S03_NEWS_FILE"] == d["S03_NEWS_FILE"]
    assert not env.get("S03_NEWS_EVENTS_FILE")                     # 文件不存在：不补（等于关闭）
    assert sim.news_env({"S03_NEWS_FILE": "/x.json"})["S03_NEWS_FILE"] == "/x.json"   # 已设置的值不动
    assert "未找到" in sim.news_note({}) and d["S03_NEWS_FILE"] in sim.news_note(env)


def test_sim_dryrun_passes_news_paths(tmp_path, monkeypatch, capsys):
    d = fake_defaults(tmp_path, monkeypatch)
    home = tmp_path / "home"                                         # 只要一份最小的模拟配置，不依赖仓库里的配置文件
    (home / "user_data").mkdir(parents=True)
    sim.config_path(home, "hyperliquid").write_text(json.dumps({"dry_run": True, "fw_sim_only": True,
                                                                "exchange": {"pair_whitelist": ["BTC/USDC:USDC"]}}), "utf-8")
    calls = []
    monkeypatch.setattr(sim.subprocess, "run", lambda cmd, cwd=None, env=None: calls.append((cmd, env)) or SimpleNamespace(returncode=0))
    a = SimpleNamespace(sub="dryrun", exchange="hyperliquid", strategy="MartinLukPullback", strategy_path=None, config=None,
                        json=False, timerange=None, timeframes=None, prepend=False)
    assert sim.cmd_sim(a, home, lambda *x: 0) == 0
    cmd, env = calls[0]
    assert cmd[:2] == ["freqtrade", "trade"] and "MartinLukPullback" in cmd
    assert all(env[k] == d[k] for k in KEYS)
    assert "新闻守卫" in capsys.readouterr().err


def test_testnet_run_passes_news_paths(tmp_path, monkeypatch):
    d = fake_defaults(tmp_path, monkeypatch)
    checked = []
    def record_checks(add, cf, home, extra, expected_exchange):
        checked.append((extra, expected_exchange))
    monkeypatch.setattr(testnet, "config_checks", record_checks)
    f = env_file(tmp_path, f"FREQTRADE__EXCHANGE__WALLET_ADDRESS={ADDR}\nFREQTRADE__EXCHANGE__PRIVATE_KEY={PK}\n")
    calls = []
    monkeypatch.setattr(testnet.subprocess, "run", lambda cmd, cwd=None, env=None: calls.append((cmd, env)) or SimpleNamespace(returncode=0))
    assert cli.main(["testnet", "run", "--exchange", "hyperliquid", "--env-file", str(f), "--strategy", "X"]) == 0
    assert checked == [([], "hyperliquid")]
    _, env = calls[0]
    assert all(env[k] == d[k] for k in KEYS)
    assert {k for k in env if k.startswith("FREQTRADE__")} == set(testnet.ENV_VARS["hyperliquid"])   # 凭据规则不变
