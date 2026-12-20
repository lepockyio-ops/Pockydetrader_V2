"""v2.64 离线结果计算。按判断之后的 15 分钟 K 线模拟入场、止损、分批止盈和到期，扣手续费、止损滑点和资金费，
算出每笔净 R。不碰交易所、不读账户，同样的判断和数据永远得出同样的结果（重放靠这一点）。

规则与 v2.61 AgentPlan 一致：判断记录之后第一根收盘在入场区间内的 15m K 线挂单，之后的 K 线触及计划入场价按限价成交；
挂单前触及失效价作废；到 valid_until 未成交就到期。同一根 K 线里的冲突一律按不利顺序处理：
成交与止损同根时算止损，止损与目标同根时先算止损。离线模拟没有队列位置、部分成交和盘口冲击，只用于组间相对比较。"""
from __future__ import annotations

from datetime import timedelta

from s03ft import market

VERSION = "2.64-sim-1"
STEP = timedelta(minutes=15)


def load_bars(path):
    """读完整的 15m K 线（开盘时间、UTC）。乱序、重复、价格异常直接拒绝。"""
    import numpy as np
    import pandas as pd

    if path.suffix == ".csv":
        df = pd.read_csv(path, usecols=["time", *market.COLS])
        if not df.time.astype(str).str.contains(r"(?:Z|[+-]\d\d:\d\d)$").all():
            raise ValueError("CSV 开盘时间必须带时区")
        times = pd.to_datetime(df.time, utc=True, format="ISO8601")
    else:
        df = pd.read_feather(path, columns=["date", *market.COLS])
        if not isinstance(df.date.dtype, pd.DatetimeTZDtype):
            raise ValueError("Feather date 必须为带时区的时间列")
        times = df.date.dt.tz_convert("UTC")
    if times.isna().any() or not times.is_monotonic_increasing or times.duplicated().any():
        raise ValueError("15m K 线乱序、重复或时间无效")
    bars = df[market.COLS].astype(float)
    v = bars.to_numpy()
    if (not np.isfinite(v).all() or (bars[market.COLS[:4]] <= 0).any().any()
            or (bars.high < bars[["open", "close"]].max(axis=1)).any()
            or (bars.low > bars[["open", "close"]].min(axis=1)).any()):
        raise ValueError("15m OHLCV 数据异常")
    return [(t.to_pydatetime(), o, h, lo, c) for t, (o, h, lo, c) in
            zip(times, bars[["open", "high", "low", "close"]].itertuples(index=False, name=None))]


def load_funding(path):
    import pandas as pd

    if not path.exists():
        raise ValueError("缺少资金费率文件，拒绝计算")
    df = pd.read_feather(path)
    col = "funding_rate" if "funding_rate" in df.columns else "open"
    if col not in df.columns:
        raise ValueError("资金费率文件缺少费率列")
    times = market._tz_dates(df, "资金费率")
    rates = market._floats(df[col].tolist(), "资金费率")
    if any(abs(r) >= market.FUNDING_LIMIT for r in rates):
        raise ValueError("资金费率数值异常")
    return [(t.to_pydatetime(), r) for t, r in zip(times, rates)]


def _window(bars, start):
    """从 start 所在的 15m K 线开始的连续 K 线。中间缺一根就拒绝计算；数据还没到就返回空。"""
    first = start.replace(minute=start.minute - start.minute % 15, second=0, microsecond=0)
    out = [b for b in bars if b[0] >= first]
    if out and out[0][0] != first:
        raise ValueError("缺 K 线，拒绝计算")
    for prev, cur in zip(out, out[1:]):
        if cur[0] - prev[0] != STEP:
            raise ValueError("缺 K 线，拒绝计算")
    return out


def _missed(bars, ref, as_of, sim):
    """观望或没成交时，之后 miss_window_h 小时内价格从快照收盘价波动超过 miss_move_pct 的次数（0 或 1）。"""
    end = as_of + timedelta(hours=sim["miss_window_h"])
    win = [b for b in _window(bars, as_of) if b[0] < end]
    if not win or win[-1][0] + STEP < end:
        return None
    move = max(max(b[2] for b in win) / ref - 1, 1 - min(b[3] for b in win) / ref) * 100
    return move >= sim["miss_move_pct"]


def _funding_R(funding, fill_at, pieces, sign, entry, risk, period):
    """持仓期间每次结算按实际费率计：多头在正费率时付费。持有比例按结算时刻尚未平掉的部分。"""
    last_exit = max(p["at"] for p in pieces)
    if not funding or funding[-1][0] + period < last_exit:
        return None
    total = 0.0
    for t, rate in funding:
        if fill_at < t <= last_exit:
            held = sum(p["fraction"] for p in pieces if p["at"] >= t)
            total += sign * rate * entry * held / risk
    return total


def simulate(decision, snapshot, recorded_at, bars, funding, costs, sim, funding_period):
    """返回结果字典。status：wait / expired / invalidated / closed / open（数据还不够，暂不计算）。"""
    as_of = market._utc(snapshot["as_of"])
    ref = snapshot["frames"]["15m"]["close"]
    d = decision
    out = {"sim_version": VERSION, "view": d["view"]}
    if d["view"] == "wait":
        missed = _missed(bars, ref, as_of, sim)
        return {**out, "status": "open"} if missed is None else {**out, "status": "wait", "missed": missed}
    sign = 1 if d["view"] == "long" else -1
    entry, stop, invalid = d["entry_price"], d["stop"], d["invalidate"]
    lo, hi = d["entry_zone"]
    valid_until = market._utc(d["valid_until"])
    risk = abs(entry - stop)
    win = _window(bars, recorded_at)
    # 判断记录时刻所在的那根 K 线收盘在记录之后，所以它是“判断后第一根”。
    armed = fill_at = None
    state, idx = None, 0
    for idx, (t, o, h, l, c) in enumerate(win):
        if t >= valid_until:
            state = "expired"
            break
        touched_invalid = l <= invalid if sign == 1 else h >= invalid
        if armed is None:
            if touched_invalid:
                state = "invalidated"
                break
            if lo <= c <= hi:
                armed = t + STEP
            continue
        touched_entry = l <= entry <= h or (o <= entry if sign == 1 else o >= entry)
        if touched_entry:
            fill_at = t
            break
        if touched_invalid:
            state = "invalidated"
            break
    if state or fill_at is None:
        if state is None:
            if not win or win[-1][0] + STEP < valid_until:
                return {**out, "status": "open"}
            state = "expired"
        missed = _missed(bars, ref, as_of, sim)
        return {**out, "status": "open"} if missed is None else {**out, "status": state, "missed": missed}
    pieces, remaining, targets = [], 1.0, list(d["targets"])
    max_end = fill_at + timedelta(hours=sim["max_hold_h"])
    closed = False
    for j, (t, o, h, l, c) in enumerate(win[idx:]):
        end = t + STEP
        hit_stop = l <= stop if sign == 1 else h >= stop
        if hit_stop:
            # 成交那根也检查止损（不利顺序）；止损与目标同根先算止损。
            pieces.append({"fraction": remaining, "price": stop, "kind": "stop", "at": end})
            closed = True
            break
        if j > 0:
            while targets and (h >= targets[0]["price"] if sign == 1 else l <= targets[0]["price"]):
                tg = targets.pop(0)
                frac = min(tg["fraction"], remaining)
                pieces.append({"fraction": frac, "price": tg["price"], "kind": "target", "at": end})
                remaining -= frac
            if not targets or remaining <= 1e-12:
                closed = True
                break
        if end >= max_end:
            pieces.append({"fraction": remaining, "price": c, "kind": "timeout", "at": end})
            closed = True
            break
    if not closed:
        return {**out, "status": "open"}
    fund = _funding_R(funding, fill_at, pieces, sign, entry, risk, funding_period)
    if fund is None:
        return {**out, "status": "open"}
    fee, slip = costs["fee_pct"] / 100, costs["stop_slip_pct"] / 100
    gross = sum(p["fraction"] * (p["price"] - entry) * sign for p in pieces) / risk
    fee_R = fee * (entry + sum(p["fraction"] * p["price"] for p in pieces)) / risk
    slip_R = slip * sum(p["fraction"] * p["price"] for p in pieces if p["kind"] == "stop") / risk
    first = min(pieces, key=lambda p: (p["at"], p["kind"] != "stop"))
    r = lambda x: round(x, 10)  # 固定小数位，重放逐字节比较
    return {**out, "status": "closed", "fill_at": fill_at.isoformat(), "exit_at": max(p["at"] for p in pieces).isoformat(),
            "armed_at": armed.isoformat(),
            "exits": [{**p, "at": p["at"].isoformat(), "fraction": r(p["fraction"])} for p in pieces],
            "wrong_direction": first["kind"] == "stop",
            "gross_R": r(gross), "fee_R": r(fee_R), "slip_R": r(slip_R), "funding_R": r(fund),
            "net_R": r(gross - fee_R - slip_R - fund), "net_R_2x": r(gross - 2 * fee_R - 2 * slip_R - fund)}

