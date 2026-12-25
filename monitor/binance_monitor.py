"""freqtrade 版行情监控进程（独立于 freqtrade，不需要交易所密钥，不消耗 LLM token）。

  python monitor/run_monitor.py alerts -c monitor/monitor.toml

数据来源（全部只读）：
  - 行情交易所（v2.50：venue = auto 时跟 freqtrade 当前的交易所走；支持 Binance USDⓈ-M、OKX 永续，见 venues.py）：
    WebSocket 1 分钟 / 15 分钟 K 线、标记价与资金费率；启动和新增交易对时用 REST 预热
  - 另一家交易所的公开最新价（每 60 秒）：参考价偏离
  - 盯哪些币（v2.50）：配置里的 pairs + freqtrade 当前所有持仓的交易对，持仓变了自动重新订阅
  - freqtrade REST API GET /api/v1/status（每 10 秒）：持仓、初始止损、交易所端止损单是否在场

告警写入 monitor/var/alerts.jsonl；符合限流的再交给 OpenClaw 分析。
freqtrade 不依赖本进程：本进程挂掉，交易与交易所端止损照常运行。
"""
from __future__ import annotations

import json
import os
import threading
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import requests

from alerts_core import SEV_CRIT, SEV_INFO, SEV_WARN, Alert, AlertConfig, AlertEngine, PartialEntryView, PositionView
from agent_spool import SpoolConfig, SpoolNotifier
from openclaw_notify import OpenClawConfig, OpenClawNotifier
from sdnotify import notify
from venues import FEEDS, REFERENCE, make_feed

FAPI = "https://fapi.binance.com"


@dataclass(frozen=True)
class AutoPauseConfig:
    """v2.46（全量审核 A13）：这些告警出现时，监控自己调用 freqtrade 的 stopentry 暂停新开仓，不等 agent。
    只停新开仓：持仓、交易所端止损、框架的离场保护照常；恢复只能由你在服务器上操作。告警类型由你设定。"""
    enabled: bool = False
    rules: tuple[str, ...] = ("stop_missing", "entry_partial_stuck")
    cooldown_s: int = 3600                     # 同一类告警一小时内只暂停一次（stopentry 本身可以重复调用）


@dataclass(frozen=True)
class MonitorConfig:
    pairs: tuple[str, ...] = ("BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "BNB/USDT:USDT", "HYPE/USDT:USDT")
    venue: str = "auto"                                       # v2.50（A10）：auto = 跟 freqtrade 当前的交易所；也可写 binance / okx
    follow_positions: bool = True                             # v2.50：持仓的交易对自动加入监控（不在 pairs 里也盯）
    ws_base: str = "wss://fstream.binance.com/market/stream"   # Binance 2026 年起的新路径；以官方公告为准
    rest_base: str = FAPI
    ft_api_url: str = "http://127.0.0.1:8080"                 # freqtrade api_server 地址
    require_exchange_stop: bool = True                        # 检查交易所端止损单；dry-run 下请先确认 freqtrade 会显示模拟止损单
    journal_path: str = "monitor/var/alerts.jsonl"
    poll_s: int = 10
    ref_every_s: int = 60
    webhook_port: int = 8766                                  # 接收 freqtrade 自带 webhook 的本机端口（0 = 不启用）
    news_file: str = os.environ.get("S03_NEWS_FILE", "")      # v2.21：新闻守卫文件（与 freqtrade 的 S03_NEWS_FILE 相同）；空 = 不检查
    news_events_file: str = os.environ.get("S03_NEWS_EVENTS_FILE", "")   # v2.22：EQN 事件文件；空 = 不检查
    alerts: AlertConfig = field(default_factory=AlertConfig)
    openclaw: OpenClawConfig = field(default_factory=lambda: OpenClawConfig(venue="Binance USDⓈ-M"))
    agent_spool: SpoolConfig = field(default_factory=SpoolConfig)    # v2.42：Hermes 版用文件队列，与 openclaw 二选一
    auto_pause: AutoPauseConfig = field(default_factory=AutoPauseConfig)   # v2.46（A13）：关键告警直接暂停新开仓
    live_book: str = ""                       # v2.85：临场单执行库（/var/lib/s03-ft-live/execution.sqlite）；空 = 不检查
    plan_book: str = ""                       # v2.95：交易计划执行库（/var/lib/s03-ft-agent/execution.sqlite）；空 = 不检查
    regime_events_file: str = ""              # v2.46（A11）：框架写的行情状态切换事件（user_data/logs/fw_regime_events.jsonl）；空 = 不读


def load_config(path: str | None) -> MonitorConfig:
    raw = tomllib.loads(Path(path).read_text("utf-8")) if path and Path(path).exists() else {}

    def tup(d):
        return {k: tuple(v) if isinstance(v, list) else v for k, v in (d or {}).items()}

    base = tup({k: v for k, v in raw.items() if not isinstance(v, dict)})
    return MonitorConfig(**base, alerts=AlertConfig(**tup(raw.get("alerts"))),
                         openclaw=OpenClawConfig(**{"venue": "Binance USDⓈ-M", **tup(raw.get("openclaw"))}),
                         agent_spool=SpoolConfig(**{"venue": "Binance USDⓈ-M", **tup(raw.get("agent_spool"))}),
                         auto_pause=AutoPauseConfig(**tup(raw.get("auto_pause"))))


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def symbol(pair: str) -> str:
    """BTC/USDT:USDT → BTCUSDT"""
    base, rest = pair.split("/")
    return base + rest.split(":")[0]


def coin_of(pair: str) -> str:
    return pair.split("/")[0]


def open_pairs(trades: list[dict]) -> list[str]:
    """freqtrade /status 里未平仓交易的交易对（v2.50：监控自动盯持仓）。"""
    return sorted({str(t["pair"]) for t in trades if t.get("is_open") and t.get("pair")})


class Journal:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def write(self, kind: str, **fields) -> None:
        """每行的 ts 一律是 UTC 文字时间。告警自带的 ts 是数字（秒），换成文字再写（v2.101：以前直接写数字，
        自动回退检查和 24 小时告警统计都读不出时间）。"""
        t = fields.pop("ts", None)
        t = time.gmtime(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else time.gmtime()
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", t), "kind": kind, **fields}
        line = (json.dumps(rec, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        with self.lock, self.path.open("ab+") as f:
            if f.seek(0, os.SEEK_END):                        # 上一次没写完（断电、磁盘满）：另起一行，不和半行连在一起
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    line = b"\n" + line
            f.write(line)

    def update_health(self, now: float, updates: list, ft_ok: bool, limits: AlertConfig, seen_at: float | None = None) -> None:
        """只保存这一轮的最早数据到期时间，任何标的缺行情都不允许自动恢复。
        now 是这一轮开始的时间，seen_at 是读取 updates 的时间（v2.101）：读 freqtrade API 期间到达的行情晚于 now，不算“来自未来”。"""
        from agent_policy import write_json
        seen_at = now if seen_at is None else seen_at
        valid = ft_ok and updates and all(t is not None and t <= seen_at for t in updates)
        expires = min(now + limits.ft_status_stale_s, min(updates) + limits.feed_stale_s) if valid else now
        write_json(self.path.with_suffix(".health.json"), {"checked": now, "expires": expires})

    def fresh(self, now: float) -> bool:
        try:
            data = json.loads(self.path.with_suffix(".health.json").read_text("utf-8"))
            return data["checked"] <= now < data["expires"]
        except (OSError, KeyError, ValueError, TypeError):
            return False

    def read(self) -> list[dict]:
        """损坏的行换成 kind = journal_damaged 的记录（v2.101），时间取它后面第一条好记录的 ts（没有就是 None），由读的一方判断。
        末尾没有换行的半行可能正在写，跳过。"""
        if not self.path.exists():
            return []
        raw, out = self.path.read_bytes(), []
        for x in raw[:raw.rfind(b"\n") + 1].splitlines():
            if not x.strip():
                continue
            try:
                r = json.loads(x)
                if not isinstance(r, dict):
                    raise ValueError
            except ValueError:                                # 含 UnicodeDecodeError
                r = {"ts": None, "kind": "journal_damaged"}
            out.append(r)
        nxt = None
        for r in reversed(out):
            if r.get("kind") == "journal_damaged":
                r["ts"] = nxt
            nxt = r.get("ts")
        return out


# ---------------------------------------------------------------------- freqtrade API（只读）
class FtClient:
    """只用 GET /api/v1/status 与 GET /api/v1/show_config；以及给白名单代理用的 POST /api/v1/stopentry。
    用户名和密码从环境变量 FT_API_USER / FT_API_PASS 读取，绝不交给 OpenClaw。"""

    def __init__(self, url: str):
        self.url = url.rstrip("/")
        user, pw = os.environ.get("FT_API_USER"), os.environ.get("FT_API_PASS")
        self.auth = (user, pw) if user and pw else None
        self.s = requests.Session()

    def get(self, path: str):
        r = self.s.get(f"{self.url}/api/v1/{path}", auth=self.auth, timeout=10)
        r.raise_for_status()
        return r.json()

    def stopentry(self):
        return self.post("stopentry")

    def post(self, path: str):
        """v2.53：白名单代理用。只允许这几个接口（没有下单、平仓、改配置的接口）。"""
        if path not in ("stopentry", "start", "reload_config"):
            raise ValueError(f"不允许调用 {path}")
        r = self.s.post(f"{self.url}/api/v1/{path}", auth=self.auth, timeout=10)
        r.raise_for_status()
        return r.json()


def positions_from_ft(trades: list[dict], require_exchange_stop: bool = True) -> list[PositionView]:
    """把 freqtrade /status 的未平仓交易转成只读持仓视图（多单与空单，v2.13）。"""
    out = []
    for t in trades:
        if not t.get("is_open"):
            continue
        if t.get("amount") is not None and float(t.get("amount") or 0) <= 0:
            continue                                    # 入场单还挂着、没有持仓：不是“缺止损”（v2.9，避免普通挂单误报）
        entry = t.get("open_rate")
        init_stop = t.get("stop_loss_abs")              # 框架止损按价格设定且不移动；initial_* 是兜底的 −99%
        cur_stop = init_stop
        if not entry or not init_stop:
            continue
        has_stop = any(o.get("ft_order_side") == "stoploss" and o.get("is_open") for o in t.get("orders") or [])
        ts = (t.get("open_fill_timestamp") or t.get("open_timestamp") or time.time() * 1000) / 1000
        out.append(PositionView(coin_of(t["pair"]), float(entry), float(init_stop), float(cur_stop),
                                has_stop or not require_exchange_stop, ts, bool(t.get("is_short"))))
    return out


def partial_entries_from_ft(trades: list[dict]) -> list[PartialEntryView]:
    """有部分成交、仍挂着的入场单（多单入场方向 buy，空单 sell；v2.13）。"""
    out = []
    for t in trades:
        if not t.get("is_open"):
            continue
        side = "sell" if t.get("is_short") else "buy"
        for o in t.get("orders") or []:
            if o.get("ft_order_side") == side and o.get("is_open") and float(o.get("filled") or 0) > 0:
                ts = (o.get("order_timestamp") or time.time() * 1000) / 1000
                out.append(PartialEntryView(coin_of(t["pair"]), float(o.get("filled") or 0), ts))
    return out


# ---------------------------------------------------------------------- 监控主体
class BinanceMonitor:
    def __init__(self, cfg: MonitorConfig):
        self.cfg = cfg
        if cfg.venue != "auto" and cfg.venue not in FEEDS:
            raise ValueError(f"venue 只能是 auto 或 {' / '.join(FEEDS)}")
        self.venue = "binance" if cfg.venue == "auto" else cfg.venue   # auto：先按 Binance，读到 freqtrade 的交易所后切换
        self.feed = self._make_feed(self.venue)
        self.pairs: list[str] = []
        self._set_pairs(list(cfg.pairs))
        self.engine = AlertEngine(cfg.alerts)
        self.journal = Journal(cfg.journal_path)
        if cfg.agent_spool.enabled and cfg.openclaw.enabled:
            raise ValueError("[openclaw] 与 [agent_spool] 只能打开一个（v2.42）")
        if cfg.agent_spool.enabled:
            self.notifier = SpoolNotifier(cfg.agent_spool, log=self._notify_log)
        else:
            self.notifier = OpenClawNotifier(cfg.openclaw, log=self._notify_log)
        self.to_agent = cfg.openclaw.enabled or cfg.agent_spool.enabled
        self.ft = FtClient(cfg.ft_api_url)
        self.lock = threading.Lock()
        self.mark: dict[str, dict] = {}
        self.next_funding: dict[str, int] = {}
        self.ws = None
        self._sockets: list = []
        self._ws_gen = 0
        self._ws_lock = threading.Lock()                             # v2.51：代数检查、登记连接、重连换代互斥
        self._seeded: set = set()
        self._pause_failed: dict = {}                                # v2.101：规则 → 还没暂停成功的告警

    def _notify_log(self, d: dict) -> None:
        """通知模块的日志自带 kind（spool_written、openclaw_admitted 等），直接作为日志类型。
        写日志失败不能中断转发线程，也不能中断本轮的其他告警（v2.101）。"""
        try:
            self.journal.write(**d)
        except OSError:
            pass

    # ------------------------------------------------------------------ 行情来源与交易对（v2.50，A10）
    def _make_feed(self, name: str):
        return make_feed(name, self.cfg.ws_base, self.cfg.rest_base) if name == "binance" else make_feed(name)

    def _set_pairs(self, pairs: list[str]) -> None:
        self.pairs = sorted(dict.fromkeys(pairs))
        self.coins = [coin_of(p) for p in self.pairs]
        self.sym2coin = {self.feed.symbol(p).upper(): coin_of(p) for p in self.pairs}

    def sync_pairs(self, trades: list[dict]) -> bool:
        """配置的 pairs + 当前持仓的交易对；有变化就预热新增的并重连。返回是否有变化。"""
        want = sorted({*self.cfg.pairs, *(open_pairs(trades) if self.cfg.follow_positions else [])})
        if want == self.pairs:
            return False
        added = [p for p in want if p not in self.pairs]
        self.journal.write("pairs", venue=self.venue, added=added, removed=[p for p in self.pairs if p not in want])
        with self.lock:
            self._set_pairs(want)
        self.seed([p for p in added if p not in self._seeded])
        self.reconnect()
        return True

    def sync_venue(self, exchange_name) -> bool:
        """venue = auto：freqtrade 的交易所（show_config 的 exchange）变了就切换行情来源。返回是否切换。"""
        if self.cfg.venue != "auto" or not exchange_name:
            return False
        name = str(exchange_name).lower()
        if name == self.venue:
            return False
        if name not in FEEDS:
            if getattr(self, "_venue_warned", None) != name:
                self._venue_warned = name
                self.journal.write("error", where="venue", error=f"监控不支持 {name}，仍按 {self.venue} 取行情")
            return False
        self.journal.write("venue", old=self.venue, new=name)
        with self.lock:
            self.venue, self.feed = name, self._make_feed(name)
            self._set_pairs(self.pairs)
            self._seeded = set()
        self.seed()
        self.reconnect()
        return True

    # ------------------------------------------------------------------ 告警出口
    def live_book_issues(self, now: float, plan: bool = False) -> list[dict]:
        """v2.85：只读临场单执行库（plan：v2.95 交易计划执行库）。读不到时写错误日志、不告警（不当作没有异常，也不阻塞其他检查）。"""
        from datetime import datetime, timezone

        from s03ft import live_order, plan_execution
        try:
            return (plan_execution if plan else live_order).issues(
                datetime.fromtimestamp(now, timezone.utc), self.engine.cfg.live_book_grace_s,
                self.cfg.plan_book if plan else self.cfg.live_book)
        except Exception as e:                                   # noqa: BLE001
            self.journal.write("error", where="plan_book" if plan else "live_book", error=type(e).__name__)
            return []

    LOST_WINDOW_S = 3600      # 示例值：只报最近一小时内处理完的；监控重启后最多重报一次

    def lost_entries(self, now: float, plan: bool = False) -> list[dict]:
        """v2.93：只读执行库里刚处理完的答复丢失入场。读不到时写错误日志。"""
        from datetime import datetime, timezone

        from s03ft import live_order, plan_execution
        try:
            return (plan_execution if plan else live_order).lost_results(
                datetime.fromtimestamp(now, timezone.utc), self.LOST_WINDOW_S, self.cfg.plan_book if plan else self.cfg.live_book)
        except Exception as e:                                   # noqa: BLE001
            self.journal.write("error", where="plan_book" if plan else "live_book", error=type(e).__name__)
            return []

    def live_lock(self, now: float) -> dict | None:
        """v2.97：临场单的锁定标记（只读）。没锁定返回 None。"""
        from datetime import datetime, timezone

        from s03ft import live_guard
        return live_guard.status(datetime.fromtimestamp(now, timezone.utc))["locked"]

    def live_confirm(self, now: float) -> list[dict]:
        """v2.98：等用户确认的临场单（只读）。读不到时写错误日志。"""
        from datetime import datetime, timezone

        from s03ft import live_order
        try:
            return live_order.confirm_view(datetime.fromtimestamp(now, timezone.utc), self.cfg.live_book)["orders"]
        except Exception as e:                                   # noqa: BLE001
            self.journal.write("error", where="live_confirm", error=type(e).__name__)
            return []

    def auto_pause(self, a: Alert) -> bool:
        """v2.46（A13）：告警类型在 [auto_pause] rules 里 → 调 freqtrade stopentry 暂停新开仓。返回是否已暂停。
        同一类告警暂停成功后 cooldown_s 内不再调用；调用失败写日志，不影响告警本身，由主循环每轮重试（v2.101：
        以前失败也开始冷却，之后最长 cooldown_s 内都不会暂停）。"""
        ap = self.cfg.auto_pause
        if not ap.enabled or a.rule not in ap.rules:
            return False
        last = getattr(self, "_auto_pause_ts", None)
        if last is None:
            last = self._auto_pause_ts = {}
        if a.ts - last.get(a.rule, -1e18) < ap.cooldown_s:
            return False
        # 只使用本轮监控已有的状态，不为取证延迟保护性暂停。
        was_running = getattr(self, "_observed_running", False)
        self._observed_running = False
        try:
            self.ft.stopentry()
        except Exception as e:                                        # noqa: BLE001
            if a.rule not in self._pause_failed:                       # 重试期间不重复写
                self.journal.write("auto_pause_error", rule=a.rule, coin=a.coin, error=type(e).__name__)
                self._pause_failed[a.rule] = a
            return False
        last[a.rule] = a.ts
        self._pause_failed.pop(a.rule, None)
        self.journal.write("auto_pause", rule=a.rule, coin=a.coin, detail=a.detail, was_running=was_running)
        return True

    def retry_auto_pause(self, now: float) -> None:
        """上次没暂停成功的，每轮再试，直到成功或离告警超过 cooldown_s（v2.101）。告警可能已经消失，仍然暂停：只收紧，恢复由你决定。"""
        for rule, a in list(self._pause_failed.items()):
            if now - a.ts >= self.cfg.auto_pause.cooldown_s:
                del self._pause_failed[rule]
                self.journal.write("error", where="auto_pause_gave_up", rule=rule, coin=a.coin)
            else:
                self.auto_pause(a)

    def handle(self, alerts) -> None:
        for a in alerts:
            if self.auto_pause(a):
                a.context["auto_paused"] = "监控已自动暂停新开仓（[auto_pause]）；持仓与止损照常，恢复需你手动操作"
            to_llm = self.engine.allow_llm(a)
            self.journal.write("alert", **a.to_dict(), to_openclaw=to_llm and self.to_agent)
            if to_llm:
                st = self.engine.stats.get(a.coin)
                m = self.mark.get(a.coin, {})
                self.notifier.send(a, {"last_px": st.last_price if st else None, "mark_px": m.get("p"),
                                       "index_px": m.get("i"), "funding_8h": m.get("r")})

    # ------------------------------------------------------------------ freqtrade 事件推送（webhook）
    CRIT_EXITS = {"liquidation", "emergency_exit", "fw_stop_crossed"}        # fw_stop_crossed：价格穿过止损时引擎还没采用止损
    CRIT_EXIT_PREFIXES = ("fw_invalid_stop",)                                 # 成交后止损无效，立即离场
    WARN_EXITS = {"stop_loss", "stoploss_on_exchange", "trailing_stop_loss", "force_exit"}

    def on_ft_event(self, d: dict) -> Alert | None:
        """freqtrade webhook（format = json）推来的事件。全部写日志；只有 warning / critical 才可能转给 OpenClaw。
        成交事件不做冷却：每一笔都记录。"""
        typ = str(d.get("type", ""))
        if typ not in ("entry_fill", "exit_fill", "status"):
            return None
        coin = str(d.get("pair", "SYSTEM")).split("/")[0] or "SYSTEM"
        reason = str(d.get("exit_reason") or "")
        if typ == "exit_fill":
            crit = reason in self.CRIT_EXITS or reason.startswith(self.CRIT_EXIT_PREFIXES)
            sev = SEV_CRIT if crit else SEV_WARN if reason in self.WARN_EXITS else SEV_INFO
            detail = f"平仓成交：{reason or '未知原因'}，盈亏 {d.get('profit_amount')}"
            value = _num(d.get("profit_amount"))
        elif typ == "entry_fill":
            sev, detail, value = SEV_INFO, f"入场成交：价格 {d.get('open_rate')}", _num(d.get("open_rate"))
        else:
            txt = str(d.get("status", ""))
            sev = SEV_WARN if any(k in txt.lower() for k in ("error", "warning", "stopped", "liquidation")) else SEV_INFO
            detail, value = f"freqtrade 状态：{txt[:200]}", None
        a = Alert(coin, f"ft_{typ}" + (f"_{reason}" if reason else ""), sev, value, None, time.time(), detail,
                  {k: d.get(k) for k in ("pair", "exit_reason", "profit_amount", "close_rate", "open_rate")})
        with self.lock:
            if self.auto_pause(a):
                a.context["auto_paused"] = "监控已自动暂停新开仓（[auto_pause]）；持仓与止损照常，恢复需你手动操作"
            to_llm = sev != SEV_INFO and self.engine.allow_llm(a)
            self.journal.write("alert", **a.to_dict(), to_openclaw=to_llm and self.to_agent)
            if to_llm:
                self.notifier.send(a)
        return a

    def start_webhook_server(self) -> None:
        if not self.cfg.webhook_port:
            return
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        mon = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path != "/ft-webhook":
                    self.send_response(404)
                    self.end_headers()
                    return
                n = min(int(self.headers.get("Content-Length") or 0), 65536)
                try:
                    mon.on_ft_event(json.loads(self.rfile.read(n) or b"{}"))
                    self.send_response(200)
                except ValueError:
                    self.send_response(400)
                self.end_headers()

            def log_message(self, *a):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", self.cfg.webhook_port), H)
        threading.Thread(target=srv.serve_forever, name="ft-webhook", daemon=True).start()

    def read_regime_events(self) -> list[Alert]:
        """v2.46（A11）：读框架写的行情状态切换事件（只读新增的行），每条变成一条 warning 告警（regime_change），
        写日志并转给 agent。第一次读时跳过已有内容（只提醒监控启动后的切换）。"""
        p = Path(self.cfg.regime_events_file)
        if not p.exists():
            return []
        size = p.stat().st_size
        pos = getattr(self, "_regime_pos", None)
        if pos is None or size < pos:                                 # 第一次读，或文件被轮转
            self._regime_pos = size if pos is None else 0
            if pos is None:
                return []
        out = []
        with p.open("rb") as f:
            f.seek(self._regime_pos)
            data = f.read()
        done = data.rfind(b"\n") + 1                                  # 只读完整的行；写到一半的留到下次
        self._regime_pos += done
        for line in data[:done].splitlines():
            try:
                d = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            out.append(Alert(str(d.get("ref", "SYSTEM")).split("/")[0], "regime_change", SEV_WARN, None, None, time.time(),
                             str(d.get("msg", ""))[:300], {k: d.get(k) for k in ("ref", "day", "from", "to", "slot")}))
        return out

    # ------------------------------------------------------------------ 消息解析（便于测试）
    def on_message(self, raw: str) -> None:
        """交易所原始消息 → 适配器统一的事件（venues.py）→ 告警引擎。"""
        try:
            events = self.feed.parse(raw, self.sym2coin)
        except (ValueError, KeyError, TypeError, IndexError):
            return
        with self.lock:
            for ev in events:
                kind, coin = ev[0], ev[1]
                if kind == "price":
                    self.engine.on_price(coin, ev[2])
                elif kind == "bar":
                    _, _, iv, t, h, lo, c = ev
                    if iv == "1m":
                        self.handle(self.engine.on_bar_1m(coin, t, c))
                    elif iv == "15m":
                        self.handle(self.engine.on_bar_15m(coin, t, h, lo, c))
                elif kind == "mark":
                    _, _, px, nft, rate = ev
                    m = self.mark.setdefault(coin, {})
                    if px is not None:
                        m["p"] = px
                        self.engine.on_price(coin, px)
                    if nft is not None:
                        prev, prev_rate = self.next_funding.get(coin), m.get("r")
                        self.next_funding[coin] = nft
                        if prev is not None and nft > prev and prev_rate is not None:   # 一期资金费刚结算：记录结算前最后一次的费率
                            self.handle(self.engine.on_funding(coin, float(prev_rate)))
                        m["r"] = rate

    # ------------------------------------------------------------------ 预热
    def seed(self, pairs: list[str] | None = None) -> None:
        """预热（启动、切换交易所、新增交易对时）。只清掉这些币的告警冷却记录。"""
        todo = self.pairs if pairs is None else pairs
        for p in todo:
            c = coin_of(p)
            try:
                d = self.feed.seed(p)
                with self.lock:
                    self.engine.seed_funding(c, d["funding"])
                    for t, close in d["bars_1m"]:
                        self.engine.on_bar_1m(c, t, close)
                    for t, h, lo, close in d["bars_15m"]:
                        self.engine.on_bar_15m(c, t, h, lo, close)
                self._seeded.add(p)
            except Exception as e:
                self.journal.write("error", where="seed", venue=self.venue, coin=c, error=repr(e))
        with self.lock:
            for k in [k for k in self.engine._last_fire if k[0] in {coin_of(p) for p in todo}]:
                del self.engine._last_fire[k]

    # ------------------------------------------------------------------ WebSocket（自动重连）
    def ws_url(self) -> str:
        specs = self.feed.ws_specs(self.pairs)
        return specs[0][0] if specs else ""

    def _ws_thread(self, gen: int, idx: int) -> None:
        import websocket                                             # websocket-client

        backoff = 1
        while gen == self._ws_gen:
            specs = self.feed.ws_specs(self.pairs)
            if idx >= len(specs):
                return
            url, subs = specs[idx]
            stop = threading.Event()

            def on_open(ws, subs=subs, stop=stop):
                for m in subs:
                    ws.send(m)
                if self.feed.ping_s:
                    def pinger():
                        while not stop.wait(self.feed.ping_s):
                            try:
                                ws.send("ping")
                            except Exception:                    # noqa: BLE001
                                return
                    threading.Thread(target=pinger, daemon=True).start()

            ws = websocket.WebSocketApp(url, on_open=on_open, on_message=lambda w, m, g=gen: self._on_ws_message(g, m),
                                        on_error=lambda w, e: self.journal.write("ws_error", venue=self.venue, error=repr(e)))
            with self._ws_lock:                                      # v2.51：换代之后不再登记旧一代的连接
                if gen != self._ws_gen:
                    return
                self._sockets.append(ws)
                self.ws = ws
            self.journal.write("ws_connect", venue=self.venue, stream=idx)
            t0 = time.time()
            ws.run_forever(ping_interval=60, ping_timeout=20)        # Binance 每 24 小时会主动断开
            stop.set()
            backoff = 1 if time.time() - t0 > 60 else min(backoff * 2, 60)
            time.sleep(backoff)

    def start_ws(self) -> None:
        gen = self._ws_gen
        for i in range(len(self.feed.ws_specs(self.pairs))):
            threading.Thread(target=self._ws_thread, args=(gen, i), name=f"{self.venue}-ws-{i}", daemon=True).start()

    def _on_ws_message(self, gen: int, raw) -> None:
        """v2.51：旧一代连接在关闭前收到的消息丢掉（可能是已经不跟踪的交易对或旧交易所）。"""
        if gen == self._ws_gen:
            self.on_message(raw)

    def reconnect(self) -> None:
        """关闭现有连接，按当前交易所和交易对重新连接（新一代线程；旧线程看到代数变了就退出）。
        v2.51：换代和登记连接在同一把锁里，旧线程不会在换代之后把连接放进新列表（那样的连接重连时关不掉）。"""
        with self._ws_lock:
            self._ws_gen += 1
            old, self._sockets = self._sockets, []
        for ws in old:
            try:
                ws.close()
            except Exception:                                        # noqa: BLE001
                pass
        if getattr(self, "_running", False):
            self.start_ws()

    # ------------------------------------------------------------------ 主循环
    def run_forever(self) -> None:
        try:                                                         # v2.50：先确定交易所和持仓，再预热，避免预热错交易所
            self.sync_venue((self.ft.get("show_config") or {}).get("exchange"))
            with self.lock:
                self._set_pairs(sorted({*self.cfg.pairs, *(open_pairs(self.ft.get("status")) if self.cfg.follow_positions else [])}))
        except Exception as e:                                       # noqa: BLE001
            self.journal.write("error", where="startup_ft", error=type(e).__name__)
        self.seed()
        self.notifier.start()
        self.start_webhook_server()
        self._running = True
        self.start_ws()
        notify("READY=1")
        last_ref, stale_since = 0.0, None
        while True:
            time.sleep(self.cfg.poll_s)
            notify("WATCHDOG=1")
            now = time.time()
            try:
                ft_ok = True
                try:
                    trades = self.ft.get("status")
                    pos = positions_from_ft(trades, self.cfg.require_exchange_stop)
                    partial = partial_entries_from_ft(trades)
                except Exception as e:
                    ft_ok = False                            # 读不到 ≠ 没有异常：不调用持仓检查，保留计时（v2.10）
                    self.journal.write("error", where="ft_status", error=type(e).__name__)
                state, state_due = None, ft_ok and now - getattr(self, "_last_state_ts", 0.0) >= self.cfg.ref_every_s
                if ft_ok:                                                    # v2.101：每轮都读，自动暂停才能记下暂停前是否在运行
                    try:
                        sc = self.ft.get("show_config")
                        state = sc.get("state")                              # v2.21：STOPPED 时框架离场保护全停
                        if state_due:
                            self._last_state_ts = now
                            self.sync_venue(sc.get("exchange"))              # v2.50：跟着 freqtrade 的交易所走
                    except Exception as e:                                  # noqa: BLE001
                        self.journal.write("error", where="ft_show_config", error=type(e).__name__)
                if ft_ok:
                    self.sync_pairs(trades)                                  # v2.50：持仓的交易对自动加入监控
                with self.lock:
                    self._observed_running = state == "running"
                    self.retry_auto_pause(now)
                    self.handle(self.engine.check_ft_status(ft_ok, now))
                    if ft_ok:
                        self.handle(self.engine.check_positions(pos, now))
                        self.handle(self.engine.check_partial_entries(partial, now))
                    if self.cfg.live_book:
                        self.handle(self.engine.check_live_book(self.live_book_issues(now), now))
                        self.handle(self.engine.check_lost_entries(self.lost_entries(now), now))
                        self.handle(self.engine.check_live_lock(self.live_lock(now), now))
                        self.handle(self.engine.check_live_confirm(self.live_confirm(now), now))
                    if self.cfg.plan_book:
                        self.handle(self.engine.check_live_book(self.live_book_issues(now, True), now, plan=True))
                        self.handle(self.engine.check_lost_entries(self.lost_entries(now, True), now, plan=True))
                    if ft_ok:
                        if state is not None and state_due:
                            n_open = sum(1 for t in trades if t.get("is_open"))
                            self.handle(self.engine.check_bot_state(state, n_open, now))
                    if (self.cfg.news_file or self.cfg.news_events_file) and now - getattr(self, "_last_news_ts", 0.0) >= self.cfg.ref_every_s:
                        self._last_news_ts = now
                        for f, lim, lab in ((self.cfg.news_file, None, "SYSTEM"),
                                            (self.cfg.news_events_file, self.engine.cfg.news_events_max_age_s, "SYSTEM:eqn")):
                            if f:
                                mt = os.path.getmtime(f) if os.path.exists(f) else None
                                self.handle(self.engine.check_news_guard(f, mt, now, lim, lab))
                    self._observed_running = False
                    self.handle(self.engine.check_feed(self.coins, now))
                    updates = [self.engine.stats[c].last_update if c in self.engine.stats else None for c in self.coins]
                    seen_at = time.time()
                try:
                    self.journal.update_health(now, updates, ft_ok, self.engine.cfg, seen_at)
                except OSError:
                    self.journal.write("error", where="monitor_health")
                with self.lock:
                    if self.cfg.regime_events_file:
                        self.handle(self.read_regime_events())
                if now - last_ref >= self.cfg.ref_every_s:
                    last_ref = now
                    ref_feed = self._make_feed(REFERENCE[self.venue])        # 参考价取另一家交易所
                    for p in list(self.pairs):
                        try:
                            ref = ref_feed.last_price(p)
                        except Exception:
                            continue                                         # 另一家没有这个合约（例如部分美股永续）：跳过
                        with self.lock:
                            self.handle(self.engine.on_ref_price(coin_of(p), ref, now))
                lus = [self.engine.stats[c].last_update for c in self.coins if c in self.engine.stats]
                if not lus or min(x or 0 for x in lus) < now - 60:
                    stale_since = stale_since or now
                    if now - stale_since > 60:
                        self.journal.write("ws_force_reconnect")
                        self.reconnect()
                        stale_since = None
                else:
                    stale_since = None
            except Exception as e:
                self.journal.write("error", where="monitor_loop", error=repr(e))
