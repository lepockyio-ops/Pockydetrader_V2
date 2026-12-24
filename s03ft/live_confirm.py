"""v2.98：临场单逐单确认（用户决定 2026-12-24，按推荐）。**只用于独立官方模拟盘，没有真钱路径，本模块也不下单。**

- 设定文件 `/etc/s03/agent-live/confirm.json`：你写、root 拥有。文件不存在或 enabled = false：不需要确认，行为和以前一样。
- 启用后，每份新开仓的单要等你用 root 运行 `s03ft live-confirm yes <单据编号>`，AgentLive 才会占用并下单；
  `no` = 取消这份单；到期没答复 = 自动作废。收紧止损、减仓、平仓不需要确认（只减少风险）。
- 答复写成 root 拥有的文件，内容绑定这份单的哈希。agent 账号、临场代理和 AgentLive 都写不了，所以不能代你确认。
- 确认不会绕过任何检查：占用前仍然重查授权、边界、风控、最新价和到期时间，价格超出决定的滑点范围就不下单。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from s03ft import live as L

FIELDS = {"enabled", "ioc_wait_min"}
ANSWERS = ("yes", "no")
ID_RE = re.compile(r"[0-9a-f]{12}")


def _dir() -> Path:
    return Path(L.LIVE_DIR) / "confirm"


def load_settings() -> dict | None:
    """没有文件或没启用 = None（不需要确认）；文件无效 = ValueError（调用方因此不开新仓）。"""
    try:
        text = L._protected_text(Path(L.LIVE_DIR) / "confirm.json", L.OWNER_UID)
    except FileNotFoundError:
        return None
    s = json.loads(text, object_pairs_hook=L._unique)
    if not isinstance(s, dict) or set(s) != FIELDS or not isinstance(s["enabled"], bool):
        raise ValueError(f"confirm.json 须含且只含 {sorted(FIELDS)}，enabled 须为 true / false")
    L._num(s["ioc_wait_min"], "ioc_wait_min", 0, 1440, lo_open=True)
    return s if s["enabled"] else None


def answer(oid: str, key: str) -> str | None:
    """你对这份单的答复：yes / no / None（还没答复）。文件被改过、权限不对或哈希对不上时 ValueError。"""
    if not ID_RE.fullmatch(oid):
        raise ValueError("单据编号格式不对")
    try:
        text = L._protected_text(_dir() / f"{oid}.json", L.OWNER_UID)
    except FileNotFoundError:
        return None
    d = json.loads(text, object_pairs_hook=L._unique)
    if not isinstance(d, dict) or d.get("id") != oid or d.get("key") != key or d.get("answer") not in ANSWERS:
        raise ValueError("确认文件和这份单对不上")
    return d["answer"]


def write_answer(oid: str, key: str, value: str, now: datetime) -> None:
    """只供 root 在命令行调用。"""
    if value not in ANSWERS or not ID_RE.fullmatch(oid):
        raise ValueError("答复或单据编号格式不对")
    d = _dir()
    d.mkdir(mode=0o755, exist_ok=True)
    tmp = d / f".{oid}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with open(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o644)
        json.dump({"id": oid, "key": key, "answer": value, "at": L._iso(now)}, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, d / f"{oid}.json")


# ------------------------------------------------------------------ 命令行
def text(o: dict) -> str:
    side = "做多" if o["side"] > 0 else "做空"
    kind = "限价" if o["order_type"] == "limit" else "即时限价（IOC）"
    state = {"yes": "已确认，等待执行", "no": "已拒绝", None: "等你确认"}.get(o["answer"], o["answer"])
    return (f"{o['id']}  {o['pair']} {side}  {kind} {o['entry_price']:g}  止损 {o['stop']:g}  风险系数 {o['risk_scale']:g}"
            f"  信心 {o['confidence']:g}\n  理由：{o['reason']}\n  失效条件：{o['invalidation']}\n"
            f"  到期：{o['expires']}（UTC）  状态：{state}")


def add_parser(sub, emit):
    p = sub.add_parser("live-confirm", help="v2.98 临场单逐单确认：list 只读；yes / no 只能由用户用 root 运行")
    p.add_argument("action", choices=["list", *ANSWERS])
    p.add_argument("id", nargs="?", default="")

    def command(a):
        from s03ft import live_order

        if a.action != "list" and os.geteuid() != L.OWNER_UID:
            return emit({"ok": False, "error": "确认只能由用户用 root 运行：sudo s03ft live-confirm yes|no <单据编号>"}, True)
        if (a.action == "list") != (not a.id):
            return emit({"ok": False, "error": "用法：live-confirm list / yes <单据编号> / no <单据编号>"}, True)
        got = live_order.gate_call({"op": "status"})
        if not got.get("ok"):
            return emit(got, True)
        c = got.get("confirm") or {}
        orders = c.get("orders") or []
        if a.action == "list":
            head = "" if c.get("required") else "没有启用逐单确认（confirm.json）\n"
            return emit({"ok": True, **c}, False, head + ("\n".join(text(o) for o in orders) or "没有等待中的单"))
        o = next((x for x in orders if x["id"] == a.id), None)
        if o is None:
            return emit({"ok": False, "error": "没有这份等待中的单，可能已到期、已取消或已执行"}, True)
        print(text(o))
        if a.action == "yes" and input("确认让模拟盘执行这份单？输入 y 确认：").strip().lower() != "y":
            return emit({"ok": False, "error": "没有确认，未写入"}, True)
        try:
            write_answer(o["id"], o["key"], a.action, datetime.now(timezone.utc))
        except (ValueError, OSError) as e:
            return emit({"ok": False, "error": f"写入失败：{str(e) if type(e) is ValueError else type(e).__name__}"}, True)
        return emit({"ok": True, "id": o["id"], "answer": a.action}, True)

    p.set_defaults(fn=command)
