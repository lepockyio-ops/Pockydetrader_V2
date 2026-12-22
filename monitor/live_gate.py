"""v2.79（第三阶段模块 A）：临场代理。只监听 127.0.0.1:8776，只接受独立令牌认证的 POST /live。
请求只能带编号：submit 按编号从影子账本读一条已接受的开仓决定，写进独立官方模拟盘的执行库，由 AgentLive 执行。
调用者不能指定价格、数量、杠杆、交易所或配置路径。v2.80 的 manage 同样只带编号（收紧止损、减仓、平仓），没有真钱路径。"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "user_data" / "strategies"))
import fw_venue as venue  # noqa: E402
from s03ft import live_order as book  # noqa: E402

FIELDS = {
    "submit": {"op", "decision_id", "wake_id"},
    "manage": {"op", "decision_id", "wake_id"},          # v2.80：收紧止损、减仓、平仓（按编号读影子账本里已接受的决定）
    "show": {"op", "order_id"},
    "cancel": {"op", "order_id"},
    "list": {"op"},
}


class LiveGate:
    def __init__(self, ft, journal):
        self.ft, self.journal = ft, journal

    def _target_ok(self, b) -> bool:
        show = self.ft.get("show_config")
        target = {"exchange": b["exchange"], "bot_name": book.BOT}
        return (show.get("state") == "running" and show.get("strategy") == book.STRATEGY
                and show.get("bot_name") == book.BOT and venue.environment(show) == "TESTNET"
                and show.get("strategy_version") == venue.testnet_version(target, {}, paused=True)
                and show.get("force_entry_enable") is False and show.get("stoploss_on_exchange") is True)

    def handle(self, body):
        try:
            op = body.get("op") if isinstance(body, dict) else None
            fields = FIELDS.get(op)
            if fields is None or set(body) != fields:
                raise ValueError("不允许的临场请求")
            now = datetime.now(timezone.utc)
            if op == "show":
                return {"ok": True, **book.show(body["order_id"], now)}
            if op == "list":
                return {"ok": True, "orders": book.list_orders(now)}
            if op == "cancel":
                result = book.show(body["order_id"], now, cancel=True)
            else:
                b = book.policy(now)
                if not self._target_ok(b):
                    raise ValueError("目标不是获准运行的独立官方模拟盘")
                if op == "manage":
                    got = book.request_manage(body["decision_id"], body["wake_id"], now, b)
                    self.journal.write("agent_live_manage", order_id=got["id"], kind=got["kind"], seq=got.get("seq"),
                                       duplicate=got["duplicate"])
                    return {"ok": True, "state": "filled", **got}
                result = book.submit(body["decision_id"], body["wake_id"], now, b)
            self.journal.write("agent_live_" + op, order_id=result["id"], state=result["state"])
            return {"ok": True, **result}
        except Exception as exc:
            try:
                self.journal.write("agent_live_refused", error=type(exc).__name__)
            except OSError:
                pass
            return {"ok": False, "error": "临场请求未确认，请核对状态", "kind": type(exc).__name__,
                    "detail": str(exc)[:200] if isinstance(exc, ValueError) else ""}
