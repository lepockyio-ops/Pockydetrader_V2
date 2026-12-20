"""独立计划代理。只读 Freqtrade 状态，调用者不能指定下单参数或配置路径。"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "user_data" / "strategies"))
import fw_venue as venue  # noqa: E402
from s03ft import plan_execution as book  # noqa: E402


class PlanGate:
    def __init__(self, ft, journal):
        self.ft, self.journal = ft, journal

    def handle(self, body):
        try:
            op = body.get("op")
            fields = {"op", "wake_id", "snapshot_id"} if op == "submit" else {"op", "plan_id"}
            if op not in ("submit", "cancel", "show") or set(body) != fields:
                raise ValueError("不允许的计划请求")
            now = datetime.now(timezone.utc)
            if op == "show":
                return {"ok": True, **book.manage(body["plan_id"], False, now)}
            cfg = book.policy(now)
            if op == "cancel":
                result = book.manage(body["plan_id"], True, now)
            else:
                show = self.ft.get("show_config")
                target = {"exchange": cfg["exchange"], "bot_name": book.BOT}
                if (show.get("state") != "running" or show.get("strategy") != "AgentPlan"
                        or venue.environment(show) != "TESTNET"
                        or show.get("strategy_version") != venue.testnet_version(target, {}, paused=True)
                        or show.get("force_entry_enable") is not False or show.get("stoploss_on_exchange") is not True):
                    raise ValueError("目标不是获准运行的独立官方模拟盘")
                result = book.submit(body["wake_id"], body["snapshot_id"], datetime.now(timezone.utc), cfg)
            self.journal.write("agent_plan_" + op, plan_id=result["id"], state=result["state"])
            return {"ok": True, **result}
        except Exception as exc:
            try:
                self.journal.write("agent_plan_refused", error=type(exc).__name__)
            except OSError:
                pass
            return {"ok": False, "error": "计划请求未确认，请核对状态", "kind": type(exc).__name__}
