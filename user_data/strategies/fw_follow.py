"""跟随一个 Hyperliquid 公开地址的“首仓”信号（v2.104，Follow0x9e8b 用）。只读公开接口，不需要密钥，只依赖标准库。

规则（2026-12-31 前定好，参数不再改）：
  - 一段持仓第一次达到 5 万美元 = 触发；之后的加仓、减仓、平仓都不看；
  - 同标的、同方向的上一段持仓在 24 小时内才结束的不算；
  - 触发后的下一个整点进场，方向相同，持有 24 小时。
"""
from __future__ import annotations

import gzip
import json
import time
import urllib.error
import urllib.request

API = "https://api.hyperliquid.xyz/info"
HOUR, DAY = 3600, 86400
TRIGGER, GAP = 50_000, DAY
HISTORY = (1_782_864_000, 1_785_542_400, 1_798_070_400)           # 回测（UTC）：成交从 2026-07-01 读起，信号只取 2026-08-01 至 12-23
LOOKBACK = 30 * DAY                                               # 每次启动重新读这么久的成交（官方文档说接口只给最近 1 万笔）


def post(body: dict):
    err = None
    for wait in (0, 2, 5):
        time.sleep(wait)
        try:
            q = urllib.request.Request(API, json.dumps(body).encode(), {"Content-Type": "application/json"})
            with urllib.request.urlopen(q, timeout=10) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code}"
            if e.code != 429 and e.code < 500:
                break
        except (OSError, ValueError) as e:
            err = repr(e)[:120]
    raise RuntimeError(f"Hyperliquid 成交接口：{err}")


def _r(x: float) -> float:
    return round(x, 6)


def _to(f: dict) -> float:
    return _r(f["p0"] + f["s"] * f["sz"])


def chain(g: list[dict], p: float | None) -> list[dict]:
    """同一毫秒的多笔成交：排成每一笔的成交前仓位都等于上一笔成交后仓位的顺序。原顺序接得上就不动。"""
    if all(abs(_to(a) - b["p0"]) < 2e-6 for a, b in zip(g, g[1:])):
        return g
    left, deg = {}, {}
    for f in reversed(g):
        left.setdefault(_r(f["p0"]), []).append(f)
        deg[_r(f["p0"])] = deg.get(_r(f["p0"]), 0) + 1
        deg[_to(f)] = deg.get(_to(f), 0) - 1
    out = []
    while any(left.values()):                                     # 有漏单时会接成几段
        starts = [n for n, v in left.items() if v]
        n = _r(p) if p is not None and left.get(_r(p)) else next((x for x in starts if deg[x] > 0), None)
        n = min(starts, key=lambda x: abs(x - (p or 0))) if n is None else n
        stack, path = [(n, None)], []
        while stack:
            v = stack[-1][0]
            if left.get(v):
                f = left[v].pop()
                stack.append((_to(f), f))
            else:
                path.append(stack.pop()[1])
        seg = [f for f in reversed(path) if f]
        for f in seg:
            deg[_r(f["p0"])] -= 1
            deg[_to(f)] += 1
        out += seg
        p = _to(seg[-1])
    return out


class Tracker:
    """逐笔推持仓段。每笔成交自带成交前仓位，所以能发现漏单（gaps）。"""

    def __init__(self):
        self.pos, self.cur, self.end, self.traded = {}, {}, {}, {}
        self.sig, self.seen, self.last, self.last_tid, self.known, self.gaps = [], set(), 0, None, None, 0

    def feed(self, fills: list[dict], broken: bool = False) -> None:
        """broken：这批成交和上一批之间有断档，断档前的历史不再可信。"""
        by = {}
        for f in fills:
            if f["tid"] not in self.seen:
                self.seen.add(f["tid"])
                by.setdefault((f["t"], f["coin"]), []).append(f)
        for i, k in enumerate(sorted(by)):
            if self.known is None or (broken and i == 0):
                self.known = k[0]
            for f in chain(by[k], self.pos.get(k[1])):
                self._one(f)
            self.last, self.last_tid = max(self.last, k[0]), by[k][-1]["tid"]

    def _one(self, f: dict) -> None:
        c, t, px, p = f["coin"], f["t"] / 1000, f["px"], f["p0"]
        e, old = self.cur.get(c), self.pos.get(c)
        jump = old is None or abs(old - p) * px > 10
        if old is not None and jump:                              # 中间漏了成交
            self.gaps += 1
        if e and p * e["side"] <= 0 and jump:
            self._close(c, t)
            e = None
        if not e and abs(p) * px >= 10 and jump:                  # 开始看之前就有的仓位：不产生信号
            e = self.cur[c] = dict(side=1 if p > 0 else -1, start=t, trig=t, peak=abs(p))
        q = p + f["s"] * f["sz"]
        if e and (abs(q) * px < 10 or abs(q) <= 1e-3 * e["peak"] or q * e["side"] < 0):
            self._close(c, t)
            e = None
        if not e and abs(q) * px >= 10 and abs(q) > abs(p) * (p * q > 0):
            e = self.cur[c] = dict(side=1 if q > 0 else -1, start=t, trig=None, peak=0.0)
        if e:
            e["peak"] = max(e["peak"], abs(q))
            if e["trig"] is None and abs(q) * px >= TRIGGER:
                e["trig"] = t
                if e["start"] - self.end.get((c, e["side"]), -1e18) > GAP:
                    self.sig.append(dict(coin=c, side=e["side"], trig=t, px=px, entry=(int(t) // HOUR + 1) * HOUR,
                                         blind=e["start"] - self.known / 1000 <= GAP))
        self.pos[c], self.traded[c] = q, t

    def _close(self, c: str, t: float) -> None:
        self.end[(c, self.cur.pop(c)["side"])] = t

    def coins(self, now: float, days: float = 3) -> list[str]:
        """他现在持有的、和最近几天交易过的标的：下一次信号最可能出自这些。"""
        return sorted(c for c, t in self.traded.items() if c in self.cur or now - t < days * DAY)


def slim(x: dict) -> dict:
    return dict(t=x["time"], tid=x["tid"], coin=x["coin"], s=1 if x["side"] == "B" else -1, px=float(x["px"]),
                sz=float(x["sz"]), p0=float(x["startPosition"]))


def is_perp(coin: str) -> bool:
    return coin[:1] not in "@#" and "/" not in coin               # 现货不看


def poll(tr: Tracker, address: str, now: float) -> None:
    """补上上次之后的成交。接不上上次的最后一笔，说明停机太久、超出接口能给的范围，按断档处理。"""
    start, out, got = tr.last or int((now - LOOKBACK) * 1000), [], set()
    while True:
        d = post({"type": "userFillsByTime", "user": address, "startTime": start})
        fresh = [x for x in d if x["tid"] not in got]
        got |= {x["tid"] for x in fresh}
        out += [slim(x) for x in fresh if is_perp(x["coin"])]
        if len(d) < 1000 or not fresh:
            break
        start = max(x["time"] for x in d)
        time.sleep(0.5)
    tr.feed(sorted(out, key=lambda x: x["t"]), broken=tr.last_tid is not None and tr.last_tid not in got)


def replay(file) -> Tracker:
    """回测用：重放存下来的历史成交（s03ft follow data 下载）。逐笔推进，每个信号只用到触发那一刻及以前的成交。
    只留 HISTORY 里的信号：之后的成交要留给模拟盘判断，这里不读。"""
    with gzip.open(file, "rt", encoding="utf-8") as h:
        rows = [x for x in map(json.loads, h) if x["time"] < HISTORY[2] * 1000]
    tr = Tracker()
    tr.feed(sorted((slim(x) for x in rows if is_perp(x["coin"])), key=lambda x: x["t"]))
    tr.sig = [s for s in tr.sig if s["trig"] >= HISTORY[1] and not s["blind"]]
    return tr
