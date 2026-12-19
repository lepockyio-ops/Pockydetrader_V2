"""合成数据、临时目录、每条命令独立进程。只验证计划状态与额度，不调用模型或交易服务。"""
import csv
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


def main():
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        env = dict(os.environ, S03_OBSERVATIONS_DB=str(root / "observations.sqlite"),
                   S03_PLANS_DB=str(root / "plans.sqlite"), PYTHONUTF8="1")
        now = datetime.now(timezone.utc)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        with (root / "DEMO_USDT_USDT-1d-futures.csv").open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["time", "open", "high", "low", "close", "volume"])
            for i in range(20, 0, -1):
                w.writerow([(today - timedelta(days=i)).isoformat(), 100, 102, 98, 100, 10])

        def call(*args, data=None):
            r = subprocess.run([sys.executable, "-m", "s03ft.cli", *args],
                               input=json.dumps(data, ensure_ascii=False), encoding="utf-8",
                               cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True)
            if r.returncode:
                raise SystemExit(r.stdout or r.stderr)
            result = json.loads(r.stdout)
            if args[0] == "plan":
                assert result["executable"] is False
            return result

        sid = call("market", "snapshot", "--wake-id", "demo", "--venue", "synthetic",
                   "--pair", "DEMO/USDT:USDT", "--tf", "1d", "--format", "csv",
                   "--data-dir", folder)["snapshot_id"]
        call("market", "observe", "--wake-id", "demo", data={
            "snapshot_id": sid, "view": "long", "thesis": "合成数据状态机测试，不代表策略。",
            "confidence": 0, "model": "test-fixture", "prompt_version": "demo",
            "evidence": ["1d.close"], "entry_zone": [99, 101], "entry_price": 100, "stop": 97,
            "invalidate": 98, "targets": [{"price": 104, "fraction": 1}],
            "valid_until": (now + timedelta(days=1)).isoformat()})
        call("plan", "init", "--total", "10", "--per-plan", "5")
        submit = ["plan", "submit", "--snapshot-id", sid, "--wake-id", "demo", "--units", "4"]
        plan = call(*submit)["plan"]
        pid = plan["id"]
        assert call(*submit)["duplicate"]
        key = ["--plan-id", pid]
        order = [*key, "--order-id", "order1"]
        call("plan", "simulate", "placed", *order, "--event-id", "e1", "--price", "100")
        call("plan", "cancel", *key, "--event-id", "e2")
        call("plan", "simulate", "partial", *order, "--event-id", "e3")
        recovery = call("plan", "recover")
        assert recovery["reconcile"] == [pid] and recovery["budget"]["reserved"] == 4
        call("plan", "simulate", "filled", *order, "--event-id", "e4")
        call("plan", "simulate", "closed", *order, "--event-id", "e5")
        report = call("plan", "show", *key)
        assert report["plan"]["state"] == "closed" and report["budget"]["reserved"] == 0
        assert len(report["events"]) == 6
        print(json.dumps({"synthetic": True, "executable": False, "budget": report["budget"],
                          "reserved_on_restart": recovery["budget"]["reserved"],
                          "events": [(e["kind"], e["new_state"]) for e in report["events"]]}, indent=2))


if __name__ == "__main__":
    main()
