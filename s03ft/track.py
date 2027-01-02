"""s03ft track：策略研究员（v2.109）。每周日用新行情复查已有的主力因子还灵不灵，只出报告，不下单、不改策略。规格见 docs/TRACK.md。

  s03ft track run                                   每周一次：结算上周 → 记下这周的因子值 → 写周报并发送
  s03ft track report                                看最近一份周报
  s03ft track list                                  在跟踪哪些因子
  s03ft track add --factor 编号 --direction low|high --reason 理由    把新想法加进来，从下一个周日开始算
  s03ft track stop --factor 编号                    不再跟踪；占用的名额不退回

只算登记之后的新行情，不自动找新因子。数据写在 user_data/factor_track/。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import NormalDist, mean, stdev

from s03ft import ai

UTC = timezone.utc
WEEK = timedelta(days=7)
# 名称、因子库编号、说明沿用 AI 因子交易员；基准是 2026-12-24 因子基准报告的 7 天排序相关（样本内，到 2025-06-30）
BASELINE = {"haa_natr14": (0.124, 0.320), "gtja191_127": (0.093, 0.286), "alpha158_cord30": (0.073, 0.216), "haa_funding_rate": (0.040, 0.205)}
NAMES = {"low_vol": "低波动", "near_high": "接近高点", "vol_sync": "量价不同步", "low_funding": "资金费率低"}
RULES = {"_说明": "示例值，由开发者给出，没有经过数据验证。登记时写进 register.json，之后以那份为准",
         "pool": {"top": 30, "min_listed_days": 90, "turnover_days": 30},    # 和因子基准报告、AI 因子交易员相同
         "min_coins": 10, "min_cover": 0.8, "look_weeks": 52, "max_new": 6, "error": 0.05}
PROTECT = ("fwresearch/universe.py", "fwresearch/factors/*.py")              # 因子公式和币池规则：改了就不是同一个检验
MAX_TEXT = 400


class Paths:
    def __init__(self, home: Path):
        self.home, self.dir = home, home / "user_data" / "factor_track"
        self.register, self.weeks, self.results, self.reports = (self.dir / x for x in ("register.json", "weeks", "results", "reports"))


def _files(home: Path) -> dict:
    return {f.relative_to(home).as_posix(): hashlib.sha256(f.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            for g in PROTECT for f in sorted(home.glob(g))}


def _load(d: Path) -> list[dict]:
    return [json.loads(f.read_text("utf-8")) for f in sorted(d.glob("*.json"))]


def sunday(now: datetime) -> datetime:
    """最近一个周日 00:00 UTC。"""
    d = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return d - timedelta(days=(d.weekday() + 1) % 7)


# ------------------------------------------------------------------ 登记
def register(p: Paths, now: datetime) -> dict:
    """第一次运行时自动登记四个主力因子；以后只读。公式文件有改动就停。"""
    if not p.register.exists():
        # 规则都已写死，周日当天登记的从当天算起；平时登记的从下一个周日算起
        start = sunday(now) if now - sunday(now) <= timedelta(days=1) else now
        items = [{"factor": fid, "name": NAMES[n], "direction": "low", "note": note, "added": start.isoformat(timespec="seconds"), "stopped": None,
                  "baseline": dict(zip(("ic", "sd"), BASELINE[fid]))} for n, fid, note in ai.FACTORS]
        ai.write_json(p.register, {"registered": now.isoformat(timespec="seconds"), "rules": RULES, "files": _files(p.home), "items": items}, new=True)
    reg = json.loads(p.register.read_text("utf-8"))
    now_files = _files(p.home)
    diff = sorted(f for f in {*reg["files"], *now_files} if reg["files"].get(f) != now_files.get(f))
    if diff:
        raise RuntimeError(f"登记之后因子公式有改动，停止跟踪：{diff}。恢复原文件，或换一个新目录重新登记")
    return reg


def add(p: Paths, now: datetime, factor: str, direction: str, reason: str) -> dict:
    from fwresearch.factors import known

    reg, factor = register(p, now), factor.strip().lower()
    f = {x.id: x for x in known.library(["all"])}.get(factor)
    if not f:
        raise ValueError(f"因子库里没有 {factor}。因子库以外的想法先走 s03ft lab idea add")
    if set(f.columns) - {"open", "high", "low", "close", "volume", "funding"}:
        raise ValueError(f"{factor} 需要的数据这里没有：{f.columns}")
    if any(i["factor"] == factor for i in reg["items"]):
        raise ValueError(f"{factor} 已经登记过，不能重复登记或换方向")
    if sum(not i["baseline"] for i in reg["items"]) >= reg["rules"]["max_new"]:
        raise ValueError(f"新想法最多加 {reg['rules']['max_new']} 个（含已停止的）：加得越多，碰巧看起来有效的就越多")
    if direction not in ("low", "high") or not reason.strip():
        raise ValueError("要写 --direction low 或 high（哪一端预期更强）和 --reason")
    item = {"factor": factor, "name": factor, "direction": direction, "note": reason.strip()[:MAX_TEXT], "added": now.isoformat(timespec="seconds"),
            "stopped": None, "baseline": None}
    reg["items"].append(item)
    ai.write_json(p.register, reg)
    return item


def stop(p: Paths, now: datetime, factor: str) -> dict:
    reg = register(p, now)
    for i in reg["items"]:
        if i["factor"] == factor and not i["stopped"]:
            i["stopped"] = now.isoformat(timespec="seconds")
            ai.write_json(p.register, reg)
            return i
    raise ValueError(f"没有正在跟踪的 {factor}")


# ------------------------------------------------------------------ 行情
def _live(instruments: list) -> set[str]:
    return {x["instId"].split("-")[0] for x in instruments if x["instId"].endswith("-USDT-SWAP") and x["state"] == "live"}


def _funding_sum(coin: str, start: datetime, end: datetime) -> float | None:
    """[start, end) 之间结算的资金费率合计；OKX 一次最多给 400 条，每小时结算的币也够两周。取不全为 None。"""
    a, b = (int(t.timestamp() * 1000) for t in (start, end))
    rows = [(int(x["fundingTime"]), float(x["realizedRate"] or x["fundingRate"])) for x in
            ai.get("public/funding-rate-history", instId=f"{coin}-USDT-SWAP", limit=400)]
    if not rows or min(t for t, _ in rows) > a + 8 * 3_600_000:
        return None
    return sum(r for t, r in rows if a < t <= b)


def prices(p: Paths, reg: dict, as_of: datetime, old: list[str]) -> tuple[dict, list[str]]:
    """(每个币的日线, 候选币)。old 是还没结算的那几周的币：可能已经下架，取不到也继续。"""
    cfg = json.loads((p.home / "user_data" / "config-sim-okx.json").read_text("utf-8"))
    inst = ai.get("public/instruments", instType="SWAP")
    coins, live = ai.candidates(inst, cfg, as_of, reg["rules"]["pool"]["min_listed_days"]), _live(inst)
    todo = sorted({*coins, *old})
    got = dict(zip(todo, ai._each(lambda c: ai.candles(c, as_of, last_only=False), todo, 15)))
    frames = {c: f for c, f in got.items() if f is not None}
    lost = [c for c in todo if c in live and c not in frames]
    if set(lost) & set(old) or len(lost) > 0.05 * len(coins):
        raise RuntimeError(f"日线不齐：{lost}，稍后重试")
    return frames, coins


def factor_values(frames: dict, pool: list[str], ids: list[str], as_of: datetime) -> dict:
    """as_of 之前最后一根日线上的因子值：{因子: {币: 数值}}。"""
    import pandas as pd

    from fwresearch.factors import known, zoo

    lib = {f.id: f for f in known.library(["all"])}
    index = pd.date_range(end=pd.Timestamp(as_of) - pd.Timedelta(days=1), periods=300, freq="D")
    panel = {k: pd.DataFrame({c: frames[c][k] for c in pool}).reindex(index) for k in ("open", "high", "low", "close", "volume")}
    if any("funding" in lib[i].columns for i in ids):
        got = ai._each(lambda c: ai.funding(c, index), pool, 4)
        if any(x is None for x in got):
            raise RuntimeError("资金费率不齐，稍后重试")
        panel["funding"] = pd.DataFrame(dict(zip(pool, got)))
    out = {}
    for i in ids:
        v = zoo.compute(lib[i], panel).iloc[-1]
        out[i] = {c: float(x) for c, x in v.items() if math.isfinite(x)}
    return out


def _forward(frame, t0: datetime) -> tuple[float, bool] | None:
    """从 t0 持有 7 天的收益。中途下架的用最后一个收盘价，第二项为 True；没有 t0 的价格为 None。"""
    import pandas as pd

    if frame is None:
        return None
    a, b = pd.Timestamp(t0) - pd.Timedelta(days=1), pd.Timestamp(t0) + pd.Timedelta(days=6)
    c = frame["close"].loc[a:b].dropna()
    if not len(c) or c.index[0] != a:
        return None
    return float(c.iloc[-1] / c.iloc[0] - 1), c.index[-1] != b


def score(values: dict, fwd: dict, fund: dict, direction: str, rules: dict) -> dict | None:
    """一个因子一周的结果。ic：按预期方向排名和实际涨跌排名的相关；spread：预期最强的五分之一减最弱的五分之一，扣资金费率，不含手续费和滑点。"""
    import pandas as pd

    sign = 1 if direction == "high" else -1
    coins = sorted(set(values) & set(fwd))
    if len(coins) < rules["min_coins"]:
        return None
    v, r = sign * pd.Series({c: values[c] for c in coins}), pd.Series({c: fwd[c] for c in coins})
    if v.nunique() < 2 or r.nunique() < 2:
        return None
    k, order = max(1, round(len(coins) / 5)), v.sort_values(kind="stable").index
    top, low = order[-k:], order[:k]
    have = all(fund.get(c) is not None for c in (*top, *low))
    cost = (mean(fund[c] for c in top) - mean(fund[c] for c in low)) if have else 0.0
    return {"ic": round(float(v.rank().corr(r.rank())), 4), "coins": len(coins), "spread": round(float(r[top].mean() - r[low].mean()) - cost, 5),
            "spread_has_funding": have}


def settle(week: dict, frames: dict, reg: dict, get_fund=None) -> dict:
    t0 = datetime.fromisoformat(week["as_of"])
    got = {c: _forward(frames.get(c), t0) for c in week["pool"]}
    fwd = {c: x[0] for c, x in got.items() if x}
    out = {"as_of": week["as_of"], "to": (t0 + WEEK).isoformat(), "pool": len(week["pool"]), "missing": sorted(set(week["pool"]) - set(fwd)),
           "ended_early": sorted(c for c, x in got.items() if x and x[1]), "factors": {}, "btc": None, "pool_mean": None}
    btc = _forward(frames.get("BTC"), t0)
    out["btc"] = round(btc[0], 5) if btc else None
    if len(fwd) < reg["rules"]["min_cover"] * len(week["pool"]):
        return out | {"note": "取得到涨跌的币太少，这一周不计入"}
    coins = sorted(fwd)
    fund = dict(zip(coins, (get_fund or (lambda cs: ai._each(lambda c: _funding_sum(c, t0, t0 + WEEK), cs, 4)))(coins)))
    out["pool_mean"] = round(mean(fwd.values()), 5)
    way = {i["factor"]: i["direction"] for i in reg["items"]}
    out["factors"] = {f: score(v, fwd, fund, way[f], reg["rules"]) for f, v in week["values"].items()}
    return out


# ------------------------------------------------------------------ 判断
def standing(item: dict, results: list[dict], rules: dict) -> dict:
    """累计到现在的结果。每满 52 周才下一次结论，每次用掉一部分误判机会（第 k 次用 1/(k(k+1))，加起来不超过 1），所以平时看多少次周报都不影响结论。
    四个主力因子早有检验依据，各自的误判机会是 error；后来加的新想法合起来才是 error，平均分给 max_new 个名额。"""
    from fwresearch import stats

    hits = [(r["as_of"], r["factors"][item["factor"]]) for r in results if r["factors"].get(item["factor"])]
    x, base = [h["ic"] for _, h in hits], item["baseline"]
    out = {"factor": item["factor"], "name": item["name"], "weeks": len(x), "mean_ic": round(mean(x), 3) if x else None,
           "range": None, "right_weeks": sum(v > 0 for v in x), "baseline_ic": base and base["ic"], "last": None, "status": "观察中", "look": None,
           "stopped": bool(item["stopped"]), "mean_spread": round(mean(h["spread"] for _, h in hits), 5) if x else None}
    if hits and hits[-1][0] == results[-1]["as_of"]:
        out["last"] = hits[-1][1]
    if len(x) >= 5:
        half = 1.645 * stdev(x) / math.sqrt(len(x))
        out["range"] = [round(mean(x) - half, 3), round(mean(x) + half, 3)]
    k = len(x) // rules["look_weeks"]
    share = rules["error"] / (1 if base else rules["max_new"])
    if base:                                                             # 真和基准一样强时，大约多少周才看得出来（八成把握）
        z, j = NormalDist().inv_cdf, 1
        while j * rules["look_weeks"] < ((z(1 - share / (j * (j + 1))) + z(0.8)) * base["sd"] / base["ic"]) ** 2:
            j += 1
        out["weeks_needed"] = j * rules["look_weeks"]
    if k:                                                                # 只用到这次判断那一周为止的数据
        y, alpha = x[:k * rules["look_weeks"]], share / (k * (k + 1))
        good = stats.sign_flip_test(y, n_perm=50_000)["p_value"] <= alpha
        weak = bool(base) and stats.sign_flip_test([base["ic"] - v for v in y], n_perm=50_000)["p_value"] <= alpha
        out["look"] = k
        out["status"] = "，但".join(t for t, hit in (("仍有效", good), ("明显比基准弱", weak)) if hit) or "分不出"
    return out


# ------------------------------------------------------------------ 周报
def _pct(x) -> str:
    return "无数据" if x is None else f"{round(100 * x, 1) + 0.0:+.1f}%"


def _ic(x) -> str:
    return "无数据" if x is None else f"{round(x, 2) + 0.0:+.2f}"


def render(now: datetime, as_of: datetime, rows: list[dict], result: dict | None, comment: str | None, rules: dict) -> str:
    out = [f"# 策略研究员周报　{as_of:%Y-%m-%d}", ""]
    if result is None:
        out += ["已记下这周的因子值，下周日出第一份结果。", ""]
    else:
        t0 = datetime.fromisoformat(result["as_of"])
        out += [f"{t0:%m-%d} 到 {t0 + WEEK:%m-%d}（UTC）：BTC {_pct(result['btc'])}，币池 {result['pool']} 个币平均 {_pct(result['pool_mean'])}。"]
        out += [f"注意：{result['note']}。"] if result.get("note") else []
        out += [f"中途下架，按最后价格算：{'、'.join(result['ended_early'])}。"] if result["ended_early"] else []
        out += [f"取不到价格，没有计入：{'、'.join(result['missing'])}。"] if result["missing"] else []
        out += ["", "| 因子 | 上周 | 上周强弱差 | 累计平均 | 以前的基准 | 结论 |", "|---|---|---|---|---|---|"]
        for r in rows:
            last = r["last"] or {}
            gap = _pct(last.get("spread")) + ("" if last.get("spread_has_funding", True) else "（未扣资金费率）") + (f"，平均 {_pct(r['mean_spread'])}" if r["weeks"] > 1 else "")
            total = "无数据" if r["mean_ic"] is None else f"{_ic(r['mean_ic'])}（{r['weeks']} 周" + (f"，{_ic(r['range'][0])} 到 {_ic(r['range'][1])}" if r["range"] else "") + "）"
            state = r["status"] + (f"，第 {r['look'] * rules['look_weeks']} 周判断" if r["look"] else "") + ("，已停止跟踪" if r["stopped"] else "")
            out.append(f"| {r['name']} | {_ic(last.get('ic'))} | {gap} | {total} "
                       f"| {_ic(r['baseline_ic']) if r['baseline_ic'] is not None else '没有'} | {state} |")
        out.append("")
        if comment:
            out += ["**研究员的说明**（模型写的，数字已和上表核对）", "", comment, ""]
    need = "、".join(f"{r['name']} {r['weeks_needed'] / 52:g} 年" for r in rows if r.get("weeks_needed") and not r["stopped"])
    out += ["怎么看：", "",
            "- 数字是排序相关。1 表示涨跌完全照预期排，0 表示没有关系，负数表示反过来。一周的数字起伏很大，不要只看一周；满 5 周后括号里给出累计平均的九成范围。",
            f"- 每满 {rules['look_weeks']} 周才下一次结论。" + (f"就算还和以前一样强，大约也要这么久才能确认：{need}。" if need else ""),
            "- 强弱差是预期最强的五分之一减去最弱的五分之一，没有扣手续费和滑点。",
            "- 只出报告，不改任何策略，也不构成开仓依据。", ""]
    return "\n".join(out)


def _numbers(text: str) -> set[str]:
    return {t.lstrip("0") or "0" for t in re.findall(r"\d+(?:\.\d+)?", text)}


def check_comment(got, wake: str, shown: str) -> str:
    """说明里的每个数字都要在周报里出现过，否则整段不用。"""
    if not isinstance(got, dict) or set(got) != {"wake_id", "text"} or got["wake_id"] != wake or not isinstance(got["text"], str):
        raise ValueError("字段或编号不对")
    text = " ".join(got["text"].split())
    if not 10 <= len(text) <= MAX_TEXT:
        raise ValueError(f"说明要在 10 到 {MAX_TEXT} 字之间")
    extra = _numbers(text) - _numbers(shown)
    if extra:
        raise ValueError(f"说明里有周报没有的数字：{sorted(extra)}")
    return text


def ask(home: Path, body: dict) -> dict:
    """请研究员写几句说明（没有任何工具）。用什么模型由 agent 自己决定。"""
    env = {**os.environ, "S03_ROLES_DIR": str(home / "deploy" / "hermes" / "roles"), "S03_HERMES_WORKDIR": str(home / "deploy" / "hermes"), "S03_HERMES_TIMEOUT_S": "900"}
    r = subprocess.run([sys.executable, str(home / "deploy" / "bin" / "s03-hermes-wake"), "s03-research-weekly", "weekly"],
                       input=json.dumps(body, ensure_ascii=False, allow_nan=False), capture_output=True, text=True, timeout=1200, env=env)
    lines = (r.stdout or "").strip().splitlines()
    if r.returncode or not lines:
        raise ValueError(f"研究员没有返回有效结果（退出码 {r.returncode}）：{' '.join(lines[-1:])[:200]}")
    return json.loads(lines[-1])


def deliver(text: str) -> None:
    target = os.environ.get("S03_HERMES_DELIVER", "").strip()
    if not target:
        return
    bin_, profile = os.environ.get("S03_HERMES_BIN", "").strip() or "hermes", os.environ.get("S03_HERMES_PROFILE", "").strip()
    try:
        r = subprocess.run([bin_, *(("-p", profile) if profile else ()), "send", "--to", target, f"[S03 · 策略研究员]\n{text[:3500]}"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode:
            print(f"hermes send 失败（退出码 {r.returncode}），报告已存盘", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"hermes send 失败：{type(e).__name__}，报告已存盘", file=sys.stderr)


# ------------------------------------------------------------------ 每周一次
def cmd_run(home: Path, now: datetime | None = None, asker=ask, send=deliver) -> dict:
    p, now = Paths(home), now or datetime.now(UTC)
    as_of = sunday(now)
    day, out = f"{as_of:%Y-%m-%d}", p.reports / f"{as_of:%Y-%m-%d}.md"
    if out.exists():
        return {"ok": True, "day": day, "status": "exists", "file": str(out)}
    reg = register(p, now)
    items = [i["factor"] for i in reg["items"] if not i["stopped"] and datetime.fromisoformat(i["added"]) <= as_of]
    done = {r["as_of"] for r in _load(p.results)}
    due = [w for w in _load(p.weeks) if w["as_of"] not in done and datetime.fromisoformat(w["as_of"]) + WEEK <= as_of]
    if not items and not due:
        return {"ok": True, "day": day, "status": "waiting"}
    frames, coins = prices(p, reg, as_of, sorted({"BTC", *(c for w in due for c in w["pool"])}))
    for w in due:                                                        # 错过的周也按原来的起止日期补算
        ai.write_json(p.results / f"{w['as_of'][:10]}.json", settle(w, frames, reg), new=True)
    if items and not (p.weeks / f"{day}.json").exists():
        fresh = {c: f for c, f in frames.items() if c in coins and (as_of - f.index[-1].to_pydatetime()) == timedelta(days=1)}
        pool = ai.members(fresh, reg["rules"])
        ai.write_json(p.weeks / f"{day}.json", {"as_of": as_of.isoformat(), "created": now.isoformat(timespec="seconds"), "pool": pool,
                                                "values": factor_values(fresh, pool, items, as_of)}, new=True)
    results = _load(p.results)
    last = results[-1] if results else None
    rows = [standing(i, results, reg["rules"]) for i in reg["items"]]
    text, comment, error = render(now, as_of, rows, last, None, reg["rules"]), None, None
    if last:
        wake = f"track{day.replace('-', '')}"
        try:
            comment = check_comment(asker(home, {"mode": "weekly", "wake_id": wake, "report": text, "factors": [
                {"name": i["name"], "note": i["note"]} for i in reg["items"] if not i["stopped"]]}), wake, text)
            text = render(now, as_of, rows, last, comment, reg["rules"])
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            error = str(e)[:300]                                         # 说明写不出来不影响周报
            print(f"没有研究员的说明：{error}", file=sys.stderr)
    p.reports.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    tmp.write_text(text, "utf-8")
    tmp.rename(out)
    send(text)
    return {"ok": True, "day": day, "status": "ok", "settled": [w["as_of"][:10] for w in due], "factors": rows, "comment": bool(comment), "comment_error": error,
            "file": str(out)}


def cmd_track(a, home: Path, emit) -> int:
    p, now = Paths(home), datetime.now(UTC)
    try:
        if a.sub == "run":
            r = cmd_run(home)
            return emit(r, a.json, "这周没有要算的因子，从下一个周日开始" if r["status"] == "waiting" else
                        f"{r['day']} 的周报{'已经有了' if r['status'] == 'exists' else '已写好'}：{r['file']}")
        if a.sub == "report":
            files = sorted(p.reports.glob("*.md"))
            if not files:
                raise RuntimeError("还没有周报")
            text = files[-1].read_text("utf-8")
            return emit({"ok": True, "file": str(files[-1]), "markdown": text}, a.json, text)
        if a.sub == "list":
            if not p.register.exists():
                raise RuntimeError("还没有登记，第一次 run 时自动登记")
            reg = json.loads(p.register.read_text("utf-8"))
            return emit({"ok": True, **{k: reg[k] for k in ("registered", "rules", "items")}}, a.json, "\n".join(
                f"{i['name']}（{i['factor']}）：{'低' if i['direction'] == 'low' else '高'}的预期更强，{i['added'][:10]} 登记{'，已停止' if i['stopped'] else ''}" for i in reg["items"]))
        if not a.factor:
            print("要写 --factor", file=sys.stderr)
            return 2
        if a.sub == "add":
            r = add(p, now, a.factor, a.direction or "", a.reason or "")
            return emit({"ok": True, **r}, a.json, f"已登记 {r['factor']}，从下一个周日开始算")
        r = stop(p, now, a.factor)
        return emit({"ok": True, **r}, a.json, f"不再跟踪 {r['factor']}；以前的结果保留")
    except (RuntimeError, OSError, ValueError) as e:
        print(str(e), file=sys.stderr)
        return 1


def add_parser(sub, emit) -> None:
    from s03ft.cli import HOME

    p = sub.add_parser("track", help="策略研究员：每周用新行情复查主力因子还灵不灵（只出报告）")
    p.add_argument("sub", choices=["run", "report", "list", "add", "stop"])
    p.add_argument("--factor", help="因子库编号")
    p.add_argument("--direction", choices=["low", "high"], help="add：哪一端预期更强")
    p.add_argument("--reason", help="add：为什么认为它有效")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=lambda a: cmd_track(a, HOME, emit))
