"""告警核心（纯计算，不联网、不调用 LLM）。Hyperliquid 版与 freqtrade 版共用同一份文件（freqtrade 版：monitor/alerts_core.py）。

分工（手册“推荐分工”）：
  1. 策略信号     程序，每根 15 分钟 K 线收盘          —— 不在本模块
  2. 实时监控     程序，WebSocket 行情                  —— feed 把行情喂给 AlertEngine
  3. 告警判断     程序（本模块）：阈值、冷却、去重、限流
  4. 告警分析     OpenClaw，只在告警时（openclaw.py 发送）
  5. 人工决定     你

所有阈值都是示例值，需用回测与 dry-run / 影子模式数据校准。
本模块只产生 Alert，不下单、不改止损、不改参数。
"""
from __future__ import annotations

import hashlib
import math
import time
from collections import deque
from dataclasses import asdict, dataclass, field

SEV_INFO, SEV_WARN, SEV_CRIT = "info", "warning", "critical"


@dataclass(frozen=True)
class AlertConfig:
    # 波动类（示例值）
    shock_sigma: float = 4.0              # |1 分钟收益| > k × 近 24 小时 1 分钟收益标准差
    shock_window: int = 1440              # 1 分钟样本数（24 小时）
    shock_min_samples: int = 240          # 样本不足 4 小时不判断
    range15_atr_mult: float = 2.0         # 15 分钟振幅 > k × ATR(15m, 14)
    atr_period: int = 14
    # 持仓类
    near_stop_r: float = 0.3              # 价格距离止损 < 0.3R
    stop_missing_grace_s: int = 60        # 有持仓但交易所端无止损，持续超过 60 秒才告警（v2.48，用户设定）
    partial_entry_grace_s: int = 60       # 入场单部分成交、剩余部分仍挂着超过 60 秒（已成交部分没有止损）→ critical（示例值）
    live_book_grace_s: int = 120          # v2.85：临场单执行库里的异常（缺止损、撤单待核对等）持续超过 120 秒才告警（示例值）
    ft_status_stale_s: int = 60           # 连续读不到 freqtrade /status 超过 60 秒告警（示例值）
    news_guard_max_age_s: int = 1800      # 新闻守卫文件超过 30 分钟没更新 → 守卫已失效（框架会放行），告警（v2.21，示例值）
    news_events_max_age_s: int = 120      # EQN 事件文件（每 30 秒心跳）超过 2 分钟没更新 → 事件触发扫描停了，告警（v2.22，示例值）
    # 资金费率与参考价
    funding_pctile: float = 0.95          # 超过近 30 天历史的 95% 分位
    funding_abs_floor: float = 0.0001     # 且绝对值 ≥ 0.01%/期（避免低波动期误报）
    ref_dev_pct: float = 0.3              # 与参考交易所价差 > 0.3%
    # 数据流
    feed_stale_s: int = 30                # 行情超过 30 秒无更新
    # 限流
    cooldown_s: int = 15 * 60             # 同一标的、同一规则 15 分钟内只告警一次
    crit_cooldown_s: int = 5 * 60
    max_llm_per_hour: int = 6             # 每小时最多转给 OpenClaw 6 次；critical 不占额度
    rules_enabled: tuple[str, ...] = ("shock_1m", "range_15m", "near_stop", "stop_missing", "entry_partial_stuck", "live_book_stuck", "live_entry_recovered", "live_locked", "live_confirm_needed", "ft_status_stale",
                                      "bot_stopped", "news_guard_stale",
                                      "funding_extreme", "ref_deviation", "feed_stale")


@dataclass
class Alert:
    coin: str
    rule: str
    severity: str
    value: float | None
    threshold: float | None
    ts: float
    detail: str
    context: dict = field(default_factory=dict)

    @property
    def id(self) -> str:
        """确定性 id：同一标的、同一规则、同一分钟只算一次。用作 OpenClaw 的 Idempotency-Key。"""
        raw = f"{self.coin}|{self.rule}|{int(self.ts // 60)}"
        return hashlib.sha256(raw.encode()).hexdigest()[:24]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["id"] = self.id
        return d


@dataclass
class PositionView:
    """持仓的只读视图（来自 HL 状态文件或 freqtrade REST API）。不含账户地址与余额。"""
    coin: str
    entry_px: float
    initial_stop_px: float
    current_stop_px: float
    has_exchange_stop: bool
    since_ts: float                        # 入场成交时间（秒）
    is_short: bool = False                 # v2.13（Pockydetrader）：空单的止损在入场价上方


@dataclass
class PartialEntryView:
    """部分成交、仍挂着的入场单（freqtrade 在这期间不更新持仓数量，交易所上没有止损）。"""
    coin: str
    filled: float
    order_ts: float                        # 下单时间（秒）


class _CoinStats:
    def __init__(self, cfg: AlertConfig):
        self.rets: deque[float] = deque(maxlen=cfg.shock_window)
        self.last_close_1m: float | None = None
        self.last_1m_open_ts: float | None = None
        self.tr15: deque[float] = deque(maxlen=cfg.atr_period)
        self.prev_close_15m: float | None = None
        self.funding_hist: deque[float] = deque(maxlen=24 * 30 * 3)   # 足够容纳 30 天（每小时一期）
        self.last_price: float | None = None
        self.last_update: float | None = None
        self.stop_missing_since: float | None = None
        self.partial_since: float | None = None


def _std(xs) -> float:
    n = len(xs)
    if n < 2:
        return float("nan")
    m = sum(xs) / n
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))


def _quantile(xs, q: float) -> float:
    s = sorted(xs)
    if not s:
        return float("nan")
    pos = (len(s) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


class AlertEngine:
    """喂入行情事件，返回本次产生的告警（已经过冷却与去重）。线程不安全：由单个 feed 线程调用。"""

    def __init__(self, cfg: AlertConfig | None = None, clock=time.time):
        self.cfg = cfg or AlertConfig()
        self.clock = clock
        self.stats: dict[str, _CoinStats] = {}
        self._last_fire: dict[tuple[str, str], float] = {}
        self._lost_seen: set[str] = set()                      # v2.93：已报过的答复丢失入场
        self._llm_times: deque[float] = deque()

    def _st(self, coin: str) -> _CoinStats:
        if coin not in self.stats:
            self.stats[coin] = _CoinStats(self.cfg)
        return self.stats[coin]

    def _on(self, rule: str) -> bool:
        return rule in self.cfg.rules_enabled

    # ------------------------------------------------------------------ 行情输入
    def on_price(self, coin: str, price: float, ts: float | None = None) -> list[Alert]:
        st = self._st(coin)
        st.last_price, st.last_update = price, ts if ts is not None else self.clock()
        return []

    def on_bar_1m(self, coin: str, open_ts: float, close: float) -> list[Alert]:
        """已收盘的 1 分钟 K 线。open_ts 秒。重复推送同一根会被忽略。"""
        st = self._st(coin)
        if st.last_1m_open_ts is not None and open_ts <= st.last_1m_open_ts:
            return []
        out: list[Alert] = []
        if st.last_close_1m:
            r = close / st.last_close_1m - 1
            sigma = _std(st.rets)
            if (self._on("shock_1m") and len(st.rets) >= self.cfg.shock_min_samples and sigma > 0
                    and abs(r) > self.cfg.shock_sigma * sigma):
                out += self._emit(Alert(coin, "shock_1m", SEV_WARN, round(r * 100, 4),
                                        round(self.cfg.shock_sigma * sigma * 100, 4), open_ts + 60,
                                        f"1 分钟涨跌 {r:+.2%}，超过 {self.cfg.shock_sigma:g} 倍 24 小时标准差",
                                        {"sigma_pct": round(sigma * 100, 4)}))
            st.rets.append(r)
        st.last_close_1m, st.last_1m_open_ts = close, open_ts
        st.last_price, st.last_update = close, open_ts + 60
        return out

    def on_bar_15m(self, coin: str, open_ts: float, high: float, low: float, close: float) -> list[Alert]:
        """已收盘的 15 分钟 K 线。ATR 用此前 14 根计算，不含当前这根。"""
        st = self._st(coin)
        out: list[Alert] = []
        if self._on("range_15m") and len(st.tr15) == self.cfg.atr_period:
            atr = sum(st.tr15) / len(st.tr15)
            rng = high - low
            if atr > 0 and rng > self.cfg.range15_atr_mult * atr:
                out += self._emit(Alert(coin, "range_15m", SEV_WARN, round(rng / atr, 3),
                                        self.cfg.range15_atr_mult, open_ts + 900,
                                        f"15 分钟振幅为 ATR 的 {rng / atr:.1f} 倍", {"atr": atr, "range": rng}))
        pc = st.prev_close_15m
        tr = max(high - low, abs(high - pc), abs(low - pc)) if pc is not None else high - low
        st.tr15.append(tr)
        st.prev_close_15m = close
        return out

    def on_funding(self, coin: str, rate: float, ts: float | None = None) -> list[Alert]:
        """每期资金费率（HL 每小时一期，Binance 每 8 小时一期；同一交易所内口径一致即可）。"""
        st = self._st(coin)
        out: list[Alert] = []
        hist = st.funding_hist
        if self._on("funding_extreme") and len(hist) >= 48:
            q = _quantile([abs(x) for x in hist], self.cfg.funding_pctile)
            if abs(rate) > max(q, self.cfg.funding_abs_floor):
                out += self._emit(Alert(coin, "funding_extreme", SEV_INFO, rate, max(q, self.cfg.funding_abs_floor),
                                        ts if ts is not None else self.clock(), f"资金费率 {rate:+.4%} 高于近 30 天 {self.cfg.funding_pctile:.0%} 分位"))
        hist.append(rate)
        return out

    def seed_funding(self, coin: str, rates) -> None:
        """启动时用历史资金费率填充，避免前 48 期无法判断。"""
        for r in rates:
            self._st(coin).funding_hist.append(float(r))

    def on_ref_price(self, coin: str, ref_px: float, ts: float | None = None) -> list[Alert]:
        st = self._st(coin)
        if not self._on("ref_deviation") or not st.last_price or not ref_px:
            return []
        dev = (st.last_price / ref_px - 1) * 100
        if abs(dev) > self.cfg.ref_dev_pct:
            return self._emit(Alert(coin, "ref_deviation", SEV_WARN, round(dev, 4), self.cfg.ref_dev_pct,
                                    ts if ts is not None else self.clock(), f"与参考交易所价差 {dev:+.2f}%", {"ref_px": ref_px,
                                                                                    "px": st.last_price}))
        return []

    # ------------------------------------------------------------------ 持仓与数据流（定时调用，建议每 5–10 秒）
    _ft_ok_ts: float | None = None
    _ft_fail_since: float | None = None

    def check_ft_status(self, ok: bool, now: float | None = None) -> list[Alert]:
        """freqtrade /status 读取结果（v2.10，外部审查 v2.9 P2-1）。读取失败时调用方不要再调 check_positions /
        check_partial_entries（空列表会被当成“异常已经消失”而清零计时）；这里连续失败超过 ft_status_stale_s 告警：
        失败前正在计时缺止损或部分成交 → critical，否则 warning。"""
        now = now if now is not None else self.clock()
        if ok:
            self._ft_ok_ts, self._ft_fail_since = now, None
            return []
        if self._ft_fail_since is None:
            self._ft_fail_since = now
        age = now - self._ft_fail_since
        if not self._on("ft_status_stale") or age < self.cfg.ft_status_stale_s:
            return []
        pending = [c for c, st in self.stats.items() if st.partial_since is not None or st.stop_missing_since is not None]
        sev = SEV_CRIT if pending else SEV_WARN
        detail = (f"连续 {int(age)} 秒读不到 freqtrade 状态" +
                  (f"；读不到之前 {','.join(pending)} 正在计时缺止损或部分成交，计时保留" if pending else ""))
        return self._emit(Alert("SYSTEM", "ft_status_stale", sev, round(age, 1), self.cfg.ft_status_stale_s, now, detail,
                                {"pending": pending}))

    def check_bot_state(self, state: str | None, n_open: int, now: float | None = None) -> list[Alert]:
        """freqtrade 处于 STOPPED（v2.21，审计 H1）：不跑交易循环，框架的全部离场保护（止损穿越兜底、止损单缺失离场、
        最长持有、收盘 / 事件前平仓、分批止盈、总开关）都停了，只剩交易所端止损单。有持仓 → critical，没有 → warning。"""
        now = now if now is not None else self.clock()
        if not self._on("bot_stopped") or str(state or "").lower() != "stopped":
            return []
        sev = SEV_CRIT if n_open > 0 else SEV_WARN
        detail = (f"freqtrade 处于 STOPPED，{n_open} 个持仓没有框架离场保护（只剩交易所端止损单）；用 /start 或 /pause 恢复管理"
                  if n_open else "freqtrade 处于 STOPPED：不会开仓，也不会管理持仓")
        return self._emit(Alert("SYSTEM", "bot_stopped", sev, n_open, 0, now, detail, {"state": state}))

    def check_news_guard(self, path: str, mtime: float | None, now: float | None = None, max_age_s: int | None = None,
                         label: str = "SYSTEM") -> list[Alert]:
        """新闻守卫文件（v2.21，审计 Low）：配置了路径但文件不存在或超过 news_guard_max_age_s 没更新 → 守卫已失效。
        框架这时放行（只收紧、不卡住交易的设计），所以要靠这里提醒。"""
        now = now if now is not None else self.clock()
        if not path or not self._on("news_guard_stale"):
            return []
        lim = max_age_s if max_age_s is not None else self.cfg.news_guard_max_age_s
        age = None if mtime is None else now - mtime
        if age is not None and age < lim:
            return []
        detail = (f"新闻文件不存在：{path}" if age is None else
                  f"新闻文件 {int(age)} 秒没更新（上限 {lim}）：框架已忽略这个文件（守卫失效，也没有新的新闻信号）")
        return self._emit(Alert(label, "news_guard_stale", SEV_WARN, round(age, 1) if age is not None else -1,
                                lim, now, detail, {"path": path}))

    def check_partial_entries(self, entries: list[PartialEntryView], now: float | None = None) -> list[Alert]:
        """部分成交、撤单没完成的入场单：从第一次看到起持续超过 partial_entry_grace_s → critical。
        计时从监控第一次看到开始（不依赖 freqtrade 的超时分支，也不读 freqtrade 日志）。"""
        now = now if now is not None else self.clock()
        out: list[Alert] = []
        seen = {e.coin for e in entries}
        for coin, st in self.stats.items():
            if coin not in seen:
                st.partial_since = None
        if not self._on("entry_partial_stuck"):
            return out
        for e in entries:
            st = self._st(e.coin)
            if st.partial_since is None:
                st.partial_since = now
            age = now - st.partial_since
            if age >= self.cfg.partial_entry_grace_s:
                out += self._emit(Alert(e.coin, "entry_partial_stuck", SEV_CRIT, round(age, 1), self.cfg.partial_entry_grace_s,
                                        now, f"入场单部分成交 {e.filled}，剩余部分 {int(age)} 秒仍未撤掉：已成交部分在交易所上没有止损，"
                                             "新开仓已被框架暂停，需要人工在交易所处理", {"filled": e.filled}))
        return out

    LIVE_BOOK_TEXT = {"stop_missing": "已成交但交易所上没有止损", "verify_cancel": "本地交易消失，等交易所零成交证明",
                      "unverified": "已占用但没有订单证据", "cancel_pending": "撤单中但挂单还在",
                      "manage_pending": "交易员的管理请求没人执行",
                      "follow_pending": "影子已结束但跟随平仓没人执行"}

    def check_live_book(self, issues: list[dict], now: float | None = None, plan: bool = False) -> list[Alert]:
        """v2.85：临场单执行库（s03ft.live_order.issues）里已持续超过宽限期的异常 → critical。计时以执行库记录为准。
        plan（v2.95）：交易计划执行库（s03ft.plan_execution.issues）。"""
        now = now if now is not None else self.clock()
        out: list[Alert] = []
        if not self._on("live_book_stuck"):
            return out
        for i in issues:
            out += self._emit(Alert(i["pair"], "live_book_stuck", SEV_CRIT, i["age_s"], self.cfg.live_book_grace_s, now,
                                    f"{'交易计划' if plan else '临场单'} {i['id'][:12]}：{self.LIVE_BOOK_TEXT.get(i['kind'], i['kind'])}，已 {int(i['age_s'])} 秒；"
                                    "用 s03ft " + ("gate plan list" if plan else "live-order status") + " 核对", {"order_id": i["id"], "kind": i["kind"]}))
        return out

    def check_lost_entries(self, results: list[dict], now: float | None = None, plan: bool = False) -> list[Alert]:
        """v2.93：AgentLive（v2.95 起含 AgentPlan）处理完一笔答复丢失的入场。每份单只报一次，不套用同标的冷却。"""
        now = now if now is not None else self.clock()
        if not self._on("live_entry_recovered"):
            return []
        from s03ft import live_order
        out = []
        for r in results:
            if r["id"] in self._lost_seen:
                continue
            self._lost_seen.add(r["id"])
            sev = SEV_CRIT if live_order.LOST_RESULTS[r["event"]] == "closed" else SEV_WARN
            out.append(Alert(r["pair"], "live_entry_recovered", sev, r.get("gross_pnl"), None, now,
                             f"{'交易计划' if plan else '临场单'} {r['id'][:12]} 的入场答复丢失：{live_order.LOST_TEXT[r['event']]}"
                             + ("。今天（UTC）不再开新仓" if r["event"] == "closed" else ""),
                             {"order_id": r["id"], "kind": r["event"]}))
        return out

    def check_live_lock(self, lock: dict | None, now: float | None = None) -> list[Alert]:
        """v2.97：临场单被自动锁定。每次锁定只报一次（按锁定时间区分）。"""
        now = now if now is not None else self.clock()
        if lock is None or not self._on("live_locked") or lock["at"] == getattr(self, "_lock_seen", 0):
            return []
        self._lock_seen = lock["at"]
        return [Alert("临场单", "live_locked", SEV_CRIT, None, None, now,
                      f"临场单已自动锁定，不再开新仓，已有持仓照常管理。原因：{'；'.join(lock['reasons'])}。核对后由你解锁",
                      {"at": lock["at"]})]

    def check_live_confirm(self, orders: list[dict], now: float | None = None) -> list[Alert]:
        """v2.98：有临场单等用户确认。每份只报一次；用 critical 是因为有时限，不能被每小时转发上限挡掉。"""
        now = now if now is not None else self.clock()
        if not self._on("live_confirm_needed"):
            return []
        seen = self.__dict__.setdefault("_confirm_seen", set())
        out = []
        for o in orders:
            if o["answer"] is None and o["id"] not in seen:
                seen.add(o["id"])
                out.append(Alert(o["pair"], "live_confirm_needed", SEV_CRIT, o["entry_price"], None, now,
                                 f"模拟盘临场单 {o['id']} 等用户本人确认：{'做多' if o['side'] > 0 else '做空'} {o['entry_price']:g}，"
                                 f"止损 {o['stop']:g}，风险系数 {o['risk_scale']:g}，{o['expires'][:16]}（UTC）前有效。"
                                 "用户运行 sudo s03ft live-confirm yes（或 no）加单据编号；agent 不能代为确认",
                                 {"order_id": o["id"]}))
        return out

    def check_positions(self, positions: list[PositionView], now: float | None = None) -> list[Alert]:
        now = now if now is not None else self.clock()
        out: list[Alert] = []
        held = {p.coin for p in positions}
        for coin, st in self.stats.items():
            if coin not in held:
                st.stop_missing_since = None
        for p in positions:
            st = self._st(p.coin)
            if self._on("stop_missing"):
                if not p.has_exchange_stop:
                    if st.stop_missing_since is None:
                        st.stop_missing_since = now
                    if now - st.stop_missing_since >= self.cfg.stop_missing_grace_s:
                        out += self._emit(Alert(p.coin, "stop_missing", SEV_CRIT, now - st.stop_missing_since,
                                                self.cfg.stop_missing_grace_s, now,
                                                "有持仓但交易所端没有止损单（程序的风控层应已在处理）"))
                else:
                    st.stop_missing_since = None
            sgn = -1.0 if p.is_short else 1.0       # 空单：止损在上方，价格上涨才接近止损
            r_unit = sgn * (p.entry_px - p.initial_stop_px)
            if self._on("near_stop") and st.last_price and r_unit > 0:
                dist_r = sgn * (st.last_price - p.current_stop_px) / r_unit
                if 0 <= dist_r < self.cfg.near_stop_r:
                    out += self._emit(Alert(p.coin, "near_stop", SEV_INFO, round(dist_r, 3), self.cfg.near_stop_r, now,
                                            f"价格距离止损 {dist_r:.2f}R", {"stop_px": p.current_stop_px,
                                                                         "px": st.last_price}))
        return out

    def check_feed(self, coins, now: float | None = None) -> list[Alert]:
        now = now if now is not None else self.clock()
        out: list[Alert] = []
        if not self._on("feed_stale"):
            return out
        for c in coins:
            lu = self._st(c).last_update
            if lu is None or now - lu > self.cfg.feed_stale_s:
                age = None if lu is None else round(now - lu, 1)
                out += self._emit(Alert(c, "feed_stale", SEV_WARN, age, self.cfg.feed_stale_s, now,
                                        "行情数据中断" if lu else "尚未收到行情"))
        return out

    # ------------------------------------------------------------------ 冷却、去重、限流
    def _emit(self, a: Alert) -> list[Alert]:
        key = (a.coin, a.rule)
        cd = self.cfg.crit_cooldown_s if a.severity == SEV_CRIT else self.cfg.cooldown_s
        last = self._last_fire.get(key)
        if last is not None and a.ts - last < cd:
            return []
        self._last_fire[key] = a.ts
        return [a]

    def allow_llm(self, a: Alert, now: float | None = None) -> bool:
        """是否把这条告警转给 OpenClaw。critical 总是转发（不占额度）；其余每小时最多 max_llm_per_hour 次。
        超出时只写日志，不调用 LLM。"""
        if a.severity == SEV_CRIT:
            return True
        now = now if now is not None else self.clock()
        while self._llm_times and now - self._llm_times[0] > 3600:
            self._llm_times.popleft()
        if len(self._llm_times) >= self.cfg.max_llm_per_hour:
            return False
        self._llm_times.append(now)
        return True


class BarCloser:
    """把交易所推送的“进行中 K 线”转成“已收盘 K 线”：同一 key 的开盘时间前进时，返回上一根。
    适用于 Hyperliquid candle 订阅（每次推送当前 K 线快照）。Binance 推送自带 x=true 收盘标记，可不用它。"""

    def __init__(self):
        self.cur: dict[tuple[str, str], dict] = {}

    def push(self, coin: str, interval: str, bar: dict) -> dict | None:
        """bar 需含 t（开盘时间，毫秒）、o、h、l、c（数值）。返回已收盘的上一根或 None。"""
        key = (coin, interval)
        prev = self.cur.get(key)
        self.cur[key] = bar
        if prev is not None and bar["t"] > prev["t"]:
            return prev
        return None
