"""Pockydetrader 框架基类：把“风控与执行”固定下来，策略只写信号。

继承 FrameworkStrategy 的策略只需要：
  1. 设置 timeframe、startup_candle_count；
  2. populate_indicators()：计算你要的指标（可用 @informative 引入其他周期）；
  3. populate_entry_trend()：在入场信号行设置 enter_long = 1（做多）或 enter_short = 1（做空），并写入列 fw_stop（绝对止损价：
     多单在入场价下方，空单在入场价上方）；可选写入 fw_entry_cap（最差可接受的入场价：多单是限价上限，例如“突破价 × 1.001”；
     空单是限价下限，例如“跌破价 × 0.999”），不写则按信号价成交；可选写入 fw_entry_price（挂单价，配置 fw_entry.mode = limit
     时使用，v2.19）与 fw_entry_mode（这一笔的下单方式 taker / maker / limit，配置 fw_entry.mode = auto 时生效，v2.20；
     默认 auto，见 fw_entry.py）；
  4. 可选：take_profit_legs()（分批止盈）、strategy_exit()（自定义离场）、populate_exit_trend()（离场信号）。

框架负责（策略只要不覆盖下面这些回调，就不能绕过）：
  - 入场计划随订单保存：信号行的 fw_stop / fw_entry_cap / 信号时间写进 enter_tag，存进数据库；
    定仓、杠杆、入场检查、成交后的止损都只读这一份计划，重启后也一样（v2.6）；
  - 止损护栏：按下单价检查，距离必须在 stop_min_pct–stop_max_pct；太近时按 stop_min_mode 放弃或改为下限；
    成交价比下单价更优、距离跌破下限时，止损放宽到下限（风险仍不超过下单时的预算）；
    止损不在成交价的正确一侧（多单不低于、空单不高于成交价）、超出上限、缺少计划或实际风险超预算：立即市价离场（fw_invalid_stop）；
  - 方向（v2.13）：多单与空单都支持；配置里的 fw_trade_direction（both / long / short）与 fw_pair_directions（按交易对覆盖）
    决定允许哪个方向，不允许的信号在生成时就被清掉、下单前再查一次；
  - 仓位：单笔风险 = 权益 × risk_per_trade（含往返成本与资金费预留）；名义价值 ≤ 1 倍权益；
    v2.23：risk_per_trade 与 max_open_risk 没有默认值，必须在配置 fw_limits 设定；max_hold_days 默认关闭（v2.45 删除 corr_threshold）；
  - 杠杆：强平距离 ≥ liq_to_stop_multiple × 止损距离，且 ≤ max_position_leverage 与交易所上限；
  - 入场前检查：新闻守卫（v2.25 含宏观发布窗口；官方事件日历守卫 v2.37 已删除）、
    总在险风险 ≤ max_open_risk、同方向净敞口 ≤ max_net_exposure_r。检查本身出错一律拒绝入场；
  - 交易所端止损（按绝对价格）、最长持有天数、Protections（连亏暂停、日/周故障保护、冷却）；
  - 资产类别（v2.14，fw_assets.py）：配置 fw_asset_classes 把交易对归到某个类别（例如 us_equity），按交易日历限制开仓时段、
    收盘 / 长假 / 个股事件前平仓，并用只能更严格的参数覆盖风险设置；交易所标为 TradFi 却没声明的合约拒绝入场。
已知限制见 docs/REFERENCE.md 的“已知问题”。
所有数值是示例值，不代表适合任何策略；在子类里用 framework_params 覆盖。需要 freqtrade 2026.11。
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
from pathlib import Path
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import IStrategy, stoploss_from_absolute

import fw_assets as A                                  # v2.14：资产类别（美股永续等非 24/7 标的）
import fw_venue as V                                   # v2.16：官方模拟盘守卫
import fw_entry as E                                   # v2.19：入场下单方式（taker / maker / limit）
import fw_ops as O                                     # v2.21：版本快照、执行记录、总开关
import fw_news as N                                    # v2.22：新闻事件（信号数据列、按方向守卫、影子账本）
import fw_regime as RG                                 # v2.35：行情状态（上涨 / 下跌 / 震荡，日线）
from fw_selection import SelectionMixin                 # v2.39：选币选股（默认关闭，配置 fw_selection）
from fw_sessions import make_calendar

logger = logging.getLogger(__name__)

# ============================================================== 框架参数（示例值）
FW_DEFAULTS = {
    # v2.23：以下四项不再有内置默认值（None）。单笔风险与总在险风险必须由你在配置 fw_limits 里设定，没设定拒绝启动；
    # 最长持仓默认关闭，设定了才生效。见 LIMIT_KEYS / limits_problems()。
    # v2.45（用户决定 2026-12-12）：删除相关性限制 corr_threshold，同方向风险由按 β 折算的净敞口 max_net_exposure_r 管。
    "risk_per_trade": None,
    "max_open_risk": None,
    "max_position_leverage": 30,
    "liq_to_stop_multiple": 3.0,
    "round_trip_cost": 2 * (0.0005 + 0.0003),       # 每边约 0.05% 手续费 + 0.03% 滑点（以你账户实际费率为准）
    "funding_est": 0.0001 * 3 * 10,                 # 每 8 小时 0.01% × 10 天
    "funding_cap_frac_of_stop": 0.2,                # 资金费预留不超过止损距离的 20%
    # Binance 维持保证金率随档位变化；这里取偏保守的估计值，上线前用交易所档位表核对
    "maint_margin_est": {"BTC": 0.004, "ETH": 0.005, "SOL": 0.01, "BNB": 0.01, "HYPE": 0.025, "_default": 0.025},
    "stop_min_pct": 0.8,
    "stop_max_pct": 3.0,
    "stop_min_mode": "skip",                        # skip / floor；研究方案 stop_floor 通过 S03_RESEARCH_OVERRIDES 切换（只在回测里）
    "max_hold_days": None,
    # 每个资产类别最多同时持有几笔（含挂着的入场单）。没有归入资产类别的交易对算 crypto；美股永续是 us_equity。
    # 用户设定；配置 fw_limits.max_positions 可改，某一类写 null 表示不限。freqtrade 自己的 max_open_trades 保持 -1（不限）。
    "max_positions": {"crypto": 5, "us_equity": 5},
    # 同方向净敞口上限（v2.29，审查中 4）：加密货币持仓按各币对 BTC 的 β（30 日日收益）折算，同方向合计风险最多相当于几笔单笔风险。
    # 例：持有 3 笔 β≈1 的多单后，第 4 笔 β≈1 的多单会让净敞口 ≈ 4 > 3，被拒绝；反方向的单（对冲）不受限。示例值；null 关闭。
    "max_net_exposure_r": 3.0,
    # 新闻事件（v2.22 起既是信号数据，也是按方向的守卫，见 fw_news.py）：
    #   news_file：Odaily 每 5 分钟写的 news_blocks.json（s03-news 定时器）；
    #   news_events_file：EQN 事件触发进程实时写的 news_events.json（s03-news-eqn 服务）；
    #   news_history_file：回测用的事件历史（fwresearch news history 生成；没有就不在回测里用新闻）。
    # 守卫按方向：利空只拦做多、利好只拦做空，交易所级事件（任何交易所，v2.32）只拦做多。文件超过 news_max_age_min 未更新 = 忽略（不卡住交易）并告警。
    "news_file": os.environ.get("S03_NEWS_FILE", ""),
    "news_events_file": os.environ.get("S03_NEWS_EVENTS_FILE", ""),
    "news_history_file": os.environ.get("S03_NEWS_EVENTS_HISTORY", ""),
    "news_venue": "",                               # 交易所级事件按哪个交易所算；空 = 配置里的交易所（没有配置时 binance）
    "news_max_age_min": 30.0,
    # 研究用压力方案 delay1：入场信号推迟 N 根 K 线（只在回测 / hyperopt 里生效，实盘与 dry-run 忽略）
    "research_entry_delay_bars": 0,
    # 研究用压力方案 fillthru（v2.19）：挂单模式（maker / limit）在回测里把挂单价往更难成交的方向挪这么多个百分点
    # （近似“价格要穿过挂单价才成交”，模拟排队与逆向选择）。只在回测 / hyperopt 里生效。
    "research_limit_penetration_pct": 0.0,
    # 成交价比下单价更优、按成交价算的止损距离低于下限时怎么办（v2.7，由你决定；研究方案 fill_exit / fill_keep 可对比）：
    #   widen：止损放宽到下限 + 0.02 个百分点（风险仍在预算内，但止损不在原结构位）——v2.6 的行为，默认
    #   exit ：立即离场（最贴近“结构太近就不做”，代价是一笔往返成本）
    #   keep ：保留原结构止损（违反距离下限）
    "better_fill_policy": "widen",
    # 入场单部分成交、撤剩余部分没有完成（freqtrade 拒绝撤单或撤单后仍是挂单）超过这么多秒：记错误日志（示例值）。
    # 只要还有部分成交的入场单挂着，框架就拒绝一切新开仓（不论是否超时）。监控进程另有 critical 告警（entry_partial_stuck）。
    "partial_fill_alert_sec": 60,
    # 引擎采用的止损与框架止损相差多少（相对比例）以内算“已采用”：覆盖交易所按价格精度取整（示例值）
    "stop_adopted_tol": 0.0005,
    # 框架止损保护（v2.10）：freqtrade 的 StoplossGuard 只统计 stop_loss / stoploss_on_exchange / trailing_stop_loss / liquidation，
    # 不统计框架的 fw_stop_crossed、fw_invalid_stop:*（都以 custom_exit 离场）。这里用同样的参数把两类合并计数（与 protections 一致）。
    "stop_guard_trades": 6,
    "stop_guard_lookback_min": 7 * 1440,
    "stop_guard_duration_min": 1440,
    # 交易所端止损单缺失（v2.21，审计 H3）：实盘开着交易所端止损时，有持仓却没有挂着的止损单超过这么多秒，框架以
    # fw_no_exchange_stop 市价离场（示例值）。freqtrade 下止损单遇到网络错误、限频、维护时只记日志、下一轮再试，
    # 而且实盘不再做本地止损检查，这段时间仓位没有止损。
    "stop_missing_exit_sec": 60,
}

# v2.23：用户在 freqtrade 配置里设定的限制（"fw_limits": {...}），优先级高于策略的 framework_params。
LIMIT_KEYS = ("risk_per_trade", "max_open_risk", "max_hold_days", "max_positions", "max_net_exposure_r")
# v2.45 删除的字段：已部署的配置里写着 null 时忽略（不必改配置就能升级）；写了数值就拒绝启动，免得你以为它还在生效
REMOVED_LIMIT_KEYS = {"corr_threshold": "v2.45 已删除相关性限制（同方向风险由 max_net_exposure_r 管）：从 fw_limits 删掉这一项"}
REQUIRED_LIMITS = ("risk_per_trade", "max_open_risk")


def config_limits(config: dict) -> dict:
    """配置 fw_limits → 参数（只取设了值的项）；字段名无效 ValueError。null 等于没设。"""
    raw = (config or {}).get("fw_limits") or {}
    if not isinstance(raw, dict):
        raise ValueError("fw_limits 必须是对象")
    for k, why in REMOVED_LIMIT_KEYS.items():
        if raw.get(k) is not None:
            raise ValueError(f"fw_limits.{k} = {raw[k]!r}：{why}")
    unknown = set(raw) - set(LIMIT_KEYS) - set(REMOVED_LIMIT_KEYS) - {"_说明"}
    if unknown:
        raise ValueError(f"fw_limits 含未知字段：{sorted(unknown)}；可用：{list(LIMIT_KEYS)}")
    out = {k: raw[k] for k in LIMIT_KEYS if raw.get(k) is not None}
    if isinstance(out.get("max_positions"), dict):          # 按类别合并：只写了一类时，其他类别沿用默认
        out["max_positions"] = {**FW_DEFAULTS["max_positions"], **out["max_positions"]}
    return out


def limits_problems(fw: dict) -> list[str]:
    """单笔风险、总在险风险必须设定且在 (0, 1) 之间，总在险 ≥ 单笔；最长持仓 > 0 天。"""
    probs = []
    for k in REQUIRED_LIMITS:
        v = fw.get(k)
        if v is None:
            probs.append(f"{k} 没有设定（v2.23 起没有默认值）：在配置 fw_limits 里填写，例如 \"fw_limits\": {{\"{k}\": …}}")
        elif not isinstance(v, (int, float)) or isinstance(v, bool) or not (0 < float(v) < 1):
            probs.append(f"{k} = {v!r} 无效：必须是 0 到 1 之间的小数（权益比例）")
    rp, mo = fw.get("risk_per_trade"), fw.get("max_open_risk")
    if not probs and float(mo) < float(rp):
        probs.append(f"max_open_risk {mo} 小于 risk_per_trade {rp}：一笔都开不了")
    for k, why in REMOVED_LIMIT_KEYS.items():                # 策略的 framework_params 里还写着数值
        if fw.get(k) is not None:
            probs.append(f"{k} = {fw[k]!r}：{why}")
    mp = fw.get("max_positions")
    if mp is not None:
        if not isinstance(mp, dict):
            probs.append("max_positions 必须是对象，例如 {\"crypto\": 5, \"us_equity\": 5}")
        else:
            bad = {k: v for k, v in mp.items()
                   if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0)}
            if bad:
                probs.append(f"max_positions 的值必须是不小于 0 的整数或 null（不限）：{bad}")
    ne = fw.get("max_net_exposure_r")
    if ne is not None and (isinstance(ne, bool) or not isinstance(ne, (int, float)) or float(ne) <= 0):
        probs.append(f"max_net_exposure_r = {ne!r} 无效：正数（单笔风险的倍数），或 null 关闭")
    h = fw.get("max_hold_days")
    if h is not None and (isinstance(h, bool) or not isinstance(h, (int, float)) or float(h) <= 0):
        probs.append(f"max_hold_days = {h!r} 无效：正数天数，或 null 关闭")
    return probs


# 研究方案可以覆盖的参数（v2.8）：由研究脚本通过环境变量 S03_RESEARCH_OVERRIDES（JSON）传入，
# 优先级高于策略的 framework_params，且只在回测 / hyperopt 里生效（实盘与 dry-run 一律忽略）。
# v2.7 用 S03_STOP_MIN_MODE 等环境变量改 FW_DEFAULTS，策略的 framework_params 会把它覆盖掉，方案实际没跑（外部审查 v2.7 P2）。
RESEARCH_KEYS = ("stop_min_mode", "research_entry_delay_bars", "better_fill_policy", "research_limit_penetration_pct")
# 压力方案（v2.9，外部审查 v2.8 P2-2）：框架要求的最低集合，策略不能去掉；默认集合里其余的方案，去掉要在
# research_stress_waivers 里写明理由（例如纯市价入场的策略去掉 delay1），理由写进清单和判定报告。
MIN_RESEARCH_STRESS = ("cost2x", "stopslip")
DEFAULT_RESEARCH_STRESS = ("cost2x", "delay1", "stopslip", "clusterstop")   # v2.29：clusterstop = 多笔同时止损滑点加倍
RESEARCH_RUNMODES = ("backtest", "hyperopt")
# 止损类离场原因：freqtrade 自带的 + 框架的（v2.10）。研究的 stopslip 压力与框架止损保护都按这一份分类。
ENGINE_STOP_EXITS = ("stop_loss", "stoploss_on_exchange", "trailing_stop_loss", "liquidation")
FW_STOP_EXIT_PREFIXES = ("fw_stop_crossed", "fw_invalid_stop", "fw_no_exchange_stop")   # v2.21：止损单缺失离场也算止损类


def is_stop_exit(reason) -> bool:
    r = str(reason or "")
    return r in ENGINE_STOP_EXITS or r.startswith(FW_STOP_EXIT_PREFIXES)


DIRECTIONS = ("both", "long", "short")
# v2.53 第一步写 preset / risk_scale / verified；v2.67–v2.68 第二步另写 mode / pairs / change_id / strategy_idea（都由白名单代理写入）
AGENT_KEYS = frozenset({"preset", "risk_scale", "verified", "applied_at", "testnet_target", "mode", "pairs", "change_id", "strategy_idea"})


def direction_allows(direction: str, is_short: bool) -> bool:
    """方向设置是否允许这个方向。设置值无效时报错（调用方按“拒绝入场”处理）。"""
    if direction not in DIRECTIONS:
        raise ValueError(f"fw_trade_direction 必须是 {DIRECTIONS} 之一，收到 {direction!r}")
    return direction == "both" or (direction == "short") == bool(is_short)


# ============================================================== 纯函数（便于测试）
def stop_distance(entry: float, stop: float, is_short: bool = False) -> float:
    """止损距离（相对入场价的比例，止损在正确一侧时为正）：多单 (入场 − 止损) / 入场，空单 (止损 − 入场) / 入场。"""
    return ((stop - entry) if is_short else (entry - stop)) / entry


def guarded_stop(entry: float, stop: float | None, fw: dict, is_short: bool = False) -> float | None:
    """框架止损护栏：返回合规的止损价，或 None（放弃入场）。多单止损必须在入场价下方，空单在上方（v2.13）。"""
    if stop is None or stop != stop or entry <= 0:
        return None
    dist = stop_distance(entry, stop, is_short) * 100
    if dist <= 0:
        return None
    if dist < fw["stop_min_pct"]:
        if fw["stop_min_mode"] != "floor":
            return None
        stop = entry * (1 + fw["stop_min_pct"] / 100) if is_short else entry * (1 - fw["stop_min_pct"] / 100)
        dist = fw["stop_min_pct"]
    if dist > fw["stop_max_pct"]:
        return None
    return stop


def stake_for(equity: float, stop_dist: float, leverage: float, fw: dict = FW_DEFAULTS) -> float:
    """保证金 = 名义价值 / 杠杆；名义价值 = 权益 × 单笔风险 / (止损距离 + 往返成本 + 资金费预留)，且 ≤ 1 倍权益。"""
    if fw.get("risk_per_trade") is None:
        raise ValueError("risk_per_trade 没有设定（配置 fw_limits）")
    funding = min(fw["funding_est"], fw["funding_cap_frac_of_stop"] * stop_dist)
    notional = equity * fw["risk_per_trade"] / (stop_dist + fw["round_trip_cost"] + funding)
    notional = min(notional, equity)
    return notional / max(leverage, 1.0)


def isolated_leverage(stop_dist: float, max_lev: float, mm: float, fw: dict = FW_DEFAULTS) -> int:
    """逐仓杠杆 = min(上限, 交易所上限, floor(1 / (k × 止损距离 × (1 − mm) + mm)))，k = liq_to_stop_multiple。
    多空用同一个近似（强平距离约为 1/杠杆 − 维持保证金率；空单的强平价在上方，距离同样近似，模型推断）。"""
    raw = 1.0 / (fw["liq_to_stop_multiple"] * stop_dist * (1 - mm) + mm)
    return int(max(1, min(fw["max_position_leverage"], max_lev, math.floor(raw))))


PLAN_PREFIX = "fw|"
RG_CODES = {"up": "u", "down": "d", "range": "r"}
RV_CODES = {"high": "h", "low": "l"}
RB_CODES = {"broad_up": "u", "mixed": "m", "broad_down": "d"}       # v2.49：开仓时的市场广度（b=）                                  # v2.46：开仓时的波动状态（v=）
RA_CODES = {"leading": "l", "neutral": "n", "lagging": "g"}            # v2.39：开仓时的单币趋势分桶（a=）           # v2.36：入场计划里的行情状态（g=）


def encode_plan(stop, cap, ts, user: str = "", entry=None, mode=None, news=None, regime=None, asset=None, route=None,
                vol=None, breadth=None) -> str:
    """入场计划 → enter_tag（freqtrade 把它存进订单与交易，最长 255 字符）。entry：limit 模式的挂单价（v2.19，可选）；
    mode：这个信号的下单方式（v2.20，auto 模式用，可选）。"""
    sv = f"{float(stop):.10g}" if stop is not None and stop == stop else "nan"
    cv = f"{float(cap):.10g}" if cap is not None and cap == cap else ""
    tag = f"{PLAN_PREFIX}s={sv}|c={cv}|t={int(pd.Timestamp(ts).timestamp())}"
    if entry is not None and entry == entry and float(entry) > 0:
        tag += f"|e={float(entry):.10g}"
    if isinstance(mode, str) and mode.strip():
        tag += f"|m={mode.strip().lower()[:8].replace('|', '')}"
    if isinstance(news, str) and news.strip():                 # v2.22：这一笔是按哪个新闻事件开的
        tag += f"|n={news.strip()[:24].replace('|', '').replace('=', '')}"
    if regime is not None:                                     # v2.36：信号那根 K 线的行情状态（u / d / r；? = 未知）
        tag += f"|g={regime}"
    if asset is not None:                                      # v2.39：信号那根 K 线的单币趋势分桶（l / n / g；? = 未知）
        tag += f"|a={asset}"
    if vol is not None:                                        # v2.46：信号那根 K 线的波动状态（h / l；? = 未知）
        tag += f"|v={vol}"
    if breadth is not None:                                    # v2.49：信号那根 K 线的市场广度（u / m / d；? = 未知）
        tag += f"|b={breadth}"
    if isinstance(route, str) and route.strip():               # v2.40：策略路由下开这笔的子策略（类名）
        tag += f"|k={route.strip()[:40].replace('|', '').replace('=', '')}"
    return (tag + f"|u={user}")[:255] if user else tag


def decode_plan(tag) -> dict | None:
    """enter_tag → {"stop", "cap", "t", "user"}；不是框架写的或止损无效时返回 None。"""
    if not isinstance(tag, str) or not tag.startswith(PLAN_PREFIX):
        return None
    parts = {}
    rest = tag[len(PLAN_PREFIX):]
    while rest:                                            # u= 一定在最后，用户标签里可以有 “|”
        p, _, rest = rest.partition("|")
        k, _, v = p.partition("=")
        if k == "u":
            parts["u"] = v + ("|" + rest if rest else "")
            break
        parts[k] = v
    try:
        stop = float(parts["s"])
        cap = float(parts["c"]) if parts.get("c") else None
        t = int(parts.get("t") or 0)
        entry = float(parts["e"]) if parts.get("e") else None
    except (KeyError, ValueError):
        return None
    if stop != stop or stop <= 0:
        return None
    return {"stop": stop, "cap": cap, "t": t, "user": parts.get("u", ""), "entry": entry, "mode": parts.get("m") or None,
            "news": parts.get("n") or None, "regime": {"u": "up", "d": "down", "r": "range"}.get(parts.get("g") or ""),
            "asset": {"l": "leading", "n": "neutral", "g": "lagging"}.get(parts.get("a") or ""), "route": parts.get("k") or None,
            "vol": {"h": "high", "l": "low"}.get(parts.get("v") or ""),
            "breadth": {"u": "broad_up", "m": "mixed", "d": "broad_down"}.get(parts.get("b") or "")}


def _utc(s) -> pd.Timestamp:
    t = pd.Timestamp(s)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


# ============================================================== 基类
class FrameworkStrategy(SelectionMixin, IStrategy):
    INTERFACE_VERSION = 3
    can_short = True                           # v2.13：多空都支持；实际允许哪个方向由配置 fw_trade_direction / fw_pair_directions 决定
    process_only_new_candles = True
    minimal_roi = {"0": 100}                   # 关掉默认 ROI 离场
    stoploss = -0.99                           # 仅作兜底；实际止损按 fw_stop 的绝对价格
    use_custom_stoploss = True
    trailing_stop = False
    position_adjustment_enable = True          # 分批止盈用部分平仓
    max_entry_position_adjustment = 0          # 不加仓
    use_exit_signal = True                     # 允许策略用 populate_exit_trend 离场

    is_template = False                        # 空白模板设为 True（框架自检会提示“未配置策略”）
    # 研究：上线判定必须通过的压力方案（随策略而定，v2.7）。可选：cost2x（手续费与滑点加重）、delay1（入场推迟一根 K 线）、
    # stopslip（止损离场再扣额外滑点，事后近似）。例如只用市价入场的策略可以去掉 delay1；止损很窄的策略应保留 stopslip。
    # 改动要写进策略规格（docs/STRATEGY_TEMPLATE.md），并在 research plan / portfolio 之前定好。
    research_stress: tuple = DEFAULT_RESEARCH_STRESS   # 不能去掉 MIN_RESEARCH_STRESS；去掉 delay1 要在下面写理由
    research_stress_waivers: dict = {}                 # 例如 {"delay1": "只用市价单入场，信号到下单没有排队等待"}
    research_stop_slip: float = 0.002          # stopslip 方案每次止损额外扣的滑点（名义价值的比例，示例值）
    framework_params: dict = {}                # 子类覆盖框架参数，例如 {"risk_per_trade": 0.003}
    risk_scaling: dict | None = None           # v2.24：弹性风险（回撤越深，单笔与总在险风险越小），见 fw_ops.scale_settings；配置 fw_risk_scaling 覆盖
    uses_news: bool = False                    # v2.22：True = 框架给数据框加新闻列（news_bias 等，见 fw_news.py）；研究要求新闻事件历史
    # v2.36：策略槽位（fw_regime.slots 用）与可以按行情改的参数（fw_regime.params 用），见 fw_regime.py。
    regime_slot: str | None = None             # 例如 "trend"；None = 不属于任何槽位（slots 设定后不会开仓）
    regime_params: dict = {}                   # {"名": {"base": 原值, "type": int | float, "min", "max"} 或 {"base", "choices"}}

    @property
    def fw(self) -> dict:
        return {**FW_DEFAULTS, **(self.framework_params or {}), **config_limits(getattr(self, "config", None) or {}),
                **self._research_overrides()}

    # ---------------------------------------------------------- 资产类别（v2.14）
    def _classes(self) -> dict:
        cfg = getattr(self, "config", None) or {}
        key = json.dumps(cfg.get("fw_asset_classes") or {}, sort_keys=True, default=str)
        cache = getattr(self, "_classes_cache", None)
        if cache and cache[0] == key:
            return cache[1]
        classes = A.parse_classes(cfg)
        cals = {n: make_calendar(c["calendar"], **(c["calendar_params"] or {})) for n, c in classes.items()}
        by_pair = {p: n for n, c in classes.items() for p in c["pairs"]}
        self._classes_cache = (key, (classes, cals, by_pair))
        return self._classes_cache[1]

    def asset_class(self, pair: str | None) -> str | None:
        """交易对所属的资产类别名：先看 pairs 里的显式声明，再看 auto_tradfi（v2.18：交易所标为 TradFi、不在排除名单里）；
        都不是返回 None（按加密货币 24x7 处理；若交易所标为 TradFi，入场检查会拒绝）。"""
        if not pair:
            return None
        classes, _, by_pair = self._classes()
        if pair in by_pair:
            return by_pair[pair]
        if any(c["auto_tradfi"] for c in classes.values()):
            cfg = getattr(self, "config", None) or {}
            return A.auto_class(classes, pair, self._market(pair), cfg.get("fw_tradfi_markers"))
        return None

    def fw_for(self, pair: str | None) -> dict:
        """这个交易对生效的框架参数：框架参数 + 所属类别的 params（只能更严格，放宽会报错 → 调用方拒绝入场）。"""
        name = self.asset_class(pair)
        if not name:
            return self.fw
        return A.merge_params(self.fw, self._classes()[0][name]["params"], name)

    def version(self) -> str | None:
        """Freqtrade 每次 show_config 都调用。仅在本次启动完成且实际接口通过校验时返回模拟盘标记。"""
        cfg = getattr(self, "config", None) or {}
        if not getattr(self, "_fw_started", False) or cfg.get("fw_testnet_only") is not True:
            return None
        ex = getattr(getattr(self, "dp", None), "_exchange", None)
        if not V.agent_testnet_ok(cfg, self._runmode(), ex):
            return None
        target = {"exchange": cfg["exchange"]["name"], "bot_name": cfg["bot_name"]}
        return V.testnet_version(target, cfg.get("fw_agent") or {}, cfg.get("initial_state") == "paused")

    def _testnet_problems(self) -> list[str]:
        """fw_testnet_only（v2.16）：核对 freqtrade 实际使用的 ccxt 对象只连官方测试环境。回测 / hyperopt 不下单，不检查。"""
        cfg = getattr(self, "config", None) or {}
        ag = cfg.get("fw_agent") or {}
        ex = getattr(getattr(self, "dp", None), "_exchange", None)
        if ag and "testnet_target" not in ag and self._runmode() not in RESEARCH_RUNMODES:
            if cfg.get("dry_run") is not True or self._runmode() != "dry_run":
                return ["本地模拟盘 Agent 方案不能用于其他环境"]
        if "testnet_target" in ag:
            target = ag["testnet_target"]
            if (not V.valid_target(target) or target["bot_name"] != cfg.get("bot_name")
                    or target["exchange"] != (cfg.get("exchange") or {}).get("name")
                    or cfg.get("initial_state") != "paused" or cfg.get("force_entry_enable", False) is not False
                    or (cfg.get("order_types") or {}).get("stoploss_on_exchange") is not True
                    or not V.agent_testnet_ok(cfg, self._runmode(), ex)):
                return ["Agent 官方模拟盘授权与当前实例或保护设置不符"]
            return []
        if not cfg.get("fw_testnet_only") or self._runmode() in RESEARCH_RUNMODES:
            return []
        apis = [a for a in (getattr(ex, "_api", None), getattr(ex, "_api_async", None)) if a is not None]
        return V.venue_problems((cfg.get("exchange") or {}).get("name"), apis, getattr(ex, "_exchange_ws", None) is not None)

    def version_info(self, refresh: bool = False) -> dict:
        """代码文件哈希与最终生效参数（v2.21）。启动时计算一次并缓存。"""
        if refresh or getattr(self, "_fw_snap", None) is None:
            self._fw_snap = O.version_snapshot(self.strategy_files(), self.fw, getattr(self, "config", None) or {})
        return self._fw_snap

    def _live_exchange_stop(self) -> bool:
        """实盘（非 dry-run、非回测）且开着交易所端止损：这时 freqtrade 不做本地止损检查，止损只靠交易所上的止损单。"""
        cfg = getattr(self, "config", None) or {}
        return (cfg.get("dry_run") is False and bool((self.order_types or {}).get("stoploss_on_exchange"))
                and self._runmode() not in RESEARCH_RUNMODES)

    def _kill_state(self) -> dict:
        cfg = getattr(self, "config", None) or {}
        ks = O.kill_settings(cfg)
        if not ks["enabled"] or self._runmode() in RESEARCH_RUNMODES:
            return {}
        return O.load_kill_state(O.kill_state_path(cfg, ks))

    def _fetch_tickers(self, pairs: list[str]) -> dict:
        """v2.31（审查遗留 2）：一次批量请求取全部持仓的行情，不重试（不走 freqtrade 带重试的 fetch_ticker，也不写它的 tickers 缓存）。
        交易所不支持批量或请求失败 → 空字典（调用方退回收盘价），主循环最多等一次请求的超时。"""
        if not pairs:
            return {}
        try:
            api = self.dp._exchange._api
            if not api.has.get("fetchTickers"):
                return {}
            return api.fetch_tickers(list(pairs)) or {}
        except Exception:                                   # noqa: BLE001
            return {}

    def _live_prices(self, pairs: list[str]) -> dict:
        """{pair: (价格, 来源)}：标记价 → 最新成交价（批量行情）→ 最后一根已收盘 K 线的收盘价。"""
        tks = self._fetch_tickers(pairs)
        out = {}
        for pair in pairs:
            tk = tks.get(pair) or {}
            px = None
            for k, src in (("markPrice", "mark"), ("last", "last")):
                v = tk.get(k)
                if v:
                    px = (float(v), src)
                    break
            if px is None:
                df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
                px = (float(df["close"].iloc[-1]), "close") if df is not None and not df.empty else (None, "none")
            out[pair] = px
        return out

    def _live_price(self, pair: str) -> tuple[float | None, str]:
        """实时价格（v2.29，审查中 1；v2.31 改为批量、不重试）。返回 (价格, 来源)。"""
        return self._live_prices([pair])[pair]

    def _equity_with_upnl(self) -> float:
        """当前权益估计 = freqtrade 的可用资金（余额 + 占用保证金）+ 持仓浮动盈亏。
        v2.29：浮亏按实时价（标记价 / 最新价）计算；都取不到时才用最后一根收盘价，并记一次 warning。"""
        eq = float(self.wallets.get_total_stake_amount())
        trades = [t for t in Trade.get_trades_proxy(is_open=True) if t.amount]
        prices = self._live_prices(sorted({t.pair for t in trades}))
        for t in trades:
            px, src = prices[t.pair]
            if px is None:
                continue
            if src == "close" and getattr(self, "_kill_px_warned", None) != t.pair:
                logger.warning("总开关：%s 取不到实时价，按最后一根收盘价估算浮亏（可能滞后一根 K 线）", t.pair)
                self._kill_px_warned = t.pair
            eq += float(t.calc_profit(px))
        return eq

    def _market(self, pair: str) -> dict | None:
        dp = getattr(self, "dp", None)
        fn = getattr(dp, "market", None)
        try:
            return fn(pair) if fn else None
        except Exception:                                  # noqa: BLE001
            return None

    def _asset_block(self, pair: str, now: datetime) -> str | None:
        """资产类别的入场检查：未声明的 TradFi 合约、交易时段、个股事件。返回拒绝原因或 None。"""
        cfg = getattr(self, "config", None) or {}
        name = self.asset_class(pair)
        if not name:
            if A.is_tradfi_market(self._market(pair), cfg.get("fw_tradfi_markers")):
                return "交易所标为 TradFi（股票 / 商品）合约，但没有在 fw_asset_classes 里声明"
            return None
        classes, cals, _ = self._classes()
        cls, now = classes[name], (now if now.tzinfo else now.replace(tzinfo=timezone.utc))
        why = A.entry_block(cls, cals[name], now)
        if why:
            return f"{name}：{why}"
        problem, events = A.events_status(cls, now)
        if problem and cls["events_required"] and self._runmode() not in RESEARCH_RUNMODES:
            return f"{name}：{problem}"
        hit = A.event_hit(cls, events, A.event_symbols(pair, cls), now, cal=cals[name])
        if hit:
            return f"{name}：个股事件 {hit[0]} {hit[1].isoformat()}"
        return None

    def session_scale(self, pair: str | None, now: datetime | None = None) -> float:
        """v2.30：美股等有交易时段的类别，标的休市时新开仓的单笔风险系数（closed_entry_risk_scale，用户设定）；其他情况 1。"""
        name = self.asset_class(pair)
        if not name:
            return 1.0
        classes, cals, _ = self._classes()
        now = now or datetime.now(timezone.utc)
        now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return A.session_risk_scale(classes[name], cals[name], now)

    def _sizing_dist(self, pair: str | None, dist: float, scale: float) -> float:
        """v2.31：休市开仓时定仓用的距离 = max(止损距离, closed_gap_floor_pct)。"""
        name = self.asset_class(pair)
        return A.sizing_distance(self._classes()[0][name] if name else None, scale, dist)

    def _asset_exit(self, pair: str, now: datetime) -> str | None:
        name = self.asset_class(pair)
        if not name:
            return None
        classes, cals, _ = self._classes()
        cls, now = classes[name], (now if now.tzinfo else now.replace(tzinfo=timezone.utc))
        why = A.session_exit(cls, cals[name], now)
        if why:
            return why
        if cls["flat_before_event"]:
            _, events = A.events_status(cls, now)
            hit = A.event_hit(cls, events, A.event_symbols(pair, cls), now, before_only=True)
            if hit:
                return f"fw_equity_event:{hit[0]}"
        return None

    def _runmode(self) -> str:
        return getattr(getattr(getattr(self, "dp", None), "runmode", None), "value", "") or ""

    def _research_overrides(self) -> dict:
        """研究方案的参数覆盖（只在回测 / hyperopt 里生效）。JSON 无效或含未知参数时报错：研究不能悄悄跑错方案。"""
        raw = os.environ.get("S03_RESEARCH_OVERRIDES", "")
        if not raw or self._runmode() not in RESEARCH_RUNMODES:
            return {}
        ov = json.loads(raw)
        if not isinstance(ov, dict):
            raise ValueError("S03_RESEARCH_OVERRIDES 必须是 JSON 对象")
        unknown = set(ov) - set(RESEARCH_KEYS)
        if unknown:
            raise ValueError(f"S03_RESEARCH_OVERRIDES 含不允许的参数：{sorted(unknown)}")
        return ov

    def _apply_strategy_params(self) -> dict:
        """v2.75 预验证（参数平原）：研究脚本经环境变量 S03_STRATEGY_PARAMS（JSON）临时改策略参数，只在回测 / hyperopt 里生效。
        只能改策略 regime_params 里声明过的数值参数，类型和范围按声明核对；改的是这个实例，不改类本身。"""
        raw = os.environ.get("S03_STRATEGY_PARAMS", "")
        if not raw or self._runmode() not in RESEARCH_RUNMODES:
            return {}
        ov = json.loads(raw)
        if not isinstance(ov, dict):
            raise ValueError("S03_STRATEGY_PARAMS 必须是 JSON 对象")
        spec = {k: dict(v) for k, v in (self.regime_params or {}).items()}
        for k, v in ov.items():
            d = spec.get(k)
            if d is None or "choices" in d:
                raise ValueError(f"S03_STRATEGY_PARAMS.{k}：只能改策略 regime_params 里声明过的数值参数")
            t = d.get("type", float)
            ok = (isinstance(v, int) and not isinstance(v, bool)) if t is int else \
                (isinstance(v, (int, float)) and not isinstance(v, bool))
            if not ok or not d.get("min", -math.inf) <= v <= d.get("max", math.inf):
                raise ValueError(f"S03_STRATEGY_PARAMS.{k} 必须是 {t.__name__}，在 {d.get('min')}–{d.get('max')} 之间")
            d["base"] = v
            setattr(self, k, v)
        self.regime_params = spec
        logger.warning("研究运行：策略参数临时改为 %s（只在回测里生效）", ov)
        return ov

    def trade_direction(self, pair: str | None = None) -> str:
        """这个交易对允许的方向（v2.13）：配置 fw_pair_directions[pair] 优先，否则 fw_trade_direction，默认 both。
        在配置文件里设置（用户设定），不写在策略里：同一个策略可以按账户只做多、只做空或多空都做。"""
        cfg = getattr(self, "config", None) or {}
        per = cfg.get("fw_pair_directions") or {}
        d = per.get(pair) if pair and pair in per else cfg.get("fw_trade_direction", "both")
        direction_allows(d, False)                     # 校验取值（无效时报错）
        return d

    def side_allowed(self, pair: str, is_short: bool) -> bool:
        return direction_allows(self.trade_direction(pair), is_short)

    def bot_start(self, **kwargs) -> None:
        """启动时校验方向设置：取值无效直接报错（不让机器人带着无效设置运行）。子类覆盖时调用 super().bot_start()。"""
        self._fw_started = False
        cfg = getattr(self, "config", None) or {}
        self._apply_strategy_params()                      # v2.75：参数平原的临时参数（只在回测里生效）
        if cfg.get("fw_sim_only") and (self._runmode() == "live" or cfg.get("dry_run") is False):
            raise ValueError("这个配置标了 fw_sim_only（只用于模拟盘与回测，v2.15）：不能用于实盘；实盘请用你自己审核过的配置")
        lp = limits_problems(self.fw)                      # v2.23：单笔风险、总在险风险必须设定（配置 fw_limits 或策略）
        if lp and not self.is_template:
            raise ValueError("风险限制设置有问题：" + "；".join(lp))
        rs = self.scaling_settings()                       # v2.24：弹性风险；取值无效时报错
        ag = cfg.get("fw_agent") or {}
        if ag.get("mode") == "bounds":                      # v2.67：第二步（全权运营）；取值无效时报错
            logger.warning("agent 全权运营：交易对 %s，风险 × %s（%s 变更）", sorted(self._agent_pairs() or ()),
                           self._agent_risk_scale(), ag.get("applied_at"))
        elif ag:                                            # v2.53：agent 按方案切换（叠加配置）；取值无效时报错
            logger.warning("agent 方案：%s%s，风险 × %s（%s 切换）", ag.get("preset"), "" if ag.get("verified") else "（未经验证）",
                           self._agent_risk_scale(), ag.get("applied_at"))
        rg = self.regime_settings()                        # v2.35：行情状态；取值无效时报错
        RG.check_params(rg, self.regime_params)            # v2.36：params 里的策略参数必须是策略声明过的
        if rg["slots"] is not None and not self.is_template and not (self.regime_slots() & set(rg["slots"].values())):
            raise ValueError(f"fw_regime.slots 里没有这个策略的槽位（{sorted(self.regime_slots()) or None}）：设定后它永远不会开仓")
        if rg["gate"]:
            logger.info("行情状态过滤已打开：%s；状态未知时 %s", rg["allow"], rg["unknown"])
        if rg["slots"] is not None:
            logger.info("策略槽位：%s；本策略槽位 %s", rg["slots"], sorted(self.regime_slots()))
        if rg["params"]["enabled"]:
            logger.info("按行情改参数已打开：%s", rg["params"])
        self.validate_settings()                           # v2.36：策略自己的配置校验（可选）
        if not self.is_template:
            logger.info("风险设置：单笔 %s、总在险 %s（来源：%s）；持仓数上限 %s；弹性风险：%s", self.fw.get("risk_per_trade"),
                        self.fw.get("max_open_risk"),
                        "配置 fw_limits" if set(config_limits(cfg)) & set(REQUIRED_LIMITS) else "策略默认值",
                        self.fw.get("max_positions") or "不限", (f"开启，最大回撤 {rs['max_dd_pct']}%，分档 {rs['tiers']}"
                                                                              if rs["enabled"] else "关闭"))
        ep = E.config_problems(cfg)                        # v2.19：入场下单方式
        if ep:
            raise ValueError("入场下单方式设置有问题：" + "；".join(ep))
        ks = O.kill_settings(cfg)                          # v2.21：总开关（可选，默认关闭）；取值无效时报错
        if ks["enabled"]:
            logger.warning("总开关已启用：当日权益回撤 ≥ %s%% 时全部平仓并停止开仓（状态文件 %s）",
                           ks["daily_dd_pct"], O.kill_state_path(cfg, ks))
        snap = self.version_info(refresh=True)             # v2.21：代码与生效参数的哈希
        logger.info("框架版本：代码 %s，参数 %s；文件 %s", snap["code_hash"][:12], snap["params_hash"][:12],
                    {k: (v or "")[:12] for k, v in snap["code"].items()})
        logger.info("最终生效参数：%s", json.dumps(snap["params"], ensure_ascii=False, sort_keys=True, default=str))
        logger.info("入场下单方式：%s", self.entry_settings()["mode"])
        ns = N.settings(cfg)                               # v2.22：新闻设置；取值无效时报错
        if self.uses_news:
            logger.info("新闻信号：已启用（事件文件 %s / %s）；实盘新闻单：%s", self.fw.get("news_events_file") or "未设置",
                        self.fw.get("news_file") or "未设置",
                        "真实下单" if ns["live_orders"] else "只写影子账本（fw_news.live_orders = false）")
        tp = self._testnet_problems()
        if tp:
            raise ValueError("模拟盘守卫检查失败（fw_testnet_only / fw_agent）：" + "；".join(tp))
        if cfg.get("fw_testnet_only") and self._runmode() not in RESEARCH_RUNMODES:
            logger.warning("官方模拟盘模式：订单发往 %s 的测试环境（虚拟资金）", (cfg.get("exchange") or {}).get("name"))
        self.trade_direction()
        for p in (cfg.get("fw_pair_directions") or {}):
            self.trade_direction(p)
        logger.info("交易方向：默认 %s；按交易对覆盖：%s", self.trade_direction(), cfg.get("fw_pair_directions") or "无")
        classes = self._classes()[0]                                  # 资产类别（v2.14）：结构、日历、参数只能更严格
        for name, c in classes.items():
            A.merge_params(self.fw, c["params"], name)
            if c["pairs"]:
                logger.info("资产类别 %s（日历 %s）：%s", name, c["calendar"], ",".join(c["pairs"]))
        wl = ((cfg.get("exchange") or {}).get("pair_whitelist")) or []
        undeclared = [p for p in wl if not self.asset_class(p) and A.is_tradfi_market(self._market(p), cfg.get("fw_tradfi_markers"))]
        if undeclared:
            logger.error("白名单里有交易所标为 TradFi 的合约，但没有声明资产类别（会一直拒绝入场）：%s", ",".join(undeclared))
        self._fw_started = True

    @property
    def protections(self):
        fw = self.fw
        return [
            {"method": "StoplossGuard", "lookback_period": fw["stop_guard_lookback_min"], "trade_limit": fw["stop_guard_trades"],
             "stop_duration": fw["stop_guard_duration_min"], "only_per_pair": False},
            {"method": "MaxDrawdown", "calculation_mode": "equity", "lookback_period": 1440,
             "trade_limit": 1, "stop_duration": 1440, "max_allowed_drawdown": 0.02},
            {"method": "MaxDrawdown", "calculation_mode": "equity", "lookback_period": 7 * 1440,
             "trade_limit": 1, "stop_duration": 7 * 1440, "max_allowed_drawdown": 0.04},
            {"method": "CooldownPeriod", "stop_duration": 60},
        ]

    # ---------------------------------------------------------- 策略可覆盖的钩子
    def validate_settings(self) -> None:
        """策略自己的配置校验（v2.36，可选覆盖）：bot_start 时调用，取值无效时抛 ValueError。策略不要覆盖 bot_start。"""
        return None

    def entry_quote(self, pair, entry_tag):
        """需要实时复查的策略可以在风控拒单前记录失效。"""
        return None

    def reserve_entry(self, pair, order_type, amount, rate, entry_tag, side, current_time, quote) -> bool:
        """所有框架检查通过后的额外否决点。只有独立计划策略需要占用记录。"""
        return True

    def cancel_pending_plan(self, pair, trade, current_time) -> bool:
        return False

    def record_plan_fill(self, pair, trade, order, current_time) -> None:
        pass

    def sync_plan_orders(self) -> None:
        """独立计划策略每轮核对订单，其他策略无操作。"""
        pass

    def entry_risk_scale(self, entry_tag) -> float:
        """v2.79：这一单的风险系数，乘到单笔风险上（只会更严）。默认 1；临场单（AgentLive）返回交易员给的 risk_scale 与风险份额之积。
        必须在 (0, 1] 之间，否则不入场。"""
        return 1.0

    def regime_slots(self) -> set:
        """这个策略占用的槽位（v2.40）：普通策略 = {regime_slot}；策略路由 = 挂了子策略的全部槽位。"""
        return {self.regime_slot} - {None}

    def strategy_files(self) -> list:
        """写进版本快照的策略文件（v2.40：策略路由还要加上子策略的文件）。"""
        import inspect

        try:
            return [inspect.getfile(type(self))]
        except (TypeError, OSError):
            return []

    def manage_plan_stop(self, trade: Trade, current_rate: float, current_time: datetime) -> None:
        """成交后收紧止损的请求入口（v2.65，独立计划策略用），其他策略无操作。只能通过 tighten_stop 改止损。"""
        return None

    def tighten_stop(self, trade: Trade, new_stop: float, current_rate: float) -> str | None:
        """把止损收紧到 new_stop。返回 None 表示已生效，否则返回拒绝原因。只能收紧，不能放宽；
        新止损必须在当前价的保护侧，且离当前价至少 stop_min_pct，避免一挂上就触发。分批目标不随之改变。"""
        sp = self._bind_stop(trade)
        short = bool(getattr(trade, "is_short", False))
        try:
            new, rate = float(new_stop), float(current_rate)
        except (TypeError, ValueError):
            return "invalid_price"
        if sp is None or not (new == new and rate == rate) or new <= 0 or rate <= 0:
            return "invalid_price"
        if (new <= sp) if not short else (new >= sp):
            return "not_tighter"
        if stop_distance(rate, new, short) * 100 < self.fw_for(trade.pair)["stop_min_pct"] - 1e-9:
            return "too_close_to_price"
        history = list(trade.get_custom_data("stop_history") or [])
        trade.set_custom_data("stop_history", history + [[float(sp), new]])
        trade.set_custom_data("stop_px", new)
        logger.info("%s 止损收紧：%s → %s", trade.pair, sp, new)
        return None

    @staticmethod
    def entry_stop(trade: Trade) -> float | None:
        """成交后第一次绑定的止损（v2.102）：分批止盈的 1R 基准，不随收紧移动。"""
        history = trade.get_custom_data("stop_history")
        sp = history[0][0] if history else trade.get_custom_data("stop_px")
        return None if sp is None else float(sp)

    def take_profit_legs(self, trade: Trade) -> list[tuple[float, float, str]]:
        """分批止盈：[(R 倍数, 占初始仓位比例, 标签)]，例如 [(2.0, 0.5, "tp_2R")]。默认不分批。"""
        return []

    def strategy_exit(self, pair: str, trade: Trade, current_time: datetime, current_rate: float,
                      last_row: pd.Series | None) -> str | None:
        """自定义离场（返回离场原因字符串）。last_row 为最新一行已分析数据。默认无。"""
        return None

    # ---------------------------------------------------------- 入场计划：随订单保存在 enter_tag
    def advise_entry(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """freqtrade 生成入场信号后，把每个信号行的计划止损、限价上限和信号时间写进 enter_tag。
        之后的定仓、杠杆、入场检查、成交后的止损都只读这份计划，不再“重新找最近一次信号”
        （v2.5 之前的做法：挂单期间出现新信号、成交价更优或重启后，止损可能换成别的或丢失）。"""
        if self.uses_news and dataframe is not None and not dataframe.empty:
            dataframe = self._add_news_columns(dataframe, metadata)
        if dataframe is not None and not dataframe.empty:   # v2.35：行情状态列，所有策略都有
            dataframe = self._add_regime_columns(dataframe, metadata)
        df = super().advise_entry(dataframe, metadata)
        if df is None or df.empty or not ({"enter_long", "enter_short"} & set(df.columns)):
            return df
        sides = [c for c in ("enter_long", "enter_short") if c in df.columns]
        df = self._apply_selection(df, (metadata or {}).get("pair"))   # v2.39：选币选股（默认关闭），所有策略都经过这里
        df["_fw_rg"] = df["regime"] if "regime" in df else float("nan")   # v2.36：信号行的状态，随 delay1 一起推迟
        df["_fw_ra"] = df["regime_asset"] if "regime_asset" in df else float("nan")   # v2.39：单币趋势分桶
        df["_fw_rv"] = df["regime_vol"] if "regime_vol" in df else float("nan")       # v2.46：波动状态
        df["_fw_rb"] = df["regime_breadth"] if "regime_breadth" in df else float("nan")   # v2.49：市场广度
        delay = int(self.fw.get("research_entry_delay_bars") or 0)
        if delay > 0 and self._runmode() in RESEARCH_RUNMODES:
            cols = [c for c in (*sides, "fw_stop", "fw_entry_cap", "fw_entry_price", "fw_entry_mode", "fw_news_ev", "enter_tag", "_fw_rg", "_fw_ra", "_fw_rv", "_fw_rb", "fw_priority",
                                "fw_route")
                    if c in df.columns]
            df[cols] = df[cols].shift(delay)
            for c in sides:
                df[c] = df[c].fillna(0)
        pair = (metadata or {}).get("pair")
        for c in sides:                                    # v2.13：配置不允许的方向，信号在这里清掉（回测与实盘一致）
            if not self.side_allowed(pair, c == "enter_short"):
                df[c] = 0
        self._apply_regime_gate(df, pair, sides, "_fw_rg")  # v2.35 / v2.36：gate、槽位、params.unknown = skip
        vol24 = self._vol24(df, pair)                       # v2.29：过去 24 小时成交额（与 VolumePairList 同一算法）
        pit = (getattr(self, "config", None) or {}).get("fw_pit_filters")
        if pit and self._runmode() in RESEARCH_RUNMODES:   # v2.29（审查高 1）：按当时的流动性与上市天数选币
            keep = self._pit_ok(df, pair, vol24, pit)
            for c in sides:
                df.loc[~keep & (df[c] == 1), c] = 0
        m = pd.Series(False, index=df.index)
        for c in sides:
            m |= df[c] == 1
        self._record_signals(pair, df, m, vol24)          # v2.29（审查低 3）：名额按优先级分配要看到同一时刻的全部信号
        if not m.any():
            return df
        nan = pd.Series(float("nan"), index=df.index)
        stop = (df["fw_stop"] if "fw_stop" in df else nan)[m]
        cap = (df["fw_entry_cap"] if "fw_entry_cap" in df else nan)[m]
        ent = (df["fw_entry_price"] if "fw_entry_price" in df else nan)[m]          # v2.19：limit 模式的挂单价
        mod = (df["fw_entry_mode"] if "fw_entry_mode" in df else pd.Series(None, index=df.index, dtype=object))[m]   # v2.20
        nev = (df["fw_news_ev"] if "fw_news_ev" in df else pd.Series(None, index=df.index, dtype=object))[m]   # v2.22
        user = df["enter_tag"][m].fillna("").astype(str) if "enter_tag" in df else pd.Series("", index=df.index[m])
        rgc = [RG_CODES.get(RG.state_name(v), "?") for v in df["_fw_rg"][m]]          # v2.36：开仓时的行情状态
        rac = [RA_CODES.get(RG.asset_name(v), "?") for v in df["_fw_ra"][m]]         # v2.39：开仓时的单币趋势分桶
        rvc = [RV_CODES.get(RG.vol_name(v), "?") for v in df["_fw_rv"][m]]           # v2.46：开仓时的波动状态
        rbc = [RB_CODES.get(RG.breadth_name(v), "?") for v in df["_fw_rb"][m]]       # v2.49：开仓时的市场广度
        rte = (df["fw_route"] if "fw_route" in df else pd.Series(None, index=df.index, dtype=object))[m]   # v2.40：策略路由的子策略
        df.loc[m, "enter_tag"] = [encode_plan(sv, cv, tv, "" if uv.startswith(PLAN_PREFIX) else uv, ev, md if isinstance(md, str) else None,
                                              nv if isinstance(nv, str) else None, gv, av, kv if isinstance(kv, str) else None, wv, bv)
                                  for sv, cv, tv, uv, ev, md, nv, gv, av, kv, wv, bv
                                  in zip(stop, cap, df["date"][m], user, ent, mod, nev, rgc, rac, rte, rvc, rbc)]
        return df

    # ---------------------------------------------------------- 行情状态（v2.35，fw_regime.py）
    def regime_settings(self) -> dict:
        return RG.settings(getattr(self, "config", None))

    def regime_reference(self, pair: str | None) -> str | None:
        """判断行情状态看哪个交易对：加密货币默认看 BTC（crypto_reference = pair 时看自己）；归入资产类别的（美股永续等）
        看 class_reference 里给这一类指定的合约（v2.46，例如 QQQ 永续），没指定时看自己。"""
        if not pair:
            return None
        cls = self.asset_class(pair)
        if cls:
            return self.regime_settings()["class_reference"].get(cls) or pair
        return self._btc_pair(pair) if self.regime_settings()["crypto_reference"] == "btc" else pair

    def _regime_warn(self, key: str, msg: str, *args) -> None:
        seen = getattr(self, "_regime_warned", None)
        if seen is None:
            seen = self._regime_warned = set()
        if key not in seen:
            seen.add(key)
            logger.warning(msg, *args)

    def regime_daily(self, ref: str) -> DataFrame | None:
        """参考标的的日线行情状态（按最后一根日线缓存）。取不到日线时返回 None。"""
        st = self.regime_settings()
        try:
            daily = self.dp.get_pair_dataframe(ref, "1d")
        except Exception:                                   # noqa: BLE001
            daily = None
        if daily is None or daily.empty:
            return None
        key = (ref, len(daily), str(daily["date"].iloc[-1]), json.dumps(st, sort_keys=True))
        cache = getattr(self, "_regime_cache", None)
        if cache is None:
            cache = self._regime_cache = {}
        if key not in cache:
            for k in [k for k in cache if k[0] == ref]:
                del cache[k]
            cache[key] = RG.daily_regime(daily, st)
        return cache[key]

    def _add_regime_columns(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """给数据框加 regime 列（1 上涨 / -1 下跌 / 0 震荡 / NaN 未知）：参考标的 D 日日线收盘后才生效，没有前视。
        出错或取不到日线时整列 NaN 并记一次警告（gate 打开时按 unknown 处理）。"""
        df = dataframe.copy()
        pair = (metadata or {}).get("pair") or ""
        df["regime"] = float("nan")
        df["regime_vol"] = float("nan")
        try:
            ref = self.regime_reference(pair)
            reg = self.regime_daily(ref) if ref else None
            if reg is None:
                self._regime_warn(f"nodata:{ref}", "行情状态：取不到 %s 的日线，regime 为未知", ref)
                return self._add_breadth_column(self._add_asset_column(df, pair), pair)
            df["regime"] = RG.align(df["date"], reg, self.timeframe)
            if df["regime"].isna().all():
                self._regime_warn(f"short:{ref}", "行情状态：%s 的日线不够 %d 根，regime 为未知（startup_candle_count 太小或历史不足）",
                                  ref, RG.warmup_days(self.regime_settings()) + 1)
            vol = self.regime_vol_daily(ref)                # v2.46（A8）：波动状态，同一个参考标的
            if vol is not None:
                df["regime_vol"] = RG.align(df["date"], vol, self.timeframe)
                if df["regime_vol"].isna().all():
                    self._regime_warn(f"vshort:{ref}", "波动状态：%s 的日线不够 %d 根，regime_vol 为未知（只影响记录和波动缩放）",
                                      ref, RG.vol_warmup_days(self.regime_settings()) + 1)
            self._regime_notify(ref, reg, vol)              # v2.46（A11）：状态切换提醒（只在实盘 / dry-run）
        except Exception:                                   # noqa: BLE001
            logger.exception("行情状态列生成出错（按未知处理）：%s", pair)
            df["regime"] = float("nan")
            df["regime_vol"] = float("nan")
        return self._add_breadth_column(self._add_asset_column(df, pair), pair)

    def _add_breadth_column(self, df: DataFrame, pair: str) -> DataFrame:
        """v2.49（A7）：regime_breadth 列（1 broad_up / 0 mixed / -1 broad_down / NaN 未知），D 日日线收盘后才生效。
        范围是白名单里和这个交易对同一类别（加密货币 / 美股永续…）的交易对。breadth.combine 打开时改写 regime。"""
        df["regime_breadth"] = float("nan")
        if not pair:
            return df
        try:
            tab = self.regime_breadth_daily(pair, df["date"].iloc[-1] if len(df) else None)
            if tab is None or tab.empty:
                self._regime_warn(f"breadth_nodata:{self.position_class(pair)}", "市场广度：%s 类别取不到日线，regime_breadth 为未知",
                                  self.position_class(pair))
                return df
            df["regime_breadth"] = RG.align(df["date"], tab, self.timeframe)
            if self.regime_settings()["breadth"]["combine"] and "regime" in df:
                df["regime"] = RG.combine_breadth(df["regime"].to_numpy(), df["regime_breadth"].to_numpy())
        except Exception:                                   # noqa: BLE001
            logger.exception("市场广度列生成出错（按未知处理）：%s", pair)
            df["regime_breadth"] = float("nan")
        return df

    def regime_breadth_daily(self, pair: str, asof=None) -> DataFrame | None:
        """v2.49：pair 所在类别的日线市场广度。按（类别、成员、asof 所在的日期）缓存：白名单有几百个交易对时，
        每个交易对都重新取一遍全类别日线代价太大，所以同一天、同一批成员只算一次（日线一天只变一次）。"""
        st = self.regime_settings()
        cls = self.position_class(pair)
        try:
            wl = list(self.dp.current_whitelist())
        except Exception:                                   # noqa: BLE001
            wl = []
        members = tuple(sorted({p for p in [*wl, pair] if self.position_class(p) == cls}))
        day = str(pd.Timestamp(asof).floor("D")) if asof is not None else ""
        key = (cls, members, day, json.dumps([st["asset"], st["breadth"]], sort_keys=True))
        cache = getattr(self, "_breadth_cache", None)
        if cache is None:
            cache = self._breadth_cache = {}
        got = cache.get(key)
        if got is None or got[1] is not None and time.monotonic() >= got[1]:
            daily = {}
            for p in members:
                try:
                    d = self.dp.get_pair_dataframe(p, "1d")
                except Exception:                           # noqa: BLE001
                    d = None
                if d is not None and not d.empty:
                    daily[p] = d
            for k in [k for k in cache if k[0] == cls]:
                del cache[k]
            elig = {p: e for p, e in ((p, self._pit_daily(p, d)) for p, d in daily.items()) if e is not None}   # v2.51
            # v2.102：有成员没取到日线时只缓存 60 秒（示例值），不再整天沿用缺数据的结果
            again = None if len(daily) == len(members) else time.monotonic() + 60
            got = cache[key] = (RG.daily_breadth(daily, st, elig or None) if daily else None, again)
        return got[0]

    def regime_vol_daily(self, ref: str) -> DataFrame | None:
        """v2.46：参考标的的日线波动状态（按最后一根日线缓存）。取不到日线时返回 None。"""
        st = self.regime_settings()
        try:
            daily = self.dp.get_pair_dataframe(ref, "1d")
        except Exception:                                   # noqa: BLE001
            daily = None
        if daily is None or daily.empty or not {"date", "high", "low", "close"} <= set(daily.columns):
            return None
        key = (ref, len(daily), str(daily["date"].iloc[-1]), json.dumps(st["vol"], sort_keys=True))
        cache = getattr(self, "_vol_cache", None)
        if cache is None:
            cache = self._vol_cache = {}
        if key not in cache:
            for k in [k for k in cache if k[0] == ref]:
                del cache[k]
            cache[key] = RG.daily_vol(daily, st)
        return cache[key]

    def _regime_notify(self, ref: str, reg: DataFrame | None, vol: DataFrame | None) -> None:
        """v2.46（A11）：参考标的最新一根已收盘日线的状态（方向 + 波动）和上次看到的不同 → 记一条切换事件。
        只在实盘 / dry-run；启动后第一次看到不算切换；同一个参考标的只记一次（多个交易对共用 BTC 时不重复）。"""
        st = self.regime_settings()
        if not st["notify"] or self._runmode() in RESEARCH_RUNMODES or reg is None or reg.empty:
            return
        d = RG.state_name(reg["regime"].iloc[-1])
        w = RG.vol_name(vol["regime"].iloc[-1]) if vol is not None and not vol.empty else None
        day = str(pd.Timestamp(reg["date"].iloc[-1]).date())
        last = getattr(self, "_regime_seen", None)
        if last is None:
            last = self._regime_seen = {}
        prev = last.get(ref)
        last[ref] = (d, w)
        if prev is None or prev == (d, w) or d is None:
            return
        names = {"up": "上涨", "down": "下跌", "range": "震荡", "high": "高波动", "low": "低波动", None: "未知"}
        slots = st["slots"] or {}
        slot = slots.get(d) if st["slots"] is not None else None
        msg = (f"[fw_regime] {ref} 行情状态切换（{day} 日线收盘）：{names[prev[0]]}·{names[prev[1]]} → {names[d]}·{names[w]}"
               + (f"；开新仓的槽位：{slot or '空置'}" if st["slots"] is not None else ""))
        logger.info(msg)
        rec = {"ts": pd.Timestamp.now(tz="UTC").isoformat(), "ref": ref, "day": day, "from": list(prev), "to": [d, w],
               "slot": slot, "msg": msg}
        try:
            udir = (getattr(self, "config", None) or {}).get("user_data_dir")
            if udir:
                path = Path(udir) / "logs" / "fw_regime_events.jsonl"
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:                                   # noqa: BLE001
            logger.exception("写状态切换事件失败：%s", ref)
        try:
            self.dp.send_msg(msg)
        except Exception:                                   # noqa: BLE001
            pass

    def regime_asset_daily(self, pair: str) -> DataFrame | None:
        """v2.39：交易对自己的日线趋势分桶（按最后一根日线缓存）。取不到日线时返回 None。"""
        st = self.regime_settings()
        try:
            daily = self.dp.get_pair_dataframe(pair, "1d")
        except Exception:                                   # noqa: BLE001
            daily = None
        if daily is None or daily.empty:
            return None
        key = (pair, len(daily), str(daily["date"].iloc[-1]), st["asset"]["fast"], st["asset"]["slow"])
        cache = getattr(self, "_asset_cache", None)
        if cache is None:
            cache = self._asset_cache = {}
        if key not in cache:
            for k in [k for k in cache if k[0] == pair]:
                del cache[k]
            cache[key] = RG.daily_asset(daily, st)
        return cache[key]

    def _add_asset_column(self, df: DataFrame, pair: str) -> DataFrame:
        """v2.39：regime_asset 列（1 leading / 0 neutral / -1 lagging / NaN 未知），D 日日线收盘后才生效。只记录，不拦信号。"""
        df["regime_asset"] = float("nan")
        if not pair:
            return df
        try:
            tab = self.regime_asset_daily(pair)
            if tab is None:
                self._regime_warn(f"asset_nodata:{pair}", "单币趋势分桶：取不到 %s 的日线，regime_asset 为未知", pair)
                return df
            df["regime_asset"] = RG.align(df["date"], tab, self.timeframe)
        except Exception:                                   # noqa: BLE001
            logger.exception("单币趋势分桶列生成出错（按未知处理）：%s", pair)
            df["regime_asset"] = float("nan")
        return df

    def _apply_regime_gate(self, df: DataFrame, pair: str | None, sides: list, col: str = "regime") -> None:
        """按行情状态清掉信号（默认都关闭：只算不拦）：
        - gate（v2.35）：按 allow 清掉不允许的方向；
        - slots（v2.36）：当前状态的槽位不是这个策略的 regime_slot（或空置）就清掉；
        - params.unknown = skip（v2.36）：params 打开且状态未知时清掉。"""
        st = self.regime_settings()
        if col not in df:
            return
        state = df[col]
        for c in sides:
            short = c == "enter_short"
            ok = pd.Series(True, index=df.index)
            if st["gate"]:
                ok &= state.map(lambda v: RG.allowed(v, short, st)).astype(bool)
            if st["slots"] is not None:
                mine = self.regime_slots()
                ok &= state.map(lambda v: any(RG.slot_allows(v, sl, st) for sl in mine) if mine
                                else RG.slot_allows(v, None, st)).astype(bool)
            p = st["params"]
            if p["enabled"] and p["unknown"] == "skip":
                ok &= state.notna()
            blocked = (df[c] == 1) & ~ok
            if blocked.any():
                df.loc[blocked, c] = 0

    def regime_param(self, df: DataFrame, name: str) -> pd.Series:
        """按每一行的行情状态取策略参数（v2.36）。在 populate_entry_trend 里用（regime 列由框架在这之前加好）。
        params 关闭、状态未知或震荡时 = 策略原值。"""
        st, spec = self.regime_settings(), self.regime_params
        base = spec[name]["base"]
        if not st["params"]["enabled"] or "regime" not in df:
            return pd.Series([base] * len(df), index=df.index, dtype=object if "choices" in spec[name] else None)
        vals = {s: RG.param_value(st, spec, name, s) for s in RG.STATES}
        return df["regime"].map(lambda v: vals.get(RG.state_name(v), base))

    def regime_param_values(self, name: str) -> list:
        """这个参数在各状态下可能用到的全部取值（populate_indicators 里按它们分别算指标）。"""
        st, spec = self.regime_settings(), self.regime_params
        out = [spec[name]["base"]] + [RG.param_value(st, spec, name, s) for s in RG.PARAM_STATES]
        return list(dict.fromkeys(out))

    def trade_regime(self, trade) -> str | None:
        """这笔交易开仓时的行情状态（入场计划里的 g=）；v2.36 之前开的仓或状态未知返回 None。"""
        plan = decode_plan(getattr(trade, "enter_tag", None))
        return plan.get("regime") if plan else None

    def trade_param(self, trade, name: str):
        """按开仓时的行情状态取参数（离场类参数用，持仓期间不变）。"""
        return RG.param_value(self.regime_settings(), self.regime_params, name, self.trade_regime(trade))

    def _regime_risk_scale(self, entry_tag) -> float:
        plan = decode_plan(entry_tag)
        st = self.regime_settings()
        return (RG.risk_scale(st, plan.get("regime") if plan else None)
                * RG.vol_risk_scale(st, plan.get("vol") if plan else None))

    # ---------------------------------------------------------- 选币与名额（v2.29）
    _signal_reg: dict = {}
    _pit_start: dict = {}

    def _vol24(self, df: DataFrame, pair: str | None) -> pd.Series:
        """每根 K 线时点的过去 24 小时成交额，与 freqtrade VolumePairList 的 K 线算法相同：
        成交量 × 典型价 ×（成交量按张数时）合约面值；交易所给的是计价币成交量时直接用。"""
        try:
            from freqtrade.exchange import timeframe_to_seconds
            n = max(1, round(86400 / timeframe_to_seconds(self.timeframe)))
            ex = getattr(self.dp, "_exchange", None)
            if ex is not None and ex.get_option("ohlcv_volume_currency") != "base":
                qv = df["volume"].astype(float)
            else:
                cs = (ex.get_contract_size(pair) or 1.0) if ex is not None and ex.get_option("ohlcv_volume_in_contracts") else 1.0
                qv = df["volume"].astype(float) * (df["high"] + df["low"] + df["close"]).astype(float) / 3 * float(cs)
            return qv.rolling(n, min_periods=n).sum()
        except Exception:                                   # noqa: BLE001
            return pd.Series(float("nan"), index=df.index)

    def _first_daily(self, pair: str):
        try:
            d = self.dp.get_pair_dataframe(pair, "1d")
            return None if d is None or d.empty else pd.Timestamp(d["date"].iloc[0])
        except Exception:                                   # noqa: BLE001
            return None

    def _pit_listed_from(self, pair: str):
        """按当时的上市天数过滤时，这个交易对从哪天起算“已上市”：本地日线的第一根；
        日线从全体最早的日期就开始（下载起点早于它上市前），按“一直已上市”处理，返回 None。"""
        first = self._first_daily(pair)
        if "global" not in FrameworkStrategy._pit_start:
            firsts = [f for f in (self._first_daily(p) for p in self.dp.current_whitelist()) if f is not None]
            FrameworkStrategy._pit_start["global"] = min(firsts) if firsts else None
        g = FrameworkStrategy._pit_start["global"]
        if first is not None and (g is None or first > g + pd.Timedelta(days=1)):
            return first
        return None

    def _pit_ok(self, df: DataFrame, pair: str, vol24: pd.Series, pit: dict) -> pd.Series:
        """回测时按当时的条件选币：过去 24 小时成交额 ≥ min_quote_volume，且已上市 ≥ min_days_listed 天。
        上市日按本地日线的第一根推断；某个币的日线从全体最早的日期就开始，说明数据下载起点早于它上市前，按“已上市足够久”处理。"""
        keep = pd.Series(True, index=df.index)
        mv = pit.get("min_quote_volume")
        if mv:
            keep &= vol24.fillna(0) >= float(mv)
        md = pit.get("min_days_listed")
        if md:
            first = self._pit_listed_from(pair)
            if first is not None:
                keep &= pd.to_datetime(df["date"], utc=True) >= first + pd.Timedelta(days=float(md))
        return keep

    def _pit_daily(self, pair: str, d: DataFrame) -> pd.Series | None:
        """v2.51（幸存者偏差）：日线逐日是否满足当时的条件（fw_pit_filters），给选币排名和市场广度的成员池用。
        当天成交额（日线成交量换算成计价币，与 VolumePairList 同一算法）≥ min_quote_volume，且已上市 ≥ min_days_listed 天。
        只在回测 / 研究、且配置带 fw_pit_filters 时生效；否则返回 None（成员池不过滤，与实盘一致：实盘的白名单本身就是当时的）。
        返回以日期为索引的布尔序列。"""
        pit = (getattr(self, "config", None) or {}).get("fw_pit_filters")
        if not pit or self._runmode() not in RESEARCH_RUNMODES or d is None or d.empty:
            return None
        dates = pd.DatetimeIndex(pd.to_datetime(d["date"], utc=True))
        ok = pd.Series(True, index=dates)
        mv = pit.get("min_quote_volume")
        if mv:
            cs, is_quote = self._sel_volume_mode(pair)
            v = d["volume"].astype(float).to_numpy()
            qv = v if is_quote else v * ((d["high"] + d["low"] + d["close"]).astype(float) / 3).to_numpy() * float(cs)
            ok &= pd.Series(qv, index=dates).fillna(0) >= float(mv)
        md = pit.get("min_days_listed")
        if md:
            first = self._pit_listed_from(pair)
            if first is not None:
                t0 = pd.Timestamp(first)
                t0 = t0.tz_localize("UTC") if t0.tzinfo is None else t0.tz_convert("UTC")
                ok &= pd.Series(dates >= t0 + pd.Timedelta(days=float(md)), index=dates)
        return ok

    def _record_signals(self, pair: str | None, df: DataFrame, m: pd.Series, vol24: pd.Series) -> None:
        """登记信号：{交易对: {信号时间戳: (优先级, 24 小时成交额, 做空, 收盘价, 计划止损)}}。优先级 = 策略的 fw_priority 列（越大越优先，没写为 0）。"""
        if not pair:
            return
        if not m.any():
            FrameworkStrategy._signal_reg[pair] = {}
            return
        pr = (df["fw_priority"] if "fw_priority" in df else pd.Series(0.0, index=df.index))[m].fillna(0).astype(float)
        ts = [int(pd.Timestamp(x).timestamp()) for x in df["date"][m]]
        short = (df["enter_short"] == 1)[m] if "enter_short" in df else pd.Series(False, index=df.index)[m]
        stop = (df["fw_stop"] if "fw_stop" in df else pd.Series(float("nan"), index=df.index))[m].astype(float)
        # v2.31（审查遗留 3）：同时登记方向、收盘价与计划止损，名额分配前先排除注定被拒的信号
        rows = dict(zip(ts, zip(pr.tolist(), vol24[m].fillna(0).astype(float).tolist(), short.astype(bool).tolist(),
                                df["close"][m].astype(float).tolist(), stop.tolist())))
        if self._runmode() not in RESEARCH_RUNMODES:
            rows = dict(list(rows.items())[-50:])
        FrameworkStrategy._signal_reg[pair] = rows

    def _signal_viable(self, pair: str, o: tuple, now: datetime | None) -> bool:
        """v2.31（审查遗留 3）：优先级更高的信号是否可能真的入场。只做与仓位无关的检查：方向、计划止损护栏、
        资产类别（时段、个股事件）、新闻守卫。注定被拒的信号不占名额。净敞口、相关性等依赖仓位的检查仍按原样（会占名额）。"""
        if len(o) < 5:
            return True
        short, close, stop = bool(o[2]), o[3], o[4]
        if not self.side_allowed(pair, short):
            return False
        if close and stop == stop and guarded_stop(float(close), float(stop), self.fw_for(pair), short) is None:
            return False
        if now is None:
            return True
        now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        try:
            return not (self._asset_block(pair, now) or self._news_block(pair, now, short))
        except Exception:                                   # noqa: BLE001  检查本身出错：按可能入场处理（偏保守，留名额）
            return True

    def _priority_reason(self, pair: str, plan: dict | None, open_trades, now: datetime | None = None) -> str | None:
        """同一根 K 线上同一类别的信号多于剩余名额时，名额按（策略优先级, 当时 24 小时成交额, 交易对名）分配；
        排在后面的信号拒绝入场，名额留给排在前面的（回测与实盘同一规则，与交易对的处理顺序无关）。"""
        cls = self.position_class(pair)
        cap = (self.fw.get("max_positions") or {}).get(cls)
        if cap is None or not plan:
            return None
        t = int(plan.get("t") or 0)
        mine = FrameworkStrategy._signal_reg.get(pair, {}).get(t)
        if mine is None:
            return None
        busy = {tr.pair for tr in open_trades}
        remaining = int(cap) - sum(1 for tr in open_trades if tr.pair != pair and self.position_class(tr.pair) == cls)
        live = None
        if self._runmode() not in RESEARCH_RUNMODES:
            try:
                live = set(self.dp.current_whitelist())
            except Exception:                               # noqa: BLE001
                live = None
        better = []
        for p, rows in FrameworkStrategy._signal_reg.items():
            o = rows.get(t)
            if p == pair or o is None or p in busy or (live is not None and p not in live) or self.position_class(p) != cls:
                continue
            if ((o[0], o[1]) > (mine[0], mine[1]) or ((o[0], o[1]) == (mine[0], mine[1]) and p < pair)) \
                    and self._signal_viable(p, o, now):
                better.append(p)
        if len(better) >= remaining:
            return f"同一时刻 {cls} 有 {len(better)} 个优先级更高的信号，剩余名额 {remaining}（例如 {', '.join(sorted(better)[:3])}）"
        return None

    # ---------------------------------------------------------- 同方向净敞口（v2.29，审查中 4）
    def _daily_returns(self, pair: str, now: datetime | None, n: int = 31) -> pd.Series | None:
        """最近 n 根已收盘日线的日收益。回测时 freqtrade 的 dp 返回全部历史，这里只取当时已经收盘的日线（防前视）。"""
        try:
            df = self.dp.get_pair_dataframe(pair, "1d")
        except Exception:                                   # noqa: BLE001
            return None
        if df is None or df.empty:
            return None
        if now is not None and self._runmode() in RESEARCH_RUNMODES:
            df = df[pd.to_datetime(df["date"], utc=True) < _utc(now).floor("D")]
        if len(df) <= n:
            return None
        return df.set_index("date")["close"].iloc[-n:].pct_change()

    def _btc_pair(self, pair: str) -> str:
        return "BTC/" + pair.split("/", 1)[1] if "/" in pair else pair

    def _exposure_ref(self, pair: str) -> str | None:
        """净敞口按谁折算 β（v2.51）：加密货币对 BTC；资产类别（美股永续等）对 fw_regime.class_reference 指定的合约
        （例如 QQQ 永续），没指定时 None（β 按 1）。"""
        cls = self.asset_class(pair)
        if not cls:
            return self._btc_pair(pair)
        try:
            return self.regime_settings()["class_reference"].get(cls) or None
        except Exception:                                   # noqa: BLE001
            return None

    def _beta(self, pair: str, now: datetime | None, ref: str | None = None) -> float:
        """对参考标的的 β（30 日日收益）：默认参考 BTC（加密货币）；ref 指定时对 ref（v2.51：美股对 QQQ）。
        参考标的自己为 1；没有参考标的或数据不足时按 1；结果限制在 0–3。"""
        ref = ref or self._btc_pair(pair)
        if pair == ref or (ref == self._btc_pair(pair) and N.coin_of(pair) == "BTC"):
            return 1.0
        cache = getattr(self, "_beta_cache", {})
        key = (pair, ref, _utc(now).floor("D") if now is not None else None)
        if key in cache:
            return cache[key]
        r, b = self._daily_returns(pair, now), self._daily_returns(ref, now)
        beta = 1.0
        if r is not None and b is not None:
            j = pd.concat([r, b], axis=1).dropna()
            if len(j) >= 10 and j.iloc[:, 1].var() > 0:
                beta = float(min(3.0, max(0.0, j.iloc[:, 0].cov(j.iloc[:, 1]) / j.iloc[:, 1].var())))
        if r is not None and b is not None:                  # v2.102：取不到数据时先按 1，不缓存一整天
            cache[key] = beta
            self._beta_cache = cache
        return beta

    def _net_exposure_cap(self, pair: str):
        """这个交易对所在类别的净敞口上限（v2.51）：加密货币用 fw_limits / 策略的 max_net_exposure_r；
        资产类别（美股永续等）只有在 fw_asset_classes.<类别>.params 里单独设了才计（不设 = 不限，与 v2.50 相同）。"""
        cls = self.asset_class(pair)
        if not cls:
            return self.fw_for(pair).get("max_net_exposure_r")
        if (self._classes()[0].get(cls) or {}).get("params", {}).get("max_net_exposure_r") is None:
            return None
        return self.fw_for(pair).get("max_net_exposure_r")

    def _net_exposure_reason(self, pair: str, short: bool, new_risk: float, equity: float, open_trades,
                             now: datetime | None) -> str | None:
        """同类别同方向净敞口：Σ 方向 × β × 风险 ÷ 单笔风险金额。新单让净敞口的绝对值超过上限、且比原来更大时拒绝；
        对冲方向（让净敞口变小）不受限。加密货币按对 BTC 的 β；v2.51 起资产类别（美股永续）在类别 params 里设了
        max_net_exposure_r 时按对 class_reference（例如 QQQ）的 β 单独计算，只算同一类别的持仓。"""
        fw = self.fw_for(pair)
        cap = self._net_exposure_cap(pair)
        if cap is None or not equity:
            return None
        unit = equity * float(fw["risk_per_trade"]) * self.risk_scale(now)[0]
        if unit <= 0:
            return None
        cls = self.position_class(pair)
        ref = self._exposure_ref(pair)
        rows = self._risk_by_trade([t for t in open_trades if t.pair != pair and self.position_class(t.pair) == cls])
        if rows is None:
            return "已有持仓缺少止损信息，算不出净敞口"
        net = sum((-1 if getattr(t, "is_short", False) else 1) * self._beta(t.pair, now, ref) * r / unit for t, r in rows)
        after = net + (-1 if short else 1) * self._beta(pair, now, ref) * new_risk / unit
        if abs(after) > float(cap) + 1e-9 and abs(after) > abs(net) + 1e-12:
            label = "" if cls == "crypto" else f"（{cls}，β 对 {ref or '无参考，按 1'}）"
            return f"同方向净敞口{label} {after:+.2f} 笔单笔风险（按 β 折算）超过上限 {float(cap):g}"
        return None

    def _plan_stop(self, entry_tag, rate: float, is_short: bool = False, pair: str | None = None) -> float | None:
        """按下单价检查计划止损：返回合规的止损价，或 None（不入场）。pair 决定用哪个资产类别的参数（v2.14）。"""
        plan = decode_plan(entry_tag)
        if plan is None or not rate or rate <= 0:
            return None
        return guarded_stop(float(rate), plan["stop"], self.fw_for(pair), is_short)

    _mm_warned: set = set()

    def _mm(self, pair: str, notional: float | None = None) -> float:
        """维持保证金率（v2.29，审查中 5）：有名义价值时先查交易所的真实分档（freqtrade get_maintenance_ratio_and_amt；
        回测读缓存的分档文件）；查不到时用 maint_margin_est 估计值。只用分档的保证金率、不减速算扣除额（偏保守：强平价算得更近）。"""
        m = self.fw["maint_margin_est"]
        est = m.get(pair.split("/")[0], m["_default"])
        if notional and notional > 0:
            try:
                mmr, _ = self.dp._exchange.get_maintenance_ratio_and_amt(pair, float(notional))
                if mmr is not None and float(mmr) > 0:
                    return float(mmr)
            except Exception:                               # noqa: BLE001  没有分档数据：用估计值
                pass
            if pair not in FrameworkStrategy._mm_warned:
                FrameworkStrategy._mm_warned.add(pair)
                logger.warning("%s 取不到交易所维持保证金分档，按估计值 %.2f%% 计算杠杆", pair, est * 100)
        return est

    def _notional_estimate(self, pair: str, rate: float, stop: float, short: bool,
                           now: datetime | None = None) -> float | None:
        """按单笔风险估算的名义价值（与杠杆无关），用来查维持保证金分档。"""
        try:
            fw = dict(self.fw_for(pair))
            ss = self.session_scale(pair, now)
            fw["risk_per_trade"] = float(fw["risk_per_trade"]) * self.risk_scale(now)[0] * ss
            return stake_for(self.wallets.get_total_stake_amount(),
                             self._sizing_dist(pair, stop_distance(rate, stop, short), ss), 1.0, fw)
        except Exception:                                   # noqa: BLE001
            return None

    # ---------------------------------------------------------- 入场价、杠杆、仓位（只读 enter_tag 里的计划）
    def entry_settings(self) -> dict:
        """入场下单方式（v2.19，配置 fw_entry；不写 = taker）。"""
        return E.parse(getattr(self, "config", None) or {})

    def _best_same_side(self, pair: str, side: str) -> float | None:
        """同侧最优价：做多取买一，做空取卖一（回测里没有订单簿，返回 None）。"""
        if self._runmode() in RESEARCH_RUNMODES:
            return None
        try:
            ob = self.dp.orderbook(pair, 1)
            book = ob["asks"] if side == "short" else ob["bids"]
            return float(book[0][0]) if book else None
        except Exception:                                  # noqa: BLE001
            return None

    def custom_entry_price(self, pair, trade, current_time, proposed_rate, entry_tag, side, **kwargs) -> float:
        """挂单价格（v2.19）：taker = freqtrade 给的价格（模板是对手价）；maker = 同侧最优价；limit = 策略的 fw_entry_price。
        三种都不超过 fw_entry_cap。limit 模式缺挂单价且 limit_fallback = skip 时这里仍返回原价，由入场检查拒绝。"""
        plan = decode_plan(entry_tag)
        cap = plan["cap"] if plan else None
        try:
            cfg = self.entry_settings()
        except ValueError:
            cfg = {**E.DEFAULTS}                           # 设置无效：入场检查会拒绝
        mode = E.effective_mode(cfg, plan)
        if mode not in E.SIGNAL_MODES:
            return proposed_rate                            # 无效的下单方式：入场检查会拒绝
        best = self._best_same_side(pair, side) if mode == "maker" else None
        px = E.order_price(mode, side, proposed_rate, best, plan.get("entry") if plan else None, cap, cfg["limit_fallback"])
        if px is None:
            return proposed_rate
        pen = float(self.fw.get("research_limit_penetration_pct") or 0)
        if pen and mode != "taker" and self._runmode() in RESEARCH_RUNMODES:
            px = E.research_penetration(px, side, pen)
        return self._round_price(pair, px, "down" if side != "short" else "up")   # v2.29（审查低 1）：取整到安全一侧

    def _round_price(self, pair: str, px: float, how: str = "nearest") -> float:
        """按交易所最小价格单位取整：down / up / nearest（nearest 与 freqtrade 下单时的取整方式相同）。取不到精度时原样返回。"""
        try:
            from ccxt import ROUND, ROUND_DOWN, ROUND_UP
            mode = {"down": ROUND_DOWN, "up": ROUND_UP}.get(how, ROUND)
            r = self.dp._exchange.price_to_precision(pair, float(px), rounding_mode=mode)
            return float(r) if r else px
        except Exception:                                   # noqa: BLE001
            return px

    def leverage(self, pair, current_time, current_rate, proposed_leverage, max_leverage, entry_tag, side,
                 **kwargs) -> float:
        try:
            short = side == "short"
            stop = self._plan_stop(entry_tag, current_rate, short, pair)
            if stop is None:
                return 1.0
            mm = self._mm(pair, self._notional_estimate(pair, current_rate, stop, short, current_time))
            return float(isolated_leverage(stop_distance(current_rate, stop, short), max_leverage, mm, self.fw_for(pair)))
        except Exception:
            logger.exception("杠杆计算出错，按 1 倍处理：%s", pair)
            return 1.0

    def scaling_settings(self) -> dict:
        return O.scale_settings(self.risk_scaling, (getattr(self, "config", None) or {}).get("fw_risk_scaling"))

    def _closed_trades_key(self) -> tuple:
        """已平仓交易的数量（廉价）：回测直接看内存列表，实盘查一次计数。数量不变就不重新读全部交易。"""
        if self._runmode() in RESEARCH_RUNMODES:
            from freqtrade.persistence import LocalTrade
            return ("bt", len(getattr(LocalTrade, "bt_trades", []) or []))
        try:
            from sqlalchemy import func, select
            return ("db", int(Trade.session.scalar(select(func.count(Trade.id)).filter(Trade.is_open.is_(False))) or 0))
        except Exception:                                   # noqa: BLE001  测试替身等：退回每次重算
            return ("na", time.monotonic())

    def risk_scale(self, now: datetime | None = None) -> tuple[float, float]:
        """（缩放系数, 当前已实现回撤 %）。弹性风险关闭时 (1.0, 0.0)。按已平仓交易的盈亏曲线计算，重启后不丢（来自数据库）。
        v2.29（审查低 2）：已平仓交易的累计盈亏与最高点按“平仓笔数”缓存，只在有新的平仓时重读；回撤用当前权益即时算出。"""
        ag = self._agent_risk_scale()                       # v2.53：agent 按方案调低的风险系数（只能 ≤ 1）
        rs = self.scaling_settings()
        if not rs["enabled"]:
            return ag, 0.0
        day = (now.date() if now is not None else None) if rs["lookback_days"] else None
        key = (self._closed_trades_key(), day, json.dumps(rs, sort_keys=True, default=str))
        cache = getattr(self, "_rs_stats", None)
        if not cache or cache[0] != key:
            closed = Trade.get_trades_proxy(is_open=False)
            if rs["lookback_days"] and now is not None:
                cut = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)) - timedelta(days=float(rs["lookback_days"]))
                closed = [t for t in closed if t.close_date_utc and t.close_date_utc >= cut]
            rows = sorted(((t.close_date_utc, t.close_profit_abs) for t in closed if t.close_date_utc), key=lambda x: x[0])
            self._rs_stats = cache = (key, O.pnl_stats(p for _, p in rows))
        dd = O.drawdown_from_stats(*cache[1], float(self.wallets.get_total_stake_amount()))
        f = O.scale_factor(dd, rs)
        if f != getattr(self, "_last_scale", 1.0):
            logger.warning("弹性风险：已实现回撤 %.2f%%（上限 %s%%），单笔与总在险风险按 %.2f 倍执行", dd, rs["max_dd_pct"], f)
            self._last_scale = f
        return f * ag, dd

    def _agent_risk_scale(self) -> float:
        """v2.53（agent 代你交易·第一阶段）：配置 fw_agent.risk_scale（由白名单代理按你的方案清单写进叠加配置），
        单笔与总在险风险都乘上它。只能在 (0, 1] 之间：agent 只能调低风险。没写 = 1。无效值报错（拒绝入场）。"""
        ag = (getattr(self, "config", None) or {}).get("fw_agent") or {}
        if not isinstance(ag, dict) or set(ag) - AGENT_KEYS:
            raise ValueError(f"fw_agent 只能含 {sorted(AGENT_KEYS)}（由白名单代理写入）")
        v = ag.get("risk_scale", 1.0)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < float(v) <= 1:
            raise ValueError(f"fw_agent.risk_scale = {v!r} 无效：必须在 (0, 1] 之间（agent 只能调低风险）")
        return float(v)

    def _agent_pairs(self) -> set | None:
        """v2.67（第二步·全权运营）：fw_agent.pairs 是 agent 在边界候选池里选的交易对，框架只在这些交易对上开新仓。
        没写 = 不限制（第一步和默认情况）。已有持仓不受影响。无效值报错（拒绝入场）。"""
        ag = (getattr(self, "config", None) or {}).get("fw_agent") or {}
        if not isinstance(ag, dict) or "pairs" not in ag:
            return None
        pairs = ag["pairs"]
        if not isinstance(pairs, list) or not pairs or not all(isinstance(p, str) and p for p in pairs):
            raise ValueError("fw_agent.pairs 必须是非空的交易对列表（由白名单代理写入）")
        return set(pairs)

    def custom_stake_amount(self, pair, current_time, current_rate, proposed_stake, min_stake, max_stake,
                            leverage, entry_tag, side, **kwargs) -> float:
        """按下单价（限价：多单 ≤ fw_entry_cap，空单 ≥ fw_entry_cap）定仓。限价单的成交价不会比下单价差，所以实际止损风险不超过这里的预算。
        出错返回 0（不入场）：freqtrade 对这个回调出错时的默认值是 proposed_stake，不能依赖它。"""
        try:
            short = side == "short"
            stop = self._plan_stop(entry_tag, current_rate, short, pair)
            if stop is None:
                return 0                                                   # 没有计划或止损不合规：不入场
            fw = dict(self.fw_for(pair))
            ss = self.session_scale(pair, current_time)                                        # v2.30：标的休市时降低
            ers = self.entry_risk_scale(entry_tag)
            if isinstance(ers, bool) or not isinstance(ers, (int, float)) or not 0 < float(ers) <= 1:
                return 0
            fw["risk_per_trade"] = (float(fw["risk_per_trade"]) * self.risk_scale(current_time)[0] * ss   # v2.24：弹性风险
                                    * self._regime_risk_scale(entry_tag)                           # v2.36 / v2.46：按开仓时的行情和波动
                                    * float(ers))                                                    # v2.79：每单的风险系数（临场单）
            dist = self._sizing_dist(pair, stop_distance(current_rate, stop, short), ss)        # v2.31：休市按跳空下限
            stake = stake_for(self.wallets.get_total_stake_amount(), dist, leverage, fw)
            if min_stake and stake < min_stake:
                return 0
            return min(stake, max_stake)
        except Exception:
            logger.exception("定仓出错，不入场：%s", pair)
            return 0

    _news_cache: dict = {}
    _news_warned: dict = {}

    def news_settings(self) -> dict:
        return N.settings(getattr(self, "config", None) or {})

    def _news_venue(self) -> str:
        v = self.fw.get("news_venue")
        if v:
            return str(v).lower()
        return str(((getattr(self, "config", None) or {}).get("exchange") or {}).get("name") or "binance").lower()

    def _news_file(self, path: str | None) -> dict | None:
        """按修改时间缓存读文件（类级缓存，多个策略实例共用）。"""
        if not path or not os.path.exists(path):
            return None
        mt = os.path.getmtime(path)
        c = FrameworkStrategy._news_cache.get(path)
        if not c or c[0] != mt:
            data, _ = N.read_json(path)
            FrameworkStrategy._news_cache[path] = c = (mt, data)
        return c[1]

    def news_events(self, now: datetime) -> list[dict]:
        """当前可用的新闻事件（合并、去重）。实盘 / dry-run：news_events_file + news_file（过期或读不了的文件忽略并记日志）；
        回测：news_history_file（没有就是空）。"""
        if self._runmode() in RESEARCH_RUNMODES:
            data = self._news_file(self.fw.get("news_history_file"))
            key = ("hist", id(data))
            c = getattr(self, "_news_hist", None)
            if not c or c[0] != key:
                self._news_hist = c = (key, N.merge(list((data or {}).get("events") or [])))
            return c[1]
        now_utc = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        evs: list[dict] = []
        for path, conv in ((self.fw.get("news_events_file"), lambda d: list(d.get("events") or [])),
                           (self.fw.get("news_file"), N.from_blocks)):
            data = self._news_file(path)
            st = N.file_state(data, now_utc, self.fw["news_max_age_min"])
            if st in ("stale", "error"):
                if FrameworkStrategy._news_warned.get(path) != st:
                    logger.warning("新闻文件%s，已忽略：%s", "过期" if st == "stale" else "无法读取", path)
                    FrameworkStrategy._news_warned[path] = st
                continue
            if st == "degraded" and FrameworkStrategy._news_warned.get(path) != st:
                failed = sorted(k for k, v in ((data or {}).get("sources") or {}).items() if not (v or {}).get("ok"))
                logger.warning("新闻来源 %s 本轮失败，只用剩下的来源：%s", ",".join(failed), path)
            FrameworkStrategy._news_warned[path] = st
            if data:
                evs += conv(data)
        return N.merge(evs)

    def _news_block(self, pair: str, now: datetime, is_short: bool = False) -> str | None:
        """按方向的新闻守卫（v2.22）：返回拒绝原因或 None。回测只在提供了事件历史时生效（与实盘同一规则）。"""
        if not (self.fw.get("news_file") or self.fw.get("news_events_file") or self.fw.get("news_history_file")):
            return None
        now_utc = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return N.guard(self.news_events(now_utc), N.coin_of(pair), self._news_venue(), is_short, now_utc, self.news_settings())

    def _add_news_columns(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        """策略声明 uses_news 时，给数据框加新闻列（fw_news.COLUMNS）。出错时加空列并记日志（不影响非新闻信号）。"""
        df = dataframe.copy()
        pair = (metadata or {}).get("pair") or ""
        try:
            cfg = self.news_settings()
            if self._runmode() in RESEARCH_RUNMODES:
                from freqtrade.exchange import timeframe_to_seconds
                cols = N.backtest_columns(df["date"], timeframe_to_seconds(self.timeframe), N.coin_of(pair), self._news_venue(),
                                          self.news_events(datetime.now(timezone.utc)), cfg)
            else:
                now = datetime.now(timezone.utc)
                cols = N.live_columns(df["date"], N.coin_of(pair), self._news_venue(), self.news_events(now), now, cfg)
        except Exception:                                   # noqa: BLE001
            logger.exception("新闻列生成出错（按没有事件处理）：%s", pair)
            cols = N._empty(df.index)
        for c in N.COLUMNS:
            df[c] = cols[c]
        return df

    def _news_trigger(self, now: datetime) -> list[str]:
        """事件触发（v2.22）：出现新事件时，让相关交易对本轮立即重新评估信号（不等下一根 K 线）。返回被触发的交易对。
        做法：清掉 freqtrade 记住的“这个交易对最后分析过的 K 线”，本轮 analyze 就会重新跑 populate_*（bot_loop_start 在 analyze 之前）。"""
        if not self.uses_news or not self.news_settings()["reanalyze"]:
            return []
        evs = self.news_events(now)
        ids = {e["id"] for e in evs}
        seen = getattr(self, "_news_seen", None)
        self._news_seen = (seen or set()) | ids
        if seen is None:                                    # 启动时全部交易对都会分析一遍，不需要触发
            return []
        coins = {e["target"] for e in evs if e["id"] not in seen and not str(e["target"]).startswith("@")}
        if not coins:
            return []
        try:
            wl = list(self.dp.current_whitelist())
        except Exception:                                   # noqa: BLE001
            wl = list(((getattr(self, "config", None) or {}).get("exchange") or {}).get("pair_whitelist") or [])
        pairs = [p for p in wl if N.coin_of(p) in coins]
        memo = getattr(self, "_IStrategy__last_candle_seen_per_pair", None)
        for p in pairs:
            if isinstance(memo, dict):
                memo.pop(p, None)
        if pairs:
            logger.info("新闻事件 %s：立即重新评估 %s", ",".join(sorted(coins)), ",".join(pairs))
        return pairs

    def _live_real(self) -> bool:
        """真金白银的实盘：dry_run = false 且不是官方模拟盘（fw_testnet_only）、不是回测。"""
        cfg = getattr(self, "config", None) or {}
        return cfg.get("dry_run") is False and not cfg.get("fw_testnet_only") and self._runmode() not in RESEARCH_RUNMODES

    def _news_entry_ok(self, pair: str, plan: dict, rate: float, side: str, now: datetime) -> bool:
        """按新闻事件开的单（入场计划里有 n=）：同一事件同一交易对只开一次；实盘默认只写影子账本、不下单。"""
        nid = plan.get("news")
        for t in Trade.get_trades_proxy(pair=pair):
            if (decode_plan(getattr(t, "enter_tag", None)) or {}).get("news") == nid:
                logger.info("新闻事件 %s 已经在 %s 开过仓，不重复入场", nid, pair)
                return False
        if not self._live_real() or self.news_settings()["live_orders"]:
            return True
        ev = next((e for e in self.news_events(now) if e.get("id") == nid), {})
        cfg = getattr(self, "config", None) or {}
        path = Path(self.news_settings()["shadow_file"])
        if not path.is_absolute():
            path = Path(cfg.get("user_data_dir") or "user_data") / path
        N.shadow_record(path, {"time": now.isoformat(), "pair": pair, "side": side, "rate": rate, "stop": plan.get("stop"),
                               "cap": plan.get("cap"), "news_id": nid, "event": ev, "params_hash": self.version_info()["params_hash"][:12]})
        logger.warning("实盘新闻单只记影子账本（fw_news.live_orders = false）：%s %s @ %s，事件 %s %s",
                       pair, side, rate, ev.get("target"), ev.get("category"))
        return False

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force, current_time, entry_tag, side,
                            **kwargs) -> bool:
        """下单前最后一道检查。任何异常都按“拒绝入场”处理：freqtrade 对这个回调出错时的默认返回值是 True（放行）。"""
        try:
            quote = self.entry_quote(pair, entry_tag)
            return (self._confirm_entry(pair, amount, rate, current_time, entry_tag, side)
                    and self.reserve_entry(pair, order_type, amount, rate, entry_tag, side, current_time, quote) is True)
        except Exception:
            logger.exception("入场检查出错，按拒绝处理：%s", pair)
            return False

    def _confirm_entry(self, pair, amount, rate, current_time, entry_tag, side="long") -> bool:
        if self.is_template:
            return False
        short = side == "short"
        lp = limits_problems(self.fw_for(pair))
        if lp:
            logger.error("风险限制没有设定或无效，拒绝入场：%s（%s）", pair, "；".join(lp))
            return False
        ks = self._kill_state()
        if O.kill_blocks_entry(ks):
            logger.info("总开关已触发或状态文件读不懂（%s）：拒绝入场：%s", ks.get("reason"), pair)
            return False
        tp = self._testnet_problems()
        if tp:
            logger.error("官方模拟盘守卫：拒绝入场：%s（%s）", pair, "；".join(tp))
            return False
        if not self.side_allowed(pair, short):
            logger.info("配置不允许%s：拒绝入场：%s", "做空" if short else "做多", pair)
            return False
        ap = self._agent_pairs()                            # v2.67：第二步 agent 选定的交易对
        if ap is not None and pair not in ap:
            logger.info("不在 agent 选定的交易对内（第二步边界）：拒绝入场：%s", pair)
            return False
        ecfg = self.entry_settings()                       # v2.19：设置无效时抛错 → confirm_trade_entry 按拒绝处理
        plan = decode_plan(entry_tag)
        emode = E.effective_mode(ecfg, plan)
        if emode not in E.SIGNAL_MODES:
            logger.info("信号的下单方式 %r 无效（可选 %s）：拒绝入场：%s", emode, E.SIGNAL_MODES, pair)
            return False
        if emode == "limit" and ecfg["limit_fallback"] == "skip" and not (plan and plan.get("entry")):
            logger.info("limit 模式：信号没有 fw_entry_price，不下单：%s", pair)
            return False
        # v2.21（审计 H2）：freqtrade 实盘会把 custom_entry_price 夹到对手价 ± custom_price_max_distance_ratio 以内（回测不夹），
        # 夹过的价格可能越过计划的入场价上限 / 下限。下单价越过计划边界 → 拒绝（回测里执行同一段，不产生行为分叉）。
        tol = self.fw["stop_adopted_tol"]
        rate = self._round_price(pair, rate)                # v2.29（审查低 1）：按 freqtrade 下单时实际取整后的价格核对
        bounds = [plan.get("cap")] if plan else []
        if plan and emode == "limit":
            bounds.append(plan.get("entry"))
        for b in bounds:
            if b and ((rate < b * (1 - tol)) if short else (rate > b * (1 + tol))):
                logger.info("下单价 %s 越过计划边界 %s（freqtrade 价格夹取），拒绝入场：%s", rate, b, pair)
                return False
        if emode == "maker" and self._runmode() not in RESEARCH_RUNMODES and self._best_same_side(pair, side) is None:
            logger.warning("maker 模式拿不到订单簿，不改成直接成交：拒绝入场：%s", pair)     # v2.21（审计 Low）
            return False
        ab = self._asset_block(pair, current_time)
        if ab:
            logger.info("资产类别检查：拒绝入场：%s（%s）", pair, ab)
            return False
        nb = self._news_block(pair, current_time, short)
        if nb:
            logger.info("新闻事件守卫：%s 拒绝%s（%s）", pair, "做空" if short else "做多", nb)
            return False
        if plan and plan.get("news") and not self._news_entry_ok(pair, plan, rate, side, current_time):
            return False
        stop = self._plan_stop(entry_tag, rate, short, pair)
        if stop is None or not rate or stop_distance(rate, stop, short) <= 0:
            return False
        equity = self.wallets.get_total_stake_amount()
        new_risk = amount * abs(rate - stop)
        open_trades = Trade.get_trades_proxy(is_open=True)
        stuck = [t.pair for t in open_trades if self._partial_entry_open(t)]
        if stuck:
            logger.info("有部分成交、尚未撤完的入场单（%s）：拒绝新开仓：%s", ",".join(stuck), pair)
            return False
        guard = self._stop_guard_reason(current_time)
        if guard:
            logger.info("框架止损保护：%s，拒绝新开仓：%s", guard, pair)
            return False
        mp = self._max_positions_reason(pair, open_trades) or self._priority_reason(pair, plan, open_trades, current_time)
        if mp:
            logger.info("持仓数上限：%s，拒绝入场：%s", mp, pair)
            return False
        ne = self._net_exposure_reason(pair, short, new_risk, equity, open_trades, current_time)
        if ne:
            logger.info("%s，拒绝入场：%s", ne, pair)
            return False
        open_risk = self._open_risk(open_trades)
        if open_risk is None:
            logger.info("已有仓位或挂单缺少止损 / 计划，拒绝新增风险：%s", pair)
            return False
        if open_risk + new_risk > equity * self.fw["max_open_risk"] * self.risk_scale(current_time)[0] * 1.0001:
            return False
        return True

    @staticmethod
    def _entry_in_flight(t) -> bool:
        """入场单还没走完：没有任何已完成的入场成交，或者还有挂着的入场单（含已部分成交）。"""
        if not getattr(t, "nr_of_successful_entries", 0):
            return True
        side = getattr(t, "entry_side", "buy")
        return any(getattr(o, "ft_order_side", None) == side and getattr(o, "ft_is_open", False)
                   for o in (getattr(t, "orders", None) or []))

    def _stop_guard_reason(self, now: datetime) -> str | None:
        """与 StoplossGuard 同参数，但把框架的止损类离场（fw_stop_crossed、fw_invalid_stop:*）一起计数（v2.10，外部审查 v2.9 P1-2）。
        最近一笔止损类亏损离场之前的回看期内达到 trade_limit 笔、且距今不到 stop_duration：拒绝新开仓。
        只有计数里含框架离场原因时才由这里拒绝（纯 freqtrade 原因由 StoplossGuard 自己处理，结果相同）。"""
        fw = self.fw
        now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        since = now - timedelta(minutes=fw["stop_guard_lookback_min"] + fw["stop_guard_duration_min"])
        closed = Trade.get_trades_proxy(is_open=False, close_date=since)
        hits = sorted(((t.close_date_utc, str(t.exit_reason)) for t in closed
                       if is_stop_exit(t.exit_reason) and (t.close_profit or 0) < 0), key=lambda x: x[0])
        if not hits:
            return None
        last = hits[-1][0]
        if now >= last + timedelta(minutes=fw["stop_guard_duration_min"]):
            return None
        window = [r for c, r in hits if c >= last - timedelta(minutes=fw["stop_guard_lookback_min"])]
        if len(window) >= fw["stop_guard_trades"] and any(r.startswith(FW_STOP_EXIT_PREFIXES) for r in window):
            return f"{len(window)} 次止损类亏损离场（含框架离场 {sum(r.startswith(FW_STOP_EXIT_PREFIXES) for r in window)} 次）"
        return None

    @staticmethod
    def _partial_entry_open(t) -> bool:
        """有已部分成交、仍挂着的入场单：已成交部分在交易所上没有止损（freqtrade 在入场单挂着时不更新仓位）。"""
        side = getattr(t, "entry_side", "buy")
        return any(getattr(o, "ft_order_side", None) == side and getattr(o, "ft_is_open", False)
                   and float(getattr(o, "filled", 0) or 0) > 0 for o in (getattr(t, "orders", None) or []))

    def _order_stop(self, t) -> float | None:
        """下单时实际生效的止损（v2.8）：计划止损按下单价过护栏（floor 模式会被抬到下限）——与定仓用的是同一个值。
        v2.7 挂单风险用的是计划里的原始止损，floor 模式下比定仓用的止损近，在险风险少算（外部审查 v2.7 P1-1）。"""
        px = getattr(t, "open_rate_requested", None) or getattr(t, "open_rate", None)
        return self._plan_stop(getattr(t, "enter_tag", None), float(px), bool(getattr(t, "is_short", False)),
                               getattr(t, "pair", None)) if px else None

    def _open_risk(self, open_trades) -> float | None:
        """已占用的止损风险（v2.7 修正）：
        - 入场已走完：绑定的止损 × 当前持仓数量 trade.amount；
        - 入场还在进行（未成交或部分成交、单子仍挂着）：止损（已绑定的，否则用下单时生效的止损 _order_stop）× 下单数量 amount_requested，
          价格用下单价 open_rate_requested。freqtrade 新建交易时 amount = 0，挂单期间不会更新它；
          v2.6 乘的是 trade.amount，挂单风险实际按 0 计算（外部审查 v2.6 P1-1）。
        任何一笔既没有绑定止损、也读不出计划（或已判为无效、正在离场）时返回 None：信息缺失时不再新增风险。"""
        rows = self._risk_by_trade(open_trades)
        return None if rows is None else sum(r for _, r in rows)

    def _risk_by_trade(self, open_trades) -> list | None:
        """每笔未平交易（含挂单）的止损风险 [(交易, 风险金额)]；任何一笔信息缺失返回 None（口径见 _open_risk）。"""
        out = []
        for t in open_trades:
            in_flight = self._entry_in_flight(t)
            sp = t.get_custom_data("stop_px")
            if sp is None and not in_flight:
                sp = self._bind_stop(t)                     # 已成交但还没绑定（例如刚重启）：现在绑定
                if sp is None:
                    return None
            if sp is None:                                  # 入场还在进行：按下单时生效的止损（与定仓一致）
                if t.get_custom_data("fw_invalid"):
                    return None
                sp = self._order_stop(t)
                if sp is None:
                    return None
            if in_flight:
                qty = max(float(getattr(t, "amount_requested", 0) or 0), float(t.amount or 0))
                px = float(getattr(t, "open_rate_requested", None) or t.open_rate)
            else:
                qty, px = float(t.amount), float(t.open_rate)
            if qty <= 0:
                return None                                 # 读不出数量：不能证明风险为 0
            out.append((t, max(0.0, stop_distance(px, float(sp), bool(getattr(t, "is_short", False))) * px * qty)))
        return out

    def check_entry_timeout(self, pair, trade, order, current_time, **kwargs) -> bool:
        """入场单一旦部分成交，就请求撤掉剩余部分（v2.7，外部审查 v2.6 P0）。
        freqtrade 在入场单仍挂着时不更新 trade.amount，has_open_position = False，交易所上不会挂任何止损，
        直到整单成交或超时撤单。撤掉剩余后，已成交部分成为正式仓位，下一轮循环（约 5 秒）绑定止损并挂到交易所。
        返回 True = 按超时撤单（已成交部分保留）。

        注意（v2.9，外部审查 v2.8 P1-1）：订单超过 unfilledtimeout（v2.20 起模板是 60 分钟的硬上限）后，freqtrade 直接按超时处理、
        不再调用本回调，所以撤单失败的监测与告警不能放在这里——在 bot_loop_start 里做（每轮都调用）。"""
        try:
            if O.kill_blocks_entry(self._kill_state()):        # v2.29（审查中 1）：总开关触发后撤掉一切入场挂单
                trade.set_custom_data("entry_cancel_reason", "fw_kill")
                logger.warning("总开关已触发或状态文件读不懂：撤掉 %s 的入场挂单", pair)
                return True
            filled = float(getattr(order, "filled", 0) or 0)
            if filled > 0 and getattr(order, "status", "open") == "open":
                logger.warning("%s 入场单部分成交 %s：撤掉剩余部分，已成交部分立即挂止损", pair, filled)
                return True
        except Exception:
            logger.exception("检查入场单状态出错：%s", pair)
        try:
            return (self.cancel_pending_plan(pair, trade, current_time)
                    or self._pending_entry_cancel(pair, trade, order, current_time))
        except Exception:                                  # noqa: BLE001  挂单检查出错：撤单（不让不受控的挂单留着）
            logger.exception("挂单检查出错，撤单：%s", pair)
            return True

    def _pending_entry_cancel(self, pair, trade, order, current_time) -> bool:
        """挂着的入场单的撤单规则（v2.19；v2.20 按这笔订单实际的下单方式），见 fw_entry.cancel_reason。"""
        cfg = self.entry_settings()
        mode = E.effective_mode(cfg, decode_plan(getattr(trade, "enter_tag", None)))
        short = bool(getattr(trade, "is_short", False))
        side = "short" if short else "long"
        od = getattr(order, "order_date_utc", None) or getattr(trade, "open_date_utc", None)
        now = current_time if current_time.tzinfo else current_time.replace(tzinfo=timezone.utc)
        age = (now - od).total_seconds() / 60 if od else 0.0
        if mode not in ("maker", "limit"):                 # 直接成交单：只看等待时间（v2.20 起由框架撤单）
            why = E.cancel_reason(cfg, side, age, 0.0, None, None, False, None, "taker")
            if why:
                trade.set_custom_data("entry_cancel_reason", why)
            return bool(why)
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        last = None if df is None or df.empty else df.iloc[-1]
        close = float(last["close"]) if last is not None and "close" in last else None
        opp_col = "enter_long" if short else "enter_short"
        opposite = bool(last is not None and opp_col in last and last[opp_col] == 1)
        gate = self._asset_block(pair, now) or self._news_block(pair, now, short)
        why = E.cancel_reason(cfg, side, age, 0.0, close, self._order_stop(trade), opposite, gate, mode)
        if why:
            logger.info("%s 挂单撤单：%s（已挂 %.0f 分钟）", pair, why, age)
            trade.set_custom_data("entry_cancel_reason", why)
            return True
        return False

    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        """每轮循环开始时调用（不受订单超时分支影响）。子类覆盖时必须调用 super().bot_loop_start(current_time, **kwargs)。"""
        if self._runmode() in RESEARCH_RUNMODES:
            return
        try:
            self._watch_partial_entries(current_time, Trade.get_trades_proxy(is_open=True))
        except Exception:
            logger.exception("部分成交监测出错")
        try:
            self._update_kill_switch(current_time)
        except Exception:                                   # noqa: BLE001
            logger.exception("总开关检查出错")
        try:
            self._news_trigger(current_time if current_time.tzinfo else current_time.replace(tzinfo=timezone.utc))
        except Exception:                                   # noqa: BLE001
            logger.exception("新闻事件触发出错")
        try:
            self.sync_plan_orders()
        except Exception:
            logger.exception("计划对账失败，保留占用并继续管理存量仓位")

    def _update_kill_switch(self, now: datetime) -> None:
        """总开关（v2.21，可选）：按当日起始权益计算回撤，超过阈值写入 killed（文件持久化，重启后仍生效）。
        v2.51：每 check_interval_s 秒才算一次（取行情是一次批量请求，Binance 上是全市场 24 小时行情，权重高）；
        状态文件只在换日、触发、或距上次写入超过 write_interval_s 秒时写。代价：回撤最多晚 check_interval_s 秒被发现。
        v2.102：状态文件存在但读不懂时，不知道以前是否触发过，所以不开新仓、撤掉入场挂单，也不覆盖文件，等你核对后删除或改好；
        已有持仓照常管理，回撤从现在起在内存里继续算，真的超过阈值才写入触发并离场。"""
        cfg = getattr(self, "config", None) or {}
        ks = O.kill_settings(cfg)
        if not ks["enabled"]:
            return
        last = getattr(self, "_kill_checked_at", None)
        if last is not None and 0 <= (now - last).total_seconds() < ks["check_interval_s"]:
            return
        self._kill_checked_at = now
        path = O.kill_state_path(cfg, ks)
        old = O.load_kill_state(path)
        broken = bool(old.get("unreadable"))
        if broken:
            old = getattr(self, "_kill_memory", {})
        st, fired = O.update_kill_state(old, self._equity_with_upnl(), now, ks["daily_dd_pct"])
        self._kill_memory = st if broken else {}
        wrote = getattr(self, "_kill_written_at", None)
        if broken and not fired:
            told = getattr(self, "_kill_told_at", None)
            if told is None or not 0 <= (now - told).total_seconds() < 3600:      # 示例值：每小时提醒一次
                self._kill_told_at = now
                msg = f"总开关状态文件读不懂：{path}。已停止开新仓，持仓照常管理；请核对以前是否触发过，再删除或改好这个文件"
                logger.critical(msg)
                try:
                    self.dp.send_msg(msg)
                except Exception:                           # noqa: BLE001
                    pass
            return
        due = (fired or st.get("day") != old.get("day") or st.get("killed") != old.get("killed") or wrote is None
               or not 0 <= (now - wrote).total_seconds() < ks["write_interval_s"])
        if due:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(st, ensure_ascii=False, indent=1))
                fh.flush()
                os.fsync(fh.fileno())                       # v2.102：断电后不会留下空文件
            os.replace(tmp, path)
            self._kill_written_at = now
        if fired:
            logger.critical("总开关触发：%s。全部持仓将以 fw_kill 市价离场，停止开仓；解除需要删除 %s 或把 killed 改成 false",
                            st.get("reason"), path)

    def _watch_partial_entries(self, current_time: datetime, open_trades) -> list:
        """部分成交、撤单没完成的入场单（v2.9）：首次发现时间存进交易的 custom data（数据库，重启后不丢）；
        超过 partial_fill_alert_sec 仍未解决，记一次 ERROR 并标记 entry_stuck_since。
        这期间已成交部分在交易所上没有止损，freqtrade 也不能对它下离场单；新开仓由 _confirm_entry 拒绝。
        监控进程从 /status 读同样的状态，发 critical 告警（monitor 的 entry_partial_stuck 规则）。返回本轮判为卡住的交易。"""
        now = current_time if current_time.tzinfo else current_time.replace(tzinfo=timezone.utc)
        stuck = []
        for t in open_trades:
            since_raw = t.get_custom_data("partial_since")
            if not self._partial_entry_open(t):
                if since_raw and not t.get_custom_data("partial_resolved_at"):
                    t.set_custom_data("partial_resolved_at", now.isoformat())
                    logger.info("%s 部分成交的入场单已结束（成交或撤单完成）", t.pair)
                continue
            if not since_raw or t.get_custom_data("partial_resolved_at"):
                since = now
                t.set_custom_data("partial_since", now.isoformat())
                t.set_custom_data("partial_resolved_at", "")
            else:
                since = datetime.fromisoformat(str(since_raw))
            age = (now - since).total_seconds()
            if age >= self.fw["partial_fill_alert_sec"]:
                stuck.append(t)
                if not t.get_custom_data("entry_stuck_since"):
                    t.set_custom_data("entry_stuck_since", since.isoformat())
                    logger.error("%s 入场单部分成交 %d 秒后剩余部分仍未撤掉：已成交部分在交易所上没有止损。"
                                 "新开仓已暂停；请在交易所核对并手动处理（撤单或补挂止损）", t.pair, int(age))
        return stuck

    def informative_pairs(self):
        """净敞口按 β 折算需要白名单全部交易对和 BTC 的日线：在这里固定订阅（实盘 dp 只返回订阅过的数据）。
        子类覆盖 informative_pairs 时要把 super().informative_pairs() 加进去。"""
        try:
            pairs = self.dp.current_whitelist()
        except Exception:
            return []
        btc = {self._btc_pair(p) for p in pairs}            # v2.29：净敞口按 β 折算需要 BTC 日线
        try:                                                # v2.46（A9）：资产类别的参考合约（例如 QQQ 永续）也要日线
            refs = {r for p in pairs if (r := self.regime_reference(p))}
        except Exception:                                   # noqa: BLE001
            refs = set()
        return [(p, "1d") for p in dict.fromkeys([*pairs, *sorted(btc), *sorted(refs)])]

    def position_class(self, pair: str) -> str:
        """持仓数上限按哪个类别计：资产类别名；没有归类的是 crypto。"""
        return self.asset_class(pair) or "crypto"

    def _max_positions_reason(self, pair: str, open_trades) -> str | None:
        limits = self.fw.get("max_positions") or {}
        cls = self.position_class(pair)
        cap = limits.get(cls)
        if cap is None:
            return None
        n = sum(1 for t in open_trades if t.pair != pair and self.position_class(t.pair) == cls)
        return f"{cls} 已有 {n} 笔持仓或挂单（上限 {cap}）" if n >= int(cap) else None

    # ---------------------------------------------------------- 成交后：按计划绑定止损（成交、部分成交、重启后都走这里）
    def _bind_stop(self, trade) -> float | None:
        """第一次看到有成交的仓位时，把 enter_tag 里的计划止损绑定到交易上并校验：
        - 止损必须在成交价的正确一侧（多单低于、空单高于），距离不超过 stop_max_pct；成交价更优导致距离不足下限时放宽到下限；
        - 实际止损风险不超过 权益 × risk_per_trade（5% 容差，覆盖手续费与取整）；
        不满足（或缺少计划）时记 fw_invalid，custom_exit 立即市价离场。返回止损价或 None。"""
        sp = trade.get_custom_data("stop_px")
        if sp is not None:
            return float(sp)
        if trade.get_custom_data("fw_invalid") or not getattr(trade, "nr_of_successful_entries", 1) or not trade.amount:
            return None                                     # 还没有已完成的入场成交：交易所上也还没有仓位
        fw, fill = self.fw_for(trade.pair), float(trade.open_rate)
        short = bool(getattr(trade, "is_short", False))
        sgn = 1 if short else -1                             # 止损相对成交价的方向：多单在下方（−），空单在上方（+）
        plan, reason, stop = decode_plan(trade.enter_tag), "", None
        if plan is None:
            reason = "no_plan"
        else:
            stop = self._order_stop(trade) or plan["stop"]    # 下单时生效的止损（floor 模式已抬到下限），与定仓一致
            dist = stop_distance(fill, stop, short) * 100 if fill > 0 else -1
            if dist <= 0:
                reason = "stop_not_above_fill" if short else "stop_not_below_fill"
            elif dist > fw["stop_max_pct"] + 1e-9:
                reason = "stop_too_far"
            else:
                if dist < fw["stop_min_pct"] - 1e-6:          # 成交价更优，按成交价算的距离跌破下限
                    policy = fw.get("better_fill_policy", "widen")
                    if policy == "exit":
                        reason = "stop_too_close_after_fill"
                    elif policy == "keep":
                        trade.set_custom_data("stop_kept_below_min", True)
                    else:
                        stop = fill * (1 + sgn * (fw["stop_min_pct"] + 0.02) / 100)   # 多留 0.02 个百分点：按价格最小变动单位取整后仍不低于下限
                        trade.set_custom_data("stop_widened", True)
                elif dist < fw["stop_min_pct"] + 0.02 and not getattr(self, "strict_plan_stop", False):
                    stop = fill * (1 + sgn * (fw["stop_min_pct"] + 0.02) / 100)
                equity = self.wallets.get_total_stake_amount() if getattr(self, "wallets", None) else None
                if not reason and equity and fw.get("risk_per_trade") and trade.amount * abs(fill - stop) > equity * fw["risk_per_trade"] * 1.05:
                    reason = "risk_over_budget"
                if not reason:                              # v2.29（审查中 5）：按实际名义价值的维持保证金分档复核强平距离
                    mm = self._mm(trade.pair, float(trade.amount) * fill)
                    lev_ok = isolated_leverage(stop_distance(fill, stop, short), 1e9, mm, fw)
                    if float(getattr(trade, "leverage", 1.0) or 1.0) > lev_ok + 1e-9:
                        reason = "liq_too_close"
        if reason:
            trade.set_custom_data("fw_invalid", reason)
            logger.error("交易 %s 的止损无法绑定（%s）：将立即离场", trade.pair, reason)
            self._log_risk(trade, None, reason)
            return None
        trade.set_custom_data("stop_px", float(stop))
        trade.set_custom_data("plan_stop", float(plan["stop"]))
        trade.set_custom_data("order_stop", float(self._order_stop(trade) or plan["stop"]))
        trade.set_custom_data("init_stake", float(trade.stake_amount))
        trade.set_custom_data("init_amount", float(trade.amount))
        trade.set_custom_data("fw_init_risk", float(trade.amount) * abs(fill - float(stop)))   # 复盘 R 的分母（v2.10）
        try:                                                # v2.21：版本与计划快照（记录失败不影响交易）
            snap = self.version_info()
            trade.set_custom_data("fw_version", json.dumps(O.short(snap), sort_keys=True))
            try:
                mode = E.effective_mode(self.entry_settings(), plan)
            except ValueError:
                mode = None
            trade.set_custom_data("fw_plan", json.dumps(O.plan_snapshot(plan, mode, fw, snap["params_hash"]),
                                                        ensure_ascii=False, sort_keys=True, default=str))
            f, dd = self.risk_scale(datetime.now(timezone.utc))      # v2.24：这一笔开仓时的弹性风险系数
            trade.set_custom_data("fw_risk_scale", json.dumps({"factor": f, "realized_dd_pct": round(dd, 3)}))
            ss = self.session_scale(trade.pair, getattr(trade, "open_date_utc", None))
            if ss != 1.0:                                   # v2.30：标的休市时开的仓
                trade.set_custom_data("fw_session_scale", ss)
            if plan.get("news"):                            # v2.22：新闻单记下触发它的事件（复盘延迟、归属方式、来源）
                now = datetime.now(timezone.utc)
                ev = next((e for e in self.news_events(now) if e.get("id") == plan["news"]), {"id": plan["news"]})
                trade.set_custom_data("fw_news_event", json.dumps(ev, ensure_ascii=False, sort_keys=True, default=str))
        except Exception:                                   # noqa: BLE001
            logger.exception("写版本 / 计划快照失败：%s", trade.pair)
        self._log_risk(trade, float(stop), "")
        return float(stop)

    def _log_risk(self, trade, stop: float | None, invalid: str) -> None:
        """回测 / hyperopt 时把每笔的初始风险写进旁路文件（v2.11，外部审查 v2.10 P1-2）。freqtrade 的回测导出和 REST 接口
        都不带 custom data，研究端以前只能事后推算（用默认的止损上下限）。路径由研究脚本按每次运行设置（S03_RISK_LOG）。
        止损无效、立即离场的交易：初始风险按下单时生效的止损 × 成交量（这是下单时承担的风险预算）。"""
        path = os.environ.get("S03_RISK_LOG", "")
        if not path or self._runmode() not in RESEARCH_RUNMODES:
            return
        try:
            fw, amt, fill = self.fw_for(trade.pair), float(trade.amount or 0), float(trade.open_rate)
            px = float(getattr(trade, "open_rate_requested", None) or fill)
            order_stop = self._order_stop(trade)
            short = bool(getattr(trade, "is_short", False))
            if stop is not None:
                risk = amt * abs(fill - stop)
            elif order_stop is not None and stop_distance(px, order_stop, short) > 0:
                risk = amt * abs(px - order_stop)
            else:
                risk = None
            rec = {"pair": trade.pair, "open_ts": int(trade.open_date_utc.timestamp()), "is_short": short, "amount": amt, "open_rate": fill,
                   "order_price": px, "order_stop": order_stop, "stop": stop, "init_risk": risk, "invalid": invalid or None,
                   "widened": bool(trade.get_custom_data("stop_widened")), "kept_below_min": bool(trade.get_custom_data("stop_kept_below_min")),
                   **{k: fw[k] for k in ("stop_min_pct", "stop_max_pct", "stop_min_mode", "better_fill_policy")}}
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except Exception:                                 # noqa: BLE001  记录失败只影响研究（缺记录 → R 未知 → 证据不足）
            logger.exception("写初始风险记录失败：%s", trade.pair)

    def order_filled(self, pair, trade, order, current_time, **kwargs) -> None:
        if order.ft_order_side == trade.entry_side:
            self._bind_stop(trade)
        try:
            self.record_plan_fill(pair, trade, order, current_time)
        except Exception:
            logger.exception("记录计划成交失败，保留占用并人工核对：%s", pair)
        try:
            self._record_execution(trade, order)
        except Exception:                                   # noqa: BLE001  记录失败不影响交易
            logger.exception("写执行记录失败：%s", pair)

    def _record_execution(self, trade, order) -> None:
        """执行质量（v2.21，建议 #6 轻量版）：信号价、下单价、成交价、止损价与滑点。写 custom data；设置 S03_EXEC_LOG 时追加 JSON 行。"""
        side = getattr(order, "ft_order_side", None)
        sp = trade.get_custom_data("stop_px")
        sp = float(sp) if sp is not None else None
        short = bool(getattr(trade, "is_short", False))
        if side == trade.entry_side:
            plan = decode_plan(getattr(trade, "enter_tag", None)) or {}
            sig_close = None
            if plan.get("t"):
                df, _ = self.dp.get_analyzed_dataframe(trade.pair, self.timeframe)
                if df is not None and not df.empty:
                    row = df[df["date"] == pd.Timestamp(plan["t"], unit="s", tz="UTC")]
                    sig_close = float(row["close"].iloc[0]) if len(row) else None
            try:
                mode = E.effective_mode(self.entry_settings(), plan)
            except ValueError:
                mode = None
            rec = O.exec_record("entry", trade, order, {
                "entry_mode": mode, "signal_close": sig_close, "plan_cap": plan.get("cap"), "plan_entry": plan.get("entry"),
                "slip_vs_signal_pct": O.adverse_pct(short, sig_close, getattr(order, "safe_price", None), False),
                "stop_px": sp, "params_hash": self.version_info()["params_hash"][:12]})
            trade.set_custom_data("exec_entry", json.dumps(rec, ensure_ascii=False, default=str))
        elif side in (trade.exit_side, "stoploss"):
            rec = O.exec_record("exit", trade, order, {
                "exit_reason": getattr(trade, "exit_reason", None), "stop_px": sp,
                "slip_vs_stop_pct": O.adverse_pct(short, sp, getattr(order, "safe_price", None), True)
                if side == "stoploss" or str(getattr(trade, "exit_reason", "") or "").startswith(("stop", "fw_stop", "fw_no_exchange_stop"))
                else None,
                "params_hash": self.version_info()["params_hash"][:12]})
            trade.set_custom_data("exec_exit", json.dumps(rec, ensure_ascii=False, default=str))
        else:
            return
        O.append_jsonl(os.environ.get("S03_EXEC_LOG", ""), rec)

    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit, after_fill,
                        **kwargs) -> float | None:
        sp = self._bind_stop(trade)
        if sp is None:
            return None                                   # 无效仓位由 custom_exit 立即离场
        try:
            self.manage_plan_stop(trade, current_rate, current_time)
        except Exception:                                 # noqa: BLE001  请求处理出错：保持原止损
            logger.exception("收紧止损请求处理出错，保持原止损：%s", pair)
        sp = self._bind_stop(trade)
        short = bool(getattr(trade, "is_short", False))
        if (current_rate >= sp) if short else (current_rate <= sp):
            # 价格已经穿过止损：stoploss_from_absolute 会返回 0，freqtrade 把 0 当成无效值丢掉，引擎止损停在兜底价
            # （10 倍杠杆约 9.9%）。这里不返回 0，由 custom_exit 立即市价离场（v2.9，外部审查 v2.8 P0）。
            return None
        return stoploss_from_absolute(sp, current_rate, is_short=short, leverage=trade.leverage)

    def _stop_adopted(self, trade, sp: float) -> bool:
        """引擎（和交易所端止损）是否已经采用框架止损：多单 trade.stop_loss 不低于 sp、空单不高于 sp（允许按价格精度取整的误差）。
        兜底止损多单在下方很远（−99% ÷ 杠杆）、空单在上方很远，都不算采用。"""
        if self._live_exchange_stop() and not getattr(trade, "open_sl_orders", None):
            return False          # v2.21（审计 H3）：交易所上没有挂着的止损单，不算采用；价格穿过时由 custom_exit 市价离场
        cur = getattr(trade, "stop_loss", None)
        if cur is None:
            return False
        tol = self.fw["stop_adopted_tol"]
        if getattr(trade, "is_short", False):
            return float(cur) <= sp * (1 + tol)
        return float(cur) >= sp * (1 - tol)

    def _exchange_stop_missing(self, trade, sp, now) -> str | None:
        """实盘开着交易所端止损时，有持仓却没有挂着的止损单：首次发现时间存进 custom data，超过 stop_missing_exit_sec
        返回 fw_no_exchange_stop（v2.21，审计 H3）。止损单重新挂上后清除计时。"""
        if sp is None or not self._live_exchange_stop() or not getattr(trade, "has_open_position", bool(trade.amount)):
            return None
        if getattr(trade, "open_sl_orders", None):
            if trade.get_custom_data("sl_missing_since"):
                trade.set_custom_data("sl_missing_since", "")
            return None
        since = trade.get_custom_data("sl_missing_since")
        now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        if not since:
            trade.set_custom_data("sl_missing_since", now.isoformat())
            logger.error("%s 有持仓但交易所上没有挂着的止损单：%s 秒内没补上就市价离场", trade.pair, self.fw["stop_missing_exit_sec"])
            return None
        if (now - datetime.fromisoformat(str(since))).total_seconds() >= float(self.fw["stop_missing_exit_sec"]):
            return "fw_no_exchange_stop"
        return None

    def _stop_crossed(self, trade, sp: float | None, rate: float) -> bool:
        """价格已经到达或穿过框架止损，而引擎还没采用这个止损（首次绑定前价格已跌破、重启恢复、成交确认延迟）。
        引擎已采用时交给引擎 / 交易所端止损处理，避免重复离场。"""
        if sp is None or rate is None:
            return False
        crossed = float(rate) >= sp if getattr(trade, "is_short", False) else float(rate) <= sp
        return crossed and not self._stop_adopted(trade, sp)

    # ---------------------------------------------------------- 分批与离场
    TP_MAX_ATTEMPTS = 3

    def adjust_trade_position(self, trade, current_time, current_rate, current_profit, min_stake, max_stake,
                              current_entry_rate, current_exit_rate, current_entry_profit, current_exit_profit,
                              **kwargs):
        """分批止盈：是否完成按实际成交量判断（初始数量 − 当前数量），不在下单前标记。
        有未完成的订单时不再下新单；同一档下单 TP_MAX_ATTEMPTS 次仍没成交（拒单、低于最小名义等）就跳过并告警。"""
        sp = self._bind_stop(trade)
        legs = self.take_profit_legs(trade)
        short = bool(getattr(trade, "is_short", False))
        if sp is not None:                                   # v2.102：1R 按入场时的止损算，收紧止损后目标价不变
            sp = self.entry_stop(trade) or sp
        if sp is None or stop_distance(trade.open_rate, sp, short) <= 0 or not legs or getattr(trade, "has_open_orders", False):
            return None
        init_amount = float(trade.get_custom_data("init_amount") or trade.amount)
        exited = 1.0 - float(trade.amount) / init_amount if init_amount > 0 else 0.0
        r_px = abs(trade.open_rate - sp)
        attempts = dict(trade.get_custom_data("tp_attempts") or {})
        skipped = list(trade.get_custom_data("tp_skipped") or [])
        done, cum = [], 0.0
        for r_mult, frac, tag in sorted(legs, key=lambda x: x[0]):
            cum += frac
            if exited >= cum - max(1e-6, 0.02 * frac):     # 允许 2% 的取整误差（交易所按合约最小单位向下取整）
                done.append(tag)
                continue
            if tag in skipped:
                continue
            target = trade.open_rate - r_mult * r_px if short else trade.open_rate + r_mult * r_px
            if (current_rate > target) if short else (current_rate < target):
                break
            if attempts.get(tag, 0) >= self.TP_MAX_ATTEMPTS:
                logger.warning("分批止盈 %s 已下单 %d 次仍未成交，跳过：%s", tag, attempts[tag], trade.pair)
                trade.set_custom_data("tp_skipped", skipped + [tag])
                continue
            target_left = init_amount * (1.0 - min(cum, 1.0))
            amount_out = float(trade.amount) - target_left
            if amount_out <= 0:
                continue
            attempts[tag] = attempts.get(tag, 0) + 1
            trade.set_custom_data("tp_attempts", attempts)
            trade.set_custom_data("tp_done", done)
            return -float(trade.stake_amount) * amount_out / float(trade.amount), tag
        trade.set_custom_data("tp_done", done)
        return None

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        try:
            if self._kill_state().get("killed"):          # v2.21（审计 M3）：总开关触发后全部市价离场
                return "fw_kill"
        except ValueError:
            logger.exception("总开关设置无效")
        sp = self._bind_stop(trade)
        if sp is None and trade.get_custom_data("fw_invalid"):
            return f"fw_invalid_stop:{trade.get_custom_data('fw_invalid')}"
        miss = self._exchange_stop_missing(trade, sp, current_time)
        if miss:
            return miss
        if self._stop_crossed(trade, sp, current_rate):
            if not trade.get_custom_data("stop_crossed_at"):
                trade.set_custom_data("stop_crossed_at", current_time.isoformat())
                logger.error("%s 价格 %s 已穿过框架止损 %s，引擎止损仍为 %s：立即市价离场（离场失败时每轮重试）",
                             pair, current_rate, sp, getattr(trade, "stop_loss", None))
            return "fw_stop_crossed"
        try:
            ax = self._asset_exit(pair, current_time)
        except Exception:                                  # noqa: BLE001  时段检查出错：保守离场（类别配置在启动时已校验）
            logger.exception("资产类别离场检查出错，平仓：%s", pair)
            ax = "fw_session_error"
        if ax:
            return ax
        try:
            max_hold = self.fw_for(pair)["max_hold_days"]
        except ValueError:
            max_hold = self.fw["max_hold_days"]
        if max_hold is not None and current_time - trade.open_date_utc >= timedelta(days=float(max_hold)):
            return "max_hold"
        df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        last = None if df is None or df.empty else df.iloc[-1]
        return self.strategy_exit(pair, trade, current_time, current_rate, last)
