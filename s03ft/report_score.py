"""v2.63 离线方向复核。只读结构化报告与本地日线，不生成交易权重。"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import timedelta

from s03ft import market, reports as R

DAY = timedelta(days=1)
WINDOWS = (7, 30)
SIMILARITY = 0.8  # 示例值，未用历史成绩调参
SIGNS = {"bullish": 1, "bearish": -1}


def _pair(pair):
    m = re.fullmatch(r"([A-Z0-9]{1,35})/([A-Z0-9]{1,16}):([A-Z0-9]{1,16})", pair)
    if not m:
        raise ValueError("需要永续合约，例如 BTC/USDT:USDT")
    return m.groups()


def _prices(a, pair, cutoff):
    import pandas as pd

    path = a.data_dir / f"{'_'.join(_pair(pair))}-1d-futures.{a.format}"
    if a.format == "csv":
        df = pd.read_csv(path, usecols=["time", "close"])
        if not df.time.astype(str).str.contains(r"(?:Z|[+-]\d\d:\d\d)$").all():
            raise ValueError("CSV 日线开盘时间必须带时区")
        df["date"] = pd.to_datetime(df.time, utc=True, format="ISO8601")
    else:
        df = pd.read_feather(path, columns=["date", "close"])
    dates = market._tz_dates(df, "日线")
    if not (dates == dates.dt.normalize()).all():
        raise ValueError("日线必须在 UTC 零点开盘")
    closes = dates + pd.Timedelta(days=1)
    keep = closes <= cutoff
    values = market._floats(df.loc[keep, "close"], "日线收盘价")
    if not values or min(values) <= 0:
        raise ValueError("无可用的正数收盘价")
    prices = {t.to_pydatetime(): v for t, v in zip(closes[keep], values)}
    digest = market._hash([(R._stamp(t), v) for t, v in prices.items()])
    return prices, digest


def _ceil_day(t):
    start = t.replace(hour=0, minute=0, second=0, microsecond=0)
    return start if start == t else start + DAY


def _horizon(h):
    # 整段匹配，避免把 “过去7天 / 未来30天” 当成明确的 7 日判断。
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:[-–~至到]\s*(\d+(?:\.\d+)?))?\s*"
                     r"(days?|weeks?|months?|个月|天|周|月|d|w)", (h or "").strip().lower())
    if not m:
        return None
    low = R.horizon_days(m[1] + m[3])
    high = R.horizon_days((m[2] or m[1]) + m[3])
    return (low, high) if 0 < low <= high else None


def _evidence(record, asset, axis):
    # 仅比较同一标的相关的原文观点或预测。绝不输出付费摘录。
    grams = set()
    for it in record["items"]:
        if (it["kind"] not in ("forecast", "opinion") or (it["asset"] or asset).upper() != asset
                or (axis == "macro" and it["topic"] != "macro")):
            continue
        s = re.sub(r"[^\w]", "", R._norm(it["quote"]))
        grams.update(s[i:i+3] for i in range(len(s) - 2))
    return grams


def _similar(a, b):
    if a["bias"] != b["bias"]:
        return False
    x, y = a["_grams"], b["_grams"]
    if x and y:
        return len(x & y) / len(x | y) >= SIMILARITY
    return not x and not y and a["_profile"] is not None and a["_profile"] == b["_profile"]


def _return(prices, start, end):
    if start not in prices or end not in prices:
        return None
    return market._number(prices[end] / prices[start] - 1)


def _evaluate(row, prices, benchmark, cutoff, start, published):
    days = row["days"]
    end = start + days * DAY
    row.update(start=R._stamp(start), end=R._stamp(end))
    if row["bias"] not in SIGNS:
        return "ambiguous"
    bounds = _horizon(row["horizon"])
    if not bounds:
        return "unknown_horizon"
    if not bounds[0] <= days <= bounds[1]:
        return "outside_horizon"
    if (end - _ceil_day(published)) / DAY > bounds[1]:
        return "late_availability"
    if end > cutoff:
        return "pending"
    change = _return(prices, start, end)
    if change is None:
        return "missing_price"
    row.update(start_close=prices[start], end_close=prices[end], asset_return=change)
    if change == 0:
        return "flat"
    sign = SIGNS[row["bias"]]
    prior = _return(prices, start - days * DAY, start)
    base = _return(benchmark, start, end)
    row.update(hit=change * sign > 0, prior_return=prior, benchmark_return=base,
               excess_hit=None if base is None or base == change else (change - base) * sign > 0)
    return "scored"


def _metric(results):
    yes, n = sum(results), len(results)
    return {"n": n, "hits": yes, "accuracy": yes / n if n else None}


def _summary(rows):
    valid = [x for x in rows if x["status"] == "scored"]
    trend = [x for x in valid if x["prior_return"]]
    turns = [x for x in trend if SIGNS[x["bias"]] * x["prior_return"] < 0]
    reversals = [x for x in trend if x["prior_return"] * x["asset_return"] < 0]
    return {"status_counts": dict(Counter(x["status"] for x in rows)),
            "direction": _metric([x["hit"] for x in valid]),
            "always_up": _metric([x["asset_return"] > 0 for x in valid]),
            "excess_direction": _metric([x["excess_hit"] for x in valid if x["excess_hit"] is not None]),
            "contrarian": _metric([x["hit"] for x in turns]),
            "reversal_recall": _metric([x["hit"] for x in reversals]),
            "distinct_dates": len({x["start"] for x in valid})}


def score(a, now):
    cutoff = R._utc(a.time)
    if cutoff > now or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", a.venue):
        raise ValueError("截止时间晚于当前时刻或行情来源标识无效")
    asset, quote, settle = _pair(a.pair)
    if a.benchmark_pair and (_pair(a.benchmark_pair)[1:] != (quote, settle) or a.pair == a.benchmark_pair):
        raise ValueError("基准须为不同标的且计价、结算币种一致")
    prices, digest = _prices(a, a.pair, cutoff)
    benchmark, base_digest = _prices(a, a.benchmark_pair, cutoff) if a.benchmark_pair else ({}, None)
    rows = []
    # 优先选定在该日线起点已经可见的最新文档。迟入库的旧报告不能覆盖新报告。
    earliest_newer = {}
    records = sorted(R._rows(), key=lambda r: (R._utc(r["received_at"]), r["doc_sha256"]))
    for rec in reversed(records):
        report, sha, available = rec["record"], rec["doc_sha256"], R.available_at(rec)
        if available > cutoff:
            continue
        start = _ceil_day(available)
        published = R._utc(report["published_at"] or rec["received_at"])
        source = report["source"].strip()
        if not any(v["asset"].upper() == asset for v in report["views"]):
            continue
        obsolete = source in earliest_newer and start >= earliest_newer[source]
        if not obsolete:
            earliest_newer[source] = start
        record_hash = market._hash(report)
        selected = {}
        for i, v in enumerate(report["views"]):
            if v["asset"].upper() != asset:
                continue
            # 只有单一方向且无原文/价位等依据时，不据此认定不同机构在重复同一观点。
            profile = market._hash(v) if any(v[k] for k in (
                "key_support", "key_resistance", "invalidation", "key_risks")) else None
            for axis in ("market", "macro"):
                grams = _evidence(report, asset, axis)
                for days in WINDOWS:
                    item = dict(source=source, doc_sha256=sha, view_id=f"{sha[:16]}-{i}",
                                record_sha256=record_hash, available_at=R._stamp(available),
                                published_at=report["published_at"], received_at=rec["received_at"],
                                recorded_at=rec["recorded_at"], horizon=v["horizon"], axis=axis,
                                days=days, bias=v["biases"][axis], _grams=grams, _profile=profile)
                    item["status"] = "superseded"
                    # 同一份报告按窗口选择最贴合的周期。不能按结果挑选观点。
                    key = (axis, days)
                    bounds = _horizon(v["horizon"])
                    rank = (bounds[1] - bounds[0] if bounds and bounds[0] <= days <= bounds[1]
                            else float("inf"))
                    prev = selected.get(key)
                    if not obsolete and (not prev or rank <= prev[0]):
                        selected[key] = (rank, item)
                    rows.append(item)
        for _, item in selected.values():
            item["status"] = _evaluate(item, prices, benchmark, cutoff, start, published)

    groups = defaultdict(list)
    rows.sort(key=lambda x: (x["available_at"], x["doc_sha256"], x["view_id"]))
    for item in rows:
        if item["status"] != "scored":
            continue
        bucket = groups[item["start"], item["axis"], item["days"]]
        match = next((p for p in bucket if _similar(item, p)), None)
        if match is None:
            bucket.append(item)
        item["representative"] = (match or item)["view_id"]
    for item in rows:
        del item["_grams"], item["_profile"]
    summary = []
    for axis in ("market", "macro"):
        for days in WINDOWS:
            by_source = defaultdict(list)
            for item in rows:
                if item["axis"] == axis and item["days"] == days:
                    by_source[item["source"]].append(item)
            unique = [v for (t, k, d), group in groups.items() if (k, d) == (axis, days) for v in group]
            summary.append(dict(axis=axis, days=days, pooled_unique=_summary(unique),
                                sources={s: _summary(v) for s, v in sorted(by_source.items())}))
    return dict(version="2.63", executable=False, as_of=R._stamp(cutoff), venue=a.venue, pair=a.pair,
                benchmark_pair=a.benchmark_pair, prices_sha256=digest, benchmark_sha256=base_digest,
                similarity=SIMILARITY, summary=summary, rows=rows)
