"""研究范围（v2.73）：筛因子时比较哪些标的。加密和美股分开，各用自己的池子，不混在同一个截面里。

- crypto-top（加密池，默认）：数据目录里的 USDT 永续，排除稳定币和美股永续，按过去 liquidity_days 天的成交额
  （close × volume）取前 top_n 个；上市（首个有效日期）不满 min_listing_days 天的不进池。每月初用**当时已有**的数据
  重新选一次（只用该月初之前的 K 线），避免用今天的排名回看过去（幸存者偏差）。
- ndx100（美股池）：纳斯达克 100 成分股的正股。成分股名单按抓取日期存快照；某个日期用当时最近的一份快照。
  早于第一份快照的日期只能用第一份快照，存在幸存者偏差，报告里写明。

成员表（membership）是布尔宽表：index = 时间，columns = 标的，True = 当天在池子里。因子在全部载入的标的上按时间序列
计算，评估时只保留当天在池子里的标的（截面算子 rank / zscore 仍在全部载入的标的上计算，见 RESEARCH_LAB.md）。
所有数值默认值都是示例值，由用户设定（用户 2026-12-21 采纳推荐值）。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

# 示例值（用户 2026-12-21 采纳推荐值）
DEFAULTS = {
    "crypto-top": {"top_n": 30, "min_listing_days": 90, "liquidity_days": 30, "min_assets": 10},
    "ndx100": {"min_assets": 50},
    "us-perps": {"min_assets": 20, "min_listing_days": 7},     # v2.76：交易所美股永续（永续自己的数据）
    "us-perps-long": {"min_assets": 30},                       # v2.76：同一批股票的正股长历史
}
STABLE = re.compile(r"(USDT|USDC|FDUSD|TUSD|BUSD|DAI|USDE|USDP|PYUSD|USD1|RLUSD|USDS|BFUSD|XUSD|EUR|EURI|AEUR|GBP)",
                    re.IGNORECASE)
NASDAQ100_URL = "https://api.nasdaq.com/api/quote/list-type/nasdaq100"
UA = "Mozilla/5.0 (X11; Linux x86_64) s03-research-universe/1.0"
_TICKER = re.compile(r"[A-Z][A-Z0-9.\-]{0,9}")


# ------------------------------------------------------------------ 加密池
def discover(source: str, data_dir: str | Path, tf: str) -> list[str]:
    """数据目录里有哪些标的（freqtrade：{COIN}_USDT_USDT-{tf}-futures.feather；csv：{COIN}.csv）。"""
    d = Path(data_dir)
    if source == "freqtrade":
        suffix = f"_USDT_USDT-{tf}-futures.feather"
        return sorted(p.name[: -len(suffix)] for p in d.glob(f"*{suffix}"))
    if source == "csv":
        return sorted(p.stem for p in d.glob("*.csv"))
    raise ValueError(f"数据源 {source} 不支持自动发现标的，请用 --coins 指定")


def crypto_candidates(coins: list[str], exclude: list[str] | None = None) -> tuple[list[str], dict[str, str]]:
    """排除稳定币和用户指定的标的（例如配置里 fw_asset_classes.us_equity 的美股永续）。返回保留的标的和排除原因。"""
    ex = {c.upper() for c in (exclude or [])}
    keep, dropped = [], {}
    for c in coins:
        if STABLE.fullmatch(c):
            dropped[c] = "稳定币"
        elif c.upper() in ex:
            dropped[c] = "排除名单（美股永续或用户指定）"
        else:
            keep.append(c)
    return keep, dropped


def liquidity_membership(close: pd.DataFrame, volume: pd.DataFrame, top_n: int, min_listing_days: int,
                         liquidity_days: int, freq: str = "MS") -> pd.DataFrame:
    """每月初按此前 liquidity_days 天的成交额取前 top_n，只用该月初之前的数据。"""
    if top_n < 1 or min_listing_days < 0 or liquidity_days < 1:
        raise ValueError("top_n ≥ 1、min_listing_days ≥ 0、liquidity_days ≥ 1")
    idx = close.index
    turnover = (close.astype(float) * volume.astype(float)).where(close.notna())
    first = {c: close[c].first_valid_index() for c in close.columns}
    out = pd.DataFrame(False, index=idx, columns=close.columns)
    if not len(idx):
        return out
    starts = pd.date_range(idx.min().normalize(), idx.max(), freq=freq, tz=idx.tz)
    if not len(starts) or starts[0] > idx.min():
        starts = starts.insert(0, idx.min())
    for i, d in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else None
        win = turnover[(turnover.index < d) & (turnover.index >= d - pd.Timedelta(days=liquidity_days))]
        if win.empty:
            continue
        last_bar = close[close.index < d].iloc[-1]
        score = {}
        for c in close.columns:
            f = first[c]
            if f is None or f > d - pd.Timedelta(days=min_listing_days) or pd.isna(last_bar[c]):
                continue                                              # 上市不满 / 已停止交易
            s = win[c].sum(min_count=1)
            if pd.notna(s) and s > 0:
                score[c] = float(s)
        chosen = sorted(score, key=lambda c: (-score[c], c))[:top_n]
        if chosen:
            rows = (idx >= d) & ((idx < end) if end is not None else True)
            out.loc[rows, chosen] = True
    return out


# ------------------------------------------------------------------ 成分股快照（美股池）
def _snap_path(dir_: str | Path, name: str, as_of: str) -> Path:
    return Path(dir_) / f"{name}-{as_of}.json"


def save_snapshot(dir_: str | Path, name: str, members: list[str], as_of: str, source: str) -> Path:
    """保存一份成分股快照；同一天已有快照时拒绝覆盖（快照是时间点记录）。"""
    members = sorted({m.strip().upper() for m in members if m and m.strip()})
    bad = [m for m in members if not _TICKER.fullmatch(m)]
    if bad:
        raise ValueError(f"代码格式不对：{bad[:5]}")
    if len(members) < 50:
        raise ValueError(f"只有 {len(members)} 个成分股，疑似抓取不完整，拒绝保存")
    datetime.strptime(as_of, "%Y-%m-%d")
    p = _snap_path(dir_, name, as_of)
    if p.exists():
        raise ValueError(f"{p.name} 已存在：快照不覆盖")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"name": name, "as_of": as_of, "source": source, "members": members},
                            ensure_ascii=False, indent=1), "utf-8")
    return p


def load_snapshots(dir_: str | Path, name: str) -> list[dict]:
    snaps = []
    for p in sorted(Path(dir_).glob(f"{name}-*.json")):
        d = json.loads(p.read_text("utf-8"))
        if d.get("name") != name or not d.get("members"):
            raise ValueError(f"{p.name} 格式不对")
        snaps.append(d)
    return sorted(snaps, key=lambda d: d["as_of"])


def snapshot_membership(index: pd.DatetimeIndex, columns: list[str], snaps: list[dict]) -> tuple[pd.DataFrame, list[str]]:
    """某个日期用 as_of ≤ 该日期的最近一份快照；早于第一份快照的日期用第一份，并记一条幸存者偏差说明。"""
    if not snaps:
        raise ValueError("没有成分股快照：先运行 universe fetch（或 universe import）")
    out = pd.DataFrame(False, index=index, columns=columns)
    notes = []
    asof = [pd.Timestamp(s["as_of"], tz="UTC") for s in snaps]
    for i, s in enumerate(snaps):
        lo = asof[i] if i else index.min() if len(index) else asof[i]
        hi = asof[i + 1] if i + 1 < len(snaps) else None
        rows = (index >= lo) & ((index < hi) if hi is not None else True)
        cols = [c for c in columns if c.upper() in set(s["members"])]
        out.loc[rows, cols] = True
    if len(index) and index.min() < asof[0]:
        notes.append(f"幸存者偏差：{str(index.min())[:10]} 至 {snaps[0]['as_of']} 之前的日期用的是 {snaps[0]['as_of']} "
                     f"的成分股名单（当时不在指数里的股票会被算进来，已退出的会缺失）")
    return out, notes


def parse_nasdaq100(js: dict) -> list[str]:
    """Nasdaq 网站成分股列表接口的返回（data.data.rows 或 data.rows，每行有 symbol）。"""
    data = (js or {}).get("data") or {}
    rows = (data.get("data") or {}).get("rows") if isinstance(data.get("data"), dict) else data.get("rows")
    if not rows:
        raise ValueError("返回里没有成分股列表（data.data.rows）")
    return [str(r.get("symbol") or "").strip().upper().replace("/", ".") for r in rows if r.get("symbol")]


def fetch_nasdaq100(get=None, timeout: float = 20.0) -> list[str]:
    """抓取当前的纳斯达克 100 成分股（公开接口，无需 Key）。get(url, headers, timeout) → dict，测试时替换。"""
    if get is None:
        import urllib.request

        def get(url, headers, timeout):
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
    return parse_nasdaq100(get(NASDAQ100_URL, {"User-Agent": UA, "Accept": "application/json"}, timeout))


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


# ------------------------------------------------------------------ 汇总
def listing_membership(index: pd.DatetimeIndex, columns: list[str], listed: dict[str, str],
                       min_listing_days: int, close: pd.DataFrame | None = None) -> pd.DataFrame:
    """v2.76 us-perps：上线满 min_listing_days 天才进池（避开刚上线的几天）；没有上线时间的（例如 Hyperliquid）
    用 close 里首个有效 K 线（v2.103：以前文档这样写、代码却从不放进池子）。不给 close 时没有上线时间的不进池。"""
    out = pd.DataFrame(False, index=index, columns=columns)
    for c in columns:
        start = pd.Timestamp(listed[c], tz="UTC") if listed.get(c) else None if close is None else close[c].first_valid_index()
        if start is not None:
            out[c] = index >= start + pd.Timedelta(days=min_listing_days)
    return out


def summary(member: pd.DataFrame, min_assets: int) -> dict:
    n = member.sum(axis=1)
    ok = n >= min_assets
    ever = [c for c in member.columns if member[c].any()]
    return {"members_ever": len(ever), "per_day_min": int(n[ok].min()) if ok.any() else 0,
            "per_day_max": int(n.max()) if len(n) else 0, "days_usable": int(ok.sum()),
            "usable_from": str(ok[ok].index.min())[:10] if ok.any() else None, "min_assets": min_assets,
            "first_members": sorted(member.columns[member.loc[ok[ok].index.min()]].tolist()) if ok.any() else [],
            "last_members": sorted(member.columns[member.iloc[-1]].tolist()) if len(member) else []}


def restrict(df: pd.DataFrame, member: pd.DataFrame) -> pd.DataFrame:
    """只保留当天在池子里的标的（其余为 NaN）。"""
    m = member.reindex(index=df.index, columns=df.columns, fill_value=False).astype(bool)
    return df.where(m, np.nan)
