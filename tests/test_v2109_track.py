"""v2.109 策略研究员：每周用新行情复查主力因子。行情是合成的，LLM 和消息都是假的。"""
import importlib.machinery
import importlib.util
import json
import random
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest

from s03ft import cli, track as T

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc
SUN = datetime(2027, 1, 10, tzinfo=UTC)                                          # 周日
COINS = ["BTC"] + [f"C{i:02d}" for i in range(39)]
H3 = timedelta(hours=3)


@pytest.fixture
def home(tmp_path):
    (tmp_path / "fwresearch/factors").mkdir(parents=True)
    for f in ("fwresearch/universe.py", "fwresearch/factors/known.py"):
        shutil.copy(ROOT / f, tmp_path / f)
    (tmp_path / "user_data").mkdir()
    shutil.copy(ROOT / "user_data/config-sim-okx.json", tmp_path / "user_data/")
    return tmp_path


class Market:
    """合成行情：vol 越小的币每天涨得越多，所以“低波动偏强”在这里是真的；资金费率和涨跌无关。"""

    def __init__(self, monkeypatch, drift=True):
        self.gone, self.down, self.asked = {}, set(), []
        idx = pd.date_range("2026-01-01", "2027-03-31", freq="D", tz="UTC")
        self.frames = {}
        for i, c in enumerate(COINS):
            rng = np.random.default_rng(i)
            vol = 0.01 + 0.002 * i
            r = rng.normal(0, 0.002, len(idx)) + ((0.02 - 0.001 * i) if drift else 0)
            close = pd.Series(100 * np.exp(np.cumsum(r)), idx)
            self.frames[c] = pd.DataFrame({"open": close, "high": close * (1 + vol), "low": close * (1 - vol), "close": close,
                                           "volume": 1e6 * rng.uniform(0.5, 1.5, len(idx)) / close})
        monkeypatch.setattr(T.ai, "get", self.get)
        monkeypatch.setattr(T.ai, "candles", self.candles)
        monkeypatch.setattr(T.ai, "_each", lambda fn, items, per_sec: [fn(x) for x in items])
        monkeypatch.setattr(T.ai, "funding", lambda c, index: pd.Series(0.0001 * (COINS.index(c) * 7 % 40), index))

    def get(self, path, **q):
        if path == "public/instruments":
            return [{"instId": f"{c}-USDT-SWAP", "instCategory": "1", "state": "live", "listTime": "0"} for c in COINS if c not in self.gone]
        coin = q["instId"].split("-")[0]
        t0 = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp() * 1000)
        return [{"fundingTime": str(t0 + k * 28_800_000), "realizedRate": "0.0001" if coin != "BTC" else "0", "fundingRate": "0"} for k in range(360)][::-1]

    def candles(self, coin, as_of, last_only=True):
        self.asked.append(coin)
        if coin in self.down:
            return None
        f = self.frames[coin].loc[:pd.Timestamp(as_of) - pd.Timedelta(days=1)]
        return f.loc[:pd.Timestamp(self.gone[coin], tz="UTC")] if coin in self.gone else f


def say(home, body):
    return {"wake_id": body["wake_id"], "text": "低波动这一周符合预期，样本还少，现在还看不出来。"}


def go(home, when, asker=say, out=None):
    return T.cmd_run(home, when, asker, (out if out is not None else []).append)


def saved(home, kind, day):
    return json.loads((home / f"user_data/factor_track/{kind}/{day}.json").read_text("utf-8"))


# ------------------------------------------------------------------ 每周一次
def test_first_week_records_second_week_scores(home, monkeypatch):
    mk, sent = Market(monkeypatch), []
    first = go(home, SUN + H3, out=sent)
    assert first["status"] == "ok" and first["settled"] == [] and "下周日出第一份结果" in sent[0]
    reg = json.loads((home / "user_data/factor_track/register.json").read_text("utf-8"))
    assert [i["factor"] for i in reg["items"]] == [f for _, f, _ in T.ai.FACTORS] and {i["direction"] for i in reg["items"]} == {"low"}
    week = saved(home, "weeks", "2027-01-10")
    assert len(week["pool"]) == 30 and set(week["values"]) == set(T.BASELINE)
    assert go(home, SUN + H3 * 2, out=sent)["status"] == "exists" and len(sent) == 1      # 同一周不重复发
    second = go(home, SUN + T.WEEK + H3, out=sent)
    assert second["settled"] == ["2027-01-10"] and second["comment"] is True
    res = saved(home, "results", "2027-01-10")
    f = mk.frames                                                                       # 另算一遍：排序相关和强弱差
    ret = {c: f[c]["close"][pd.Timestamp("2027-01-16", tz="UTC")] / f[c]["close"][pd.Timestamp("2027-01-09", tz="UTC")] - 1 for c in week["pool"]}
    natr = week["values"]["haa_natr14"]
    want = -pd.Series(natr).rank().corr(pd.Series(ret).rank())
    got = res["factors"]["haa_natr14"]
    assert got["ic"] == pytest.approx(want, abs=1e-4) and got["ic"] > 0.9 and got["coins"] == 30 and got["spread"] > 0 and got["spread_has_funding"]
    assert abs(res["factors"]["haa_funding_rate"]["ic"]) < 0.5
    assert res["btc"] == pytest.approx(f["BTC"]["close"][pd.Timestamp("2027-01-16", tz="UTC")] / f["BTC"]["close"][pd.Timestamp("2027-01-09", tz="UTC")] - 1, abs=1e-5)
    assert "低波动" in sent[1] and "观察中" in sent[1] and "研究员的说明" in sent[1] and "不改任何策略" in sent[1]


def test_values_use_only_data_before_the_week(home, monkeypatch):
    """同一周晚几天补跑，因子值不变：不会用到周日 00:00 之后的行情。"""
    Market(monkeypatch)
    go(home, SUN + H3)
    a = saved(home, "weeks", "2027-01-10")
    (home / "user_data/factor_track/weeks/2027-01-10.json").unlink()
    (home / "user_data/factor_track/reports/2027-01-10.md").unlink()
    go(home, SUN + timedelta(days=4))
    assert saved(home, "weeks", "2027-01-10")["values"] == a["values"]


def test_missed_week_is_settled_with_its_own_dates(home, monkeypatch):
    Market(monkeypatch)
    go(home, SUN + H3)
    r = go(home, SUN + 3 * T.WEEK + H3)
    assert r["settled"] == ["2027-01-10"] and saved(home, "results", "2027-01-10")["to"].startswith("2027-01-17")
    assert (home / "user_data/factor_track/weeks/2027-01-31.json").exists()


def test_registered_midweek_starts_next_sunday(home, monkeypatch):
    Market(monkeypatch)
    assert go(home, SUN + timedelta(days=3))["status"] == "waiting" and not (home / "user_data/factor_track/reports").exists()
    assert go(home, SUN + T.WEEK + H3)["status"] == "ok" and len(saved(home, "weeks", "2027-01-17")["values"]) == 4


def test_delisted_coins_and_bad_downloads(home, monkeypatch):
    mk = Market(monkeypatch)
    go(home, SUN + H3)
    pool = saved(home, "weeks", "2027-01-10")["pool"]
    a, b, c = [x for x in pool if x != "BTC"][:3]
    mk.down = {c}                                                                       # 还在交易但没取到：稍后重试，不写结果
    with pytest.raises(RuntimeError, match="日线不齐"):
        go(home, SUN + T.WEEK + H3)
    assert not (home / "user_data/factor_track/results").exists()
    mk.down, mk.gone = {b}, {a: "2027-01-12", b: "2027-01-12"}                          # a 中途下架有价格，b 连历史也没有了
    go(home, SUN + T.WEEK + H3)
    res = saved(home, "results", "2027-01-10")
    assert res["ended_early"] == [a] and res["missing"] == [b] and res["factors"]["haa_natr14"]["coins"] == 29


def test_changed_formula_stops_the_tracking(home, monkeypatch):
    Market(monkeypatch)
    go(home, SUN + H3)
    (home / "fwresearch/factors/known.py").write_text("# changed")
    with pytest.raises(RuntimeError, match="公式有改动"):
        go(home, SUN + T.WEEK + H3)


# ------------------------------------------------------------------ 研究员的说明
@pytest.mark.parametrize("answer", [
    lambda b: {"wake_id": b["wake_id"], "text": "低波动上周的排序相关是 0.987，明显有效。"},                 # 周报里没有的数字
    lambda b: {"wake_id": "x", "text": "样本还少，现在还看不出来什么。"},
    lambda b: {"wake_id": b["wake_id"], "text": "短"},
    lambda b: ["不是对象"]])
def test_bad_comment_is_dropped_report_still_sent(home, monkeypatch, answer):
    Market(monkeypatch)
    go(home, SUN + H3)
    out = []
    r = go(home, SUN + T.WEEK + H3, lambda h, b: answer(b), out)
    assert r["comment"] is False and r["comment_error"] and len(out) == 1 and "研究员的说明" not in out[0] and "| 低波动 |" in out[0]


def test_ask_uses_this_folders_wake_script_and_role(home, monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return NS(returncode=0, stdout='警告\n{"wake_id": "t", "text": "x"}\n', stderr="")

    monkeypatch.setattr(T.subprocess, "run", run)
    assert T.ask(home, {"mode": "weekly", "wake_id": "t"}) == {"wake_id": "t", "text": "x"}
    assert seen["cmd"][1:] == [str(home / "deploy/bin/s03-hermes-wake"), "s03-research-weekly", "weekly"]
    assert seen["env"]["S03_ROLES_DIR"] == str(home / "deploy/hermes/roles")


def test_wake_script_gives_the_role_no_tools(tmp_path):
    loader = importlib.machinery.SourceFileLoader("wake_v2109", str(ROOT / "deploy/bin/s03-hermes-wake"))
    w = importlib.util.module_from_spec(importlib.util.spec_from_loader("wake_v2109", loader))
    loader.exec_module(w)
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        return NS(returncode=0, stdout='{"wake_id": "t", "text": "好"}', stderr="")

    env = {"S03_ROLES_DIR": str(ROOT / "deploy/hermes/roles"), "S03_HERMES_DELIVER": "telegram", "S03_HERMES_BIN": "/x/hermes", "HOME": str(tmp_path)}
    body = NS(read=lambda n: json.dumps({"mode": "weekly", "wake_id": "t", "report": "…"}))
    assert w.main(["s03-research-weekly", "weekly"], env, run, body) == 0
    (cmd, kw), = calls                                                                  # 只问一次，唤醒脚本自己不发消息
    assert cmd[cmd.index("--toolsets") + 1] == "delegation" and "策略研究员的每周说明" in kw["input"]


def test_deliver_only_when_configured(monkeypatch):
    calls = []
    monkeypatch.setattr(T.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or NS(returncode=0))
    monkeypatch.delenv("S03_HERMES_DELIVER", raising=False)
    T.deliver("x")
    assert calls == []
    monkeypatch.setenv("S03_HERMES_DELIVER", "telegram")
    monkeypatch.setenv("S03_HERMES_BIN", "/x/hermes")
    T.deliver("周报")
    assert calls[0][:4] == ["/x/hermes", "send", "--to", "telegram"] and calls[0][4].endswith("周报")


# ------------------------------------------------------------------ 结论
def history(ics, fid="f"):
    return [{"as_of": f"w{i:04d}", "factors": {fid: {"ic": v, "spread": 0.01, "coins": 30}}} for i, v in enumerate(ics)]


def item(ic=None, sd=None):
    return {"factor": "f", "name": "f", "stopped": None, "baseline": ic and {"ic": ic, "sd": sd}}


def noisy(mean, n, sd=0.3, seed=1):
    rng = random.Random(seed)
    x = [rng.gauss(0, 1) for _ in range(n)]
    m = sum(x) / n
    s = (sum((v - m) ** 2 for v in x) / (n - 1)) ** 0.5
    return [mean + sd * (v - m) / s for v in x]


@pytest.mark.parametrize("mean,n,status,look", [
    (0.20, 51, "观察中", None), (0.20, 52, "仍有效", 1), (0.05, 52, "分不出", 1), (-0.05, 52, "明显比基准弱", 1), (0.20, 103, "仍有效", 1), (0.20, 104, "仍有效", 2)])
def test_conclusion_only_once_a_year(mean, n, status, look):
    s = T.standing(item(0.124, 0.32), history(noisy(mean, 52) * 2)[:n] if n > 52 else history(noisy(mean, 52)[:n]), T.RULES)
    assert (s["status"], s["look"], s["weeks"]) == (status, look, n)


def test_new_ideas_need_stronger_evidence_and_have_no_baseline():
    ics = history(noisy(0.095, 52))
    assert T.standing(item(0.124, 0.32), ics, T.RULES)["status"] == "仍有效"
    s = T.standing(item(), ics, T.RULES)
    assert s["status"] == "分不出" and s["baseline_ic"] is None and "weeks_needed" not in s


def test_error_budget_never_exceeds_five_percent():
    spent = sum(1 / (k * (k + 1)) for k in range(1, 500))
    assert spent < 1 and T.RULES["error"] == 0.05


# ------------------------------------------------------------------ 新想法
def test_add_and_stop(home, monkeypatch):
    Market(monkeypatch)
    p = T.Paths(home)
    go(home, SUN + H3)
    wed = SUN + timedelta(days=3)
    T.add(p, wed, "haa_realized_vol", "low", "另一种波动率")
    for bad, msg in ((("nope", "low", "x"), "lab idea"), (("haa_natr14", "high", "x"), "已经登记"), (("haa_rsi14", "low", " "), "--reason")):
        with pytest.raises(ValueError, match=msg):
            T.add(p, wed, *bad)
    T.stop(p, wed, "haa_funding_rate")
    go(home, SUN + T.WEEK + H3)
    v = saved(home, "weeks", "2027-01-17")["values"]
    assert "haa_realized_vol" in v and "haa_funding_rate" not in v and "haa_realized_vol" not in saved(home, "weeks", "2027-01-10")["values"]
    text = (home / "user_data/factor_track/reports/2027-01-17.md").read_text("utf-8")
    assert "已停止跟踪" in text and "| haa_realized_vol | 无数据 |" in text
    with pytest.raises(ValueError, match="没有正在跟踪"):
        T.stop(p, wed, "haa_funding_rate")


def test_at_most_six_new_ideas(home, monkeypatch):
    from fwresearch.factors import known
    p = T.Paths(home)
    ids = [f.id for f in known.library(["alpha158"]) if f.id not in T.BASELINE][:7]
    for i in ids[:6]:
        T.add(p, SUN, i, "low", "试")
    with pytest.raises(ValueError, match="最多加 6 个"):
        T.add(p, SUN, ids[6], "low", "试")


def test_cli(home, monkeypatch, capsys):
    monkeypatch.setattr(cli, "HOME", home)
    assert cli.main(["track", "report"]) == 1 and "还没有周报" in capsys.readouterr().err
    assert cli.main(["track", "add", "--factor", "haa_realized_vol", "--direction", "low", "--reason", "试"]) == 0
    assert cli.main(["track", "list"]) == 0 and "haa_realized_vol" in capsys.readouterr().out
    assert cli.main(["track", "stop"]) == 2


@pytest.mark.parametrize("now,want", [("2027-01-10T00:00", "2027-01-10"), ("2027-01-16T23:59", "2027-01-10"), ("2027-01-17T03:00", "2027-01-17")])
def test_sunday(now, want):
    assert f"{T.sunday(datetime.fromisoformat(now).replace(tzinfo=UTC)):%Y-%m-%d}" == want
