"""v2.106：AI 因子交易员（s03ft ai、ai_eval、AgentFactor）。行情和 LLM 回答都是假的，不联网。"""
from __future__ import annotations

import copy
import json
import os
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "user_data" / "strategies"))

import AgentFactor as S  # noqa: E402
import framework_base as F  # noqa: E402

from s03ft import ai, ai_eval as E  # noqa: E402

UTC = timezone.utc
DAY = datetime(2027, 1, 5, tzinfo=UTC)
AT = DAY + timedelta(minutes=50)
RULES = json.loads((ROOT / "user_data/ai-factor-rules.json").read_text("utf-8"))
COINS = ["BTC", *(f"C{i:02d}" for i in range(33))]


def frames(n=260, end=DAY):
    """每个币一份日线：编号越大波动越大、成交额越小。"""
    idx, rng = pd.date_range(end=pd.Timestamp(end) - pd.Timedelta(days=1), periods=n, freq="D"), np.random.default_rng(7)
    out = {}
    for i, c in enumerate(COINS):
        ret = rng.normal(0, 0.01 * (1 + i / 5), n)
        close = 100 * np.exp(np.cumsum(ret))
        out[c] = pd.DataFrame({"open": close, "high": close * (1 + 0.01 * (1 + i / 5)), "low": close * (1 - 0.01 * (1 + i / 5)), "close": close,
                               "volume": 1e6 / (1 + i) / close * (1 + 0.1 * rng.random(n))}, index=idx)
    return out


@pytest.fixture(scope="module")
def tab():
    fr = frames()
    pool = ai.members(fr, RULES)
    fund = {c: pd.Series(1e-5 * i, index=fr[c].index) for i, c in enumerate(COINS)}
    return {"pool": pool, "no_data": [], **ai.table(fr, {c: fund[c] for c in {*pool, "C32"}}, pool, ["C32"])}


@pytest.fixture
def home(tmp_path, tab, monkeypatch):
    for f in (*ai.FROZEN, "user_data/config-sim-okx.json"):
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / f, tmp_path / f)
    monkeypatch.setattr(ai, "collect", lambda h, r, d, held, log=None: copy.deepcopy(tab))
    return tmp_path


USED = {"main": ["big"], "sub": ["small"]}


def answer(body, opens=(("C01", "long", 0.5, 10),), closes=(), score=None):
    s = {r["coin"]: r["total"] - 50 for r in body["coins"]}
    s |= {c: 40 if d == "long" else -40 for c, d, _, _ in opens} | (score or {})
    return {"wake_id": body["wake_id"], "market": "震荡", "scores": s, "close": [{"coin": c, "reason": "理由失效"} for c in closes],
            "open": [{"coin": c, "side": d, "size": z, "stop_pct": p, "reason": "低波动且接近高点"} for c, d, z, p in opens]}, USED


# ---------------------------------------------------------------- 因子表
def test_candidates_only_live_crypto_listed_long_enough():
    old, new = str(ai.DAY_MS), str(int(DAY.timestamp() * 1000) - 30 * ai.DAY_MS)
    row = lambda c, **k: {"instId": f"{c}-USDT-SWAP", "instCategory": "1", "state": "live", "listTime": old, **k}  # noqa: E731
    rows = [row("BTC"), row("SOL"), row("TSLA", instCategory="3"), row("GOLD"), row("USDC"), row("NEW", listTime=new), row("OLD", state="suspend"),
            {**row("ETH"), "instId": "ETH-USD-SWAP"}]
    cfg = json.loads((ROOT / "user_data/config-sim-okx.json").read_text("utf-8"))
    assert ai.candidates(rows, cfg, DAY, 90) == ["BTC", "SOL"]


def test_candles_drop_the_unfinished_day(monkeypatch):
    t0 = int(DAY.timestamp() * 1000)
    rows = [[str(t0 - i * ai.DAY_MS), "1", "2", "0.5", str(i), "9", "10", "11", "0" if i == 0 else "1"] for i in range(4)]
    monkeypatch.setattr(ai, "get", lambda *a, **k: rows)
    f = ai.candles("BTC", DAY)
    assert list(f["close"]) == [3, 2, 1] and f.index[-1] == pd.Timestamp(DAY) - pd.Timedelta(days=1) and f["volume"].iloc[0] == 10
    assert ai.candles("BTC", DAY + timedelta(days=2)) is None      # 最新一天还没到


def test_table_directions_and_pool(tab):
    rows = {r["coin"]: r for r in tab["coins"]}
    assert len(tab["pool"]) == 30 and "C32" not in tab["pool"] and rows["C32"]["in_pool"] is False
    by_vol = sorted((rows[c] for c in tab["pool"]), key=lambda r: r["atr_pct"])
    assert [r["factors"]["low_vol"] for r in by_vol] == sorted((r["factors"]["low_vol"] for r in by_vol), reverse=True) and by_vol[0]["factors"]["low_vol"] == 98
    assert rows["BTC"]["factors"]["low_funding"] > rows["C28"]["factors"]["low_funding"]          # 费率低的排前面
    below = sum(rows[c]["atr_pct"] > rows["C32"]["atr_pct"] for c in tab["pool"])                 # 不在币池里的只和币池比，不影响别人的名次
    assert rows["C32"]["factors"]["low_vol"] == pytest.approx(100 * below / 30, abs=1)
    for r in rows.values():
        assert r["total"] == pytest.approx(sum(r["factors"].values()) / 4, abs=0.06) and all(0 <= x <= 100 for x in r["factors"].values())
    json.dumps(tab, allow_nan=False)


def test_table_does_not_look_ahead():
    """最后一天之后的数据不影响结果。"""
    full, cut = frames(), {c: f.iloc[:-5] for c, f in frames().items()}
    fund = {c: pd.Series(0.0, index=f.index) for c, f in full.items()}
    pool = ai.members(cut, RULES)
    a = ai.table(cut, {c: fund[c].iloc[:-5] for c in pool}, pool, [])
    b = ai.table({c: f.iloc[:-5].copy() for c, f in full.items()}, {c: fund[c].iloc[:-5] for c in pool}, pool, [])
    assert a == b


def test_collect_fails_when_too_many_coins_are_missing(monkeypatch):
    fr = frames()
    monkeypatch.setattr(ai, "get", lambda *a, **k: [])
    monkeypatch.setattr(ai, "candidates", lambda *a: COINS)
    monkeypatch.setattr(ai.time, "sleep", lambda s: None)
    monkeypatch.setattr(ai, "funding", lambda c, index: pd.Series(0.0, index=index))
    monkeypatch.setattr(ai, "candles", lambda c, d: None if c == "C05" else fr[c])
    got = ai.collect(ROOT, RULES, DAY, [])
    assert got["no_data"] == ["C05"] and len(got["pool"]) == 30
    with pytest.raises(RuntimeError, match="C05"):
        ai.collect(ROOT, RULES, DAY, ["C05"])                      # 持仓的币必须有数据
    monkeypatch.setattr(ai, "candles", lambda c, d: None if c in ("C05", "C06") else fr[c])
    with pytest.raises(RuntimeError, match="不齐"):
        ai.collect(ROOT, RULES, DAY, [])


# ---------------------------------------------------------------- 核对回答
V = {"wake_id": "w", "market": "m", "scores": {"A": 10, "B": -20, "C": 0}, "open": [], "close": []}


@pytest.mark.parametrize("bad", [{"wake_id": "x"}, {"extra": 1}, {"scores": {"A": 1, "B": 2}}, {"scores": {"A": 101, "B": 0, "C": 0}},
                                 {"scores": {"A": True, "B": 0, "C": 0}}, {"scores": {"A": float("nan"), "B": 0, "C": 0}}, {"open": {}}, {"market": None}])
def test_bad_votes_are_rejected(bad):
    with pytest.raises(ValueError):
        ai.check_vote({**V, **bad}, "w", ["A", "B", "C"], {}, RULES)


def test_bad_items_are_dropped_not_the_whole_vote():
    o = {"coin": "A", "side": "long", "size": 0.5, "stop_pct": 10, "reason": "r"}
    bad = [{**o, "size": 2}, {**o, "stop_pct": 3}, {**o, "coin": "Z"}, {**o, "side": "short"}, {**o, "reason": " "}, {**o, "lev": 9}, "x", {**o, "coin": "C"},
           {**o, "size": float("nan")}, {**o, "coin": "B", "side": "short"}]
    r = ai.check_vote({**V, "open": [*bad, o, o], "close": [{"coin": "B", "reason": "r"}, {"coin": "A", "reason": "r"}]}, "w", ["A", "B", "C"], {"B": {}}, RULES)
    assert [x["coin"] for x in r["open"]] == ["A"] and [x["coin"] for x in r["close"]] == ["B"] and len(r["dropped"]) == len(bad) + 2


def test_majority():
    v = lambda a, opens, closes=(): {"scores": {"A": a, "B": -5}, "open": [dict(coin=c, side=s, size=z, stop_pct=p, reason="r") for c, s, z, p in opens],  # noqa: E731
                                     "close": [dict(coin=c, reason="r") for c in closes]}
    r = ai.merge([v(10, [("A", 1, .25, 8), ("B", -1, 1, 10)], ["X"]), v(30, [("A", 1, 1.0, 12), ("B", 1, 1, 10)], ["X", "Y"]), v(90, [("A", 1, .5, 20)])], "2027-01-05", RULES)
    assert r["scores"] == {"A": 30, "B": -5} and [c["coin"] for c in r["close"]] == ["X"]
    o, = r["open"]
    assert (o["id"], o["pair"], o["size"], o["stop_pct"], o["votes"], o["priority"]) == ("ai-20270105-A-L", "A/USDT:USDT", .5, 12, 3, 1)


# ---------------------------------------------------------------- 每天一次
def test_run_writes_once(home):
    seen = []
    asker = lambda h, b: (seen.append([r["coin"] for r in b["coins"]]), answer(b))[1]  # noqa: E731
    r = ai.cmd_run(home, AT, asker)
    assert r["status"] == "trial" and r["valid_votes"] == 3 and [o["coin"] for o in r["open"]] == ["C01"]
    assert seen[0] != seen[1] and sorted(seen[0]) == sorted(seen[1])                               # 每次顺序不同
    d = json.loads((home / "user_data/ai_factor/days/2027-01-05.json").read_text("utf-8"))
    assert d["trial"] and d["until"] == (DAY + timedelta(minutes=180)).isoformat() and d["input_sha256"] == ai.sha(d["input"]) and len(d["votes"]) == 3
    assert [v["models"] for v in d["votes"]] == [USED] * 3
    assert json.loads((home / "user_data/pairs/ai-factor.json").read_text())["pairs"] == ["BTC/USDT:USDT", "C01/USDT:USDT"]
    assert ai.cmd_run(home, AT, lambda *a: pytest.fail("不能再问"))["status"] == "exists"


def test_run_needs_two_valid_answers_and_can_retry(home):
    n = iter(range(9))

    def asker(h, b):
        if next(n) in (0, 1):
            raise ValueError("坏回答")
        return answer(b)

    with pytest.raises(RuntimeError, match="只有 1 次"):
        ai.cmd_run(home, AT, asker)
    assert not (home / "user_data/ai_factor/days/2027-01-05.json").exists()
    assert ai.cmd_run(home, AT + timedelta(minutes=30), asker)["valid_votes"] == 3
    log = [json.loads(x) for x in (home / "user_data/ai_factor/log.jsonl").read_text("utf-8").splitlines()]
    assert [x["valid"] for x in log] == [1, 3] and log[0]["errors"] == ["坏回答"] * 2


def test_run_refuses_outside_the_window(home):
    with pytest.raises(RuntimeError, match="有效时间"):
        ai.cmd_run(home, DAY + timedelta(minutes=180), lambda *a: pytest.fail("不能问"))


def test_register_freezes_rules(home):
    with pytest.raises(RuntimeError, match="以后"):
        ai.cmd_register(home, "2027-01-04", AT)
    r = ai.cmd_register(home, "2027-01-05", DAY - timedelta(hours=1))
    assert r["end"] == "2027-03-30" and E.report(home, DAY)["progress"]["total_days"] == 84
    with pytest.raises(RuntimeError, match="已经登记"):
        ai.cmd_register(home, "2027-02-01", AT)
    assert ai.cmd_run(home, AT, lambda h, b: answer(b))["status"] == "ok"
    f = home / "user_data/ai-factor-rules.json"
    f.write_text(f.read_text("utf-8").replace('"weeks": 12', '"weeks": 2'), "utf-8")
    with pytest.raises(RuntimeError, match="ai-factor-rules"):
        ai.cmd_run(home, AT + timedelta(days=1), lambda *a: pytest.fail("不能问"))


def test_ask_goes_through_the_wake_script_without_tools(home, tmp_path):
    """真实的 s03-hermes-wake，加一个假的 hermes 命令。"""
    fake = tmp_path / "hermes"
    fake.write_text(f"#!{sys.executable}\nimport json,sys\nq=sys.stdin.read()\nopen({str(tmp_path / 'seen')!r},'w').write(json.dumps([sys.argv,q]))\n"
                    "print(json.dumps({'wake_id': 'w1', 'ok': 1}))\n")
    fake.chmod(0o755)
    env = {"S03_HERMES_BIN": str(fake), "S03_ROLES_DIR": "/nonexistent", "S03_HERMES_WORKDIR": "/nonexistent",
           "S03_HERMES_MODELS": str(tmp_path / "models.jsonl"), "HERMES_HOME": str(tmp_path)}        # 像 hermes.env 那样指向别处
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        assert ai.ask(home, {"mode": "daily", "wake_id": "w1", "coins": ["测试币"]}) == ({"wake_id": "w1", "ok": 1}, None)          # 查不到模型不影响回答
        with pytest.raises(ValueError):
            ai.ask(home, {"mode": "other", "wake_id": "w1"})
    finally:
        for k, v in old.items():
            os.environ.pop(k) if v is None else os.environ.update({k: v})
    argv, q = json.loads((tmp_path / "seen").read_text())
    assert argv[argv.index("--toolsets") + 1] == "delegation" and "测试币" in q and "中长线波段交易员" in q


def test_models_come_from_the_subagent_first():
    day = lambda *m: {"votes": [{"ok": True, "models": x} for x in m] + [{"ok": False}]}  # noqa: E731
    assert E.models([day(USED, None), day({"main": ["big"], "sub": []}, USED)]) == {"small": 2, "未知": 1, "big": 1}


# ---------------------------------------------------------------- 模拟盘的持仓
@pytest.fixture
def db(home):
    """用 freqtrade 自己的表结构建库，确认列名对得上。"""
    from freqtrade.persistence import Trade, init_db

    def make(rows):
        init_db(f"sqlite:///{home / 'user_data/tradesv3.ai-factor.dryrun.sqlite'}")
        for r in rows:
            day = datetime.strptime(r["id"].split("-")[1], "%Y%m%d")
            tag = F.encode_plan(r["open"] * .9, None, 0, r["id"], mode="taker")
            t = Trade(pair=f"{r['id'].split('-')[2]}/USDT:USDT", is_short=r["id"].endswith("S"), stake_amount=100, amount=2.0, open_rate=r["open"], fee_open=.0005,
                      fee_close=.0005, exchange="okx", is_open="pnl" not in r, enter_tag=tag, open_date=day + timedelta(hours=1), stop_loss=r["open"] * .9,
                      leverage=1.0, funding_fees=-.5)
            if "pnl" in r:
                t.close_date, t.close_profit_abs, t.exit_reason, t.close_rate = day + timedelta(days=r.get("days", 3)), r["pnl"], "ai_close", 1.0
            Trade.session.add(t)
        Trade.commit()
        Trade.session.remove()
    return make


def test_book_shows_positions_reasons_and_recent_results(home, db):
    ai.cmd_run(home, AT, lambda h, b: answer(b))
    db([{"id": "ai-20270105-C01-L", "open": 100.0}, {"id": "ai-20270105-C02-L", "open": 100.0, "pnl": -20.0}, {"id": "ai-20261101-C03-L", "open": 100.0, "pnl": 5.0}])
    held, done = ai.book(ai.Paths(home), DAY + timedelta(days=6), {"C01": 110.0})
    assert [(h["coin"], h["entry_reason"], h["pnl_pct"], h["pnl_r"], h["days_held"]) for h in held] == [("C01", "低波动且接近高点", 10.0, 1.0, 6.0)]
    assert [(x["coin"], x["result_r"], x["exit"]) for x in done] == [("C02", -1.0, "ai_close")]        # 30 天以前的不给
    r = ai.cmd_run(home, AT + timedelta(days=1), lambda h, b: answer(b, closes=["C01"], opens=[("C01", "long", .5, 10)]))
    assert r["open"] == [] and [c["coin"] for c in r["close"]] == ["C01"]                                # 已持有的不能再开
    assert "C01/USDT:USDT" in json.loads((home / "user_data/pairs/ai-factor.json").read_text())["pairs"]


# ---------------------------------------------------------------- 判断
REG = {"start": "2027-01-05", "end": "2027-03-30", "rules": RULES, "files": {}}


def sim(llm, factor, n=84, seed=1):
    """造 n 天：分数 = 系数 × 之后 7 天涨跌 + 噪声。"""
    rng, names = np.random.default_rng(seed), [f"K{i}" for i in range(30)]
    days = [(DAY + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(92)]
    px = np.exp(np.cumsum(rng.normal(0, .03, (92, 30)), axis=0))
    closes = {c: dict(zip(days, map(float, px[:, j]))) for j, c in enumerate(names)}
    out = []
    for i in range(n):
        fwd = np.log(px[i + 7] / px[i])
        z = lambda k: k * (fwd - fwd.mean()) / fwd.std() + rng.normal(0, 1, 30)  # noqa: E731
        a, b = z(llm), z(factor)
        out.append({"day": days[i], "scores": dict(zip(names, map(float, a))), "input": {"coins": [{"coin": c, "in_pool": True, "total": float(x)} for c, x in zip(names, b)]}})
    return out, closes


def trade(pnl=10.0, **k):
    return {"id": "ai-20270110-K1-L", "coin": "K1", "side": 1, "open_date": DAY, "close_date": DAY + timedelta(days=9), "close_profit_abs": pnl, "amount": 1, "open_rate": 1.0,
            "fee_open": 0.0, "fee_close": 0.0, "funding_fees": 0.0, **k}


@pytest.mark.parametrize("llm,factor,pnl,verdict", [(.5, 0, 10, "通过"), (.5, 0, -10, "没有通过"), (0, .5, 10, "没有通过"), (.3, .3, 10, None)])
def test_judge_needs_profit_and_better_scores(llm, factor, pnl, verdict):
    r = E.judge(*[(d, [trade(pnl)], c, REG) for d, c in [sim(llm, factor)]][0])
    assert r["scored_days"] == 84 and r["diff_low"] < r["diff"] and (verdict is None or r["verdict"] == verdict)


def test_judge_without_enough_days():
    days, closes = sim(1, 0, n=60)
    assert E.judge(days, [], closes, REG)["verdict"] == "数据不足"


def test_lower_bound_false_pass_rate():
    """两边一样好时，单侧 80% 下限大于 0 的次数应接近两成。"""
    rng = np.random.default_rng(3)
    hit = [E.lower_bound(list(np.convolve(rng.normal(0, 1, 90), np.ones(7) / 7, "valid")), .8, 400) > 0 for _ in range(200)]
    assert .12 < np.mean(hit) < .35


def test_open_trades_are_valued_at_the_end():
    closes = {"K1": {"2027-03-30": 1.5}}
    late = trade(99.0, close_date=datetime(2027, 4, 2, tzinfo=UTC), amount=10, fee_open=.001, fee_close=.001, funding_fees=-.1)
    assert E.net_profit([trade(-3.0), late], closes, REG["end"]) == pytest.approx(-3 + 5 - .01 - .015 - .1)


def test_report_hides_profit_until_the_end_and_judges_once(home, db, monkeypatch):
    assert E.report(home, AT)["status"] == "unregistered"
    ai.cmd_register(home, "2027-01-05", DAY - timedelta(hours=1))
    for i in range(3):
        ai.cmd_run(home, AT + timedelta(days=i), lambda h, b: answer(b))
    db([{"id": "ai-20270105-C01-L", "open": 100.0, "pnl": 12.0}, {"id": "ai-20270101-C02-L", "open": 100.0, "pnl": 50.0}])
    r = E.report(home, DAY + timedelta(days=2, hours=3))
    g = r["progress"]
    assert g["models"] == {"small": 9} and "small 9 次" in E.text(r)
    assert (g["passed_days"], g["valid_days"], g["trades"], g["agreement"], g["open_decisions"]) == (3, 3, 1, 1.0, 3)   # 登记前的不算
    assert "盈亏" in E.text(r) and "12.0" not in json.dumps(r) and not (home / "user_data/ai_factor/result.json").exists()
    assert E.report(home, datetime(2027, 4, 5, tzinfo=UTC))["status"] == "running"
    late, calls = datetime(2027, 4, 6, 1, tzinfo=UTC), []
    px = lambda coins, now: (calls.append(1), {c: {} for c in coins})[1]  # noqa: E731
    done = E.report(home, late, px)
    assert done["result"]["verdict"] == "数据不足" and "没有通过处理" in E.text(done)
    assert E.report(home, late + timedelta(days=9), px)["result"] == done["result"] and len(calls) == 1


# ---------------------------------------------------------------- 策略
def cfg(tmp, mode="dry_run", **over):
    return {"user_data_dir": tmp, "dry_run": True, "fw_sim_only": True, "exchange": {"name": "okx"}, "stake_currency": "USDT", "candle_type_def": "futures",
            "runmode": SimpleNamespace(value=mode), "fw_limits": {"risk_per_trade": .005, "max_open_risk": .03}, **over}


@pytest.fixture
def strat(home, monkeypatch):
    (home / "user_data").mkdir(exist_ok=True)
    opens = [("C01", "long", .5, 10), ("C02", "short", 1, 20)]
    ai.cmd_run(home, AT, lambda h, b: answer(b, opens))
    monkeypatch.setattr(S, "_now", lambda: AT)
    return S.AgentFactor(cfg(home / "user_data"))


@pytest.mark.parametrize("bad", [{"dry_run": False}, {"fw_sim_only": False}, {"exchange": {"name": "binance"}}, {"runmode": SimpleNamespace(value="live")}])
def test_strategy_only_runs_in_the_local_sim(tmp_path, bad):
    with pytest.raises(ValueError, match="只能用"):
        S.AgentFactor(cfg(tmp_path, **bad)).validate_settings()
    assert not list(tmp_path.rglob("*.json"))


def candles(start, n, price=100.0):
    return pd.DataFrame({"date": pd.date_range(pd.Timestamp(start), periods=n, freq="1h"), "open": price, "close": price})


@pytest.mark.parametrize("pair,col,stop,prio", [("C01/USDT:USDT", "enter_long", 90.0, 2), ("C02/USDT:USDT", "enter_short", 120.0, 1)])
def test_signal_on_the_last_candle_within_the_window(strat, monkeypatch, pair, col, stop, prio):
    strat.validate_settings()
    df = strat.populate_entry_trend(candles(DAY - timedelta(hours=10), 10), {"pair": pair})
    hit = df[df.get(col) == 1]
    assert list(hit.index) == [9] and hit["fw_stop"].iloc[0] == pytest.approx(stop) and hit["fw_entry_mode"].iloc[0] == "taker" and hit["fw_priority"].iloc[0] == prio
    monkeypatch.setattr(S, "_now", lambda: DAY + timedelta(minutes=180))
    assert "enter_tag" not in strat.populate_entry_trend(candles(DAY - timedelta(hours=10), 10), {"pair": pair})


def test_size_comes_from_the_decision(strat):
    tag = lambda u: F.encode_plan(90, None, 0, u, mode="taker")  # noqa: E731
    assert strat.entry_risk_scale(tag("ai-20270105-C01-L")) == .5 and strat.entry_risk_scale(tag("ai-20270105-C02-S")) == 1
    assert strat.entry_risk_scale(tag("ai-20270105-C09-L")) == 0 == strat.entry_risk_scale(None)
    assert strat.fw["stop_max_pct"] == 25


def test_each_decision_is_used_once(strat, monkeypatch):
    from freqtrade.persistence import Trade

    tag, had = F.encode_plan(90, None, 0, "ai-20270105-C01-L", mode="taker"), []
    monkeypatch.setattr(Trade, "get_trades_proxy", lambda **k: had)
    ask = lambda side="long", t=tag: strat.reserve_entry("C01/USDT:USDT", "limit", 1, 100, t, side, AT, None)  # noqa: E731
    assert ask() and not ask("short") and not ask(t=F.encode_plan(90, None, 0, "ai-20270104-C01-L", mode="taker"))
    had.append(SimpleNamespace(enter_tag=tag))
    assert not ask()


def test_close_only_positions_opened_before_the_decision(home):
    ai.cmd_run(home, AT, lambda h, b: answer(b))
    f = home / "user_data/ai_factor/days/2027-01-05.json"
    d = json.loads(f.read_text("utf-8"))
    f.write_text(json.dumps({**d, "close": [{"coin": "C01", "pair": "C01/USDT:USDT", "reasons": ["r"]}]}), "utf-8")
    s = S.AgentFactor(cfg(home / "user_data"))
    ask = lambda opened, pair="C01/USDT:USDT", now=AT: s.strategy_exit(pair, SimpleNamespace(open_date_utc=opened), now, 100, None)  # noqa: E731
    assert ask(DAY - timedelta(days=3)) == "ai_close" and ask(DAY + timedelta(minutes=55)) is None
    assert ask(DAY - timedelta(days=3), "C02/USDT:USDT") is None and ask(DAY - timedelta(days=3), now=AT + timedelta(days=1)) is None


def test_broken_day_file_means_no_trade(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "_now", lambda: AT)
    f = tmp_path / "ai_factor/days/2027-01-05.json"
    f.parent.mkdir(parents=True)
    f.write_text("{", "utf-8")
    assert "enter_tag" not in S.AgentFactor(cfg(tmp_path)).populate_entry_trend(candles(DAY, 3), {"pair": "C01/USDT:USDT"})


# ---------------------------------------------------------------- 配置与命令
def test_config_matches_what_the_user_approved():
    c = json.loads((ROOT / "user_data/ai-factor.json").read_text("utf-8"))
    assert c["fw_limits"] == {"risk_per_trade": .005, "max_open_risk": .03, "max_hold_days": 30, "max_positions": {"crypto": 5}}
    assert c["pairlists"][0]["pairlist_url"].endswith("/".join(S.PAIRS)) and "ai-factor" in c["db_url"] and ai.Paths(ROOT).db.name == c["db_url"].rsplit("/", 1)[1]
    b = RULES["bounds"]
    assert RULES["pool"]["top"] == 30 and b["size"] == [.25, 1] and b["max_open"] == 5 and RULES["votes"] == {**RULES["votes"], "ask": 3, "need": 2} and RULES["judge"]["weeks"] == 12
    assert b["stop_pct"][1] < S.AgentFactor.framework_params["stop_max_pct"]


def test_cli_registers_ai():
    from s03ft.cli import build_parser

    a = build_parser().parse_args(["ai", "register", "--start", "2027-02-01"])
    assert a.sub == "register" and callable(a.fn)
