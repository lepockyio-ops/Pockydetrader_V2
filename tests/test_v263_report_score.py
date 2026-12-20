"""合成日线、临时研究库，无外部请求。"""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from s03ft import cli, reports as R
from s03ft.report_score import score
from test_v259_reports import good_record

T = datetime(2026, 1, 2, tzinfo=timezone.utc)
DAY = timedelta(days=1)
NOW = T + 40 * DAY
QUOTE = "Central bank easing supports Bitcoin and other risk assets."


def put(idx=1, source="A", bias="bullish", horizon="7-30 days", received=T, recorded=None,
        published=None, quote=QUOTE):
    sha = f"{idx:016x}" + "f" * 48
    rec = good_record(sha)
    rec.update(source=source, published_at=R._stamp(published or received))
    rec["views"][0].update(horizon=horizon)
    rec["views"][0]["biases"].update(market=bias, macro="bearish")
    rec["items"] = [dict(kind="forecast", topic="macro", text=quote, quote=quote, pages=[], asset="BTC")]
    body = R._json(rec)
    with closing(R._connect(R.research_db_path(), R.RESEARCH_SCHEMA)) as db, db:
        db.execute("INSERT INTO extractions VALUES(?,?,?,?,?)",
                   (sha, body, R._sha(body.encode()), R._stamp(received), R._stamp(recorded or received)))
    return sha


def prices(a, coin="BTC", changes=None):
    closes = {i: 100. for i in range(-30, 41)}
    closes.update({-7: 105., 7: 110., 30: 95.})
    closes.update(changes or {})
    frame = pd.DataFrame([(T + (k-1)*DAY, v) for k, v in closes.items() if v is not None], columns=["date", "close"])
    path = a.data_dir / f"{coin}_USDT_USDT-1d-futures.{a.format}"
    if a.format == "csv":
        frame.rename(columns={"date": "time"}).to_csv(path, index=False)
    else:
        frame.to_feather(path)
    return path


@pytest.fixture
def args(tmp_path, monkeypatch):
    monkeypatch.setenv("S03_REPORTS_DB", str(tmp_path / "research.sqlite"))
    a = SimpleNamespace(data_dir=tmp_path, pair="BTC/USDT:USDT", format="csv", time=NOW.isoformat(),
                        venue="okx", benchmark_pair=None)
    prices(a)
    return a


def lookup(result, days=7, axis="market", source="A"):
    group = next(x for x in result["summary"] if x["axis"] == axis and x["days"] == days)
    return group["sources"][source] if source else group["pooled_unique"]


@pytest.mark.parametrize("fmt", ["csv", "feather"])
def test_score_macro_direction_turn_and_benchmark(args, fmt):
    args.format = fmt
    prices(args)
    prices(args, "ETH", {7: 115.})
    args.benchmark_pair = "ETH/USDT:USDT"
    put()
    out = score(args, NOW)
    assert not out["executable"] and QUOTE not in json.dumps(out)
    assert lookup(out)["direction"] == {"n": 1, "hits": 1, "accuracy": 1.}
    assert lookup(out)["contrarian"]["hits"] == 1 and lookup(out)["excess_direction"]["accuracy"] == 0
    assert lookup(out, 30)["direction"]["hits"] == 0
    assert lookup(out, 30, "macro")["direction"]["accuracy"] == 1
    assert lookup(out, 7, "macro")["direction"]["accuracy"] == 0
    assert lookup(out, 30)["always_up"]["hits"] == 0
    assert out == score(args, NOW)


def test_dedup_similar_sources_but_preserve_opposing_or_distinct_evidence(args):
    put()
    put(2, "B", quote=QUOTE.replace("other", "Other") + " Now.")
    put(3, "C", bias="bearish")
    put(4, "D", quote="High open interest and positive funding suggest an unstable rally")
    out = score(args, NOW)
    assert lookup(out, source="B")["direction"]["n"] == 1
    assert lookup(out, source=None)["direction"] == {"n": 3, "hits": 2, "accuracy": 2/3}
    assert lookup(out, source=None)["distinct_dates"] == 1
    representatives = {r["source"]: r["representative"] for r in out["rows"]
                       if r["axis"] == "market" and r["days"] == 7}
    assert representatives["A"] == representatives["B"] != representatives["C"]


def test_late_extraction_does_not_resurrect_replaced_report(args):
    put(received=T, recorded=T+2*DAY)
    put(2, bias="bearish", received=T+DAY)
    prices(args, changes={8: 109., 9: 110.})
    out = score(args, NOW)
    assert lookup(out)["status_counts"] == {"scored": 1, "superseded": 1}
    assert lookup(out)["direction"]["hits"] == 0
    assert all("hit" not in r for r in out["rows"] if r["status"] == "superseded")


def test_separate_views_in_one_document(args):
    put()
    row, = R._rows()
    rec = row["record"]
    v = rec["views"][0]
    rec["views"] = [dict(v, horizon="7 days"), dict(v, horizon="30 days", biases=dict(v["biases"], market="bearish"))]
    body = R._json(rec)
    with closing(sqlite3.connect(R.research_db_path())) as db, db:
        db.execute("UPDATE extractions SET record=?,record_sha256=?", (body, R._sha(body.encode())))
    out = score(args, NOW)
    assert lookup(out, 7)["direction"]["hits"] == lookup(out, 30)["direction"]["hits"] == 1
    assert lookup(out)["reversal_recall"]["hits"] == 1


def test_version_changes_cannot_erase_prior_dates(args):
    put(received=T-timedelta(hours=2))
    put(2, bias="bearish", received=T-timedelta(hours=1))
    put(3, received=T+DAY)
    prices(args, changes={8: 115.})
    out = score(args, NOW)
    assert lookup(out)["status_counts"] == {"superseded": 1, "scored": 2}
    assert lookup(out)["direction"]["accuracy"] == .5


@pytest.mark.parametrize("bias", [None, "neutral", "mixed"])
def test_ambiguous_is_not_a_miss(args, bias):
    put(bias=bias)
    s = lookup(score(args, NOW))
    assert s["direction"]["accuracy"] is None and s["status_counts"] == {"ambiguous": 1}


@pytest.mark.parametrize("horizon,status", [("1-4 weeks", "scored"), ("7天", "scored"), (None, "unknown_horizon"),
                                         ("1 month", "outside_horizon"), ("30-7d", "unknown_horizon"),
                                         ("7d ago or 30d", "unknown_horizon"), ("2 days", "outside_horizon")])
def test_horizon_compatibility(args, horizon, status):
    put(horizon=horizon)
    assert lookup(score(args, NOW))["status_counts"] == {status: 1}


@pytest.mark.parametrize("delay", ["recorded", "published"])
def test_availability_and_first_complete_close(args, delay):
    put(**{delay: T+timedelta(seconds=1)})
    args.time = T.isoformat()
    assert score(args, NOW)["rows"] == []
    assert R.snapshot_views(T, "BTC") == []
    assert R.asof(T+DAY)["views"][0]["status"] == "current"
    args.time = (T+7*DAY).isoformat()
    out = score(args, NOW)
    assert out["rows"][0]["start"] == R._stamp(T+DAY)
    assert lookup(out)["status_counts"] == {"pending": 1}
    assert "asset_return" not in out["rows"][0]


def test_late_report(args):
    put(horizon="7 days", published=T-DAY)
    assert lookup(score(args, NOW))["status_counts"] == {"late_availability": 1}


def test_future_prices_do_not_change_past_results(args):
    put()
    args.time = (T+7*DAY).isoformat()
    first = score(args, NOW)
    prices(args, changes={8: 50000., 30: 10000.})
    assert score(args, NOW) == first
    assert lookup(first, 30)["status_counts"] == {"pending": 1}


@pytest.mark.parametrize("value,status", [(None, "missing_price"), (100., "flat")])
def test_no_fill_forward_or_hit_for_flat(args, value, status):
    put()
    prices(args, changes={7: value})
    assert lookup(score(args, NOW))["status_counts"] == {status: 1}


@pytest.mark.parametrize("bad", ["duplicate", "unsorted", "naive", "wrong_hour", "negative", "infinite"])
def test_bad_prices(args, bad):
    path = prices(args)
    frame = pd.read_csv(path)
    if bad == "duplicate":
        frame.loc[1, "time"] = frame.loc[0, "time"]
    elif bad == "unsorted":
        frame = frame.iloc[::-1]
    elif bad in ("naive", "wrong_hour"):
        frame.loc[1, "time"] = "2025-12-04 00:00:00" if bad == "naive" else "2025-12-04 01:00:00+00:00"
    else:
        frame.loc[1, "close"] = -1. if bad == "negative" else float("inf")
    frame.to_csv(path, index=False)
    with pytest.raises(ValueError):
        score(args, NOW)


def test_cli_read_only_and_tampered_record(args, capsys, monkeypatch):
    put()
    monkeypatch.setattr(R, "_now", lambda: NOW)
    cmd = ["reports", "score", "--pair", args.pair, "--venue", args.venue, "--format", args.format,
           "--data-dir", str(args.data_dir), "--time", args.time]
    before = R.research_db_path().read_bytes()
    assert cli.main(cmd) == 0
    assert json.loads(capsys.readouterr().out)["executable"] is False
    assert R.research_db_path().read_bytes() == before
    with closing(sqlite3.connect(R.research_db_path())) as db, db:
        db.execute("UPDATE extractions SET record='{}'")
    assert cli.main(cmd) == 1
    assert not json.loads(capsys.readouterr().out)["ok"]


@pytest.mark.parametrize("key,value", [("pair", "../BTC"), ("venue", ""), ("benchmark_pair", "BTC/USDT:USDT"),
                                       ("benchmark_pair", "ETH/USD:USD"), ("time", (NOW+DAY).isoformat())])
def test_invalid_inputs(args, key, value):
    setattr(args, key, value)
    with pytest.raises(ValueError):
        score(args, NOW)
