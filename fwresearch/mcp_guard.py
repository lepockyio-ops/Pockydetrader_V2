"""Vibe-Trading MCP 的白名单代理（stdio）。v2.2–v2.40 用过，v2.91 恢复（用户决定 2026-12-24），名单按 v0.1.21 重新核对。

研究 agent ──stdio──▶ mcp_guard ──stdio──▶ vibe-trading-mcp

- tools/list 的返回只保留白名单里的工具；
- tools/call 调用白名单外的工具时，代理直接返回错误，请求不会到达 Vibe-Trading；
- 除握手、心跳、通知、列工具、调工具外的请求（resources、prompts 等）一律拒绝；
- 子进程只拿到白名单环境变量（不含任何交易所密钥）；每次拒绝写一行审计日志到 stderr 与 --audit 文件。

- 子进程另设 VIBE_TRADING_DENY_TOOL_PREFIXES，让它内部的多智能体讨论（run_desk）也用不了交易和模拟盘工具，并且不能打开 shell 工具。

Vibe-Trading 自身没有“只读模式”开关（v0.1.21 暴露 76 个工具，其中有 trading_* 连接器工具与 paper_trade），
所以由这一层强制。白名单只含：找想法（研究目标、技能、网页 / 文档阅读、行情与宏观数据、多智能体讨论）、
筛因子（factor_analysis、alpha_zoo、alpha_bench）以及它自己的研究回测与运行结果读取。

  python -m fwresearch mcp-guard [--allow-file f] [--audit f] -- /opt/s03/vt-venv/bin/vibe-trading-mcp

MCP stdio 传输：每行一个 JSON-RPC 消息（UTF-8，行内不含换行）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

DEFAULT_ALLOW = frozenset({
    # 找想法
    "list_skills", "load_skill", "start_research_goal", "get_research_goal", "add_goal_evidence",
    "update_research_goal_status", "read_url", "read_document", "web_search", "list_desk_presets", "run_desk",
    "desk_runs", "get_market_data", "get_macro_series", "search_symbol", "pattern_recognition",
    # 筛因子
    "factor_analysis", "alpha_zoo", "alpha_bench",
    # 它自己的研究回测与结果读取（只作粗筛，上线证据仍以本框架回测为准）
    "backtest", "read_run_artifact", "list_runs", "get_run_result", "project",
})
# 永远拒绝（即使误加进白名单）：任何交易、连接器、写文件、付费执行类工具
DENY_PREFIX = ("trading_", "paper_", "qveris_execute", "write_file", "edit_file", "project_write", "adapt_strategy",
               "refresh_strategy", "retry_run", "reap_stale", "bash", "background_run", "cancel_background")
# 交给 Vibe-Trading 自己的拒绝名单：run_desk 在它的进程内部调用工具，不经过本代理，所以要在它那边也拦一次
UPSTREAM_DENY = "trading_,paper_,project_write,bash,background_run,cancel_background"
METHODS = ("initialize", "ping", "tools/list", "tools/call")
ENV_KEEP_PREFIX = ("PATH", "HOME", "LANG", "LC_", "TZ", "VIBE_TRADING_", "LANGCHAIN_", "OPENROUTER_", "DEEPSEEK_",
                   "OPENAI_", "ANTHROPIC_", "GROQ_", "OLLAMA_", "GEMINI_", "DASHSCOPE_", "MOONSHOT_", "ZHIPU_",
                   "FRED_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
ENV_DROP_SUBSTR = ("FREQTRADE", "BINANCE", "OKX", "HYPERLIQUID", "HL_", "WALLET", "PRIVATE_KEY", "EXCHANGE",
                   "TRADING_PROFILE", "BROKER", "ENABLE_SHELL_TOOLS")


def allowed(name: str, allow: frozenset[str]) -> bool:
    return name in allow and not name.startswith(DENY_PREFIX)


def child_env(src: dict[str, str], extra_keep: tuple[str, ...] = ()) -> dict[str, str]:
    """子进程环境：只保留白名单前缀，去掉交易所 / 钱包类变量；extra_keep 是 --pass-env 显式放行的变量名。"""
    out = {k: src[k] for k in extra_keep if k in src and not any(s in k.upper() for s in ENV_DROP_SUBSTR)}
    for k, v in src.items():
        if not k.startswith(ENV_KEEP_PREFIX):
            continue
        if any(s in k.upper() for s in ENV_DROP_SUBSTR):
            continue
        out[k] = v
    out["VIBE_TRADING_DENY_TOOL_PREFIXES"] = UPSTREAM_DENY          # 放在最后：环境文件里写了也以这里为准
    return out


def load_allow(path: str | None) -> frozenset[str]:
    if not path:
        return DEFAULT_ALLOW
    names = [x.strip() for x in Path(path).read_text("utf-8").splitlines() if x.strip() and not x.startswith("#")]
    return frozenset(n for n in names if not n.startswith(DENY_PREFIX))


class Guard:
    def __init__(self, cmd: list[str], allow: frozenset[str], audit: str | None = None,
                 stdin=None, stdout=None, env: dict | None = None, pass_env: tuple[str, ...] = ()):
        self.allow, self.audit = allow, audit
        self.inp = stdin or sys.stdin.buffer
        self.out = stdout or sys.stdout.buffer
        self.lock = threading.Lock()
        self.list_ids: set = set()
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     env=child_env(env if env is not None else dict(os.environ), pass_env))

    def _write(self, obj: dict) -> None:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with self.lock:
            self.out.write(data)
            self.out.flush()

    def _log(self, msg: dict) -> None:
        line = json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **msg}, ensure_ascii=False)
        print(line, file=sys.stderr, flush=True)
        if self.audit:
            with open(self.audit, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    # 客户端 → 子进程
    def pump_in(self) -> None:
        for raw in iter(self.inp.readline, b""):
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict):                             # 不支持批量消息：整条丢弃，不转发
                self._log({"event": "dropped", "reason": "not an object"})
                continue
            m = msg.get("method")
            if m is not None and m not in METHODS and not str(m).startswith("notifications/"):
                self._log({"event": "blocked", "method": str(m)[:80]})
                if "id" in msg:
                    self._write({"jsonrpc": "2.0", "id": msg["id"],
                                 "error": {"code": -32601, "message": "s03 mcp-guard：不支持这个请求"}})
                continue
            if m == "tools/call":
                params = msg.get("params")
                name = params.get("name") if isinstance(params, dict) else None
                name = name if isinstance(name, str) else ""
                if not allowed(name, self.allow):
                    self._log({"event": "blocked", "tool": name})
                    if "id" in msg:
                        self._write({"jsonrpc": "2.0", "id": msg["id"],
                                     "error": {"code": -32601, "message": f"s03 mcp-guard：工具 {name} 不在研究白名单内"}})
                    continue
                self._log({"event": "call", "tool": name})
            elif m == "tools/list" and "id" in msg:
                self.list_ids.add(msg["id"])
            self.proc.stdin.write(json.dumps(msg).encode("utf-8") + b"\n")
            self.proc.stdin.flush()
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    # 子进程 → 客户端
    def pump_out(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("id") in self.list_ids and isinstance(msg.get("result"), dict):
                self.list_ids.discard(msg["id"])
                tools = msg["result"].get("tools") or []
                kept = [t for t in tools if allowed(t.get("name", ""), self.allow)]
                msg["result"]["tools"] = kept
                self._log({"event": "list", "offered": len(tools), "kept": len(kept)})
            self._write(msg)

    def run(self) -> int:
        t = threading.Thread(target=self.pump_out, daemon=True)
        t.start()
        self.pump_in()
        rc = self.proc.wait()
        t.join(timeout=5)
        return rc


def main(argv: list[str]) -> int:
    if "--" not in argv:
        print("用法：python -m fwresearch mcp-guard [--allow-file f] [--audit f] [--pass-env NAME …] -- <MCP 服务器命令>", file=sys.stderr)
        return 2
    i = argv.index("--")
    opts, cmd = argv[:i], argv[i + 1:]
    allow_file = opts[opts.index("--allow-file") + 1] if "--allow-file" in opts else None
    audit = opts[opts.index("--audit") + 1] if "--audit" in opts else None
    pass_env = tuple(opts[i + 1] for i, o in enumerate(opts) if o == "--pass-env" and i + 1 < len(opts))
    return Guard(cmd, load_allow(allow_file), audit, pass_env=pass_env).run()
