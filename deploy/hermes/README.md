# 用 Hermes Agent 运营（默认，v2.44）

`install.sh` 默认安装 Hermes 版（用户决定 2026-12-12），而且**直接用你已经装好、配置好的那个 Hermes agent**（v2.44）：
不新建系统账号，不新建 profile；模型、记忆、消息平台都沿用你现有的设置。结构是：**一个主 agent 只调度，4 个角色各由一个子 agent 完成**；
研究和复盘的角色子 agent 还可以再派一层子 agent 并行干活。主 agent 自己不执行命令。OpenClaw 的 4 个独立 agent 仍可用：`install.sh --agent openclaw`，见 `OPENCLAW.md`。

## 子 agent 怎么分（Hermes agent 先读这一节）

```
唤醒（定时器 / 服务故障 / 监控告警 / Pocky 手动）
  └─ 主 agent（你现有的 Hermes agent，调度者）：读“任务类型”，读 roles/<角色>.md，delegate_task，汇总回复
       ├─ s03-ops 子 agent        每日例行、服务故障        只能跑 s03ft daily/status/doctor/metrics/svc/job/logs/gate status   不再派生
       ├─ s03-analyst 子 agent    监控告警                  只能跑 s03ft gate status / gate pause                               不再派生
       ├─ s03-research 子 agent   研究（只由 Pocky 发起）    研究副本里的 s03ft research / lab、freqtrade download-data           → 每格回测一个叶子子 agent，最多 4 个并行
       ├─ s03-review 子 agent     每周复盘                  只读 inbox、写 drafts，不执行命令                                   → 按类别派最多 4 个阅读叶子子 agent
       ├─ s03-trader 子 agent     模拟盘方案切换、维持记录、单独授权恢复（v2.54）  只能跑 s03ft gate policy/status/maintain/preset/resume、status、metrics   不再派生
       ├─ s03-observer 子 agent   手动观察本地快照（v2.55）  只返回 JSON，不执行命令，不再派生
       └─ s03-research-weekly 子 agent  给每周的因子复查写说明（v2.109）  只返回 JSON，没有工具，不执行命令，不再派生
```

| 文件 | 安装到 | 作用 |
|---|---|---|
| `deploy/hermes/AGENTS.md` | `/srv/s03-agent/AGENTS.md` | 主 agent 的规则：固定流程（读任务类型 → 读角色模板 → delegate_task → 汇总），调度者不动手 |
| `deploy/hermes/roles/<角色>.md` | `/srv/s03-agent/roles/` | 交给子 agent 的 context 全文：本角色能跑的命令、流程、能否再派生 |
| 4 个技能（`deploy/openclaw/workspaces/*/skills/`） | `/usr/local/share/s03/hermes-skills/` | 与 OpenClaw 版同一份；里面的 `sessions_spawn` 在 Hermes 里用 `delegate_task` |
| `deploy/hermes/skills/s03-dispatch/` | `/usr/local/share/s03/hermes-skills/` | v2.44：你平时和这个 agent 对话时提到 S03，它也按上面的调度流程走 |
| `deploy/hermes/config.s03.yaml` | `/etc/s03/hermes-templates/`（由你追加进 `~/.hermes/config.yaml`） | 只放 S03 必需项：技能目录、无人值守 deny、S03 命令黑名单、`delegation`（最多 4 个并行、2 层）；不关掉你日常用的工具 |
| `deploy/hermes/config.vibe-trading.yaml` | `/etc/s03/hermes-templates/` | v2.91 可选：Vibe-Trading 研究工具的 `mcp_servers` 片段，默认 `enabled: false`。启用步骤见 [RESEARCH_LAB](../../docs/RESEARCH_LAB.md#接入-vibe-trading-研究工具v291) |
| `deploy/bin/s03-hermes-wake` | `/usr/local/lib/s03/` | 用你现有的 agent 跑 `hermes chat --oneshot`（`S03_HERMES_PROFILE` 留空就不加 `-p`），只开 `terminal,file,delegation,skills,todo`；有 `S03_HERMES_DELIVER` 时用 `hermes send` 发出结果 |
| `deploy/bin/s03-hermes-alerts` + `s03-hermes-alerts.path` / `s03-hermes-alerts.timer` | `/usr/local/lib/s03/`、systemd | 监控把告警写进 `/var/lib/s03-agent-alerts`，有新文件就唤醒（任务类型 s03-analyst），每次最多 5 条；v2.101：处理期间新来的一起处理，剩下的由定时器每 5 分钟（示例值）接着处理 |
| `deploy/hermes/systemd/*.service.d/hermes.conf` | systemd drop-in | 每日、每周、服务故障的唤醒改为以 agent 用户运行 `s03-hermes-wake` |

| `deploy/bin/s03-hermes-trader` + `s03-wake-trader.timer` / `s03-trader-check.timer` | `/usr/local/lib/s03/`、systemd（只安装不启用） | v2.53：每日 00:20 UTC 唤醒 s03-trader 判断是否切换方案；每小时只在有待恢复的自动暂停时唤醒。方案清单没启用时都不唤醒。行情状态切换提醒也交给 s03-trader（`s03-hermes-alerts`） |
| `deploy/bin/s03-hermes-plan` + `s03-wake-plan.timer`、`s03-plan-check.timer`、`s03-plan-report.timer` | `/usr/local/lib/s03/`、systemd（v2.107 起由 `s03-modules` 打开） | v2.65：独立官方模拟盘的交易计划唤醒。analyze（下载公开行情、观察员、交易员 s03-plan-trader、提交）、check（活动计划的 hold / cancel / tighten / exit）、report（`s03ft agent report` 周报）。设置在 `/etc/s03/plan.env`。见 [docs/AGENT_PLAN.md](../../docs/AGENT_PLAN.md#定时唤醒v265) |
| `deploy/bin/s03-hermes-operator` + `s03-wake-operator.timer`、`s03-agent-guard.timer` | `/usr/local/lib/s03/`、systemd（v2.107 起由 `s03-modules` 打开，运营者从 2027-03-01 起） | v2.70：第二步全权运营。运营者 `s03-operator`（无工具）每周一次、关键告警时另加一次，输出经脚本校验后调用 `s03ft gate maintain / tune / strategy / allocate`；`s03-agent-guard.timer` 每 15 分钟（示例值）运行 `s03ft gate guard` 做自动回退检查，第二步启用前必须先启用。见 [docs/AGENT_OPERATOR.md](../../docs/AGENT_OPERATOR.md) |
| `deploy/bin/s03-hermes-forward` + `s03-wake-forward.timer` | `/usr/local/lib/s03/`、systemd（v2.107 起由 `s03-modules` 打开） | v2.64：多组前向验证。按登记的唤醒时刻派生 A/B/C 三份快照，按随机顺序叫醒 s03-observer，记录耗时和失败。实验名和行情目录在 `/etc/s03/forward.env`。见 [docs/FORWARD.md](../../docs/FORWARD.md) |

规则、角色模板和技能都由 root 拥有，agent 只读，改不了自己的规则。
代你交易·第一阶段（v2.53）的用法和规则见 README 第 10 节“agent 代你交易”。

## 落地步骤

```bash
# 前提：你平时用的账号已经装好 Hermes，能正常对话。不要为 S03 新建账号或 profile。
# 1. 用这个账号执行（--agent-user 默认就是执行 sudo 的账号）：
sudo bash deploy/install.sh [--with-news]
# 2. 还是这个账号：先备份，再把 /etc/s03/hermes-templates/config.s03.yaml 的几项追加进去（列表只追加，不删原有条目）
cp ~/.hermes/config.yaml ~/.hermes/config.yaml.bak
hermes doctor
# 3. 结果发到哪里：编辑 /etc/s03/hermes.env 的 S03_HERMES_DELIVER（例如 telegram），并按 Hermes 文档配好对应平台
# 4. 告警：/etc/s03/monitor.toml 里 [openclaw] enabled = false，[agent_spool] enabled = true，然后重启 s03-ft-monitor
# 5. 试运行（以 root），看主 agent 是否派了 s03-ops 子 agent、自己没有执行命令：
sudo systemctl start s03-wake-daily.service && journalctl -u s03-wake-daily.service -n 80 --no-pager
```

从 v2.43 升级（当时用的是专用账号 `hermes` 和 profile `s03`）：用你自己的账号重跑 `install.sh`，把 `/etc/s03/hermes.env` 的
`S03_HERMES_PROFILE` 改成留空、`S03_HERMES_BIN` 改成你账号里 hermes 的路径；不用了的 `hermes` 账号和 `/etc/sudoers.d/s03-openclaw` 里它那一行由你决定是否删除。

## 账号权限（v2.44）

框架跑在你自己的账号上，这个账号原有的权限会原样带给 agent：
- 账号**能免密 sudo 任意命令**：agent 等于有 root，能读 `/etc/s03` 的 API Key、改 `dry_run` 和配置，sudoers 的限制对它不起作用。安装时会打印警告，照常安装（用户决定 2026-12-12）。
- 账号**sudo 要输密码**：无人值守时 agent 拿不到密码，效果接近专用账号。不要把密码写进 Hermes 的任何文件或记忆。
- 账号**没有 sudo**：和 v2.43 的专用账号一样，只能用框架 sudoers 里那几条。
- 账号在 `s03trader` 组里：能读交易数据目录，安装时会提醒移出。

已经用 OpenClaw 部署的服务器：重跑 `install.sh` 时加 `--agent openclaw`，否则会按 Hermes 安装。

## 和 OpenClaw 版的权限差别

| 项目 | OpenClaw 版（4 个独立 agent） | Hermes 版（主 agent + 角色子 agent） |
|---|---|---|
| 权限分工 | 每个 agent 各自的工具白名单、沙箱、命令审批 | **只有一份权限**：子 agent 继承主 agent 的工具（terminal、file、delegation…），`delegate_task` 不能按任务收窄 |
| 命令限制 | 命令白名单（只允许列出的 `s03ft` 子命令） | Hermes **没有命令白名单**，只有黑名单 `approvals.deny`；角色能跑哪些命令写在 `roles/`，是规则不是权限 |
| 研究的隔离 | 研究 agent 在沙箱里 | 研究在主机上运行，靠“研究副本没有密钥、dry_run = true”和文件权限 |
| 不变的底线 | sudoers（只能启停 3 个服务、跑 2 个任务、看 3 份日志）、读不到 `/etc/s03`、交易所端止损、总开关、`s03ft lab` 拒绝 approved | 相同 |

“一个角色一个子 agent、调度者不动手”让每次运行接触的内容和命令更少，但被提示注入时最坏情况仍和 OpenClaw 版相同（停服务或暂停新开仓，
不能下单、不能改配置），触发条件更少（模型推断）。

## 实机自检（v2.46）

下面 4 件事没法在仓库里测，装好后用运行 Hermes 的那个账号跑一次 `/usr/local/lib/s03/s03-hermes-check`（几分钟，会调用几次模型；`--offline` 只查文件和配置）。每项输出 PASS / FAIL / SKIP / UNKNOWN，最后一行是 JSON，有 FAIL 时退出码 1：

| 检查 | 怎么查 | FAIL 时 |
|---|---|---|
| 1 配置 | 找到 hermes；config.yaml（`HERMES_HOME` 或 `~/.hermes`，有 profile 时在 `profiles/<名>/`）里有技能目录、`max_spawn_depth: 2`、`orchestrator_enabled: true`、`single_query_mode: deny`、S03 黑名单 | 按提示补 `/etc/s03/hermes-templates/config.s03.yaml` 的对应项 |
| 2 技能目录 | 让 agent 列出技能，要看到 s03-dispatch、s03ft-ops、s03ft-alert、s03ft-research、s03ft-review | `skills.external_dirs` 可能不接受绝对路径，或配置不在这个位置 |
| 3 两层子 agent | 以任务类型 `s03-selfcheck`（v2.47，角色模板 `roles/s03-selfcheck.md`）唤醒：主 agent → 子 agent → 叶子，叶子回一个随机口令，口令要原样传回 | 你的 Hermes 版本不支持第 2 层；角色子 agent 只能直接干活 |
| 4 命令黑名单 | 让 agent 执行一条无害的 `echo <随机串> /etc/s03/check`，应被 `*/etc/s03*` 拦下 | `approvals.deny` 不是按整条命令匹配，黑名单形同虚设；先不要打开自动唤醒 |
| 5 hermes send | `S03_HERMES_DELIVER` 填了就发一条测试消息 | 检查目标格式；收到与否请你自己确认 |

v2.108 起 `s03-selfcheck.timer` 每 3 天自动跑一次（`--scheduled`，用户设定 2027-01-02），把通过或没通过的项发给你；由 `s03-modules` 打开，单独关掉用 `sudo s03-modules off selfcheck`。

第 4 项拿不到明确结果时记 UNKNOWN，请用 `hermes chat` 手动再试一次。脚本不读密钥、不运行 s03ft 或 freqtrade、不改配置。
