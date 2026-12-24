"""v2.87（第三阶段模块 A）：影子模式上线体检。只读，你在服务器上运行一次，查出关卡 1 开跑前的配置问题。

  s03ft live-doctor --agent-user <agent 账号> [--env /etc/s03/live.env] [--json]

不切换账号、不需要 sudo：按文件的属主、属组和权限位判断 agent 账号能不能读写（有 ACL 的文件给警告，按位判断可能不准）。
不改任何文件，不启用定时器，不调用网络，不读密钥。每项结果：通过 / 不通过 / 警告，附一句怎么修；有一项不通过退出码为 1。
"""
from __future__ import annotations

import datetime as _dt
import grp
import os
import pwd
import stat
from pathlib import Path

from s03ft import live

ENV_FILE = "/etc/s03/live.env"
WAKE_SCRIPT = "/usr/local/lib/s03/s03-hermes-live"
ROLE = "/srv/s03-agent/roles/s03-live-trader.md"
UNIT_DIR = "/etc/systemd/system"
TIMER = "s03-wake-live.timer"
EVENTS_MAX_AGE_D = 3          # 个股事件文件的最大年龄（天），与框架 fw_us_equity 的 events_max_age_days 默认值相同（示例值）
NEWS_MAX_AGE_MIN = 30         # 新闻守卫文件的最大年龄（分钟），与监控的 news_guard_max_age_s 相同（示例值）
PASS, FAIL, WARN = "pass", "fail", "warn"
MARK = {PASS: "✓", FAIL: "✗", WARN: "!"}


def read_env(path) -> dict:
    """KEY=VALUE 文本（systemd EnvironmentFile 的子集）。不展开变量，不执行任何东西。"""
    out = {}
    for line in Path(path).read_text("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


class Account:
    """agent 账号的 uid 和所属组。"""

    def __init__(self, name: str):
        pw = pwd.getpwnam(name)
        self.name, self.uid = name, pw.pw_uid
        self.gids = {pw.pw_gid} | {g.gr_gid for g in grp.getgrall() if name in g.gr_mem}

    def _bit(self, info, r, w, x):
        if self.uid == 0:
            return True
        if info.st_uid == self.uid:
            mask = (stat.S_IRUSR if r else 0) | (stat.S_IWUSR if w else 0) | (stat.S_IXUSR if x else 0)
        elif info.st_gid in self.gids:
            mask = (stat.S_IRGRP if r else 0) | (stat.S_IWGRP if w else 0) | (stat.S_IXGRP if x else 0)
        else:
            mask = (stat.S_IROTH if r else 0) | (stat.S_IWOTH if w else 0) | (stat.S_IXOTH if x else 0)
        return info.st_mode & mask == mask

    def can(self, path, *, read=False, write=False, execute=False, below="/") -> tuple[bool, str]:
        """沿途每一级目录（从 below 往下）要能进入（x），目标本身按要求的权限判断。返回 (能否, 原因)。"""
        p = Path(path)
        top = Path(below).absolute()
        try:
            for parent in reversed(p.absolute().parents):
                if parent != top and top not in parent.parents:
                    continue
                if not self._bit(parent.stat(), False, False, True):
                    return False, f"进不了目录 {parent}"
            info = p.stat()
        except FileNotFoundError:
            return False, "不存在"
        except OSError as e:
            return False, f"无法检查：{type(e).__name__}"
        if not self._bit(info, read, write, execute):
            need = "".join(c for c, f in (("读", read), ("写", write), ("执行", execute)) if f)
            return False, f"{self.name} 没有{need}权限（属主 {info.st_uid}、属组 {info.st_gid}、权限 {stat.filemode(info.st_mode)}）"
        return True, ""


def _has_acl(path) -> bool:
    try:
        return "system.posix_acl_access" in os.listxattr(path)
    except (OSError, AttributeError):
        return False


class Doctor:
    def __init__(self, agent: Account, env_path: str = ENV_FILE, now: _dt.datetime | None = None,
                 root: str = "/", unit_dir: str = UNIT_DIR):
        self.agent, self.env_path, self.now = agent, env_path, now or _dt.datetime.now(_dt.timezone.utc)
        self.root, self.unit_dir = Path(root), Path(unit_dir)
        self.checks: list[dict] = []
        self.env: dict = {}
        self.bounds: dict | None = None

    def add(self, item, status, detail="", fix=""):
        self.checks.append({"item": item, "status": status, "detail": detail, "fix": fix})

    def _can(self, path, **kw):
        return self.agent.can(path, below=self.root, **kw)

    def _path(self, p) -> Path:
        p = Path(p)
        return self.root / p.relative_to("/") if p.is_absolute() else p

    def _readable(self, item, path, fix, *, required=True):
        p = self._path(path)
        ok, why = self._can(p, read=True)
        if ok and _has_acl(p):
            self.add(item, WARN, f"{path} 有 ACL，按权限位判断可能不准", "用 getfacl 确认 agent 账号能读")
        elif ok:
            self.add(item, PASS, str(path))
        else:
            self.add(item, FAIL if required else WARN, f"{path}：{why}", fix)
        return ok

    # -------------------------------------------------------------- 各项
    def level_and_bounds(self):
        live_dir = self.env.get("S03_LIVE_DIR") or live.LIVE_DIR
        d = self._path(live_dir)
        try:
            level = live.read_level(d, live.OWNER_UID)
            b = live.load_bounds(d, live.OWNER_UID)
        except ValueError as e:
            self.add("档位与边界文件", FAIL, str(e)[:200], "sudo chown root:root 两个文件；sudo chmod 0644 两个文件；按示例补齐字段")
            return
        except OSError as e:
            self.add("档位与边界文件", FAIL, f"读不到：{type(e).__name__}", f"确认 {live_dir} 存在且 agent 账号能进入")
            return
        why = live.blocked_reason(b, level, self.now)
        if why:
            self.add("档位与边界文件", FAIL, why, "docs/AGENT_LIVE.md 启用步骤 2：写边界文件、enabled 改 true、档位写 3")
        else:
            self.add("档位与边界文件", PASS, f"档位 3，mode = {b['mode']}，交易所 {b['exchange']}")
        if b is not None:
            self.bounds = b
            for name in ("agent-level", "bounds.json"):
                self._readable(f"agent 账号能读 {name}", Path(live_dir) / name, f"sudo chmod 0644 {live_dir}/{name}")

    def env_file(self):
        p = self._path(self.env_path)
        try:
            self.env = read_env(p)
        except FileNotFoundError:
            self.add("live.env", FAIL, f"{self.env_path} 不存在", "sudo bash deploy/install.sh 会放一份示例，按 docs/AGENT_LIVE.md 步骤 3 填写")
            return
        except (OSError, UnicodeDecodeError) as e:
            self.add("live.env", FAIL, f"读不到：{type(e).__name__}", f"检查 {self.env_path} 的权限")
            return
        self.add("live.env", PASS, str(self.env_path))
        tf = self.env.get("S03_LIVE_TF", "15m 1h 4h 1d").split()
        if "1h" not in tf:
            self.add("行情周期", FAIL, f"S03_LIVE_TF = {' '.join(tf)}，缺 1h", "S03_LIVE_TF 加上 1h（影子结算用）")
        else:
            self.add("行情周期", PASS, " ".join(tf))
        data = self.env.get("S03_LIVE_DATA_DIR", "").strip()
        if not data:
            self.add("行情目录", FAIL, "S03_LIVE_DATA_DIR 没填", "填 freqtrade 期货数据目录，例如 /var/lib/s03-live/data/futures")
        else:
            ok, why = self._can(self._path(data), read=True, execute=True)
            self.add("行情目录", PASS if ok else FAIL, data if ok else f"{data}：{why}",
                     "" if ok else "建目录并让 agent 账号可读写（唤醒脚本会往里下载行情）")

    def market_data(self):
        b, data = self.bounds, self.env.get("S03_LIVE_DATA_DIR", "").strip()
        if not b or not data:
            return
        fmt = self.env.get("S03_LIVE_FORMAT", "feather")
        download = self.env.get("S03_LIVE_DOWNLOAD", "1").strip() != "0"
        missing, stale = [], []
        for pair in sorted({p for ps in b["pair_pool"].values() for p in ps}):
            try:
                bars = live.load_bars(self._path(data), pair, "1h", fmt)
            except (OSError, ValueError, KeyError):
                missing.append(pair)
                continue
            if live.ref_price(bars, self.now, b["max_price_age_min"]) is None:
                stale.append(pair)
        if missing or stale:
            detail = "；".join(x for x in (f"缺 1h K 线：{'、'.join(missing)}" if missing else "",
                                           f"超过 {b['max_price_age_min']:g} 分钟没更新：{'、'.join(stale)}" if stale else "") if x)
            # 开了自动下载时，唤醒脚本会先下载再扫描，所以首次运行前缺数据只算警告
            self.add("行情新鲜", WARN if download else FAIL, detail,
                     "唤醒脚本会先下载；手动跑一次 sudo -u <agent> /usr/local/lib/s03/s03-hermes-live scan 后再体检"
                     if download else "S03_LIVE_DOWNLOAD=0 时要另外保证行情更新")
        else:
            self.add("行情新鲜", PASS, f"合约池全部在 {b['max_price_age_min']:g} 分钟内")

    def side_files(self):
        b = self.bounds
        if not b:
            return
        events = set(b["wake"]["events"])
        us = bool(b["pair_pool"].get("us_equity"))
        need_earn = us and (b["earnings_block_h"] > 0 or "earnings" in events)
        path = self.env.get("S03_EQUITY_EVENTS_FILE", "").strip()
        self._event_file("财报文件", path, need_earn, self._earnings_problem, "S03_EQUITY_EVENTS_FILE",
                         "合约池有美股，且边界用到财报（earnings_block_h > 0 或唤醒事件 earnings）")
        path = self.env.get("S03_NEWS_FILE", "").strip()
        self._event_file("新闻文件", path, "news" in events, self._news_problem, "S03_NEWS_FILE", "唤醒事件里有 news")

    def _event_file(self, item, path, required, problem, key, why):
        if not path:
            if required:
                self.add(item, FAIL, f"没配置，但{why}", f"在 live.env 填 {key}")
            else:
                self.add(item, PASS, "没配置，边界也不需要")
            return
        if not self._readable(f"agent 账号能读{item}", path,
                              "让生成它的服务用 UMask=0022，或把 agent 账号加进文件属组", required=required):
            return
        why = problem(self._path(path))
        if why:
            self.add(item, FAIL if required else WARN, why, "检查生成它的服务和定时器是否在跑")
        else:
            self.add(item, PASS, path)

    def _earnings_problem(self, path):
        live._strategies()
        import fw_assets as A

        info = A.load_equity_events(str(path))
        if info["error"]:
            return info["error"]
        if self.now - info["generated_at"] > _dt.timedelta(days=EVENTS_MAX_AGE_D):
            return f"超过 {EVENTS_MAX_AGE_D} 天没更新（generated_at {info['generated_at'].isoformat()}）"
        return None

    def _news_problem(self, path):
        live._strategies()
        import fw_news as N

        data, _ = N.read_json(str(path))
        state = N.file_state(data, self.now, NEWS_MAX_AGE_MIN)
        return None if state in ("ok", "degraded") else f"新闻文件状态 {state}"

    def ledger(self):
        db = self.env.get("S03_LIVE_DB") or live.LIVE_DB
        d = Path(db).parent
        ok, why = self._can(self._path(d), write=True, execute=True)
        if not ok:
            self.add("影子账本目录", FAIL, f"{d}：{why}", f"sudo install -d -o <agent> -m 0750 {d}")
            return
        self.add("影子账本目录", PASS, str(d))
        if self._path(db).exists():
            ok, why = self._can(self._path(db), read=True, write=True)
            self.add("影子账本", PASS if ok else FAIL, db if ok else f"{db}：{why}",
                     "" if ok else "账本必须归 agent 账号可写；不要删除已有记录")

    def installed(self):
        ok, why = self._can(self._path(WAKE_SCRIPT), read=True, execute=True)
        self.add("唤醒脚本", PASS if ok else FAIL, WAKE_SCRIPT if ok else f"{WAKE_SCRIPT}：{why}",
                 "" if ok else "sudo bash deploy/install.sh")
        self._readable("交易员角色", ROLE, "sudo bash deploy/install.sh")
        units = self._path(self.unit_dir)
        found = [u for u in ("s03-wake-live.service", TIMER) if (units / u).exists()]
        if len(found) < 2:
            self.add("定时器单元", FAIL, f"{self.unit_dir} 缺 s03-wake-live 的单元", "sudo bash deploy/install.sh")
        else:
            self.add("定时器单元", PASS, "已安装")
            on = (units / "timers.target.wants" / TIMER).exists()
            self.add("定时器启用", PASS if on else WARN, "已启用" if on else "没启用（关卡 1 还没开始计时）",
                     "" if on else "体检全部通过后：sudo systemctl enable --now s03-wake-live.timer")

    def run(self) -> dict:
        self.env_file()
        self.level_and_bounds()
        self.market_data()
        self.side_files()
        self.ledger()
        self.installed()
        return {"ok": not any(c["status"] == FAIL for c in self.checks), "agent_user": self.agent.name,
                "checked_at": self.now.isoformat(), "checks": self.checks}


def text(r: dict) -> str:
    lines = [f"影子模式上线体检（agent 账号 {r['agent_user']}）"]
    for c in r["checks"]:
        line = f"{MARK[c['status']]} {c['item']}" + (f"：{c['detail']}" if c["detail"] else "")
        lines.append(line + (f"\n    怎么修：{c['fix']}" if c["fix"] and c["status"] != PASS else ""))
    n = {s: sum(c["status"] == s for c in r["checks"]) for s in (PASS, FAIL, WARN)}
    lines.append(f"\n通过 {n[PASS]}，不通过 {n[FAIL]}，警告 {n[WARN]}。" + ("可以启用影子模式。" if r["ok"] else "先修好不通过的项。"))
    return "\n".join(lines)


def add_parser(sub, emit):
    p = sub.add_parser("live-doctor", help="v2.87 影子模式上线体检（只读，不改任何文件）")
    p.add_argument("--agent-user", required=True, help="跑唤醒脚本的 agent 账号")
    p.add_argument("--env", default=ENV_FILE, help="live.env 路径")
    p.add_argument("--json", action="store_true")

    def command(a):
        try:
            agent = Account(a.agent_user)
        except KeyError:
            return emit({"ok": False, "error": f"没有账号 {a.agent_user}"}, True)
        r = Doctor(agent, a.env).run()
        return emit(r, a.json, text(r))

    p.set_defaults(fn=command)
