# 九个模块默认开启（v2.107 到 v2.109）

用户决定 2027-01-02：0x9e8b 跟随、研究、交易计划、临场交易员、运营者、AI 因子交易员都默认开启（v2.107），理由核对员也默认开启、自检每 3 天自动运行一次（v2.108），策略研究员每周日自动运行（v2.109）。装完就由安装脚本打开，不用再逐个写授权文件、逐个启用定时器。

**没有真钱路径。** 脚本只会生成本地模拟盘、OKX 官方模拟盘和影子模式的配置；默认 bot（`s03-freqtrade`）、临场单（`s03-freqtrade-live`）和 `dry_run` 都不碰。

## 怎么用（由你以 root 运行）

全新安装，或者要更新主程序：

```bash
sudo bash deploy/install.sh                        # 最后一步会打开九个模块
```

主程序不动，只打开模块（**8 周实测期间用这个**，因为更新主程序要重新计时；但主程序要先是 v2.108 或更新，见下面“行情下载”）：

```bash
git clone https://github.com/lepockyio-ops/Pockydetrader_V2 ~/pocky-modules
sudo python3 ~/pocky-modules/deploy/bin/s03-modules on
```

之后随时可以：

```bash
s03-modules status                                 # 看每个模块开没开，只读
sudo s03-modules off follow                        # 关掉一个，以后重装也不会再打开
sudo s03-modules on follow                         # 重新打开
sudo bash deploy/install.sh --without follow,ai    # 安装时就不开这两个
```

| 名字 | 模块 | “开启”是什么 | 还缺什么 |
|---|---|---|---|
| `plan` | 交易计划 | AgentPlan 在 OKX 官方模拟盘运行，agent 每天提交计划 | OKX Demo 的密钥；启动后由你解除暂停 |
| `research` | 研究 | 前向实验每天两次、机构周报每周一次，只做记录 | 先登记实验；周报要你的 Google 授权，而且 2027-03-01 之后才接入，见 [REPORTS](REPORTS.md#什么时候接入) |
| `live` | 临场交易员 | 影子模式，只记纸面成交，不下单 | 无 |
| `operator` | 运营者 | 2027-03-01 起在边界内调整默认 bot 的模拟盘 | 无，到日期自动开 |
| `follow` | 0x9e8b 跟随 | 本地模拟盘，单独目录 `/srv/s03-follow` | 无 |
| `ai` | AI 因子交易员 | 本地模拟盘，单独目录 `/srv/s03-ai-factor` | 试运行 2 到 3 天后由你登记开始日期 |
| `thesis` | 理由核对员 | 每天东京 01:10 和 13:10 核对持仓当初的理由还成不成立，只出报告，见 [AGENT_THESIS](AGENT_THESIS.md) | 临场交易员或交易计划至少有一个在运行 |
| `selfcheck` | 自检 | 每 3 天东京 12:10 检查一次 Hermes 的配置、技能、子 agent、命令黑名单和消息，把结果发给你 | 收消息要填 `/etc/s03/hermes.env` 的 `S03_HERMES_DELIVER` |
| `track` | 策略研究员 | 每周日东京 12:00 用新行情复查四个主力因子还灵不灵，只出报告；单独目录 `/srv/s03-research-track`，见 [TRACK](TRACK.md) | 收周报要填 `S03_HERMES_DELIVER` |

## 规则

- **已有的文件不覆盖。** 配置、授权文件、边界文件、单独目录和服务文件，只在没有时生成。例外有三个：运营者到日期后把 `/etc/s03/agent-level` 改成 2；`/etc/s03/thesis.env` 还是原样模板时填上核对范围；理由核对员、自检和策略研究员的定时器、自检脚本由框架管理，会更新成新版。
- **你关掉的不会被打开。** 已有的授权写着 `enabled = false` 或档位不对时，只提示，不改。
- **缺东西就跳过并说明**，补齐后运行 `sudo s03-modules on <模块>`。一个模块出错不影响其他模块。
- **不开第二份。** 本机已经有另一份 0x9e8b 或 AI 因子在跑时跳过。别的机器上有没有它查不到，那种情况用 `--without follow`。
- `--without` 只是不打开，不会停掉正在运行的；要停用 `off`。
- 开关记在 `/etc/s03/modules.json`。**`on` 和 `off` 只由你运行，agent 不能代做。**
- 只有 Hermes 版有这九个模块，OpenClaw 版不打开。

## 脚本写进去的数值

| 文件 | 数值 | 来源 |
|---|---|---|
| `/etc/s03/follow-0x9e8b-limits.json` | 单笔风险 0.2%，总风险 2% | 用户设定 2027-01-02 |
| 同上 | 模拟资金 10,000 | 示例值 |
| `/etc/s03/agent-plan/policy.json` | OKX；BTC、ETH、SOL；每天最多 3 份，同时最多 3 份；有效 1440 分钟；入场区间不超过 1%；第一目标至少 1R；报价不超过 60 秒 | 交易所是用户设定，其余是用户采纳的示例值（2026-12-21，8 周实测设定表） |
| `/etc/s03/agent-plan/ft-config.json` | 单笔风险 0.406%，总风险 2.03%，单日回撤 3% 停 | 同上，沿用仓库默认 |
| `/etc/s03/agent-live/bounds.json` | 影子模式；BTC、ETH、SOL、NVDA、TSLA、AAPL；其余照抄 [示例](../deploy/agent-live/bounds.example.json) | 影子模式是用户设定，其余是示例值 |
| `/etc/s03/agent-bounds.json` | 照抄 [示例](../deploy/agent/agent-bounds.example.json)，可启用的策略为空 | 示例值，没有经过数据验证，开启前后都可以改 |

授权起点（`authorized_from`）写的是运行脚本的时间。

## 运营者为什么等到 3 月 1 日

8 周实测（2027-01-04 至 03-01）要求运营者关闭，否则对照组会中途被改。所以在那之前脚本只装一个到点触发的定时器 `s03-operator-on.timer`，不写边界文件，不改档位，也不启用回退检查。到 2027-03-01 00:00 UTC（东京 09:00）自动按顺序做：写边界文件，启用自动回退检查，档位改为 2，重启默认代理，启用每周一的唤醒。

实测延期时改日期：`sudo s03-modules on operator --operator-from 2027-03-08`。不想自动开：`sudo s03-modules off operator`。

## 交易计划的密钥和暂停

没有独立实例时，脚本会建好目录、配置、令牌和空的执行库，只留密钥给你填：

```bash
sudo nano /etc/s03/agent-plan/testnet.env          # 填 OKX Demo Trading 的 Key、Secret、Passphrase；账户不要和其他 bot 共用
sudo s03-modules on plan
```

bot 每次启动后都是暂停的，暂停时不接受新计划。核对过账户是模拟盘后解除：

```bash
start_bot() { sudo bash -c '. "$1"; printf "user = \"%s:%s\"\n" "$FT_API_USER" "$FT_API_PASS" | curl -sS -K - -X POST "$2/api/v1/start"; echo' _ "$1" "$2"; }
start_bot /etc/s03/agent-plan/gate.env http://127.0.0.1:8081
```

- 服务器重启后，交易计划的三个服务不会自己起来（一直是这样设计的）。运行 `sudo s03-modules on plan`，再解除暂停。
- 每周的计划周报要读执行库和交易库。新建的实例里只有 `s03trader` 能读，给不给 agent 账号读权限由你决定；不给时周报记为失败，不影响交易。
- 已经有记录但配置不见了的，脚本不重建，只提示。

## 行情下载（v2.108 修复）

交易计划和临场交易员在 v2.107 及以前按默认设置取不到行情，这两个模块要用 v2.108 或更新的主程序：

| 问题 | 结果 | 修复 |
|---|---|---|
| 定时器从 `/` 启动，freqtrade 找不到 `user_data` 目录就报错退出 | 行情没有下载，快照失败，没有计划 | 下载时指定行情目录下的 `ft-userdir` |
| 每 4 小时的持仓检查、前向实验的唤醒之前没有更新行情 | 15 分钟 K 线过期，快照被拒 | 两处都先下载 |
| freqtrade 2026.11 把资金费率都存成 `1h` 文件名，标记价没有 `8h`，而默认按 `8h` 找 | 快照里这两项一直缺失 | 找不到设置的周期时用实际有的文件；费率是否过期按实际结算间隔判断 |

重装主程序时，v2.107 及以前还会把 `plan.env`、`live.env`、`forward.env`、`thesis.env` 收紧成只有 root 能读，临场交易员的体检因此不通过。v2.108 起重装后自动恢复。

下载失败的原因现在会写进决策记录的 `download` 事件（`error`）。

## 已知限制

- 2027-01-02 在测试机上用真实的账号和文件权限跑通过，交易计划生成的配置通过了启动预检。**systemd 是模拟的，还没有在你的服务器上运行过。**
- 已经装好的 `/srv/s03-follow`、`/srv/s03-ai-factor`、`/srv/s03-research-track` 不会随主程序更新。测试期间这是有意的。
- 8 周实测期间只想加开策略研究员：从新克隆的目录运行 `sudo python3 ~/pocky-modules/deploy/bin/s03-modules on track`，不碰主程序，也不碰其他模块。
