"""生成合成 K 线，走实际 CLI。离线运行，不调用 Hermes 或任何交易服务。"""
import csv
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


def main():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        env = dict(os.environ, S03_OBSERVATIONS_DB=str(root / "demo.sqlite"))
        start = datetime(2020, 1, 1, tzinfo=timezone.utc)
        with (root / "TEST_USDT_USDT-1h-futures.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["time", "open", "high", "low", "close", "volume"])
            for i in range(21):
                price = 100 + i
                w.writerow([(start + timedelta(hours=i)).isoformat(), price, price + 1, price - 1, price, 10])

        def command(action, *args, body=None):
            cmd = [sys.executable, "-m", "s03ft.cli", "market", action, "--wake-id", "demo", *args]
            result = subprocess.run(cmd, env=env, text=True, input=json.dumps(body), capture_output=True)
            if result.returncode:
                raise SystemExit(result.stdout or result.stderr)
            return json.loads(result.stdout)

        snap = command("snapshot", "--venue", "synthetic", "--pair", "TEST/USDT:USDT", "--tf", "1h",
                       "--format", "csv", "--data-dir", td, "--as-of", "2020-01-01T20:30:00Z")
        command("observe", body={"snapshot_id": snap["snapshot_id"], "view": "wait",
                                 "evidence": ["1h.close", "1h.sma20"], "confidence": 0.5,
                                 "model": "synthetic-fixture", "prompt_version": "demo-1",
                                 "thesis": "仅验证合成行情的读取与归档，不做方向判断。"})
        report = command("review")
        row, = report["records"]
        assert report["missing"] == 0 and row["snapshot"]["frames"]["1h"]["close"] == 119
        assert row["decision"]["input"]["view"] == "wait" and not row["decision"]["executable"]
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
