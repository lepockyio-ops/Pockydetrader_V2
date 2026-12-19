"""交易所官方模拟盘守卫（v2.16，v2.17 扩展到 OKX；v2.41 删除 Bitget / Bybit / Gate）：配置标了 fw_testnet_only 时，机器人只能连接交易所的
官方模拟盘或测试网。

freqtrade 在 dry_run = false 时会真实下单。官方模拟盘的订单用虚拟资金，但下单路径和实盘一样，所以必须确认 freqtrade 实际使用的
ccxt 对象（同步、异步）真的指向模拟环境。各交易所的切换方式不同，规则按交易所写：
  - 独立域名（Binance demo-fapi、Hyperliquid testnet）：接口主机必须全部在白名单里；
  - 同域名 + 请求头（OKX x-simulated-trading: 1）：主机只能是该交易所的正式域名，并且必须带上切换模拟盘的
    选项 / 请求头（ccxt 按 options["sandboxMode"] 加头；OKX 的头在 ccxt 对象的 headers 里）；
  - Hyperliquid 还要求 sandboxMode（签名里的链标识随它切换）；
  - 一律不允许 WebSocket（各家模拟盘的 WebSocket 地址不同，ccxt 里有的还指向旧地址，统一走 REST）。
任何一项不满足：bot_start 报错，入场检查拒绝。只依赖标准库。
"""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlparse

# hosts：允许的接口主机；options / headers：ccxt 对象上必须有的取值（键不区分大小写的请求头）。
RULES = {
    # 已核验（2026-12-03）：Binance 文档 USDⓈ-M 测试环境 REST = demo-fapi.binance.com；ccxt 4.5.95 的 demo 地址另用 demo-dapi、
    # demo-api 与旧测试网 binancefuture.com 的几个主机（都不是生产环境）。
    "binance": {"hosts": frozenset({
        "demo-fapi.binance.com", "demo-dapi.binance.com", "demo-api.binance.com", "demo-fstream.binance.com",
        "demo-stream.binance.com", "demo-ws-api.binance.com",
        "testnet.binancefuture.com", "fstream.binancefuture.com", "dstream.binancefuture.com"})},
    # Hyperliquid 文档：测试网 API = api.hyperliquid-testnet.xyz
    "hyperliquid": {"hosts": frozenset({"api.hyperliquid-testnet.xyz"}), "options": {"sandboxMode": True}},
    # OKX：同域名，请求头 x-simulated-trading: 1（用户提供的文档要点；ccxt set_sandbox_mode 的做法相同）
    "okx": {"hosts": frozenset({"www.okx.com", "my.okx.com", "app.okx.com", "aws.okx.com"}),
            "options": {"sandboxMode": True}, "headers": {"x-simulated-trading": "1"}},
}
TESTNET_HOSTS = {k: v["hosts"] for k, v in RULES.items()}     # 兼容 v2.16
SUPPORTED = tuple(RULES)
_PREFIX = "s03-testnet-v1/"


def valid_target(target) -> bool:
    return (isinstance(target, dict) and set(target) == {"exchange", "bot_name"}
            and target["exchange"] in SUPPORTED and isinstance(target["bot_name"], str)
            and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", target["bot_name"])))


def testnet_version(target: dict, agent: dict, paused: bool) -> str:
    """供受信任的 show_config 返回。摘要仅用于核对重载，不是签名。"""
    digest = hashlib.sha256(json.dumps(agent, sort_keys=True).encode()).hexdigest()
    return f"{_PREFIX}{target['exchange']}/{target['bot_name']}/{'paused' if paused else 'manual'}/{digest}"


def environment(show: dict) -> str:
    """只接受 Freqtrade 的 show_config。无框架标记的 live 路径一律按真钱处理。"""
    mode, dry = show.get("runmode"), show.get("dry_run")
    version = show.get("strategy_version")
    marked = isinstance(version, str) and version.startswith(_PREFIX)
    if mode in ("backtest", "hyperopt"):
        return "BACKTEST"
    if mode == "dry_run" and dry is True and not marked:
        return "DRY_RUN"
    if mode != "live" or dry is not False:
        return "UNKNOWN"
    if not marked:
        return "LIVE"
    target = {k: show.get(k) for k in ("exchange", "bot_name")}
    if valid_target(target):
        prefix = f"{_PREFIX}{target['exchange']}/{target['bot_name']}/"
        if version.startswith(prefix) and re.fullmatch(r"(paused|manual)/[0-9a-f]{64}", version[len(prefix):]):
            return "TESTNET"
    return "UNKNOWN"


def agent_testnet_ok(cfg: dict, mode: str, exchange) -> bool:
    """官方模拟盘权限必须同时核对最终配置、同步与异步对象。缺一个也不能授权。"""
    ex = cfg.get("exchange") or {}
    name = ex.get("name")
    apis = [getattr(exchange, attr, None) for attr in ("_api", "_api_async")]
    if (mode != "live" or cfg.get("dry_run") is not False or cfg.get("fw_testnet_only") is not True
            or cfg.get("fw_sim_only", False) is not False or ex.get("enable_ws") is not False
            or not valid_target({"exchange": name, "bot_name": cfg.get("bot_name")})
            or any(getattr(api, "id", None) != name for api in apis)
            or apis[0] is apis[1] or getattr(exchange, "_exchange_ws", True) is not None):
        return False
    return not venue_problems(name, apis, False)


def api_hosts(urls_api, hostname: str | None = None, include_ws: bool = False) -> set:
    """ccxt urls["api"]（字符串或嵌套字典）里 REST 地址的主机名；{hostname} 占位符按 ccxt 对象的 hostname 替换。
    ws:// / wss:// 地址默认不算：守卫要求 WebSocket 关闭（freqtrade 不会建 WebSocket 连接），而 ccxt.pro 对象里留着正式环境的
    WebSocket 地址（例如 OKX），检查它们没有意义。"""
    out, stack = set(), [urls_api]
    while stack:
        v = stack.pop()
        if isinstance(v, dict):
            stack.extend(v.values())
        elif isinstance(v, (list, tuple)):
            stack.extend(v)
        elif isinstance(v, str) and "://" in v:
            if not include_ws and v.lower().startswith(("ws://", "wss://")):
                continue
            if hostname:
                v = v.replace("{hostname}", hostname)
            parsed = urlparse(v)
            if parsed.scheme not in (("https", "wss", "ws") if include_ws else ("https",)) or parsed.username is not None:
                out.add("<无效接口>")
            else:
                out.add((parsed.hostname or "").lower())
        else:
            out.add("<无效接口>")
    return out


def venue_problems(exchange_name: str, apis: list, ws_enabled: bool) -> list[str]:
    """apis：freqtrade 的 ccxt 对象（_api、_api_async）。返回问题列表；空列表 = 只连官方模拟盘 / 测试网。"""
    name = str(exchange_name or "").lower()
    if name not in RULES:
        return [f"交易所 {exchange_name} 没有受支持的官方模拟盘（支持：{', '.join(SUPPORTED)}）"]
    rule = RULES[name]
    probs = []
    if ws_enabled:
        probs.append("WebSocket 已启用：官方模拟盘配置必须设 exchange.enable_ws = false")
    if not apis:
        probs.append("拿不到 freqtrade 的交易所对象，无法核对接口地址")
    for api in apis:
        urls = getattr(api, "urls", None) or {}
        hosts = api_hosts(urls.get("api"), getattr(api, "hostname", None))
        bad = sorted(h for h in hosts if h not in rule["hosts"])
        if bad:
            probs.append(f"接口地址不是模拟盘：{bad}")
        if not hosts:
            probs.append("接口地址为空")
        opts = getattr(api, "options", None) or {}
        for k, v in (rule.get("options") or {}).items():
            if opts.get(k) is not v:
                probs.append(f"ccxt options.{k} 不是 {v}（{name} 靠它切到模拟盘）")
        hdrs = getattr(api, "headers", None) or {}
        for k, v in (rule.get("headers") or {}).items():
            if [val for key, val in hdrs.items() if str(key).lower() == k.lower()] != [v]:
                probs.append(f"缺少请求头 {k}: {v}（{name} 靠它切到模拟盘）")
    return sorted(set(probs))
