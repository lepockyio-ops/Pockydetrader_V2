"""OpenClaw 白名单代理（只监听本机）。OpenClaw 只能通过它做两件事：

  GET  /status   只读摘要：模式、持仓（标的、入场价、止损价、剩余比例）、暂停/熔断状态、最近告警
  POST /pause    暂停新开仓（写 PAUSE_ENTRY 标记）；不撤止损、不平仓

v2.53（agent 代你交易·第一阶段，用户决定 2026-12-18）：另有以下接口，只在方案清单启用时可用（monitor/agent_policy.py）：
  GET  /policy   方案清单、当前方案、上次切换 / 恢复时间、“别动”标记
  POST /maintain、/wake  维持决策与唤醒记录（v2.54）
  POST /preset   {"name", "risk_scale", "reason"}：切换到你写好的方案（风险只能调低，间隔、空仓换策略等规则见 agent_policy）
  POST /resume   {"reason"}：只恢复监控“关键告警自动暂停”，原因消失足够久之后
v2.66–v2.68（第二步·全权运营，档位 2，边界文件 /etc/s03/agent-bounds.json，monitor/agent_bounds.py）：
  GET  /bounds   边界摘要、当前运营配置、最近变更
  POST /tune     {"pairs"?, "risk_scale"?, "params"?, "reason", "evidence", "confidence", "wake_id"}：在边界内选交易对、调风险、换参数
  POST /strategy {"name", ...}：启用边界清单里上线判定通过、代码哈希一致的策略（须空仓）
  POST /allocate {"default", "plan", 可选 "live", ...}：v2.69，在默认策略、交易计划和临场单（v2.96）之间分风险份额（合计 ≤ 1）
  POST /guard    v2.70，自动回退检查（定时器调用；只会收回权限）
仍然没有下单、平仓、改风险上限、总开关的接口。
v2.79 的临场代理（monitor/live_gate.py）是另一个进程：127.0.0.1:8776，只开 POST /live，独立令牌 S03_LIVE_GATE_TOKEN。
认证：Authorization: Bearer <OPENCLAW_GATE_TOKEN>（与 OpenClaw hooks token 不同，各自专用）。
摘要里不含账户地址、余额、API 钱包信息。
"""
from __future__ import annotations

import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GATE_TOKEN_ENV = "OPENCLAW_GATE_TOKEN"


def make_handler(status_fn, pause_fn, token: str, log=print, policy=None, plan_service=None, service_path="/plan"):
    class Handler(BaseHTTPRequestHandler):
        server_version = "s03-gate"

        def _auth(self) -> bool:
            got = self.headers.get("Authorization", "")
            ok = got.startswith("Bearer ") and hmac.compare_digest(got[7:], token)
            if not ok:
                self._send(401, {"error": "unauthorized"})
            return ok

        def _send(self, code: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self._auth():
                return
            if plan_service is not None:
                self._send(404, {"error": "not allowed"})
                return
            if self.path == "/status":
                self._send(200, status_fn())
            elif self.path == "/policy" and policy is not None:
                self._send(200, policy.status())
            elif self.path == "/bounds" and policy is not None:           # v2.66：第二步边界（只读）
                self._send(200, policy.bounds_status())
            else:
                self._send(404, {"error": "not allowed"})

        def _body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 < n <= 4096:
                    return {}
                b = json.loads(self.rfile.read(n) or b"{}")
                return b if isinstance(b, dict) else {}
            except (ValueError, AttributeError):
                return {}

        def do_POST(self):
            if not self._auth():
                return
            if plan_service is not None:
                if self.path != service_path:
                    self._send(404, {"error": "not allowed"})
                    return
                result = plan_service.handle(self._body())
                self._send(200 if result.get("ok") else 409, result)
                return
            if policy is not None and self.path in ("/preset", "/resume", "/maintain", "/wake"):
                b = self._body()
                if not isinstance(b.get("reason"), str) or not b["reason"].strip():
                    self._send(400, {"ok": False, "error": "必须写明理由"})
                    return
                res = policy.decide(self.path[1:], b)
                self._send(200 if res.get("ok") else 409, res)
                return
            if policy is not None and self.path == "/guard":                # v2.70：自动回退检查
                res = policy.guard()
                self._send(200 if res.get("ok") else 409, res)
                return
            if policy is not None and self.path in ("/tune", "/strategy", "/allocate"):   # v2.67–v2.69：第二步运营变更
                res = policy.operate(self.path[1:], self._body())
                self._send(200 if res.get("ok") else 409, res)
                return
            if self.path != "/pause":
                self._send(404, {"error": "not allowed"})
                return
            reason = str(self._body().get("reason", ""))[:300]
            pause_fn(reason or "openclaw")
            log({"kind": "gate_pause", "reason": reason})
            self._send(200, {"paused": True, "note": "只停新开仓；恢复需人工在服务器执行 resume"})

        def do_PUT(self):
            self._send(405, {"error": "method not allowed"})

        do_DELETE = do_PATCH = do_PUT

        def log_message(self, fmt, *args):     # 不把请求头（含 token）写进日志
            return

    return Handler


def serve(status_fn, pause_fn, port: int = 8765, log=print, policy=None, plan_service=None,
          service_path: str = "/plan", token_env: str | None = None) -> None:
    """plan_service：独立服务（v2.61 计划代理 /plan；v2.79 临场代理 /live，令牌 S03_LIVE_GATE_TOKEN），只开一个 POST 路径。"""
    name = token_env or ("S03_PLAN_GATE_TOKEN" if plan_service is not None else GATE_TOKEN_ENV)
    token = os.environ.get(name)
    if not token or len(token) < 24:
        raise RuntimeError(f"请设置足够长的环境变量 {name}（≥ 24 字符）")
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(status_fn, pause_fn, token, log, policy, plan_service, service_path))
    httpd.serve_forever()
