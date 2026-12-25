"""v2.42：把告警写进文件队列，交给 Hermes 版的 S03 agent（deploy/bin/s03-hermes-alerts 读取）。

和 openclaw_notify.OpenClawNotifier 接口相同（start / send），二选一：monitor.toml 打开 [agent_spool] 时用它。
约束与 OpenClaw 通知相同：不阻塞交易（只写一个小文件）、消息里只有行情与告警数据、写失败只记日志。
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from alerts_core import Alert
from openclaw_notify import OpenClawConfig, build_message


@dataclass(frozen=True)
class SpoolConfig:
    enabled: bool = False                       # 默认关闭：装好 Hermes 版（install.sh --agent hermes）后再打开
    dir: str = "/var/lib/s03-agent-alerts"
    keep: int = 200                             # 只保留最近 200 个文件（示例值）
    strategy_label: str = "S03 交易框架"
    venue: str = "Binance USDⓈ-M"


class SpoolNotifier:
    def __init__(self, cfg: SpoolConfig, log=print):
        self.cfg = cfg
        self.log = log
        self.enabled = cfg.enabled
        self.dir = Path(cfg.dir)
        self._msg_cfg = OpenClawConfig(strategy_label=cfg.strategy_label, venue=cfg.venue)

    def start(self) -> None:
        if self.enabled:
            self.dir.mkdir(parents=True, exist_ok=True)

    def send(self, a: Alert, extra: dict | None = None) -> bool:
        if not self.enabled:
            return False
        try:
            name = f"{self._seq():013d}-{re.sub(r'[^A-Za-z0-9_.-]', '_', str(a.id))[:60]}.md"
            tmp = self.dir / f".{name}.tmp"
            tmp.write_text(build_message(a, self._msg_cfg, extra), "utf-8")
            os.chmod(tmp, 0o640)
            tmp.replace(self.dir / name)              # 原子改名：读的一方看不到半个文件
            self._prune()
            self.log({"kind": "spool_written", "id": a.id, "file": name})
            return True
        except OSError as e:                           # 写失败不影响交易
            self.log({"kind": "spool_error", "id": a.id, "error": type(e).__name__})
            return False

    def _seq(self) -> int:
        """文件名开头的序号：写入时间（毫秒），并且总比目录里已有的大（v2.101）。读的一方按文件名记住处理到哪里，
        以前用告警时间，同一轮里后写的文件可能排在已处理的前面而被跳过。"""
        old = (re.match(r"\d+", p.name) for p in self.dir.glob("*.md"))
        return max([int(time.time() * 1000), *(int(m[0]) + 1 for m in old if m)])

    def _prune(self) -> None:
        files = sorted(self.dir.glob("*.md"))
        for p in files[:max(0, len(files) - self.cfg.keep)]:
            p.unlink(missing_ok=True)

