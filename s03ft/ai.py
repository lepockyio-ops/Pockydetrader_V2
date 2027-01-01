"""s03ft ai：AI 因子交易员（v2.106，只用于本地模拟盘）。规格见 docs/AI_FACTOR.md。

  s03ft ai check                         只读：取公开行情，打印今天的因子表；不问 LLM，不写文件
  s03ft ai run                           每天日线收盘后：因子表 → 问 LLM 3 次 → 取多数 → 写当天的决定
  s03ft ai register --start 日期 --model 模型名   登记正式测试（只能一次），之后规则和代码不能改
  s03ft ai report                        进度；满期后给出唯一一次判断

本模块只读公开行情，不下单。决定写进 user_data/ai_factor/days/<日期>.json，由模拟盘策略 AgentFactor 读取，
仓位金额、风险上限、止损和总开关都由框架执行。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://www.okx.com/api/v5/"
DAY_MS = 86_400_000
UTC = timezone.utc
VOTE_KEYS = {"wake_id", "market", "scores", "open", "close"}
OPEN_KEYS = {"coin", "side", "size", "stop_pct", "reason"}
MAX_REASON = 300
# 登记时冻结的文件：改动任何一个都算新实验
FROZEN = ("user_data/ai-factor.json", "user_data/ai-factor-rules.json", "user_data/strategies/AgentFactor.py", "s03ft/ai.py", "s03ft/ai_eval.py",
          "deploy/hermes/roles/s03-factor-trader.md", "deploy/bin/s03-hermes-wake", "fwresearch/factors/known.py", "fwresearch/factors/zoo.py")
# 每天给 LLM 的因子：（名称, 因子库编号, 说明）。全部是“低的更强”，来自 2026-12-24 因子基准报告（样本内，未用新数据验证）
FACTORS = (("low_vol", "haa_natr14", "低波动：过去 14 天日均波幅小的币，之后 7 天和 30 天偏强"),
           ("near_high", "gtja191_127", "接近高点：过去 12 天离 12 天高点跌得浅的币，之后偏强；和低波动高度相关"),
           ("vol_sync", "alpha158_cord30", "量价不同步：过去 30 天涨跌和成交量变化同步度低的币偏强；7 天效果很弱"),
           ("low_funding", "haa_funding_rate", "资金费率低：当天资金费率低的币偏强；30 天不显著"))


class Paths:
    def __init__(self, home: Path):
        ud = home / "user_data"
        self.home, self.dir, self.pairs = home, ud / "ai_factor", ud / "pairs" / "ai-factor.json"
        self.days, self.register, self.result, self.log = self.dir / "days", self.dir / "register.json", self.dir / "result.json", self.dir / "log.jsonl"
        self.db, self.config = ud / "tradesv3.ai-factor.dryrun.sqlite", ud / "ai-factor.json"

    def rules(self) -> dict:
        return json.loads((self.home / "user_data" / "ai-factor-rules.json").read_text("utf-8"))


def write_json(path: Path, body, new: bool = False) -> None:
    """先写临时文件再改名；new = True 时不覆盖已有文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1, allow_nan=False), "utf-8")
    try:
        if new:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def sha(body) -> str:
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def frozen(home: Path) -> dict:
    return {f: hashlib.sha256((home / f).read_bytes().replace(b"\r\n", b"\n")).hexdigest() for f in FROZEN}


# ------------------------------------------------------------------ 公开行情（OKX，不需要密钥）
def get(path: str, tries: int = 4, **q) -> list:
    url = API + path + "?" + urllib.parse.urlencode(q)
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                d = json.load(r)
            if d.get("code") == "0":
                return d["data"]
            err = RuntimeError(f"OKX 返回 {d.get('code')}：{d.get('msg')}")
        except (OSError, ValueError) as e:
            err = e
        time.sleep(1 + 2 * i)
    raise RuntimeError(f"取不到 OKX 行情 {path}：{err}")


def candidates(instruments: list, cfg: dict, as_of: datetime, min_days: int) -> list[str]:
    """OKX 的 USDT 加密永续（instCategory = 1），去掉稳定币、模拟配置黑名单里的品种和上市不满的。"""
    from fwresearch.universe import crypto_candidates

    black = [re.compile(x) for x in (cfg.get("exchange") or {}).get("pair_blacklist") or []]
    old = (as_of - timedelta(days=min_days)).timestamp() * 1000
    coins = [x["instId"].split("-")[0] for x in instruments
             if x["instId"].endswith("-USDT-SWAP") and x.get("instCategory") == "1" and x["state"] == "live" and int(x["listTime"] or 0) <= old]
    return sorted(c for c in crypto_candidates(coins)[0] if not any(r.fullmatch(f"{c}/USDT:USDT") for r in black))


def candles(coin: str, as_of: datetime, last_only: bool = True):
    """最近约 300 根已收盘日线（UTC）。last_only：最后一根不是 as_of 前一天的返回 None（停牌或数据没到）。"""
    import pandas as pd

    rows = [r for r in get("market/candles", instId=f"{coin}-USDT-SWAP", bar="1Dutc", limit=300)
            if r[8] == "1" and int(r[0]) < as_of.timestamp() * 1000]
    if not rows or (last_only and int(rows[0][0]) != int(as_of.timestamp() * 1000) - DAY_MS):
        return None
    df = pd.DataFrame([[int(r[0]), *map(float, (*r[1:5], r[6]))] for r in reversed(rows)], columns=["t", "open", "high", "low", "close", "volume"])
    return df.set_index(pd.to_datetime(df.pop("t"), unit="ms", utc=True))


def funding(coin: str, index):
    import pandas as pd

    from fwresearch.data import _align_funding

    d = get("public/funding-rate-history", instId=f"{coin}-USDT-SWAP", limit=100)
    s = pd.Series({pd.Timestamp(int(x["fundingTime"]), unit="ms", tz="UTC"): float(x["realizedRate"] or x["fundingRate"]) for x in d}, dtype=float)
    return _align_funding(s.sort_index(), index, "1d") if len(s) else pd.Series(float("nan"), index=index)


def _each(fn, items: list, per_sec: float) -> list:
    """并发取数，每秒最多发出 per_sec 个（OKX：日线每 2 秒 40 次，资金费率每 2 秒 10 次）。取不到的为 None。"""
    def one(x):
        try:
            return fn(x)
        except RuntimeError:
            return None

    with ThreadPoolExecutor(8) as ex:
        jobs = []
        for x in items:
            jobs.append(ex.submit(one, x))
            time.sleep(1 / per_sec)
        return [j.result() for j in jobs]


# ------------------------------------------------------------------ 因子表
def members(frames: dict, rules: dict) -> list[str]:
    """每月初按过去 30 天成交额取前 30 个，和因子检验时的币池规则相同。"""
    import pandas as pd

    from fwresearch.universe import liquidity_membership

    p = rules["pool"]
    close, vol = (pd.DataFrame({c: f[k] for c, f in frames.items()}) for k in ("close", "volume"))
    m = liquidity_membership(close, vol, p["top"], p["min_listed_days"], p["turnover_days"]).iloc[-1]
    return sorted(m.index[m])


def table(frames: dict, fund: dict, pool: list[str], held: list[str]) -> dict:
    """每个币一行：原始数值 + 四个因子在币池内的百分位（100 = 历史上偏强的一端）+ 等权总分。"""
    import numpy as np
    import pandas as pd

    from fwresearch.factors import known, zoo

    coins = sorted({*pool, *held})
    panel = {k: pd.DataFrame({c: frames[c][k] for c in coins}) for k in ("open", "high", "low", "close", "volume")}
    panel["funding"] = pd.DataFrame(fund)[coins]
    lib = {f.id: f for f in known.library(["all"])}
    c, rank = panel["close"], {}
    for name, fid, _ in FACTORS:
        v = zoo.compute(lib[fid], panel).iloc[-1]
        ref = np.sort(v[pool].dropna().to_numpy())
        rank[name] = {k: None if pd.isna(x) or not len(ref) else
                      round(100 * (1 - (np.searchsorted(ref, x, "left") + np.searchsorted(ref, x, "right")) / 2 / len(ref))) for k, x in v.items()}
    ret = lambda n: c.iloc[-1] / c.shift(n).iloc[-1] - 1  # noqa: E731
    hi, lo = panel["high"].rolling(20).max().iloc[-1], panel["low"].rolling(20).min().iloc[-1]
    natr = zoo.compute(lib["haa_natr14"], panel).iloc[-1]
    turn = c * panel["volume"]
    cols = {"ret_1d": 100 * ret(1), "ret_7d": 100 * ret(7), "ret_30d": 100 * ret(30), "atr_pct": natr, "below_high20": 100 * (c.iloc[-1] / hi - 1),
            "above_low20": 100 * (c.iloc[-1] / lo - 1), "vs_sma50": 100 * (c.iloc[-1] / c.rolling(50).mean().iloc[-1] - 1),
            "turnover_5d_vs_30d": turn.tail(5).mean() / turn.tail(30).mean(), "funding_7d_pct": 100 * panel["funding"].tail(7).sum(min_count=1)}
    num = lambda x, n=2: None if x is None or pd.isna(x) else round(float(x), n)  # noqa: E731
    rows = []
    for k in coins:
        f = {n: rank[n][k] for n, _, _ in FACTORS}
        ok = [x for x in f.values() if x is not None]
        rows.append({"coin": k, "in_pool": k in pool, "price": float(f"{c[k].iloc[-1]:.6g}"), **{n: num(v[k], 3 if n.startswith("funding") else 2) for n, v in cols.items()},
                     "factors": f, "total": round(sum(ok) / len(ok), 1) if ok else None})
    rows.sort(key=lambda r: (-(r["total"] or 0), r["coin"]))
    inp = [r for r in rows if r["in_pool"]]
    btc = frames["BTC"]["close"]
    market = {"btc_ret_7d": num(100 * (btc.iloc[-1] / btc.iloc[-8] - 1)), "btc_ret_30d": num(100 * (btc.iloc[-1] / btc.iloc[-31] - 1)),
              "btc_vs_sma50": num(100 * (btc.iloc[-1] / btc.tail(50).mean() - 1)), "btc_vs_sma200": num(100 * (btc.iloc[-1] / btc.tail(200).mean() - 1)),
              "pool_above_sma50_pct": num(100 * sum((r["vs_sma50"] or 0) > 0 for r in inp) / len(inp), 0),
              "pool_median_ret_7d": num(statistics.median([r["ret_7d"] for r in inp if r["ret_7d"] is not None]))}
    return {"market": market, "coins": rows}


def collect(home: Path, rules: dict, as_of: datetime, held: list[str], log=lambda *_: None) -> dict:
    """取行情并算因子表。BTC 或超过 5% 的候选币取不到时报错，当天稍后重试。"""
    cfg = json.loads((home / "user_data" / "config-sim-okx.json").read_text("utf-8"))
    coins = candidates(get("public/instruments", instType="SWAP"), cfg, as_of, rules["pool"]["min_listed_days"])
    todo = sorted({*coins, *held, "BTC"})
    log(f"取 {len(todo)} 个品种的日线")
    frames = {c: f for c, f in zip(todo, _each(lambda c: candles(c, as_of), todo, 15)) if f is not None}
    bad = sorted(set(todo) - set(frames))
    lost = sorted(set(bad) & {"BTC", *held})
    if lost or len(bad) > 0.05 * len(coins):
        raise RuntimeError(f"日线不齐：{lost or bad}，稍后重试")
    pool = members({c: f for c, f in frames.items() if c in coins}, rules)
    need = sorted({*pool, *held})
    fund = dict(zip(need, _each(lambda c: funding(c, frames["BTC"].index), need, 4)))
    if any(f is None for f in fund.values()):
        raise RuntimeError("资金费率不齐，稍后重试")
    return {"pool": pool, "no_data": bad, **table({c: f.reindex(frames["BTC"].index) for c, f in frames.items()}, fund, pool, held)}


# ------------------------------------------------------------------ 模拟盘的持仓（只读）
def trades(db: Path) -> list[dict]:
    """模拟盘交易库里的交易。没有库 = 还没启动过。"""
    if not db.exists():
        return []
    with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)) as c:
        c.row_factory = sqlite3.Row
        rows = [dict(r) for r in c.execute("select pair, is_short, is_open, open_date, close_date, open_rate, close_rate, amount, stop_loss, "
                                           "close_profit_abs, realized_profit, funding_fees, fee_open, fee_close, exit_reason, enter_tag from trades "
                                           "where enter_tag like '%|u=ai-%' and amount > 0 order by open_date")]
    utc = lambda s: None if s is None else datetime.fromisoformat(str(s)).replace(tzinfo=UTC)  # noqa: E731
    out = []
    for r in rows:
        stop = re.search(r"[:|]s=([0-9.eE+-]+)", r["enter_tag"])
        r |= {"coin": r["pair"].split("/")[0], "side": -1 if r["is_short"] else 1, "open_date": utc(r["open_date"]), "close_date": utc(r["close_date"]),
              "id": r["enter_tag"].rsplit("|u=", 1)[1]}
        r["risk"] = abs(r["open_rate"] - float(stop[1])) * r["amount"] if stop else None
        out.append(r)
    return out


def book(p: Paths, as_of: datetime, prices: dict) -> tuple[list[dict], list[dict]]:
    """给 LLM 看的当前持仓（含当初的理由）和最近 30 天已平仓的结果。"""
    held, done = [], []
    for t in trades(p.db):
        day = _day(p, t["id"])
        why = next((o["reasons"][0] for o in (day or {}).get("open", []) if o["id"] == t["id"]), None)
        row = {"coin": t["coin"], "side": "long" if t["side"] > 0 else "short", "opened": t["open_date"].strftime("%Y-%m-%d"), "entry_reason": why}
        if t["is_open"]:
            px = prices.get(t["coin"])
            pnl = None if px is None else t["side"] * (px - t["open_rate"]) * t["amount"]
            held.append({**row, "days_held": round((as_of - t["open_date"]).total_seconds() / 86400, 1), "entry_price": t["open_rate"], "stop_price": t["stop_loss"],
                         "pnl_pct": None if px is None else round(100 * t["side"] * (px / t["open_rate"] - 1), 2),
                         "pnl_r": None if pnl is None or not t["risk"] else round(pnl / t["risk"], 2)})
        elif as_of - t["close_date"] <= timedelta(days=30):
            done.append({**row, "closed": t["close_date"].strftime("%Y-%m-%d"), "exit": t["exit_reason"],
                         "result_r": round(t["close_profit_abs"] / t["risk"], 2) if t["risk"] else None})
    return held, done[-20:]


def _day(p: Paths, tag: str) -> dict | None:
    m = re.fullmatch(r"ai-(\d{8})-.+", tag)
    f = p.days / f"{m[1][:4]}-{m[1][4:6]}-{m[1][6:]}.json" if m else None
    return json.loads(f.read_text("utf-8")) if f and f.exists() else None


# ------------------------------------------------------------------ 问 LLM、核对、取多数
def _num(x, lo, hi) -> float:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not lo <= x <= hi:
        raise ValueError
    return float(x)


def check_vote(v, wake: str, coins: list[str], held: dict, rules: dict) -> dict:
    """整份格式或打分不合格：抛 ValueError，这一票作废。单条开平仓不合格：只去掉那一条并记下原因。"""
    if not isinstance(v, dict) or set(v) != VOTE_KEYS or v["wake_id"] != wake:
        raise ValueError("字段或编号不对")
    if not isinstance(v["scores"], dict) or set(v["scores"]) != set(coins):
        raise ValueError("打分的币和因子表不一致")
    try:
        scores = {c: _num(x, -100, 100) for c, x in v["scores"].items()}
    except ValueError:
        raise ValueError("打分必须是 -100 到 100 的数字") from None
    if not isinstance(v["open"], list) or not isinstance(v["close"], list) or not isinstance(v["market"], str):
        raise ValueError("open / close 必须是列表，market 必须是文字")
    b, out, seen = rules["bounds"], {"scores": scores, "open": [], "close": [], "dropped": [], "market": v["market"][:MAX_REASON]}, set()
    for o in v["open"]:
        try:
            c, side = o["coin"], {"long": 1, "short": -1}[o["side"]]
            if set(o) != OPEN_KEYS or c not in coins or c in held or c in seen or not isinstance(o["reason"], str) or not o["reason"].strip() or scores[c] * side <= 0:
                raise ValueError
            out["open"].append({"coin": c, "side": side, "size": _num(o["size"], *b["size"]), "stop_pct": _num(o["stop_pct"], *b["stop_pct"]),
                                "reason": o["reason"][:MAX_REASON]})
            seen.add(c)
        except (KeyError, TypeError, ValueError):
            out["dropped"].append(o)
    for o in v["close"]:
        if (isinstance(o, dict) and set(o) == {"coin", "reason"} and o["coin"] in held and isinstance(o["reason"], str) and o["reason"].strip()
                and o["coin"] not in {x["coin"] for x in out["close"]}):
            out["close"].append({"coin": o["coin"], "reason": o["reason"][:MAX_REASON]})
        else:
            out["dropped"].append(o)
    return out


def merge(votes: list[dict], day: str, rules: dict) -> dict:
    """打分取中位数；同一个币同一方向至少 need 票才开仓，大小和止损取这几票的中位数；平仓同样要 need 票。"""
    need, mid = rules["votes"]["need"], statistics.median
    scores = {c: round(mid(v["scores"][c] for v in votes), 1) for c in votes[0]["scores"]}
    opens, closes = {}, {}
    for v in votes:
        for o in v["open"]:
            opens.setdefault((o["coin"], o["side"]), []).append(o)
        for o in v["close"]:
            closes.setdefault(o["coin"], []).append(o["reason"])
    out = [{"id": f"ai-{day.replace('-', '')}-{c}-{'L' if s > 0 else 'S'}", "coin": c, "pair": f"{c}/USDT:USDT", "side": s, "score": scores[c], "votes": len(x),
            "size": mid(o["size"] for o in x), "stop_pct": mid(o["stop_pct"] for o in x), "reasons": [o["reason"] for o in x]}
           for (c, s), x in opens.items() if len(x) >= need]
    out.sort(key=lambda o: (-o["votes"], -abs(o["score"]), o["coin"]))
    for i, o in enumerate(out):
        o["priority"] = len(out) - i                              # 名额不够时，框架按这个先后分配
    return {"scores": scores, "open": out, "close": [{"coin": c, "pair": f"{c}/USDT:USDT", "reasons": r} for c, r in sorted(closes.items()) if len(r) >= need]}


def ask(home: Path, body: dict) -> dict:
    """问一次 LLM。默认经 Hermes（只开 delegation，没有命令工具）；S03_AI_WAKE 可换成任何从标准输入读 JSON、输出 JSON 的程序。"""
    # 固定用本目录的角色说明（登记时冻结的那份），不受 hermes.env 里的目录影响
    env = {**os.environ, "S03_ROLES_DIR": str(home / "deploy" / "hermes" / "roles"), "S03_HERMES_WORKDIR": str(home / "deploy" / "hermes"), "S03_HERMES_TIMEOUT_S": "1200"}
    wake = env.get("S03_AI_WAKE", "").strip() or str(home / "deploy" / "bin" / "s03-hermes-wake")
    r = subprocess.run([sys.executable, wake, "s03-factor-trader", "daily"], input=json.dumps(body, ensure_ascii=False, allow_nan=False),
                       capture_output=True, text=True, timeout=1500, env=env)
    lines = (r.stdout or "").strip().splitlines()
    if r.returncode or not lines:
        raise ValueError(f"LLM 没有返回有效结果（退出码 {r.returncode}）：{' '.join(lines[-1:])[:200]}")
    return json.loads(lines[-1])


def prompt_body(t: dict, held: list, done: list, rules: dict, as_of: datetime) -> dict:
    s, b = rules["style"], rules["bounds"]
    return {"mode": "daily", "as_of": as_of.isoformat(), "style": {k: s[k] for k in ("name", "hold_days", "text")},
            "bounds": {"size": b["size"], "stop_pct": b["stop_pct"], "max_open": b["max_open"]},
            "factor_notes": {n: d for n, _, d in FACTORS}, "market": t["market"], "coins": t["coins"], "positions": held, "recent_closed": done}


# ------------------------------------------------------------------ 每天一次
def registration(p: Paths) -> dict | None:
    return json.loads(p.register.read_text("utf-8")) if p.register.exists() else None


def changed(p: Paths, reg: dict | None) -> list[str]:
    now = frozen(p.home)
    return [f for f, h in (reg or {}).get("files", {}).items() if now.get(f) != h]


def cmd_run(home: Path, now: datetime | None = None, asker=ask) -> dict:
    p, clock = Paths(home), (lambda: now or datetime.now(UTC))
    rules, as_of = p.rules(), clock().replace(hour=0, minute=0, second=0, microsecond=0)
    day, end = as_of.strftime("%Y-%m-%d"), as_of + timedelta(minutes=rules["window_min"])
    if (p.days / f"{day}.json").exists():
        return {"ok": True, "day": day, "status": "exists"}
    if clock() >= end:
        raise RuntimeError(f"{day} 已过有效时间（收盘后 {rules['window_min']} 分钟），今天不做")
    reg = registration(p)
    diff = changed(p, reg)
    if diff:
        raise RuntimeError(f"登记之后这些文件有改动，停止决策：{diff}。恢复原文件，或作为新实验重新登记")
    open_now = sorted({t["coin"] for t in trades(p.db) if t["is_open"]})
    t = collect(home, rules, as_of, open_now, log=lambda m: print(m, file=sys.stderr))
    held, done = book(p, as_of, {r["coin"]: r["price"] for r in t["coins"]})
    body = prompt_body(t, held, done, rules, as_of)
    coins, votes, good = [r["coin"] for r in t["coins"]], [], []
    for i in range(rules["votes"]["ask"]):
        wake = f"ai{day.replace('-', '')}v{i + 1}"
        rows = list(body["coins"])
        random.Random(wake).shuffle(rows)                         # 每次打乱币的先后，避免偏向排在前面的
        try:
            raw = asker(home, {**body, "wake_id": wake, "coins": rows})
            v = check_vote(raw, wake, coins, {h["coin"]: h for h in held}, rules)
            good.append(v)
            votes.append({"ok": True, **v})
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            votes.append({"ok": False, "error": str(e)[:300]})
        print(f"第 {i + 1} 次：{'有效' if votes[-1]['ok'] else votes[-1]['error']}", file=sys.stderr)
    row = {"at": clock().isoformat(), "day": day, "valid": len(good), "errors": [v["error"] for v in votes if not v["ok"]]}
    p.dir.mkdir(parents=True, exist_ok=True)
    with p.log.open("a", encoding="utf-8") as h:
        h.write(json.dumps(row, ensure_ascii=False) + "\n")
    if len(good) < rules["votes"]["need"]:
        raise RuntimeError(f"有效回答只有 {len(good)} 次，不做决定；有效时间内可以重试：{row['errors']}")
    if clock() >= end:
        raise RuntimeError("问完时已过有效时间，今天不做")
    trial = reg is None or not reg["start"] <= day < reg["end"]
    out = {"day": day, "as_of": as_of.isoformat(), "until": end.isoformat(), "created": clock().isoformat(), "trial": trial, "model": (reg or {}).get("model"), "register_sha256": sha(reg) if reg else None,
           "input_sha256": sha(body), "input": body, "pool": t["pool"], "no_data": t["no_data"], "votes": votes, **merge(good, day, rules)}
    keep = sorted({"BTC/USDT:USDT", *(o["pair"] for o in out["open"]), *(f"{c}/USDT:USDT" for c in open_now)})
    write_json(p.pairs, {"pairs": keep})
    write_json(p.days / f"{day}.json", out, new=True)
    return {"ok": True, "day": day, "status": "trial" if trial else "ok", "valid_votes": len(good), "open": out["open"], "close": out["close"]}


def cmd_register(home: Path, start: str, model: str, now: datetime | None = None) -> dict:
    p, now = Paths(home), now or datetime.now(UTC)
    if p.register.exists():
        raise RuntimeError(f"已经登记过：{p.register}。换规则、模型或代码要在新目录作为新实验登记")
    s = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
    if s <= now:
        raise RuntimeError("开始日期必须是以后的日期（UTC），不能补登记")
    if not model.strip():
        raise RuntimeError("要写明模型的完整名称和版本")
    rules = p.rules()
    reg = {"start": start, "end": (s + timedelta(weeks=rules["judge"]["weeks"])).strftime("%Y-%m-%d"), "model": model.strip(), "registered": now.isoformat(),
           "rules": rules, "files": frozen(home)}
    write_json(p.register, reg, new=True)
    return {"ok": True, **{k: reg[k] for k in ("start", "end", "model")}, "file": str(p.register)}


def cmd_check(home: Path, now: datetime | None = None) -> dict:
    p, now = Paths(home), now or datetime.now(UTC)
    as_of = now.replace(hour=0, minute=0, second=0, microsecond=0)
    held = sorted({t["coin"] for t in trades(p.db) if t["is_open"]})
    t = collect(home, p.rules(), as_of, held, log=lambda m: print(m, file=sys.stderr))
    h, done = book(p, as_of, {r["coin"]: r["price"] for r in t["coins"]})
    return {"ok": True, "as_of": as_of.isoformat(), "no_data": t["no_data"], "input": prompt_body(t, h, done, p.rules(), as_of)}


def _check_text(r: dict) -> str:
    i, out = r["input"], [f"因子表 {r['as_of'][:10]} 00:00 UTC；市场：{r['input']['market']}"]
    out.append(f"{'币':<12}{'价格':>12}{'7天%':>8}{'30天%':>8}{'波幅%':>7}{'低波动':>6}{'近高点':>6}{'量价':>5}{'费率':>5}{'总分':>7}")
    for c in i["coins"]:
        f = c["factors"]
        out.append(f"{c['coin']:<12}{c['price']:>14}{c['ret_7d'] or 0:>9.1f}{c['ret_30d'] or 0:>9.1f}{c['atr_pct'] or 0:>9.1f}"
                   + "".join(f"{'-' if f[n] is None else f[n]:>8}" for n, _, _ in FACTORS) + f"{c['total'] or 0:>8}")
    return "\n".join([*out, f"取不到日线：{r['no_data'] or '无'}"])


def cmd_ai(a, home: Path, emit) -> int:
    try:
        if a.sub == "check":
            r = cmd_check(home)
            return emit(r, a.json, _check_text(r))
        if a.sub == "run":
            r = cmd_run(home)
            if r["status"] == "exists":
                return emit(r, a.json, f"{r['day']} 已经决定过，不重复")
            say = lambda o: f"  {o['coin']} {'做多' if o['side'] > 0 else '做空'}，{o['size']} 倍风险，止损 {o['stop_pct']}%，{o['votes']} 票：{o['reasons'][0]}"  # noqa: E731
            return emit(r, a.json, "\n".join([f"{r['day']}{'（试运行，不计入正式测试）' if r['status'] == 'trial' else ''}：有效回答 {r['valid_votes']} 次，开仓 {len(r['open'])} 个，"
                                              f"平仓 {[c['coin'] for c in r['close']] or '无'}", *map(say, r["open"])]))
        if a.sub == "register":
            if not a.start or not a.model:
                print("要写 --start 和 --model", file=sys.stderr)
                return 2
            r = cmd_register(home, a.start, a.model)
            return emit(r, a.json, f"已登记：{r['start']} 至 {r['end']}（UTC），模型 {r['model']}。之后不要改规则、代码和模型")
        from s03ft import ai_eval

        r = ai_eval.report(home)
        return emit(r, a.json, ai_eval.text(r))
    except (RuntimeError, OSError, ValueError, sqlite3.Error) as e:
        print(str(e), file=sys.stderr)
        return 1


def add_parser(sub, emit) -> None:
    from s03ft.cli import HOME

    p = sub.add_parser("ai", help="AI 因子交易员：每天按因子表和交易风格由 LLM 决定（只用于本地模拟盘，不下单）")
    p.add_argument("sub", choices=["check", "run", "register", "report"])
    p.add_argument("--start", help="register：开始日期（UTC，YYYY-MM-DD）")
    p.add_argument("--model", help="register：LLM 的完整名称和版本")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=lambda a: cmd_ai(a, HOME, emit))
