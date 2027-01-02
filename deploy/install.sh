#!/usr/bin/env bash
# S-03 freqtrade 一键部署（以 root 在你的 Linux 服务器上运行；可重复运行，不会覆盖已有的密钥与配置）。
#
#   sudo bash deploy/install.sh [--agent openclaw|hermes] [--agent-user <用户>] [--with-news] [--with-vibe-trading]
#                               [--without 模块,模块] [--no-modules] [--prefix /tmp/fakeroot]
#
# 做的事：建用户与目录 → 安装 freqtrade 2026.11 与 s03ft → 生成配置与随机 token（只在文件不存在时）
#        → 安装 systemd、sudoers、小工具 → 放置 agent 的规则、角色模板与技能（默认 Hermes） → enable 定时器 → 自检
#        → 打开九个模块（v2.107 到 v2.109，用户决定 2027-01-02：交易计划、研究、临场交易员、运营者、0x9e8b、AI 因子、理由核对员、自检、策略研究员默认开启，见 docs/MODULES.md）
# 不做的事：不填交易所 API Key、不启动默认 bot（s03-freqtrade）、不改 dry_run、不修改你的 Hermes / OpenClaw 主配置。
# --without follow,ai：这些模块不开，以后重装也不开；--no-modules：这次完全不碰模块。只有 Hermes 版有这九个模块。
# --with-news：启用新闻采集（Odaily 每 5 分钟；存档 + 按币种的事件守卫，只收紧）和 EQN 事件触发扫描。都不需要密钥。
# --with-vibe-trading（v2.91 恢复，用户决定 2026-12-24）：另建 /opt/s03/vt-venv 安装 Vibe-Trading，给 s03-research 找想法用；经 mcp-guard 白名单代理，
#   没有交易类工具。只安装不启用：agent 配置里的 enabled 由你改。--with-blockbeats 已在 v2.41 删除。
# --agent hermes（默认，v2.43 起）：Hermes Agent，主 agent 只调度，4 个角色各由一个子 agent 完成；--agent openclaw：OpenClaw 的 4 个独立 agent。
#   唤醒改为 s03-hermes-wake（systemd drop-in），告警走文件队列 /var/lib/s03-agent-alerts；不修改你的 Hermes 主配置，
#   配置片段放在 /etc/s03/hermes-templates/。--openclaw-user 是 --agent-user 的旧写法，仍可用。
# v2.44（用户决定 2026-12-12）：Hermes 版直接用你已经装好的 Hermes agent，不新建账号、不新建 profile。
#   --agent-user 默认是执行 sudo 的那个账号（$SUDO_USER，也就是平时运行 Hermes 的账号）；OpenClaw 版仍默认 openclaw。
#   这个账号如果能 sudo 任意命令，只打印警告、照常安装（用户决定 2026-12-12）：agent 会绕过 sudoers、读得到 /etc/s03 的密钥。
# --prefix 只用于测试：把所有文件装到一个假根目录，跳过建用户、chown、systemctl、visudo。
set -euo pipefail

OC_USER=""
AGENT="hermes"                                 # v2.43（用户决定 2026-12-12）：默认改为 Hermes；OpenClaw 用 --agent openclaw
PREFIX=""
WITH_NEWS=0
WITH_VT=0
WITHOUT=""
MODULES=1
VT_VERSION="0.1.21"                            # 固定版本；升级前先跑 s03ft lab vt-check 核对工具名单
while [[ $# -gt 0 ]]; do
  case "$1" in
    --openclaw-user|--agent-user) OC_USER="$2"; shift 2 ;;
    --agent) AGENT="$2"; shift 2 ;;
    --prefix) PREFIX="${2%/}"; shift 2 ;;
    --with-news) WITH_NEWS=1; shift ;;
    --with-vibe-trading) WITH_VT=1; shift ;;
    --without) WITHOUT="$WITHOUT,$2"; shift 2 ;;
    --no-modules) MODULES=0; shift ;;
    --with-blockbeats) echo "$1 已在 v2.41 删除（BlockBeats 不再接入）"; exit 2 ;;
    *) echo "未知参数：$1"; exit 2 ;;
  esac
done

case "$AGENT" in openclaw|hermes) ;; *) echo "--agent 只能是 openclaw 或 hermes"; exit 2 ;; esac
if [[ -z "$OC_USER" ]]; then
  if [[ $AGENT == hermes ]]; then
    OC_USER="${SUDO_USER:-}"                    # v2.44：默认就是平时运行 Hermes 的账号
    [[ -n "$PREFIX" && -z "$OC_USER" ]] && OC_USER="$(id -un)"
  else
    OC_USER="openclaw"
  fi
fi
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
R="$PREFIX"                                   # 目标根目录（正式部署为空）
say() { printf '\n== %s\n' "$*"; }
fake() { [[ -n "$PREFIX" ]]; }

if ! fake && [[ $EUID -ne 0 ]]; then echo "请用 root 运行（sudo bash deploy/install.sh）"; exit 1; fi
if [[ $AGENT == hermes ]] && { [[ -z "$OC_USER" ]] || [[ "$OC_USER" == root ]]; }; then
  echo "Hermes 版直接用你已经装好 Hermes 的那个账号运行：请用那个账号执行 sudo bash deploy/install.sh，"
  echo "或加 --agent-user <那个账号>。不要为此新建账号，也不要用 root 运行 Hermes。"
  exit 1
fi
if ! fake && ! id "$OC_USER" >/dev/null 2>&1; then
  if [[ $AGENT == hermes ]]; then
    echo "找不到账号 $OC_USER。--agent-user 要写你已经装好 Hermes 的那个账号；不要为此新建账号。"
  else
    echo "找不到 agent 用户 $OC_USER：请先按 OpenClaw 官方方式安装，或用 --agent-user 指定"
  fi
  exit 1
fi
OC_HOME="$R/home/$OC_USER"
OC_GROUP="$OC_USER"
fake || OC_HOME="$(getent passwd "$OC_USER" | cut -d: -f6)"
fake || OC_GROUP="$(id -gn "$OC_USER")"
HERMES_BIN="hermes"
if [[ $AGENT == hermes ]] && ! fake; then
  # 找这个账号已经装好的 Hermes（官方安装器放在 ~/.local/bin/hermes）
  HERMES_BIN="$(runuser -u "$OC_USER" -- bash -lc 'command -v hermes' 2>/dev/null || true)"
  [[ -z "$HERMES_BIN" && -x "$OC_HOME/.local/bin/hermes" ]] && HERMES_BIN="$OC_HOME/.local/bin/hermes"
  if [[ -z "$HERMES_BIN" ]]; then
    echo "账号 $OC_USER 还没有装 Hermes（PATH 和 ~/.local/bin 里都没有 hermes）。先用这个账号装好、能正常对话，再运行本脚本。"
    echo "（已经用 OpenClaw 部署的服务器，重跑时加 --agent openclaw）"
    exit 1
  fi
  [[ -d "$OC_HOME/.hermes" ]] || echo "提醒：没看到 $OC_HOME/.hermes；如果你用 HERMES_HOME 放在别处，可以忽略"
  # 权限检查：这个账号原本的 sudo 权限会原样带给 agent
  SUDO_L="$(sudo -l -U "$OC_USER" 2>/dev/null || true)"
  if grep -Eq 'NOPASSWD: *ALL *$' <<<"$SUDO_L"; then
    echo "注意：账号 $OC_USER 能免密 sudo 任意命令。由它运行的 agent 等于有 root：能读 /etc/s03 的 API Key、改 dry_run，"
    echo "      框架的 sudoers 限制对它不起作用。建议去掉这个账号的免密 sudo，或用 --agent-user 换一个没有 sudo 的账号。照常继续安装。"
  elif grep -Eq '\(ALL( *: *ALL)?\) *ALL *$' <<<"$SUDO_L"; then
    echo "提醒：账号 $OC_USER 输入密码后可以 sudo 任意命令。agent 无人值守时拿不到密码，但不要把密码写进 Hermes 的任何文件。"
  fi
  if id -nG "$OC_USER" | tr ' ' '\n' | grep -qx s03trader; then
    echo "注意：账号 $OC_USER 在 s03trader 组里，能读交易数据目录；建议移出：gpasswd -d $OC_USER s03trader"
  fi
fi

rand() { python3 -c 'import secrets;print(secrets.token_urlsafe(36))'; }
own() { fake || chown "$@"; }

say "1/8 系统用户 s03trader"
if ! fake; then id s03trader >/dev/null 2>&1 || useradd --system --home /var/lib/s03-ft --shell /usr/sbin/nologin s03trader; fi
# v2.59：机构周报的下载账号。只有它能读 Google 令牌；agent 账号只能读它保存的报告文字
if ! fake; then id s03reports >/dev/null 2>&1 || useradd --system --home /var/lib/s03-reports --shell /usr/sbin/nologin s03reports; fi

say "2/8 代码与 Python 环境（/opt/s03）"
install -d -m 0755 "$R/opt/s03"
rm -rf "$R/opt/s03/ft-s03.new" && mkdir -p "$R/opt/s03/ft-s03.new"
( cd "$SRC" && tar --exclude='./user_data/data' --exclude='./user_data/backtest_results' --exclude='./user_data/logs' \
    --exclude='./monitor/var' --exclude='./research/results' --exclude='*/__pycache__' --exclude='./.git' \
    --exclude='*.egg-info' -cf - . ) | tar -xf - -C "$R/opt/s03/ft-s03.new"
rm -rf "$R/opt/s03/ft-s03" && mv "$R/opt/s03/ft-s03.new" "$R/opt/s03/ft-s03"
if ! fake; then
  # freqtrade 2026.11 需要 Python ≥ 3.12（不再支持 3.11）。可用 S03_PYTHON=python3.12 指定解释器。
  PY="${S03_PYTHON:-python3}"
  "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' \
    || { echo "需要 Python ≥ 3.12（当前 $("$PY" -V 2>&1)）：安装 python3.12 后用 S03_PYTHON=python3.12 重跑" >&2; exit 1; }
  if [[ -x /opt/s03/venv/bin/python ]] && ! /opt/s03/venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)'; then
    echo "/opt/s03/venv 是 Python < 3.12 建的：先备份后删除这个目录，再重跑 install.sh" >&2; exit 1
  fi
  [[ -x /opt/s03/venv/bin/python ]] || "$PY" -m venv /opt/s03/venv
  /opt/s03/venv/bin/pip install -q --upgrade pip
  /opt/s03/venv/bin/pip install -q -e "/opt/s03/ft-s03[trade,reports]"
  ln -sf /opt/s03/venv/bin/s03ft /usr/local/bin/s03ft
  if [[ $WITH_VT == 1 ]]; then                   # v2.91：独立虚拟环境，不和框架装在一起（约 1 GB）
    [[ -x /opt/s03/vt-venv/bin/python ]] || "$PY" -m venv /opt/s03/vt-venv
    /opt/s03/vt-venv/bin/pip install -q --upgrade pip
    /opt/s03/vt-venv/bin/pip install -q "vibe-trading-ai==$VT_VERSION"
  fi
  chown -R root:root /opt/s03 && chmod -R go-w /opt/s03
fi

say "3/8 配置与密钥（/etc/s03；已存在的文件一律不覆盖）"
E="$R/etc/s03"; install -d -m 0755 "$E"
newfile() { [[ ! -e "$1" ]]; }
if newfile "$E/ft-config.json"; then install -m 0644 "$SRC/user_data/config.json" "$E/ft-config.json"; fi
if newfile "$E/ft-api.json"; then
  python3 - "$SRC/deploy/ft-api.json" "$E/ft-api.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8")); d.pop("_说明", None)
json.dump(d, open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY
  chmod 0644 "$E/ft-api.json"
fi
if newfile "$E/monitor.toml"; then install -m 0644 "$SRC/monitor/monitor.example.toml" "$E/monitor.toml"; fi
# v2.53：agent 方案清单（默认 enabled false = 不启用）；只有 root 能改，交易用户和代理只读
if newfile "$E/agent-level"; then printf '0\n' > "$E/agent-level"; chmod 0644 "$E/agent-level"; fi
if newfile "$E/agent-presets.json"; then install -m 0644 "$SRC/deploy/agent/agent-presets.example.json" "$E/agent-presets.json"; fi
if newfile "$E/ft-trader.env"; then
  APIU="s03api"; APIP="$(rand)"
  umask 077
  cat > "$E/ft-trader.env" <<EOF
# 由 install.sh 生成（root 0600）。请填入 Binance API Key（只勾选读取与合约交易，不开提现，限制服务器 IP）。
FREQTRADE__EXCHANGE__KEY=
FREQTRADE__EXCHANGE__SECRET=
FREQTRADE__API_SERVER__USERNAME=$APIU
FREQTRADE__API_SERVER__PASSWORD=$APIP
FREQTRADE__API_SERVER__JWT_SECRET_KEY=$(rand)
FREQTRADE__API_SERVER__WS_TOKEN=$(rand)
EOF
  cat > "$E/ft-monitor.env" <<EOF
# 由 install.sh 生成（root 0600）：与 ft-trader.env 中的 API 账号一致
FT_API_USER=$APIU
FT_API_PASS=$APIP
EOF
  umask 022
fi
if newfile "$E/openclaw-hooks.env"; then
  ( umask 077; printf '# 由 install.sh 生成：把同一个值填进 OpenClaw 配置的 hooks.token\nOPENCLAW_HOOKS_TOKEN=%s\n' "$(rand)" > "$E/openclaw-hooks.env" )
fi
if newfile "$E/openclaw-gate.env"; then
  GT="$(rand)"
  ( umask 077; printf 'OPENCLAW_GATE_TOKEN=%s\n' "$GT" > "$E/openclaw-gate.env" )
  install -d -m 0700 "$E/openclaw"
  ( umask 077; printf '%s\n' "$GT" > "$E/openclaw/gate.token" )
  own "$OC_USER:$OC_GROUP" "$E/openclaw" "$E/openclaw/gate.token"; chmod 0400 "$E/openclaw/gate.token"
fi
if newfile "$E/heartbeat.env"; then install -m 0600 "$SRC/deploy/env/heartbeat.env.example" "$E/heartbeat.env"; fi
if [[ $WITH_VT == 1 ]] && newfile "$E/vibe-trading.env"; then install -m 0640 "$SRC/deploy/env/vibe-trading.env.example" "$E/vibe-trading.env"; fi
chmod 0600 "$E"/*.env 2>/dev/null || true
if [[ -e "$E/vibe-trading.env" ]]; then chmod 0640 "$E/vibe-trading.env"; own "root:$OC_GROUP" "$E/vibe-trading.env"; fi   # agent 账号启动 MCP 时要读；只放大模型配置

say "4/8 工作目录（复盘收件箱、研究副本）"
install -d -m 0750 "$R/srv/s03-review" "$R/srv/s03-research" "$R/srv/s03-research/research/lab"
install -d -m 2750 "$R/srv/s03-review/inbox"
own "$OC_USER:$OC_GROUP" "$R/srv/s03-review" "$R/srv/s03-research"
own "s03trader:$OC_GROUP" "$R/srv/s03-review/inbox"
for d in user_data tests monitor research examples s03ft fwresearch pyproject.toml docs; do
  [[ -e "$R/srv/s03-research/$d" ]] || cp -r "$SRC/$d" "$R/srv/s03-research/"
done
rm -rf "$R/srv/s03-research/user_data/data" "$R/srv/s03-research/user_data/config-private.example.json"
fake || chown -R "$OC_USER:$OC_GROUP" /srv/s03-research

say "5/8 小工具、systemd 服务、sudoers"
install -D -m 0755 "$SRC/deploy/bin/s03-gate"       "$R/usr/local/bin/s03-gate"
for b in s03-hook s03-ft-export s03-heartbeat s03-vt-mcp; do install -D -m 0755 "$SRC/deploy/bin/$b" "$R/usr/local/lib/s03/$b"; done
install -D -m 0755 "$SRC/deploy/bin/s03-modules" "$R/usr/local/sbin/s03-modules"     # v2.107：模块开关，只由你以 root 运行
rm -f "$R/usr/local/lib/s03/s03-bb-mcp" "$R/usr/local/lib/s03/s03-install-blockbeats-mcp"   # v2.41 删除
install -d "$R/etc/systemd/system" && install -m 0644 "$SRC"/deploy/systemd/* "$R/etc/systemd/system/"
# v2.37：官方事件日历已删除，升级时停用并移除旧的 s03-events 服务（/etc/s03/events.env 与 /var/lib/s03-events/events.json 留给你自己删）
if [[ -e "$R/etc/systemd/system/s03-events.timer" || -e "$R/etc/systemd/system/s03-events.service" ]]; then
  fake || systemctl disable --now s03-events.timer s03-events.service 2>/dev/null || true
  rm -f "$R/etc/systemd/system/s03-events.timer" "$R/etc/systemd/system/s03-events.service"
fi
# v2.41：BlockBeats 数据快照已删除，同样停用并移除 s03-news-data（/etc/s03/blockbeats.env、/opt/s03/bb-mcp 留给你自己删）
if [[ -e "$R/etc/systemd/system/s03-news-data.timer" || -e "$R/etc/systemd/system/s03-news-data.service" ]]; then
  fake || systemctl disable --now s03-news-data.timer s03-news-data.service 2>/dev/null || true
  rm -f "$R/etc/systemd/system/s03-news-data.timer" "$R/etc/systemd/system/s03-news-data.service"
fi
install -d "$R/etc/sudoers.d"
if fake; then
  install -m 0440 "$SRC/deploy/sudoers/s03-openclaw" "$R/etc/sudoers.d/s03-openclaw"
else
  sed "s/^openclaw ALL=/$OC_USER ALL=/; s/^Defaults:openclaw /Defaults:$OC_USER /" "$SRC/deploy/sudoers/s03-openclaw" > /tmp/s03-sudoers.$$
  visudo -cf /tmp/s03-sudoers.$$ && install -m 0440 -o root -g root /tmp/s03-sudoers.$$ /etc/sudoers.d/s03-openclaw
  rm -f /tmp/s03-sudoers.$$
  systemctl daemon-reload
fi

W="$SRC/deploy/openclaw/workspaces"
H="$SRC/deploy/hermes"
cp -r "$W/s03-research/." "$R/srv/s03-research/"     # 研究副本的规则、技能、子 agent 任务模板（两种 agent 都用）
cp -r "$W/s03-review/." "$R/srv/s03-review/"
fake || chown -R "$OC_USER:$OC_GROUP" /srv/s03-research /srv/s03-review/AGENTS.md /srv/s03-review/skills
SD="$R/etc/systemd/system"
if [[ $AGENT == openclaw ]]; then
  say "6/8 OpenClaw 工作区与技能"
  for a in s03-ops s03-analyst; do
    install -d -m 0750 "$OC_HOME/.openclaw/workspace-$a"
    cp -r "$W/$a/." "$OC_HOME/.openclaw/workspace-$a/"
    fake || chown -R "$OC_USER:$OC_GROUP" "$OC_HOME/.openclaw/workspace-$a"
  done
  install -d -m 0750 "$R/etc/s03/openclaw-templates"
  install -m 0640 "$SRC/deploy/openclaw/openclaw.s03.json5" "$SRC/deploy/openclaw/exec-approvals.s03.json" "$R/etc/s03/openclaw-templates/"
  # 从 Hermes 版切回：移除 Hermes 的 drop-in 与告警队列单元
  fake || systemctl disable --now s03-hermes-alerts.path s03-hermes-alerts.timer 2>/dev/null || true
  rm -rf "$SD/s03-hermes-alerts.path" "$SD/s03-hermes-alerts.timer" "$SD/s03-hermes-alerts.service"
  fake || systemctl disable --now s03-wake-trader.timer s03-trader-check.timer s03-reports-fetch.timer s03-wake-forward.timer \
    s03-wake-plan.timer s03-plan-check.timer s03-plan-report.timer s03-wake-operator.timer s03-agent-guard.timer s03-wake-live.timer s03-live-guard.timer s03-wake-thesis.timer s03-selfcheck.timer s03-operator-on.timer s03-research-track.timer 2>/dev/null || true
  rm -f "$SD/s03-wake-trader.service" "$SD/s03-wake-trader.timer" "$SD/s03-trader-check.service" "$SD/s03-trader-check.timer"
  rm -f "$SD/s03-reports-fetch.service" "$SD/s03-reports-fetch.timer" "$SD/s03-reports-extract.service"
  rm -f "$SD/s03-wake-forward.service" "$SD/s03-wake-forward.timer"
  for u in s03-wake-plan s03-plan-check s03-plan-report s03-wake-operator s03-agent-guard s03-wake-live s03-live-guard s03-wake-thesis s03-selfcheck s03-operator-on s03-research-track; do rm -f "$SD/$u.service" "$SD/$u.timer"; done
  for u in s03-wake-daily.service s03-wake-weekly.service s03-notify-ops@.service s03-ft-monitor.service; do rm -f "$SD/$u.d/hermes.conf"; done
else
  say "6/8 Hermes：在你已经装好的 Hermes agent（账号 $OC_USER）上配置，主 agent 调度 + 角色子 agent（v2.44）"
  # 规则与技能都由 root 拥有，agent 只读，不能改自己的规则
  install -d -m 0755 "$R/srv/s03-agent" "$R/usr/local/share/s03/hermes-skills"
  install -m 0644 "$H/AGENTS.md" "$R/srv/s03-agent/AGENTS.md"
  install -d -m 0755 "$R/srv/s03-agent/roles"
  install -m 0644 "$H"/roles/*.md "$R/srv/s03-agent/roles/"
  # v2.44：s03-dispatch 技能让你平时对话用的同一个 agent 也知道 S03 任务要按 /srv/s03-agent/AGENTS.md 调度
  install -D -m 0644 "$H/skills/s03-dispatch/SKILL.md" "$R/usr/local/share/s03/hermes-skills/s03-dispatch/SKILL.md"
  for a in s03-ops s03-analyst s03-research s03-review; do
    for sk in "$W/$a/skills"/*; do install -D -m 0644 "$sk/SKILL.md" "$R/usr/local/share/s03/hermes-skills/$(basename "$sk")/SKILL.md"; done
  done
  install -d -m 0750 "$R/etc/s03/hermes-templates"
  install -m 0640 "$H/config.s03.yaml" "$H/config.vibe-trading.yaml" "$R/etc/s03/hermes-templates/"
  own "root:$OC_GROUP" "$R/etc/s03/hermes-templates" "$R/etc/s03/hermes-templates/config.s03.yaml" "$R/etc/s03/hermes-templates/config.vibe-trading.yaml"
  if newfile "$E/hermes.env"; then
    # v2.44：用这个账号已经装好的 hermes（绝对路径，systemd 的 PATH 里没有 ~/.local/bin）和它当前的 profile
    sed "s#^S03_HERMES_BIN=.*#S03_HERMES_BIN=$HERMES_BIN#" "$H/hermes.env.example" > "$E/hermes.env"
  elif grep -q '^S03_HERMES_PROFILE=s03$' "$E/hermes.env" && [[ ! -d "$OC_HOME/.hermes/profiles/s03" ]]; then
    echo "提醒：/etc/s03/hermes.env 里还是 S03_HERMES_PROFILE=s03（v2.43 的写法），但这个账号没有 profile s03；"
    echo "      要用你现有的 agent，把这一行改成 S03_HERMES_PROFILE= （留空）。"
  fi
  chmod 0644 "$E/hermes.env"                          # 不含密钥；唤醒单元以 agent 用户读入
  for b in s03-hermes-wake s03-hermes-alerts s03-hermes-check s03-hermes-trader s03-hermes-forward s03-hermes-plan s03-hermes-operator s03-hermes-live s03-hermes-thesis; do install -D -m 0755 "$SRC/deploy/bin/$b" "$R/usr/local/lib/s03/$b"; done
  # 告警队列：监控（s03trader）写，agent 只读
  install -d -m 2750 "$R/var/lib/s03-agent-alerts"; own "s03trader:$OC_GROUP" "$R/var/lib/s03-agent-alerts"
  OC_HOME_REAL="${OC_HOME#"$R"}"
  sub() { sed "s#@AGENT_USER@#$OC_USER#g; s#@AGENT_GROUP@#$OC_GROUP#g; s#@AGENT_HOME@#$OC_HOME_REAL#g" "$1" > "$2"; chmod 0644 "$2"; }
  for u in s03-wake-daily.service s03-wake-weekly.service s03-notify-ops@.service s03-ft-monitor.service; do
    install -d "$SD/$u.d"; sub "$H/systemd/$u.d/hermes.conf" "$SD/$u.d/hermes.conf"
  done
  sub "$H/systemd/s03-hermes-alerts.path" "$SD/s03-hermes-alerts.path"
  sub "$H/systemd/s03-hermes-alerts.service" "$SD/s03-hermes-alerts.service"
  install -m 0644 "$H/systemd/s03-hermes-alerts.timer" "$SD/"      # v2.101：处理期间新来的告警由它兜底
  # v2.53：s03-trader 的唤醒（方案切换、恢复自动暂停）。只安装不启用：方案清单 enabled 之后由你 systemctl enable --now
  sub "$H/systemd/s03-wake-trader.service" "$SD/s03-wake-trader.service"
  sub "$H/systemd/s03-trader-check.service" "$SD/s03-trader-check.service"
  install -m 0644 "$H/systemd/s03-wake-trader.timer" "$H/systemd/s03-trader-check.timer" "$SD/"
  # v2.59：机构周报每周扫描。填好 /etc/s03/reports.env、放好令牌后由 s03-modules 启用（v2.107）
  install -d -m 2750 "$R/var/lib/s03-reports"; own "s03reports:$OC_GROUP" "$R/var/lib/s03-reports"
  if newfile "$E/reports.env"; then install -m 0640 "$SRC/deploy/reports.env.example" "$E/reports.env"; own "root:s03reports" "$E/reports.env"; fi
  sub "$H/systemd/s03-reports-fetch.service" "$SD/s03-reports-fetch.service"
  rm -f "$SD/s03-reports-extract.service" "$R/usr/local/lib/s03/s03-hermes-reports" "$R/srv/s03-agent/roles/s03-reports.md"   # v2.109：周报原文直接入库，不再有整理员
  install -m 0644 "$H/systemd/s03-reports-fetch.timer" "$SD/"
  # v2.64：多组前向验证唤醒。s03ft forward register 登记实验、填好 /etc/s03/forward.env 后由 s03-modules 启用（v2.107）
  if newfile "$E/forward.env"; then install -m 0644 "$SRC/deploy/forward.env.example" "$E/forward.env"; fi
  sub "$H/systemd/s03-wake-forward.service" "$SD/s03-wake-forward.service"
  install -m 0644 "$H/systemd/s03-wake-forward.timer" "$SD/"
  # v2.65：交易计划唤醒（分析、检查、周报）。独立模拟盘、授权文件和 plan.env 由 s03-modules 准备并启用（v2.107），OKX Demo 的密钥由你填
  if newfile "$E/plan.env"; then install -m 0644 "$SRC/deploy/plan.env.example" "$E/plan.env"; fi
  for u in s03-wake-plan s03-plan-check s03-plan-report; do sub "$H/systemd/$u.service" "$SD/$u.service"; install -m 0644 "$H/systemd/$u.timer" "$SD/"; done
  # v2.70：第二步运营者每周唤醒、自动回退检查。s03-modules 到 2027-03-01 才写边界文件、改档位并启用（v2.107，用户决定：不影响 8 周实测）
  for u in s03-wake-operator s03-agent-guard; do sub "$H/systemd/$u.service" "$SD/$u.service"; install -m 0644 "$H/systemd/$u.timer" "$SD/"; done
  # v2.78：临场交易员影子模式（不下单）。档位文件和边界文件（root 拥有，agent 只读）没有时由 s03-modules 按影子模式生成，体检通过才启用（v2.107）
  install -d -m 0755 "$R/etc/s03/agent-live"
  install -m 0644 "$SRC/deploy/agent-live/bounds.example.json" "$R/etc/s03/agent-live/bounds.example.json"
  install -d -m 0750 "$R/var/lib/s03-live"; own "$OC_USER:$OC_GROUP" "$R/var/lib/s03-live"
  if newfile "$E/live.env"; then install -m 0644 "$SRC/deploy/agent-live/live.env.example" "$E/live.env"; fi
  sub "$H/systemd/s03-wake-live.service" "$SD/s03-wake-live.service"; install -m 0644 "$H/systemd/s03-wake-live.timer" "$SD/"
  # v2.81：临场单的熔断与冷却（模块 B）。只放示例，不创建 risk.json（由你写，root 拥有）；没有它就拒绝开仓。
  # 熔断状态目录归 s03trader，agent 只读，不能放在 agent 可写的 /var/lib/s03-live
  install -m 0644 "$SRC/deploy/agent-live/risk.example.json" "$R/etc/s03/agent-live/risk.example.json"
  install -d -m 2750 "$R/var/lib/s03-live-risk"; own "s03trader:$OC_GROUP" "$R/var/lib/s03-live-risk"
  # v2.99：交易理由跟踪（只出报告），v2.108 起由 s03-modules 启用；每 3 天自检（v2.108）
  if newfile "$E/thesis.env"; then install -m 0644 "$SRC/deploy/thesis.env.example" "$E/thesis.env"; fi
  sub "$H/systemd/s03-wake-thesis.service" "$SD/s03-wake-thesis.service"; install -m 0644 "$H/systemd/s03-wake-thesis.timer" "$SD/"
  sub "$H/systemd/s03-selfcheck.service" "$SD/s03-selfcheck.service"; install -m 0644 "$H/systemd/s03-selfcheck.timer" "$SD/"
  # v2.98：临场单逐单确认。只放示例，不创建 confirm.json（由你写）
  install -m 0644 "$SRC/deploy/agent-live/confirm.example.json" "$R/etc/s03/agent-live/confirm.example.json"
  # v2.97：临场单自动回退与锁定。只放示例和定时器，不创建 guard.json（由你写），不启用定时器
  install -m 0644 "$SRC/deploy/agent-live/guard.example.json" "$R/etc/s03/agent-live/guard.example.json"
  sub "$H/systemd/s03-live-guard.service" "$SD/s03-live-guard.service"; install -m 0644 "$H/systemd/s03-live-guard.timer" "$SD/"
  # v2.108：第 3 步把已有的 *.env 都收紧成只有 root 能读；这几个不含密钥，体检以 agent 账号读它们，重装后要恢复，否则临场交易员开不了
  chmod 0644 "$E/forward.env" "$E/plan.env" "$E/live.env" "$E/thesis.env"; chmod 0640 "$E/reports.env"
  fake || systemctl daemon-reload
fi

say "7/8 启用服务与定时器（不启动默认 bot）"
if ! fake; then
  systemctl enable s03-freqtrade.service s03-ft-monitor.service s03-ft-gate.service \
    s03-equity-events.timer s03-heartbeat.timer s03-wake-daily.timer s03-wake-weekly.timer
  [[ $AGENT == hermes ]] && systemctl enable s03-hermes-alerts.path s03-hermes-alerts.timer
  systemctl start s03-equity-events.service || echo "（可选）美股财报日历首次生成失败：s03ft status 会显示；只影响美股合约的财报窗口"
  if [[ $WITH_NEWS == 1 ]]; then
    systemctl enable s03-news.timer
    echo "新闻守卫（Odaily，不需要密钥）：先自检 /opt/s03/venv/bin/python -m fwresearch news check，再 systemctl start s03-news.timer；s03ft status 的 news_guard 应为 ok"
    systemctl enable s03-news-eqn.service
    echo "EQN 事件触发扫描（不需要密钥）：先自检 /opt/s03/venv/bin/python -m fwresearch news eqn-check，再 systemctl start s03-news-eqn"
  fi
fi

# v2.107：九个模块默认开启。已有的配置不覆盖；缺密钥或数值的跳过并说明；一个模块出错不影响安装
if [[ $AGENT == hermes && $MODULES == 1 ]]; then
  ARGS=(on --agent-user "$OC_USER")
  [[ -n "$WITHOUT" ]] && ARGS+=(--without "$WITHOUT")
  fake && ARGS+=(--prefix "$R")
  python3 "$SRC/deploy/bin/s03-modules" "${ARGS[@]}" || echo "上面标“出错”的模块没有打开，其余安装不受影响。处理后运行 sudo s03-modules on <模块>"
elif [[ -n "$WITHOUT" ]]; then
  echo "--without 没有生效（OpenClaw 版没有这九个模块，或用了 --no-modules）"
fi

say "8/8 自检"
if ! fake; then sudo -u "$OC_USER" /usr/local/bin/s03ft doctor || true; fi
if ! fake && [[ $WITH_VT == 1 ]]; then
  ( cd /srv/s03-research && sudo -u "$OC_USER" env VIBE_TRADING_HOME=/srv/s03-research/.vibe-trading PYTHONPATH=/opt/s03/ft-s03 \
      /opt/s03/venv/bin/python -P -m fwresearch vt-check ) || echo "Vibe-Trading 自检未通过：看上面 ok=false 的项，先不要启用。说明见 docs/RESEARCH_LAB.md"
fi

cat <<EOF

部署文件已就位。还需要你本人完成（按顺序）：
  1. 编辑 /etc/s03/ft-trader.env 填入 Binance API Key；/etc/s03/heartbeat.env 填心跳地址。
  2. agent（$AGENT）：
     - openclaw：合并 /etc/s03/openclaw-templates/openclaw.s03.json5 到 OpenClaw 配置（hooks.token 用 /etc/s03/openclaw-hooks.env 里的值），
       导入 exec-approvals.s03.json，然后 openclaw doctor。
     - hermes：直接用账号 $OC_USER 已经装好的 Hermes，不新建账号、不新建 profile。先备份 ~/.hermes/config.yaml，
       再把 /etc/s03/hermes-templates/config.s03.yaml 里的几项合并进去（只追加，不删你原有的设置），然后 hermes doctor；
       在 /etc/s03/hermes.env 填 S03_HERMES_DELIVER（结果发到哪里）；monitor.toml 里关掉 [openclaw]、打开 [agent_spool]。
       说明见 deploy/hermes/README.md。
  3. 首次启动由你执行：systemctl start s03-ft-gate s03-ft-monitor s03-freqtrade，再以 $OC_USER 用户运行 s03ft doctor。
  4. dry_run 默认为 true；改为 false 属于 G9，只能由你在 /etc/s03/ft-config.json 中修改并重启。
  5. （可选）新闻事件守卫（Odaily，不需要密钥）：用 --with-news 重跑本脚本后自检：
     cd /opt/s03/ft-s03 && /opt/s03/venv/bin/python -m fwresearch news check
     ok: true 后 systemctl start s03-news.timer；s03ft status 的 news_guard 应为 ok。
     EQN 事件触发扫描（v2.22，不需要密钥）：cd /opt/s03/ft-s03 && /opt/s03/venv/bin/python -m fwresearch news eqn-check 通过后
     systemctl start s03-news-eqn；python -m fwresearch news events --events-out /var/lib/s03-news/news_events.json 查看事件。
  6. 九个模块（Hermes 版）：上面标“跳过”的按提示补齐后运行 sudo s03-modules on <模块>；关掉某个用 sudo s03-modules off <模块>；
     查看用 s03-modules status。说明见 docs/MODULES.md。
EOF
