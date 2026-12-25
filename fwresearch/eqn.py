"""方程式新闻 EQN（https://eqn.news/api-docs）：事件触发的新闻扫描（v2.22）。

和 Odaily 的周期采集（s03-news.timer，每 5 分钟）并行：
- WebSocket wss://api.eqn.news/public/ws：服务器推送主频道快讯（不需要订阅消息、不需要密钥），收到即分类；
  每 30 秒发一次文本 "ping"（服务器回 "pong"），断线按 1、2、4 … 30 秒加随机抖动重连。
- REST 兜底 GET /public/v1/news?channel=all：每 poll_s 秒（默认 5，示例值）拉最新一页（ETag 条件请求），覆盖 WebSocket
  不推送的频道（币安公告、韩所、Hyperliquid、TradFi 等）和断线期间的空档。限速：全部公开接口合计每 10 秒 30 次，
  默认每 10 秒 2 次。
- 收到的快讯写进存档（来源 eqn / eqn_ws），分类成事件（fwresearch.news_events），新事件**立即**写进事件文件；
  没有新事件时每 heartbeat_s 秒刷新一次文件（generated_at 与来源状态），框架据此判断文件是否过期。
框架在每轮循环（freqtrade process_throttle_secs，默认 5 秒）检查事件文件，出现新事件就让相关交易对立即重新评估信号，
不等下一根 K 线（user_data/strategies/framework_base.py 的 _news_trigger）。

EQN 声明：正文为自动抓取与机器翻译，可能不准确；ai 字段是 AI 生成。没有找到关于自动交易用途的条款（未知）。
只依赖标准库；WebSocket 用 freqtrade 自带的依赖 websockets（freqtrade 的虚拟环境里已经有）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from fwresearch import news_rules as nr
from fwresearch import news_events as ne

REST = "https://api.eqn.news/public/v1"
WS = "wss://api.eqn.news/public/ws"
UA = "s03-news/2.26 (+Pockydetrader)"
logger = logging.getLogger("eqn")


class EQNError(RuntimeError):
    pass


def _ssl_context() -> ssl.SSLContext:
    import os
    ca = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
    return ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()


class EQN:
    """REST 客户端。latest(now, lang) 与 Odaily 同一接口，也可以放进周期采集（--sources eqn）。"""
    name = "eqn"

    def __init__(self, base: str = REST, timeout: float = 10.0):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.etag: str | None = None
        self._ctx = _ssl_context()

    def _get(self, path: str, params: dict, etag: str | None = None) -> tuple[int, dict | None, str | None]:
        url = f"{self.base}{path}?{urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})}"
        headers = {"User-Agent": UA, "Accept": "application/json"}
        if etag:
            headers["If-None-Match"] = etag
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ctx) as r:
                return r.status, json.loads(r.read().decode("utf-8")), r.headers.get("ETag")
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return 304, None, etag
            if e.code in (429, 503):
                raise EQNError(f"HTTP {e.code}，Retry-After {e.headers.get('Retry-After')}") from None
            raise EQNError(f"HTTP {e.code}") from None

    def news(self, channel: str = "all", limit: int = 50, before: str | None = None, conditional: bool = False) -> list[dict] | None:
        """最新一页。conditional = True 时带 ETag，没有变化返回 None。"""
        status, data, tag = self._get("/news", {"channel": channel, "limit": limit, "before": before},
                                      self.etag if conditional else None)
        if status == 304:
            return None
        if conditional:
            self.etag = tag
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise EQNError("返回格式不是 {items: [...]}")
        return data["items"]

    def latest(self, now: datetime, lang: str | None = None) -> list[dict]:
        return [normalize_rest(i, now) for i in self.news()]


def normalize_rest(item: dict, received: datetime) -> dict:
    """REST NewsBrief → 存档行（与 news_rules.normalize 同一结构，另加 coins、channels、ai_type）。"""
    zh, en = item.get("zh") or "", item.get("en") or ""
    t = ne._parse(item.get("time"))
    chans = item.get("channels") or []
    ai = item.get("ai") or {}
    return {"source": "eqn", "id": item.get("no"), "category": chans[0] if chans else "all",
            "title": (zh or en)[:300], "content": (zh + ("\n" + en if en and en != zh else ""))[:2000],
            "coins": [str(c).upper() for c in item.get("coins") or []], "channels": chans,
            "ai_type": ((ai.get("summary") or {}).get("type")) if isinstance(ai, dict) else None,
            "link": item.get("url") or "", "source_url": item.get("source_url") or "", "outlet": item.get("source") or "",
            "create_time_raw": str(item.get("time", "")), "create_time_utc": t.isoformat() if t else None,
            "received_at": received.isoformat()}


def normalize_ws(frame: dict, received: datetime) -> dict:
    """WebSocket 推送帧 → 存档行。推送没有编号，用标题哈希去重；正文就是标题（原文语言）。"""
    title = str(frame.get("news_title") or "")
    ts = frame.get("timestamp")
    t = datetime.fromtimestamp(int(ts), timezone.utc) if isinstance(ts, (int, float)) else None
    return {"source": "eqn_ws", "id": "ws:" + hashlib.sha1(title.encode()).hexdigest()[:16], "category": "main",
            "title": title[:300], "content": title[:2000], "coins": [str(c).upper() for c in frame.get("coins_included") or []],
            "channels": ["main"], "ai_type": None, "link": frame.get("url") or "", "outlet": frame.get("source_name") or "",
            "create_time_raw": str(ts), "create_time_utc": t.isoformat() if t else None, "received_at": received.isoformat()}


def check(client: EQN | None = None) -> dict:
    c = client or EQN()
    try:
        items = c.news(limit=5)
        return {"source": "eqn", "ok": True, "items": len(items), "latest": items[0].get("time") if items else None}
    except (EQNError, OSError, ValueError) as e:
        return {"source": "eqn", "ok": False, "error": str(e)}


class Runner:
    """常驻进程：WebSocket + REST 轮询兜底 → 存档 + 事件文件。"""

    def __init__(self, events_out: str, archive_dir: str, poll_s: float = 5.0, heartbeat_s: float = 30.0,
                 client: EQN | None = None, ws_url: str = WS, connect=None):
        self.store = ne.EventStore(events_out)
        self.archive = nr.Archive(archive_dir)
        self.poll_s, self.heartbeat_s = float(poll_s), float(heartbeat_s)
        self.client = client or EQN()
        self.ws_url = ws_url
        self._connect = connect
        self.status = {"eqn_ws": {"ok": False, "error": "未连接"}, "eqn_rest": {"ok": False, "error": "未请求"}}
        self.last_write = 0.0
        self.seen_rest: set = set()
        self.n_items = self.n_events = 0
        self._lock = threading.RLock()                       # v2.103：WebSocket 在主线程、REST 在工作线程，两边都改事件表和写文件
        self._unwritten = False                              # 有事件还没写进事件文件

    # ------------------------------------------------------------------ 处理一条
    def handle(self, items: list[dict], now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(timezone.utc)
        if not items:
            return []
        with self._lock:
            new = []
            for i in items:                                  # 先更新事件（守卫用），再存档：存档失败不影响守卫
                new += self.store.add(ne.events_for_item(i))
            self.n_items += len(items)
            if new:
                self.n_events += len(new)
                self._unwritten = True
                for e in new:
                    logger.warning("新闻事件：%s %s（%s，%s 归属，延迟 %s 秒）%s", e["target"], e["category"], e["bias"],
                                   e["attribution"], e["latency_s"], e["title"][:80])
            if self._unwritten:                              # 上次没写成功的这次补上
                self.write(now)
            self.archive.add(items, now)
        return new

    def write(self, now: datetime | None = None) -> None:
        with self._lock:
            self.store.write(now or datetime.now(timezone.utc), self.status)
            self._unwritten = False
            self.last_write = time.monotonic()

    def poll_once(self, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(timezone.utc)
        try:
            items = self.client.news("all", 50, conditional=True)
            self.status["eqn_rest"] = {"ok": True, "at": now.isoformat()}
        except (EQNError, OSError, ValueError) as e:
            self.status["eqn_rest"] = {"ok": False, "error": str(e)[:200], "at": now.isoformat()}
            return []
        if items is None:
            return []
        first = not self.seen_rest
        fresh = [i for i in items if i.get("no") not in self.seen_rest]
        rows = [normalize_rest(i, now) for i in fresh]
        if first:                     # 启动时拉到的是已经发布过的旧快讯：收到时间按发布时间记，不当作新事件触发信号
            for r in rows:
                r["received_at"] = r["create_time_utc"] or r["received_at"]
                r["startup"] = True
        try:
            new = self.handle(rows, now)
        except Exception as e:                               # noqa: BLE001  v2.103：这一批没处理完，下一轮重新取，不能当作看过
            self.client.etag = None
            self.status["eqn_rest"] = {"ok": False, "error": f"处理失败：{type(e).__name__}: {str(e)[:150]}", "at": now.isoformat()}
            logger.exception("处理新闻失败，下一轮重试")
            return []
        self.seen_rest |= {i.get("no") for i in items}
        if len(self.seen_rest) > 5000:
            self.seen_rest = {i.get("no") for i in items}
        return new

    def on_ws_message(self, msg, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(timezone.utc)
        if isinstance(msg, bytes):
            msg = msg.decode("utf-8", "replace")
        if msg.strip() == "pong":
            self.status["eqn_ws"]["pong_at"] = now.isoformat()
            return []
        try:
            frame = json.loads(msg)
        except ValueError:
            return []
        if not isinstance(frame, dict) or "news_title" not in frame:
            return []
        self.status["eqn_ws"]["last_msg_at"] = now.isoformat()
        return self.handle([normalize_ws(frame, now)], now)

    # ------------------------------------------------------------------ 异步循环
    async def _ws_loop(self, stop: asyncio.Event) -> None:
        if self._connect is None:
            import websockets                              # freqtrade 依赖，虚拟环境里已有
            self._connect = lambda url: websockets.connect(url, ping_interval=None, max_size=2 ** 20,
                                                           user_agent_header=UA, open_timeout=15)
        backoff = 1.0
        while not stop.is_set():
            try:
                async with self._connect(self.ws_url) as ws:
                    self.status["eqn_ws"] = {"ok": True, "connected_at": datetime.now(timezone.utc).isoformat()}
                    backoff = 1.0
                    pinger = asyncio.create_task(self._pinger(ws, stop))
                    try:
                        async for msg in ws:
                            try:
                                self.on_ws_message(msg)
                            except Exception:               # noqa: BLE001  写文件失败不断开连接；REST 轮询会再取到
                                logger.exception("处理新闻推送失败")
                            if stop.is_set():
                                break
                    finally:
                        pinger.cancel()
                self.status["eqn_ws"] = {"ok": False, "error": "连接关闭"}
            except asyncio.CancelledError:
                raise
            except Exception as e:                          # noqa: BLE001  任何连接错误都重连
                self.status["eqn_ws"] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:150]}"}
            if stop.is_set():
                break
            await asyncio.sleep(backoff + random.uniform(0, backoff / 2))
            backoff = min(backoff * 2, 30.0)

    @staticmethod
    async def _pinger(ws, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await asyncio.sleep(30)
            await ws.send("ping")

    async def _poll_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:                                             # v2.103：任何一轮出错都不能让轮询停下（以前会一直停到重启）
                await asyncio.to_thread(self.poll_once)
                if time.monotonic() - self.last_write >= self.heartbeat_s:
                    self.write()
            except Exception as e:                           # noqa: BLE001
                self.status["eqn_rest"] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:150]}"}
                logger.exception("新闻轮询出错，下一轮继续")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.poll_s)
            except asyncio.TimeoutError:
                pass

    async def run(self, stop: asyncio.Event | None = None, ws: bool = True) -> None:
        stop = stop or asyncio.Event()
        self.write()
        tasks = [asyncio.create_task(self._poll_loop(stop))]
        if ws:
            tasks.append(asyncio.create_task(self._ws_loop(stop)))
        else:
            self.status["eqn_ws"] = {"ok": False, "error": "未启用"}
        try:
            await stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.write()


def run_forever(events_out: str, archive_dir: str, poll_s: float = 5.0, ws: bool = True) -> None:
    import signal
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    r = Runner(events_out, archive_dir, poll_s)

    async def main():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for s in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(s, stop.set)
        await r.run(stop, ws=ws)

    logger.info("EQN 事件触发扫描：WebSocket %s，REST 每 %s 秒（%s），事件文件 %s", "开" if ws else "关", poll_s, REST, events_out)
    asyncio.run(main())
