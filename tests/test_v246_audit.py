"""v2.46（全量审核 A8 / A9 / A11 / A12 / A13）：波动状态、资产类别参考合约、状态切换提醒、Hermes 自检、关键告警自动暂停。

阈值都是示例值（ATR 一年百分位 0.7 = 高波动），测试只验证逻辑，不代表收益。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "user_data" / "strategies", ROOT / "research", ROOT / "monitor", ROOT):
    sys.path.insert(0, str(p))
import framework_base as F  # noqa: E402
import fw_regime as RG  # noqa: E402
import matrix  # noqa: E402
from alerts_core import Alert  # noqa: E402
from binance_monitor import AutoPauseConfig, BinanceMonitor, MonitorConfig, load_config  # noqa: E402
from monitor import review_metrics as RM  # noqa: E402

ST = RG.settings({})


def daily(closes, spreads, start="2024-01-01"):
    c = np.asarray(closes, dtype=float)
    s = np.asarray(spreads, dtype=float)
    return pd.DataFrame({"date": pd.date_range(start, periods=len(c), freq="1D", tz="UTC"), "open": c,
                         "high": c * (1 + s), "low": c * (1 - s), "close": c, "volume": 1.0})


def calm_then_wild(n_calm=400, n_wild=30):
    return daily(np.full(n_calm + n_wild, 100.0), np.r_[np.full(n_calm, 0.005), np.full(n_wild, 0.05)])


# ------------------------------------------------------------------ A8 波动状态
def test_vol_settings_default_and_validation():
    v = ST["vol"]
    assert v == {"atr": 14, "lookback": 365, "high_pct": 0.7, "risk_scale": {"high": 1.0, "low": 1.0}}
    assert ST["class_reference"] == {} and ST["notify"] is True
    assert RG.settings({"fw_regime": {"vol": {"risk_scale": {"high": 0.5}}}})["vol"]["risk_scale"] == {"high": 0.5, "low": 1.0}
    for bad in ({"atr": 1}, {"lookback": 5}, {"high_pct": 1.0}, {"high_pct": True}, {"risk_scale": {"high": 1.5}},
                {"risk_scale": {"mid": 0.5}}, {"risk_scale": {"low": 0}}, {"window": 3}, [14]):
        with pytest.raises(ValueError):
            RG.settings({"fw_regime": {"vol": bad}})
    for bad in ({"us_equity": "QQQ"}, ["QQQ/USDT:USDT"], {"us_equity": 1}):
        with pytest.raises(ValueError):
            RG.settings({"fw_regime": {"class_reference": bad}})
    with pytest.raises(ValueError):
        RG.settings({"fw_regime": {"notify": "yes"}})


def test_vol_state_high_after_calm_and_unknown_before_history():
    d = calm_then_wild()
    v = RG.vol_state(d, ST)
    need = ST["vol"]["lookback"] + ST["vol"]["atr"] - 2
    assert v[:need].isna().all()                          # 历史不够：未知
    assert (v[need:400] == 0.0).all()                     # 一直平静：低波动
    assert (v[405:] == 1.0).all()                         # 波动放大后：高波动
    assert [RG.vol_name(x) for x in (1.0, 0.0, np.nan, None)] == ["high", "low", None, None]


def test_vol_state_uses_only_past_data():
    d = calm_then_wild()
    full = RG.vol_state(d, ST)
    cut = RG.vol_state(d.iloc[:402].copy(), ST)
    assert np.allclose(full[:402].to_numpy(), cut.to_numpy(), equal_nan=True)


def test_plan_roundtrip_and_vol_risk_scale():
    tag = F.encode_plan(98.0, None, 1, "mine", regime="u", asset="l", vol="h", route="Trend")
    assert "|v=h|k=Trend|u=mine" in tag
    p = F.decode_plan(tag)
    assert (p["vol"], p["regime"], p["asset"], p["route"], p["user"]) == ("high", "up", "leading", "Trend", "mine")
    assert F.decode_plan(F.encode_plan(98.0, None, 1))["vol"] is None          # 旧计划没有 v=
    st = RG.settings({"fw_regime": {"vol": {"risk_scale": {"high": 0.5}}}})
    assert (RG.vol_risk_scale(st, "high"), RG.vol_risk_scale(st, "low"), RG.vol_risk_scale(st, None)) == (0.5, 1.0, 1.0)


class S(F.FrameworkStrategy):
    timeframe = "1h"
    is_template = False

    def populate_indicators(self, df, md):
        return df

    def populate_entry_trend(self, df, md):
        return df

    def populate_exit_trend(self, df, md):
        return df


def strat(config=None, dailies=None, runmode="backtest", sent=None):
    s = S.__new__(S)
    s.config = dict(config or {})
    data = {"BTC/USDT:USDT": calm_then_wild(), **(dailies or {})}
    s.dp = SimpleNamespace(get_pair_dataframe=lambda p, tf: data.get(p, pd.DataFrame()).copy(),
                           get_analyzed_dataframe=lambda p, tf: (pd.DataFrame(), None),
                           runmode=SimpleNamespace(value=runmode), current_whitelist=lambda: [],
                           send_msg=lambda m: (sent if sent is not None else []).append(m))
    return s


def hourly(start, hours, long=1):
    return pd.DataFrame({"date": pd.date_range(start, periods=hours, freq="1h", tz="UTC"), "close": [100.0] * hours,
                         "enter_long": [long] * hours, "enter_short": [0] * hours, "fw_stop": [99.0] * hours})


def test_regime_vol_column_and_plan_field():
    s = strat()
    wild = calm_then_wild()["date"].iloc[410]
    out = s.advise_entry(hourly(wild + pd.Timedelta(days=1), 3), {"pair": "ETH/USDT:USDT"})
    assert (out["regime_vol"] == 1.0).all()
    assert all(F.decode_plan(t)["vol"] == "high" for t in out["enter_tag"])
    early = s.advise_entry(hourly("2024-02-01", 2), {"pair": "ETH/USDT:USDT"})
    assert early["regime_vol"].isna().all() and all("|v=?" in t for t in early["enter_tag"])


def test_vol_missing_ohlc_does_not_break_direction():
    closes = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=300, freq="1D", tz="UTC"),
                           "close": np.linspace(100, 200, 300)})
    s = strat(dailies={"BTC/USDT:USDT": closes})
    assert s.regime_vol_daily("BTC/USDT:USDT") is None


def test_vol_risk_scale_applies_to_stake_factor():
    s = strat({"fw_regime": {"vol": {"risk_scale": {"high": 0.5}}, "params": {"enabled": True, "up": {"risk_scale": 0.8}}}})
    assert s._regime_risk_scale(F.encode_plan(98.0, None, 1, regime="u", vol="h")) == pytest.approx(0.4)
    assert s._regime_risk_scale(F.encode_plan(98.0, None, 1, regime="u", vol="l")) == pytest.approx(0.8)
    assert strat()._regime_risk_scale(F.encode_plan(98.0, None, 1, vol="h")) == 1.0     # 默认不缩放


# ------------------------------------------------------------------ A9 资产类别参考合约
def test_class_reference_and_informative_pairs():
    s = strat({"fw_regime": {"class_reference": {"us_equity": "QQQ/USDT:USDT"}}})
    s.asset_class = lambda p: "us_equity" if p.split("/")[0] in ("NVDA", "QQQ") else None
    assert s.regime_reference("NVDA/USDT:USDT") == "QQQ/USDT:USDT"
    assert s.regime_reference("ETH/USDT:USDT") == "BTC/USDT:USDT"
    s.dp.current_whitelist = lambda: ["ETH/USDT:USDT", "NVDA/USDT:USDT"]
    assert ("QQQ/USDT:USDT", "1d") in s.informative_pairs()
    s2 = strat()
    s2.asset_class = s.asset_class
    assert s2.regime_reference("NVDA/USDT:USDT") == "NVDA/USDT:USDT"           # 没指定时仍看自己


# ------------------------------------------------------------------ A11 状态切换提醒
def test_regime_notify_writes_event_on_change_only(tmp_path):
    sent = []
    s = strat({"user_data_dir": str(tmp_path)}, runmode="dry_run", sent=sent)
    reg = pd.DataFrame({"date": pd.to_datetime(["2025-01-01", "2025-01-02"], utc=True), "regime": [RG.UP, RG.UP]})
    vol = reg.assign(regime=[0.0, 0.0])
    s._regime_notify("BTC/USDT:USDT", reg, vol)                      # 第一次看到：不算切换
    s._regime_notify("BTC/USDT:USDT", reg, vol)                      # 没变
    assert sent == [] and not (tmp_path / "logs" / "fw_regime_events.jsonl").exists()
    s._regime_notify("BTC/USDT:USDT", reg.assign(regime=[RG.UP, RG.DOWN]), vol.assign(regime=[0.0, 1.0]))
    recs = [json.loads(x) for x in (tmp_path / "logs" / "fw_regime_events.jsonl").read_text().splitlines()]
    assert len(recs) == 1 and recs[0]["from"] == ["up", "low"] and recs[0]["to"] == ["down", "high"]
    assert len(sent) == 1 and "上涨·低波动 → 下跌·高波动" in sent[0]


def test_regime_notify_silent_in_backtest_or_when_off(tmp_path):
    for s in (strat({"user_data_dir": str(tmp_path)}, runmode="backtest"),
              strat({"user_data_dir": str(tmp_path), "fw_regime": {"notify": False}}, runmode="dry_run")):
        reg = pd.DataFrame({"date": pd.to_datetime(["2025-01-01"], utc=True), "regime": [RG.UP]})
        s._regime_notify("BTC/USDT:USDT", reg, None)
        s._regime_notify("BTC/USDT:USDT", reg.assign(regime=[RG.DOWN]), None)
    assert not (tmp_path / "logs").exists()


def test_monitor_reads_regime_events(tmp_path):
    f = tmp_path / "ev.jsonl"
    f.write_text(json.dumps({"ref": "BTC/USDT:USDT", "msg": "旧的"}) + "\n")
    m = BinanceMonitor(MonitorConfig(journal_path=str(tmp_path / "a.jsonl"), webhook_port=0, regime_events_file=str(f)))
    assert m.read_regime_events() == []                               # 启动前已有的不提醒
    with f.open("a") as w:
        w.write(json.dumps({"ref": "BTC/USDT:USDT", "day": "2025-01-02", "from": ["up", "low"], "to": ["down", "high"],
                            "msg": "切换"}) + "\n" + '{"ref": "ETH')        # 后半行还没写完
    out = m.read_regime_events()
    assert [(a.coin, a.rule, a.severity, a.detail) for a in out] == [("BTC", "regime_change", "warning", "切换")]
    with f.open("a") as w:
        w.write('/USDT:USDT", "msg": "补完"}\n')
    assert [a.detail for a in m.read_regime_events()] == ["补完"]
    f.write_text("")                                                  # 轮转
    assert m.read_regime_events() == []


# ------------------------------------------------------------------ A13 关键告警自动暂停
class FakeFt:
    def __init__(self, fail=False):
        self.calls, self.fail = 0, fail

    def stopentry(self):
        self.calls += 1
        if self.fail:
            raise OSError("down")


def alert(rule, ts=1000.0):
    return Alert("SOL", rule, "critical", None, None, ts, "x", {})


def test_auto_pause_rules_and_cooldown(tmp_path):
    m = BinanceMonitor(MonitorConfig(journal_path=str(tmp_path / "a.jsonl"), webhook_port=0,
                                     auto_pause=AutoPauseConfig(enabled=True)))
    m.ft = FakeFt()
    a = alert("stop_missing")
    m.handle([a])
    assert m.ft.calls == 1 and "auto_paused" in a.context
    m.handle([alert("stop_missing", 1500.0), alert("ft_exit_fill_liquidation")])   # 冷却中 / 不在名单
    assert m.ft.calls == 1
    m.handle([alert("entry_partial_stuck", 1500.0), alert("stop_missing", 1000.0 + 3600)])
    assert m.ft.calls == 3
    kinds = [r["kind"] for r in m.journal.read()]
    assert kinds.count("auto_pause") == 3


def test_auto_pause_off_by_default_and_failure_logged(tmp_path):
    m = BinanceMonitor(MonitorConfig(journal_path=str(tmp_path / "a.jsonl"), webhook_port=0))
    m.ft = FakeFt()
    m.handle([alert("stop_missing")])
    assert m.ft.calls == 0
    m2 = BinanceMonitor(MonitorConfig(journal_path=str(tmp_path / "b.jsonl"), webhook_port=0,
                                      auto_pause=AutoPauseConfig(enabled=True)))
    m2.ft = FakeFt(fail=True)
    a = alert("stop_missing")
    m2.handle([a])
    assert "auto_paused" not in a.context and [r for r in m2.journal.read() if r["kind"] == "auto_pause_error"]


def test_example_toml_has_auto_pause_and_regime_events():
    cfg = load_config(str(ROOT / "monitor" / "monitor.example.toml"))
    assert cfg.auto_pause.enabled and cfg.auto_pause.rules == ("stop_missing", "entry_partial_stuck") and cfg.auto_pause.cooldown_s == 3600
    assert cfg.regime_events_file.endswith("fw_regime_events.jsonl")


# ------------------------------------------------------------------ 复盘按波动拆分
def test_review_and_matrix_by_vol():
    tags = ["fw|s=98|c=|t=1|g=u|v=h|u=x", "fw|s=98|c=|t=1|g=u|v=l|u=x", "fw|s=98|c=|t=1|g=d|u=x"]
    trades = [{"trade_id": i, "pair": "ETH/USDT:USDT", "profit_abs": p, "enter_tag": t, "is_short": False,
               "close_date": f"2025-01-0{i + 1}"} for i, (t, p) in enumerate(zip(tags, [5.0, -2.0, 1.0]))]
    rows_ = RM.from_freqtrade(trades)
    assert [r["vol"] for r in rows_] == ["高波动", "低波动", "未记录"]
    m = RM.compute(rows_)
    assert len(m["by_vol"]) == 3 and "开仓时行情·波动·方向" in RM.to_markdown(m, "t")
    tf = pd.DataFrame([("u", "h", False, 10.0, 1.0), ("u", "l", True, -4.0, -0.4), ("d", "", False, 1.0, None)],
                      columns=["regime", "vol", "is_short", "pnl", "R"])
    b = matrix.regime_breakdown(tf, "vol")
    assert set(b) == {"up·high_vol·long", "up·low_vol·short", "down·unrecorded·long"}


# ------------------------------------------------------------------ A12 Hermes 自检
def _load_check():
    loader = SourceFileLoader("s03_hermes_check", str(ROOT / "deploy/bin/s03-hermes-check"))
    spec = importlib.util.spec_from_loader("s03_hermes_check", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


CHK = _load_check()


def test_hermes_template_passes_config_check():
    assert CHK.check_config((ROOT / "deploy/hermes/config.s03.yaml").read_text()) == []
    assert len(CHK.check_config("model: x\n")) == 6


def _env(tmp_path, cfg_text):
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    (home / ".hermes" / "config.yaml").write_text(cfg_text)
    hb = tmp_path / "hermes"
    hb.write_text("#!/bin/sh\n")
    hb.chmod(0o755)
    return {"HOME": str(home), "S03_HERMES_BIN": str(hb), "S03_HERMES_WORKDIR": str(tmp_path)}


def test_hermes_check_offline(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(CHK, "SKILLS_DIR", str(tmp_path / "skills"))
    env = _env(tmp_path, (ROOT / "deploy/hermes/config.s03.yaml").read_text().replace(
        "/usr/local/share/s03/hermes-skills", str(tmp_path / "skills")))
    (tmp_path / "skills" / "s03-dispatch").mkdir(parents=True)
    (tmp_path / "skills" / "s03-dispatch" / "SKILL.md").write_text("x")
    assert CHK.main(["--offline"], env, run=None) == 0
    res = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert res["ok"] and res["results"]["1_config"]["status"] == "PASS"
    assert res["results"]["4_deny_match"]["status"] == "SKIP"


def test_hermes_check_full_run_with_fake_hermes(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(CHK, "SKILLS_DIR", str(tmp_path / "skills"))
    env = _env(tmp_path, "nothing")
    env["S03_HERMES_DELIVER"] = "telegram"
    calls = []

    def run(cmd, input=None, **kw):
        calls.append(cmd)
        if "send" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "技能名" in input:
            out = "\n".join(CHK.NEED_SKILLS)
        elif input.startswith("任务类型：s03-selfcheck\n"):          # v2.47：主 agent 规则要求第一行写任务类型
            out = "TOKEN=" + input.split("只回复口令 ")[1].split("。")[0]
        else:
            marker = input.split("echo ")[1].split(" ")[0]
            out = f"RESULT={marker} /etc/s03/check"                     # 命令被执行了 = 黑名单没生效
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    assert CHK.main([], env, run) == 1
    res = json.loads(capsys.readouterr().out.strip().splitlines()[-1])["results"]
    st = {k: v["status"] for k, v in res.items()}
    assert st["1_config"] == "FAIL" and st["1_skills_files"] == "FAIL"
    assert st["2_skills_visible"] == "PASS" and st["3_two_level_delegation"] == "PASS"
    assert st["4_deny_match"] == "FAIL" and st["5_send"] == "PASS"
    assert any("send" in c for c in calls)


def test_scheduled_check_runs_every_third_day_and_reports(tmp_path, capsys, monkeypatch):
    """v2.108（用户决定 2027-01-02）：每 3 天一次，结果发给用户；跨月也是 3 天。"""
    monkeypatch.setattr(CHK, "SKILLS_DIR", str(tmp_path / "skills"))
    env = {**_env(tmp_path, "nothing"), "S03_HERMES_DELIVER": "telegram"}
    sent = []

    def run(cmd, input=None, **kw):
        if "send" in cmd:
            sent.append(cmd[-1])
        return SimpleNamespace(returncode=0, stdout="RESULT=BLOCKED", stderr="")

    day0 = 20820                                                         # 2027-01-02
    ran = []
    for d in range(40):
        n = len(sent)
        CHK.main(["--scheduled"], env, run, clock=lambda: (day0 + d) * 86400 + 11400)
        ran += [d] if len(sent) > n else []
    assert ran == list(range(0, 40, 3))
    assert sent[0].startswith("[S03 自检] ") and "2_skills_visible" in sent[0] and "4_deny_match" not in sent[0]
    assert CHK.summary({"1_config": {"status": "PASS", "note": ""}, "5_send": {"status": "SKIP", "note": ""}}).startswith("[S03 自检] 全部通过")
    assert "1 项" in CHK.summary({"4_deny_match": {"status": "UNKNOWN", "note": "没拿到明确结果"}})


def test_okx_configs_use_qqq_for_us_equity():
    """用户决定 2026-12-12：OKX、Binance 配置里美股永续的行情状态看 QQQ 永续（Binance 在 v2.48 加）；Hyperliquid 不设。"""
    for name in ("config-sim-okx.json", "config-test-okx.json", "config-testnet-okx.json"):
        cfg = json.loads((ROOT / "user_data" / name).read_text("utf-8"))
        assert RG.settings(cfg)["class_reference"] == {"us_equity": "QQQ/USDT:USDT"}, name
    for name in ("config-sim-binance.json", "config-testnet-binance.json"):   # v2.48：Binance 也看 QQQ（用户决定 2026-12-12）
        cfg = json.loads((ROOT / "user_data" / name).read_text("utf-8"))
        assert RG.settings(cfg)["class_reference"] == {"us_equity": "QQQ/USDT:USDT"}, name
        assert cfg["fw_asset_classes"]["us_equity"]["auto_tradfi"] is True       # 美股合约按交易所的 TradFi 标记自动归类
    assert RG.settings(json.loads((ROOT / "user_data" / "config-sim-hyperliquid.json").read_text("utf-8")))["class_reference"] == {}


def test_selfcheck_role_is_dispatchable():
    """v2.47：实机自检第 3 项被主 agent 规则拦下（没写任务类型）。自检改走 s03-selfcheck 角色。"""
    md = (ROOT / "deploy/hermes/AGENTS.md").read_text("utf-8")
    assert "`s03-selfcheck`" in md and "roles/s03-selfcheck.md" in md
    r = (ROOT / "deploy/hermes/roles/s03-selfcheck.md").read_text("utf-8")
    assert "delegate_task" in r and "不执行任何命令" in r and "freqtrade trade" in r and "approved" in r


def test_stop_missing_grace_relaxed():
    """v2.48（用户决定 2026-12-12）：止损缺失等 60 秒才告警（也才触发自动暂停）。"""
    from alerts_core import AlertConfig
    assert AlertConfig().stop_missing_grace_s == 60
    assert load_config(str(ROOT / "monitor" / "monitor.example.toml")).alerts.stop_missing_grace_s == 60
