"""仅用临时 SQLite 副本及合成记录，所有阈值均为测试样例。"""
import argparse
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from s03ft import live, live_eval as ev, live_order, market

PAIR = "BTC/USDT:USDT"
START = "2027-01-01T00:00:00Z"
END = "2027-01-02T00:00:00Z"
EXIT = "2027-01-01T06:00:00Z"
BEFORE = datetime(2026, 12, 31, tzinfo=UTC)
AFTER = datetime(2027, 1, 3, tzinfo=UTC)


class Evaluation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.directory = self.root / "registry"
        self.db = self.directory / ev.REGISTRY
        self.shadow = self.root / "shadow.sqlite"
        self.config = dict(id="test", exchange="okx", pairs=[PAIR], start=START, end=END,
                           shadow=str(self.shadow), min_closed=1, min_avg_r=0, max_drawdown_r=2, max_gap_hours=24)
        with closing(sqlite3.connect(self.shadow)) as db, db:
            db.executescript(live.SCHEMA)
            db.execute("INSERT INTO wakes VALUES ('wake',?,'ok','{}')", (START,))

    def sql(self, stmt, params=(), path=None):
        with closing(sqlite3.connect(path or self.shadow)) as db, db:
            db.execute(stmt, params)

    def position(self, key="p", r=2., at=EXIT, side=1, status="closed", events="[]", confidence=.8):
        self.sql("INSERT INTO decisions VALUES (?, 'wake', ?, ?, ?, 1, '[]','{}',?)",
                 (key, START, PAIR, "enter_long" if side == 1 else "enter_short", events))
        filled = status in ("open", "closed")
        self.sql("""INSERT INTO positions VALUES (?,?,?,?,?,'limit',?,NULL,100,?,?,?,90,1,?,?,?,NULL,?,?,1,?)""",
                 (key, key, PAIR, side, status, START, START if filled else None, 100 if filled else None,
                  100 - 10 * side, int(status != "closed"), r, at, START, confidence, events))

    def ft(self, group, risk="2", strategy="MartinLukPullback"):
        file = self.root / (strategy + ".py")
        file.write_text("# fixture", encoding="utf-8")
        path = self.root / (group + ".sqlite")
        self.config[group] = dict(strategy=strategy, file=str(file), sha256=ev._hash(file), db=str(path))
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
            CREATE TABLE trades(id INTEGER, strategy TEXT, exchange TEXT, pair TEXT, is_short INTEGER,
                open_date TEXT, close_date TEXT, is_open INTEGER, close_profit_abs REAL);
            CREATE TABLE trade_custom_data(ft_trade_id INTEGER, cd_key TEXT, cd_value TEXT);
            """)
            db.execute("INSERT INTO trades VALUES (1,?,'okx',?,1,'2027-01-01 00:00:00',?,0,3)", (strategy, PAIR, EXIT))
            db.execute("INSERT INTO trade_custom_data VALUES (1,'fw_init_risk',?)", (risk,))
        return path

    def register(self):
        with patch.object(ev, "_now", return_value=BEFORE):
            return ev.register(self.directory, self.config)["receipt"]

    def settle(self, receipt, action="shadow"):
        with patch.object(ev, "_now", return_value=AFTER):
            return ev.run(self.directory, action, "test", receipt)

    def test_no_create_source_or_registry_on_read(self):
        missing = self.root / "absent"
        with self.assertRaises(ValueError):
            ev.check(str(missing))
        with self.assertRaises(ValueError):
            ev.run(self.directory, "list")
        self.assertFalse(missing.exists() or self.directory.exists())

    def test_sqlite_read_only_no_side_effects(self):
        self.position()
        before = self.shadow.read_bytes()
        with ev._snapshot(str(self.shadow)) as (db, _):
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM wakes")
        with patch.object(live, "connect", side_effect=AssertionError):
            self.assertEqual(ev.check(str(self.shadow))["positions"]["closed"], 1)
            self.settle(self.register())
        self.assertEqual(before, self.shadow.read_bytes())
        self.assertEqual(list(self.root.glob("shadow.sqlite*")), [self.shadow])

    def test_refuse_incomplete_backup_and_wrong_registry(self):
        Path(str(self.shadow) + "-wal").touch()
        with self.assertRaises(ValueError):
            ev.check(str(self.shadow))
        self.directory.mkdir()
        self.db.write_bytes(self.shadow.read_bytes())
        with self.assertRaises(ValueError):
            self.register()
        self.assertEqual(self.db.read_bytes(), self.shadow.read_bytes())

    def test_register_future_window_exact_fields(self):
        for key, value in [("start", BEFORE.isoformat()), ("end", START), ("start", "2027-01-01"),
                           ("pairs", [PAIR, PAIR]), ("min_closed", True), ("max_drawdown_r", -1),
                           ("min_avg_r", float("inf")), ("unexpected", 1)]:
            with self.subTest(key=key), patch.object(ev, "_now", return_value=BEFORE), self.assertRaises(ValueError):
                ev.register(self.directory, {**self.config, key: value})
        self.assertEqual(ev.run(self.directory, "list")["experiments"], [])

    def test_frozen_no_reuse_no_early_read(self):
        receipt = self.register()
        with patch.object(ev, "_now", return_value=BEFORE):
            with self.assertRaises(ValueError):
                ev.register(self.directory, {**self.config, "min_closed": 42})
            with self.assertRaises(ValueError):
                ev.register(self.directory, {**self.config, "id": "copy"})
            with self.assertRaises(ValueError):
                ev.run(self.directory, "shadow", "test", receipt)
        with self.assertRaises(ValueError):
            self.settle("wrong")
        with self.assertRaises(sqlite3.IntegrityError):
            self.sql("DELETE FROM journal", path=self.db)
        with self.assertRaises(sqlite3.IntegrityError):
            self.sql("UPDATE journal SET event='{}'", path=self.db)
        self.assertEqual(self.settle(receipt, "abort")["state"], "abort")
        with self.assertRaises(ValueError):
            self.settle(receipt)

    def test_corrupt_chain(self):
        receipt = self.register()
        self.sql("INSERT INTO journal VALUES(2,'{}','bogus')", path=self.db)
        with self.assertRaisesRegex(ValueError, "登记链"):
            self.settle(receipt, "verify")

    def test_future_closes_expiry_cancel_and_open(self):
        self.position("end", r=99, at=END)
        self.position("open", r=-4, at=None, status="open")
        self.position("pending", at=None, status="pending")
        self.position("cancel", status="cancelled")
        self.position("expired", status="expired")
        self.position("closed", r=-1)
        result = self.settle(self.register())["groups"]["shadow"]
        self.assertEqual(result["positions"], dict(open=2, closed=1, expired=1, cancelled=1, pending=1))
        self.assertEqual(result["closed"]["avg_r"], -1)
        self.assertEqual(result["criteria"], "未达到登记指标")
        self.assertEqual(result["fill_rate"]["limit"], .5)

    def test_grouping_fees_and_rejection(self):
        self.position(events='[{"event":"news"},{"event":"news"},{"event":"funding"}]')
        self.position("short", -.5, "2027-01-01T08:00:00Z", -1, confidence=.6)
        self.sql("INSERT INTO decisions VALUES ('deny','wake',?,?,'enter_long',0,'[\"blocked\"]','{}','[]')", (START, PAIR))
        self.sql("INSERT INTO decisions VALUES ('no','wake',?,?,'no_trade',1,'[]','{}','[]')", (START, PAIR))
        self.sql("INSERT INTO wakes VALUES ('late',?,'trader_failed','{}')", (END,))
        self.sql("INSERT INTO fired VALUES (?,'news',?)", (PAIR, START))
        receipt = self.register()
        result = self.settle(receipt)["groups"]["shadow"]
        self.assertEqual(result["criteria"], "达到登记指标")
        self.assertEqual(result["closed"]["avg_r"], .75)
        self.assertEqual(result["closed"]["max_drawdown_r"], .5)
        self.assertEqual(result["closed"]["profit_factor"], 4)
        self.assertEqual(result["by"]["side"]["short"]["avg_r"], -.5)
        self.assertEqual(result["by"]["confidence"]["0.6–0.8"]["n"], 1)
        self.assertEqual(result["by"]["event"]["news"]["n"], 1)
        self.assertEqual(result["rejected_rate"], .25)
        self.assertEqual(result["no_trade_rate"], .25)
        self.assertEqual(result["wake_ok_rate"], 1)
        self.assertEqual(result["fired"], {"news": 1})
        self.assertEqual(self.settle(receipt, "report")["final"]["data"]["groups"]["shadow"], result)
        with self.assertRaises(ValueError):
            self.settle(receipt)

    def test_no_evidence_and_gap(self):
        self.config["max_gap_hours"] = 4
        group = self.settle(self.register())["groups"]["shadow"]
        self.assertEqual(group["criteria"], "证据不足")
        self.assertEqual(len(group["issues"]), 2)
        self.assertIsNone(group["closed"]["avg_r"])
        self.assertIsNone(group["rejected_rate"])

    def test_interrupted_wake_coverage(self):
        self.position()
        self.config["max_gap_hours"] = 12
        self.sql("INSERT INTO wakes VALUES ('failed','2027-01-01T12:00:00Z','trader_failed','{}')")
        group = self.settle(self.register())["groups"]["shadow"]
        self.assertEqual(group["criteria"], "证据不足")
        self.assertEqual(group["wake_ok_rate"], .5)

    def test_duplicate_or_missing_link(self):
        self.position()
        self.position("p2")
        self.sql("UPDATE positions SET decision_id='p'")
        with self.assertRaises(ValueError):
            self.settle(self.register())

    def test_simultaneous_closes_and_streak(self):
        rows = [dict(id=i, closed=i//2, r=r) for i, r in enumerate([-1, 1, -2, -1, 0])]
        result = ev._stats(reversed(rows))
        self.assertEqual(result["max_drawdown_r"], 3)
        self.assertEqual(result["longest_loss_streak"], 2)
        self.assertEqual(result["win_rate"], .2)
        self.assertIsNone(ev._stats([rows[1]])["profit_factor"])

    def test_three_cohorts_no_false_pairing(self):
        self.position()
        rule = self.ft("rule")
        agent = self.ft("agent", "3", "AgentLive")
        before = [p.read_bytes() for p in (rule, agent)]
        receipt = self.register()
        with self.assertRaises(ValueError):
            self.settle(receipt)
        result = self.settle(receipt, "compare")
        self.assertEqual(result["groups"]["rule"]["closed"]["avg_r"], 1.5)
        self.assertEqual(result["groups"]["agent"]["criteria"], "证据不足")
        self.assertEqual(result["descriptive_deltas"]["agent-shadow"]["avg_r"], -1)
        self.assertEqual(before, [p.read_bytes() for p in (rule, agent)])

    def test_bad_initial_risk_and_right_boundary(self):
        path = self.ft("rule", "NaN")
        self.sql("INSERT INTO trades SELECT 2,strategy,exchange,pair,0,open_date,?,0,20 FROM trades", (END,), path)
        group = self.settle(self.register(), "compare")["groups"]["rule"]
        self.assertEqual(group["missing_r_ids"], [1])
        self.assertEqual(group["unclosed"], 1)
        self.assertIsNone(group["closed"]["avg_r"])

    def test_strategy_hash_and_venue(self):
        path = self.ft("rule")
        receipt = self.register()
        self.sql("UPDATE trades SET exchange='binance'", path=path)
        with self.assertRaisesRegex(ValueError, "交易所"):
            self.settle(receipt, "compare")
        Path(self.config["rule"]["file"]).write_text("# changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "登记版本"):
            self.settle(receipt, "compare")

    def test_cli(self):
        parser = argparse.ArgumentParser()
        ev.add_parser(parser.add_subparsers(), lambda result, _: result)
        def command(*args):
            a = parser.parse_args(["live-eval", *args, "--json"])
            return a.fn(a)
        config = self.root / "config.json"
        config.write_text(json.dumps(self.config), encoding="utf-8")
        with patch.object(ev, "_now", return_value=BEFORE):
            res = command("register", "--directory", str(self.directory), "--config", str(config))
        self.assertTrue(res["ok"])
        with patch.object(ev, "_now", return_value=AFTER):
            self.assertTrue(command("verify", "--directory", str(self.directory), "--id", "test", "--receipt", res["receipt"])["ok"])
        self.assertFalse(command("check", "--snapshot", "missing")["ok"])

    def test_interval_resamples_whole_days(self):
        rows = [{"closed": ev._time(START), "r": 3}, {"closed": ev._time(EXIT), "r": -1}]
        self.assertIsNone(ev._day_interval(rows))
        rows.append({"closed": ev._time(END), "r": -2})
        self.assertEqual(ev._day_interval(rows), [-2, 1])
        self.assertEqual(ev._day_interval(reversed(rows)), [-2, 1])

    def test_evaluator_must_match(self):
        receipt = self.register()
        with patch.object(ev, "_engine_digest", return_value="different"), self.assertRaisesRegex(ValueError, "评估版本"):
            self.settle(receipt)

    def legacy(self, version, digest):
        c = ev._config(self.config, BEFORE)
        del c["fingerprint_scope"]
        c.update(protocol=version, evaluator_sha256=digest)
        if version == "v2.82/1":
            c["metrics"] = {k: v for k, v in c["metrics"].items()
                            if k not in ("matching", "paired", "execution", "latency", "evidence")}
        with ev._registry(self.directory, write=True, create=True) as (db, _, head):
            return ev._append(db, head, "test", "register", c, BEFORE)

    def test_legacy_v1_preserves_unpaired_report_and_receipt(self):
        self.position()
        self.ft("rule")
        self.ft("agent", "3", "AgentLive")
        receipt = self.legacy("v2.82/1", "65b31450032f3cadcd8a4fd02e5b87e29286979d9b29416c0d1974d97574c985")
        before = self.settle(receipt, "verify")
        self.assertTrue(before["evaluator_compatible"])
        self.assertFalse(ev._compatible(dict(before["registration"]["data"], execution="added")))
        result = self.settle(receipt, "compare")
        self.assertNotIn("execution", result)
        self.assertIn("缺少 orders 契约核验，仅描述交易库样本", result["groups"]["agent"]["issues"])
        self.assertEqual(self.settle(receipt, "report")["registration"], before["registration"])

    def test_legacy_v2_execution_and_duplicate(self):
        self.setup_book()
        self.execution(first=True)
        receipt = self.legacy(ev.PROTOCOL, "bcb43103a00f5bf74c9fd02f58fabe1a6e9a4410f27d3b1ff8aa171c16e51c23")
        with patch.object(ev, "_now", return_value=BEFORE), self.assertRaisesRegex(ValueError, "重复登记"):
            ev.register(self.directory, dict(self.config, id="copy"))
        with patch.object(ev, "_engine_digest", return_value="changed"), self.assertRaisesRegex(ValueError, "评估版本"):
            self.settle(receipt, "compare")
        self.assertEqual(self.settle(receipt, "compare")["execution"]["summary"]["delta_r"]["n"], 1)

    def test_known_file_hashes_are_protocol_specific(self):
        c = ev._config(self.config, BEFORE)
        self.assertEqual(c["fingerprint_scope"], "evaluation-core/1")
        self.assertEqual(c["evaluator_sha256"], ev._LEGACY_CORE)
        for change in (dict(fingerprint_scope=None), dict(protocol="unknown"), dict(metrics={}),
                       dict(fingerprint_scope="unknown")):
            self.assertFalse(ev._compatible(dict(c, **change)))
        del c["fingerprint_scope"]
        self.assertFalse(ev._compatible(c))
        for digest in ev._LEGACY[ev.PROTOCOL]:
            self.assertTrue(ev._compatible(dict(c, evaluator_sha256=digest)))
        for digest in ev._LEGACY["v2.82/1"]:
            self.assertFalse(ev._compatible(dict(c, evaluator_sha256=digest)))

    def test_unknown_file_cannot_settle_or_mutate_journal(self):
        receipt = self.legacy(ev.PROTOCOL, "0" * 64)
        original = self.db.read_bytes()
        self.assertFalse(self.settle(receipt, "verify")["evaluator_compatible"])
        with self.assertRaisesRegex(ValueError, "评估版本"):
            self.settle(receipt)
        self.assertEqual(self.db.read_bytes(), original)
        self.assertEqual(self.settle(receipt, "abort")["state"], "abort")

    def test_auxiliary_changes_do_not_change_new_receipts(self):
        receipt = self.register()
        with patch.object(ev, "_cases", side_effect=AssertionError), patch.object(ev, "add_parser", None):
            self.assertTrue(self.settle(receipt, "verify")["evaluator_compatible"])
        with patch.object(live, "ORDER_TYPES", ("changed",)):
            self.assertFalse(self.settle(receipt, "verify")["evaluator_compatible"])
        self.settle(receipt)
        with patch.object(ev, "_engine_digest", side_effect=AssertionError):
            self.assertEqual(self.settle(receipt, "verify")["final"]["kind"], "result")

    def test_window_start_offset_and_future_entry(self):
        self.position("late", r=99)
        self.sql("UPDATE positions SET entry_at=?,closed_at=? WHERE id='late'", (END, END))
        self.config["start"] = "2027-01-01T09:00:00+09:00"
        group = self.settle(self.register())["groups"]["shadow"]
        self.assertEqual(group["positions"]["pending"], 1)
        self.assertIsNone(group["closed"]["avg_r"])

    def test_report_uses_frozen_result(self):
        self.position()
        receipt = self.register()
        self.settle(receipt)
        self.sql("UPDATE positions SET realized_r=999")
        report = self.settle(receipt, "report")
        self.assertEqual(report["final"]["data"]["groups"]["shadow"]["closed"]["avg_r"], 2)

    def test_duplicate_risk_is_missing(self):
        path = self.ft("rule")
        self.sql("INSERT INTO trade_custom_data VALUES (1,'fw_init_risk','2')", path=path)
        group = self.settle(self.register(), "compare")["groups"]["rule"]
        self.assertEqual(group["missing_r_ids"], [1])

    def test_duplicate_trade_rejected(self):
        path = self.ft("rule")
        self.sql("INSERT INTO trades SELECT * FROM trades", path=path)
        with self.assertRaisesRegex(ValueError, "重复"):
            self.settle(self.register(), "compare")

    def test_cli_registration_in_main_parser(self):
        from s03ft import cli
        with patch.object(cli, "emit", side_effect=lambda result, _: int(not result["ok"])):
            self.assertEqual(cli.main(["live-eval", "check", "--snapshot", str(self.shadow)]), 0)
            self.assertEqual(cli.main(["live-eval", "check", "--snapshot", str(self.root / "absent")]), 1)

    def test_failed_wake_cannot_support_entry(self):
        self.position()
        self.sql("UPDATE wakes SET status='trader_invalid'")
        with self.assertRaisesRegex(ValueError, "异常唤醒"):
            self.settle(self.register())

    def test_clock_rollback(self):
        receipt = self.register()
        with patch.object(ev, "_now", return_value=BEFORE.replace(year=2025)), self.assertRaisesRegex(ValueError, "本机时间"):
            ev.run(self.directory, "abort", "test", receipt)

    def setup_book(self, version=2):
        self.ft("rule")
        self.agent = self.ft("agent", "3", "AgentLive")
        self.sql("ALTER TABLE trades ADD COLUMN enter_tag TEXT", path=self.agent)
        self.sql("ALTER TABLE trades ADD COLUMN open_rate REAL", path=self.agent)
        self.book = self.root / "execution.sqlite"
        self.config["execution"] = str(self.book)
        with closing(sqlite3.connect(self.book)) as db:
            db.executescript(live_order.SCHEMA)
            if version == 2:
                db.executescript(live_order.MANAGE_SCHEMA)
            db.execute(f"PRAGMA user_version={version}")

    def execution(self, oid="abcdef123456", side=-1, kind="limit", state="closed", qty=1., exit_qty=None,
                  history_at=EXIT, first=False, bad_hash=False, protect=True):
        self.position(oid, side=side)
        d = dict(action="enter_short" if side == -1 else "enter_long", pair=PAIR, reason="fixture",
                 evidence=["bar"], confidence=.8, stop=100 - side * 10, risk_scale=1, order_type=kind,
                 invalidation="stop", expected_hold_days=1)
        if kind == "limit":
            d["limit_price"] = 100
        else:
            self.sql("UPDATE positions SET order_type='ioc',limit_price=NULL WHERE id=?", (oid,))
        self.sql("UPDATE decisions SET payload=? WHERE id=?", (json.dumps(d), oid))
        with closing(sqlite3.connect(self.shadow)) as con:
            con.row_factory = sqlite3.Row
            entry = live.accepted_entry(con, oid, "wake")
        src = {"entry": entry, "entry_hash": "bad" if bad_hash else market._hash(entry), "order": live_order._order(entry)}
        self.sql("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?)",
                 (oid, "wake", PAIR, json.dumps(src), "fixture", START, END, state, START if state == "claimed" else history_at), self.book)
        self.sql("INSERT INTO audit(id,at,state) VALUES (?,?,'waiting')", (oid, START), self.book)
        if state != "expired":
            self.sql("INSERT INTO audit(id,at,state) VALUES (?,?,'claimed')", (oid, START), self.book)
        if state != "claimed":
            self.sql("INSERT INTO audit(id,at,state) VALUES (?,?,?)", (oid, history_at, state), self.book)
        if state == "expired":
            return
        tag = "plan|u=al-" + oid
        self.sql("INSERT INTO entry_request VALUES (?,?,1,100)", (oid, tag), self.book)
        self.sql("UPDATE trades SET enter_tag=?,open_rate=99,is_short=?", (tag, int(side == -1)), self.agent)
        if state == "claimed":
            return
        buy, sell = ("buy", "sell") if side == 1 else ("sell", "buy")
        detail = dict(trade=1, entry="in", tag=tag, exchange="okx")
        orders = {"in": [buy, "closed" if qty == 1 else "canceled", qty, 1.]}

        def event(phase, at):
            self.sql("INSERT INTO order_history(id,at,phase,detail) VALUES (?,?,?,?)",
                     (oid, at, phase, json.dumps(dict(detail, orders=orders, phase=phase))), self.book)
        if first:
            if protect:
                orders["sl"] = ["stoploss", "open", 0, qty]
            event("protected" if protect else "stop_missing", "2027-01-01T00:01:00Z")
            if protect:
                orders["sl"][1] = "canceled"
        if state == "closed":
            orders["out"] = [sell, "closed", qty if exit_qty is None else exit_qty, qty]
        event(state, history_at)

    def manage(self, outcome_at=EXIT):
        did, oid = "111111111111", "abcdef123456"
        d = dict(pair=PAIR, position_id=oid, action="reduce", fraction=.25, reason="fixture",
                 evidence=["bar"], confidence=.8)
        self.sql("INSERT INTO decisions VALUES (?, 'wake', ?, ?, 'reduce', 1, '[]',?,'[]')",
                 (did, START, PAIR, json.dumps(d)))
        self.sql("INSERT INTO manage_request VALUES (1,?,?,'reduce','wake',?,NULL,.25)", (oid, START, did), self.book)
        self.sql("INSERT INTO manage_outcome VALUES (1,?,'reduce_signalled')", (outcome_at,), self.book)

    def compare(self):
        return self.settle(self.register(), "compare")

    def test_execution_requires_both_sources_and_separate_paths(self):
        self.config["execution"] = str(self.shadow)
        with self.assertRaisesRegex(ValueError, "临场交易库"):
            self.register()
        self.setup_book()
        self.config["execution"] = str(self.agent)
        with self.assertRaisesRegex(ValueError, "单独"):
            self.register()

    def test_paired_short_with_management_is_read_only(self):
        self.setup_book()
        self.execution(first=True)
        self.manage()
        sources = (self.shadow, self.agent, self.book, Path(self.config["rule"]["db"]))
        before = [p.read_bytes() for p in sources]
        with patch.object(live_order, "_write", side_effect=AssertionError), patch.object(live, "connect", side_effect=AssertionError):
            result = self.compare()
        self.assertEqual(before, [p.read_bytes() for p in sources])
        self.assertEqual(result["groups"]["agent"]["criteria"], "达到登记指标")
        evidence = result["execution"]
        self.assertEqual(evidence["issues"], [])
        row, = evidence["orders"]
        self.assertEqual(row["delta_r"], -1)
        self.assertEqual(row["first_fill_evidence_s"], 60)
        self.assertAlmostEqual(row["adverse_entry_bps"], 100)
        self.assertTrue(row["protected"])
        self.assertEqual(row["management"][0]["outcome"], "reduce_signalled")
        self.assertEqual(evidence["summary"]["delta_r"], {"n": 1, "mean": -1})
        self.assertNotIn("fixture", json.dumps(result))

    def test_long_ioc_partial_fill_v1(self):
        self.setup_book(version=1)
        self.execution(side=1, kind="ioc", qty=.5)
        result = self.compare()["execution"]
        self.assertAlmostEqual(result["orders"][0]["adverse_entry_bps"], -100)
        self.assertIsNone(result["orders"][0]["management"])
        self.assertEqual(result["by_type"]["ioc"]["partial"], 1)
        self.assertEqual(result["by_type"]["ioc"]["fill_rate"], 1)
        self.assertIsNone(result["by_type"]["limit"]["fill_rate"])

    def test_mismatched_tag(self):
        self.setup_book()
        self.execution()
        self.sql("UPDATE trades SET enter_tag='unrelated'", path=self.agent)
        with self.assertRaisesRegex(ValueError, "交易与临场"):
            self.compare()

    def test_bad_source_hash(self):
        self.setup_book()
        self.execution(bad_hash=True)
        with self.assertRaisesRegex(ValueError, "执行记录损坏"):
            self.compare()

    def test_mismatched_audit(self):
        self.setup_book()
        self.execution()
        self.sql("UPDATE orders SET state='waiting'", path=self.book)
        with self.assertRaisesRegex(ValueError, "审计"):
            self.compare()

    def test_missing_evidence_does_not_become_a_loss(self):
        self.setup_book()
        self.execution(state="claimed")
        result = self.compare()
        info = result["execution"]
        self.assertEqual(info["unmatched_closed"], [1])
        self.assertIsNone(info["by_type"]["limit"]["fill_rate"])
        self.assertIsNone(info["summary"]["delta_r"]["mean"])
        self.assertEqual(result["groups"]["agent"]["criteria"], "证据不足")

    def test_missing_trade(self):
        self.setup_book()
        self.execution()
        self.sql("DELETE FROM trades", path=self.agent)
        self.assertEqual(self.compare()["execution"]["orders"][0]["issue"], "missing_trade")

    def test_no_guess_by_pair_or_time(self):
        self.setup_book()
        self.position()
        info = self.compare()["execution"]
        self.assertEqual(info["shadow_only"], ["p"])
        self.assertEqual(info["unmatched_closed"], [1])
        self.assertEqual(info["orders"], [])

    def test_rebinding_trade_rejected(self):
        self.setup_book()
        self.execution()
        self.execution(oid="aaaaaaaaaaaa")
        with self.assertRaisesRegex(ValueError, "重复归因"):
            self.compare()

    def test_cutoff_filters_management_result(self):
        self.setup_book()
        self.execution(first=True)
        self.manage(outcome_at=END)
        row = self.compare()["execution"]["orders"][0]
        self.assertEqual(row["management"][0]["outcome"], "pending")

    def test_no_future_execution_leak(self):
        self.setup_book()
        self.execution(history_at=END)
        self.sql("UPDATE trades SET close_date=?", (END,), self.agent)
        info = self.compare()["execution"]
        self.assertEqual(info["orders"][0]["state"], "claimed")
        self.assertNotIn("delta_r", info["orders"][0])
        self.assertIsNone(info["orders"][0]["phase"])

    def test_stop_missing_flag_survives_close(self):
        self.setup_book()
        self.execution(first=True, protect=False)
        result = self.compare()
        self.assertTrue(result["execution"]["orders"][0]["stop_missing"])
        self.assertEqual(result["groups"]["agent"]["criteria"], "证据不足")

    def test_missing_r_never_part_of_paired_mean(self):
        self.setup_book()
        self.execution()
        self.sql("DELETE FROM trade_custom_data", path=self.agent)
        result = self.compare()
        self.assertEqual(result["execution"]["summary"]["delta_r"]["n"], 0)
        self.assertEqual(result["groups"]["agent"]["criteria"], "证据不足")

    def test_order_quantity_mismatch(self):
        self.setup_book()
        self.execution(exit_qty=.4)
        with self.assertRaisesRegex(ValueError, "未核平"):
            self.compare()

    def test_expired_and_zero_fill(self):
        self.setup_book()
        self.execution(state="expired")
        self.execution(oid="aaaaaaaaaaaa", state="cancelled", qty=0)
        self.sql("DELETE FROM trades", path=self.agent)
        result = self.compare()["execution"]
        self.assertEqual(result["by_type"]["limit"]["fill_rate"], 0)
        self.assertEqual(result["by_type"]["limit"]["expired"], 1)
        self.assertEqual(result["by_type"]["limit"]["cancelled"], 1)
        self.assertEqual(result["summary"]["delta_r"]["n"], 0)

    def test_execution_rates_and_managed_outcome(self):
        self.setup_book()
        self.execution(first=True, qty=.5)
        self.manage()
        result = self.compare()["execution"]
        rates = result["by_type"]["limit"]
        self.assertEqual(rates["protected_rate"], 1)
        self.assertEqual(rates["partial_rate"], 1)
        self.assertEqual(rates["expired_rate"], 0)
        self.assertEqual(result["summary"]["management"], [{"kind": "reduce", "outcome": "reduce_signalled", "n": 1}])

    def test_management_link_mismatch(self):
        self.setup_book()
        self.execution(first=True)
        self.manage()
        self.sql("UPDATE decisions SET payload=replace(payload, '0.25','0.5') WHERE action='reduce'")
        with self.assertRaisesRegex(ValueError, "管理请求"):
            self.compare()

    def test_execution_source_pin_and_retry(self):
        self.setup_book()
        self.execution()
        receipt = self.register()
        self.config["execution"] = str(self.root / "other.sqlite")
        self.sql("PRAGMA user_version=7", path=self.book)
        with self.assertRaisesRegex(ValueError, "执行库版本"):
            self.settle(receipt, "compare")
        self.sql("PRAGMA user_version=2", path=self.book)
        self.assertEqual(self.settle(receipt, "compare")["execution"]["version"], 2)

    def test_source_decision_change_detected(self):
        self.setup_book()
        self.execution()
        self.sql("UPDATE decisions SET payload=replace(payload,'fixture','changed')")
        with self.assertRaisesRegex(ValueError, "原始开仓"):
            self.compare()

    def test_execution_sidecar_not_opened(self):
        self.setup_book()
        self.execution()
        Path(str(self.book) + "-shm").touch()
        with self.assertRaisesRegex(ValueError, "离线备份"):
            self.compare()

    def test_trade_timeline_contradiction(self):
        self.setup_book()
        self.execution(first=True)
        self.sql("UPDATE trades SET open_date='2027-01-01 01:00:00'", path=self.agent)
        with self.assertRaisesRegex(ValueError, "交易与临场"):
            self.compare()

    def test_paper_and_live_not_both_closed(self):
        self.setup_book()
        self.execution(first=True)
        self.sql("UPDATE positions SET closed_at=?", (END,))
        evidence = self.compare()["execution"]
        self.assertEqual(evidence["orders"][0]["shadow_state"], "open")
        self.assertEqual(evidence["summary"]["delta_r"]["n"], 0)
        self.assertEqual(evidence["summary"]["adverse_entry_bps"]["n"], 1)
