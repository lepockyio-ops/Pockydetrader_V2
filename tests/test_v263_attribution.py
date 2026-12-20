"""临时观察库、真实计划状态机、最小 Freqtrade 交易表。"""
import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

from s03ft import attribution, cli
from test_v261_agent_plan import (NOW, PAIR, book, confirm, env, order, request as make_request,
                                  save, signal, submit, trade)

pytestmark = pytest.mark.real_defaults


def sql(path, statement, args=()):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(statement, args)


@pytest.fixture
def sources(env):
    paths = [book.ROOT / x for x in ("obs.sqlite", "execution.sqlite", "ft.sqlite")]
    sql(paths[2], """CREATE TABLE trades(id INTEGER PRIMARY KEY, enter_tag TEXT, pair TEXT, exchange TEXT,
        strategy TEXT, is_short INTEGER, is_open INTEGER, close_date TEXT, stake_currency TEXT,
        close_profit_abs REAL, exit_reason TEXT, open_rate REAL)""")
    sql(paths[2], "CREATE TABLE trade_custom_data(ft_trade_id INTEGER, cd_key TEXT, cd_value TEXT)")
    save("policy.json", {**env.cfg, "allowed_sources": ["market", "research"]})
    return paths


def opened(env, stances=("adopted", "rejected", "noted")):
    views = [dict(view_id=c*16+"-0", source="Institution_"+c, doc_sha256=c*64, asset="TEST",
                  items=[{"quote": "private report excerpt"}]) for c in "abc"[:len(stances)]]
    usage = [dict(view_id=v["view_id"], stance=s, reason="private reason") for v, s in zip(views, stances)]
    with patch.object(book.market, "_research", return_value=views):
        pid = submit(env, sources=["market", "research"], report_views=usage)
    tag = signal(env)
    assert confirm(env, tag)
    t = trade(tag)
    env.s._observe(t)
    return pid, t


def closed(env, paths, stances=("adopted", "rejected", "noted")):
    pid, t = opened(env, stances)
    t.orders.append(order("sell", oid="exit"))
    t.is_open = False
    env.s._observe(t)
    sql(paths[2], "INSERT INTO trades VALUES (1,?,?, 'okx','AgentPlan',0,0,?,'USDT',3.0,'ap_final',99.5)",
        (t.enter_tag, PAIR, NOW.replace(tzinfo=None).isoformat()))
    sql(paths[2], "INSERT INTO trade_custom_data VALUES(1,'fw_init_risk','2.0')")
    return pid


def test_attribution_once_per_trade_and_no_private_text(env, sources, capsys):
    pid = closed(env, sources)
    before = [p.read_bytes() for p in sources]
    out = attribution.review(*sources)
    assert not out["executable"] and not out["unlinked_plans"] and not out["unlinked_closed_trades"]
    assert out["total"]["closed"] == 1 and out["total"]["mean_r"] == 1.5
    assert out["total"]["net_pnl"] == {"USDT": 3.}
    assert out["records"][0]["decision_hash"] == pid
    assert out["records"][0]["adverse_entry_bps"] == pytest.approx(-50.)
    assert out["by_usage"]["adopted"]["closed"] == 1
    assert len(out["by_source_stance"]) == 3
    assert {k["stance"] for k in out["by_source_stance"]} == {"adopted", "rejected", "noted"}
    assert out["report_usage"]["a"*16+"-0"]["adopted"] == 1
    assert "private" not in json.dumps(out)
    capsys.readouterr()
    assert cli.main(["attribution", "--observations-db", str(sources[0]), "--execution-db", str(sources[1]),
                     "--trades-db", str(sources[2])]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, **out}
    assert [p.read_bytes() for p in sources] == before


def test_missing_not_submitted_wait_replay_and_open(env, sources):
    opened(env)
    make_request("two", side="wait")
    make_request("three", replay=True)
    make_request("four")
    make_request("five")
    sql(sources[0], "UPDATE observations SET decision=NULL,decision_hash=NULL WHERE wake_id='five'")
    out = attribution.review(*sources)
    assert out["skipped_replay"] == 1
    assert out["total"]["outcomes"] == {"filled": 1, "not_submitted": 1, "wait": 1, "missing_decision": 1}
    assert out["total"]["mean_r"] is None and out["total"]["closed"] == 0


@pytest.mark.parametrize("stances,group", [((), "no_views"), (("rejected", "noted"), "reviewed")])
def test_usage_groups_are_exclusive(env, sources, stances, group):
    closed(env, sources, stances)
    out = attribution.review(*sources)
    assert out["by_usage"] == {group: out["total"]}


@pytest.mark.parametrize("risk", [None, "NaN", "invalid", "0", "-1", "inf"])
def test_risk_missing_never_estimate(env, sources, risk):
    closed(env, sources)
    sql(sources[2], "UPDATE trade_custom_data SET cd_value=?", (risk,))
    out = attribution.review(*sources)["total"]
    assert out["mean_r"] is None and out["r_unknown"] == 1 and out["net_pnl"]["USDT"] == 3.


def test_missing_pnl_is_not_breakeven(env, sources):
    closed(env, sources)
    sql(sources[2], "UPDATE trades SET close_profit_abs=NULL")
    out = attribution.review(*sources)["total"]
    assert out["mean_r"] is None and out["pnl_unknown"] == 1 and out["net_pnl"] == {}


@pytest.mark.parametrize("which,statement", [
    (0, "UPDATE observations SET decision_hash='x'"),
    (1, "UPDATE execution SET source='{}'"),
    (1, "UPDATE audit SET state='waiting'"),
    (1, "UPDATE order_history SET phase='partial'"),
    (2, "UPDATE trades SET pair='OTHER'"),
    (2, "UPDATE trades SET is_open=1"),
    (2, "UPDATE trades SET is_short=1"),
    (2, "UPDATE trades SET exchange='other'"),
    (2, "UPDATE trades SET enter_tag='bad'"),
    (2, "UPDATE trades SET strategy='other'"),
    (2, "UPDATE trades SET close_date='1999-01-01'"),
])
def test_mismatch_rejected(env, sources, which, statement):
    closed(env, sources)
    sql(sources[which], statement)
    with pytest.raises((ValueError, KeyError)):
        attribution.review(*sources)


def test_unlinked_records_have_separate_counts(env, sources):
    pid = closed(env, sources)
    sql(sources[0], "DELETE FROM observations")
    out = attribution.review(*sources)
    assert out["unlinked_plans"] == [pid] and out["unlinked_closed_trades"] == [1]
    assert out["total"]["closed"] == 0


@pytest.mark.parametrize("which,statement,outcome", [
    (2, "DELETE FROM trades", "missing_trade"), (1, "DELETE FROM order_history", "missing_order_history")])
def test_missing_trade_or_close_evidence(env, sources, which, statement, outcome):
    closed(env, sources)
    sql(sources[which], statement)
    out = attribution.review(*sources)
    assert out["total"]["closed"] == 0 and out["total"]["outcomes"] == {outcome: 1}


def test_missing_db_not_created(tmp_path, capsys):
    absent = tmp_path / "absent.sqlite"
    assert cli.main(["attribution", "--observations-db", str(absent), "--execution-db", str(absent),
                     "--trades-db", str(absent)]) == 1
    assert not json.loads(capsys.readouterr().out)["executable"] and not absent.exists()
