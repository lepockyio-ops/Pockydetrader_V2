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

from s03ft import live, live_eval as ev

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
        with patch.object(ev, "_hash", return_value="different"), self.assertRaisesRegex(ValueError, "评估版本"):
            self.settle(receipt)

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
