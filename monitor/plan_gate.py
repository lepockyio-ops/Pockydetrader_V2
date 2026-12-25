"""独立计划代理。只读 Freqtrade 状态，调用者不能指定下单参数或配置路径。"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "user_data" / "strategies"))
import fw_venue as venue  # noqa: E402
from s03ft import live_order, plan_execution as book  # noqa: E402


FIELDS = {
    "submit": {"op", "wake_id", "snapshot_id"},
    "show": {"op", "plan_id"},
    "cancel": {"op", "plan_id"},
    "list": {"op"},
    "theses": {"op"},                                    # v2.99：已成交计划的入场理由（只读）
    "tighten": {"op", "plan_id", "wake_id", "stop"},
    "exit": {"op", "plan_id", "wake_id"},
}


class PlanGate:
    def __init__(self, ft, journal):
        self.ft, self.journal = ft, journal

    def handle(self, body):
        try:
            op = body.get("op")
            fields = FIELDS.get(op)
            if fields is None or set(body) != fields:
                raise ValueError("不允许的计划请求")
            now = datetime.now(timezone.utc)
            if op == "show":
                return {"ok": True, **book.manage(body["plan_id"], False, now)}
            if op == "theses":
                return {"ok": True, "plans": book.theses(now)}
            if op == "list":
                rows = book.list_plans(now)                  # 会给旧库补表，放在下面的只读查询之前
                return {"ok": True, "plans": rows, "lost_entries": book.lost_results(now, 7 * 86400),
                        "entry_blocked": live_order.LOST_HALT if book.lost_halted(now) else None}
            cfg = book.policy(now, reducing=op in ("cancel", "exit"))      # v2.102：监控过期或暂停时仍可撤单、平仓
            if op == "cancel":
                result = book.manage(body["plan_id"], True, now)
            elif op in book.MANAGE_KINDS:
                # v2.65：收紧止损、请求平仓。只记录请求，由 AgentPlan 在自己的循环里核对并执行。
                got = book.request_manage(body["plan_id"], op, body["wake_id"], body.get("stop"), now)
                self.journal.write("agent_plan_" + op, plan_id=got["id"], seq=got.get("seq"),
                                   duplicate=got["duplicate"])
                return {"ok": True, "state": "filled", **got}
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
