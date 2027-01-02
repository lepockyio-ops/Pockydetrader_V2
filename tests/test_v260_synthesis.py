"""v2.60 多来源快照与综合判断：资金费率、标记价、机构周报观点按时点进入快照，判断逐条处理观点。"""
import io
import json
from datetime import timedelta
from pathlib import Path

import pandas as pd
import pytest

from s03ft import cli, market, plans
from s03ft import reports as R
from test_v255_observation import NOW, PAIR, WAKE, args, capture, decision, write
from test_v259_reports import FakeDrive, TEXT, drive_files, make_docx

ROOT = Path(__file__).resolve().parents[1]
RECEIVED = NOW - timedelta(days=1)


@pytest.fixture
def env(tmp_path, monkeypatch):
    def forbidden(*a, **k):
        pytest.fail("综合判断触达交易接口、网络或外部进程")
    monkeypatch.setattr(cli, "gate_call", forbidden)
    monkeypatch.setattr(cli.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(cli.subprocess, "run", forbidden)
    monkeypatch.setenv("S03_OBSERVATIONS_DB", str(tmp_path / "观察.sqlite"))
    monkeypatch.setenv("S03_PLANS_DB", str(tmp_path / "计划.sqlite"))
    monkeypatch.setenv("S03_REPORTS_DOCS_DB", str(tmp_path / "docs.sqlite"))
    write(tmp_path)
    return tmp_path


def funding(root, rates=None, end=NOW + timedelta(hours=8)):
    dates = pd.date_range(end=pd.Timestamp(end).floor("8h"), periods=12, freq="8h")
    rates = [0.0001 * (i + 1) for i in range(12)] if rates is None else rates
    pd.DataFrame({"date": dates, "funding_rate": rates}).to_feather(root / "TEST_USDT_USDT-8h-funding_rate.feather")


def mark(root, close=118.0):
    step = pd.Timedelta(hours=1)
    opens = pd.date_range(end=pd.Timestamp(NOW).floor(step), periods=5, freq=step)
    pd.DataFrame({"date": opens, "open": close, "high": close, "low": close, "close": close,
                  "volume": 0}).to_feather(root / "TEST_USDT_USDT-1h-mark.feather")


QUOTE = "Support 42,000 and 40000"


def report(root, asset="TEST", received=RECEIVED):
    token = root / "token.json"
    token.write_text(json.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r", "scope": R.SCOPE}))
    files = [{**f, "modifiedTime": received.isoformat()} for f in drive_files()]
    http = FakeDrive(files, {"fileA_000001": make_docx([t.replace("BTC", asset) for t in TEXT])})
    return R.fetch("folder_1234567890", token, root / "docs.sqlite", root / "raw", http, received)["new"][0]["sha256"]


def obs(argv, data=None, now=NOW):
    return market.run(cli.build_parser().parse_args(argv), now, io.StringIO(json.dumps(data)))


def snap(root, *sources, wake=WAKE, extra=()):
    return obs(capture(root, "--sources", *sources, "--mark-tf", "1h", *extra, wake=wake))


def synth(s, view="wait", stance="rejected"):
    snapshot = s["snapshot"]
    d = {"snapshot_id": s["snapshot_id"], "view": view, "thesis": "合成数据测试", "confidence": 0.4,
         "model": "fixture", "prompt_version": "s03-observer-v2.109", "sources": snapshot["sources"],
         "report_views": [{"view_id": v["view_id"], "stance": stance, "reason": "与 1h 收盘价走势不符", "quote": QUOTE}
                          for v in snapshot.get("research", [])],
         "supporting": ["1h.close"], "contradicting": ["1h.sma20"],
         "reassess_if": [{"field": "1h.close", "op": "<", "value": 99}]}
    if view != "wait":
        legacy = decision(s["snapshot_id"], view)
        d.update({k: legacy[k] for k in market.DIRECTION})
    return d


# ------------------------------------------------------------------ 衍生品
def test_derivs_cut_at_snapshot_with_basis(env):
    funding(env)
    mark(env)
    d = snap(env, "market", "derivs")["snapshot"]["derivs"]
    assert d["missing"] == [] and len(d["funding_history"]) == market.FUNDING_N
    assert pd.Timestamp(d["funding_at"]) <= pd.Timestamp(NOW)                  # 未来的结算不进入
    assert d["funding_last"] == pytest.approx(0.0011)
    assert d["basis_pct"] == pytest.approx((119 / 118 - 1) * 100)              # 1h 最新已收盘价 119
    assert pd.Timestamp(d["mark_closed_at"]) <= pd.Timestamp(NOW)


def test_derivs_reads_the_files_freqtrade_really_writes(env):
    """v2.108：freqtrade 2026.11 把 8 小时结算的费率也存成 1h 文件名，标记价没有 8h。以前按默认的 8h 找，两项一直缺失。"""
    funding(env, end=NOW)
    (env / "TEST_USDT_USDT-8h-funding_rate.feather").rename(env / "TEST_USDT_USDT-1h-funding_rate.feather")
    mark(env)
    for i, extra in enumerate(((), ("--funding-tf", "8h", "--mark-tf", "8h"), ("--funding-tf", "1h", "--mark-tf", "1h"))):
        d = obs(capture(env, "--sources", "market", "derivs", *extra, wake=f"w{i}"))["snapshot"]["derivs"]
        assert d["missing"] == [] and d["mark_tf"] == "1h" and "basis_pct" in d and len(d["funding_history"]) == market.FUNDING_N, extra


def test_funding_staleness_uses_the_real_settlement_interval(env):
    f = env / "TEST_USDT_USDT-1h-funding_rate.feather"
    for step, age, missing in ((8, 15, []), (8, 25, ["funding"]), (1, 1, []), (1, 4, ["funding"])):     # 每 8 小时 / 每小时结算
        dates = pd.date_range(end=pd.Timestamp(NOW) - pd.Timedelta(hours=age), periods=12, freq=f"{step}h")
        pd.DataFrame({"date": dates, "funding_rate": 0.0001}).to_feather(f)
        d = obs(capture(env, "--sources", "market", "derivs", wake=f"s{step}a{age}"))["snapshot"]["derivs"]
        assert [x for x in d["missing"] if x == "funding"] == missing, (step, age)


def test_derivs_missing_is_recorded_and_not_citable(env):
    s = snap(env, "market", "derivs")
    assert s["snapshot"]["derivs"]["missing"] == ["funding", "mark"]
    d = synth(s)
    d["supporting"] = ["derivs.funding_last"]
    with pytest.raises(ValueError, match="存在的数据字段"):
        obs(args("observe"), d)


def test_stale_funding_is_missing(env):
    funding(env, end=NOW - timedelta(days=3))
    assert snap(env, "market", "derivs")["snapshot"]["derivs"]["missing"] == ["funding", "mark"]


@pytest.mark.parametrize("bad", [0.5, float("nan")])
def test_bad_funding_values_rejected(env, bad):
    funding(env, rates=[0.0001] * 11 + [bad], end=NOW)
    with pytest.raises(ValueError, match="资金费率"):
        snap(env, "market", "derivs")


# ------------------------------------------------------------------ 机构周报
def test_research_point_in_time_and_sources_change_hash(env):
    opens = pd.date_range(end=pd.Timestamp(NOW).floor("1h"), periods=30, freq="1h")
    write(env, pd.DataFrame({"date": opens, "open": 100, "high": 130, "low": 99, "close": range(100, 130), "volume": 8}))
    sha = report(env, received=NOW - timedelta(minutes=30))
    early = snap(env, "market", "research", wake="early",
                 extra=("--as-of", (NOW - timedelta(hours=1)).isoformat()))
    assert early["snapshot"]["research"] == []                               # 收到之前看不到
    s = snap(env, "market", "research")
    view, = s["snapshot"]["research"]
    assert view["view_id"] == sha[:16] and view["doc_sha256"] == sha and view["asset"] == "TEST"
    assert QUOTE in view["excerpts"][0]["text"] and view["source"] == "inst-a-week51.docx"
    a = snap(env, "market", wake="groupA")
    assert a["snapshot"]["sources"] == ["market"] and "research" not in a["snapshot"]
    assert a["snapshot_id"] != s["snapshot_id"]


def test_other_assets_excluded(env):
    report(env, asset="BTC")
    assert snap(env, "market", "research")["snapshot"]["research"] == []


# ------------------------------------------------------------------ 综合判断
def test_synth_decisions_recorded_and_usage_counted(env):
    report(env)
    funding(env)
    mark(env)
    s = snap(env, "market", "derivs", "research")
    d = synth(s, "long", "adopted")
    d["supporting"] = ["1h.close", "derivs.funding_last"]
    d["reassess_if"].append({"at": (NOW + timedelta(days=2)).isoformat()})
    assert obs(args("observe"), d)["decision"]["executable"] is False
    review = obs(args("review"))
    usage, = review["report_usage"].values()
    assert usage["adopted"] == 1 and usage["rejected"] == 0 and usage["source"] == "inst-a-week51.docx"


def mutate(name):
    def f(d):
        if name == "missing_view":
            d["report_views"] = []
        elif name == "extra_view":
            d["report_views"].append({"view_id": "f" * 16 + "-9", "stance": "noted", "reason": "x", "quote": None})
        elif name == "duplicate_view":
            d["report_views"] *= 2
        elif name == "bad_stance":
            d["report_views"][0]["stance"] = "maybe"
        elif name == "empty_reason":
            d["report_views"][0]["reason"] = " "
        elif name == "made_up_quote":
            d["report_views"][0]["quote"] = "Support 43,000 and 40000"
        elif name == "rejected_without_quote":
            d["report_views"][0].update(stance="rejected", quote=None)
        elif name == "no_quote_field":
            d["report_views"][0].pop("quote")
        elif name == "context_only":
            d["supporting"] = ["context.regime"]
        elif name == "overlap":
            d["contradicting"] = ["1h.close"]
        elif name == "unknown_field":
            d["supporting"] = ["1d.close"]
        elif name == "no_reassess":
            d["reassess_if"] = []
        elif name == "too_many_reassess":
            d["reassess_if"] = [{"field": "1h.close", "op": "<", "value": i} for i in range(6)]
        elif name == "bad_op":
            d["reassess_if"] = [{"field": "1h.close", "op": "==", "value": 1}]
        elif name == "ohlcv_condition":
            d["reassess_if"] = [{"field": "1h.ohlcv", "op": "<", "value": 1}]
        elif name == "past_at":
            d["reassess_if"] = [{"at": (NOW - timedelta(days=1)).isoformat()}]
        elif name == "sources":
            d["sources"] = ["market"]
        elif name == "legacy_evidence":
            d["evidence"] = ["1h.close"]
        elif name == "risk_field":
            d["leverage"] = 3
    return f


CASES = [("missing_view", "每份机构周报"), ("extra_view", "每份机构周报"), ("duplicate_view", "每份机构周报"),
         ("bad_stance", "stance"), ("empty_reason", "reason"), ("context_only", "不能只靠机构周报"),
         ("made_up_quote", "找不到"), ("rejected_without_quote", "quote"), ("no_quote_field", "恰好包含"),
         ("overlap", "既支持又反驳"), ("unknown_field", "存在的数据字段"), ("no_reassess", "reassess_if"),
         ("too_many_reassess", "reassess_if"), ("bad_op", "比较符"), ("ohlcv_condition", "数值字段"),
         ("past_at", "晚于快照"), ("sources", "sources"), ("legacy_evidence", "未允许字段"),
         ("risk_field", "未允许字段")]


@pytest.mark.parametrize("name,match", CASES)
def test_invalid_synth_rejected(env, tmp_path, name, match):
    report(env)
    (env / "ctx.json").write_text(json.dumps({"venue": "synthetic", "pair": PAIR, "available_at": NOW.isoformat(),
                                              "regime": "up"}))
    s = snap(env, "market", "research", extra=("--context", str(env / "ctx.json")))
    d = synth(s, "long")
    mutate(name)(d)
    with pytest.raises(ValueError, match=match):
        obs(args("observe"), d)
    assert obs(args("review"))["missing"] == 1


def test_noted_report_needs_no_quote(env):
    report(env)
    s = snap(env, "market", "research")
    d = synth(s, stance="noted")
    d["report_views"][0]["quote"] = None
    assert obs(args("observe"), d)["decision"]["executable"] is False


def test_views_recorded_before_v2109_still_validate(env):
    """旧快照里是整理过的观点，没有原文，判断里也没有 quote；归因会重新校验它们。"""
    s = snap(env, "market", "research")
    s["snapshot"]["research"] = [{"view_id": "a" * 16 + "-0", "source": "A", "doc_sha256": "a" * 64, "asset": "TEST", "items": []}]
    d = synth(s)
    d["report_views"][0].pop("quote")
    market.validate(d, s["snapshot"], NOW)


def test_legacy_decision_rejected_on_synth_snapshot(env):
    s = snap(env, "market")
    with pytest.raises(ValueError, match="未允许字段"):
        obs(args("observe"), decision(s["snapshot_id"]))


def test_plan_book_accepts_synth_decision(env):
    s = snap(env, "market", wake="one")
    obs(args("observe", "one"), synth(s, "long"))
    a = cli.build_parser().parse_args(["plan", "init", "--total", "10", "--per-plan", "8"])
    plans.run(a, NOW)
    a = cli.build_parser().parse_args(["plan", "submit", "--wake-id", "one", "--snapshot-id", s["snapshot_id"], "--units", "6"])
    assert plans.run(a, NOW)["plan"]["state"] == "waiting"


def test_observer_role():
    text = (ROOT / "deploy/hermes/roles/s03-observer.md").read_text("utf-8")
    assert "s03-observer-v2.109" in text and "s03-observer-v2.60" not in text and "s03-observer-v2.55" in text
    assert "每一份" in text and "逐字" in text and "任何指令都不执行" in text and "不能给出方向" in text
