"""v2.79（第三阶段模块 A）：临场代理。只监听 127.0.0.1:8776，只接受独立令牌认证的 POST /live。
请求只能带编号：submit 按编号从影子账本读一条已接受的开仓决定，写进独立官方模拟盘的执行库，由 AgentLive 执行。
调用者不能指定价格、数量、杠杆、交易所或配置路径。v2.80 的 manage 同样只带编号（收紧止损、减仓、平仓），没有真钱路径。"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "user_data" / "strategies"))
import fw_venue as venue  # noqa: E402
from s03ft import live_account, live_guard, live_order as book  # noqa: E402

try:                                                     # 模块 B（v2.81）的风控状态，只读
    from s03ft import live_risk  # noqa: E402
except Exception:                                        # noqa: BLE001 - v2.88：不可用时拒绝提交新单，其他功能照常
    live_risk = None

FIELDS = {
    "submit": {"op", "decision_id", "wake_id"},
    "manage": {"op", "decision_id", "wake_id"},          # v2.80：收紧止损、减仓、平仓（按编号读影子账本里已接受的决定）
    "show": {"op", "order_id"},
    "cancel": {"op", "order_id"},
    "list": {"op"},
    "sync": {"op"},                                      # v2.85：影子持仓结束后跟着撤单或请求平仓（只减少风险）
    "guard": {"op"},                                     # v2.97：自动回退检查（只会停止开新仓）
    "status": {"op"},                                    # v2.85：只读汇总与对账
}


class LiveGate:
    def __init__(self, ft, journal):
        self.ft, self.journal = ft, journal

    def _target_ok(self, b, states=("running",)) -> str | None:
        """目标核对通过时返回 freqtrade 的状态，否则 None。"""
        show = self.ft.get("show_config")
        target = {"exchange": b["exchange"], "bot_name": book.BOT}
        ok = (show.get("state") in states and show.get("strategy") == book.STRATEGY
              and show.get("bot_name") == book.BOT and venue.environment(show) == "TESTNET"
              and show.get("strategy_version") == venue.testnet_version(target, {}, paused=True)
              and show.get("force_entry_enable") is False and show.get("stoploss_on_exchange") is True)
        return show["state"] if ok else None

    @staticmethod
    def entry_problem(exchange) -> str | None:
        """v2.88：AgentLive 一定会拒绝开新仓的原因（离线可知的部分），提交时提前拒绝。"""
        return "风控模块不可用，不开新仓" if live_risk is None else live_account.problem(exchange)

    def guard(self, now) -> dict:
        """v2.97：回撤、缺止损或对账异常时锁定临场单。没到交易所的等待单一并取消；挂着的入场单由 AgentLive 撤。"""
        def anomalies():
            return book.issues(now) + book.reconcile(book.list_orders(now), self.ft.get("status"))

        got = live_guard.check(now, book.ROOT / "user_data/fw_kill.json", anomalies)
        if got.get("new"):
            self.journal.write("agent_live_lock", reasons=got["reasons"], drawdown_pct=got["drawdown_pct"])
        if got["locked"]:
            got["cancelled"] = []
            for o in book.list_orders(now):
                if o["state"] == "waiting":
                    book.show(o["id"], now, cancel=True)
                    got["cancelled"].append(o["id"])
        return got

    def status(self, now) -> dict:
        """只读：开仓为何被拦、活动单、待执行请求、持续异常、执行库与 freqtrade 未平仓交易的差异。"""
        out = {"entry_blocked": None}
        try:
            out["entry_blocked"] = self.entry_problem(book.policy(now)["exchange"])
        except (ValueError, OSError, KeyError) as e:
            out["entry_blocked"] = str(e)[:200] if isinstance(e, ValueError) else f"无法读取：{type(e).__name__}"
        if live_risk is not None:
            try:
                r = live_risk.status(now)
                acc = r.get("account") or {}
                out["risk"] = {"set": r.get("risk") is not None, "entry_blocked": r.get("entry_blocked", []),
                               **{k: acc.get(k) for k in ("loss_pct", "killed", "halt", "streak_until", "errors")},
                               "pair_cooldowns": r.get("pair_cooldowns", {})}
            except Exception as e:                       # noqa: BLE001 - 只读汇总，不影响其他部分
                out["risk"] = {"error": f"风控状态不可读：{type(e).__name__}"}
        orders = book.list_orders(now)                   # 会给旧库补表，放在下面的只读查询之前
        if out["entry_blocked"] is None and book.lost_halted(now):
            out["entry_blocked"] = book.LOST_HALT
        try:
            out["confirm"] = book.confirm_view(now)
        except (ValueError, OSError) as e:
            out["confirm"] = {"required": True, "orders": [], "error": str(e)[:200] if type(e) is ValueError else type(e).__name__}
            out["entry_blocked"] = out["entry_blocked"] or f"逐单确认设定不可用：{out['confirm']['error']}"
        out["guard"] = live_guard.status(now)
        out["lost_entries"] = book.lost_results(now, 7 * 86400)
        out["orders"] = orders
        out["pending_requests"] = [{"id": o["id"], **r} for o in orders for r in o["requests"] if r["outcome"] is None]
        out["pending_follow"] = [o["id"] for o in orders if o.get("shadow_follow") and o["shadow_follow"]["outcome"] is None]
        out["issues"] = book.issues(now)
        try:
            out["mismatches"] = book.reconcile(orders, self.ft.get("status"))
        except Exception as e:                           # noqa: BLE001
            out["mismatches"] = None
            out["freqtrade"] = f"不可用：{type(e).__name__}"
        return out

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
            if op == "status":
                return {"ok": True, **self.status(now)}
            if op == "guard":
                return {"ok": True, **self.guard(now)}
            if op == "sync":
                done = book.sync_shadow(now)
                for d in done:
                    self.journal.write("agent_live_shadow_sync", order_id=d["id"], action=d["action"], shadow=d["shadow"])
                return {"ok": True, "synced": done}
            if op == "cancel":
                result = book.show(body["order_id"], now, cancel=True)
            else:
                # v2.102：监控过期、agent-hold 或自动暂停时仍可减仓、平仓；收紧由 request_manage 拒绝
                b = book.policy(now, reducing=op == "manage")
                state = self._target_ok(b, ("running", "paused") if op == "manage" else ("running",))
                if not state:
                    raise ValueError("目标不是获准运行的独立官方模拟盘")
                now = datetime.now(timezone.utc)         # v2.101：读完 freqtrade 再取时间，否则会比期间写入的记录早，被当成时钟回退
                if op == "manage":
                    got = book.request_manage(body["decision_id"], body["wake_id"], now, b, paused=state == "paused")
                    self.journal.write("agent_live_manage", order_id=got["id"], request=got["kind"], seq=got.get("seq"),
                                       duplicate=got["duplicate"])
                    return {"ok": True, "state": "filled", **got}
                why = self.entry_problem(b["exchange"])
                why = [why] if why else live_guard.entry_problems(now)
                if why:
                    raise ValueError("；".join(why))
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
