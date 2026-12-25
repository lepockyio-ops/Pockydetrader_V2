"""v2.75 预验证（research prevalidate）：在组合回测与上线判定之前跑 MCPT、参数平原、滚动前推。

判断逻辑与报告在 fwresearch/prevalidate.py（不依赖 freqtrade，可单测）；这里只负责跑回测、准备打乱的数据目录。
用法：s03ft research prevalidate --idea <id> [--checks mcpt,plateau,walk_forward] [--start 20220101]

- 必须先登记样本外起点：开发段 = --start 到样本外起点；打乱的数据目录里不放样本外的 K 线。
- 参数平原的每组参数都记入想法登记簿（是新的尝试）；MCPT 的打乱回测记一条压力类记录（不是新的参数组合）。
- MCPT 每次打乱的结果追加到 research/results/prevalidate/<想法>/mcpt-<键>.jsonl，中断后再跑会接着做。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path
from types import ModuleType

import numpy as np
import pandas as pd

from fwresearch import prevalidate as P


def _tf_minutes(tf: str) -> int:
    n, u = int(tf[:-1]), tf[-1]
    return n * {"m": 1, "h": 60, "d": 1440, "w": 10080}[u]


def _rule(tf: str) -> str:
    n, u = int(tf[:-1]), tf[-1]
    return {"m": f"{n}min", "h": f"{n}h", "d": f"{n}D", "w": f"{n * 7}D"}[u]


def _ymd(d: str) -> str:
    return pd.Timestamp(d).strftime("%Y%m%d")


def permuted_datadir(src: Path, dst: Path, pairs: list[str], tf: str, holdout_start: str, seed: int) -> list[str]:
    """把 src（交易所目录，含 futures/）里这些交易对的数据打乱后写到 dst。返回说明。
    基础周期打乱；更长周期与标记价由打乱后的基础周期合成；更短周期不写（MCPT 不用成交细节周期）；资金费率照抄。
    所有文件都截到样本外起点之前。"""
    notes = []
    cut = pd.Timestamp(holdout_start, tz="UTC")
    (dst / "futures").mkdir(parents=True, exist_ok=True)
    base_min = _tf_minutes(tf)
    for pair in pairs:
        stem = pair.replace("/", "_").replace(":", "_")
        bf = src / "futures" / f"{stem}-{tf}-futures.feather"
        if not bf.exists():
            notes.append(f"{pair} 没有 {tf} 数据，跳过")
            continue
        df = pd.read_feather(bf)
        df = df[pd.to_datetime(df["date"], utc=True) < cut].reset_index(drop=True)
        rng = np.random.default_rng([seed, int(hashlib.sha256(pair.encode()).hexdigest()[:8], 16)])
        perm = P.permute_bars(df, rng)
        perm.to_feather(dst / "futures" / bf.name)
        for f in sorted((src / "futures").glob(f"{stem}-*.feather")):
            if f == bf:
                continue
            parts = f.stem[len(stem) + 1:].split("-", 1)
            if len(parts) != 2:
                continue
            otf, kind = parts
            if kind == "funding_rate":
                fr = pd.read_feather(f)
                fr[pd.to_datetime(fr["date"], utc=True) < cut].reset_index(drop=True).to_feather(dst / "futures" / f.name)
                continue
            if kind not in ("futures", "mark"):
                continue
            try:
                om = _tf_minutes(otf)
            except (ValueError, KeyError):
                continue
            if om < base_min:
                continue                                   # 更短周期：打乱数据没有，MCPT 不用
            if om == base_min:
                perm.to_feather(dst / "futures" / f.name)   # 同周期的标记价：用打乱后的价格
            else:
                P.resample_ohlcv(perm, _rule(otf)).to_feather(dst / "futures" / f.name)
    return notes


def _pnl(trades) -> float | None:
    if trades is None:
        return None
    return float(trades["profit_abs"].sum()) if len(trades) else 0.0


def _trades_tf(trades) -> pd.DataFrame:
    if trades is None or not len(trades):
        return pd.DataFrame({"time": pd.Series([], dtype="datetime64[ns, UTC]"), "pnl": pd.Series([], dtype=float)})
    return pd.DataFrame({"time": pd.to_datetime(trades["close_date"], utc=True), "pnl": trades["profit_abs"].astype(float)})


def run(m: ModuleType, idea: str, checks: list[str], start: str, seed: int = 20261221, n_perm: int | None = None,
        thresholds_path: str | None = None) -> dict:
    """m = research/matrix.py 模块（回测、指纹、登记簿等函数都在那里）。"""
    from fwresearch.ideas import IdeaBook

    idea = m.check_idea(idea)
    it = IdeaBook(m.IDEAS).get(idea)
    if not it.holdout_start:
        raise SystemExit(f"想法 {idea} 还没有登记样本外起点：先 lab idea holdout --id {idea} --start <日期>（预验证只用开发段）")
    bad = set(checks) - set(P.CHECKS)
    if bad:
        raise SystemExit(f"未知的检查：{sorted(bad)}（可选 {', '.join(P.CHECKS)}）")
    th = P.load_thresholds(thresholds_path or P.THRESHOLDS_FILE)
    tv = th["values"]
    if n_perm:                                             # 只能比阈值更多，不能更少（不能为了省时间降低标准）
        tv["mcpt"]["n_perm"] = max(int(n_perm), tv["mcpt"]["n_perm"])
    fp, req = m.fingerprint(), m.strategy_requirements()
    exchange, pairs = m.exchange_and_pairs()
    timerange = f"{_ymd(start)}-{_ymd(it.holdout_start)}"
    out_dir = m.RES / "prevalidate" / idea
    out_dir.mkdir(parents=True, exist_ok=True)
    res: dict = {"kind": "prevalidate", "idea": idea, "strategy": req["strategy"], "fingerprint": fp["id"],
                 "timerange": timerange, "holdout_start": it.holdout_start, "pairs": pairs, "checks": {},
                 "thresholds": {k: v for k, v in th.items()}, "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

    need_grid = "plateau" in checks or "walk_forward" in checks
    points = P.plateau_points(req.get("regime_params") or {}, tv["plateau"]["step_pct"]) if "plateau" in checks else [{}]
    grid: list[dict] = []
    trades_by: dict[str, pd.DataFrame] = {}
    if need_grid or "mcpt" in checks:
        for i, pt in enumerate(points):
            key = "center" if not pt else ",".join(f"{k}={v}" for k, v in sorted(pt.items()))
            m.record_backtest(idea, "base", req, fp, strategy_params=pt or None, source="prevalidate", timerange=timerange)
            info, trades = m.run_freqtrade("base", timerange, None, out_dir / f"grid-{i}", strategy_params=pt or None)
            grid.append({"key": key, "params": pt, "status": "ok" if trades is not None else "error", "pnl": _pnl(trades),
                         "n_trades": 0 if trades is None else int(len(trades)), "error": info.get("stderr_tail")})
            if trades is not None:
                trades_by[key] = _trades_tf(trades)
        res["grid"] = [{k: v for k, v in g.items() if k != "error" or v} for g in grid]
    if "plateau" in checks:
        res["checks"]["plateau"] = P.plateau_check(grid, tv["plateau"])
    if "walk_forward" in checks:
        res["checks"]["walk_forward"] = P.walk_forward_check(trades_by, "center", pd.Timestamp(start), pd.Timestamp(it.holdout_start),
                                                             tv["walk_forward"])
    if "mcpt" in checks:
        res["checks"]["mcpt"] = _mcpt(m, idea, req, fp, exchange, pairs, timerange, it.holdout_start, tv["mcpt"], seed,
                                      out_dir, grid[0] if grid and not m.timeframe_detail() else None)
    for k in P.CHECKS:
        res["checks"].setdefault(k, {"status": P.SKIPPED})
    res["overall"] = P.overall(res["checks"], th["enforce"])
    res["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    m._write_atomic(out_dir / "latest.json", res)
    lab = Path("research/lab")
    lab.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    jp, mp = lab / f"prevalidate-{idea}-{stamp}.json", lab / f"prevalidate-{idea}-{stamp}.md"
    jp.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), "utf-8")
    mp.write_text(P.prevalidate_md(res), "utf-8")
    IdeaBook(m.IDEAS).attach(idea, "prevalidate", str(jp), summary=f"预验证 {res['overall']['verdict']}（{res['overall']['mode']}）",
                             verdict=res["overall"]["verdict"] if res["overall"]["verdict"] in (P.PASS, P.FAIL, P.INSUFFICIENT) else None)
    res["paths"] = {"json": str(jp), "markdown": str(mp)}
    return res


def _mcpt(m, idea, req, fp, exchange, pairs, timerange, holdout_start, th, seed, out_dir, center) -> dict:
    """真实盈亏：与打乱回测同样的设置（不用成交细节周期）。没有配置细节周期时直接用参数平原的中心结果。"""
    src = Path("user_data/data") / exchange
    if not (src / "futures").exists():
        return {"status": P.INSUFFICIENT, "reason": f"没有行情目录 {src}/futures"}
    if center is not None and center.get("status") == "ok":
        real = center["pnl"]
    else:
        _, trades = m.run_freqtrade("base", timerange, None, out_dir / "mcpt-real", detail=False)
        real = _pnl(trades)
    key = hashlib.sha256(json.dumps({"fp": fp["id"], "tr": timerange, "seed": seed, "pairs": sorted(pairs)},
                                    sort_keys=True).encode()).hexdigest()[:12]
    log = out_dir / f"mcpt-{key}.jsonl"
    done = {}
    if log.exists():
        for line in log.read_text("utf-8").splitlines():
            try:
                r = json.loads(line)
                if r.get("pnl") is not None:                 # v2.103：上次回测失败的重跑
                    done[int(r["i"])] = r
            except (ValueError, KeyError):
                continue
    m.record_backtest(idea, "base", req, fp, source="prevalidate-mcpt", stress=True, timerange=timerange, n_perm=th["n_perm"])
    notes: list[str] = []
    for i in range(th["n_perm"]):
        if i in done:
            continue
        dst = out_dir / f"mcpt-data-{i}"
        shutil.rmtree(dst, ignore_errors=True)
        try:
            notes = permuted_datadir(src, dst / exchange, pairs, req.get("timeframe") or "1h", holdout_start, seed + i)
            info, trades = m.run_freqtrade("base", timerange, None, out_dir / f"mcpt-run-{i}", datadir=str(dst / exchange),
                                           detail=False)
        finally:
            shutil.rmtree(dst, ignore_errors=True)
            shutil.rmtree(out_dir / f"mcpt-run-{i}", ignore_errors=True)
        r = {"i": i, "pnl": _pnl(trades), "n_trades": 0 if trades is None else int(len(trades)), "status": info.get("status")}
        done[i] = r
        with log.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(r) + "\n")
    perms = [done[i]["pnl"] for i in range(th["n_perm"]) if i in done and done[i].get("pnl") is not None]
    out = P.mcpt_check(real, perms, th)
    out.update(log=str(log), seed=seed, notes=notes, n_failed=sum(1 for r in done.values() if r.get("pnl") is None))
    return out
