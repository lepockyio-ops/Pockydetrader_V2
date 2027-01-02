"""s03ft：S03 freqtrade 流程的统一命令行（OpenClaw agent 通过它执行全部操作）。

  s03ft doctor [--json]                       环境自检（部署后、每日例行都可运行）
  s03ft status [--json]                       服务状态、代理状态、财报日历新鲜度、最新复盘指标
  s03ft daily [--json]                        每日例行：导出复盘数据 → 更新美股财报日历 → 汇总（给 s03-ops）
  s03ft svc start|stop|restart freqtrade|monitor|gate
  s03ft job export|equity-events              运行一次性任务
  s03ft logs freqtrade|monitor|gate           最近 200 行日志
  s03ft gate status | gate pause <原因>       白名单代理：查看状态 / 暂停新开仓
  s03ft research plan|run|verify|aggregate|portfolio|portfolio-verify|verdict|g0 [参数…]   研究矩阵与组合回测（freqtrade）
  s03ft lab factors|stats|matrix|idea|usdata [参数…]  研究前端：筛因子、统计检验、想法登记簿、美股数据（docs/RESEARCH_LAB.md）
  s03ft lab news check|blocks|daily|backfill|replay …  新闻（Odaily，可加 EQN）：自检、当前守卫、每日汇总、历史回填、守卫回放
  s03ft metrics [--json]                      读取程序算好的复盘指标
  s03ft market snapshot|observe|review        本地行情观察、模拟判断与核对
  s03ft plan init|submit|cancel|price|simulate|list|show|recover  离线计划管理，无交易接口
  s03ft reports auth|fetch|list|show|excerpt  机构周报：扫描下载、看原文和摘录
  s03ft attribution                           只读核对独立模拟盘交易归因
  s03ft agent report --since D --until D      v2.65 交易计划周报（只读：执行库、两个交易库、决策记录）
  s03ft forward register|status|snapshot|record|settle|open-holdout|report|replay|verify  v2.64 多组前向验证（离线，无交易接口）
  s03ft test                                  运行测试

没有恢复交易、强制开平仓、修改配置、切换 dry_run 的命令：这些只能由人操作。
环境变量：
  S03FT_HOME        代码目录（默认：本包所在仓库）
  S03FT_INBOX       复盘收件目录（默认 /srv/s03-review/inbox）
  S03_GATE_URL      白名单代理（默认 http://127.0.0.1:8765）
  S03_GATE_TOKEN_FILE  代理 token 文件（默认 /etc/s03/openclaw/gate.token）
  S03FT_DRY_RUN=1   只打印将执行的系统命令，不执行（测试用）
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.environ.get("S03FT_HOME") or Path(__file__).resolve().parents[1])
INBOX = Path(os.environ.get("S03FT_INBOX", "/srv/s03-review/inbox"))
EQUITY_EVENTS = Path(os.environ.get("S03_EQUITY_EVENTS_FILE", "/var/lib/s03-events/equity_events.json"))   # v2.30
GATE_URL = os.environ.get("S03_GATE_URL", "http://127.0.0.1:8765")
GATE_TOKEN_FILE = os.environ.get("S03_GATE_TOKEN_FILE", "/etc/s03/openclaw/gate.token")

UNITS = {"freqtrade": "s03-freqtrade.service", "monitor": "s03-ft-monitor.service", "gate": "s03-ft-gate.service"}
JOBS = {"export": "s03-ft-export.service", "equity-events": "s03-equity-events.service"}
SYSTEMCTL, JOURNALCTL, SUDO = "/usr/bin/systemctl", "/usr/bin/journalctl", "/usr/bin/sudo"
EVENTS_MAX_AGE_H = 72


# ---------------------------------------------------------------------- 基础
def dry() -> bool:
    return os.environ.get("S03FT_DRY_RUN") == "1"


def run(cmd: list[str], timeout: int = 600, check: bool = False) -> dict:
    """执行固定的系统命令。sudo 一律加 -n（不交互，不能输密码）。"""
    if dry():
        return {"cmd": cmd, "rc": 0, "out": "", "dry_run": True}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return {"cmd": cmd, "rc": 127, "out": "", "err": "命令不存在"}
    except subprocess.TimeoutExpired:
        return {"cmd": cmd, "rc": 124, "out": "", "err": "超时"}
    res = {"cmd": cmd, "rc": r.returncode, "out": r.stdout[-6000:], "err": r.stderr[-2000:]}
    if check and r.returncode != 0:
        raise SystemExit(emit({"ok": False, **res}, True) or 1)
    return res


def emit(obj, as_json: bool, text: str | None = None) -> int:
    if as_json or text is None:
        print(json.dumps(obj, ensure_ascii=False, indent=1, default=str))
    else:
        print(text)
    return 0 if (not isinstance(obj, dict) or obj.get("ok", True)) else 1


def unit_state(unit: str) -> str:
    if dry():
        return "unknown(dry-run)"
    if not shutil.which("systemctl") and not Path(SYSTEMCTL).exists():
        return "unknown(no-systemd)"
    r = subprocess.run([SYSTEMCTL, "is-active", unit], capture_output=True, text=True)
    return r.stdout.strip() or "unknown"


def gate_call(action: str, reason: str = "", body: dict | None = None) -> dict:
    """白名单代理：status / policy / bounds（GET），pause / wake / maintain / preset / resume / tune / strategy / allocate / guard（POST）。"""
    url = "http://127.0.0.1:8775" if action == "plan" else GATE_URL
    token_file = "/etc/s03/agent-plan/gate.token" if action == "plan" else GATE_TOKEN_FILE
    if not url.startswith(("http://127.0.0.1", "http://localhost")):
        return {"ok": False, "error": "只允许本机代理地址"}
    if dry():
        return {"ok": True, "dry_run": True, "action": action, **(body or {})}
    try:
        token = Path(token_file).read_text("utf-8").strip()
    except OSError as e:
        return {"ok": False, "error": f"读取代理 token 失败：{type(e).__name__}"}
    if action in ("status", "policy", "bounds"):
        req = urllib.request.Request(url + "/" + action, method="GET")
    else:
        payload = body if action == "plan" else {"reason": reason[:200] or "openclaw", **(body or {})}
        req = urllib.request.Request(url + "/" + action, method="POST",
                                     data=json.dumps(payload, ensure_ascii=False).encode())
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=210 if action in ("preset", "tune", "strategy", "allocate", "guard") else 10) as r:
            return {"ok": True, **json.loads(r.read().decode() or "{}")}
    except urllib.error.HTTPError as e:
        try:                                                     # v2.53：拒绝切换 / 恢复时代理在正文里写了原因
            detail = json.loads(e.read().decode() or "{}")
        except (ValueError, OSError):
            detail = {}
        return {"ok": False, "error": detail.get("error") or f"HTTP {e.code}"}
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "error": f"代理不可用：{type(e).__name__}"}


NEWS_FILE = Path(os.environ.get("S03_NEWS_FILE", "/var/lib/s03-news/news_blocks.json"))


def news_info(path: Path = NEWS_FILE) -> dict:
    """新闻事件守卫的状态：disabled（未启用）/ ok / degraded（一个来源失败，封禁照常）/ stale（过期，交易程序已忽略）/ error。"""
    from fwresearch.news_rules import load_blocks

    blocks, status = load_blocks(str(path))
    try:
        sources = json.loads(path.read_text("utf-8")).get("sources", {})
    except (OSError, ValueError):
        sources = {}
    return {"status": status, "file": str(path), "sources": sources,
            "blocks": [{k: b[k] for k in ("target", "category", "until_utc", "title")} for b in blocks]}


def equity_events_info(path: Path = EQUITY_EVENTS) -> dict:
    """v2.30：美股财报日历（monitor/equity_events.py）。过期时美股合约的财报窗口不再生效（events_required=false 时不拦截开仓）。"""
    if not path.exists():
        return {"ok": False, "path": str(path), "error": "财报日历文件不存在（美股合约的财报窗口不生效）"}
    try:
        d = json.loads(path.read_text("utf-8"))
        gen = datetime.fromisoformat(str(d["generated_at"]).replace("Z", "+00:00"))
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "path": str(path), "error": "财报日历文件无效"}
    age_h = (datetime.now(timezone.utc) - gen).total_seconds() / 3600
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    upcoming = [e for e in d.get("events", []) if e.get("time_utc", "") >= now]
    return {"ok": age_h <= EVENTS_MAX_AGE_H, "age_hours": round(age_h, 1), "events": len(d.get("events", [])),
            "last_attempt_at": d.get("last_attempt_at"), "failed_dates": (d.get("failed_dates") or [])[:10],
            "next_7d_symbols": len({e["symbol"] for e in upcoming
                                    if e["time_utc"] <= time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 7 * 86400))})}


def metrics_info(inbox: Path = INBOX) -> dict:
    p = inbox / "metrics.json"
    if not p.exists():
        return {"ok": False, "error": f"{p} 不存在（先运行 s03ft job export）"}
    try:
        m = json.loads(p.read_text("utf-8"))
    except ValueError:
        return {"ok": False, "error": "metrics.json 无效"}
    return {"ok": "error" not in m, "total": m.get("total"), "by_coin": m.get("by_coin"),
            "by_regime": m.get("by_regime"),                    # v2.38：开仓时行情 × 方向（monitor/review_metrics.py）
            "by_asset": m.get("by_asset"),                      # v2.39：开仓时单币趋势分桶 × 方向
            "by_vol": m.get("by_vol"),                          # v2.46：开仓时行情 × 波动 × 方向
            "by_breadth": m.get("by_breadth"),                  # v2.49：开仓时市场广度 × 方向
            "age_hours": round((time.time() - p.stat().st_mtime) / 3600, 1)}


def alerts_24h(inbox: Path = INBOX) -> dict:
    p = inbox / "alerts.jsonl"
    if not p.exists():
        return {}
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400))
    counts: dict[str, int] = {}
    for line in p.read_text("utf-8").splitlines()[-5000:]:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "alert" and str(r.get("ts", "")) >= since:
            k = f"{r.get('severity')}:{r.get('rule')}"
            counts[k] = counts.get(k, 0) + 1
    return counts


# ---------------------------------------------------------------------- 子命令
def strategy_info(research: bool = False) -> dict:
    """读取配置里的策略名，找到策略文件，判断是否仍是空白模板（is_template = True）。"""
    cfg_paths = [HOME / "user_data" / "config.json"] if research else [Path("/etc/s03/ft-config.json"),
                                                                       HOME / "user_data" / "config.json"]
    name = os.environ.get("FW_STRATEGY")
    for p in cfg_paths:
        if name:
            break
        try:
            name = json.loads(p.read_text("utf-8")).get("strategy")
        except (OSError, ValueError):
            continue
    name = name or "MartinLukPullback"
    found = None
    for d in (HOME / "user_data" / "strategies", HOME / "examples" / "strategies"):
        for f in d.glob("*.py") if d.exists() else []:
            if f"class {name}(" in f.read_text("utf-8", errors="ignore"):
                found = f
                break
        if found:
            break
    is_tpl = bool(found) and "is_template = True" in found.read_text("utf-8", errors="ignore")
    return {"name": name, "file": str(found) if found else None, "is_template": is_tpl}


DIRECTIONS = ("both", "long", "short")


def trade_cfg_checks(add, cf: Path, monitor_toml: Path) -> None:
    """交易方向与交易对（v2.13）：方向取值有效；按交易对的方向只能写白名单里的交易对；监控的交易对与白名单一致。"""
    try:
        cfg = json.loads(cf.read_text("utf-8"))
    except (OSError, ValueError):
        return
    d = cfg.get("fw_trade_direction", "both")
    per = cfg.get("fw_pair_directions") or {}
    wl = list((cfg.get("exchange") or {}).get("pair_whitelist") or [])
    bad = {k: v for k, v in per.items() if v not in DIRECTIONS}
    add(f"{cf.name} 的交易方向有效（both / long / short）", d in DIRECTIONS and not bad,
        f"默认 {d}；按交易对：{per or '无'}" + (f"；无效：{bad}" if bad else ""))
    dynamic = any((p or {}).get("method") != "StaticPairList" for p in (cfg.get("pairlists") or [{"method": "StaticPairList"}]))
    if dynamic:                                            # 全市场 + 流动性过滤：白名单由 freqtrade 运行时计算
        names = [p.get("method") for p in cfg.get("pairlists") or []]
        add(f"{cf.name} 使用动态交易对列表（全市场 + 流动性过滤）", "VolumePairList" in names, " → ".join(map(str, names)))
    else:
        extra = [k for k in per if k not in wl]
        add(f"{cf.name} 按交易对的方向只写了白名单里的交易对", not extra, f"不在白名单：{extra}" if extra else "")
        add(f"{cf.name} 的交易对白名单不为空", bool(wl), ", ".join(wl))
    asset_class_checks(add, cf, cfg, wl)
    entry_checks(add, cf, cfg, HOME)
    try:
        import tomllib

        mp = list(tomllib.loads(monitor_toml.read_text("utf-8")).get("pairs") or [])
    except (OSError, ValueError, ImportError):
        return
    if dynamic:
        add(f"监控的重点交易对已设置（{monitor_toml.name}）", bool(mp),
            f"{len(mp)} 个；行情类告警只覆盖这些交易对，止损缺失、部分成交、机器人状态按 freqtrade 全部持仓检查")
        return
    add(f"监控的交易对与 {cf.name} 白名单一致（{monitor_toml.name}）", sorted(mp) == sorted(wl),
        "" if sorted(mp) == sorted(wl) else f"只在白名单：{sorted(set(wl) - set(mp))}；只在监控：{sorted(set(mp) - set(wl))}")


def entry_checks(add, cf, cfg: dict, home) -> None:
    """入场下单方式（v2.19）：fw_entry 取值、unfilledtimeout 不小于挂单等待时间、post-only 与交易所 / 模式匹配。"""
    sys.path.insert(0, str(home / "user_data" / "strategies"))
    import fw_entry as E

    probs = E.config_problems(cfg)
    mode = ((cfg.get("fw_entry") or {}).get("mode") or "taker")
    add(f"{cf.name} 的入场下单方式设置有效（{mode}）", not probs, "；".join(probs))


def asset_class_checks(add, cf: Path, cfg: dict, wl: list) -> None:
    """资产类别（v2.14）：结构与日历有效、参数只能更严格、类别里的交易对在白名单里、要求个股事件文件时文件存在且有效。"""
    sys.path.insert(0, str(HOME / "user_data" / "strategies"))
    try:
        import fw_assets as A
        from framework_base import FW_DEFAULTS
    except ImportError as e:
        add(f"{cf.name} 的资产类别可以校验", False, f"无法导入 fw_assets / framework_base：{e}")
        return
    try:
        classes = A.parse_classes(cfg)
        for name, c in classes.items():
            A.merge_params(FW_DEFAULTS, c["params"], name)      # 与默认框架参数比；策略自己的 framework_params 在启动时再比一次
        err = ""
    except ValueError as e:
        classes, err = {}, str(e)
    add(f"{cf.name} 的资产类别配置有效（日历、取值、参数只能更严格）", not err,
        err or "；".join(f"{n}: {c['calendar']} {len(c['pairs'])} 个交易对" for n, c in classes.items()) or "未配置")
    for name, c in classes.items():
        if not c["pairs"]:
            continue
        miss = [p for p in c["pairs"] if p not in wl]
        add(f"{cf.name} 资产类别 {name} 的交易对都在白名单里", not miss, f"不在白名单：{miss}" if miss else ", ".join(c["pairs"]))
        if c["events_required"]:
            f = c["events_file"]
            info = A.load_equity_events(f) if f else {"error": "未配置 events_file"}
            add(f"{cf.name} 资产类别 {name} 的个股事件文件可用（events_required）", not info["error"],
                info["error"] or f"{f}：{len(info['events'])} 个事件")


def cmd_doctor(a) -> int:
    checks = []

    def add(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    try:
        import freqtrade  # noqa: F401
        from freqtrade import __version__ as ftv
        add("freqtrade 已安装且为 2026.11", ftv == "2026.11", ftv)
    except ImportError:
        add("freqtrade 已安装且为 2026.11", a.research, "未安装（运维与告警 agent 不需要）")
    info = strategy_info(research=a.research)
    add("策略文件存在", info["file"] is not None, info.get("file") or f"找不到策略 {info['name']}")
    add("已配置自己的策略（不是空白模板）", info["file"] is not None and not info["is_template"],
        "仍是空白模板：不会产生任何入场，见 docs/STRATEGY_TEMPLATE.md" if info["is_template"] else info["name"])
    # 周期只能由策略决定：配置里的 timeframe 会覆盖策略（freqtrade 规定配置优先），v2.5 之前的配置写死了 1m
    cfg_files = [HOME / "user_data" / "config.json"] if a.research else [Path("/etc/s03/ft-config.json")]
    for cf in cfg_files:
        try:
            tf = json.loads(cf.read_text("utf-8")).get("timeframe")
        except (OSError, ValueError):
            continue
        add(f"{cf.name} 没有写 timeframe（周期以策略为准）", tf is None,
            f"配置写了 timeframe = {tf}，会覆盖策略里的周期：删掉这一行" if tf else "")
        trade_cfg_checks(add, cf, Path("/etc/s03/monitor.toml") if not a.research else HOME / "monitor" / "monitor.example.toml")
    if a.research:                                              # 模拟盘与回测的交易所配置（v2.15）
        sys.path.insert(0, str(HOME))
        from s03ft import sim

        for e in sim.EXCHANGES:
            sim.sim_checks(add, sim.config_path(HOME, e), HOME)
        from s03ft import testnet                               # 官方模拟盘配置（v2.16，只查配置，不查凭据）

        for e in testnet.EXCHANGES:
            testnet.config_checks(add, testnet.config_path(HOME, e), HOME)
    for f in ("monitor/run_monitor.py", "research/matrix.py"):
        add(f"{f} 存在", (HOME / f).exists())
    if not a.research:
        cfg = Path("/etc/s03/ft-config.json")
        if cfg.exists():
            try:
                dr = json.loads(cfg.read_text("utf-8")).get("dry_run")
                add("ft-config.json 可读", True, f"dry_run = {dr}")
            except ValueError:
                add("ft-config.json 可读", False, "JSON 无效")
        else:
            add("ft-config.json 可读", False, "/etc/s03/ft-config.json 不存在")
        add("/etc/s03 下的密钥文件对当前用户不可读", not os.access("/etc/s03/ft-trader.env", os.R_OK),
            "可读则说明权限配置错误" if os.access("/etc/s03/ft-trader.env", os.R_OK) else "")
        add("代理 token 可读", os.access(GATE_TOKEN_FILE, os.R_OK), GATE_TOKEN_FILE)
        for k, u in {**UNITS, **{"heartbeat-timer": "s03-heartbeat.timer"}}.items():
            st = unit_state(u)
            add(f"{u} 运行中", st == "active" or st.startswith("unknown"), st)
    ok = all(c["ok"] for c in checks)
    text = "\n".join(f"{'✓' if c['ok'] else '✗'} {c['check']}  {c['detail']}" for c in checks)
    return emit({"ok": ok, "checks": checks}, a.json, text + f"\n\n{'全部通过' if ok else '有未通过项'}")


def cmd_status(a) -> int:
    obj = {"ok": True, "strategy": strategy_info(), "services": {k: unit_state(u) for k, u in UNITS.items()},
           "gate": gate_call("status"), "equity_events": equity_events_info(),
           "news_guard": news_info(), "metrics": metrics_info(), "alerts_24h": alerts_24h()}
    obj["ok"] = all(v == "active" for v in obj["services"].values() if not v.startswith("unknown"))
    return emit(obj, True)


def cmd_svc(a) -> int:
    r = run([SUDO, "-n", SYSTEMCTL, a.action, UNITS[a.name]], timeout=120)
    time.sleep(0 if dry() else 3)
    return emit({"ok": r["rc"] == 0, "unit": UNITS[a.name], "action": a.action, "state": unit_state(UNITS[a.name]),
                 "result": r}, True)


def cmd_job(a) -> int:
    r = run([SUDO, "-n", SYSTEMCTL, "start", JOBS[a.name]], timeout=900)
    return emit({"ok": r["rc"] == 0, "unit": JOBS[a.name], "result": r}, True)


def cmd_logs(a) -> int:
    r = run([SUDO, "-n", JOURNALCTL, "-u", UNITS[a.name], "-n", "200", "--no-pager"], timeout=60)
    return emit({"ok": r["rc"] == 0, "unit": UNITS[a.name], "log": r.get("out", "")}, a.json, r.get("out", "") or r.get("err", ""))


def cmd_gate(a) -> int:
    reason = " ".join(a.reason or [])
    if a.action == "plan":
        if (a.wake_id or a.evidence or a.confidence is not None or a.risk != 1.0
                or a.pairs or a.risk_scale is not None or a.param or a.default_share is not None or a.plan_share is not None):
            return emit({"ok": False, "error": "计划指令只接受操作和编号"}, True)
        parts = a.reason or []
        if len(parts) == 3 and parts[0] == "submit":
            body = {"op": "submit", "wake_id": parts[1], "snapshot_id": parts[2]}
        elif len(parts) == 2 and parts[0] in ("show", "cancel"):
            body = {"op": parts[0], "plan_id": parts[1]}
        elif parts in (["list"], ["theses"]):
            body = {"op": parts[0]}
        elif len(parts) == 4 and parts[0] == "tighten":
            try:
                stop = float(parts[2])
            except ValueError:
                return emit({"ok": False, "error": "止损价须为数字"}, True)
            body = {"op": "tighten", "plan_id": parts[1], "stop": stop, "wake_id": parts[3]}
        elif len(parts) == 3 and parts[0] == "exit":
            body = {"op": "exit", "plan_id": parts[1], "wake_id": parts[2]}
        else:
            return emit({"ok": False, "error": "gate plan submit WAKE SNAPSHOT / show|cancel ID / list / theses / "
                                               "tighten ID STOP WAKE / exit ID WAKE"}, True)
        return emit(gate_call("plan", body=body), True)
    if a.action == "pause":
        if not reason:
            return emit({"ok": False, "error": "必须写明暂停原因"}, True)
        return emit(gate_call("pause", reason), True)
    if a.action == "guard":                                        # v2.70：自动回退检查（定时器调用，只收回权限）
        return emit(gate_call("guard", "guard"), True)
    meta = {"wake_id": a.wake_id, "evidence": a.evidence, "confidence": a.confidence}
    if a.action == "allocate":                                     # v2.69：各方风险份额（v2.96 加临场单）
        if a.default_share is None or a.plan_share is None or a.pairs or a.risk_scale is not None or a.param:
            return emit({"ok": False, "error": "用法：s03ft gate allocate --default-share X --plan-share Y [--live-share Z] --wake-id W --evidence E --confidence C <理由>"}, True)
        if not reason.strip():
            return emit({"ok": False, "error": "必须写明理由"}, True)
        return emit(gate_call("allocate", reason, {**meta, "default": a.default_share, "plan": a.plan_share,
                                                     **({} if a.live_share is None else {"live": a.live_share})}), True)
    if a.action in ("tune", "strategy"):                           # v2.67 / v2.68：第二步运营变更（档位 2，边界文件内）
        words = list(a.reason or [])
        body = dict(meta)
        if a.action == "strategy":
            if (len(words) < 2 or a.pairs or a.risk_scale is not None or a.param
                    or a.default_share is not None or a.plan_share is not None or a.live_share is not None):
                return emit({"ok": False, "error": "用法：s03ft gate strategy --wake-id W --evidence E --confidence C <策略名> <理由>"}, True)
            body["name"] = words.pop(0)
        else:
            if a.default_share is not None or a.plan_share is not None or a.live_share is not None:
                return emit({"ok": False, "error": "份额用 s03ft gate allocate"}, True)
            if a.pairs:
                body["pairs"] = [x.strip() for x in a.pairs.split(",") if x.strip()]
            if a.risk_scale is not None:
                body["risk_scale"] = a.risk_scale
            if a.param:
                try:
                    body["params"] = {k: int(v) for k, v in (x.split("=", 1) for x in a.param)}
                except ValueError:
                    return emit({"ok": False, "error": "--param 的格式是 键=取值编号，例如 fw_trade_direction=1"}, True)
            if not {"pairs", "risk_scale", "params"} & set(body):
                return emit({"ok": False, "error": "tune 至少要有 --pairs、--risk-scale 或 --param 之一"}, True)
        if not words:
            return emit({"ok": False, "error": "必须写明理由"}, True)
        return emit(gate_call(a.action, " ".join(words), body), True)
    if a.action in ("wake", "maintain"):
        if not reason.strip():
            return emit({"ok": False, "error": "必须写明理由"}, True)
        return emit(gate_call(a.action, reason, meta), True)
    if a.action == "preset":                                     # v2.53：切换到方案清单里的方案（第一个词是方案名）
        if not a.reason or len(a.reason) < 2:
            return emit({"ok": False, "error": "用法：s03ft gate preset <方案名> [--risk 0.25–1] <理由>"}, True)
        return emit(gate_call("preset", " ".join(a.reason[1:]), {**meta, "name": a.reason[0], "risk_scale": a.risk}), True)
    if a.action == "resume":                                     # v2.53：只恢复关键告警自动暂停
        if not reason:
            return emit({"ok": False, "error": "必须写明恢复理由"}, True)
        return emit(gate_call("resume", reason, meta), True)
    return emit(gate_call(a.action), True)


def cmd_daily(a) -> int:
    steps = {"services_before": {k: unit_state(u) for k, u in UNITS.items()}}
    steps["export_job"] = run([SUDO, "-n", SYSTEMCTL, "start", JOBS["export"]], timeout=900)["rc"]
    steps["equity_events_job"] = run([SUDO, "-n", SYSTEMCTL, "start", JOBS["equity-events"]], timeout=900)["rc"]
    summary = {"ok": True, "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "strategy": strategy_info(), "steps": steps, "gate": gate_call("status"),
               "equity_events": equity_events_info(),
               "metrics": metrics_info(), "alerts_24h": alerts_24h()}
    problems = [k for k, v in steps["services_before"].items() if v not in ("active",) and not v.startswith("unknown")]
    if steps["export_job"] != 0:
        problems.append("s03-ft-export 失败")
    if summary["strategy"]["is_template"]:
        problems.append("仍在使用空白策略模板：不会产生任何入场（见 docs/STRATEGY_TEMPLATE.md）")
    if steps["equity_events_job"] != 0 or not summary["equity_events"].get("ok"):
        problems.append("美股财报日历更新失败或过期（美股合约的财报窗口可能不生效）")
    summary["problems"] = problems
    summary["ok"] = not problems
    summary["evidence"] = "以上均为程序读取的已核验数据；agent 汇报时不得补充未列出的数字"
    return emit(summary, True)


def cmd_equity_events(a) -> int:
    """v2.30：生成 / 回填美股财报日历。"""
    sys.path.insert(0, str(HOME / "monitor"))
    from equity_events import main as eq_main

    if a.sub == "pit":                                   # v2.31：快照 → 按当时可见的历史（回测用）
        return eq_main(["--build-pit", a.snapshots, "--out", a.out])
    args = ["--out", a.out] + (["--since", a.since] if a.since else []) + (["--days", str(a.days)] if a.days else [])
    return eq_main(args)


def cmd_research(a) -> int:
    script = HOME / "research" / "matrix.py"
    r = subprocess.run([sys.executable, str(script), a.sub, *a.args], cwd=os.getcwd())
    return r.returncode


def _ft_data_dir() -> str:
    """config 里的交易所名 → freqtrade 的期货数据目录。"""
    cfg = Path(os.environ.get("S03_FT_CONFIG", "user_data/config.json"))
    try:
        name = json.loads(cfg.read_text("utf-8"))["exchange"]["name"]
    except (OSError, ValueError, KeyError):
        name = "binance"
    return f"user_data/data/{name}/futures"


def _us_equity_bases() -> list[str]:
    """配置 fw_asset_classes 里非加密类别（如 us_equity）的交易对基础币，例如 TSLA/USDT:USDT → TSLA。"""
    cfg = Path(os.environ.get("S03_FT_CONFIG", "user_data/config.json"))
    try:
        classes = json.loads(cfg.read_text("utf-8")).get("fw_asset_classes") or {}
    except (OSError, ValueError):
        classes = {}
    out = set()
    for name, c in classes.items():
        if isinstance(c, dict) and name != "crypto":
            out.update(str(p).split("/")[0].upper() for p in c.get("pairs") or [] if "*" not in str(p))
    # v2.76：auto_tradfi 时配置里没有列出美股永续，再加上 usdata perps 登记表里的（交易所实际的美股永续）
    for reg in sorted(Path(os.environ.get("S03_US_ROOT", "research/data/us")).glob("perps/*.csv")):
        try:
            with reg.open(encoding="utf-8") as fh:
                out.update(str(r["pair"]).split("/")[0].upper() for r in csv.DictReader(fh) if r.get("pair"))
        except (OSError, KeyError, ValueError):
            continue
    return sorted(out)


def cmd_lab(a) -> int:
    """研究前端（fwresearch）。agent 经这里调用：不允许以人的身份批准想法（--by human / --approver）。"""
    args = [a.sub, *a.args]
    us = next((u for u in ("us-perps-long", "us-perps", "ndx100") if u in args), None)
    if a.sub == "factors" and "--source" not in args:
        if us:                                                 # v2.76：美股池默认读 usdata 下载的数据
            exch = args[args.index("--exchange") + 1] if "--exchange" in args[:-1] else "okx"
            tf = args[args.index("--tf") + 1] if "--tf" in args[:-1] else "1d"
            d = f"research/data/us/perps/{exch}/{tf}" if us == "us-perps" else "research/data/us/stocks"
            args += ["--source", "csv", "--data-dir", d]
        else:
            args += ["--source", "freqtrade", "--data-dir", _ft_data_dir()]
    if a.sub == "factors" and "--coins" not in args and "--exclude" not in args and not us:
        ex = _us_equity_bases()                                # v2.73：加密池不混入配置里的美股永续
        if ex:
            args += ["--exclude", ",".join(ex)]
    from fwresearch.__main__ import build_parser as fw_parser, main as fw_main

    ns = fw_parser().parse_args(args)                          # v2.102：看解析结果，--by=human 这类写法也拦得住
    if getattr(ns, "by", None) == "human" or getattr(ns, "approver", None) is not None:
        print(json.dumps({"error": "批准想法只能由人在终端用 python -m fwresearch idea move … --by human 执行"},
                         ensure_ascii=False))
        return 2
    return fw_main(args)


def cmd_metrics(a) -> int:
    m = metrics_info()
    md = INBOX / "metrics.md"
    return emit(m, a.json, md.read_text("utf-8") if md.exists() else m.get("error"))


def cmd_sim(a) -> int:
    """模拟盘与回测的交易所端口（v2.15，s03ft/sim.py）。"""
    sys.path.insert(0, str(HOME))
    from s03ft import sim

    if a.sub != "list" and not a.exchange:
        print("需要 --exchange（binance / okx / hyperliquid）", file=sys.stderr)
        return 2
    if a.sub == "backtest" and not a.strategy:
        print("需要 --strategy", file=sys.stderr)
        return 2
    return sim.cmd_sim(a, HOME, emit)


def cmd_pairs(a) -> int:
    """固定交易对列表（动态列表配置用于回测、下载数据、研究）。"""
    from s03ft import pairs as P

    cfg = Path(a.config_file)
    extra = list(a.config or []) + ([os.environ["S03_FT_EXTRA_CONFIG"]] if os.environ.get("S03_FT_EXTRA_CONFIG") else [])
    if a.sub == "freeze":
        pl = P.freeze(HOME, cfg, extra, current=bool(getattr(a, "current", False)))
        lst, static = P.files(HOME, cfg)
        return emit({"ok": bool(pl), "pairs": pl, "file": str(lst), "overlay": str(static)}, a.json,
                    f"{cfg.name}：此刻 {len(pl)} 个交易对 → {lst}\n回测 / 下载数据时附加：-c {static}")
    lst, _ = P.files(HOME, cfg)
    data = json.loads(lst.read_text("utf-8")) if lst.exists() else {}
    return emit(data or {"ok": False, "error": f"没有 {lst}"}, a.json, json.dumps(data, ensure_ascii=False, indent=1) if data else f"没有 {lst}")


def cmd_testnet(a) -> int:
    """交易所官方模拟盘（v2.16，s03ft/testnet.py）。"""
    sys.path.insert(0, str(HOME))
    from s03ft import testnet

    return testnet.cmd_testnet(a, HOME, emit)


def cmd_test(a) -> int:
    return subprocess.run([sys.executable, "-m", "pytest", "-q", str(HOME / "tests")], cwd=str(HOME)).returncode


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="s03ft", description="S03 freqtrade 流程命令行（给 OpenClaw agent 使用）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("doctor")
    p.add_argument("--json", action="store_true")
    p.add_argument("--research", action="store_true", help="研究沙箱内自检（不检查服务与 /etc/s03）")
    p.set_defaults(fn=cmd_doctor)
    sub.add_parser("status").set_defaults(fn=cmd_status, json=True)
    sub.add_parser("daily").set_defaults(fn=cmd_daily, json=True)
    p = sub.add_parser("svc")
    p.add_argument("action", choices=["start", "stop", "restart"])
    p.add_argument("name", choices=sorted(UNITS))
    p.set_defaults(fn=cmd_svc)
    p = sub.add_parser("job")
    p.add_argument("name", choices=sorted(JOBS))
    p.set_defaults(fn=cmd_job)
    p = sub.add_parser("logs")
    p.add_argument("name", choices=sorted(UNITS))
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_logs)
    p = sub.add_parser("gate", help="白名单代理：status / pause / policy / wake / maintain / preset / resume / plan / bounds / tune / strategy / allocate / guard")
    p.add_argument("action", choices=["status", "pause", "policy", "preset", "resume", "maintain", "wake", "plan",
                                      "bounds", "tune", "strategy", "allocate", "guard"])
    p.add_argument("--wake-id", default="", help="交易员唤醒编号")
    p.add_argument("--evidence", default="", help="决策所用数据（不要包含账号或密钥）")
    p.add_argument("--confidence", type=float, help="自评置信度，0 到 1")
    p.add_argument("--risk", type=float, default=1.0, help="preset：风险系数（只能调低，默认 1）")
    p.add_argument("--pairs", default="", help="tune（v2.67）：交易对，逗号分隔，须在边界候选池内")
    p.add_argument("--risk-scale", type=float, help="tune（v2.67）：风险系数，须在边界区间内")
    p.add_argument("--param", action="append", default=[], help="tune（v2.67）：键=取值编号（编号见 s03ft gate bounds），可重复")
    p.add_argument("--default-share", type=float, help="allocate（v2.69）：默认策略的风险份额")
    p.add_argument("--plan-share", type=float, help="allocate（v2.69）：交易计划的风险份额（各方合计 ≤ 1）")
    p.add_argument("--live-share", type=float, help="allocate（v2.96）：临场单的风险份额，边界的 allocation 写了 live 时必填")
    p.add_argument("reason", nargs="*")
    p.set_defaults(fn=cmd_gate)
    p = sub.add_parser("equity-events", help="v2.30：美股财报日历（Nasdaq 公开日历，无需 Key）")
    p.add_argument("sub", choices=["build", "pit"], help="build = 抓取 / 回填；pit = 用每日快照合成按当时可见的历史")
    p.add_argument("--out", default=os.environ.get("S03_EQUITY_EVENTS_FILE", "user_data/equity_events.json"))
    p.add_argument("--snapshots", default="/var/lib/s03-events/equity_snapshots", help="pit：快照目录")
    p.add_argument("--since", default="", help="回填起点（UTC 日期），回测用")
    p.add_argument("--days", type=int, default=0, help="向后抓多少天（默认 21）")
    p.set_defaults(fn=cmd_equity_events)
    p = sub.add_parser("research")
    p.add_argument("sub", choices=["plan", "run", "verify", "aggregate", "portfolio", "portfolio-verify", "verdict", "fingerprint", "g0",
                                          "prevalidate", "entry-signal"])
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_research)
    p = sub.add_parser("lab")
    p.add_argument("sub", choices=["factors", "stats", "matrix", "idea", "news", "universe", "usdata"])
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(fn=cmd_lab)
    p = sub.add_parser("metrics")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_metrics)
    sub.add_parser("test").set_defaults(fn=cmd_test)
    sys.path.insert(0, str(HOME))
    from s03ft import sim

    sim.add_parser(sub, cmd_sim)
    from s03ft import testnet

    testnet.add_parser(sub, cmd_testnet)
    from s03ft import agent_report, attribution, forward, live, live_eval, market, plans, reports

    market.add_parser(sub, emit)
    plans.add_parser(sub, emit)
    reports.add_parser(sub, emit)
    attribution.add_parser(sub, emit)
    forward.add_parser(sub, emit)
    agent_report.add_parser(sub, emit)
    live.add_parser(sub, emit)                                   # v2.77–v2.78：第三阶段准备（不下单）
    from s03ft import live_order

    live_order.add_parser(sub, emit)                             # v2.79：临场单（模块 A，限官方模拟盘）
    from s03ft import live_doctor; live_doctor.add_parser(sub, emit)   # noqa: E702  v2.87：影子模式上线体检（模块 A，只读）
    from s03ft import thesis; thesis.add_parser(sub, emit)   # noqa: E702  v2.99：交易理由跟踪（只出报告）
    from s03ft import live_confirm; live_confirm.add_parser(sub, emit)   # noqa: E702  v2.98：逐单确认（yes / no 只能由 root 运行）
    from s03ft import live_account; live_account.add_parser(sub, emit)   # noqa: E702  v2.88：账户绑定（模块 A，不联网）
    from s03ft import live_risk; live_risk.add_parser(sub, emit)   # noqa: E702  v2.81：模块 B 熔断与冷却（只读查询）
    from s03ft import follow; follow.add_parser(sub, emit)   # noqa: E702  v2.105：0x9e8b 首仓跟随的回测（只读公开数据）
    from s03ft import ai; ai.add_parser(sub, emit)   # noqa: E702  v2.106：AI 因子交易员（只用于本地模拟盘）
    from s03ft import track; track.add_parser(sub, emit)   # noqa: E702  v2.109：策略研究员（每周复查主力因子，只出报告）
    live_eval.add_parser(sub, emit)
    p = sub.add_parser("pairs", help="固定交易对列表：动态列表（全市场 + 流动性过滤）配置用于回测、下载数据、研究")
    p.add_argument("sub", choices=["freeze", "show"])
    p.add_argument("--config-file", default=os.environ.get("S03_FT_CONFIG", "user_data/config.json"))
    p.add_argument("-c", "--config", action="append", help="附加配置，可重复")
    p.add_argument("--current", action="store_true", help="按此刻的成交额和上市天数冻结（v2.51 前的行为；默认放宽后由回测按当时的条件过滤）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_pairs)
    return ap


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    if not hasattr(a, "json"):
        a.json = False
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
