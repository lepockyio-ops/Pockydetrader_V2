"""v2.79：临场单独立 bot（s03-freqtrade-live）启动前离线校验。不访问账户、不打印配置。
v2.88：风控模块或账户绑定有问题只告警、不拦启动——拦了会让已有持仓没人管理；AgentLive 自己会拒绝开新仓。"""
import json
import os
import sys
from pathlib import Path

from s03ft import live, live_account, live_order as book, testnet


def check(home):
    cf = Path(live.LIVE_DIR) / "ft-config.json"
    cfg = json.loads(live._protected_text(cf, live.OWNER_UID), object_pairs_hook=book.market._unique)
    b = live.load_bounds(live.LIVE_DIR, live.OWNER_UID)
    if b is None or b["mode"] != "testnet":
        raise ValueError("边界文件缺失或 mode 不是 testnet")
    name = b["exchange"]
    api = cfg.get("api_server") or {}
    if (name not in testnet.EXCHANGES or cfg.get("strategy") != book.STRATEGY or cfg.get("bot_name") != book.BOT
            or cfg.get("initial_state") != "paused" or cfg.get("force_entry_enable", False) is not False
            or cfg.get("db_url") != "sqlite:///" + str(book.ROOT / "tradesv3.agent-live-testnet.sqlite")
            or cfg.get("timeframe", "1m") != "1m" or "add_config_files" in cfg or "strategy_path" in cfg
            or api.get("enabled") is not True or api.get("listen_ip_address") != "127.0.0.1"
            or api.get("listen_port") != 8082 or not (book.ROOT / "execution.sqlite").is_file()):
        raise ValueError("临场单 bot 配置或执行库未就绪")
    allowed = set(testnet.ENV_VARS[name]) | {"FREQTRADE__API_SERVER__USERNAME", "FREQTRADE__API_SERVER__PASSWORD",
                                            "FREQTRADE__API_SERVER__JWT_SECRET_KEY", "FREQTRADE__API_SERVER__WS_TOKEN"}
    if any(k.upper().startswith("FREQTRADE__") and k not in allowed for k in os.environ):
        raise ValueError("禁止使用环境变量改写交易配置")
    checks = []
    testnet.config_checks(lambda label, ok, detail="": checks.append(ok), cf, home, expected_exchange=name)
    if not checks or not all(checks):
        raise ValueError("官方模拟盘离线检查失败")
    return entry_warnings(name)


def entry_warnings(exchange) -> list[str]:
    out = []
    try:
        from s03ft import live_risk  # noqa: F401
    except Exception as exc:                             # noqa: BLE001
        out.append(f"风控模块不可用（{type(exc).__name__}）")
    why = live_account.problem(exchange)
    return out + ([why] if why else [])


if __name__ == "__main__":
    try:
        for why in check(Path(__file__).resolve().parents[1]):
            print(f"AgentLive 会启动但不开新仓：{why}", file=sys.stderr)
    except Exception as exc:
        raise SystemExit(f"AgentLive 预检拒绝启动：{type(exc).__name__}") from None
