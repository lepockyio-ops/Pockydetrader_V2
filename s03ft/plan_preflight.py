"""独立 bot 启动前离线校验。不访问账户、不打印配置。"""
import json
import os
from pathlib import Path

from s03ft import plan_execution as book, testnet


def check(home):
    cf = book.ADMIN / "ft-config.json"
    cfg = json.loads(book._protected(cf), object_pairs_hook=book.market._unique)
    target = json.loads(book._protected(book.ADMIN / "policy.json"), object_pairs_hook=book.market._unique)
    name = target["exchange"]
    api = cfg.get("api_server") or {}
    if (name not in testnet.EXCHANGES or cfg.get("strategy") != "AgentPlan" or cfg.get("bot_name") != book.BOT
            or cfg.get("initial_state") != "paused" or cfg.get("force_entry_enable", False) is not False
            or cfg.get("db_url") != "sqlite:///" + str(book.ROOT / "tradesv3.agent-testnet.sqlite")
            or cfg.get("timeframe", "15m") != "15m" or "add_config_files" in cfg or "strategy_path" in cfg
            or api.get("enabled") is not True or api.get("listen_ip_address") != "127.0.0.1"
            or api.get("listen_port") != 8081 or not (book.ROOT / "execution.sqlite").is_file()):
        raise ValueError("独立 bot 配置或执行库未就绪")
    allowed = set(testnet.ENV_VARS[name]) | {"FREQTRADE__API_SERVER__USERNAME", "FREQTRADE__API_SERVER__PASSWORD",
                                            "FREQTRADE__API_SERVER__JWT_SECRET_KEY", "FREQTRADE__API_SERVER__WS_TOKEN"}
    if any(k.upper().startswith("FREQTRADE__") and k not in allowed for k in os.environ):
        raise ValueError("禁止使用环境变量改写交易配置")
    checks = []
    testnet.config_checks(lambda label, ok, detail="": checks.append(ok), cf, home, expected_exchange=name)
    if not checks or not all(checks):
        raise ValueError("官方模拟盘离线检查失败")


if __name__ == "__main__":
    try:
        check(Path(__file__).resolve().parents[1])
    except Exception as exc:
        raise SystemExit(f"AgentPlan 预检拒绝启动：{type(exc).__name__}") from None
