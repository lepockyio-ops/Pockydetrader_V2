"""美股数据层（v2.76，研究只读）。用户的美股全部在加密货币交易所以股票永续交易，所以：

用户决定 2026-12-21（按推荐，第二版）：
1. 主数据是交易所的美股永续：实际成交的 K 线、标记价、指数价（交易所给的标的参考价）、资金费、上线时间（perps / perp-data）。
   研究股票池改为“交易所实际有永续的美股”，按上线日期进池（fwresearch factors --universe us-perps）。
2. 正股日线（Yahoo 公开图表接口）只当长样本：永续最早 2026-02-25 才上线（OKX 实测），先在正股多年历史上找因子
   （--universe us-perps-long），再拿永续数据复核；复核看正股历史里没有的东西：休市和周末时段的价格、永续相对指数的溢价、
   资金费（review）。
3. 官方数据先接 FRED（含 BLS 的 CPI、就业，纽约联储的 EFFR、SOFR，国债利率）和 CBOE 的 VIX 历史；SEC 财报往后放。
4. 只做手动命令（python -m fwresearch usdata … / s03ft lab usdata …），不加定时器。

都是公开数据，不需要 Key，不下单。所有下载都写到 research/data/us/（.gitignore 已忽略），每份数据旁边写一个 manifest
（来源、时间、行数、SHA-256）。

已核验 / 未核验（2026-12-21）：
- OKX：股票永续 instCategory = 3、上线时间 listTime、历史 K 线 / 标记价 / 指数价从上线起都能取到；资金费历史只能取到最近约
  3 个月（更早的要靠以后每次手动更新时累积）。本环境实测。
- Binance（onboardDate）、Bitget（launchTime）、Hyperliquid（HIP-3，没有指数价历史、没有上线时间）：本环境访问不到，
  字段名来自 ccxt 与交易所文档，未实测；在你的服务器上第一次运行时请看输出是否正常。

时间点：
- 永续：manifest 记下载时间；最后一根未走完的 K 线不保存。
- 正股：Yahoo 的复权价会随以后的拆股、分红整体改写历史，这里保存下载时的复权 OHLC（close_raw 为未复权收盘价）。
- FRED：值按“观测期”标日期，发布在之后；这里按序列给一个发布延迟（available_from = 日期 + 延迟天数，示例值），
  研究里只能在 available_from 之后使用。FRED 的历史值是修订后的最新值，不是当时公布的初值（ALFRED 需要 API Key，未接入）。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import numpy as np
import pandas as pd

ROOT = Path("research/data/us")
UA = "Mozilla/5.0 (X11; Linux x86_64) s03-research-usdata/1.0"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?period1={p1}&period2={p2}&interval=1d&events=split,div"
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
CBOE = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{name}_History.csv"

# FRED 序列与发布延迟（天，示例值：按各自通常的发布时间取保守值，不是精确的发布日历）
FRED_SERIES = {
    "CPIAUCSL": ("BLS 消费者物价指数（季调）", 45),
    "CPILFESL": ("BLS 核心 CPI（季调）", 45),
    "UNRATE": ("BLS 失业率", 40),
    "PAYEMS": ("BLS 非农就业人数", 40),
    "EFFR": ("纽约联储 有效联邦基金利率", 1),
    "SOFR": ("纽约联储 SOFR", 1),
    "DGS2": ("美国 2 年期国债收益率", 1),
    "DGS10": ("美国 10 年期国债收益率", 1),
    "T10Y2Y": ("10 年 − 2 年期限利差", 1),
}
CBOE_INDICES = {"VIX": "CBOE 波动率指数（30 天）", "VIX3M": "CBOE 3 个月波动率指数"}

Getter = Callable[[str, dict, float], bytes]


def http_get(url: str, headers: dict, timeout: float = 30.0) -> bytes:
    import urllib.request

    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return r.read()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_with_manifest(df: pd.DataFrame, path: Path, source: str, extra: dict | None = None) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.to_csv(tmp, index=False)
    os.replace(tmp, path)
    man = {"file": path.name, "source": source, "fetched_at": now_iso(), "rows": int(len(df)),
           "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), **(extra or {})}
    path.with_suffix(".manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), "utf-8")
    return man


# ------------------------------------------------------------------ 正股日线（Yahoo）
def yahoo_symbol(ticker: str) -> str:
    """Nasdaq 代码 → Yahoo 代码（类别股的点换成横线，例如 BRK.B → BRK-B）。"""
    return ticker.strip().upper().replace(".", "-")


def parse_yahoo(raw: bytes) -> pd.DataFrame:
    d = json.loads(raw.decode("utf-8", "replace"))
    ch = d.get("chart") or {}
    if ch.get("error"):
        raise ValueError(f"Yahoo 返回错误：{ch['error']}")
    res = (ch.get("result") or [None])[0]
    if not res or not res.get("timestamp"):
        return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume", "close_raw"])
    q = res["indicators"]["quote"][0]
    adj = ((res["indicators"].get("adjclose") or [{}])[0]).get("adjclose")
    df = pd.DataFrame({"time": pd.to_datetime(res["timestamp"], unit="s", utc=True).normalize(),
                       "open": q["open"], "high": q["high"], "low": q["low"], "close_raw": q["close"],
                       "volume": q["volume"]}).dropna(subset=["open", "high", "low", "close_raw"])
    f = (pd.Series(adj, index=range(len(res["timestamp"]))).loc[df.index] / df["close_raw"]) if adj else 1.0
    for c in ("open", "high", "low"):
        df[c] = df[c] * f
    df["close"] = df["close_raw"] * f
    df = df.drop_duplicates("time", keep="last").sort_values("time")
    return df[["time", "open", "high", "low", "close", "volume", "close_raw"]].reset_index(drop=True)


def fetch_stock(ticker: str, start: str, get: Getter = http_get, end: str | None = None) -> pd.DataFrame:
    p1 = int(pd.Timestamp(start, tz="UTC").timestamp())
    p2 = int((pd.Timestamp(end, tz="UTC") if end else pd.Timestamp.now(tz="UTC")).timestamp())
    url = YAHOO.format(sym=yahoo_symbol(ticker), p1=p1, p2=p2)
    return parse_yahoo(get(url, {"User-Agent": UA, "Accept": "application/json"}, 30.0))


def update_stocks(tickers: list[str], out: Path, start: str, get: Getter = http_get, sleep: float = 1.0,
                  log: Callable[[str], None] = print) -> dict:
    """逐只下载（整段重下，保证复权口径一致）。单只失败只记下来，不中断；连续 5 只失败就停（多半是被限频）。"""
    done, failed, streak = [], {}, 0
    for i, t in enumerate(tickers):
        if i:
            time.sleep(sleep)
        try:
            df = fetch_stock(t, start, get)
            if df.empty:
                raise ValueError("没有数据")
            write_with_manifest(df, out / f"{t}.csv", "yahoo:chart", {"ticker": t, "yahoo_symbol": yahoo_symbol(t),
                                                                       "start": start, "adjusted": "复权 OHLC；close_raw 为未复权收盘价"})
            done.append(t)
            streak = 0
        except Exception as e:  # noqa: BLE001
            failed[t] = str(e)[:200]
            streak += 1
            log(json.dumps({"ticker": t, "error": failed[t]}, ensure_ascii=False))
            if streak >= 5:
                failed["_stopped"] = "连续 5 只失败，停止（多半被限频；稍后再跑，或把 --sleep 调大）"
                break
    return {"done": len(done), "failed": failed, "out": str(out)}


# ------------------------------------------------------------------ FRED
def parse_fred(raw: bytes, sid: str) -> pd.DataFrame:
    df = pd.read_csv(io.BytesIO(raw))
    date_col = "observation_date" if "observation_date" in df else df.columns[0]   # 新旧版列名不同（DATE / observation_date）
    val_col = sid if sid in df else df.columns[1]
    out = pd.DataFrame({"date": pd.to_datetime(df[date_col]).dt.strftime("%Y-%m-%d"),
                        "value": pd.to_numeric(df[val_col], errors="coerce")})   # FRED 用 "." 表示缺值
    return out.dropna().reset_index(drop=True)


def fetch_fred(sid: str, get: Getter = http_get) -> pd.DataFrame:
    df = parse_fred(get(FRED.format(sid=sid), {"User-Agent": UA}, 30.0), sid)
    lag = FRED_SERIES.get(sid, ("", 1))[1]
    df["available_from"] = (pd.to_datetime(df["date"]) + pd.Timedelta(days=lag)).dt.strftime("%Y-%m-%d")
    return df


# ------------------------------------------------------------------ CBOE
def parse_cboe(raw: bytes) -> pd.DataFrame:
    df = pd.read_csv(io.BytesIO(raw))
    df.columns = [c.strip().lower() for c in df.columns]
    tcol = "date" if "date" in df else df.columns[0]
    out = pd.DataFrame({"time": pd.to_datetime(df[tcol], format="mixed").dt.strftime("%Y-%m-%d")})
    for c in ("open", "high", "low", "close"):
        out[c] = pd.to_numeric(df.get(c, df[df.columns[-1]] if c == "close" else None), errors="coerce")
    return out.dropna(subset=["close"]).reset_index(drop=True)


def fetch_cboe(name: str, get: Getter = http_get) -> pd.DataFrame:
    return parse_cboe(get(CBOE.format(name=name), {"User-Agent": UA}, 30.0))


# ------------------------------------------------------------------ 交易所美股永续
EXCHANGES = ("okx", "binance", "bitget", "hyperliquid")
# 上线时间在 ccxt market["info"] 里的字段（毫秒）。OKX 已实测；Binance、Bitget 来自交易所文档，本环境未实测；Hyperliquid 没有
LISTED_FIELDS = {"okx": "listTime", "binance": "onboardDate", "bitget": "launchTime"}
# 合约代码 → 正股代码（Yahoo 写法）。示例值：只列已在 OKX 合约列表里看到、写法和正股不同的；其余默认相同。
# 对不上的正股在 stocks 下载时会报“没有数据”，到时把映射加在 --aliases 文件里（每行“合约代码,正股代码”）。
STOCK_ALIASES = {"BRKB": "BRK-B", "CATERPILLAR": "CAT"}
REGISTRY_COLS = ["exchange", "pair", "file", "ticker", "stock_symbol", "listed", "active"]
TF_MS = {"1h": 3_600_000, "1d": 86_400_000}


def _strategies_path() -> None:
    p = str(Path(__file__).resolve().parents[1] / "user_data" / "strategies")
    if p not in sys.path:
        sys.path.insert(0, p)


def make_exchange(name: str):
    """ccxt 公开接口（不带密钥）。"""
    import ccxt

    if name not in EXCHANGES:
        raise ValueError(f"交易所只支持 {', '.join(EXCHANGES)}")
    return getattr(ccxt, name)({"enableRateLimit": True, "options": {"defaultType": "swap"}})


def registry_path(exchange: str, root: Path = ROOT) -> Path:
    return Path(root) / "perps" / f"{exchange}.csv"


def read_aliases(path: str | Path | None) -> dict[str, str]:
    out = dict(STOCK_ALIASES)
    if path:
        for ln in Path(path).read_text("utf-8").splitlines():
            if ln.strip() and not ln.startswith("#") and "," in ln:
                k, v = ln.split(",", 1)
                out[k.strip().upper()] = v.strip().upper()
    return out


def registry_rows(markets: dict, exchange: str, aliases: dict[str, str] | None = None) -> pd.DataFrame:
    """交易所合约表 → 美股永续登记表。用框架实盘同一套判断（fw_assets：交易所标成 TradFi，且不在默认排除名单里，
    即排除商品、外汇、非美股、未上市公司）。"""
    _strategies_path()
    import fw_assets as A

    aliases = STOCK_ALIASES if aliases is None else aliases
    field = LISTED_FIELDS.get(exchange)
    rows = []
    for m in markets.values():
        if not m.get("swap") or not A.is_tradfi_market(m):
            continue
        pair = m["symbol"]
        if A.excluded({"exclude_defaults": True, "exclude": []}, pair):
            continue
        base = A.symbol_of(pair)
        ticker = base.split("-")[-1]                       # Hyperliquid HIP-3：XYZ-TSLA → TSLA
        raw = (m.get("info") or {}).get(field) if field else None
        try:
            listed = pd.Timestamp(int(raw), unit="ms", tz="UTC").strftime("%Y-%m-%d") if raw not in (None, "", "0") else ""
        except (TypeError, ValueError):
            listed = ""
        rows.append({"exchange": exchange, "pair": pair, "file": re.sub(r"[^A-Za-z0-9\-]", "_", base), "ticker": ticker,
                     "stock_symbol": aliases.get(ticker, ticker), "listed": listed, "active": bool(m.get("active", True))})
    df = pd.DataFrame(rows, columns=REGISTRY_COLS)
    return df.sort_values(["listed", "pair"]).reset_index(drop=True)


def update_registry(exchange: str, root: Path = ROOT, make=make_exchange, aliases_file: str | None = None) -> dict:
    ex = make(exchange)
    reg = registry_rows(ex.load_markets(), exchange, read_aliases(aliases_file))
    if reg.empty:
        raise ValueError(f"{exchange} 没有识别到美股永续（交易所字段可能改了，见 fw_assets.TRADFI_MARKERS）")
    man = write_with_manifest(reg, registry_path(exchange, root), f"{exchange}:markets",
                              {"listed_field": LISTED_FIELDS.get(exchange) or "无（交易所不提供上线时间）"})
    return {"exchange": exchange, "perps": man["rows"], "listed_from": reg["listed"].replace("", None).dropna().min(),
            "file": str(registry_path(exchange, root))}


def load_registry(exchange: str, root: Path = ROOT) -> pd.DataFrame:
    p = registry_path(exchange, root)
    if not p.exists():
        raise ValueError(f"还没有 {exchange} 的美股永续登记表：先运行 usdata perps --exchange {exchange}")
    return pd.read_csv(p, dtype={"listed": str}, keep_default_na=False)


def unique_by_ticker(reg: pd.DataFrame) -> pd.DataFrame:
    """同一只股票在一个交易所有多个合约时（Hyperliquid 不同部署方）只留最早上线的那个，避免截面里重复。"""
    return reg.sort_values(["listed", "pair"]).drop_duplicates("ticker", keep="first").reset_index(drop=True)


def _pull(fn, symbol: str, tf: str, since: int, until: int, limit: int = 100) -> list:
    """从 since 往后分页取到 until。一段没有数据时跳到下一段（v2.103：停牌、维护留下的空档以前会让后面的都不取）。"""
    out, cur = [], since
    while cur < until:
        batch = fn(symbol, tf, since=cur, limit=limit)
        batch = [b for b in batch if b and b[0] >= cur]
        if not batch:
            cur += limit * TF_MS[tf]
            continue
        out.extend(batch)
        nxt = batch[-1][0] + 1
        if nxt <= cur:
            break
        cur = nxt
    return out


def _pull_funding(ex, symbol: str, since: int, until: int, limit: int = 100) -> list[tuple[int, float]]:
    out, cur = [], since
    while cur < until:
        batch = [x for x in ex.fetch_funding_rate_history(symbol, since=cur, limit=limit) if x["timestamp"] >= cur]
        if not batch:
            break
        out.extend((int(x["timestamp"]), float(x["fundingRate"])) for x in batch if x.get("fundingRate") is not None)
        nxt = batch[-1]["timestamp"] + 1
        if nxt <= cur:
            break
        cur = nxt
    return out


def _frame(rows: list, cols: list[str]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=cols)
    df["time"] = pd.to_datetime(df["time"], unit="ms", utc=True)
    return df.drop_duplicates("time", keep="last").set_index("time").sort_index()


def build_perp_frame(trade: list, mark: list, index: list, funding: pd.DataFrame, tf: str) -> pd.DataFrame:
    """合约 K 线 + 标记价收盘 + 指数价收盘 + 资金费（这根 K 线 [t, t+tf) 内结算的费率之和；没有结算为空）。"""
    df = _frame(trade, ["time", "open", "high", "low", "close", "volume"])
    if mark:
        df["mark_close"] = _frame(mark, ["time", "o", "h", "l", "c", "v"])["c"].reindex(df.index)
    if index:
        df["index_close"] = _frame(index, ["time", "o", "h", "l", "c", "v"])["c"].reindex(df.index)
    if funding is not None and len(funding):
        fr = funding.set_index(pd.to_datetime(funding["time"], utc=True))["rate"].sort_index()
        step = pd.Timedelta(milliseconds=TF_MS[tf])
        df["funding"] = fr.resample(step, label="left", closed="left").sum(min_count=1).reindex(df.index)
    return df


def update_perp(ex, row: dict, out: Path, tf: str, now_ms: int | None = None) -> dict:
    """增量更新一个永续：从已有文件的最后两根 K 线（或上线时间）往后取。资金费另存 {file}.funding.csv 以便累积。"""
    step = TF_MS[tf]
    now_ms = now_ms or int(time.time() * 1000)
    until = now_ms - now_ms % step                                  # 只要走完的 K 线
    path, fpath = out / f"{row['file']}.csv", out / f"{row['file']}.funding.csv"
    old = pd.read_csv(path, parse_dates=["time"]).set_index("time") if path.exists() else None
    if old is not None and len(old):
        since = int(old.index.max().timestamp() * 1000) - 2 * step
    elif row.get("listed"):
        since = int(pd.Timestamp(row["listed"], tz="UTC").timestamp() * 1000)
    else:
        since = until - 5000 * step                                 # 没有上线时间（Hyperliquid）：最近 5000 根
    sym = row["pair"]
    trade = _pull(ex.fetch_ohlcv, sym, tf, since, until)
    mark = _pull(ex.fetch_mark_ohlcv, sym, tf, since, until) if ex.has.get("fetchMarkOHLCV") else []
    index = _pull(ex.fetch_index_ohlcv, sym, tf, since, until) if ex.has.get("fetchIndexOHLCV") else []
    fold = pd.read_csv(fpath) if fpath.exists() else pd.DataFrame(columns=["time", "rate"])
    fsince = int(pd.Timestamp(fold["time"].max()).timestamp() * 1000) + 1 if len(fold) else since
    fnew = _pull_funding(ex, sym, fsince, now_ms) if ex.has.get("fetchFundingRateHistory") else []
    fnew = pd.DataFrame([(pd.Timestamp(t, unit="ms", tz="UTC").isoformat(), r) for t, r in fnew], columns=["time", "rate"])
    funding = pd.concat([fold, fnew]).drop_duplicates("time", keep="last").sort_values("time") if len(fnew) else fold
    if len(fnew):
        write_with_manifest(funding.reset_index(drop=True), fpath, f"{ex.id}:funding", {"pair": sym})
    new = build_perp_frame([t for t in trade if t[0] < until], [m for m in mark if m[0] < until],
                           [i for i in index if i[0] < until], funding, tf)
    if old is not None and len(old):
        old.index = pd.to_datetime(old.index, utc=True)
        new = pd.concat([old, new])
        new = new[~new.index.duplicated(keep="last")].sort_index()
        if len(funding):                                           # 资金费按全部已存的结算重新对齐
            fr = funding.set_index(pd.to_datetime(funding["time"], utc=True))["rate"].sort_index()
            new["funding"] = fr.resample(pd.Timedelta(milliseconds=step), label="left", closed="left").sum(min_count=1) \
                .reindex(new.index)
    if new.empty:
        return {"rows": 0, "skipped": "刚上线，还没有走完的 K 线"}
    df = new.reset_index().rename(columns={"index": "time"})
    write_with_manifest(df, path, f"{ex.id}:ohlcv+mark+index+funding",
                        {"pair": sym, "ticker": row["ticker"], "tf": tf, "listed": row.get("listed") or None,
                         "funding_from": str(funding["time"].min()) if len(funding) else None})
    return {"rows": int(len(df))}


def update_perps(exchange: str, tf: str, root: Path = ROOT, tickers: list[str] | None = None, make=make_exchange,
                 sleep: float = 0.2, log: Callable[[str], None] = print) -> dict:
    if tf not in TF_MS:
        raise ValueError(f"--tf 只支持 {', '.join(TF_MS)}")
    reg = load_registry(exchange, root)
    if tickers:
        want = {t.upper() for t in tickers}
        reg = reg[reg["ticker"].str.upper().isin(want) | reg["file"].str.upper().isin(want)]
    ex = make(exchange)
    ex.load_markets()
    out = Path(root) / "perps" / exchange / tf
    out.mkdir(parents=True, exist_ok=True)
    done, failed, skipped, streak = 0, {}, {}, 0
    for i, row in enumerate(reg.to_dict("records")):
        if i:
            time.sleep(sleep)
        try:
            r = update_perp(ex, row, out, tf)
            if r.get("skipped"):
                skipped[row["file"]] = r["skipped"]
            else:
                done += 1
            streak = 0
        except Exception as e:  # noqa: BLE001
            failed[row["file"]] = f"{type(e).__name__}: {str(e)[:200]}"
            streak += 1
            log(json.dumps({"pair": row["pair"], "error": failed[row["file"]]}, ensure_ascii=False))
            if streak >= 5:
                failed["_stopped"] = "连续 5 个失败，停止（多半被限频或网络问题；稍后再跑会从断点继续）"
                break
    return {"exchange": exchange, "tf": tf, "done": done, "skipped": skipped, "failed": failed, "out": str(out)}


# ------------------------------------------------------------------ 永续复核（正股历史里没有的东西）
def session_labels(index: pd.DatetimeIndex) -> pd.Series:
    """按 K 线开始时间标时段：regular（NYSE 正常交易时段）、extended（盘前盘后 4:00–20:00）、closed（夜间、周末、假日）。"""
    _strategies_path()
    from fw_sessions import NyseCalendar

    reg, ext = NyseCalendar("regular"), NyseCalendar("extended")
    ny = index.tz_convert("America/New_York")
    hours = {d: (reg.hours(d), ext.hours(d)) for d in sorted(set(ny.date))}
    lab = []
    for t, d in zip(index, ny.date):
        r, e = hours[d]
        lab.append("regular" if r and r[0] <= t < r[1] else "extended" if e and e[0] <= t < e[1] else "closed")
    return pd.Series(lab, index=index)


def closures(start: pd.Timestamp, end: pd.Timestamp) -> list[tuple[pd.Timestamp, pd.Timestamp, int]]:
    """[start, end] 内的每次收盘 → 下次开盘（正常时段），带相隔天数（周五收盘 = 3）。"""
    _strategies_path()
    from fw_sessions import NyseCalendar

    cal = NyseCalendar("regular")
    out, d = [], start.tz_convert("America/New_York").date()
    last = end.tz_convert("America/New_York").date()
    while d <= last:
        h = cal.hours(d)
        if h:
            n = cal.next_trading_day(d)
            o = cal.hours(n)[0]
            c = pd.Timestamp(h[1])
            if c >= start and pd.Timestamp(o) <= end:
                out.append((c, pd.Timestamp(o), (n - d).days))
        d += timedelta(days=1)
    return out


def _price_at(df: pd.DataFrame, t: pd.Timestamp, step: pd.Timedelta) -> float | None:
    """t 时刻（或之前最近）的价格 = 包含 t 的那根 K 线的开盘价（K 线按开始时间标记）。"""
    k = t.floor(step)
    return float(df.at[k, "open"]) if k in df.index and pd.notna(df.at[k, "open"]) else None


def _q(s: pd.Series, f) -> float | None:
    s = s.dropna()
    return round(float(f(s)), 4) if len(s) else None


def gap_stats(perp_ret: list[float], gap: list[float]) -> dict:
    p, g = np.array(perp_ret, float), np.array(gap, float)
    n = len(p)
    if n < 3:
        return {"n": n}
    nz = (p != 0) & (g != 0)
    beta = float(np.polyfit(p, g, 1)[0]) if p.std() > 0 else None
    return {"n": n, "corr": round(float(np.corrcoef(p, g)[0, 1]), 3) if p.std() > 0 and g.std() > 0 else None,
            "sign_hit": round(float((np.sign(p[nz]) == np.sign(g[nz])).mean()), 3) if nz.any() else None,
            "beta": round(beta, 3) if beta is not None else None,
            "mae_bp": round(float(np.abs(g - p).mean() * 1e4), 1), "gap_abs_bp": round(float(np.abs(g).mean() * 1e4), 1)}


def review_one(df: pd.DataFrame, stock: pd.DataFrame | None, tf: str) -> tuple[dict, list[tuple]]:
    """一个永续：溢价（相对指数价）按时段、资金费、休市期间永续的涨跌对开盘跳空的解释力。"""
    step = pd.Timedelta(milliseconds=TF_MS[tf])
    df = df.sort_index()
    out: dict = {"bars": int(len(df)), "from": str(df.index.min())[:16], "to": str(df.index.max())[:16]}
    lab = session_labels(df.index) if tf == "1h" else None
    if lab is not None:
        vol = (df["close"] * df["volume"]).groupby(lab).sum()
        out["volume_share"] = {k: round(float(v / vol.sum()), 3) for k, v in vol.items()} if vol.sum() > 0 else {}
    if "index_close" in df and df["index_close"].notna().any():
        prem = (df["close"] / df["index_close"] - 1) * 1e4
        groups = prem.groupby(lab) if lab is not None else [("all", prem)]
        out["premium_bp"] = {k: {"median": _q(v, np.median), "mean_abs": _q(v.abs(), np.mean),
                                 "p95_abs": _q(v.abs(), lambda x: np.quantile(x, 0.95)), "n": int(v.notna().sum())}
                             for k, v in groups}
    if "funding" in df and df["funding"].notna().any():
        f = df["funding"].dropna()
        out["funding"] = {"settlements_bars": int(len(f)), "mean": float(f.mean()), "share_nonzero": round(float((f != 0).mean()), 3),
                          "annualized_pct": round(float(f.sum() / max((f.index.max() - f.index.min()).days, 1) * 365 * 100), 3),
                          "from": str(f.index.min())[:10]}
    events = []
    if tf == "1h" and stock is not None and len(stock):
        st = stock.copy()
        st["date"] = pd.to_datetime(st["time"], utc=True).dt.strftime("%Y-%m-%d")
        st = st.set_index("date")
        raw_open = st["open"] * st["close_raw"] / st["close"]
        for c, o, days in closures(df.index.min(), df.index.max()):
            dc, do = c.tz_convert("America/New_York").strftime("%Y-%m-%d"), o.tz_convert("America/New_York").strftime("%Y-%m-%d")
            pc, po = _price_at(df, c, step), _price_at(df, o, step)
            if pc is None or po is None or dc not in st.index or do not in st.index:
                continue
            events.append((float(po / pc - 1), float(raw_open[do] / st.at[dc, "close_raw"] - 1), days))
        out["closure_gap"] = gap_stats([e[0] for e in events], [e[1] for e in events])
        out["weekend_gap"] = gap_stats([e[0] for e in events if e[2] >= 3], [e[1] for e in events if e[2] >= 3])
    return out, events


def review(exchange: str, root: Path = ROOT, tf: str = "1h", tickers: list[str] | None = None) -> dict:
    reg = unique_by_ticker(load_registry(exchange, root))
    if tickers:
        reg = reg[reg["ticker"].str.upper().isin({t.upper() for t in tickers})]
    d, sd = Path(root) / "perps" / exchange / tf, Path(root) / "stocks"
    per, pooled, missing = {}, [], {"perp": [], "stock": []}
    for row in reg.to_dict("records"):
        p = d / f"{row['file']}.csv"
        if not p.exists():
            missing["perp"].append(row["file"])
            continue
        df = pd.read_csv(p, parse_dates=["time"]).set_index("time")
        df.index = pd.to_datetime(df.index, utc=True)
        sp = sd / f"{row['stock_symbol']}.csv"
        if not sp.exists():
            missing["stock"].append(row["stock_symbol"])
        per[row["ticker"]], ev = review_one(df, pd.read_csv(sp) if sp.exists() else None, tf)
        pooled.extend(ev)
    if not per:
        raise ValueError(f"{d} 下没有永续数据：先运行 usdata perp-data --exchange {exchange} --tf {tf}")
    prem = {}
    for s in ("regular", "extended", "closed", "all"):
        vals = [v["premium_bp"][s]["mean_abs"] for v in per.values() if s in (v.get("premium_bp") or {})
                and v["premium_bp"][s]["mean_abs"] is not None]
        if vals:
            prem[s] = {"median_of_mean_abs_bp": round(float(np.median(vals)), 2), "n_perps": len(vals)}
    fund = [v["funding"]["annualized_pct"] for v in per.values() if v.get("funding")]
    return {"exchange": exchange, "tf": tf, "generated_at": now_iso(), "n_perps": len(per), "missing": missing,
            "summary": {"premium": prem,
                        "funding_annualized_pct_median": round(float(np.median(fund)), 3) if fund else None,
                        "funding_share_zero": round(float(np.mean([v["funding"]["share_nonzero"] == 0 for v in per.values()
                                                                   if v.get("funding")])), 3) if fund else None,
                        "closure_gap": gap_stats([e[0] for e in pooled], [e[1] for e in pooled]),
                        "weekend_gap": gap_stats([e[0] for e in pooled if e[2] >= 3], [e[1] for e in pooled if e[2] >= 3])},
            "per_perp": per,
            "notes": ["时段按 K 线开始时间划分（1 小时 K 线跨 9:30 开盘时算在开盘前一个时段），是近似。",
                      "休市跳空检验：永续在“收盘 → 下次开盘”期间的涨跌（收盘和开盘时刻所在 K 线的开盘价）对比正股的实际跳空"
                      "（下次开盘价 / 收盘价，未复权）。相关和方向命中率高，说明休市时永续的走势已经包含了开盘信息；"
                      "低则休市时段的永续价格主要是噪声。",
                      "资金费历史只有交易所能给到的那一段（OKX 约最近 3 个月），之后靠每次手动更新累积。",
                      "数值都是描述统计，没有阈值，不做通过 / 不通过判定。"]}


def review_md(r: dict) -> str:
    s = r["summary"]
    L = [f"# 美股永续复核（{r['exchange']}，{r['tf']}）", "", f"生成时间：{r['generated_at']}；永续 {r['n_perps']} 个。", "",
         "## 汇总", "", "| 项目 | 值 |", "|---|---|"]
    for k, v in s["premium"].items():
        L.append(f"| 相对指数价溢价（{k} 时段，各合约平均绝对值的中位数） | {v['median_of_mean_abs_bp']} bp（{v['n_perps']} 个） |")
    L.append(f"| 资金费年化（中位数） | {s['funding_annualized_pct_median']} % |")
    L.append(f"| 资金费全为 0 的合约占比 | {s['funding_share_zero']} |")
    for k, name in (("closure_gap", "全部休市"), ("weekend_gap", "周末与长假")):
        g = s[k]
        L.append(f"| 休市跳空（{name}）：样本 / 相关 / 方向命中 / β | {g.get('n')} / {g.get('corr')} / {g.get('sign_hit')} / {g.get('beta')} |")
    L += ["", "## 逐个合约", "", "| 合约 | K 线 | 正常时段成交占比 | 溢价 regular / closed（平均绝对 bp） | 资金费年化 % | 休市跳空 n / 相关 / 命中 |",
          "|---|---|---|---|---|---|"]
    for t, v in sorted(r["per_perp"].items()):
        pb = v.get("premium_bp") or {}
        g = v.get("closure_gap") or {}
        L.append(f"| {t} | {v['bars']} | {(v.get('volume_share') or {}).get('regular', '')} | "
                 f"{(pb.get('regular') or {}).get('mean_abs', '')} / {(pb.get('closed') or {}).get('mean_abs', '')} | "
                 f"{(v.get('funding') or {}).get('annualized_pct', '')} | {g.get('n', '')} / {g.get('corr', '')} / {g.get('sign_hit', '')} |")
    if r["missing"]["perp"] or r["missing"]["stock"]:
        L += ["", f"缺永续数据：{', '.join(r['missing']['perp'][:30]) or '无'}；缺正股数据（不做跳空检验）："
                  f"{', '.join(r['missing']['stock'][:30]) or '无'}"]
    L += ["", "## 说明", ""] + [f"- {n}" for n in r["notes"]]
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------ 汇总
def show(root: Path = ROOT) -> dict:
    out = {}
    for sub in ("stocks", "fred", "cboe", *(f"perps/{e}/{tf}" for e in EXCHANGES for tf in ("1h", "1d"))):
        mans = sorted((root / sub).glob("*.manifest.json"))
        if not mans:
            if not sub.startswith("perps/"):
                out[sub] = {"files": 0}
            continue
        ms = [json.loads(m.read_text("utf-8")) for m in mans]
        out[sub] = {"files": len(ms), "rows": sum(m["rows"] for m in ms),
                    "oldest_fetch": min(m["fetched_at"] for m in ms), "newest_fetch": max(m["fetched_at"] for m in ms)}
    out["perp_registries"] = {e: int(len(load_registry(e, root))) for e in EXCHANGES if registry_path(e, root).exists()}
    return out
