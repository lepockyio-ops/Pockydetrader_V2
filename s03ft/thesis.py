"""v2.99：交易理由跟踪（用户决定 2026-12-24，按推荐）。**只记录和出报告，不下单、不平仓、不改止损。**

- 记录：临场单（影子账本里已成交的纸面持仓）和交易计划（已成交的计划）第一次出现时，把入场理由和失效条件原样存下，之后不能改。
- 核对：s03-hermes-thesis 定时取新快照，让没有工具的 s03-thesis-reviewer 逐份判断理由还成不成立；结论只追加。
  代码另算几项事实（持有天数、当前 R、最大浮盈浮亏、收盘是否越过失效价），和模型的判断分开写，互不覆盖。
- 默认策略按固定规则进出场，没有 agent 写的理由，不在这里跟踪。
记录库归 agent 账号所有，只用于报告，任何交易或风控代码都不读它。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from s03ft import live as L

DB = os.environ.get("S03_THESIS_DB", "/var/lib/s03-live/thesis.sqlite")
VERDICTS = {"valid": "仍成立", "weakened": "变弱", "invalid": "已失效", "unclear": "无法判断"}
KINDS = {"live": "临场单", "plan": "交易计划"}
ID_RE = re.compile(r"(live|plan):[0-9a-f]{12,64}")
REVIEW_KEYS = {"id", "verdict", "reason", "evidence"}
UTC = _dt.timezone.utc
SCHEMA = """
create table if not exists theses (id text primary key, kind text not null, pair text not null, first_seen text not null, data text not null);
create table if not exists reviews (seq integer primary key, id text not null references theses(id), wake_id text not null,
  at text not null, verdict text not null, reason text not null, evidence text not null, facts text not null, unique(id, wake_id));
create trigger if not exists theses_fixed before update on theses begin select raise(abort, '入场理由不能改'); end;
create trigger if not exists theses_kept before delete on theses begin select raise(abort, '入场理由不能删'); end;
create trigger if not exists reviews_fixed before update on reviews begin select raise(abort, '核对结论只能追加'); end;
create trigger if not exists reviews_kept before delete on reviews begin select raise(abort, '核对结论只能追加'); end;
"""


def connect(path=None) -> sqlite3.Connection:
    con = sqlite3.connect(str(path or DB))
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


# ------------------------------------------------------------------ 当前持仓及其入场理由
def _live_db() -> sqlite3.Connection:
    con = sqlite3.connect(Path(L.LIVE_DB).resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def live_open() -> list[dict]:
    """影子账本里已成交、未平仓的持仓。没有影子账本 = 没有启用，返回空。"""
    if not Path(L.LIVE_DB).exists():
        return []
    with closing(_live_db()) as con:
        rows = con.execute("select p.*, d.payload from positions p join decisions d on d.id = p.decision_id "
                           "where p.status = 'open' order by p.entry_at").fetchall()
    out = []
    for r in rows:
        d = json.loads(r["payload"])
        out.append({"id": f"live:{r['id']}", "kind": "live", "pair": r["pair"], "side": r["side"], "entry_at": r["entry_at"],
                    "entry_price": r["entry_price"], "stop0": r["stop0"], "thesis": d["reason"], "invalidation": d["invalidation"],
                    "invalidate_price": None, "expected_hold_days": d["expected_hold_days"], "evidence": d["evidence"],
                    "confidence": d["confidence"]})
    return out


def plan_open(rows: list[dict]) -> list[dict]:
    """计划代理 `gate plan theses` 的结果 → 同一格式。入场价是计划价，不是实际成交价。"""
    return [{"id": f"plan:{r['id']}", "kind": "plan", "pair": r["pair"], "side": 1 if r["view"] == "long" else -1,
             "entry_at": r["entry_at"], "entry_price": r["entry_price"], "stop0": r["stop"], "thesis": r["thesis"],
             "invalidation": f"价格越过 {r['invalidate']:g}", "invalidate_price": r["invalidate"], "expected_hold_days": None,
             "evidence": r["evidence"], "confidence": r["confidence"]} for r in rows]


def open_positions(kinds) -> tuple[list[dict], list[str]]:
    """(持仓, 读不到的来源)。一边读不到不影响另一边。"""
    out, errors = [], []
    if "live" in kinds:
        try:
            out += live_open()
        except (sqlite3.Error, OSError, ValueError, KeyError) as e:
            errors.append(f"临场单：{type(e).__name__}")
    if "plan" in kinds:
        from s03ft import cli

        got = cli.gate_call("plan", body={"op": "theses"})
        try:
            if not got.get("ok"):
                raise ValueError(got.get("error") or "代理未确认")
            out += plan_open(got["plans"])
        except (ValueError, KeyError, TypeError) as e:
            errors.append(f"交易计划：{str(e)[:120] if type(e) is ValueError else type(e).__name__}")
    return out, errors


def remember(con, positions: list[dict], now: _dt.datetime) -> None:
    for p in positions:
        con.execute("insert or ignore into theses values (?,?,?,?,?)",
                    (p["id"], p["kind"], p["pair"], L._iso(now), json.dumps(p, ensure_ascii=False)))


# ------------------------------------------------------------------ 代码算的事实
def facts(p: dict, bars, now: _dt.datetime) -> dict:
    """只用入场后已收盘的 1 小时 K 线。入场那根 K 线含入场前的价格，所以从下一根算起。"""
    entry = L._utc(p["entry_at"])
    risk, side = abs(p["entry_price"] - p["stop0"]), p["side"]
    out = {"held_days": round((now - entry).total_seconds() / 86400, 2), "expected_hold_days": p["expected_hold_days"],
           "price": None, "price_at": None, "r_now": None, "mfe_r": None, "mae_r": None, "invalidate_hit_at": None}
    out["over_hold"] = p["expected_hold_days"] is not None and out["held_days"] > p["expected_hold_days"]
    if bars is None:
        return out
    done = L._closed(bars, 3600, now)
    done = done[done.index >= entry]
    if not len(done) or risk <= 0:
        return out
    last = float(done["close"].iloc[-1])
    best, worst = (done["high"].max(), done["low"].min()) if side > 0 else (done["low"].min(), done["high"].max())
    out.update(price=last, price_at=L._iso(done.index[-1].to_pydatetime() + _dt.timedelta(hours=1)),
               r_now=round((last - p["entry_price"]) * side / risk, 3),
               mfe_r=round((float(best) - p["entry_price"]) * side / risk, 3),
               mae_r=round((float(worst) - p["entry_price"]) * side / risk, 3))
    if p["invalidate_price"] is not None:
        hit = done[(done["close"] - p["invalidate_price"]) * side <= 0]
        if len(hit):
            out["invalidate_hit_at"] = L._iso(hit.index[0].to_pydatetime() + _dt.timedelta(hours=1))
    return out


def _facts(p, dirs, fmt, now) -> dict:
    try:
        bars = L.load_bars(dirs[p["kind"]], p["pair"], "1h", fmt) if dirs.get(p["kind"]) else None
    except (OSError, ValueError, KeyError):
        bars = None
    return facts(p, bars, now)


# ------------------------------------------------------------------ 核对
def due(con, kinds, dirs, fmt, now) -> dict:
    """要核对的持仓：入场理由、代码算的事实、最近 3 次结论。"""
    pos, errors = open_positions(kinds)
    remember(con, pos, now)
    out = []
    for p in pos:
        kept = json.loads(con.execute("select data from theses where id = ?", (p["id"],)).fetchone()[0])     # 用第一次存下的理由
        last = con.execute("select at, verdict, reason from reviews where id = ? order by seq desc limit 3", (p["id"],)).fetchall()
        out.append({**kept, "facts": _facts(kept, dirs, fmt, now), "last_reviews": [dict(r) for r in last]})
    return {"positions": out, "errors": errors}


def record(con, payload: dict, dirs, fmt, now) -> dict:
    """存核对结论。逐条校验，一条不合格不影响其他条。只接受已经登记过理由的编号。"""
    if not isinstance(payload, dict) or set(payload) != {"wake_id", "reviews"} or not isinstance(payload["reviews"], list):
        raise ValueError("输入须为 {wake_id, reviews}")
    wake = payload["wake_id"]
    if not isinstance(wake, str) or not L.WAKE_RE.fullmatch(wake):
        raise ValueError("wake_id 格式不对")
    out = []
    for r in payload["reviews"]:
        rid = r.get("id") if isinstance(r, dict) else None
        try:
            if not isinstance(r, dict) or set(r) != REVIEW_KEYS or not isinstance(rid, str) or not ID_RE.fullmatch(rid):
                raise ValueError(f"每条须含且只含 {sorted(REVIEW_KEYS)}")
            if r["verdict"] not in VERDICTS:
                raise ValueError(f"verdict 只能是 {tuple(VERDICTS)}")
            L._text(r, "reason", L.MAX_REASON)
            ev = r["evidence"]
            if (not isinstance(ev, list) or not 1 <= len(ev) <= L.MAX_EVIDENCE
                    or not all(isinstance(x, str) and x.strip() and len(x) <= L.MAX_EVIDENCE_ITEM and "\n" not in x for x in ev)):
                raise ValueError(f"evidence 须为 1–{L.MAX_EVIDENCE} 条单行文字")
            row = con.execute("select data from theses where id = ?", (rid,)).fetchone()
            if row is None:
                raise ValueError("没有登记过这份持仓的入场理由")
            con.execute("insert into reviews(id, wake_id, at, verdict, reason, evidence, facts) values (?,?,?,?,?,?,?)",
                        (rid, wake, L._iso(now), r["verdict"], r["reason"], json.dumps(ev, ensure_ascii=False),
                         json.dumps(_facts(json.loads(row[0]), dirs, fmt, now), ensure_ascii=False)))
            out.append({"id": rid, "ok": True})
        except sqlite3.IntegrityError:
            out.append({"id": rid, "ok": False, "error": "这次唤醒已经记过这一份"})
        except ValueError as e:
            out.append({"id": rid, "ok": False, "error": str(e)})
    return {"results": out}


# ------------------------------------------------------------------ 报告
def _closed_r(ids: list[str]) -> dict:
    """已结束的临场纸面持仓的结果（R）。读不到就不写。"""
    if not ids or not Path(L.LIVE_DB).exists():
        return {}
    try:
        with closing(_live_db()) as con:
            return {f"live:{r['id']}": (r["realized_r"], r["close_reason"]) for r in con.execute(
                f"select id, realized_r, close_reason from positions where status = 'closed' and id in ({','.join('?' * len(ids))})", ids)}
    except sqlite3.Error:
        return {}


def report(con, kinds, dirs, fmt, now, days: float = 14) -> dict:
    """当前每份持仓的理由、事实和最近结论，加上 days 天内核对过、已经结束的持仓。"""
    cur = due(con, kinds, dirs, fmt, now)
    held = {p["id"] for p in cur["positions"]}
    since = L._iso(now - _dt.timedelta(days=days))
    ended = []
    for t in con.execute("select t.id, t.pair, t.kind from theses t where exists "
                         "(select 1 from reviews r where r.id = t.id and r.at >= ?) order by t.first_seen", (since,)).fetchall():
        unknown = t["kind"] not in kinds or any(e.startswith(KINDS[t["kind"]]) for e in cur["errors"])
        if t["id"] in held or unknown:                           # 来源读不到时不能说它已经结束
            continue
        rs = con.execute("select at, verdict from reviews where id = ? order by seq", (t["id"],)).fetchall()
        first = next((r["at"] for r in rs if r["verdict"] == "invalid"), None)
        ended.append({"id": t["id"], "pair": t["pair"], "kind": t["kind"], "reviews": len(rs), "last_verdict": rs[-1]["verdict"],
                      "first_invalid_at": first})
    res = _closed_r([e["id"][5:] for e in ended if e["kind"] == "live"])
    for e in ended:
        e["realized_r"], e["close_reason"] = res.get(e["id"], (None, None))
    return {**cur, "ended": ended, "generated_at": L._iso(now)}


def attention(p: dict) -> list[str]:
    """需要你看一眼的原因。只是提示，不触发任何动作。"""
    out, f = [], p["facts"]
    if p["last_reviews"] and p["last_reviews"][0]["verdict"] in ("weakened", "invalid"):
        out.append(f"模型判断理由{VERDICTS[p['last_reviews'][0]['verdict']]}")
    if f["invalidate_hit_at"]:
        out.append(f"收盘价在 {f['invalidate_hit_at'][:16]}（UTC）越过失效价")
    if f["over_hold"]:
        out.append(f"已持有 {f['held_days']:g} 天，超过预计的 {f['expected_hold_days']:g} 天")
    return out


def markdown(r: dict) -> str:
    lines = [f"# 交易理由跟踪（{r['generated_at'][:16]} UTC）", "", "只供你参考，没有触发任何下单、平仓或改止损。"]
    pos = sorted(r["positions"], key=lambda p: not attention(p))
    if not pos:
        lines += ["", "当前没有需要跟踪的持仓。"]
    for p in pos:
        f, why = p["facts"], attention(p)
        lines += ["", f"## {p['pair']} {'多' if p['side'] > 0 else '空'}（{KINDS[p['kind']]}）{' · 请看' if why else ''}"]
        if why:
            lines.append("- 提示：" + "；".join(why))
        lines += [f"- 入场理由：{' '.join(p['thesis'].split())}", f"- 失效条件：{p['invalidation']}"]
        num = "没有可用的 1 小时 K 线" if f["r_now"] is None else \
            f"当前 {f['r_now']:+.2f}R，最大浮盈 {f['mfe_r']:+.2f}R，最大浮亏 {f['mae_r']:+.2f}R"
        lines.append(f"- 事实（代码计算）：持有 {f['held_days']:g} 天，{num}" + ("（按计划入场价）" if p["kind"] == "plan" else ""))
        if p["last_reviews"]:
            x = p["last_reviews"][0]
            lines.append(f"- 最近判断（模型）：{VERDICTS[x['verdict']]}，{x['at'][:16]}。{x['reason']}")
        else:
            lines.append("- 最近判断（模型）：还没有核对过")
    if r["ended"]:
        lines += ["", "## 最近结束的持仓"]
        for e in r["ended"]:
            rr = "" if e["realized_r"] is None else f"，结果 {e['realized_r']:+.2f}R（{e['close_reason']}，影子账本）"
            inv = f"，{e['first_invalid_at'][:16]} 首次判为失效" if e["first_invalid_at"] else ""
            lines.append(f"- {e['pair']}（{KINDS[e['kind']]}）：核对 {e['reviews']} 次，最后判断{VERDICTS[e['last_verdict']]}{inv}{rr}")
    if r["errors"]:
        lines += ["", "读不到的来源（没有当作没有持仓）：" + "；".join(r["errors"])]
    return "\n".join(lines) + "\n"


def add_parser(sub, emit):
    p = sub.add_parser("thesis", help="v2.99 交易理由跟踪：记录入场理由、存核对结论、出报告（不下单、不平仓）")
    p.add_argument("action", choices=["due", "record", "report"])
    p.add_argument("--kinds", nargs="+", choices=list(KINDS), default=["live"], help="跟踪哪些来源")
    p.add_argument("--live-data-dir", default=os.environ.get("S03_LIVE_DATA_DIR", ""))
    p.add_argument("--plan-data-dir", default=os.environ.get("S03_PLAN_DATA_DIR", ""))
    p.add_argument("--format", choices=["feather", "csv"], default="feather")
    p.add_argument("--out", type=Path, help="report：另存 Markdown")
    p.add_argument("--json", action="store_true")

    def command(a):
        now, dirs = L._now(), {"live": a.live_data_dir, "plan": a.plan_data_dir}
        try:
            with closing(connect(DB)) as con, con:
                if a.action == "due":
                    return emit({"ok": True, **due(con, a.kinds, dirs, a.format, now)}, True)
                if a.action == "record":
                    payload = json.loads(sys.stdin.read() or "{}", object_pairs_hook=L._unique)
                    return emit({"ok": True, **record(con, payload, dirs, a.format, now)}, True)
                r = report(con, a.kinds, dirs, a.format, now)
            md = markdown(r)
            if a.out:
                a.out.parent.mkdir(parents=True, exist_ok=True)
                a.out.write_text(md, "utf-8")
            need = [p["id"] for p in r["positions"] if attention(p)]
            return emit({"ok": True, **r, "attention": need, "markdown": md}, a.json, md)
        except (ValueError, OSError, sqlite3.Error, KeyError, TypeError) as e:
            return emit({"ok": False, "error": str(e)[:200] if isinstance(e, ValueError) else type(e).__name__}, True)

    p.set_defaults(fn=command)
