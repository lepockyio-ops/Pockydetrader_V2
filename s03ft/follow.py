"""s03ft follow：Follow0x9e8b 的回测（v2.105）。重放他的历史真实成交，只读公开接口，不需要密钥，不下单。

  s03ft follow data                       下载他的历史成交，以及信号标的的小时线、日线和资金费
  s03ft follow backtest [--limits 文件]   先按检验过的规则（无止损）重算核对，再跑框架回测，逐笔对照

这段成交（2026-08-01 至 12-23）已经看过，结果只能核对代码、描述过去，不能当新证据，也不能据此改规则。
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

COST = 0.0011                                    # 来回成本，与原检验相同（示例值）
EXPECT = (84, 0.002018)                          # 原检验：84 笔、平均每笔净收益（无止损）；用来核对数据和代码
DATA_RANGE, TEST_RANGE = "20260601-20261227", "20260801-20261226"
COOLDOWN_S = 3600                                # 框架的 cooldown_minutes：平仓后 60 分钟内同标的不开仓
KEEP = ("time", "tid", "coin", "side", "dir", "px", "sz", "startPosition")
FILES = ("1h-futures", "1h-funding_rate", "1d-futures")


def _strategy(home: Path):
    sys.path.insert(0, str(home / "user_data" / "strategies"))
    import Follow0x9e8b as S
    return S


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M")


def _paths(home: Path, S) -> tuple[Path, Path]:
    return home / "user_data" / Path(*S.FILLS), home / "user_data" / "data" / "hyperliquid"


def _feather(datadir: Path, pair: str, kind: str) -> Path:
    return datadir / "futures" / f"{pair.replace('/', '_').replace(':', '_')}-{kind}.feather"


# ---------------------------------------------------------------- 数据
def fetch_fills(S, out: Path) -> int:
    """从接口逐页读历史成交，到 HISTORY 的终点为止，原字段存成 jsonl.gz。"""
    FF = S.FF
    start, end, got = FF.HISTORY[0] * 1000, FF.HISTORY[2] * 1000, {}
    while start < end:
        d = FF.post({"type": "userFillsByTime", "user": S.ADDRESS, "startTime": start, "endTime": end - 1})
        fresh = [x for x in d if x["tid"] not in got]
        got.update((x["tid"], x) for x in fresh)
        if not fresh:
            break
        start = max(x["time"] for x in d)
        print(f"成交 {len(got)} 笔，到 {_iso(start / 1000)}", file=sys.stderr)
        time.sleep(1)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as h:
        for x in sorted(got.values(), key=lambda x: x["time"]):
            h.write(json.dumps({k: x.get(k) for k in KEEP}) + "\n")
    tmp.replace(out)
    return len(got)


def _missing(datadir: Path, pairs: list[str]) -> list[str]:
    return [p for p in pairs if any(not _feather(datadir, p, k).exists() for k in FILES)]


def cmd_data(home: Path, extra: list[str]) -> dict:
    from s03ft.sim import config_path, snapshot

    S = _strategy(home)
    fills, datadir = _paths(home, S)
    n = None
    if not fills.exists():
        n = fetch_fills(S, fills)
    tr = S.FF.replay(fills)
    pairs = sorted({S.pair_of(s["coin"]) for s in tr.sig} | {S.BASE_PAIR})
    cfg = [str(config_path(home, "hyperliquid")), str(home / "user_data" / "follow-0x9e8b.json"), *extra]
    for wait in (0, 30, 60, 60):                 # 接口限频时 freqtrade 会漏掉个别文件：查缺补漏
        todo = _missing(datadir, pairs)
        if not todo:
            break
        time.sleep(wait)
        try:
            snapshot(cfg, ["1h", "1d"], DATA_RANGE, datadir, False, todo, pause=5)
        except Exception as e:                   # noqa: BLE001  网络问题：下一轮再补
            print(f"行情下载中断，稍后重试：{e}", file=sys.stderr)
    todo = _missing(datadir, pairs)
    return {"ok": not todo and tr.gaps == 0, "fills": str(fills), "downloaded": n, "signals": len(tr.sig), "gaps": tr.gaps,
            "pairs": len(pairs), "missing": todo}


# ---------------------------------------------------------------- 原规则（无止损，不经过框架）
def rule_trades(S, datadir: Path, sig: list[dict]) -> tuple[list[dict], list[str]]:
    """下一整点开盘进、24 小时后整点开盘出，成本 0.11%，加减 24 次资金费。"""
    import pandas as pd

    cache, rows, lost = {}, [], []
    for s in sig:
        p, a, b = S.pair_of(s["coin"]), s["entry"], s["entry"] + S.HOLD_S
        if p not in cache:
            try:
                k, f = (pd.read_feather(_feather(datadir, p, x)) for x in FILES[:2])
            except FileNotFoundError:
                k = f = pd.DataFrame({"date": pd.to_datetime([], utc=True), "open": [], "funding_rate": []})
            sec = lambda d: ((d["date"] - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)).tolist()  # noqa: E731
            cache[p] = dict(zip(sec(k), k["open"].tolist())), dict(zip(sec(f), f["funding_rate"].tolist()))
        o, f = cache[p]
        if a not in o or b not in o:
            lost.append(S.Follow0x9e8b._id(s))
            continue
        gross = s["side"] * (o[b] / o[a] - 1)
        fund = -s["side"] * sum(f.get(t, 0.0) for t in range(a + S.FF.HOUR, b + 1, S.FF.HOUR))
        rows.append({"id": S.Follow0x9e8b._id(s), "pair": p, "side": s["side"], "trigger": _iso(s["trig"]), "entry": a,
                     "open": o[a], "close": o[b], "gross": gross, "funding": fund, "net": gross + fund - COST})
    return rows, lost


def stats(v: list[float]) -> dict:
    v = sorted(v)
    if not v:
        return {"n": 0}
    m = lambda x: round(sum(x) / len(x), 6) if x else None  # noqa: E731
    return {"n": len(v), "mean": m(v), "median": round((v[(len(v) - 1) // 2] + v[len(v) // 2]) / 2, 6), "win": round(sum(x > 0 for x in v) / len(v), 4),
            "worst": round(v[0], 6), "ex_top1": m(v[:-1]), "ex_top3": m(v[:-3])}


# ---------------------------------------------------------------- 框架回测
def run_framework(home: Path, out: Path, pairs: list[str], limits: str, extra: list[str]):
    from s03ft.sim import config_path

    over = out / "pairs.json"
    over.write_text(json.dumps({"pairlists": [{"method": "StaticPairList"}], "exchange": {"pair_whitelist": pairs}}), "utf-8")
    cfgs = [str(config_path(home, "hyperliquid")), str(home / "user_data" / "follow-0x9e8b.json"), str(Path(limits).resolve()), *extra, str(over)]
    cmd = ["freqtrade", "backtesting", *(x for c in cfgs for x in ("-c", c)), "--strategy", "Follow0x9e8b", "--timerange", TEST_RANGE,
           "--fee", str(COST / 2), "--enable-protections", "--cache", "none", "--export", "trades", "--backtest-directory", str(out / "freqtrade")]
    (out / "freqtrade").mkdir(exist_ok=True)
    # COLUMNS：日志不折行，才能读出拒绝原因
    env = {**os.environ, "COLUMNS": "2000", "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}"}
    r = subprocess.run(cmd, cwd=home, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    (out / "backtest.log").write_text(r.stdout, "utf-8")
    if r.returncode:
        raise RuntimeError(f"freqtrade 回测失败，见 {out / 'backtest.log'}：\n{r.stdout[-1500:]}")
    from freqtrade.data.btanalysis import load_backtest_data
    return load_backtest_data(out / "freqtrade"), r.stdout


def compare(S, sig: list[dict], rule: list[dict], trades, log: str) -> list[dict]:
    from framework_base import decode_plan

    got = {(decode_plan(t["enter_tag"]) or {}).get("user"): t for t in trades.to_dict("records")}
    held = [(t["pair"], t["open_date"].timestamp(), t["close_date"].timestamp()) for t in trades.to_dict("records")]
    why = {}
    for line in log.splitlines():                # 框架按时间顺序写拒绝原因，同一交易对按先后对应
        m = re.search(r"拒绝.*?([A-Z0-9-]+/USDC:USDC)", line)
        if m:
            why.setdefault(m[1], []).append(line.split(" - ")[-1].strip())
    rules, rows = {r["id"]: r for r in rule}, []
    for s in sorted(sig, key=lambda s: s["entry"]):
        i, p = S.Follow0x9e8b._id(s), S.pair_of(s["coin"])
        r, t = rules.get(i, {}), got.get(i)
        row = {"id": i, "pair": p, "side": s["side"], "entry_utc": _iso(s["entry"]), "rule_open": r.get("open"), "rule_close": r.get("close"),
               "rule_gross": r.get("gross"), "rule_net": r.get("net")}
        if t:
            gross = s["side"] * (t["close_rate"] / t["open_rate"] - 1)
            row |= {"fw_open": t["open_rate"], "fw_close": t["close_rate"], "fw_close_utc": _iso(t["close_date"].timestamp()),
                    "fw_exit": t["exit_reason"], "fw_gross": gross, "fw_net": t["profit_ratio"] / t["leverage"], "fw_usdc": t["profit_abs"], "note": ""}
        elif any(q == p and a <= s["entry"] < b for q, a, b in held):
            row["note"] = "没做：同标的已有持仓"
        elif any(q == p and b <= s["entry"] < b + COOLDOWN_S for q, a, b in held):
            row["note"] = "没做：同标的上一笔刚平仓，还在 60 分钟冷却期内"
        else:
            row["note"] = "没做：" + (why[p].pop(0) if why.get(p) else "日志里没有原因（可能是总在险风险、保护暂停或金额太小）")
        rows.append(row)
    return rows


def cmd_backtest(home: Path, limits: str, extra: list[str]) -> dict:
    S = _strategy(home)
    fills, datadir = _paths(home, S)
    if not fills.exists():
        raise RuntimeError("没有历史成交：先运行 s03ft follow data")
    tr = S.FF.replay(fills)
    pairs = sorted({S.pair_of(s["coin"]) for s in tr.sig} | {S.BASE_PAIR})
    miss = _missing(datadir, pairs)
    if miss:
        raise RuntimeError(f"缺行情：{miss}。先运行 s03ft follow data")
    if not Path(limits).exists():
        raise RuntimeError(f"没有风险限制文件 {limits}：复制 deploy/follow/follow-0x9e8b-limits.example.json 后填写")
    rule, lost = rule_trades(S, datadir, tr.sig)
    a = stats([r["net"] for r in rule])
    same = a["n"] == EXPECT[0] and abs(a["mean"] - EXPECT[1]) < 1e-4
    out = home / "user_data" / "follow_0x9e8b" / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    trades, log = run_framework(home, out, pairs, limits, extra)
    rows = compare(S, tr.sig, rule, trades, log)
    done = [r for r in rows if r.get("fw_net") is not None]
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with open(out / "compare.csv", "w", encoding="utf-8-sig", newline="") as h:
        w = csv.DictWriter(h, keys)
        w.writeheader()
        w.writerows(rows)
    res = {"ok": same, "note": "这段成交已经看过，只能核对代码、描述过去，不能当新证据，也不能据此改规则",
           "signals": len(tr.sig), "gaps": tr.gaps, "no_price": lost, "rule_matches_original": same, "rule": a,
           "rule_on_same_trades": stats([r["rule_net"] for r in done if r["rule_net"] is not None]),
           "framework": stats([r["fw_net"] for r in done]), "framework_usdc": round(sum(r["fw_usdc"] for r in done), 2),
           "exits": {k: sum(r["fw_exit"] == k for r in done) for k in sorted({r["fw_exit"] for r in done})},
           "stopped": [{"id": r["id"], "rule_net": r["rule_net"], "fw_net": r["fw_net"]} for r in done if r["fw_exit"] != "follow_24h"],
           "skipped": [{"id": r["id"], "why": r["note"]} for r in rows if r not in done],
           "price_mismatch": [r["id"] for r in done if abs(r["fw_open"] / r["rule_open"] - 1) > 1e-4],
           "limits": json.loads(Path(limits).read_text("utf-8")).get("fw_limits"),
           "fills_sha256": hashlib.sha256(gzip.decompress(fills.read_bytes())).hexdigest(), "files": str(out)}
    (out / "summary.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), "utf-8")
    return res


def _text(r: dict) -> str:
    def row(name, m):
        if m["n"] < 4:
            return f"{name}：{m['n']} 笔"
        return (f"{name}：{m['n']} 笔，平均每笔 {m['mean']:+.2%}，中位 {m['median']:+.2%}，胜率 {m['win']:.0%}，最差 {m['worst']:+.2%}，"
                f"去掉最好 3 笔 {m['ex_top3']:+.2%}")
    return "\n".join([f"和原检验{'一致' if r['ok'] else '不一致：先停下，不要用下面的结果'}（应为 {EXPECT[0]} 笔、{EXPECT[1]:+.2%}）",
                      row("原规则（无止损）", r["rule"]), row("框架回测（20% 止损）", r["framework"]), row("　其中同样这些笔按原规则", r["rule_on_same_trades"]),
                      f"离场：{r['exits']}",
                      *(f"  {x['id']}  提前离场：框架 {x['fw_net']:+.2%}，按原规则拿满 24 小时是 {x['rule_net']:+.2%}" for x in r["stopped"]),
                      f"没做 {len(r['skipped'])} 笔", *(f"  {x['id']}  {x['why']}" for x in r["skipped"]),
                      r["note"], f"文件：{r['files']}"])


def cmd_follow(a, home: Path, emit) -> int:
    extra = list(a.config or []) + ([os.environ["S03_FT_EXTRA_CONFIG"]] if os.environ.get("S03_FT_EXTRA_CONFIG") else [])
    try:
        if a.sub == "data":
            r = cmd_data(home, extra)
            return emit(r, a.json, f"信号 {r['signals']} 个，标的 {r['pairs']} 个，成交断档 {r['gaps']} 处；"
                        + (f"缺行情 {r['missing']}，过几分钟重跑" if r["missing"] else "行情齐全"))
        r = cmd_backtest(home, a.limits, extra)
        return emit(r, a.json, _text(r))
    except (RuntimeError, OSError, ValueError) as e:
        print(str(e), file=sys.stderr)
        return 1


def add_parser(sub, emit) -> None:
    from s03ft.cli import HOME

    p = sub.add_parser("follow", help="0x9e8b 首仓跟随的回测：重放历史成交（只读公开数据，不下单）")
    p.add_argument("sub", choices=["data", "backtest"])
    p.add_argument("--limits", default=str(HOME / "user_data" / "follow_0x9e8b" / "limits.json"), help="填好的风险限制文件（同模拟盘用的那份），默认 %(default)s")
    p.add_argument("-c", "--config", action="append", help="附加配置（例如本机代理），可重复")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=lambda a: cmd_follow(a, HOME, emit))
