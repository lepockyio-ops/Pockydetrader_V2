"""交易所官方模拟盘（v2.16；v2.17 增加 OKX；v2.41 删除 Bitget、Bybit、Gate）：
Binance Demo Trading（USDⓈ-M）、Hyperliquid testnet、OKX Demo Trading。

和 `s03ft sim`（freqtrade 本地模拟撮合，只读公开行情）不同，这里 freqtrade 以 dry_run = false 运行，订单真的发往交易所的
**测试环境**，用虚拟资金，走和实盘一样的下单、止损单、撤单路径。所以需要测试环境的凭据：

  Binance：在 demo.binance.com 开启 Demo Trading 后创建的 API Key / Secret（只对模拟盘有效）；
  Hyperliquid：测试网的钱包地址 + **API 钱包（agent wallet）**的私钥。不要用主钱包私钥；
  OKX：切到 Demo Trading 后单独创建的 Demo API Key、Secret、Passphrase。

凭据只放在本机的 env 文件里（权限 600），不写进配置、不进仓库、不在对话里提供：
  /etc/s03/testnet-<交易所>.env（服务器）或 ~/.config/s03/testnet-<交易所>.env（本机），模板见 deploy/testnet-*.env.example。

  s03ft testnet check --exchange hyperliquid [--online]   # 配置、凭据文件（只报变量名，不显示值）、实际接口地址
  s03ft testnet run   --exchange hyperliquid [--strategy MyStrategy] [--dynamic]
  s03ft testnet pairs --exchange hyperliquid [--max 60]       # v2.26：交易对体检，生成固定白名单（不需要凭据）
  s03ft testnet reconcile --exchange hyperliquid             # v2.26：只读对账（交易所持仓 / 挂单 ↔ freqtrade 数据库）

框架另有运行时守卫（user_data/strategies/fw_venue.py）：配置标了 fw_testnet_only 时，freqtrade 实际使用的接口地址只要有一个
不是测试环境（或 Hyperliquid 没按测试网签名、或启用了 WebSocket），机器人就拒绝启动、拒绝入场。
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

EXCHANGES = ("binance", "hyperliquid", "okx")   # v2.41：删除 Bitget、Bybit、Gate（用户决定 2026-12-11）
_KS = ("FREQTRADE__EXCHANGE__KEY", "FREQTRADE__EXCHANGE__SECRET")
ENV_VARS = {
    "binance": _KS,
    "hyperliquid": ("FREQTRADE__EXCHANGE__WALLET_ADDRESS", "FREQTRADE__EXCHANGE__PRIVATE_KEY"),
    "okx": _KS + ("FREQTRADE__EXCHANGE__PASSWORD",),
}
SECRET_FIELDS = ("key", "secret", "password", "uid", "walletAddress", "wallet_address", "privateKey", "private_key",
                 "apiKey", "api_key")


def config_path(home: Path, exchange: str) -> Path:
    if exchange not in EXCHANGES:
        raise ValueError(f"官方模拟盘只支持 {EXCHANGES}")
    return home / "user_data" / f"config-testnet-{exchange}.json"


def default_env_file(exchange: str) -> Path:
    server = Path(f"/etc/s03/testnet-{exchange}.env")
    return server if server.exists() else Path.home() / ".config" / "s03" / f"testnet-{exchange}.env"


def read_env_file(path: Path, exchange: str) -> tuple[dict, list[str]]:
    """读凭据文件 → (变量, 问题)。只接受这个交易所需要的两个变量（防止用环境变量改掉交易所名、接口地址、dry_run 等），
    文件必须只有所有者可读写（同 ssh 私钥的要求）。返回的问题里只出现变量名，不出现值。"""
    probs = []
    if not path.exists():
        return {}, [f"凭据文件不存在：{path}（模板见 deploy/testnet-{exchange}.env.example）"]
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        probs.append(f"凭据文件权限是 {oct(mode)}，必须只有所有者可读写：chmod 600 {path}")
    out = {}
    for n, line in enumerate(path.read_text("utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        k, sep, v = line.partition("=")
        k, v = k.strip().removeprefix("export ").strip(), v.strip().strip('"').strip("'")
        if not sep:
            probs.append(f"第 {n} 行不是 变量=值")
        elif k not in ENV_VARS[exchange]:
            probs.append(f"第 {n} 行的变量 {k} 不允许（只接受 {', '.join(ENV_VARS[exchange])}）")
        else:
            out[k] = v
    missing = [k for k in ENV_VARS[exchange] if not out.get(k)]
    if missing:
        probs.append(f"缺少或为空：{', '.join(missing)}")
    if exchange == "hyperliquid":
        a = out.get("FREQTRADE__EXCHANGE__WALLET_ADDRESS", "")
        p = out.get("FREQTRADE__EXCHANGE__PRIVATE_KEY", "")
        if a and not (a.startswith("0x") and len(a) == 42):
            probs.append("WALLET_ADDRESS 格式不对（应为 0x 开头的 42 位地址）")
        if p and not (len(p.removeprefix("0x")) == 64):
            probs.append("PRIVATE_KEY 格式不对（应为 64 位十六进制，可带 0x）")
    return out, probs


def offline_api(ex: dict):
    """按配置离线建一个 ccxt 对象（不联网、不带凭据），模拟 freqtrade 的做法：ccxt_config 传给构造函数，
    demo_trading 且交易所支持（freqtrade 的 supports_demo_trading，或配置里用 _ft_has_params 打开）时调用 enable_demo_trading。"""
    import ccxt

    api = getattr(ccxt, ex["name"])(json.loads(json.dumps(ex.get("ccxt_config") or {})))
    if ex.get("demo_trading") and (ex.get("_ft_has_params") or {}).get("supports_demo_trading"):
        api.enable_demo_trading(True)
    return api


def config_checks(add, cf: Path, home: Path, extra=(), expected_exchange=None) -> None:
    """离线检查官方模拟盘配置：dry_run = false + fw_testnet_only、配置里没有任何凭据、WebSocket 关闭、
    按配置建出的 ccxt 对象只指向模拟盘（同一套 fw_venue 规则）。"""
    sys.path.insert(0, str(home / "user_data" / "strategies"))
    import fw_venue as V

    try:
        cfg = json.loads(cf.read_text("utf-8"))
        if extra or "add_config_files" in cfg:
            from freqtrade.configuration.load_config import load_from_files
            if "-" in extra:
                raise ValueError("不能重复核对标准输入")
            cfg = load_from_files([str(cf), *extra])
        if not isinstance(cfg, dict) or not isinstance(cfg.get("exchange"), dict):
            raise ValueError("配置缺少交易所")
    except Exception as e:  # 配置解析异常可能带有敏感内容
        add(f"{cf.name} 及附加配置可读", False, type(e).__name__)
        return
    ex = cfg.get("exchange") or {}
    name = ex.get("name")
    add(f"{cf.name} 是官方模拟盘配置（fw_testnet_only = true）",
        cfg.get("fw_testnet_only") is True and cfg.get("dry_run") is False
        and cfg.get("fw_sim_only", False) is False and name in EXCHANGES
        and (expected_exchange is None or name == expected_exchange),
        f"交易所 {name}，dry_run = {cfg.get('dry_run')}")
    filled = [k for k in SECRET_FIELDS if ex.get(k)]
    add(f"{cf.name} 没有写入任何凭据（凭据只放 env 文件）", not filled, f"已填写：{filled}" if filled else "")
    add(f"{cf.name} 关闭了 WebSocket（enable_ws = false）", ex.get("enable_ws") is False, "")
    if name in EXCHANGES:
        try:
            from freqtrade.misc import deep_merge_dicts
            apis = []
            for key in ("ccxt_sync_config", "ccxt_async_config"):
                base = json.loads(json.dumps(ex.get("ccxt_config") or {}))
                merged = deep_merge_dicts(ex.get(key, {}), base)
                if any(merged.get(field) for field in SECRET_FIELDS):
                    raise ValueError("ccxt 配置不得带凭据")
                apis.append(offline_api({**ex, "ccxt_config": merged}))
            probs = V.venue_problems(name, apis, False)
            hosts = sorted(set().union(*(V.api_hosts(a.urls.get("api"), a.hostname) for a in apis)))
        except Exception as e:
            probs, hosts = [type(e).__name__], []
        add(f"{cf.name} 按配置只连 {name} 的模拟盘", not probs, "；".join(probs) or f"接口主机 {hosts}")
    from s03ft.cli import entry_checks

    entry_checks(add, cf, cfg, home)
    db = str(cfg.get("db_url") or "")
    add(f"{cf.name} 数据库名称含 testnet 标记", "testnet" in db, "")


def online_check(add, cf: Path, extra: list[str]) -> None:
    """用 freqtrade 自己建交易所对象（不带凭据，只为核对），检查实际接口地址与交易对。"""
    from freqtrade.configuration import Configuration
    from freqtrade.enums import RunMode
    from freqtrade.resolvers import ExchangeResolver

    sys.path.insert(0, str(cf.parents[0] / "strategies"))
    import fw_venue as V

    cfg = Configuration.from_files([str(cf), *extra])
    cfg["runmode"] = RunMode.UTIL_EXCHANGE
    cfg["dry_run"] = True                       # 只为不带凭据地建对象；不会运行机器人
    ex = ExchangeResolver.load_exchange(cfg, validate=False, load_leverage_tiers=False)
    probs = V.venue_problems(cfg["exchange"]["name"], [ex._api, ex._api_async], ex._exchange_ws is not None)
    hosts = sorted(V.api_hosts(ex._api.urls["api"]) | V.api_hosts(ex._api_async.urls["api"]))
    add("freqtrade 实际使用的接口都是测试环境", not probs, "；".join(probs) or ", ".join(hosts))
    mk = ex.markets or {}
    miss = [p for p in cfg["exchange"]["pair_whitelist"] if p not in mk]
    add("白名单交易对在测试环境里存在", bool(mk) and not miss, f"不存在：{miss}" if miss else (f"{len(mk)} 个市场" if mk else "读不到市场列表"))


def _extra(a) -> list[str]:
    out = list(a.config or [])
    if os.environ.get("S03_FT_EXTRA_CONFIG"):
        out.append(os.environ["S03_FT_EXTRA_CONFIG"])
    return out


def ft_exchange(cf: Path, extra: list[str], creds: dict | None = None):
    """用 freqtrade 自己建交易所对象（与 online_check 相同）。creds 为空时以 dry_run 建对象（只读公开行情）；
    给了凭据时 dry_run = false，只用来读持仓与挂单。返回 (freqtrade 配置, freqtrade Exchange)。"""
    from freqtrade.configuration import Configuration
    from freqtrade.enums import RunMode
    from freqtrade.resolvers import ExchangeResolver

    old = {k: os.environ.pop(k) for k in list(os.environ) if k.startswith("FREQTRADE__")}
    os.environ.update(creds or {})
    try:
        cfg = Configuration.from_files([str(cf), *extra])
    finally:
        for k in (creds or {}):
            os.environ.pop(k, None)
        os.environ.update(old)
    cfg["runmode"] = RunMode.UTIL_EXCHANGE
    cfg["dry_run"] = not creds
    return cfg, ExchangeResolver.load_exchange(cfg, validate=False, load_leverage_tiers=False)


def cmd_pairs(a, home: Path, emit) -> int:
    from s03ft import testnet_ops as T

    cfg, ex = ft_exchange(config_path(home, a.exchange), _extra(a))
    res = T.build_pairs(ex._api, cfg["stake_currency"], cfg["exchange"].get("pair_blacklist") or [], a.max,
                        a.max_stale_h, log=lambda m: print(m, file=sys.stderr))
    f = T.pairs_file(home, a.exchange)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"exchange": a.exchange, **res}, ensure_ascii=False, indent=1) + "\n", "utf-8")
    T.static_overlay(home, a.exchange, res["pairs"])
    text = (f"{a.exchange} 测试网：可用 {len(res['pairs'])} 个交易对，排除 {len(res['excluded'])} 个 {res['counts']}\n"
            f"已写入 {f}；testnet run 默认使用这份固定白名单（--dynamic 改回配置里的动态列表）")
    return emit({"ok": bool(res["pairs"]), **res}, a.json, text)


def cmd_reconcile(a, home: Path, emit) -> int:
    from s03ft import testnet_ops as T

    cf = config_path(home, a.exchange)
    envf = Path(a.env_file) if a.env_file else default_env_file(a.exchange)
    creds, probs = read_env_file(envf, a.exchange)
    if probs:
        print("凭据文件不可用：" + "；".join(probs), file=sys.stderr)
        return 2
    cfg, ex = ft_exchange(cf, _extra(a), creds)
    db = a.db or str(cfg.get("db_url") or "").replace("sqlite:///", "")
    if not db or not (home / db if not Path(db).is_absolute() else Path(db)).exists():
        print(f"找不到 freqtrade 数据库：{db}（用 --db 指定）", file=sys.stderr)
        return 2
    dbp = home / db if not Path(db).is_absolute() else Path(db)
    positions, orders, notes = T.fetch_exchange(ex._api)
    res = T.reconcile(T.db_state(dbp), positions, orders, bool((cfg.get("order_types") or {}).get("stoploss_on_exchange")))
    res["notes"] = notes
    lines = [f"交易所持仓 {res['positions']}、挂单 {res['open_orders']}；数据库未平交易 {res['db_open_trades']}、未完成订单 {res['db_open_orders']}"]
    lines += [f"✗ [{i['kind']}] {i['pair']}：{i['detail']}" for i in res["issues"]] or ["✓ 两边一致"]
    lines += [f"注：{n}" for n in notes]
    return emit(res, a.json, "\n".join(lines) + "\n（只读：没有撤单、下单或修改数据库）")


def cmd_testnet(a, home: Path, emit) -> int:
    if a.sub == "pairs":
        return cmd_pairs(a, home, emit)
    if a.sub == "reconcile":
        return cmd_reconcile(a, home, emit)
    cf = config_path(home, a.exchange)
    envf = Path(a.env_file) if a.env_file else default_env_file(a.exchange)
    checks = []

    def add(n, ok, d=""):
        checks.append({"check": n, "ok": bool(ok), "detail": d})

    # run 的子进程以 home 为工作目录。预检和实际启动必须读取相同的文件。
    extra = [str(home / c) if c != "-" else c for c in _extra(a)]
    config_checks(add, cf, home, extra, a.exchange)
    _, probs = read_env_file(envf, a.exchange)
    add(f"凭据文件可用（{envf}）", not probs, "；".join(probs) or "变量齐全（不显示值）")
    if a.sub == "check" and a.online and all(c["ok"] for c in checks):
        try:
            online_check(add, cf, extra)
        except Exception as e:                      # noqa: BLE001
            add("在线核对", False, f"{type(e).__name__}: {str(e)[:200]}")
    ok = all(c["ok"] for c in checks)
    if a.sub == "check":
        text = "\n".join(f"{'✓' if c['ok'] else '✗'} {c['check']}  {c['detail']}" for c in checks)
        return emit({"ok": ok, "checks": checks}, a.json, text + f"\n\n{'全部通过' if ok else '有未通过项'}")
    if not ok:
        print("检查未通过，不启动：\n" + "\n".join(f"✗ {c['check']}  {c['detail']}" for c in checks if not c["ok"]), file=sys.stderr)
        return 2
    creds, _ = read_env_file(envf, a.exchange)
    env = {k: v for k, v in os.environ.items() if not k.startswith("FREQTRADE__")}   # 不让外部环境变量改配置
    env.update(creds)
    from s03ft.sim import news_env, news_note

    env = news_env(env)
    print(news_note(env), file=sys.stderr)
    cmd = ["freqtrade", "trade", "-c", str(cf)]
    for c in extra:
        cmd += ["-c", c]
    from s03ft import testnet_ops as T

    pf = T.pairs_file(home, a.exchange)
    if not a.dynamic and pf.exists():                   # v2.26：默认用体检过的固定白名单
        info = json.loads(pf.read_text("utf-8"))
        cmd += ["-c", str(T.static_overlay(home, a.exchange, info["pairs"]))]
        print(f"使用固定白名单 {len(info['pairs'])} 个（{pf.name}，生成于 {info.get('generated_at')}；超过一天建议重新运行 testnet pairs）",
              file=sys.stderr)
    elif not a.dynamic:
        print(f"没有体检过的白名单（{pf}）：使用配置里的动态列表，测试网会混入大量停滞市场；建议先运行 s03ft testnet pairs",
              file=sys.stderr)
    if a.strategy:
        cmd += ["--strategy", a.strategy]
    if a.strategy_path:
        cmd += ["--strategy-path", a.strategy_path]
    print(f"官方模拟盘：{a.exchange} 测试环境，配置 {cf.name}，凭据来自 {envf}（Ctrl+C 停止）", file=sys.stderr)
    return subprocess.run(cmd, cwd=home, env=env).returncode


def add_parser(sub, fn) -> None:
    p = sub.add_parser("testnet", help="交易所官方模拟盘：Binance / OKX Demo Trading、Hyperliquid testnet（虚拟资金、真实下单路径）")
    p.add_argument("sub", choices=["check", "run", "pairs", "reconcile"])
    p.add_argument("--exchange", choices=EXCHANGES, required=True)
    p.add_argument("--env-file", help="凭据文件（默认 /etc/s03/testnet-<交易所>.env，没有则 ~/.config/s03/testnet-<交易所>.env）")
    p.add_argument("--online", action="store_true", help="check 时用 freqtrade 建交易所对象核对实际接口地址与交易对（不带凭据）")
    p.add_argument("--strategy")
    p.add_argument("--strategy-path")
    p.add_argument("-c", "--config", action="append", help="附加配置（例如本机代理证书），可重复")
    p.add_argument("--json", action="store_true")
    p.add_argument("--dynamic", action="store_true", help="run：不用体检过的固定白名单，改用配置里的动态列表")
    p.add_argument("--max", type=int, default=None, help="pairs：最多保留多少个（按 24 小时成交额排序）")
    p.add_argument("--max-stale-h", type=float, default=2.0, help="pairs：最新 1 小时 K 线最多是多少小时前（示例值）")
    p.add_argument("--db", help="reconcile：freqtrade 数据库路径（默认取配置的 db_url）")
    p.set_defaults(fn=fn)
