"""仅使用临时目录、合成记录和离线副本；所有结果都是测试样例。"""
import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from s03ft import cli, live_eval as ev, live_order, testnet

if __package__:
    from . import test_v282_live_eval as fixtures
else:
    import test_v282_live_eval as fixtures


class Validation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bundle = self.root / "okx"
        self.bundle.mkdir()
        clock = patch.object(ev, "_now", return_value=datetime(2027, 1, 5, tzinfo=UTC))
        clock.start()
        self.addCleanup(clock.stop)
        self.manifest = {"format": "live-validation/1", "exchange": "okx", "revision": "a" * 40,
                         "checks": {}, "study": None}

    def write(self):
        (self.bundle / "evidence.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def record(self, name, **changes):
        record = {"case": name, "exchange": "okx", "revision": "a" * 40,
                  "at": "2027-01-04T00:00:00Z" if name == "continuity" else "2026-12-30T00:00:00Z",
                  "observed": ev._cases("okx")[name]}
        record.update(changes)
        path = self.bundle / (name + ".txt")
        path.write_text(json.dumps(record) + "\nsynthetic redacted output " + name, encoding="utf-8")
        self.manifest["checks"][name] = ev._hash(path)
        self.write()

    def all_cases(self):
        for name in ev._cases("okx"):
            self.record(name)

    def study(self, minimum=0, protect=True, follow=None):
        # 复用 v2.82 样例，经正式登记和结算入口生成实际哈希链，不伪造最终结果。
        source = fixtures.Evaluation()
        source.setUp()
        self.addCleanup(source.doCleanups)
        source.setup_book()
        source.execution(first=True, protect=protect)
        if follow:
            with closing(sqlite3.connect(source.book)) as book:
                book.executescript(live_order.FOLLOW_SCHEMA)
            source.sql("UPDATE positions SET closed_at='2027-01-01T03:00:00Z'")
            source.sql("INSERT INTO shadow_follow VALUES ('abcdef123456','2027-01-01T04:00:00Z','closed','stop')",
                       path=source.book)
            if follow != "missing":
                source.sql("INSERT INTO follow_outcome VALUES ('abcdef123456','2027-01-01T05:00:00Z','exit_signalled')",
                           path=source.book)
            source.sql("ALTER TABLE trades ADD COLUMN exit_reason TEXT", path=source.agent)
            source.sql("UPDATE trades SET exit_reason=?", ("stop_loss" if follow == "other" else "al_shadow_exit",),
                       source.agent)
        source.config["min_avg_r"] = minimum
        result = source.compare()
        self.manifest["study"] = {"id": "test", "receipt": result["receipt"], "head": result["head"]}
        for path in (source.shadow, source.agent, source.book, Path(source.config["rule"]["db"]), source.db):
            shutil.copyfile(path, self.bundle / path.name)
        self.write()
        return source

    def check(self):
        return ev.validate("okx", self.bundle)

    def test_contract(self):
        self.assertEqual(set(testnet.EXCHANGES), set(ev.VENUES) - {"bitget"})
        self.assertEqual({k for layer in ev.LAYERS.values() for k in layer}, set(ev._cases("okx")) | {"evaluation"})
        self.assertEqual(len(set(v for v in ev.VENUES.values() if v)), 3)

    def test_empty_report_lists_all_venues(self):
        report = ev.validation_report(self.root)
        self.assertEqual(report["total"], 4)
        self.assertEqual(report["passed"], [])
        self.assertEqual(report["venues"]["binance"]["status"], "未执行")
        self.assertEqual(report["venues"]["okx"]["status"], "证据不足")
        self.assertEqual(report["venues"]["bitget"]["status"], "未接入、未验收")
        self.assertFalse(report["live_authorized"])

    def test_bitget_never_opens_files(self):
        with patch.object(ev, "_evidence_path", side_effect=AssertionError):
            result = ev.validate("bitget", self.bundle)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "未接入、未验收")

    def test_missing_case_is_not_pass(self):
        self.record("revision")
        report = self.check()
        self.assertEqual(report["layers"]["code"], ev.PASS)
        self.assertEqual(report["first_incomplete_layer"], "offline")
        self.assertEqual(report["status"], ev.INCOMPLETE)

    def test_no_study_and_no_rollback(self):
        self.all_cases()
        self.manifest["checks"].pop("rollback")
        self.write()
        result = self.check()
        self.assertFalse(result["ok"])
        self.assertEqual(result["checks"]["rollback"]["status"], ev.ABSENT)
        self.assertEqual(result["checks"]["evaluation"]["status"], ev.ABSENT)

    def test_wrong_exchange_or_commit(self):
        self.record("limit", exchange="binance")
        self.record("ioc", revision="b" * 40)
        self.record("no_stop", case="manage")
        for name in ("limit", "ioc", "no_stop"):
            self.assertEqual(self.check()["checks"][name]["status"], ev.INCOMPLETE)
        self.assertFalse(ev.validate("binance", self.bundle)["ok"])

    def test_production_and_simulation_cannot_pass(self):
        for key, value in (("venue", "binance_demo"), ("testnet_only", False), ("production_routes", 1), ("dry_run", True)):
            with self.subTest(key=key):
                self.record("environment", observed={**ev._cases("okx")["environment"], key: value})
                result = self.check()
                self.assertEqual(result["status"], ev.FAIL)
                self.assertEqual(result["checks"]["environment"]["mismatches"], [key])

    def test_reject_loose_boolean_or_numeric_types(self):
        self.record("no_stop", observed={"orders_created": False, "rejected": 1})
        self.assertEqual(self.check()["checks"]["no_stop"]["status"], ev.FAIL)

    def test_missing_or_extra_facts_are_insufficient(self):
        self.record("partial", observed={"partial_observed": True})
        self.record("protection", observed={"unexpected": "private-value"})
        result = self.check()
        self.assertEqual(result["checks"]["partial"]["status"], ev.INCOMPLETE)
        self.assertNotIn("private-value", json.dumps(result))

    def test_na_cannot_skip_requirement(self):
        self.all_cases()
        self.record("risk", observed=None)
        self.assertEqual(self.check()["checks"]["risk"]["status"], ev.NA)
        self.assertEqual(self.check()["layers"]["functional"], ev.INCOMPLETE)

    def test_raw_output_required(self):
        self.record("reconcile")
        path = self.bundle / "reconcile.txt"
        path.write_text(path.read_text().splitlines()[0] + "\n ", encoding="utf-8")
        self.manifest["checks"]["reconcile"] = ev._hash(path)
        self.write()
        self.assertEqual(self.check()["checks"]["reconcile"]["status"], ev.INCOMPLETE)

    def test_wrong_hash_or_time(self):
        self.record("isolation")
        self.record("recovery", at="2028-01-01T00:00:00Z")
        self.record("follow", at="2027-01-01")
        (self.bundle / "isolation.txt").write_text("changed", encoding="utf-8")
        result = self.check()
        for key in ("isolation", "recovery", "follow"):
            self.assertEqual(result["checks"][key]["status"], ev.INCOMPLETE)

    def test_duplicate_or_arbitrary_manifest_keys_rejected(self):
        self.write()
        path = self.bundle / "evidence.json"
        original = path.read_text()
        path.write_text('{"exchange":"okx",' + original[1:])
        self.assertEqual(self.check()["status"], ev.INCOMPLETE)
        self.manifest["checks"]["../other"] = "x"
        self.write()
        self.assertEqual(self.check()["status"], ev.INCOMPLETE)

    def test_no_external_links(self):
        self.record("manage")
        path = self.bundle / "manage.txt"
        path.rename(self.root / "external")
        path.symlink_to(self.root / "external")
        self.assertEqual(self.check()["checks"]["manage"]["status"], ev.INCOMPLETE)
        link = self.root / "other"
        link.symlink_to(self.bundle, target_is_directory=True)
        self.assertEqual(ev.validate("okx", link)["status"], ev.INCOMPLETE)

    def test_verified_study_and_read_only_report(self):
        self.all_cases()
        self.study()
        before = {p.name: p.read_bytes() for p in self.bundle.iterdir()}
        with (patch.object(ev, "_evaluate", side_effect=AssertionError),
              patch.object(live_order, "_write", side_effect=AssertionError),
              patch.object(testnet, "read_env_file", side_effect=AssertionError)):
            report = ev.validation_report(self.root)
        self.assertEqual(report["passed"], ["okx"])
        self.assertFalse(report["ok"])
        case = report["venues"]["okx"]
        self.assertTrue(case["ok"])
        self.assertFalse(case["live_authorized"])
        self.assertEqual(case["checks"]["evaluation"]["paired"], 1)
        self.assertNotIn("synthetic redacted output", json.dumps(report))
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.bundle.iterdir()})

    def test_other_venue_study_rejected(self):
        self.study()
        self.manifest["exchange"] = "hyperliquid"
        self.write()
        report = ev.validate("hyperliquid", self.bundle)
        self.assertEqual(report["checks"]["evaluation"]["status"], ev.INCOMPLETE)

    def test_mismatched_receipt_or_result_head(self):
        self.study()
        original = self.manifest["study"]
        for key in ("receipt", "head", "id"):
            self.manifest["study"] = {**original, key: "0" * 64}
            self.write()
            self.assertEqual(self.check()["checks"]["evaluation"]["status"], ev.INCOMPLETE)

    def test_unrelated_later_registration_preserves_result_head(self):
        source = self.study()
        with patch.object(ev, "_now", return_value=fixtures.BEFORE):
            ev.register(source.directory, {**source.config, "id": "later", "min_closed": 2})
        shutil.copyfile(source.db, self.bundle / ev.REGISTRY)
        self.assertEqual(self.check()["checks"]["evaluation"]["status"], ev.PASS)

    def test_bad_registry_or_snapshot(self):
        self.study()
        for filename in ("execution.sqlite", "shadow.sqlite", "rule.sqlite", "agent.sqlite", ev.REGISTRY):
            with self.subTest(filename=filename):
                path = self.bundle / filename
                original = path.read_bytes()
                path.write_bytes(b"incorrect")
                self.assertEqual(self.check()["checks"]["evaluation"]["status"], ev.INCOMPLETE)
                path.write_bytes(original)

    def test_no_wal(self):
        self.study()
        (self.bundle / "execution.sqlite-wal").touch()
        self.assertEqual(self.check()["checks"]["evaluation"]["status"], ev.INCOMPLETE)

    def test_failed_metrics_not_reinterpreted(self):
        self.all_cases()
        self.study(minimum=3)
        self.assertEqual(self.check()["status"], ev.FAIL)

    def test_missing_protection_blocks_acceptance(self):
        self.all_cases()
        self.study(protect=False)
        self.assertEqual(self.check()["checks"]["evaluation"]["status"], ev.INCOMPLETE)
        self.assertFalse(self.check()["ok"])

    def test_continuity_must_cover_end(self):
        self.all_cases()
        self.study()
        self.record("continuity", at=fixtures.START)
        self.assertEqual(self.check()["checks"]["continuity"]["status"], ev.INCOMPLETE)

    def test_cli(self):
        for args, code in ((["validate", "--exchange", "okx"], 1),
                           (["validation-report", "--root", str(self.root)], 1)):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(["live-eval", *args, "--json"]), code)
            self.assertFalse(json.loads(out.getvalue())["ok"])
        self.all_cases()
        self.study()
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["live-eval", "validate", "--bundle", str(self.bundle), "--exchange", "okx"]), 0)
        self.assertTrue(json.loads(out.getvalue())["ok"])

    def test_v285_actual_follow(self):
        self.study(follow="closed")
        row = self.check()["checks"]["evaluation"]
        self.assertEqual(row["shadow_follow"], {"requests": 1, "signals": 1, "closed_by_follow": 1,
                                                "other_exit": 0, "unclosed": 0})
        self.assertEqual(row["closed"]["agent"]["avg_r"], 1)

    def test_v285_signal_does_not_prove_follow_exit(self):
        self.study(follow="other")
        counts = self.check()["checks"]["evaluation"]["shadow_follow"]
        self.assertEqual((counts["signals"], counts["closed_by_follow"], counts["other_exit"]), (1, 0, 1))

    def test_v285_missing_follow_signal(self):
        self.study(follow="missing")
        self.assertEqual(self.check()["checks"]["evaluation"]["status"], ev.INCOMPLETE)

    def test_old_snapshot_has_no_follow_tables(self):
        self.study()
        self.assertIsNone(self.check()["checks"]["evaluation"]["shadow_follow"])

    def test_other_supported_environments(self):
        for exchange in ("binance", "hyperliquid"):
            with self.subTest(exchange=exchange):
                self.manifest["exchange"] = exchange
                self.record("environment", exchange=exchange, observed=ev._cases(exchange)["environment"])
                report = ev.validate(exchange, self.bundle)
                self.assertEqual(report["checks"]["environment"]["status"], ev.PASS)
                self.assertFalse(report["ok"])

    def test_missing_manifest_does_not_create_artifacts(self):
        absent = self.root / "empty"
        self.assertFalse(ev.validate("okx", absent)["ok"])
        self.assertFalse(absent.exists())

    def test_abort_cannot_pass(self):
        source = fixtures.Evaluation()
        source.setUp()
        self.addCleanup(source.doCleanups)
        source.setup_book()
        result = source.settle(source.register(), "abort")
        self.manifest["study"] = {"id": "test", "receipt": result["receipt"], "head": result["head"]}
        shutil.copyfile(source.db, self.bundle / ev.REGISTRY)
        self.write()
        self.assertEqual(self.check()["checks"]["evaluation"]["status"], ev.INCOMPLETE)
