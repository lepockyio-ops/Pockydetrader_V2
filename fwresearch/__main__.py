"""命令行：python -m fwresearch <命令>。所有输出写到 --out-dir（默认 research/lab/），并在标准输出打印 JSON 摘要。"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from fwresearch import report
from fwresearch.ideas import IdeaBook

TIME_COLS = ("time", "exit_time", "close_time", "close_date")


def _stamp() -> str:
    return pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ")


def _save(out_dir: str, name: str, data: dict, md: str) -> dict:
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    j, m = d / f"{name}.json", d / f"{name}.md"
    j.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=_json_default), "utf-8")
    m.write_text(md, "utf-8")
    return {"json": str(j), "markdown": str(m)}


def _json_default(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    return str(o)


def _time_col(df: pd.DataFrame) -> str:
    for c in TIME_COLS:
        if c in df.columns:
            return c
    raise ValueError(f"逐笔文件缺少时间列（{', '.join(TIME_COLS)} 之一）")


# ---------------------------------------------------------------- factors
def news_factors(csv_path: str, close: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """news daily 生成的长表 → 按币种的新闻因子宽表（只适用于日线 --tf 1d）。
    对齐：日期为 t 的日线在 t+1 日 00:00 UTC 收盘，而 t 日的计数按“收到时间”统计、在同一时刻统计完毕，
    前向收益从这根 K 线的收盘价算起，所以不需要再后移（不会用到未来）。"""
    df = pd.read_csv(csv_path)
    df["date"] = pd.to_datetime(df["date"], utc=True)
    out = {}
    for col in ("n_news", "n_important", "n_risk"):
        w = df.pivot_table(index="date", columns="coin", values=col, aggfunc="sum")
        w = w.reindex(index=close.index, columns=close.columns).fillna(0.0)
        first = df["date"].min()
        w[w.index < first] = np.nan                        # 存档开始之前没有数据，记 NaN 而不是 0
        out[f"news:{col}"] = w
    return out


def _news_clients(spec: str):
    """来源：odaily（默认）、eqn，逗号分隔。v2.41 起不再接入 BlockBeats（用户决定 2026-12-11）。"""
    from fwresearch.eqn import EQN
    from fwresearch.odaily import Odaily

    names = [n.strip() for n in spec.split(",") if n.strip()]
    bad = [n for n in names if n not in ("odaily", "eqn")]
    if bad:
        raise SystemExit(f"未知新闻来源：{bad}（只支持 odaily、eqn；BlockBeats 已在 v2.41 删除）")
    return [Odaily() if n == "odaily" else EQN() for n in names]


def cmd_news(a) -> int:
    from datetime import datetime, timedelta, timezone

    from fwresearch import news_rules as nr

    if a.op == "daily":
        arch = nr.Archive(a.archive)
        rows = nr.daily_counts(arch.iter_all(), a.coins.split(","), a.source or None)
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(rows, columns=["date", "coin", "n_news", "n_important", "n_risk"]).to_csv(a.out, index=False)
        print(json.dumps({"rows": len(rows), "out": a.out, "source": a.source or "all"}, ensure_ascii=False))
        return 0
    if a.op == "blocks":
        blocks, status = nr.load_blocks(a.guard_out, max_age_min=a.max_age_min)
        print(json.dumps({"status": status, "blocks": blocks}, ensure_ascii=False, indent=1))
        return 0
    if a.op == "replay":
        until = datetime.fromisoformat(a.until).replace(tzinfo=timezone.utc) if a.until else datetime.now(timezone.utc)
        since = datetime.fromisoformat(a.since).replace(tzinfo=timezone.utc) if a.since else until - timedelta(days=7)
        items = (i for i in nr.Archive(a.archive).iter_all() if not a.source or i.get("source", "blockbeats") == a.source)
        res = nr.replay(items, since, until)
        if not a.verbose:
            res["hits"] = res["hits"][-30:]
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0
    if a.op in ("history", "eqn-run", "eqn-check", "shadow", "events"):
        from fwresearch import eqn
        from fwresearch import news_events as ne

        if a.op == "eqn-check":
            res = eqn.check()
            print(json.dumps(res, ensure_ascii=False))
            return 0 if res["ok"] else 1
        if a.op == "eqn-run":
            if not a.events_out:
                raise SystemExit("eqn-run 需要 --events-out（或环境变量 S03_NEWS_EVENTS_FILE）")
            eqn.run_forever(a.events_out, a.archive, a.poll_s, ws=not a.no_ws)
            return 0
        if a.op == "events":
            data = json.loads(Path(a.events_out).read_text("utf-8")) if a.events_out and Path(a.events_out).exists() else {}
            print(json.dumps({k: data.get(k) for k in ("generated_at", "ok", "sources")} | {"events": (data.get("events") or [])[-30:]},
                             ensure_ascii=False, indent=1))
            return 0
        if a.op == "shadow":
            res = ne.shadow_report(a.ledger, a.datadir, a.tf)
            if not a.verbose:
                res["rows"] = res["rows"][-30:]
            print(json.dumps(res, ensure_ascii=False, indent=1))
            return 0
        since = datetime.fromisoformat(a.since).replace(tzinfo=timezone.utc) if a.since else None
        until = datetime.fromisoformat(a.until).replace(tzinfo=timezone.utc) if a.until else None
        res = ne.history(nr.Archive(a.archive).iter_all(), since, until)
        a.out = "research/news_events_history.json" if a.out == "research/news_daily.csv" else a.out
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(res, ensure_ascii=False, indent=1), "utf-8")
        print(json.dumps({"out": a.out, "events": len(res["events"]), "coverage": res["coverage"]}, ensure_ascii=False))
        return 0
    clients = _news_clients(a.sources)
    if a.op == "check":
        res = [nr.check(c) for c in clients]
        print(json.dumps(res, ensure_ascii=False))
        return 0 if all(r["ok"] for r in res) else 1
    if a.op == "collect":
        res = nr.collect(clients, nr.Archive(a.archive), a.guard_out, a.lang)
    elif a.op == "backfill":
        since = datetime.fromisoformat(a.since or "2020-01-01").replace(tzinfo=timezone.utc)
        arch = nr.Archive(a.archive)
        res = {"ok": True, "results": [nr.backfill(c, arch, since, a.sleep, a.max_pages,
                                                   log=lambda m: print(m, file=sys.stderr, flush=True)) for c in clients]}
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def resolve_universe(a) -> tuple[list[str], "pd.DataFrame | None", dict]:
    """v2.73：决定这次比较哪些标的。--coins 给了就用它（不建成员表）；否则按 --universe 建成员表。"""
    from fwresearch import universe as U

    if a.coins or a.source == "hl":                       # hyper-trader 的数据源没有目录发现，沿用原来的 5 个币
        coins = [c.strip() for c in (a.coins or "BTC,ETH,SOL,BNB,HYPE").split(",") if c.strip()]
        return coins, None, {"kind": "list", "coins": coins, "min_assets": a.min_assets or 5}
    kind = a.universe
    d = U.DEFAULTS[kind]
    min_assets = a.min_assets or d["min_assets"]
    if kind == "crypto-top":
        found = U.discover(a.source, a.data_dir, a.tf)
        coins, dropped = U.crypto_candidates(found, [x for x in a.exclude.split(",") if x])
        if not coins:
            raise ValueError(f"{a.data_dir} 下没有可用的 {a.tf} 数据")
        return coins, None, {"kind": kind, "found": len(found), "dropped": dropped, "min_assets": min_assets,
                             "top_n": a.top_n or d["top_n"],
                             "min_listing_days": d["min_listing_days"] if a.min_listing_days is None else a.min_listing_days,
                             "liquidity_days": a.liquidity_days or d["liquidity_days"]}
    if kind in ("us-perps", "us-perps-long"):
        from fwresearch import usdata as UD

        reg = UD.unique_by_ticker(UD.load_registry(a.exchange, a.us_root))
        col = "file" if kind == "us-perps" else "stock_symbol"
        names = list(reg[col])
        have = set(U.discover(a.source, a.data_dir, a.tf)) if a.source in ("csv", "freqtrade") else set(names)
        coins = [c for c in names if c in have]
        if not coins:
            raise ValueError(f"{a.data_dir} 下没有 {a.exchange} 美股永续对应的数据（先运行 usdata perp-data / usdata stocks）")
        info = {"kind": kind, "exchange": a.exchange, "min_assets": min_assets, "n_registry": len(names),
                "missing_data": sorted(set(names) - have)[:50], "n_missing_data": len(set(names) - have)}
        if kind == "us-perps":
            info["min_listing_days"] = d["min_listing_days"] if a.min_listing_days is None else a.min_listing_days
            info["_listed"] = dict(zip(reg["file"], reg["listed"]))
        return coins, None, info
    snaps = U.load_snapshots(a.universe_dir, kind)
    if not snaps:
        raise ValueError(f"{a.universe_dir} 下没有 {kind} 成分股快照：先运行 universe fetch --name {kind}")
    names = sorted({m for s in snaps for m in s["members"]})
    have = set(U.discover(a.source, a.data_dir, a.tf)) if a.source in ("csv", "freqtrade") else set(names)
    coins = [c for c in names if c in have]
    if not coins:
        raise ValueError(f"{a.data_dir} 下没有任何 {kind} 成分股的数据")
    return coins, None, {"kind": kind, "snapshots": [s["as_of"] for s in snaps], "min_assets": min_assets,
                         "missing_data": sorted(set(names) - have)[:50], "n_missing_data": len(set(names) - have),
                         "_snaps": snaps}


def cmd_factors(a) -> int:
    from fwresearch import universe as U
    from fwresearch.data import load_panel
    from fwresearch.factors import evaluate, known, zoo

    libs = [x for x in (a.library or "").split(",") if x and x != "core"]
    against = [x for x in (a.dup_against or "all").split(",") if x]
    known.library(libs + against)                                   # 先校验库名，避免下载 / 载入数据后才报错
    coins, member, uinfo = resolve_universe(a)
    panel = load_panel(a.source, a.data_dir, coins, a.tf, a.start, a.end)
    notes = []
    if uinfo["kind"] == "crypto-top":
        member = U.liquidity_membership(panel["close"], panel["volume"], uinfo["top_n"], uinfo["min_listing_days"],
                                        uinfo["liquidity_days"])
        ever = [c for c in member.columns if member[c].any()]
        panel = {k: v[ever] for k, v in panel.items()}                 # 只保留进过池子的标的
        member = member[ever]
    elif uinfo["kind"] == "us-perps":
        member = U.listing_membership(panel["close"].index, list(panel["close"].columns), uinfo.pop("_listed"),
                                      uinfo["min_listing_days"], panel["close"])
    elif uinfo["kind"] == "us-perps-long":
        notes = [f"选择偏差：股票池是 {uinfo['exchange']} 现在有永续的股票，交易所挑的多是近年热门股；"
                 "正股长历史只用来找候选因子，结论要在 --universe us-perps（永续自己的数据）上复核"]
    elif uinfo["kind"] != "list":
        member, notes = U.snapshot_membership(panel["close"].index, list(panel["close"].columns), uinfo.pop("_snaps"))
    ids = a.ids.split(",") if a.ids else None
    factors = zoo.available(panel, ids) + (known.available(panel, libs, ids) if libs else [])
    extra = {}
    if a.news_csv:
        if a.tf != "1d":
            raise ValueError("--news-csv 只适用于日线（--tf 1d）：新闻计数按 UTC 日汇总")
        extra.update(news_factors(a.news_csv, panel["close"]))
    res = evaluate.evaluate(panel, factors, a.horizon, a.mode, extra=extra, min_assets=uinfo["min_assets"], member=member,
                            known=None if a.no_dup_check else known.library(against), dup_threshold=a.dup_threshold)
    res["libraries"] = ["core", *libs]
    if member is not None:
        uinfo["membership"] = U.summary(member, uinfo["min_assets"])
    uinfo["notes"] = notes
    uinfo["label"] = "示例值（用户 2026-12-21 采纳推荐值）" if uinfo["kind"] != "list" else "用户指定"
    res["universe"] = uinfo
    res["source"] = {"kind": a.source, "dir": str(a.data_dir), "tf": a.tf, "zoo": a.zoo}
    paths = _save(a.out_dir, f"factors-{uinfo['kind']}-{_stamp()}", res, report.factors_md(res))
    print(json.dumps({"universe": uinfo["kind"], "counts": res["counts"], "fdr_significant": res["n_fdr_significant"],
                      "dup_flagged": (res.get("redundancy") or {}).get("n_flagged"),
                      "mode": res["mode"], **paths}, ensure_ascii=False))
    return 0


def cmd_universe(a) -> int:
    """v2.73：成分股快照。fetch = 抓取当前名单存一份带日期的快照；import = 从文件导入（每行一个代码）；show = 列出快照。"""
    from fwresearch import universe as U

    if a.action == "fetch":
        if a.name != "ndx100":
            raise ValueError("目前只支持 ndx100")
        p = U.save_snapshot(a.dir, a.name, U.fetch_nasdaq100(), U.today(), U.NASDAQ100_URL)
    elif a.action == "import":
        if not a.file or not a.as_of:
            raise ValueError("import 需要 --file 和 --as-of")
        members = [ln.split(",")[0].strip() for ln in Path(a.file).read_text("utf-8").splitlines()
                   if ln.strip() and not ln.startswith("#")]
        p = U.save_snapshot(a.dir, a.name, members, a.as_of, f"import:{Path(a.file).name}")
    else:
        snaps = U.load_snapshots(a.dir, a.name)
        print(json.dumps({"name": a.name, "snapshots": [{"as_of": s["as_of"], "n": len(s["members"]),
                                                         "source": s.get("source")} for s in snaps]},
                         ensure_ascii=False))
        return 0
    print(json.dumps({"saved": str(p)}, ensure_ascii=False))
    return 0


def cmd_usdata(a) -> int:
    """v2.76 美股数据层（研究只读，手动命令，不加定时器）。"""
    from fwresearch import usdata as UD

    root = Path(a.root)
    tickers = [t.strip().upper() for t in a.tickers.split(",") if t.strip()]
    if a.op == "perps":
        res = UD.update_registry(a.exchange, root, aliases_file=a.aliases or None)
    elif a.op == "perp-data":
        res = UD.update_perps(a.exchange, a.tf, root, tickers or None, sleep=a.sleep if a.sleep is not None else 0.2)
    elif a.op == "stocks":
        if not tickers:
            if a.universe == "ndx100":
                from fwresearch import universe as U

                tickers = sorted({m for s in U.load_snapshots(a.universe_dir, "ndx100") for m in s["members"]})
            else:
                reg = UD.unique_by_ticker(UD.load_registry(a.exchange, root))
                tickers = sorted(set(reg["stock_symbol"]))
        if not tickers:
            raise ValueError("没有要下载的股票（先运行 usdata perps，或用 --tickers 指定）")
        res = UD.update_stocks(tickers, root / "stocks", a.start, sleep=max(a.sleep if a.sleep is not None else 1.0, 1.0))
    elif a.op == "fred":
        ids = tickers or list(UD.FRED_SERIES)
        done, failed = [], {}
        for sid in ids:
            try:
                df = UD.fetch_fred(sid)
                UD.write_with_manifest(df, root / "fred" / f"{sid}.csv", "fred:fredgraph",
                                       {"series": sid, "lag_days": UD.FRED_SERIES.get(sid, ("", 1))[1],
                                        "lag_label": "示例值"})
                done.append(sid)
            except Exception as e:  # noqa: BLE001
                failed[sid] = f"{type(e).__name__}: {str(e)[:200]}"
        res = {"done": done, "failed": failed}
    elif a.op == "cboe":
        done, failed = [], {}
        for name in tickers or list(UD.CBOE_INDICES):
            try:
                UD.write_with_manifest(UD.fetch_cboe(name), root / "cboe" / f"{name}.csv", "cboe:daily_prices", {"index": name})
                done.append(name)
            except Exception as e:  # noqa: BLE001
                failed[name] = f"{type(e).__name__}: {str(e)[:200]}"
        res = {"done": done, "failed": failed}
    elif a.op == "review":
        r = UD.review(a.exchange, root, a.tf, tickers or None)
        paths = _save(a.out_dir, f"usperps-review-{a.exchange}-{_stamp()}", r, UD.review_md(r))
        res = {"n_perps": r["n_perps"], "summary": r["summary"], **paths}
    else:
        res = UD.show(root)
    print(json.dumps(res, ensure_ascii=False, default=str))
    return 1 if isinstance(res, dict) and res.get("failed", {}).get("_stopped") else 0


# ---------------------------------------------------------------- stats
def cmd_stats(a) -> int:
    from fwresearch.stats import evaluate_trades

    df = pd.read_csv(a.trades)
    tc = _time_col(df)
    n_trials = max(a.n_trials, 1)
    if a.ideas and Path(a.ideas).exists():
        n_trials = max(n_trials, IdeaBook(a.ideas).n_trials())
    ho, registered = holdout_for(a)
    res = evaluate_trades(df, a.risk, n_trials, a.trial_sharpe_std, time_col=tc, holdout_start=ho, holdout_registered=registered)
    res["input"] = str(a.trades)
    res["note"] = "单份逐笔文件的检验；上线判定用 verdict（组合回测 + 策略声明的全部压力方案）"
    side = [p for p in (Path(a.trades).with_suffix(".json"), Path(a.trades).parent / "run.json") if p.exists()]
    if side:                                                             # 组合回测的 CSV：核对同目录的运行记录
        meta = json.loads(side[0].read_text("utf-8"))
        res["run"] = {k: meta.get(k) for k in ("status", "run_id", "fingerprint")}
        if meta.get("status") != "ok":
            res.update(verdict="证据不足", reason=f"运行记录状态 {meta.get('status')}：这份 CSV 不是成功运行的结果")
    paths = _save(a.out_dir, f"stats-{_stamp()}", res, report.stats_md(res))
    print(json.dumps({"verdict": res["verdict"], "n_trades": res["n_trades"], "failed": res.get("failed"), **paths},
                     ensure_ascii=False))
    return 0


def holdout_for(a) -> tuple[str | None, bool]:
    """样本外起点：优先读想法登记簿里事先登记的值（--idea）；命令行 --holdout-start 只作参考（registered = False）。"""
    if getattr(a, "idea", None):
        it = IdeaBook(a.ideas).get(a.idea)
        if it.holdout_start:
            if getattr(a, "holdout_start", "") and a.holdout_start != it.holdout_start:
                raise SystemExit(f"--holdout-start {a.holdout_start} 与登记值 {it.holdout_start} 不一致")
            return it.holdout_start, True
        return None, False
    return (getattr(a, "holdout_start", "") or None), False


# ---------------------------------------------------------------- 上线判定（组合回测 + 必需压力方案）
def load_portfolio_results(root: str, current_fp: str | None) -> tuple[dict, dict, list[str]]:
    """读组合回测的标准目录：<root>/manifest.json 与 <root>/<方案>/latest.json。
    清单（v2.8）必须有实验标识 experiment_id（版本指纹 + 策略 + 时间段 + 交易对 + 必需方案）和 timerange，且属于当前版本；
    每个运行必须状态成功、版本指纹与当前一致、实验标识与时间段与清单一致、带 CSV 哈希且哈希一致——否则不采用。
    v2.7 不比对时间段、缺哈希时跳过校验、清单过期只警告（外部审查 v2.7 P1-3）。"""
    import hashlib

    rootp = Path(root)
    man_p = rootp / "manifest.json"
    if not man_p.exists():
        raise SystemExit(f"找不到 {man_p}：先运行组合回测（Pockydetrader：s03ft research portfolio --all；"
                         "hyper-trader：scripts/research_matrix.py portfolio --all）")
    manifest = json.loads(man_p.read_text("utf-8"))
    if not manifest.get("experiment_id") or not manifest.get("timerange"):
        raise SystemExit("组合回测清单缺少实验标识或时间段（旧版本的清单）：用 research portfolio --all 重跑")
    if current_fp and manifest.get("fingerprint") != current_fp:
        raise SystemExit("组合回测清单属于旧版本（代码 / 配置 / 数据已变）：用 research portfolio --all 重跑")
    states: dict[str, dict] = {}
    for vdir in sorted(p for p in rootp.iterdir() if p.is_dir()):
        latest = vdir / "latest.json"
        if not latest.exists():
            continue
        m = json.loads(latest.read_text("utf-8"))
        st = {"status": m.get("status"), "run_id": m.get("run_id"), "fingerprint": m.get("fingerprint"), "trades": None,
              "data_gaps": list(m.get("data_gaps") or []), "started_at": m.get("started_at"),
              "notes": [*(m.get("pairs_notes") or []), *(m.get("equity_notes") or []), *(m.get("news_notes") or [])],   # v2.51
              "timerange": m.get("timerange"), "experiment_id": m.get("experiment_id")}
        if m.get("status") == "ok":
            csv = vdir / m.get("csv", "")
            if current_fp and m.get("fingerprint") != current_fp:
                st.update(status="stale", error="版本指纹与当前代码 / 配置 / 数据不一致")
            elif m.get("experiment_id") != manifest["experiment_id"]:
                st.update(status="other_experiment", error="运行属于另一个实验（策略、时间段、交易对或必需方案不同）")
            elif m.get("timerange") != manifest["timerange"]:
                st.update(status="other_timerange", error=f"时间段 {m.get('timerange')} 与清单 {manifest['timerange']} 不一致")
            elif not m.get("started_at"):
                st.update(status="no_start_time", error="运行记录缺少开始时间，无法核对样本外登记是否在回测之前")
            elif not csv.is_file():
                st.update(status="missing_csv", error="运行记录说成功，但逐笔文件不存在")
            elif not m.get("csv_sha256"):
                st.update(status="missing_hash", error="运行记录缺少逐笔文件哈希，无法核对")
            elif hashlib.sha256(csv.read_bytes()).hexdigest() != m["csv_sha256"]:
                st.update(status="tampered", error="逐笔文件与运行记录的哈希不一致")
            else:
                st["trades"] = pd.read_csv(csv)
        else:
            st["error"] = m.get("error") or m.get("stderr_tail", "")[-300:]
        states[vdir.name] = st
    return manifest, states, list(manifest.get("required_stress") or [])


def timerange_bounds(tr: str | None) -> tuple[str | None, str | None]:
    """freqtrade 的 --timerange（20220101-20250101 / 20220101-）→ (起, 止)；开放的一端为 None。"""
    lo, _, hi = (tr or "").partition("-")
    fmt = lambda x: f"{x[:4]}-{x[4:6]}-{x[6:8]}" if len(x) == 8 and x.isdigit() else None  # noqa: E731
    return fmt(lo), fmt(hi)


def matrix_evidence(results_dir: str, current_fp: str | None, idea: str | None = None) -> tuple[pd.DataFrame | None, list[str], dict]:
    """严格读取研究矩阵（v2.9，供上线判定的 PBO；外部审查 v2.8 P1-2）：清单里**每一个**非压力方案的任务都必须
    状态成功、版本指纹与清单和当前一致、带逐笔文件哈希且一致；各方案覆盖相同的（币种, 年份）。
    任何一格不满足就返回问题清单（PBO 判“无法判定”），不会静默删掉失败的格子。返回（逐笔, 问题, 清单）。"""
    import hashlib

    rd = Path(results_dir)
    jobs_file = rd.parent / "jobs.json"
    try:
        m = json.loads(jobs_file.read_text("utf-8"))
    except (OSError, ValueError):
        return None, [f"没有研究矩阵清单 {jobs_file}：先 research plan / run（至少 2 个非压力方案）"], {}
    if not isinstance(m, dict):
        return None, ["研究矩阵清单是旧格式：重新 research plan"], {}
    problems = []
    if current_fp and m.get("fingerprint") != current_fp:
        problems.append("研究矩阵属于旧版本（代码 / 配置 / 数据已变）：重新 plan / run")
    if idea and m.get("idea") != idea:
        problems.append(f"研究矩阵属于想法 {m.get('idea')}，不是 {idea}")
    cells: dict[str, set] = {}
    frames = []
    for j in m.get("jobs", []):
        coin, year, variant = j.split("-", 2)
        if variant in STRESS_VARIANTS:
            continue
        cells.setdefault(variant, set()).add((coin, year))
        meta, csv = rd / f"{j}.json", rd / "trades" / f"{j}.csv"
        try:
            r = json.loads(meta.read_text("utf-8"))
        except (OSError, ValueError):
            problems.append(f"{j}：没有结果")
            continue
        if r.get("status") != "ok":
            problems.append(f"{j}：状态 {r.get('status')}")
        elif r.get("fingerprint") != m.get("fingerprint"):
            problems.append(f"{j}：版本指纹与清单不一致")
        elif not r.get("csv_sha256"):
            problems.append(f"{j}：缺逐笔文件哈希")
        elif not csv.is_file():
            problems.append(f"{j}：逐笔文件不存在")
        elif hashlib.sha256(csv.read_bytes()).hexdigest() != r["csv_sha256"]:
            problems.append(f"{j}：逐笔文件与运行记录的哈希不一致")
        else:
            f = pd.read_csv(csv)
            if len(f):
                frames.append(f)
    if len({frozenset(c) for c in cells.values()}) > 1:
        problems.append("各非压力方案覆盖的（币种, 年份）不一致")
    if len(cells) < 2:
        problems.append(f"非压力方案只有 {sorted(cells)}：PBO 至少需要 2 个")
    df = pd.concat(frames, ignore_index=True) if frames else None
    return df, problems, {**m, "trial_variants": sorted(cells)}


def matrix_trials(results_dir: str, current_fp: str | None, idea: str | None = None) -> dict:
    """研究矩阵里的非压力方案（base、stop_floor、fill_exit……）：尝试次数、Sharpe 离散度、PBO（供上线判定）。
    证据不完整（见 matrix_evidence）时 PBO 与离散度都不采用，尝试次数仍按计划的方案数计。"""
    from fwresearch.stats import evaluate_trials

    df, problems, m = matrix_evidence(results_dir, current_fp, idea)
    planned = len(m.get("trial_variants") or [])
    if problems or df is None:
        return {"pbo": {"error": "矩阵证据不完整：" + "；".join(problems[:8]) + (f" 等 {len(problems)} 项" if len(problems) > 8 else "")
                        if problems else "矩阵没有任何交易"},
                "n_trials": planned, "trial_sharpe_std": None, "problems": problems}
    t = evaluate_trials({v: g for v, g in df.groupby("variant") if v not in STRESS_VARIANTS}, _time_col(df))
    t["n_trials"] = max(int(t.get("n_trials") or 0), planned)
    if isinstance(t.get("pbo"), dict):
        t["pbo"]["source"] = "研究矩阵（单币 × 单年任务合并后的月度 R，近似；不是同一账户的组合路径）"
    return t


def candidate_trials(manifest: dict, states: dict, holdout_start, data_start, data_end) -> dict:
    """上线判定的候选方案证据（v2.10）：组合回测清单里的 trial_variants（base 与 stop_floor、fill_exit 等非压力方案），
    每个都必须是同一实验、通过校验的成功运行；PBO 只用开发区间（样本外起点之前）。
    v2.9 用研究矩阵（单币 × 单年合并）算 PBO，而且包含样本外段（外部审查 v2.9 P2-2）；矩阵现在只作诊断（lab matrix）。"""
    from fwresearch.stats import portfolio_trials

    names = list(manifest.get("trial_variants") or ["base"])
    bad = [f"{n}：{(states.get(n) or {}).get('status', '没有运行')} {(states.get(n) or {}).get('error', '') or ''}".strip()
           for n in names if (states.get(n) or {}).get("trades") is None]
    if bad:
        return {"pbo": {"error": "组合回测的候选方案不完整：" + "；".join(bad)}, "n_trials": len(names), "trial_sharpe_std": None,
                "candidates": names}
    if not holdout_start:
        return {"pbo": {"error": "没有登记样本外段：无法划定开发区间，PBO 不计算"}, "n_trials": len(names),
                "trial_sharpe_std": None, "candidates": names}
    out = portfolio_trials({n: states[n]["trades"] for n in names}, data_start, data_end, dev_end=holdout_start)
    return {**out, "candidates": names}


def prevalidate_summary(path: Path, fingerprint: str | None) -> dict:
    """v2.75：这个想法最近一次预验证的摘要（写进判定报告；不参与判定）。"""
    try:
        d = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return {"verdict": "未运行", "note": "没有预验证记录（research prevalidate）"}
    o = d.get("overall") or {}
    out = {"verdict": o.get("verdict"), "mode": o.get("mode"), "failed": o.get("failed"), "missing": o.get("missing"),
           "checks": {k: (v or {}).get("status") for k, v in (d.get("checks") or {}).items()},
           "timerange": d.get("timerange"), "finished_at": d.get("finished_at"), "fingerprint": d.get("fingerprint")}
    if fingerprint and d.get("fingerprint") != fingerprint:
        out["note"] = f"预验证属于旧版本（{d.get('fingerprint')}，当前 {fingerprint}）：需要重跑"
        out["stale"] = True
    return out


def cmd_verdict(a) -> int:
    from fwresearch import exposure
    from fwresearch.stats import cluster_stop_trades, final_verdict, stop_slip_trades

    manifest, states, required = load_portfolio_results(a.results, a.current_fingerprint or None)
    base = states.get("base")
    if not base or base.get("trades") is None:
        raise SystemExit(f"基准组合回测不可用：{(base or {}).get('status', '没有运行')} {(base or {}).get('error', '')}")
    if "stopslip" in required:                                       # 事后近似：由 base 的逐笔记录算出
        slip = float(manifest.get("stop_slip", 0.002))
        sdf = stop_slip_trades(base["trades"], slip)
        states["stopslip"] = ({"status": "ok", "trades": sdf} if sdf is not None
                              else {"status": "error", "error": "逐笔文件缺少 exit_reason / notional / risk 列"})
    if "clusterstop" in required:                                    # 事后近似：多笔同时止损时滑点加倍（v2.29）
        slip = float(manifest.get("stop_slip", 0.002))
        cdf = cluster_stop_trades(base["trades"], slip)
        states["clusterstop"] = ({"status": "ok", "trades": cdf} if cdf is not None
                                 else {"status": "error", "error": "逐笔文件缺少 time / exit_reason / notional / risk 列"})
    a.holdout_start = ""
    ho, registered = holdout_for(a)
    if manifest.get("idea") != a.idea:                               # v2.9：组合回测必须属于这个想法
        raise SystemExit(f"组合回测清单属于想法 {manifest.get('idea')!r}，不是 {a.idea}：用 research portfolio --all --idea {a.idea} 重跑")
    book = IdeaBook(a.ideas)
    it = book.get(a.idea)
    binding = {}
    if ho:
        # 样本外登记必须早于：这个想法第一次被回测（研究脚本自动记入登记簿，v2.9），以及本次判定用到的每一次运行（v2.8）。
        # 只比本次运行（v2.8）时，看完结果再登记、原样重跑一次就能通过（外部审查 v2.8 P1-1）。
        # 与登记簿里的回测记录比较顺序时用**行号**（登记簿只追加，行号就是真实顺序；v2.12）：时间戳可能相同（时钟精度）或被调整。
        reg_at = it.holdout_registered_at
        used = [v.get("started_at") for k, v in states.items() if k in ["base", *required] and v.get("trades") is not None
                and v.get("started_at")]
        first_run = min(pd.Timestamp(x) for x in used) if used else None
        binding = {"registered_at": reg_at, "first_run_started_at": str(first_run) if first_run is not None else None,
                   "first_backtest_of_idea": it.first_backtest_at, "holdout_seq": it.holdout_seq,
                   "first_backtest_seq": it.first_backtest_seq}
        if not reg_at or first_run is None or pd.Timestamp(reg_at) >= first_run:
            registered = False
            binding["error"] = "样本外起点的登记时间不早于回测开始时间：不能证明是事先登记的"
        elif it.first_backtest_seq is None:
            registered = False
            binding["error"] = "想法登记簿里没有这个想法的回测记录（不是用 research 脚本跑的）：无法核对登记顺序"
        elif it.holdout_seq is None or it.holdout_seq > it.first_backtest_seq:
            registered = False
            binding["error"] = "样本外起点登记于这个想法第一次回测之后（看过结果再登记）：不算事先登记"
    book_trials = book.n_trials()
    this_idea = max(it.n_backtests, it.n_configs())
    d0, d1 = timerange_bounds(manifest.get("timerange"))
    mt = candidate_trials(manifest, states, ho, d0, d1)
    n_trials = max(book_trials, 1, int(mt.get("n_trials") or 0) + book_trials - this_idea)
    # Sharpe 离散度：有自动值（组合回测候选）时用自动值，手填值只有更大（更保守）时才采用。
    # v2.12（外部审查 v2.11 P1）：候选证据不合格（有未知 R）时**忽略**手填值——手填不能替代缺失的证据；
    # 只有候选完整但个数不够算离散度时，才允许只用手填值。
    auto = mt.get("trial_sharpe_std")
    cand_unknown = mt.get("risk_unknown") or {}
    if cand_unknown:
        std = None
        std_src = ("已忽略手填值：" if a.trial_sharpe_std is not None else "") + f"候选有未知 R {cand_unknown}"
    elif auto is not None:
        std = max(auto, a.trial_sharpe_std) if a.trial_sharpe_std is not None else auto
        std_src = "组合回测候选" if std == auto else "手填（大于自动值，更保守）"
    else:
        std, std_src = a.trial_sharpe_std, ("手填（候选完整但不足以计算离散度）" if a.trial_sharpe_std is not None else "无")
    res = final_verdict(base["trades"], states, required, holdout_start=ho, holdout_registered=registered,
                        n_trials=n_trials, trial_sharpe_std=std, time_col=_time_col(base["trades"]),
                        risk_fraction=a.risk, pbo=mt.get("pbo"), data_start=d0, data_end=d1, candidate_risk_unknown=cand_unknown)
    res["holdout_binding"] = binding
    res["trials"] = {"idea_book": book_trials, "this_idea": this_idea, "candidates": mt.get("candidates"),
                     "candidate_count": mt.get("n_trials"), "used": n_trials,
                     "trial_sharpe_std": std, "trial_sharpe_std_source": std_src,
                     "candidate_trials": {k: v for k, v in mt.items() if k != "pbo"}}
    res["prevalidate"] = prevalidate_summary(Path(a.results).parent / "prevalidate" / a.idea / "latest.json",
                                             a.current_fingerprint or None)   # v2.75：只显示，不改变判定
    # v2.92：同等持仓对照、样本外段是否被别的想法看过。都只报告，不改变判定（用户决定 2026-12-24）
    res["exposure_control"] = exposure.report(base["trades"], a.data_dir, list(manifest.get("pairs") or []), d0, d1, ho)
    res["holdout_reuse"] = book.holdout_reuse(a.idea)
    res["stress_waivers"] = manifest.get("stress_waivers") or {}
    res["notes"] = list(base.get("notes") or [])                    # v2.51：研究提示（幸存者偏差等），写进报告，不影响判定
    res["experiment"] = {k: manifest.get(k) for k in ("experiment_id", "strategy", "timerange", "pairs")}
    if base.get("data_gaps"):                                        # 研究数据有缺口（事件日历、资金费、日线）：不能判通过
        res["data_gaps"] = base["data_gaps"]
        if res["verdict"] == "通过":
            res.update(verdict="证据不足")
        res["missing"] = list(res["missing"]) + ["data_gaps"]
    res.update(idea=a.idea, manifest={k: manifest.get(k) for k in ("required_stress", "stress_waivers", "fingerprint", "strategy",
                                                                    "stop_slip", "experiment_id", "timerange", "pairs", "idea")},
               runs={k: {kk: v.get(kk) for kk in ("status", "run_id", "error")} for k, v in states.items()},
               note="上线判定：只基于组合回测的逐笔记录和策略声明的全部必需压力方案（v2.7）")
    paths = _save(a.out_dir, f"verdict-{_stamp()}", res, report.verdict_md(res))
    print(json.dumps({"verdict": res["verdict"], "failed": res["failed"], "missing": res["missing"],
                      "required_stress": required, "pbo": res["pbo"].get("pbo"), "n_trials": n_trials,
                      "coverage": res["base"].get("coverage"),
                      "exposure_control": {k: v.get("status") or v.get("error") if isinstance(v, dict) else v
                                           for k, v in res["exposure_control"].items()},
                      "holdout_seen_by": res["holdout_reuse"].get("prior"), **paths},
                     ensure_ascii=False, default=_json_default))
    return 0


# ---------------------------------------------------------------- matrix
STRESS_VARIANTS = {"cost2x", "delay1", "funding2x", "fillthru"}             # 压力方案：不计入尝试次数，单独判定


def load_matrix_trades(results_dir: str) -> pd.DataFrame:
    """只读当前任务清单（research/jobs.json）里、状态为 ok、代码指纹与清单一致的任务的逐笔文件。
    v2.5 及以前读目录下全部 CSV：旧实验、失败重跑留下的旧文件会混进来。"""
    rd = Path(results_dir)
    jobs_file = rd.parent / "jobs.json"
    if not jobs_file.exists():
        raise SystemExit(f"找不到任务清单 {jobs_file}：先运行研究矩阵 plan")
    manifest = json.loads(jobs_file.read_text("utf-8"))
    jobs = manifest["jobs"] if isinstance(manifest, dict) else manifest
    want = manifest.get("fingerprint") if isinstance(manifest, dict) else None
    frames, skipped = [], []
    for j in jobs:
        meta, csv = rd / f"{j}.json", rd / "trades" / f"{j}.csv"
        try:
            m = json.loads(meta.read_text("utf-8"))
        except (OSError, ValueError):
            skipped.append(f"{j}：没有结果")
            continue
        if m.get("status") != "ok":
            skipped.append(f"{j}：状态 {m.get('status')}")
            continue
        if want and m.get("fingerprint") != want:
            skipped.append(f"{j}：代码 / 配置指纹与清单不一致（结果来自别的版本）")
            continue
        if csv.exists() and csv.stat().st_size > 0:
            f = pd.read_csv(csv)
            if len(f):
                frames.append(f)
    if skipped:
        print(json.dumps({"skipped_jobs": skipped[:50], "n_skipped": len(skipped)}, ensure_ascii=False), file=sys.stderr)
    if not frames:
        raise SystemExit(f"{results_dir}/trades/ 下没有当前清单里的有效逐笔文件：先用研究矩阵 run 跑出结果")
    return pd.concat(frames, ignore_index=True)


def cmd_matrix(a) -> int:
    from fwresearch.stats import (DEFAULT_GATES, bootstrap_mean_ci, combine_verdicts, evaluate_trades, evaluate_trials,
                                  sharpe_ratio)

    df = load_matrix_trades(a.results)
    tc = _time_col(df)
    if a.stress == "auto":                                          # 清单里跑了哪些压力方案就用哪些；cost2x 必须有
        stress = ({"cost2x"} | (set(df["variant"]) & STRESS_VARIANTS))
    else:
        stress = set(a.stress.split(",")) if a.stress else set()
    per = {v: g for v, g in df.groupby("variant") if v not in stress}
    t = evaluate_trials(per, tc)
    n_trials = t["n_trials"]
    if a.ideas and Path(a.ideas).exists():
        n_trials += max(IdeaBook(a.ideas).n_trials() - 1, 0)       # 当前想法已算在方案里，只加其余回测过的想法
    std, label = t["trial_sharpe_std"], "各方案每笔 Sharpe 的标准差"
    base = per.get(a.base)
    if base is None:
        raise SystemExit(f"没有基准方案 {a.base} 的交易")
    if std is None:
        jobs = [sharpe_ratio(g["R"]) for _, g in base.groupby("job") if len(g) >= 5]
        jobs = [x for x in jobs if np.isfinite(x)]
        std = float(np.std(jobs, ddof=1)) if len(jobs) >= 2 else None
        label = "代理值：只有 1 个方案，用基准方案各任务（标的×年份）Sharpe 的标准差（模型推断）"
    ho, registered = holdout_for(a)
    pooled = evaluate_trades(base, a.risk, n_trials, std, time_col=tc, holdout_start=ho, holdout_registered=registered)
    res = {"base_variant": a.base, "trials_eval": t, "n_trials_used": n_trials, "trial_sharpe_std": std,
           "trial_sharpe_std_label": label, "pooled": pooled}
    pbo = t.get("pbo", {}).get("pbo")
    parts = {"pooled": pooled["verdict"], "pbo": (pbo < DEFAULT_GATES["pbo"]) if pbo is not None else None}
    for v in stress or {"(未指定)"}:
        g = df[df["variant"] == v]
        if len(g) >= 5:
            st = bootstrap_mean_ci(g["R"])
            res.setdefault("stress_all", []).append({"variant": v, "n": int(len(g)), **st})
            res["stress"] = res["stress_all"][0]
            parts[f"stress:{v}"] = st["mean_R"] > 0                         # 成本压力下期望 R 仍为正（示例门槛）
        else:
            parts[f"stress:{v}"] = None
    summary, failed, missing = combine_verdicts(parts)
    res.update(verdict="诊断", diagnostic_summary=summary, verdict_parts=parts, verdict_failed=failed, verdict_missing=missing,
               note="矩阵是单币 × 单年的诊断，不给上线判定（v2.7）；上线判定用 verdict：组合回测 + 策略声明的全部压力方案")
    paths = _save(a.out_dir, f"matrix-{_stamp()}", res, report.matrix_md(res))
    print(json.dumps({"verdict": res["verdict"], "diagnostic_summary": summary, "failed": failed, "missing": missing,
                      "n_trials": n_trials,
                      "pbo": pbo, **paths}, ensure_ascii=False, default=_json_default))
    return 0


# ---------------------------------------------------------------- idea
def cmd_idea(a) -> int:
    book = IdeaBook(a.file)
    if a.op == "add":
        it = book.add(a.title, a.hypothesis, a.mechanism, a.falsification, a.source, a.ref or "",
                      [x for x in (a.factors or "").split(",") if x], [x for x in (a.tags or "").split(",") if x])
        print(json.dumps({"id": it.id, "status": it.status}, ensure_ascii=False))
    elif a.op == "move":
        it = book.move(a.id, a.to, a.reason, a.by, a.approver)
        print(json.dumps({"id": it.id, "status": it.status}, ensure_ascii=False))
    elif a.op == "attach":
        it = book.attach(a.id, a.kind, a.path or "", a.summary or "")
        print(json.dumps({"id": it.id, "evidence": len(it.evidence), "last": it.evidence[-1]}, ensure_ascii=False))
    elif a.op == "show":
        print(json.dumps(book.get(a.id).__dict__, ensure_ascii=False, indent=1, default=str))
    elif a.op == "holdout":
        it = book.set_holdout(a.id, a.start, a.by)
        reuse = book.holdout_reuse(it.id)                            # v2.92：别的想法已经看过这段数据时提示，不拦截
        warn = {"warning": f"这段样本外数据已被 {'、'.join(reuse['prior'])} 的回测看过：不再是没看过的数据，"
                           "结论要打折；可以换更晚的起点，或用模拟盘的新数据验证"} if reuse["prior"] else {}
        print(json.dumps({"id": it.id, "holdout_start": it.holdout_start, "registered_at": it.holdout_registered_at, **warn},
                         ensure_ascii=False))
    elif a.op == "trials":
        print(json.dumps({"n_trials": book.n_trials()}))
    else:
        tb = book.table()
        print(tb.to_string(index=False) if len(tb) else "（还没有想法）")
    return 0


class _Parser(argparse.ArgumentParser):
    """不接受参数缩写（v2.102）：--appr 这类写法会绕过按参数名做的限制。子命令沿用同一个类。"""

    def __init__(self, *a, **kw):
        kw.setdefault("allow_abbrev", False)
        super().__init__(*a, **kw)


def build_parser() -> argparse.ArgumentParser:
    ap = _Parser(prog="python -m fwresearch", description="研究前端：找想法、筛因子、统计检验")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("factors", help="筛因子")
    f.add_argument("--source", choices=["hl", "freqtrade", "csv"], required=True)
    f.add_argument("--data-dir", required=True)
    f.add_argument("--coins", default="", help="指定标的（逗号分隔）；给了就不用 --universe")
    f.add_argument("--universe", choices=["crypto-top", "ndx100", "us-perps", "us-perps-long"], default="crypto-top",
                   help="v2.73 研究范围：crypto-top = 成交额前 N 的永续（默认）；ndx100 = 纳斯达克 100 正股（--source csv）；"
                        "v2.76 us-perps = 交易所美股永续（永续自己的数据，按上线日期进池）；us-perps-long = 同一批股票的正股长历史")
    f.add_argument("--exchange", default="okx", help="v2.76 us-perps / us-perps-long：用哪个交易所的美股永续登记表")
    f.add_argument("--us-root", default="research/data/us", help="v2.76 美股数据目录")
    f.add_argument("--top-n", type=int, help="crypto-top：取前几个（默认 30，示例值）")
    f.add_argument("--min-listing-days", type=int, help="crypto-top / us-perps：上市满多少天才进池（默认 90 / 7，示例值）")
    f.add_argument("--liquidity-days", type=int, help="crypto-top：按过去多少天的成交额排名（默认 30，示例值）")
    f.add_argument("--min-assets", type=int, help="截面每天至少几个标的（默认 crypto-top 10、ndx100 50、us-perps 20、us-perps-long 30、--coins 5，示例值）")
    f.add_argument("--exclude", default="", help="crypto-top：再排除这些标的（逗号分隔，例如美股永续 TSLA）")
    f.add_argument("--universe-dir", default="research/lab/universe", help="成分股快照目录")
    f.add_argument("--tf", default="1d")
    f.add_argument("--horizon", type=int, default=1)
    f.add_argument("--mode", choices=["auto", "time_series", "cross_section"], default="auto")
    f.add_argument("--zoo", choices=["builtin"], default="builtin", help="内置因子库（v2.41 删除 Vibe-Trading 因子库桥接）")
    f.add_argument("--ids", default="", help="只评估这些因子（逗号分隔；也适用于 --library 加进来的已知因子）")
    f.add_argument("--library", default="core",
                   help="v2.74 候选因子库（逗号分隔）：core = 内置 55 个（默认）；alpha158、alpha101、haa、gtja191、academic（后两个 v2.100）或 all 再加上已知因子库")
    f.add_argument("--dup-against", default="all", help="v2.74 换皮检测对照的已知因子库（默认 all = 全部已知因子库）")
    f.add_argument("--dup-threshold", type=float, help="换皮提示阈值：与已知因子的 |相关| ≥ 该值（默认 0.7，示例值）")
    f.add_argument("--no-dup-check", action="store_true", help="不做换皮检测（省时间）")
    f.add_argument("--news-csv", default="", help="news daily 生成的按币新闻计数，作为额外候选因子（存档满 60 天以上才有意义）")
    f.add_argument("--start")
    f.add_argument("--end")
    f.add_argument("--out-dir", default="research/lab")
    f.set_defaults(fn=cmd_factors)

    u = sub.add_parser("universe", help="v2.73：研究范围的成分股快照（ndx100）")
    u.add_argument("action", choices=["fetch", "import", "show"])
    u.add_argument("--name", default="ndx100", choices=["ndx100"])
    u.add_argument("--dir", default="research/lab/universe")
    u.add_argument("--file", help="import：名单文件（每行一个代码，# 开头为注释）")
    u.add_argument("--as-of", help="import：名单对应的日期 YYYY-MM-DD")
    u.set_defaults(fn=cmd_universe)

    ud = sub.add_parser("usdata", help="v2.76 美股数据层：交易所美股永续、正股日线（长样本）、FRED、VIX；手动命令")
    ud.add_argument("op", choices=["perps", "perp-data", "stocks", "fred", "cboe", "review", "show"],
                    help="perps = 美股永续登记表（上线时间）；perp-data = 永续 K 线 + 标记价 + 指数价 + 资金费（增量）；"
                         "stocks = 正股日线（Yahoo，默认取登记表里的股票）；fred / cboe = 宏观与 VIX；"
                         "review = 永续复核（时段、溢价、资金费、休市跳空）；show = 已下载的数据")
    ud.add_argument("--exchange", default="okx", choices=["okx", "binance", "bitget", "hyperliquid"])
    ud.add_argument("--tf", default="1h", help="perp-data / review：1h 或 1d（review 的时段与跳空检验要 1h）")
    ud.add_argument("--tickers", default="", help="只处理这些（逗号分隔）；fred / cboe 时是序列名")
    ud.add_argument("--universe", choices=["perps", "ndx100"], default="perps", help="stocks：股票来自永续登记表（默认）或 ndx100 快照")
    ud.add_argument("--universe-dir", default="research/lab/universe")
    ud.add_argument("--aliases", default="", help="perps：合约代码 → 正股代码的映射文件（每行“合约代码,正股代码”）")
    ud.add_argument("--start", default="2015-01-01", help="stocks：正股日线起点")
    ud.add_argument("--sleep", type=float, default=None, help="每次请求间隔秒数（stocks 默认且至少 1，perp-data 默认 0.2）")
    ud.add_argument("--root", default="research/data/us")
    ud.add_argument("--out-dir", default="research/lab")
    ud.set_defaults(fn=cmd_usdata)

    s = sub.add_parser("stats", help="对一份逐笔交易做统计检验")
    s.add_argument("--trades", required=True, help="CSV：至少含 R 列与时间列（time/exit_time/close_time/close_date）")
    s.add_argument("--risk", type=float, default=0.005, help="单笔风险占权益比例（只用于路径类检验）")
    s.add_argument("--n-trials", type=int, default=1, help="为得到这条策略一共试过多少种方案")
    s.add_argument("--trial-sharpe-std", type=float, default=None)
    s.add_argument("--holdout-start", default="", help="样本外段起点（只作参考；正式判定读 --idea 登记的值）")
    s.add_argument("--idea", default="", help="想法 id：读取事先登记的样本外起点")
    s.add_argument("--ideas", default="research/ideas.jsonl")
    s.add_argument("--out-dir", default="research/lab")
    s.set_defaults(fn=cmd_stats)

    m = sub.add_parser("matrix", help="研究矩阵的多方案检验（DSR、PBO、成本压力）")
    m.add_argument("--results", default="research/results")
    m.add_argument("--base", default="base")
    m.add_argument("--stress", default="auto", help="压力测试方案（不计入尝试次数）；auto = 清单里跑过的压力方案，cost2x 必须有")
    m.add_argument("--risk", type=float, default=0.005)
    m.add_argument("--holdout-start", default="", help="样本外段起点（只作参考；正式判定读 --idea 登记的值）")
    m.add_argument("--idea", default="", help="想法 id：读取事先登记的样本外起点")
    m.add_argument("--ideas", default="research/ideas.jsonl")
    m.add_argument("--out-dir", default="research/lab")
    m.set_defaults(fn=cmd_matrix)

    n = sub.add_parser("news", help="新闻（Odaily + EQN）：采集存档、事件守卫、历史回填、守卫回放、每日汇总、自检")
    n.add_argument("op", choices=["collect", "daily", "blocks", "check", "backfill", "replay",
                                  "history", "eqn-run", "eqn-check", "events", "shadow"],
                   help="v2.22：history（存档 → 回测用的事件历史）、eqn-run（EQN 事件触发扫描，常驻）、eqn-check、"
                        "events（查看事件文件）、shadow（实盘影子账本复盘）")
    n.add_argument("--sources", default=os.environ.get("S03_NEWS_SOURCES", "odaily"),
                   help="默认 odaily；也可 odaily,eqn（v2.41 删除 BlockBeats）")
    n.add_argument("--source", default="", help="daily / replay 只统计一个来源（避免两家重复计数）")
    n.add_argument("--since", default="", help="backfill / replay 起点（UTC 日期，如 2020-01-01）")
    n.add_argument("--until", default="", help="replay 终点（默认现在）")
    n.add_argument("--sleep", type=float, default=1.0, help="backfill 每页间隔秒数（对方限频未知，别调太小）")
    n.add_argument("--max-pages", type=int, default=None)
    n.add_argument("--verbose", action="store_true")
    n.add_argument("--archive", default=os.environ.get("S03_NEWS_ARCHIVE", "research/news"))
    n.add_argument("--guard-out", default=os.environ.get("S03_NEWS_FILE", ""), help="写出 / 读取事件守卫文件 news_blocks.json")
    n.add_argument("--lang", default="cn")
    n.add_argument("--coins", default="BTC,ETH,SOL,BNB,HYPE")
    n.add_argument("--out", default="research/news_daily.csv")
    n.add_argument("--max-age-min", type=float, default=30.0)
    n.add_argument("--events-out", default=os.environ.get("S03_NEWS_EVENTS_FILE", ""), help="EQN 事件文件 news_events.json")
    n.add_argument("--poll-s", type=float, default=5.0, help="eqn-run：REST 兜底轮询间隔秒数（示例值；限速每 10 秒 30 次）")
    n.add_argument("--no-ws", action="store_true", help="eqn-run：只用 REST 轮询")
    n.add_argument("--ledger", default="user_data/news_shadow.jsonl", help="shadow：影子账本")
    n.add_argument("--datadir", default="user_data/data/binance/futures", help="shadow：K 线目录")
    n.add_argument("--tf", default="5m", help="shadow：用哪个周期的 K 线")
    n.set_defaults(fn=cmd_news)

    lm = sub.add_parser("limits", help="v2.23：按回测结果推导交易限制（同时持仓数、杠杆、持仓时长、单笔与总风险）的实测值与候选值")
    lm.add_argument("--backtest", required=True, help="freqtrade 回测结果 zip（用 research/limits-measure.json 测量）")
    lm.add_argument("--max-dd-pct", type=float, default=None, help="你可接受的最大回撤（权益 %%，用户设定）；不给就不推导单笔风险")
    lm.add_argument("--out", default="", help="写出候选 fw_limits（另附 .report.json）；不会改你的配置")
    lm.set_defaults(fn=lambda a: (print(json.dumps(__import__("fwresearch.limits", fromlist=["main"]).main(
        a.backtest, a.max_dd_pct, a.out or None), ensure_ascii=False, indent=1, default=str)), 0)[1])

    v = sub.add_parser("verdict", help="上线判定：组合回测 + 策略声明的全部必需压力方案 + 事先登记的样本外段")
    v.add_argument("--idea", required=True, help="想法 id（读取事先登记的样本外起点）")
    v.add_argument("--results", default="research/results/portfolio")
    v.add_argument("--current-fingerprint", default="", help="当前版本指纹；由模板的研究脚本传入，不一致的运行不采用")
    v.add_argument("--matrix-results", default="research/results", help="研究矩阵结果目录（PBO 与尝试次数来自这里）")
    v.add_argument("--risk", type=float, default=0.005)
    v.add_argument("--trial-sharpe-std", type=float, default=None)
    v.add_argument("--data-dir", default="", help="v2.92 同等持仓对照用的行情目录（user_data/data/<交易所>/futures）；由研究脚本传入")
    v.add_argument("--ideas", default="research/ideas.jsonl")
    v.add_argument("--out-dir", default="research/lab")
    v.set_defaults(fn=cmd_verdict)

    i = sub.add_parser("idea", help="想法登记簿")
    i.add_argument("op", choices=["add", "list", "show", "move", "attach", "trials", "holdout"])
    i.add_argument("--file", default="research/ideas.jsonl")
    i.add_argument("--id")
    i.add_argument("--title")
    i.add_argument("--hypothesis")
    i.add_argument("--mechanism")
    i.add_argument("--falsification")
    i.add_argument("--source", choices=["agent", "human"], default="agent")
    i.add_argument("--ref")
    i.add_argument("--factors")
    i.add_argument("--tags")
    i.add_argument("--to")
    i.add_argument("--reason")
    i.add_argument("--by", choices=["agent", "human"], default="agent")
    i.add_argument("--approver")
    i.add_argument("--kind")
    i.add_argument("--path")
    i.add_argument("--summary")
    i.add_argument("--start", help="idea holdout：样本外段起点（UTC 日期），必须在回测之前登记")
    i.set_defaults(fn=cmd_idea)
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "vt-check":                              # v2.91：Vibe-Trading 安装自检、MCP 白名单代理
        from fwresearch.vtcheck import main as vt_main

        return vt_main(argv[1:])
    if argv and argv[0] == "mcp-guard":
        from fwresearch.mcp_guard import main as guard_main

        return guard_main(argv[1:])
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a)
    except (ValueError, KeyError) as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())
