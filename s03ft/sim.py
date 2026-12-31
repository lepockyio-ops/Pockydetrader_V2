"""模拟盘与回测的交易所端口（v2.15）：Binance、OKX、Hyperliquid，加密货币与美股永续。

只用交易所的公开行情接口，不需要也不读取任何 API 密钥；配置都标了 fw_sim_only（框架在实盘模式下拒绝启动）。

  s03ft sim list                                     # 三个交易所的配置、交易对、检查结果
  s03ft sim pairs --exchange okx                     # v2.18：按全市场 + 流动性过滤算出此刻的交易对，存成固定列表（回测与下载数据用）
  s03ft sim data --exchange okx [--timerange 20260901-] [--timeframes 15m 1d]
  s03ft sim backtest --exchange okx --strategy MyStrategy [--timerange 20261001-20261120] [--strategy-path DIR]
  s03ft sim dryrun --exchange hyperliquid            # 前台运行 freqtrade 模拟盘（Ctrl+C 停止）

Hyperliquid 只提供最近 5000 根 K 线，freqtrade 的 download-data 因此拒绝下载（“Historic data not available”）。
这里改用 freqtrade 自己的逐对下载函数取最近一段并与本地已有数据合并：定期运行（例如每周）历史会越积越长。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

EXCHANGES = ("binance", "okx", "hyperliquid")
SECRET_FIELDS = ("key", "secret", "password", "uid", "walletAddress", "privateKey")
# 新闻守卫文件（s03-news / s03-news-eqn 写出，与 deploy/systemd/s03-freqtrade.service 相同路径）
NEWS_DEFAULTS = {"S03_NEWS_FILE": "/var/lib/s03-news/news_blocks.json",
                 "S03_NEWS_EVENTS_FILE": "/var/lib/s03-news/news_events.json"}


def config_path(home: Path, exchange: str) -> Path:
    if exchange not in EXCHANGES:
        raise ValueError(f"交易所必须是 {EXCHANGES} 之一")
    return home / "user_data" / f"config-sim-{exchange}.json"


def sim_checks(add, cf: Path, home: Path) -> None:
    """模拟配置：是模拟盘、标了 fw_sim_only、没有填任何密钥字段、资产类别有效且交易对在白名单里。"""
    try:
        cfg = json.loads(cf.read_text("utf-8"))
    except (OSError, ValueError) as e:
        add(f"{cf.name} 可读", False, str(e))
        return
    ex = cfg.get("exchange") or {}
    add(f"{cf.name} 是模拟盘（dry_run = true、fw_sim_only = true）", cfg.get("dry_run") is True and cfg.get("fw_sim_only") is True,
        f"dry_run = {cfg.get('dry_run')}，fw_sim_only = {cfg.get('fw_sim_only')}")
    filled = [k for k in SECRET_FIELDS if ex.get(k)]
    add(f"{cf.name} 没有填写任何密钥字段", not filled, f"已填写：{filled}（模拟盘与回测不需要，请删除）" if filled else "")
    sys.path.insert(0, str(home / "user_data" / "strategies"))
    import fw_assets as A
    from framework_base import FW_DEFAULTS

    wl = list(ex.get("pair_whitelist") or [])
    try:
        classes = A.parse_classes(cfg)
        for name, c in classes.items():
            A.merge_params(FW_DEFAULTS, c["params"], name)
        miss = [p for c in classes.values() for p in c["pairs"] if p not in wl]
        err = f"类别交易对不在白名单：{miss}" if miss else ""
    except ValueError as e:
        classes, err = {}, str(e)
    from s03ft.cli import entry_checks

    entry_checks(add, cf, cfg, home)
    add(f"{cf.name} 的资产类别有效", not err,
        err or "；".join(f"{n}: {len(c['pairs'])} 个" for n, c in classes.items()))


def _extra(a) -> list[str]:
    out = []
    for c in (a.config or []):
        out += ["-c", c]
    if os.environ.get("S03_FT_EXTRA_CONFIG"):                 # 本机专属设置（如代理证书），不进仓库
        out += ["-c", os.environ["S03_FT_EXTRA_CONFIG"]]
    return out


def news_env(env: dict, defaults: dict | None = None) -> dict:
    """实时运行（sim dryrun / testnet run）从终端启动，不经过 systemd，拿不到 S03_NEWS_FILE / S03_NEWS_EVENTS_FILE，
    新闻守卫因此从不生效。这里在没设置（或为空）且默认文件存在时补上默认路径；已设置的值不动，文件不存在就不补
    （等于关闭，与 systemd 服务的行为一致）。只影响实时运行：回测只读 S03_NEWS_EVENTS_HISTORY。"""
    out = dict(env)
    for k, path in (NEWS_DEFAULTS if defaults is None else defaults).items():
        if not out.get(k) and Path(path).exists():
            out[k] = path
    return out


def news_note(env: dict) -> str:
    """启动时打印新闻守卫读哪些文件（便于确认守卫是否生效）。"""
    used = [f"{k}={env[k]}" for k in NEWS_DEFAULTS if env.get(k)]
    return ("新闻守卫：" + "，".join(used)) if used else "新闻守卫：未找到新闻文件（s03-news / s03-news-eqn 未运行？），本次运行不看新闻"


def pairs_file(home: Path, exchange: str) -> Path:
    return home / "user_data" / "pairs" / f"sim-{exchange}.json"


def resolve_pairs(home: Path, exchange: str, extra: list[str]) -> list[str]:
    """v2.18：模拟配置用动态交易对列表（全市场 + 流动性过滤）。回测与下载数据需要固定列表：用 freqtrade test-pairlist
    按配置算出**此刻**的列表，存到 user_data/pairs/sim-<交易所>.json。注意幸存者偏差：现在满足条件的交易对，过去不一定满足。"""
    cmd = ["freqtrade", "test-pairlist", "-c", str(config_path(home, exchange)), *extra, "--print-json"]
    r = subprocess.run(cmd, cwd=home, capture_output=True, text=True)
    lines = [x for x in (r.stdout or "").strip().splitlines() if x.startswith("[")]
    if r.returncode != 0 or not lines:
        raise RuntimeError(f"test-pairlist 失败：{(r.stderr or '')[-400:]}")
    pairs = json.loads(lines[-1])
    f = pairs_file(home, exchange)
    f.parent.mkdir(parents=True, exist_ok=True)
    import datetime as _dt

    f.write_text(json.dumps({"exchange": exchange, "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                             "pairs": pairs}, ensure_ascii=False, indent=1) + "\n", "utf-8")
    return pairs


def saved_pairs(home: Path, exchange: str, extra: list[str]) -> list[str]:
    f = pairs_file(home, exchange)
    if f.exists():
        return list(json.loads(f.read_text("utf-8"))["pairs"])
    return resolve_pairs(home, exchange, extra)


def static_overlay(home: Path, exchange: str, pairs: list[str]) -> Path:
    """把动态列表换成固定列表的附加配置（回测不支持动态交易对列表）。"""
    f = home / "user_data" / "pairs" / f"sim-{exchange}.static.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"pairlists": [{"method": "StaticPairList"}], "exchange": {"pair_whitelist": pairs}}), "utf-8")
    return f


def snapshot(cfg_files: list[str], timeframes: list[str], timerange: str, datadir: Path, prepend: bool = False,
             pairs: list[str] | None = None, pause: float = 0) -> list[str]:
    """Hyperliquid：用 freqtrade 的逐对下载取最近一段（每个周期最多约 5000 根）并合并进本地数据。返回取不到的交易对。
    pause（v2.105）：每个交易对之间停几秒，避免接口限频时漏文件。"""
    from freqtrade.configuration import Configuration
    from freqtrade.configuration.timerange import TimeRange
    from freqtrade.data.history.history_utils import refresh_backtest_ohlcv_data
    from freqtrade.enums import RunMode
    from freqtrade.resolvers import ExchangeResolver

    cfg = Configuration.from_files(cfg_files)
    cfg["runmode"] = RunMode.UTIL_EXCHANGE
    cfg["datadir"] = datadir
    ex = ExchangeResolver.load_exchange(cfg, validate=False)
    pairs = list(pairs if pairs is not None else cfg["exchange"]["pair_whitelist"])
    out = []
    for some in ([[p] for p in pairs] if pause else [pairs]):
        out += refresh_backtest_ohlcv_data(ex, pairs=some, timeframes=timeframes, datadir=datadir, trading_mode="futures",
                                           timerange=TimeRange.parse_timerange(timerange) if timerange else None,
                                           data_format="feather", prepend=prepend)
        time.sleep(pause)
    return out


def cmd_sim(a, home: Path, emit) -> int:
    if a.sub == "list":
        rows, ok_all = [], True
        for e in EXCHANGES:
            cf = config_path(home, e)
            checks = []
            sim_checks(lambda n, ok, d="": checks.append({"check": n, "ok": bool(ok), "detail": d}), cf, home)
            cfg = json.loads(cf.read_text("utf-8")) if cf.exists() else {}
            ok_all &= all(c["ok"] for c in checks)
            rows.append({"exchange": e, "config": str(cf.relative_to(home)), "stake": cfg.get("stake_currency"),
                         "pairs": (cfg.get("exchange") or {}).get("pair_whitelist"), "checks": checks})
        text = "\n".join(f"{r['exchange']}: {r['config']}（{r['stake']}）{', '.join(r['pairs'] or []) or '全市场（动态列表，s03ft sim pairs 查看）'}\n" +
                         "\n".join(f"  {'✓' if c['ok'] else '✗'} {c['check']}  {c['detail']}" for c in r["checks"]) for r in rows)
        return emit({"ok": ok_all, "exchanges": rows}, a.json, text)
    cf = config_path(home, a.exchange)
    cfg = json.loads(cf.read_text("utf-8"))
    if cfg.get("dry_run") is not True or cfg.get("fw_sim_only") is not True:
        print(f"{cf.name} 不是模拟配置（dry_run / fw_sim_only），拒绝运行", file=sys.stderr)
        return 2
    base = ["-c", str(cf)] + _extra(a)
    dynamic = not (cfg.get("exchange") or {}).get("pair_whitelist")
    if a.sub == "pairs":
        try:
            pairs = resolve_pairs(home, a.exchange, _extra(a))
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 1
        return emit({"exchange": a.exchange, "count": len(pairs), "pairs": pairs, "file": str(pairs_file(home, a.exchange))}, a.json,
                    f"{a.exchange}：{len(pairs)} 个交易对（此刻按流动性过滤的结果），已存到 {pairs_file(home, a.exchange)}\n" + ", ".join(pairs))
    pairs = saved_pairs(home, a.exchange, _extra(a)) if dynamic and a.sub in ("data", "backtest") else None
    if pairs is not None:
        print(f"用固定交易对列表 {pairs_file(home, a.exchange)}（{len(pairs)} 个；有幸存者偏差：这是现在满足流动性条件的交易对）",
              file=sys.stderr)
    if a.sub == "data":
        tfs = a.timeframes or ["15m", "1d"]
        if a.exchange == "hyperliquid":
            files = [str(cf)] + [x for x in _extra(a) if x != "-c"]
            missing = snapshot(files, tfs, a.timerange, home / "user_data" / "data" / "hyperliquid", a.prepend, pairs)
            print("取不到：" + ", ".join(missing) if missing else "完成（Hyperliquid 每个周期只有最近约 5000 根，定期运行以累积历史）")
            return 1 if missing else 0
        cmd = ["freqtrade", "download-data", *base, "--timeframes", *tfs, "--trading-mode", "futures"]
        if pairs is not None:
            cmd += ["-p", *pairs]
        if a.prepend:
            cmd.append("--prepend")
        if a.timerange:
            cmd += ["--timerange", a.timerange]
        return subprocess.run(cmd, cwd=home).returncode
    if a.sub == "backtest":
        cmd = ["freqtrade", "backtesting", *base, "--strategy", a.strategy, "--cache", "none", "--export", "trades"]
        if pairs is not None:
            cmd += ["-c", str(static_overlay(home, a.exchange, pairs))]
        if a.strategy_path:
            cmd += ["--strategy-path", a.strategy_path]
        if a.timerange:
            cmd += ["--timerange", a.timerange]
        env = {**os.environ}
        return subprocess.run(cmd, cwd=home, env=env).returncode
    if a.sub == "dryrun":
        cmd = ["freqtrade", "trade", *base]
        if a.strategy:
            cmd += ["--strategy", a.strategy]
        if a.strategy_path:
            cmd += ["--strategy-path", a.strategy_path]
        env = news_env(dict(os.environ))
        print(news_note(env), file=sys.stderr)
        return subprocess.run(cmd, cwd=home, env=env).returncode
    return 2


def add_parser(sub, fn) -> None:
    p = sub.add_parser("sim", help="模拟盘与回测的交易所端口：binance / okx / hyperliquid（只用公开行情，不需要密钥）")
    p.add_argument("sub", choices=["list", "pairs", "data", "backtest", "dryrun"])
    p.add_argument("--exchange", choices=EXCHANGES)
    p.add_argument("--timerange")
    p.add_argument("--timeframes", nargs="+")
    p.add_argument("--prepend", action="store_true", help="data：往前补（--timerange 的起点早于本地数据时）")
    p.add_argument("--strategy")
    p.add_argument("--strategy-path")
    p.add_argument("-c", "--config", action="append", help="附加配置（例如本机代理证书），可重复")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=fn)
