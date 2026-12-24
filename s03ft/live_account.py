"""v2.88（第三阶段模块 A）：临场单的账户身份绑定。AgentLive 开新仓前，确认自己连的是你指定的那个模拟盘账户，
并且不是 AgentPlan 等其他 bot 的账户。持仓核对只能在账户里已有别人的仓位时发现混用，两边都空仓时查不出来。

两个文件都由你写、root 拥有、组和其他用户不可写（目录 /etc/s03/agent-live）：
- `account.key`：随机密钥（≥ 32 字符），其他用户不可读，给 s03trader 组读。UID 是纯数字，单纯的哈希可以被穷举，所以用 HMAC。
- `account.json`：{"exchange": "okx", "account": <指纹>, "forbidden": [<AgentPlan 账户的指纹>, ...]}，字段全部必填，forbidden 至少一个。

缺文件、无效、读不到 UID 或不一致时只拒绝开新仓；止损、减仓、平仓、撤单、对账照常。
目前只支持 OKX，其他交易所一律拒绝开新仓。UID 只在内存里用来算指纹，不写日志、不落盘。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path

from s03ft import live

SUPPORTED = ("okx",)
FIELDS = {"exchange", "account", "forbidden"}
KEY_MIN = 32                                                     # 密钥最短字符数（示例值）
_FP = re.compile(r"[0-9a-f]{64}")


def _key() -> bytes:
    p = Path(live.LIVE_DIR) / "account.key"
    text = live._protected_text(p, live.OWNER_UID).strip()
    if p.stat().st_mode & 0o007:
        raise ValueError("account.key 不能让其他用户读写")
    if len(text) < KEY_MIN:
        raise ValueError(f"account.key 至少 {KEY_MIN} 个字符")
    return text.encode()


def fingerprint(exchange: str, uid: str) -> str:
    if exchange not in SUPPORTED:
        raise ValueError(f"账户绑定目前只支持 {'、'.join(SUPPORTED)}")
    if not isinstance(uid, str) or not re.fullmatch(r"[0-9]{1,32}", uid):
        raise ValueError("UID 应为纯数字")
    return hmac.new(_key(), f"{exchange}:{uid}".encode(), hashlib.sha256).hexdigest()


def binding(exchange: str) -> dict:
    """读取并校验绑定设定（离线）。有问题 = ValueError。"""
    if exchange not in SUPPORTED:
        raise ValueError(f"账户绑定目前只支持 {'、'.join(SUPPORTED)}，{exchange} 不开新仓")
    try:
        _key()
        text = live._protected_text(Path(live.LIVE_DIR) / "account.json", live.OWNER_UID)
        d = json.loads(text, object_pairs_hook=live._unique)
    except OSError as e:
        raise ValueError(f"账户绑定文件读不到：{Path(e.filename or '').name} {type(e).__name__}") from None
    if not isinstance(d, dict) or set(d) != FIELDS or d["exchange"] != exchange:
        raise ValueError("account.json 字段或交易所不对")
    bad = d["forbidden"]
    if not isinstance(bad, list) or not bad or not all(isinstance(x, str) and _FP.fullmatch(x) for x in [d["account"], *bad]):
        raise ValueError("account.json 的指纹格式不对，或 forbidden 为空")
    if d["account"] in bad:
        raise ValueError("临场单账户和禁用账户相同：两个 bot 不能共用一个模拟盘账户")
    return d


def problem(exchange: str) -> str | None:
    """离线检查：绑定设定能不能用。给临场代理、启动预检和命令行用。"""
    try:
        binding(exchange)
    except (ValueError, OSError) as e:
        return str(e) if type(e) is ValueError else f"账户绑定不可用：{type(e).__name__}"
    return None


def fetch_uid(api) -> str:
    """从已登录的 ccxt 对象读账户 UID（只读请求，freqtrade 启动时也会读同一个接口）。"""
    accounts = api.fetch_accounts()
    uid = str((accounts[0].get("info") or {}).get("uid") or "") if len(accounts) == 1 else ""
    if not uid:
        raise ValueError("交易所没有返回唯一的账户 UID")
    return uid


def verify(exchange: str, uid: str) -> None:
    d = binding(exchange)
    got = fingerprint(exchange, uid)
    if any(hmac.compare_digest(got, x) for x in d["forbidden"]):
        raise ValueError("当前凭据连的是禁用账户（其他 bot 的账户）")
    if not hmac.compare_digest(got, d["account"]):
        raise ValueError("当前凭据连的不是 account.json 指定的账户")


def add_parser(sub, emit):
    p = sub.add_parser("live-account", help="v2.88 临场单账户绑定：算指纹、离线检查（不联网、不读凭据）")
    p.add_argument("action", choices=["fingerprint", "check"])
    p.add_argument("--exchange", default="okx")

    def command(a):
        try:
            if a.action == "check":
                why = problem(a.exchange)
                return emit({"ok": why is None, "problem": why}, True)
            import getpass

            return emit({"ok": True, "fingerprint": fingerprint(a.exchange, getpass.getpass("账户 UID（不回显）：").strip())}, True)
        except (ValueError, OSError) as e:
            return emit({"ok": False, "error": str(e) if type(e) is ValueError else type(e).__name__}, True)

    p.set_defaults(fn=command)
