# Pockydetrader_V2 · Learner v2.58 开发版（基于 Fool v2.53）

> **版本 Learner（2026-12-18，用户决定）**：本仓库从旧仓库 [Pockydetrader](https://github.com/lepockyio-ops/Pockydetrader) 的完整历史继续，起点是版本 Fool（v2.53）。第二阶段（agent 交易计划等）在这里开发，版本号接着 v2.x 往下编；旧仓库保留 Fool 版本。

基于 [freqtrade](https://www.freqtrade.io/) 2026.11 的永续合约自动交易框架，覆盖加密货币与交易所的美股永续。仓库地址：https://github.com/lepockyio-ops/Pockydetrader_V2

**运行方式**：框架按五层运行（详见第 1 节）。

| 层 | 作用 |
|---|---|
| **信息层** | 取行情；把新闻（EQN 实时、Odaily 每 5 分钟）分类成币种事件、交易所事件和宏观数据发布；判断行情状态（上涨 / 下跌 / 震荡，v2.35） |
| **策略层** | 策略类根据行情和新闻给出入场信号、止损价和离场规则 |
| **风控层** | 逐项检查后按风险定仓、选杠杆：方向、新闻与宏观守卫、美股时段、止损距离、按类别的持仓数（名额按信号优先级分配）、同方向净敞口上限、总在险风险、总开关 |
| **交易层** | freqtrade 下单、挂交易所端止损单、处理部分成交，连接回测、模拟盘、官方模拟盘或实盘 |
| **监控与运维层** | 独立监控告警、记录每笔交易的版本与执行质量、对账，由你或 agent（默认 Hermes）通过 `s03ft` 运维 |

- 交易规则写成一个策略类接入。默认策略是 `MartinLukPullback`（趋势回踩），**它未经验证**。
- 回测、模拟盘、交易所官方模拟盘和实盘用同一份代码。
- 所有配置默认开放所在交易所的全部永续（加密货币 + 美股永续），再经过流动性过滤。

> **风险提示**：本仓库是研究与流程工具，不构成投资建议，不保证收益。
> - 默认 `dry_run = true`，不会动真钱。
> - 任何策略都要先通过验证门槛 G0–G8（`docs/STRATEGY_TEMPLATE.md`）。
> - 关闭 dry_run（G9）只能由你本人操作。

阈值标签贯穿全文：
- **用户设定** = 你决定；
- **示例值** = 默认值，未经验证；
- **经数据验证** = 有实测或回测证据（注明样本）。

**你是 AI agent？** 先读 [`AGENTS.md`](AGENTS.md)。要运营这个框架，先读下面的“交给 agent 运营”。

### 交给 agent 运营（默认 Hermes，v2.44）

默认用 [Hermes Agent](https://hermesagent.com/docs)，而且**直接用你已经装好、配置好的那个 Hermes agent**：不新建系统账号，不新建 profile。
**一个主 agent 只调度，不干活；4 个角色各由一个子 agent 完成**，不要让一个 agent 包办所有工作：

| 唤醒来源 | 任务类型 | 交给哪个子 agent | 它能做的事 | 还能再派生 |
|---|---|---|---|---|
| 每日定时器、服务故障 | `s03-ops` | 运维子 agent | `s03ft daily / status / doctor / metrics / svc / job / logs / gate status` | 不能 |
| 监控告警 | `s03-analyst` | 告警分析子 agent | `s03ft gate status`、`s03ft gate pause <原因>` | 不能 |
| Pocky 手动 | `s03-research` | 研究子 agent | 研究副本里的 `s03ft research / lab`、`freqtrade download-data` | 能：每格回测一个子 agent，最多 4 个并行 |
| 每周定时器 | `s03-review` | 复盘子 agent | 只读 inbox、写周报草稿，不执行命令 | 能：按类别派最多 4 个阅读子 agent |

主 agent 每次被唤醒的固定流程：读消息第一行的“任务类型” → 读 `/srv/s03-agent/roles/<角色>.md` 全文作为 `delegate_task` 的 context →
等子 agent 返回 → 汇总回复；子 agent 失败时如实报告，**不自己接手执行命令**。规则在 [`deploy/hermes/AGENTS.md`](deploy/hermes/AGENTS.md)，
角色模板在 [`deploy/hermes/roles/`](deploy/hermes/roles/)，Hermes 配置片段（子 agent 最多 4 个并行、2 层）在 [`deploy/hermes/config.s03.yaml`](deploy/hermes/config.s03.yaml)。

```bash
# 用你平时运行 Hermes 的账号执行（--agent-user 默认就是这个账号）；不覆盖已有密钥与配置
sudo bash deploy/install.sh [--with-news]
cp ~/.hermes/config.yaml ~/.hermes/config.yaml.bak   # 再把 /etc/s03/hermes-templates/config.s03.yaml 的几项追加进 ~/.hermes/config.yaml
hermes doctor
```

要知道的代价：Hermes 的子 agent 继承主 agent 的全部工具，也没有命令白名单，所以“角色分工”是规则，不是权限边界。
真正的边界是 sudoers、读不到 `/etc/s03`、命令黑名单、交易所端止损和总开关。详细步骤和与 OpenClaw 版的对比见 [`deploy/hermes/README.md`](deploy/hermes/README.md)。
这个账号原有的 sudo 权限会原样带给 agent：如果它能 sudo 任意命令，agent 就能绕过 sudoers、读到 `/etc/s03` 的密钥，安装时会打印警告。
要用 OpenClaw 的 4 个独立 agent（每个 agent 各自的权限），安装时加 `--agent openclaw`，见 [`OPENCLAW.md`](OPENCLAW.md)。

---

## 先看：三类设置——哪些固定、哪些你来定、哪些你来导入

框架把设置分成三类（v2.52，用户要求 2026-12-14）。

### 第一类：固定不变的框架（确认不变）

这些是框架对所有策略统一执行的规则，配置和策略都改不了；要改只能改框架代码，并重新走研究流程。

| 项 | 固定的规则 |
|---|---|
| 运行结构 | 信息层 → 策略层 → 风控层 → 交易层 → 监控与运维层（第 1 节）；回测、模拟盘、官方模拟盘、实盘用同一份代码 |
| 策略与框架的边界 | 策略只给信号、止损价和离场规则；定仓、杠杆、入场检查、止损单、离场兜底由框架做。策略不能覆盖 `advise_entry`、`custom_stake_amount`、`leverage`、`confirm_trade_entry`、`order_filled`、`custom_stoploss`、`adjust_trade_position`、`custom_exit`、`check_entry_timeout`、`bot_loop_start`、`bot_start` |
| 每笔都有止损 | 没有止损价、或止损在错误一侧的信号不开仓；止损距离超出允许范围不开仓（策略不能自己放宽） |
| 按风险定仓 | 仓位 = 权益 × 单笔风险 ÷（止损距离 + 成本）；单笔名义价值 ≤ 1 倍权益；杠杆按“强平距离 ≥ 倍数 × 止损距离”自动选，逐仓 |
| 入场检查顺序与失败处理 | 方向、新闻与宏观守卫、美股时段、止损距离、持仓数、同方向净敞口、总在险风险、总开关逐项检查；**检查本身出错、缺日线、缺止损信息一律拒绝入场** |
| 名额分配 | 同一时刻信号多于剩余名额时，按（`fw_priority`，当时 24 小时成交额，交易对名）分配，回测与实盘同一规则 |
| 止损执行 | 交易所端止损单；有持仓却没有止损单超过 `stop_missing_exit_sec` 秒市价离场；有部分成交、未撤完的入场单时拒绝一切新开仓 |
| 美股永续 | 交易所标为股票的合约按纽交所时段管理（休市不开新仓，除非你设了 `closed_entry_risk_scale`）；商品、外汇、非美股、未上市公司排除 |
| 资产类别参数 | 类别参数只能比框架**更严格**（风险更小、止损范围更窄、杠杆更低），放宽直接报错 |
| 研究与上线 | 上线判定只能用 `research verdict`；框架要求的最低压力方案（`cost2x`、`stopslip`）策略不能去掉；回测按当时的成交额和上市天数过滤；想法改为 `approved`、关闭 `dry_run` 只能由你本人操作 |

### 第二类：风控（你在允许范围内自己设定）

框架只规定**允许范围**（超出范围拒绝启动），不替你选具体数值：下表“当前默认”是示例值或按你给的条件推导的值，不代表适合你。数值怎么定见第 5 节，也可以让 agent 用 `fwresearch limits` 按你给的可接受最大回撤推导。

| 项 | 位置 | 当前默认 | 允许范围（程序校验） | 建议怎么定 |
|---|---|---|---|---|
| 单笔风险 `risk_per_trade` | 配置 `fw_limits` / 策略 | 框架无默认（必填）；MartinLukPullback 0.406% | 0 到 1 之间（权益比例） | 可接受最大回撤 ÷ 策略回测最大回撤（R） |
| 总在险风险 `max_open_risk` | 同上 | 框架无默认（必填）；MartinLukPullback 2.03% | 0 到 1 之间，且 ≥ 单笔风险 | 回测持仓峰值 × 单笔风险 |
| 弹性风险 `fw_risk_scaling` | 配置 / 策略 | 框架关闭；MartinLukPullback 开启，15% | `max_dd_pct` 0–100；各档回撤比例递增、缩放系数在 (0, 1] 且不增 | 最大回撤由你定 |
| 最大同时持仓数 `max_positions` | 配置 `fw_limits` | 加密货币 5、美股 5 | 不小于 0 的整数，或 `null`（不限） | 参考回测的同时持仓峰值 |
| 同方向净敞口 `max_net_exposure_r` | 配置 `fw_limits`；美股在类别 `params` 里单独设 | 加密货币 3.0；美股不计 | 正数，或 `null` 关闭；美股的值不能大于框架值 | 越小越分散 |
| 最长持仓 `max_hold_days` | 配置 `fw_limits` | 关闭 | 正数天数，或 `null` | 不短于回测里的最长持仓 |
| 止损距离范围 `stop_min_pct` / `stop_max_pct` | 策略 `framework_params`；类别只能收窄 | 0.8% / 3.0% | 下限 ≤ 上限 | 按策略的止损分布 |
| 单笔最大杠杆 / 强平距离倍数 | 策略 `framework_params`；类别只能更严 | 30（Pullback 50）/ 3.0 | 类别只能更低 / 更高 | 越低 / 越大越安全 |
| 成本预留 `round_trip_cost` / `funding_est` | 策略；类别只能更高 | 每边 0.08%；资金费按 10 天 | 类别只能更高 | 按你账户的实际费率 |
| 总开关 `fw_kill_switch` | 配置 | 关闭 | `daily_dd_pct` 0–100；`check_interval_s` 0–300 秒；`write_interval_s` 0–3600 秒 | 由你决定 |
| 按行情 / 波动缩小风险 | 配置 `fw_regime.params.*.risk_scale`、`fw_regime.vol.risk_scale` | 1.0（不缩放） | (0, 1]，只能减仓 | 有研究证据再改 |
| 美股休市开仓 `closed_entry_risk_scale` | 配置 `fw_asset_classes` | `null`（休市不开仓） | `null`，或 (0, 1] | 由你决定 |
| 交易方向、入场方式 | 配置 `fw_trade_direction` / `fw_pair_directions`、`fw_entry` | 多空都做；`auto` | 见第 9 节 | 按策略规格 |
| 回撤保护 `protections`、可用资金比例 | 配置 | 见第 2 节 | freqtrade 的取值规则 | 留出手续费与资金费余量 |
| 新闻驱动的实盘下单 `fw_news.live_orders` | 配置 | 关闭 | 只能由你打开 | 先看影子账本 |

### 第三类：选币与策略（你自己导入；不导入就用默认）

这一类框架不提供“正确答案”，完全由你导入；不导入时用下面的默认。默认策略**未经验证**。

| 项 | 不导入时的默认 | 怎么导入 | 会不会跟着策略换 |
|---|---|---|---|
| 交易策略 | `MartinLukPullback`（第 7 节） | 在 `user_data/strategies/` 放你的策略类，配置的 `strategy` 写类名（第 7 节“接入你的策略”）；或用策略路由 `fw_router` 按行情挂多个策略 | — |
| 交易对范围 | 所在交易所全部永续 + 流动性过滤（`pairlists`） | 改配置的 `pairlists`，或改为 `StaticPairList` 写固定列表 | **不会**：属于配置 |
| 选币 / 选股过滤 `fw_selection` | 框架关闭；策略可以自带默认（MartinLukML05 默认打开） | 在策略里覆盖 `selection_settings()` 写默认值（换策略自动跟着换）；或在配置写 `fw_selection`（优先于策略，对所有策略生效） | 写在策略里会；写在配置里不会 |
| 菜单外的选币方法（基本面、板块轮动、财报等） | 无 | 写进策略的 `populate_entry_trend()`，或给 `fw_selection` 加新规则（都要改代码） | 写在策略里会 |
| 策略参数（周期、入场、止损、离场、分批） | 策略文件里的原值 | 改策略文件；按行情改参数用 `fw_regime.params` | 会 |
| 行情判断的参考标的 | 加密货币看 BTC；美股看 `class_reference`（仓库的 OKX、Binance 配置为 QQQ 永续） | 配置 `fw_regime` | 不会 |
| 新闻来源 | Odaily + EQN（有文件时） | 第 6 节 | 不会 |

换策略时要同时检查第二类：策略可以自带风险默认值（`framework_params`、`risk_scaling`），没带就必须在配置的 `fw_limits` 填写，否则拒绝启动。

## 目录

0. [先看：三类设置——哪些固定、哪些你来定、哪些你来导入](#先看三类设置哪些固定哪些你来定哪些你来导入)
1. [运行方式：五层结构](#1-运行方式五层结构)
2. [当前默认设置一览](#2-当前默认设置一览)
3. [准备环境与本地试跑](#3-准备环境与本地试跑)
4. [配置文件清单](#4-配置文件清单)
5. [交易条件：建议你检查和填写的项](#5-交易条件建议你检查和填写的项)
6. [信息层](#6-信息层)
7. [策略层](#7-策略层)
8. [风控层](#8-风控层)
9. [交易层](#9-交易层)
10. [监控与运维层](#10-监控与运维层)
11. [研究流程：从想法到上线](#11-研究流程从想法到上线)
12. [命令速查](#12-命令速查)
13. [常见问题](#13-常见问题)
14. [文档地图](#14-文档地图)
15. [路线图：agent 代你交易](#15-路线图agent-代你交易)

---

## 1. 运行方式：五层结构

```mermaid
flowchart TB
  subgraph INFO[信息层]
    MD[行情：K 线、标记价、资金费、订单簿]
    NEWS[新闻：EQN 实时推送 + Odaily 每 5 分钟]
    EV[事件：币种利空 / 利好、交易所事件、宏观数据发布、个股事件]
    RG[行情状态：上涨 / 下跌 / 震荡（BTC 日线）]
  end
  subgraph STRAT[策略层]
    S[策略类：入场信号、止损价、最差入场价、下单方式、离场规则]
  end
  subgraph RISK[风控层 FrameworkStrategy]
    G[入场检查：方向、守卫、止损护栏、持仓名额、净敞口、总风险、总开关]
    SZ[定仓与杠杆：单笔风险、弹性风险、强平距离]
  end
  subgraph EXEC[交易层 freqtrade]
    O[下单：直接成交 / 挂单]
    SL[交易所端止损单、部分成交处理、离场]
  end
  subgraph OPS[监控与运维层]
    M[监控告警、版本与执行记录、对账、s03ft、agent（默认 Hermes）]
  end
  MD --> S
  NEWS --> EV --> S
  MD --> RG --> S
  RG -.->|可选：按状态限制方向| G
  EV --> G
  S -->|信号 + 入场计划| G --> SZ --> O --> SL
  SL --> M
  G --> M
```

| 层 | 做什么 | 主要代码 |
|---|---|---|
| **信息层** | 取行情；采集新闻并分类成事件（谁出事、利空还是利好、宏观数据何时发布），写进事件文件；按日线判断行情状态 | freqtrade 数据接口；`user_data/strategies/fw_regime.py`；`fwresearch/eqn.py`、`fwresearch/odaily.py`、`fwresearch/news_rules.py`、`fwresearch/news_events.py` |
| **策略层** | 根据行情和新闻数据给出信号；每个信号带上止损价、最差入场价、下单方式；决定离场 | `user_data/strategies/MartinLukPullback.py`（默认）、`MyStrategy.py`（空白模板）、`examples/strategies/` |
| **风控层** | 把信号变成“入场计划”随订单保存；下单前逐项检查；按风险定仓、选杠杆；成交后绑定止损 | `user_data/strategies/framework_base.py` 及 `fw_*.py` |
| **交易层** | freqtrade 下单、挂交易所端止损单、处理部分成交与撤单；连接回测、本机模拟、官方模拟盘或实盘 | freqtrade；`fw_entry.py`、`fw_venue.py`；`user_data/config*.json` |
| **监控与运维层** | 独立进程监控行情与机器人状态并告警；记录版本、计划、执行质量；对账；agent（默认 Hermes：主 agent 调度、角色子 agent 执行）通过 `s03ft` 运维 | `monitor/`、`s03ft/`、`deploy/` |

**一个信号从产生到平仓：**

1. 新 K 线收盘，或新闻事件到达（事件到达时不等下一根 K 线，约 5 秒内重新评估相关交易对）。
2. 策略在信号行写 `enter_long` / `enter_short`、`fw_stop`（绝对止损价），可选 `fw_entry_cap`、`fw_entry_price`、`fw_entry_mode`。
3. 风控层把这些写进 `enter_tag`（入场计划），随订单存进数据库；之后的定仓、杠杆、检查、止损都只读这份计划，重启也不丢。
4. 下单前检查：方向 → 总开关 → 新闻与宏观守卫 → 资产类别时段 → 止损护栏 → 持仓数与名额 → 同方向净敞口 → 总在险风险。任何一项出错都拒绝入场。
5. 按单笔风险（乘以弹性风险系数）定仓，按交易所的维持保证金分档选择满足“强平距离 ≥ 3 倍止损距离”的逐仓杠杆；下单价按最小价格单位取整到安全一侧。
6. 成交后按成交价复核止损并挂交易所端止损单；止损单缺失超过 60 秒就市价离场。
7. 离场：止损、策略离场规则（MartinLukPullback 是 3R 目标）、可选的最长持仓或总开关。
8. 每笔交易记下代码与参数哈希、完整计划、成交与滑点。监控进程独立告警。

**分工原则**：
- 交易决策只由策略和风控层完成；
- agent 只通过 `s03ft` 运维、研究、复盘；
- 实盘上线、恢复和改参只由你操作。模拟盘授权范围见第 10 节。

## 2. 当前默认设置一览

| 项 | 默认 | 标签 |
|---|---|---|
| 策略 | `MartinLukPullback`（1 小时周期，日线趋势过滤，回踩 20 小时均线入场，3R 目标） | 未经验证 |
| 交易所 / 市场 | Binance USDⓈ-M 永续，逐仓 | 用户设定 |
| 交易对 | 所有配置：所在交易所的全部永续（加密货币 + 美股永续），再经过流动性过滤：24 小时成交额 ≥ 500 万、上线 ≥ 30 天、买卖价差 ≤ 0.3%。官方模拟盘的流动性过滤改为“交易对体检” | 过滤阈值是示例值 |
| 美股永续 | 交易所标为股票的合约自动按美股规则管理（纽交所时段）；商品、外汇、非美股、未上市公司排除 | 用户设定 |
| 运行模式 | `dry_run = true`；启动后为 PAUSED（管理持仓、不开新仓），由你 `/start` | 用户设定 |
| 交易方向 | 多空都做 | 用户设定 |
| 单笔风险 / 总在险风险 | 0.406% / 2.03%（MartinLukPullback 自带：你设定的 15% 最大回撤 ÷ 测量回测最大回撤 36.95R，持仓峰值 5） | 用户设定 + 经数据验证（仅 4 个月样本） |
| 弹性风险 | 开启：已实现回撤达到 15% 的 33% / 50% / 67% 时，风险按 0.75 / 0.5 / 0.25 倍执行 | 分档是示例值 |
| 最大同时持仓数 | 加密货币 5 笔、美股永续 5 笔（含挂单；`fw_limits.max_positions`）；freqtrade 自己的上限保持不限 | 用户设定 |
| 同方向净敞口 | 加密货币按对 BTC 的 β 折算，同方向合计 ≤ 3 笔单笔风险（`fw_limits.max_net_exposure_r`） | 示例值 |
| 名额分配 | 同一时刻信号多于剩余名额时，按策略优先级（`fw_priority`）→ 当时 24 小时成交额分配，回测与实盘一致 | — |
| 最长持仓 | 关闭 | 用户设定 |
| 止损距离 | 0.8%–3%；交易所端止损单 | 示例值 |
| 杠杆 | 自动选择：强平距离 ≥ 3 倍止损距离；MartinLukPullback 上限 50 倍。单笔名义价值 ≤ 1 倍权益，多笔合计不设上限 | 示例值；合计不设上限为用户设定 |
| 入场方式 | `auto`：策略逐个信号选择直接成交 / 挂同侧最优价 / 挂指定价 | 用户设定 |
| 策略槽位 / 按行情改参数 | 关闭（v2.36，`fw_regime.slots` / `fw_regime.params`） | 用户设定 |
| 行情状态 | 只算不拦：每根 K 线带 `regime` 列（加密货币看 BTC 日线：EMA50 方向 + ADX(14) ≥ 20，连续 2 天确认）；按状态限制方向的开关 `fw_regime.gate` 关闭 | 参考 BTC、只算不拦：用户设定；指标阈值是示例值 |
| 波动状态（v2.46） | 只记录：参考标的日线 ATR(14)/收盘 在过去 365 天的百分位 ≥ 0.7 = 高波动，否则低波动；每笔入场计划记 `v=`，复盘按“行情 × 波动 × 方向”拆分。`fw_regime.vol.risk_scale` 默认 1.0（不缩放） | 指标阈值是示例值；不缩放：用户设定 |
| 市场广度（v2.49） | 只记录：同类别白名单里领先币占比 ≥ 30% 且落后 < 30% = 广度向上，反过来 = 广度向下，其余分化（少于 5 个为未知）；入场计划记 `b=`，复盘按“广度 × 方向”拆分。参与行情判断的开关 `fw_regime.breadth.combine` 关闭 | 指标阈值是示例值；只记录：用户设定 |
| 状态切换提醒（v2.46） | 开启（`fw_regime.notify`）：实盘 / dry-run 里参考标的的行情或波动变了，写 `user_data/logs/fw_regime_events.jsonl` 并发 freqtrade 消息；监控读这个文件转给 agent | 用户设定 |
| 关键告警自动暂停（v2.46） | `[auto_pause]`：`stop_missing`、`entry_partial_stuck` 出现时监控直接调 freqtrade 暂停新开仓（不平仓，恢复由你操作）；示例配置打开 | 用户设定 |
| 新闻守卫 | 开启（有新闻文件时）：利空拦做多、利好拦做空、交易所级事件（任何交易所）只拦做多 | 示例值（交易所级：用户设定） |
| 宏观数据守卫 | 开启：快讯确认的 CPI、非农、议息等发布前 120 分钟到后 60 分钟不开新仓 | 示例值 |
| 新闻驱动的实盘下单 | 关闭（实盘只写影子账本；模拟盘可下单） | 用户设定 |
| 总开关（当日回撤平仓） | 关闭；开启后按实时标记价计算浮亏，触发时撤掉入场挂单 | 用户设定 |
| 回撤保护 | 7 天内 6 次止损暂停 1 天；1 日回撤 2%、7 日回撤 4% 暂停；平仓后冷却 60 分钟 | 示例值 |
| Agent 权限（v2.54） | 默认关闭，档位 0 观察，档位 1 仅模拟盘切换，恢复单独授权（第 10 节） | 默认不启用 |

## 3. 准备环境与本地试跑

| 需要 | 版本 / 说明 | 必须？ |
|---|---|---|
| Linux（服务器按 Ubuntu / Debian 写）或 macOS | — | 是 |
| Python | 3.12 及以上 | 是 |
| freqtrade | 2026.11（`pip install -e ".[trade]"` 会安装） | 是 |
| 网络 | 能访问交易所 API。访问不了 Binance 时，本地试跑用 `user_data/config-test-okx.json`（OKX 公开数据） | 是 |
| 交易所 API Key | 只勾选“读取”和“合约交易”，**不开提现**，限制服务器 IP；dry-run 阶段不需要 | 上线时 |
| Hermes Agent（默认） | 你已经装好、能正常对话的 Hermes（用你平时的账号，不用另建） | 部署时 |
| OpenClaw（`--agent openclaw` 时） | 2026.10.8；需要 Node ≥ 24.22.1 或 ≥ 26.12.1 | 部署时 |

**密钥规则**：交易所 Key 只放在服务器上 root 0600 的 `/etc/s03/ft-trader.env`。不写进仓库，也不贴进任何聊天（包括发给 AI）。

```bash
git clone https://github.com/lepockyio-ops/Pockydetrader_V2.git Pockydetrader && cd Pockydetrader
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[trade,test]"                     # freqtrade 2026.11 与统一命令 s03ft
pytest -q                                          # 约 630 个测试；没有本地行情数据时少数回测测试会跳过

export S03_FT_CONFIG=user_data/config-test-okx.json   # OKX 公开数据，不需要账号
s03ft pairs freeze --config-file $S03_FT_CONFIG    # 全市场固定列表（回测与下载数据用；v2.51 起放宽成交额和上市天数，回测按当时的条件过滤）
export PAIRS=user_data/pairs/config-test-okx.static.json
freqtrade download-data -c $S03_FT_CONFIG -c $PAIRS --timeframes 1d 1h 1m --timerange 20250101- --trading-mode futures
s03ft doctor --research                            # 自检
freqtrade backtesting -c $S03_FT_CONFIG -c $PAIRS --strategy MartinLukPullback --timerange 20260801-   # 默认策略回测（结果不代表可交易）
```

## 4. 配置文件清单

| 文件 | 改什么 | 谁来改 |
|---|---|---|
| `user_data/config.json`（部署后是 `/etc/s03/ft-config.json`） | `strategy`、`fw_limits`、`fw_risk_scaling`、`pairlists`（全市场与流动性过滤）、`pair_blacklist`、`fw_trade_direction` / `fw_pair_directions`、`fw_entry`、`fw_news`、`fw_kill_switch`、`fw_asset_classes`、`max_open_trades`、`dry_run` | 你 |
| `user_data/strategies/<策略>.py` | 交易规则；`framework_params` 覆盖框架参数 | 你 |
| `user_data/config-sim-*.json` | 本机模拟与回测（Binance / OKX / Hyperliquid，只用公开行情） | 你 |
| `user_data/config-testnet-*.json` | 交易所官方模拟盘（Binance / OKX Demo Trading、Hyperliquid testnet） | 你 |
| `/etc/s03/ft-trader.env` | 交易所 API Key、freqtrade API 账号 | 只能是你 |
| `/etc/s03/testnet-<交易所>.env` 或 `~/.config/s03/testnet-<交易所>.env` | 官方模拟盘凭据，权限 600 | 只能是你 |
| `/etc/s03/heartbeat.env` | 外部心跳地址 | 你 |
| `monitor/monitor.toml`（由 `monitor.example.toml` 复制） | 告警阈值、行情来源 `venue`（默认跟 freqtrade 的交易所）、总要盯的交易对 `pairs`（持仓的交易对自动加入，v2.50） | 你 |
| Hermes 配置（把 `/etc/s03/hermes-templates/config.s03.yaml` 的几项追加进你的 `~/.hermes/config.yaml`）、`/etc/s03/hermes.env` | 模型、结果发到哪里 | 你 |
| OpenClaw 配置（`--agent openclaw` 时合并 `deploy/openclaw/openclaw.s03.json5`） | hooks token、模型 id | 你 |

**交易对范围**：配置的 `pairlists` 决定，freqtrade 运行时每 30–60 分钟重新计算。

| 想做的事 | 改哪里 |
|---|---|
| 排除某些交易对 | 加进 `exchange.pair_blacklist`（正则，整段匹配） |
| 调整流动性门槛 | `VolumePairList.min_value`（24 小时成交额）、`AgeFilter.min_days_listed`、`SpreadFilter.max_spread_ratio` |
| 只做加密货币 | 把 `fw_asset_classes.us_equity.auto_tradfi` 改为 `false`：交易所标为股票的合约没有归类，框架拒绝入场 |
| 只做固定几个交易对 | `pairlists` 改为 `[{"method": "StaticPairList"}]`，在 `exchange.pair_whitelist` 写交易对 |
| 回测、下载数据、研究 | 动态列表不能直接回测：先 `s03ft pairs freeze --config-file <配置>`，生成此刻的固定列表 `user_data/pairs/<配置名>.static.json`。研究矩阵自动附加它；手动回测和下载数据时加 `-c <这个文件>` |

**幸存者偏差**：v2.51 起冻结时默认**放宽**两个能按历史重现的条件（成交额下限设为 0、不按上市天数过滤），现在不活跃、过去可能活跃的币也收进列表；`--current` 保留旧行为（按此刻的条件冻结）。回测时框架再按**每个时点**的条件过滤：
- 过去 24 小时成交额不到下限、或上市不满 30 天的币，那段时间不开仓；成交额的算法与 freqtrade 的 VolumePairList 相同；
- 选币排名（`fw_selection`）和市场广度（`regime_breadth`）的成员池也按当天的条件，不满足的币当天不参与排名和计数（v2.51；以前成员池是整份冻结列表）；
- 上市日按本地日线的第一根推断；日线从数据起点就有的币，按“已上市足够久”处理；
- 上线判定报告（`research verdict`）新增“研究提示”一节，列出冻结时间、过滤条件和下面这些仍然存在的偏差（不改变判定）。

仍然消除不了的偏差：
- 已下架的币不在列表里，交易所接口也下载不到它们的历史（对做多偏乐观、对做空偏悲观）；
- 价差和价格精度没有历史数据，无法按当时重现。

研究结果里会记下列表的冻结时间、交易对数量和这些偏差。用不带这些条件的旧固定列表回测时，判定最高只给“证据不足”。

**维持保证金**：定仓选杠杆时先查交易所的真实保证金分档（实盘读交易所数据，回测读缓存的分档文件），查不到时才用估计值（主流币见 `framework_base.py` 的 `maint_margin_est`，其他按 2.5%）。

**价格过滤**：`PriceFilter`（`low_price_ratio` 0.002，示例值）排除一个最小价格单位就超过价格 0.2% 的币，这类币的止损和入场价很难精确控制。

## 5. 交易条件：建议你检查和填写的项

换策略或上线前逐项确认。框架不替你选风险偏好：“当前默认”是示例值或按你给的条件推导的值，不代表适合你。

| 条件 | 位置 | 当前默认 | 含义 | 怎么定 |
|---|---|---|---|---|
| 单笔风险 `risk_per_trade` | 配置 `fw_limits`，或策略 `framework_params` | 框架无默认；MartinLukPullback 0.406% | 一笔止损亏权益的比例；仓位 = 权益 × 单笔风险 ÷（止损距离 + 成本） | 可接受最大回撤 ÷ 策略回测最大回撤（R） |
| 总在险风险 `max_open_risk` | 同上 | 框架无默认；MartinLukPullback 2.03% | 全部持仓与挂单按止损合计最多亏多少 | ≥ 单笔风险；回测持仓峰值 × 单笔风险 |
| 弹性风险 `fw_risk_scaling` | 配置，或策略 `risk_scaling` | 框架关闭；MartinLukPullback 开启，最大回撤 15% | 回撤越深风险越小，收复后恢复 | `max_dd_pct` 由你定；`tiers` 可覆盖；`enabled: false` 关闭 |
| 最大同时持仓数 `max_positions` | 配置 `fw_limits`，或策略 `framework_params` | 加密货币 5、美股永续 5 | 每个资产类别最多同时持有几笔（含挂着的入场单）；交易对没有归入资产类别时算加密货币 | 例：`{"crypto": 8, "us_equity": 3}`；只写一类时另一类沿用默认；某一类写 `null` 表示不限 |
| 同方向净敞口 `max_net_exposure_r` | 配置 `fw_limits`，或策略 `framework_params` | 3.0 | 加密货币持仓按对 BTC 的 β（30 日日收益）折算，同方向合计风险最多相当于几笔单笔风险；新单只有在让净敞口超过上限并且变大时才被拒绝，对冲方向不受限。美股永续默认不计入；v2.51 起在 `fw_asset_classes.us_equity.params` 里单独写 `max_net_exposure_r`（不能大于框架值）时，按对 `fw_regime.class_reference`（例如 QQQ 永续）的 β 单独计算美股持仓，没有参考合约时 β 按 1 | 越小越分散、开仓越少；`null` 关闭；美股的上限由你决定 |
| 最长持仓 `max_hold_days` | 配置 `fw_limits` | 关闭 | 超过天数强制离场 | 不短于回测里的最长持仓 |
| 单笔最大杠杆 `max_position_leverage` | 策略 `framework_params` | 30（MartinLukPullback 50） | 逐仓保证金杠杆上限；只影响保证金和强平价 | 越低强平越远、占用保证金越多 |
| 强平距离倍数 `liq_to_stop_multiple` | 策略 `framework_params` | 3.0 | 强平价离入场价至少是止损距离的几倍 | 越大越安全、杠杆越低 |
| 止损距离范围 `stop_min_pct` / `stop_max_pct` | 策略 `framework_params` | 0.8% / 3.0% | 计划止损太近或太远就不开仓 | 按策略的止损分布定 |
| 成本 `round_trip_cost` / `funding_est` | 策略 `framework_params` | 每边手续费 0.05% + 滑点 0.03%；资金费按 10 天估 | 定仓时预留的成本 | 按你账户的实际费率 |
| 交易方向 | 配置 | 多空都做 | 允许的方向 | 按策略规格 |
| 入场方式 `fw_entry` | 配置 | `auto` | 见第 9 节 | 按策略 |
| 可用资金比例 `tradable_balance_ratio` | 配置 | 0.99 | freqtrade 能动用的余额 | 留出手续费与资金费余量 |
| 总开关 `fw_kill_switch` | 配置 | 关闭 | 当日回撤达到阈值全部平仓 | 由你决定 |

**方式一：自己填。** 在配置里写（`null` = 关闭或沿用策略默认）：

```json
"fw_limits": {"risk_per_trade": 0.004, "max_open_risk": 0.02, "max_hold_days": null,
              "max_positions": {"crypto": 5, "us_equity": 5}},
"fw_risk_scaling": {"enabled": true, "max_dd_pct": 15}
```

上面的数字只是写法示例，不是建议值。

**方式二：让 agent 按策略推导（`fwresearch limits`）。** 风险偏好仍由你给出：可接受的最大回撤。

1. 测量回测：用 `research/limits-measure.json` 让限制不起作用，测出策略本身的表现。这份文件不是建议值。
   ```bash
   freqtrade backtesting -c <配置> -c research/limits-measure.json --strategy <策略> --timerange <尽量长> --export trades
   ```
2. 推导：
   ```bash
   python -m fwresearch limits --backtest <结果 zip> --max-dd-pct <你的值> --out user_data/fw_limits.candidate.json
   ```
3. 工具输出同时持仓峰值（可参考它设持仓数上限）、止损距离分布、实际杠杆、持仓时长、最大回撤（R）、最长连亏，以及候选 `fw_limits`。
4. agent 只写候选文件。合并进配置前由你审核，并用候选值重新回测。

注意：实测项是“经数据验证（本次样本）”；历史最大回撤是下限，未来可能更大。

**MartinLukPullback 的测量结果**（OKX 五个币，2026-08-01 至 12-03；经数据验证，仅此样本。默认风险值就是按它推导的；交易对扩到全市场后同时持仓可能更多，建议用全市场的固定列表重新测量和推导）：

| 指标 | 值 |
|---|---|
| 交易笔数 | 224 |
| 最大回撤 | 36.95R |
| 最长连亏 | 19 笔 |
| 同时持仓峰值 | 5 笔 |
| 止损距离中位数 | 1.45% |
| 逐仓杠杆 | 中位 17 倍、最高 35 倍 |
| 最长持仓 | 16.1 天 |

同一样本的对比。这是样本内结果（参数就是用这段数据推导的），会偏乐观：

| 设置 | 收益 | 最大回撤 |
|---|---|---|
| 默认风险，弹性风险关闭 | +9.11%（185 笔） | 9.41% |
| 默认风险，弹性风险开启 | +5.23%（184 笔） | 8.63% |

上面两行含同方向净敞口上限（3 笔）。不设净敞口上限时是 224 笔：弹性风险关 +12.32% / 回撤 11.11%，开 +6.02% / 回撤 10.13%。

**杠杆风险。** 单笔名义价值 ≤ 1 倍权益；默认最多同时 10 笔（加密货币 5 + 美股 5），多笔合计可以超过权益，相当于可能使用杠杆。以下是模型推断：

- **强平**：止损单没挂上或跳空越过止损时，高倍逐仓可能直接强平，亏掉这笔的全部保证金。
- **资金费率**：名义价值越大，资金费越多；极端行情下可能远高于定仓时的预留。
- **滑点**：多笔同时止损时成交更差。
- **跳空**：周末、维护、美股永续开盘时价格可能越过止损，单笔亏损超过 1R。
- **流动性**：小币合约深度浅，可能被交易所限制为只减仓。
- **极端行情**：同涨同跌时多笔同时亏损。总在险风险封顶的前提是止损都按价成交，极端行情下这个前提不成立。

## 6. 信息层

### 行情

freqtrade 按策略周期取 K 线，另取日线（趋势过滤、净敞口的 β）、标记价和资金费。

### 行情状态（v2.35）

`user_data/strategies/fw_regime.py`。框架在策略的 `populate_entry_trend()` 之前给每个交易对的数据框加一列 `regime`：

| 值 | 状态 | 判定（参考标的已收盘日线；阈值都是示例值，未经数据验证） |
|---|---|---|
| 1 | 上涨 | 收盘 > EMA50，EMA50 比 5 天前高，ADX(14) ≥ 20 |
| -1 | 下跌 | 收盘 < EMA50，EMA50 比 5 天前低，ADX(14) ≥ 20 |
| 0 | 震荡 | 其余情况（趋势不够强，或价格与均线方向不一致） |
| NaN | 未知 | 日线不够（前 92 天）或取不到参考标的的日线 |

- **参考标的**：加密货币看同计价币的 BTC 永续（全市场方向，用户设定）；归入资产类别的交易对（美股永续）看它自己。
- **确认**：当天的判定连续 2 天相同才切换状态，避免在均线附近来回跳。
- **生效时间**：D 日的状态在 D 日日线收盘后才可用（与 freqtrade `merge_informative_pair` 同一规则），没有前视。
- **默认只算不拦**：策略可以读 `regime` 自己决定怎么用；框架不改任何信号。
- **可选的方向过滤**（用户设定，默认关闭）：

```json
"fw_regime": {
  "gate": true,
  "allow": {"up": ["long"], "down": ["short"], "range": ["long", "short"]},
  "unknown": "block"
}
```

打开后，不允许的方向的信号在生成时就被清掉（回测与实盘一致）；状态未知时 `block` 不开仓。打开 gate 或改任何阈值（`ema`、`slope_days`、`adx_period`、`adx_min`、`confirm_days`、`crypto_reference`）都改变了交易规则，回测对比时是一次新的研究尝试，要登记。取值无效时启动报错。
- **数据要求**：策略的 `startup_candle_count` 要 ≥ 93（回测时日线也按这个根数预加载），否则 `regime` 全是未知。

### 策略槽位与按行情改参数（v2.36）

用户设定（2026-12-11）：震荡一套策略、趋势一套策略；上涨和下跌逻辑相同，只改参数；震荡策略还没准备好，槽位空置。两项都默认关闭。

```json
"fw_regime": {
  "slots": {"up": "trend", "down": "trend", "range": null},
  "params": {
    "enabled": true,
    "unknown": "base",
    "up":   {"strategy": {"target_r": 4.0}},
    "down": {"strategy": {"target_r": 2.5}, "risk_scale": 0.75}
  }
}
```

（数字只是写法示例，不是建议值。）

| 项 | 规则 |
|---|---|
| 槽位 `slots` | 每种状态由哪个槽位的策略开新仓；`null` = 空置，不开新仓。策略用类属性 `regime_slot` 声明自己的槽位（MartinLukPullback = `trend`）。没写的状态按空置处理；状态未知按 `fw_regime.unknown`（默认 block） |
| 已有持仓 | 进入震荡（或换槽位）后照常管理，按开仓时的止盈止损走完，不会被平掉（用户选择） |
| 参数 `params` | 只接受 `up`、`down`（震荡不调参数）。`strategy` 里只能写策略 `regime_params` 声明过的参数，类型和范围不对启动报错；`risk_scale` 在 (0, 1] 之间，只能减仓 |
| 入场参数 | 按信号那根 K 线的状态取值（MartinLukPullback：`support_period`、`stop_period`、`pullback_tol`） |
| 离场参数和仓位 | 按开仓时的状态取值，持仓期间不变（MartinLukPullback：`target_r`、`exit_mode`；框架：`risk_scale`）。开仓时的状态写在入场计划 `g=`（u / d / r / ? 未知）里 |
| 状态未知 | `params.unknown`：`base` 用原值（默认）/ `skip` 不开仓 |
| `exit_mode` 与 `luk_exit` | 只能设一处，同时设启动报错 |
| 复盘 | 每笔交易的入场计划都记 `g=`（不论开关）；按开仓时的“行情 × 方向”拆分：`s03ft metrics`（`by_regime`，笔数、胜率、每笔 R、盈亏）、研究矩阵逐笔表、组合回测结果（`by_regime`，v2.38；R 未知的不计入平均 R，v2.36 以前的交易归入 unrecorded） |
| 单币趋势（v2.39） | 两级趋势：市场级看上面的 `regime`，单币级 `fw_regime.asset`（日线 收盘 > EMA50 > EMA150 = 领先，反之落后，其余中性；50 / 150 是示例值）。每笔入场计划记 `a=`，复盘按“分桶 × 方向”拆分（`by_asset`）。只记录，不拦信号 |
| 波动状态（v2.46） | `fw_regime.vol`：`{"atr": 14, "lookback": 365, "high_pct": 0.7, "risk_scale": {"high": 1.0, "low": 1.0}}`（示例值）。参考标的同 `regime`，每根 K 线带 `regime_vol` 列（1 高 / 0 低 / NaN 未知），百分位用中位秩（波动一直不变时约 0.5，不算高）。日线不够 lookback + atr 根时为未知，只影响记录。入场计划记 `v=`（h / l / ?），复盘 `by_vol`（`s03ft metrics`、组合回测结果）。`risk_scale` 在 (0, 1] 之间，按开仓时的波动缩小单笔风险，和 `params` 的 `risk_scale` 相乘。不按波动切换策略 |
| 资产类别参考（v2.46） | `fw_regime.class_reference`：`{"us_equity": "QQQ/USDT:USDT"}` 时美股永续的行情和波动看 QQQ 永续（OKX `QQQ-USDT-SWAP`），不看个股自己；没写的类别仍看自己，默认 `{}`。仓库里的 OKX 配置（sim / test / testnet）和 Binance 配置（sim / testnet，v2.48）已设成看 QQQ 永续（用户决定 2026-12-12），Hyperliquid 配置不设；美股合约靠 `us_equity.auto_tradfi` 按交易所的 TradFi 标记自动归类；你服务器上的 `/etc/s03/ft-config.json` 要自己加这一项。参考合约的日线框架自动订阅。注意：OKX 的 `SPX-USDT-SWAP` 是 SPX6900 meme 币，不是标普 500 |
| 市场广度（v2.49） | `fw_regime.breadth`：`{"long_min": 0.3, "short_min": 0.3, "min_universe": 5, "combine": false}`（示例值）。范围是白名单里和这个交易对同一类别（加密货币 / 美股永续）的交易对，单币分桶用 `fw_regime.asset` 的定义。每根 K 线带 `regime_breadth` 列（1 广度向上 / 0 分化 / -1 广度向下 / NaN 未知），入场计划记 `b=`（u / m / d / ?），复盘 `by_breadth`（`s03ft metrics`、组合回测结果）。`combine: true` 时广度参与行情状态：BTC 上涨但广度不是向上、或下跌但广度不是向下 → 改判为震荡，会改变槽位、gate 和按行情改参数的结果；广度未知时不改判。同一类别、同一批成员每天只算一次。注意：白名单是动态的（VolumePairList），回测用的是固定名单，两者的广度不完全可比 |
| 状态切换提醒（v2.46） | `fw_regime.notify`（默认 true）：实盘 / dry-run 里参考标的最新已收盘日线的状态（方向或波动）和上次不同，写一行 JSON 到 `user_data/logs/fw_regime_events.jsonl` 并调用 freqtrade 的消息（配了 Telegram 时收到）。启动后第一次不算切换；回测不写。监控 `regime_events_file` 指向这个文件时转给 agent（warning，`regime_change`） |
| 选股 / 选币（v2.39） | `fw_selection`（原 `luk_selection`）由框架对所有策略统一调用，默认关闭（MartinLukML05 默认打开）；规则和示例值见 `docs/REFERENCE.md`。对比用 `-c examples/configs/fw_selection_on.json` |

回测对比：主配置不变，开启版多叠加一份 `-c examples/configs/regime_params_luk.json`（先改成你登记过的值）。每改一组值都是一次新的研究尝试，要登记。

策略路由（v2.40）：`--strategy FwRouter` 在同一个机器人里按状态切换子策略。配置 `fw_router` 写“槽位 → 子策略类名”（默认 `{"trend": "MartinLukPullback", "range": null}`，震荡空置，用户设定 2026-12-11）。每根 K 线只用当前状态槽位的子策略的信号；入场计划记子策略名 `k=`；离场、分批止盈交回开仓的子策略；止损、仓位、总在险风险、名额由框架统一算。子策略要声明 `regime_slot`，周期必须与路由相同（第一版不做跨周期，所以 5 分钟的 MartinLukML05 还不能挂）。只挂 Pullback 时与单独运行 Pullback 逐笔相同（OKX BTC / ETH / SOL 1h，2025-06-01 起，420 笔，已核验）。回测对比：`--strategy FwRouter -c examples/configs/router_trend_only.json`。不用路由时一个机器人仍只跑一个策略，行为不变。

### 新闻来源

| 来源 | 接入方式 | 费用 / 密钥 | 用途 |
|---|---|---|---|
| [方程式新闻 EQN](https://eqn.news/api-docs) | WebSocket 推送（主频道）+ REST 每 5 秒轮询全部频道（`s03-news-eqn` 常驻服务） | 免费、不需要密钥；全部公开接口合计每 10 秒 30 次 | 实时事件：快讯、交易所公告、币种标签 |
| [Odaily](https://www.odaily.news/) | 公开快讯接口，每 5 分钟（`s03-news.timer`） | 免费 | 周期采集；历史可回填到 2018 年 |

BlockBeats 已在 v2.41 删除（付费接口，已停用；用户决定 2026-12-11）。存档里以前的 BlockBeats 快讯照常读取。

EQN 的正文是自动抓取和机器翻译，可能不准确。EQN 没有公开的使用条款，是否允许自动交易用途未知。

### 事件分类

快讯按句子分类成事件，写进事件文件：EQN 写 `news_events.json`，Odaily 写 `news_blocks.json`。

| 事件 | 判定 | 方向倾向 |
|---|---|---|
| 币种事件 | 被盗、下架、执法、暂停提现、脱锚、宕机、大额解锁；上新 | 前七类利空；上新利好 |
| 归属方式 | `rule`：规则判定币种是主语（BTC、ETH、SOL、BNB、HYPE）；`tag`：EQN 的币种标签加同一句里的风险词，覆盖 DeFi 项目代币 | 主流币和稳定币不按标签归属；一条标了 3 个以上币时不归属 |
| 交易所事件 | 交易所被盗、暂停提现、宕机等 | 不论哪个交易所（含本交易所），当作全市场利空：拦全部币种的新开多单，空单照常（v2.32，用户设定） |
| 宏观数据发布 | 美国 CPI、PPI、非农 / 失业率、议息 / 利率决议、PCE、GDP、鲍威尔讲话。识别两种快讯：①带发布时间的预告（北京时间或美东 / UTC），②已公布的数据（“录得…前值…预期”“宣布维持利率”） | 不分方向 |

关于宏观数据识别：
- 先预告、后公布的同一事件合并为一个。
- 概率、预测、评论、“公布前”、公布后几小时的回顾报道都不算。
- 实测（Odaily 2026-11-29 至 12-05 的 1500 条快讯，仅此样本）：只识别出 12-04 13:30 UTC 的非农一个事件；同周约 60 条美联储相关评论都没有触发。这一周没有带时间的预告，所以公布前没有拦截。

所有类别、时长、关键词规则都是示例值。改规则前后都要用 `news replay` 检查误报。

v2.37 删除了官方事件日历（美联储、BLS、BEA），宏观事件只由上面的新闻宏观守卫处理。

### 资产类别事件

美股永续的财报日历由 `s03-equity-events`（`monitor/equity_events.py`，Nasdaq 公开日历）生成，框架按环境变量 `S03_EQUITY_EVENTS_FILE` 读取；也可以在资产类别的 `events_file` 里直接写路径（见第 8 节）。回测要先回填：`s03ft equity-events build --out user_data/equity_events.json --since <回测起点>`，再设 `S03_EQUITY_EVENTS_FILE`。

## 7. 策略层

### 默认策略：MartinLukPullback

`user_data/strategies/MartinLukPullback.py`。它是对公开交易思路的近似，不是原作者的系统，**未通过研究判定**。审查结论见 `docs/REFERENCE.md`。

| 项 | 规则（策略原有的值，未经验证） |
|---|---|
| 周期 | 1 小时；日线 50 日均线做趋势过滤 |
| 做多 | 日线收盘在上升的 50 日均线之上；上一根回踩 20 小时均线（最低价 ≤ 均线、收盘 ≤ 均线 × 1.005）；本根收盘站回均线、高于上一根最高价、收阳 |
| 做空 | 上面的镜像 |
| 止损 | 最近 4 根最低价 × 0.999（空单：最高价 × 1.001） |
| 最差入场价 | 收盘 × 1.001（空单 × 0.999） |
| 离场 | 3R 目标；其余由框架负责 |
| 风险 | 单笔 0.406%、总在险 2.03%、弹性风险开启（见第 5 节） |

### 接入你的策略

1. 填 `docs/STRATEGY_TEMPLATE.md`（适用市场、入场、止损、仓位、离场、失效条件、想法 id）。
2. 从 `MyStrategy.py`（空白模板）或 `MartinLukPullback.py` 开始改：
   - 设 `timeframe`；
   - 在 `populate_entry_trend()` 写 `enter_long` / `enter_short` 和 `fw_stop`（多单止损在下方、空单在上方）；
   - 按需写 `fw_entry_cap`（最差入场价）、`fw_entry_price`（挂单价）、`fw_entry_mode`（`taker` / `maker` / `limit`）、`fw_priority`（名额不够时的优先级，越大越优先，默认 0）；
   - 按需实现 `take_profit_legs()`（分批止盈）和 `strategy_exit()`（自定义离场）；
   - 空白模板要删掉 `is_template = True`；类名、文件名与配置的 `strategy` 保持一致。
3. 没有在策略里写风险默认值时，必须在配置的 `fw_limits` 填写单笔与总在险风险，否则拒绝启动。可以用 `fwresearch limits` 推导（第 5 节）。
4. 运行 `pytest -q` → `s03ft research g0`（前视偏差）→ 研究流程（第 11 节）。

策略不要覆盖框架回调：`advise_entry`、`custom_stake_amount`、`leverage`、`confirm_trade_entry`、`order_filled`、`custom_stoploss`、`adjust_trade_position`、`custom_exit`、`check_entry_timeout`、`bot_loop_start`、`bot_start`。接口说明见 `docs/FRAMEWORK.md`。

### 用新闻做信号

策略声明 `uses_news = True` 后，数据框多出以下列：

| 列 | 含义 |
|---|---|
| `news_bias` | -1 利空 / +1 利好 / 0 |
| `news_category` | 事件类别 |
| `news_event_id` | 事件编号 |
| `news_attribution` | `rule` / `tag` |
| `news_age_s` | 收到事件后经过的秒数 |
| `news_venue_risk` | 1 = 交易所级事件生效中 |
| `news_macro` | 1 = 在宏观发布窗口内 |

规则：
- 做不做、哪个方向、止损放哪，都由策略决定。要按事件下单，就把 `news_event_id` 写进 `fw_news_ev` 列。
- 同一事件在同一交易对只开一次。
- 事件收到超过 300 秒、或新闻自带发布时间早于 900 秒，不算新事件（示例值）。
- 实盘默认不下新闻单，只写影子账本 `user_data/news_shadow.jsonl`。研究判定通过后由你设 `"fw_news": {"live_orders": true}`。dry-run 和官方模拟盘可以下单。
- 回测需要事件历史（`python -m fwresearch news history`，再设 `S03_NEWS_EVENTS_HISTORY`）。

示例：`examples/strategies/NewsEventExample.py`（被盗 / 脱锚 / 下架做空，只验证接口）。

新闻交易的特有风险（模型推断）：
- 新闻发出时价格多半已经反应；
- 标签归属可能出错；
- 小币流动性差；
- 做空可能遇到轧空和资金费飙升；
- 资金追回的消息会让价格快速反弹。

## 8. 风控层

框架类 `FrameworkStrategy`（`framework_base.py`）。只要策略不覆盖框架回调，以下风控对任何策略都生效。

**入场检查**（下单前按顺序执行；检查本身出错一律拒绝入场）：

| 检查 | 规则 |
|---|---|
| 风险限制已设定 | 单笔与总在险风险必须有值（策略默认或配置 `fw_limits`） |
| 总开关 | 已触发时拒绝一切新开仓 |
| 官方模拟盘守卫 | 标了 `fw_testnet_only` 的配置，实际接口只要有一个不是测试环境就拒绝 |
| 交易方向 | `fw_trade_direction`（both / long / short）、`fw_pair_directions` 按交易对覆盖；不允许的信号在生成时就被清掉 |
| 下单价边界 | 下单价越过计划的最差入场价（或挂单价）时拒绝；freqtrade 实盘会把价格夹到对手价 ± 5% 以内 |
| 挂单无订单簿 | `maker` 方式拿不到订单簿时拒绝（不悄悄改成直接成交） |
| 宏观数据守卫 | 发布窗口内拒绝全部方向 |
| 资产类别 | 美股永续开盘、收盘前后的缓冲，财报等个股事件前后拒绝（休市时段的财报延续到下次开盘缓冲结束）；休市按 `closed_entry_risk_scale` 与 `closed_gap_floor_pct` 缩小仓位（风险系数为 null 时拒绝） |
| 新闻守卫 | 利空拦做多、利好拦做空、交易所级事件（任何交易所）只拦做多 |
| 止损护栏 | 按下单价计算的止损距离必须在 0.8%–3% |
| 未完成的部分成交 | 有部分成交、还没撤完的入场单时拒绝一切新开仓 |
| 回撤保护 | 框架止损计数（含交易所止损和框架离场）达到上限时暂停 |
| 持仓数上限与名额 | 同一资产类别（加密货币 / 美股永续）已有持仓和挂单达到上限时拒绝。同一根 K 线上同类信号多于剩余名额时，名额按（策略优先级 `fw_priority`，当时 24 小时成交额，交易对名）从高到低分配，排在后面的拒绝。回测与实盘同一规则，与交易对的处理顺序无关；排在前面的信号如果被其他检查拒绝，这根 K 线的名额就空着 |
| 同方向净敞口 | 加密货币：Σ 方向 × β（对 BTC）× 风险 ÷ 单笔风险金额 超过 `max_net_exposure_r` 且比原来更大时拒绝；美股永续在类别里单独设了上限时同样计算，β 对 `class_reference`（v2.51） |
| 总在险风险 | 已有持仓与挂单的止损风险 + 新单 ≤ 权益 × 总在险风险 × 弹性系数 |

**定仓与杠杆**：
- 名义价值 = 权益 × 单笔风险 × 弹性系数 ÷（止损距离 + 往返成本 + 资金费预留），且 ≤ 1 倍权益；
- 逐仓杠杆取满足“强平距离 ≥ 3 倍止损距离”的最大整数，不超过 `max_position_leverage` 和交易所上限；维持保证金率用交易所的真实分档（查不到时用估计值）；
- 下单价按交易所最小价格单位取整到安全一侧（多单向下、空单向上），入场检查按取整后的价格核对最差入场价。

**弹性风险**：
- 按已平仓交易的盈亏曲线算已实现回撤（数据库记录，重启不丢；不含持仓浮亏），按分档缩放单笔与总在险风险；
- 累计盈亏与最高点按平仓笔数缓存，有新的平仓才重新读取，不拖慢主循环；
- 回撤收复后自动恢复；
- 每笔开仓时的系数记在交易记录 `fw_risk_scale`。

**成交后**：
- 按成交价复核止损：止损必须在成交价正确的一侧、距离不超过上限、实际风险不超过预算，否则立即市价离场（`fw_invalid_stop`）。
- 成交价更优、距离跌破下限时按 `better_fill_policy` 处理（默认放宽到下限）。
- 按实际名义价值的保证金分档复核强平距离；分档比预估更高、强平距离不到 3 倍止损距离时，立即离场（`fw_invalid_stop:liq_too_close`）。

**总开关（可选，默认关闭）**：

```json
"fw_kill_switch": {"enabled": true, "daily_dd_pct": 3.0, "state_file": "fw_kill.json", "check_interval_s": 15, "write_interval_s": 60}
```

- 当日（UTC）权益回撤达到阈值时，全部持仓以 `fw_kill` 市价离场，撤掉所有入场挂单，拒绝新开仓。
- 浮亏按实时价计算（标记价 → 最新成交价，都取不到时才用最后一根收盘价并告警），每 `check_interval_s` 秒检查一次（默认 15，示例值；v2.51 以前是每轮约 5 秒）。取行情是一次批量请求，在 Binance 上是全市场 24 小时行情（权重高），所以不再每轮都取；代价是回撤最多晚 15 秒被发现。
- 状态文件只在换日、触发、或距上次写入超过 `write_interval_s` 秒（默认 60）时写。
- 状态写在 `user_data/fw_kill.json`，重启后仍生效；只能由你删除这个文件来解除。
- 上面的 3.0、15、60 是写法示例。

**回撤保护**：
- 7 天内 6 次止损类离场暂停 1 天；
- 1 日权益回撤 2%、7 日回撤 4% 暂停；
- 每次平仓后冷却 60 分钟。

以上都是示例值，修改要改框架的 `protections`。

**美股永续（资产类别，所有配置默认启用）**：交易所的股票永续（Binance TradFi、OKX 股票永续、Bitget RWA、Hyperliquid HIP-3）自动归到 `us_equity`。
- 时段：按 NYSE 日历；开盘前后、收盘前后各 15 分钟不开仓（示例值）。
- 休市（盘后、周末、节假日）：可以开仓，单笔风险 × 0.5（`closed_entry_risk_scale`，用户设定），定仓用的距离至少按 3% 的开盘跳空算（`closed_gap_floor_pct`，用户设定）：止损 1% 时，休市仓位约为平时的 17%。改成 `null` 则休市不开仓。休市时标的股票不交易，合约价格可能在开盘时跳空，跳空超过 3% 时亏损仍可能超过预算。
- 平仓：可选收盘前平仓、长假前平仓（与休市开仓冲突，二选一，配置检查会报错）。
- 财报：`s03-equity-events` 每天从 Nasdaq 公开财报日历（无需 Key）生成 `equity_events.json`。财报前 24 小时到财报后 1 小时不开新仓，持仓在财报前平掉（示例值，`event_before_min` / `event_after_min` / `flat_before_event`）。财报发生在休市时段（盘前、盘后）时，禁止开仓一直延续到下次开盘缓冲结束。盘前财报按 08:00 美东、盘后按 16:00 美东；时间未知时两个都算。
- 财报文件缺失或过期时不拦开仓（`events_required: false`），`s03ft status` / 每日报告会提示。近 3 个交易日抓取失败或失败超过 5 天时，文件不刷新生成时间，过期检查照常生效；个别远期日期失败只记录。要求必须有文件才交易，改为 `true`。
- 快照：服务每天另存一份压缩快照（`/var/lib/s03-events/equity_snapshots`）。积累一段时间后，`s03ft equity-events pit --out <文件>` 合成按当时可见的财报历史，回测用它没有前视（财报改期也按当时的日期）。
- 杠杆 ETF 等代码按自己的代码匹配财报；要按标的匹配，在 `event_aliases` 里写，例如 `{"AMDL": "AMD"}`。
- 持仓数：美股永续单独计数，默认最多 5 笔。
- 参数：类别参数只能比框架更严格。
- 排除：商品、外汇、非美股、未上市公司在默认排除名单里，交易所标为股票却没有归类的合约一律拒绝入场。

细节见 `fw_assets.py` 和 `docs/REFERENCE.md`。

## 9. 交易层

### 运行环境

| 环境 | 配置 | 订单去向 | 用途 |
|---|---|---|---|
| 回测 | 任意配置 + `freqtrade backtesting` | 不下单 | 研究；默认 1 分钟撮合明细 |
| 本机模拟 | `config-sim-binance/okx/hyperliquid.json`（`s03ft sim`） | freqtrade 本机撮合，只用公开行情；实盘模式下拒绝启动 | 检验信号与流程 |
| 官方模拟盘 | `config-testnet-*.json`（`s03ft testnet`） | 交易所测试环境，虚拟资金 | 检验下单、止损单、撤单、部分成交 |
| dry-run | `config.json`（默认） | freqtrade 模拟成交 | 上线前演练（≥ 4 周） |
| 实盘 | `config.json` 改 `dry_run: false`（只能由你操作） | 交易所 | 小额起步 |

### 入场方式 `fw_entry`

| 方式 | 挂单价格（做多为例） | 等待（示例值） |
|---|---|---|
| `taker` | 对手价（卖一） | 3 分钟 |
| `maker` | 同侧最优价（买一） | 60 分钟 |
| `limit` | 策略写的 `fw_entry_price`；比卖一还高时按卖一 | 60 分钟 |

```json
"fw_entry": {"mode": "auto", "max_wait_min": 60, "taker_wait_min": 3, "cancel_on_opposite_signal": true, "limit_fallback": "skip"},
"unfilledtimeout": {"entry": 60, "exit": 10, "exit_timeout_count": 0, "unit": "minutes"}
```

- **选择方式**：`auto` 时策略逐个信号选；没写时，有挂单价就用 limit，否则直接成交。把 `mode` 设成某一种就只用那一种。
- **撤单条件**：挂单期间出现以下情况就撤单：
  - 部分成交（撤剩余，已成交部分马上挂止损）；
  - 挂满等待时间；
  - 价格先穿过计划止损；
  - 出现反向信号；
  - 入场检查会拒绝的情况。
- **只挂 maker 单**：设 `"order_time_in_force": {"entry": "PO"}`，在接入的交易所里只有 Binance 可用，并且只能配锁定的 maker / limit 方式。
- **回测会高估挂单成交**，所以研究流程把成交压力 `fillthru` 列为挂单策略的必需项。

### 止损与离场

- **交易所端止损单**（按绝对价格）。实盘开着交易所端止损时，交易所上没有挂着的止损单就不算止损生效：
  - 价格穿过框架止损：立即市价离场；
  - 止损单缺失超过 60 秒：以 `fw_no_exchange_stop` 市价离场（示例值）。
- **止损单类型**：Hyperliquid 用限价止损（交易所限制），其他用市价止损。
- **分批止盈**：用市价减仓（`take_profit_legs`）。freqtrade 每笔交易同一时刻只能有一张离场挂单和一张止损单，所以不支持多段止盈同时挂在交易所。

### 交易所

| 交易所 | 本机模拟 | 官方模拟盘 | 说明 |
|---|---|---|---|
| Binance USDⓈ-M | ✓ | Demo Trading | 本环境访问受限（451），下单流程未实测 |
| OKX | ✓ | Demo Trading（请求头切换） | 含股票永续 |
| Hyperliquid | ✓ | testnet | USDC 结算；交易所端止损只支持限价；K 线只能取最近 5000 根 |

Bybit、Bitget、Gate 的模拟盘配置在 v2.41 删除（用户决定 2026-12-11）。其他交易所要接入时，参照 OKX 的配置和 `fw_venue.RULES` 加规则并补测试。

交易对：所有配置都是全市场加流动性过滤（24 小时成交额 ≥ 500 万、上线 ≥ 30 天、价差 ≤ 0.3%，示例值；Hyperliquid 没有买卖价，不用价差过滤）。回测前用 `s03ft pairs freeze`（或模拟配置的 `s03ft sim pairs`）存成固定列表；现在满足条件的币拿去回测过去，有幸存者偏差。官方模拟盘的成交量是模拟出来的，按成交额过滤没有意义，改用下面的交易对体检。

### 官方模拟盘

1. **准备凭据**（只由你本人操作，不要贴进对话）：在各交易所的模拟环境里单独创建 API Key。Hyperliquid 用测试网地址 + API 钱包私钥，不要用主钱包。
2. **复制模板**：`cp deploy/testnet-<交易所>.env.example ~/.config/s03/testnet-<交易所>.env && chmod 600 …`，然后填写。
3. **运行**：
   ```bash
   s03ft testnet check --exchange hyperliquid --online   # 配置、凭据文件（只报变量名）、实际接口地址
   s03ft testnet pairs --exchange hyperliquid            # 交易对体检，生成固定白名单（不需要凭据，建议每天一次）
   s03ft testnet run   --exchange hyperliquid            # 前台运行；默认用体检过的白名单（--dynamic 改用动态列表）
   s03ft testnet reconcile --exchange hyperliquid        # 只读对账；停机后、恢复运行前各跑一次
   ```

**交易对体检**：测试网的成交量与主网不同，按测试网成交量选出的列表会混进大量停滞市场，freqtrade 会对它们反复记“Outdated history”警告。体检只保留可交易、计价币一致、不在黑名单、最近有新鲜 K 线且有成交的交易对。实测 Hyperliquid testnet（2026-12-05）：231 个永续市场中可用 97 个，56 个不可交易，59 个行情停滞，19 个没有 K 线。

**对账**：只读对比交易所的持仓、挂单（含条件单）与 freqtrade 数据库，列出以下差异：
- 残单；
- 数据库有、交易所没有的交易或订单；
- 数量不一致；
- 有持仓却没有交易所端止损单。

它不撤单、不下单、不改数据库，凭据不打印。

**安全设计**：
- 配置里不写凭据；凭据文件权限必须是 600，只接受该交易所需要的变量；运行时清掉外部的 `FREQTRADE__*` 环境变量。
- `fw_testnet_only`：启动和每次入场前核对 freqtrade 实际建好的接口对象，只要有一个地址不是测试环境，或开了 WebSocket，就拒绝。OKX 另查模拟盘请求头开关。
- 每个交易所用单独的数据库。

**限制**：测试环境是独立市场，价格与成交量和主网不同，适合检验执行流程，不适合评估收益。各交易所的下单流程都没有用真实凭据实测过。

## 10. 监控与运维层

### 监控告警

`s03-ft-monitor` 是独立进程。v2.50 起（全量审核 A10，用户决定 2026-12-13）：

- **行情跟着交易所走**：`venue = "auto"`（默认）时按 freqtrade 当前的交易所取行情，支持 Binance USDⓈ-M 和 OKX 永续；参考价（`ref_deviation`）取另一家。其他交易所照旧按 Binance 取，并在日志里报错。仓库默认配置仍是 Binance。
- **连接换代**（v2.51）：重连时换代和登记连接在同一把锁里，旧一代的连接不会漏关，旧连接关闭前收到的消息丢弃。
- **自动盯持仓**：`follow_positions = true`（默认）时，配置里的 `pairs` 加上 freqtrade 当前所有持仓的交易对一起监控，持仓变了自动预热、重新订阅。v2.50 以前只盯 `pairs` 里写死的 5 个币，其他持仓的“接近止损”、急涨急跌等价格类告警不会触发（`stop_missing` 等看 freqtrade 状态的告警不受影响）。

告警规则：

| 规则 | 含义 |
|---|---|
| `shock_1m` / `range_15m` | 1 分钟急涨急跌、15 分钟振幅异常 |
| `near_stop` | 价格接近止损 |
| `stop_missing` | 持仓没有止损单，持续 60 秒以上（`stop_missing_grace_s`，v2.48 由 20 秒放宽，用户设定） |
| `entry_partial_stuck` | 部分成交的入场单长时间撤不掉（critical） |
| `bot_stopped` | 机器人 STOPPED 且有持仓（critical） |
| `ft_status_stale` / `feed_stale` | freqtrade 状态或行情不再更新 |
| `news_guard_stale` | 新闻文件停更（周期采集 30 分钟，EQN 2 分钟） |
| `funding_extreme` / `ref_deviation` | 资金费异常、价格与参考价偏离 |
| `regime_change` | 行情状态切换（v2.46，读 `regime_events_file`，warning） |

关键告警自动暂停（v2.46，`[auto_pause]`）：`rules` 里的告警（默认 `stop_missing`、`entry_partial_stuck`）出现时，监控自己调用 freqtrade 的 `stopentry` 暂停新开仓，不等 agent；同一类告警 `cooldown_s`（3600 秒）内只调用一次。持仓、交易所端止损、离场照常，实盘恢复只能由你执行 `/start`。告警里会带上“监控已自动暂停新开仓”，日志记 `auto_pause`。

critical 告警总是转给 agent（Hermes 走告警队列 `[agent_spool]`，OpenClaw 走 `[openclaw]`）；其余按每小时上限转发。

### 记录

- **启动日志**：代码文件哈希、最终生效参数及其哈希、风险设置来源。
- **每笔交易的 custom data**：

  | 字段 | 内容 |
  |---|---|
  | `fw_version` | 代码 / 参数哈希 |
  | `fw_plan` | 完整计划、下单方式、生效的风险参数 |
  | `fw_risk_scale` | 开仓时的弹性风险系数 |
  | `exec_entry` / `exec_exit` | 信号价、下单价、成交价、止损价、滑点 |
  | `fw_news_event` | 触发这一笔的新闻事件 |

- **执行记录文件**：设 `S03_EXEC_LOG=<路径>` 时另外追加 JSON 行。

### 重启与暂停

- 实盘和 dry-run 配置启动后为 PAUSED：照常管理持仓、止损和离场，不开新仓，由你在 FreqUI 或 Telegram 执行 `/start`。
- 模拟配置启动后直接运行。
- `s03ft gate pause` 可暂停新开仓，恢复只能由你操作。

### 部署到服务器、交给 agent 运营（默认 Hermes）

```bash
sudo bash deploy/install.sh [--with-news]                        # 默认 Hermes，用你当前账号已装好的 agent；可重复运行；不覆盖已有密钥与配置
sudo editor /etc/s03/ft-trader.env                                  # 交易所 API Key（不开提现、限制 IP）
sudo editor /etc/s03/ft-config.json                                 # 确认 strategy、fw_limits 等交易条件
cp ~/.hermes/config.yaml ~/.hermes/config.yaml.bak                 # 追加 /etc/s03/hermes-templates/config.s03.yaml 的几项（不删原有设置）
hermes doctor
sudo editor /etc/s03/hermes.env                                     # S03_HERMES_DELIVER：结果发到哪里
sudo editor /etc/s03/monitor.toml                                   # [agent_spool] enabled = true
sudo systemctl start s03-ft-gate s03-ft-monitor s03-freqtrade      # 首次启动由你执行
s03ft doctor
/usr/local/lib/s03/s03-hermes-check                               # v2.46：用运行 Hermes 的账号跑一次实机自检（--offline 只查配置；v2.47 起第 3 项走任务类型 s03-selfcheck）
```

用 OpenClaw：`install.sh --agent openclaw`，再合并 `/etc/s03/openclaw-templates/openclaw.s03.json5`、导入 `exec-approvals.s03.json`（见 `OPENCLAW.md`）。

新闻服务：`s03-news.timer`（Odaily），`s03-news-eqn`（EQN），都不需要密钥。

子 agent 的分工见本文开头的“交给 agent 运营”和 [`deploy/hermes/README.md`](deploy/hermes/README.md)；OpenClaw 版见 [`OPENCLAW.md`](OPENCLAW.md) 与 [`deploy/README.md`](deploy/README.md)。

### agent 代你交易：分阶段放开（v2.53 起第一阶段）

用户决定 2026-12-18：最终目标是 agent 代你完成交易，按三个阶段逐步放开，每一阶段都由你决定后再进入下一阶段。

| 阶段 | agent 能做什么 | 状态 |
|---|---|---|
| 第一阶段：在你写好的方案之间切换 | 从方案清单里选方案（方向、gate、槽位、策略路由、选币开关、换策略）；只调低风险；恢复关键告警自动暂停 | **v2.54 限模拟盘，默认关闭** |
| 第二阶段：全权运营 | 另外可以批准想法上线、改选币和配置；下单仍来自策略代码 | 未实现 |
| 第三阶段：临场下单 | agent 读行情和新闻后自己决定开平仓，框架只做风控兜底 | 未实现 |

**权限与升级说明（v2.54 至 v2.58）**

安装模板只在文件不存在时创建 `/etc/s03/agent-level`（默认 0）和 `/etc/s03/agent-presets.json`（默认 `enabled=false`、`allow_resume=false`）。升级不自动授权。权限文件由 root 维护，交易用户只读。现有定时器、交易参数、持仓和已经生效的叠加配置不会因降级自动改变。

| 条件 | 代理行为 |
|---|---|
| 0、缺文件、不可读、未知档位（包括 1.5、2、3） | 允许查询和记录，拒绝切换及恢复。原有保护性暂停仍可用 |
| 1 且清单已启用 | 默认只接受本地 dry-run。管理员可将代理单独绑定到一台官方模拟盘 bot。实盘、回测和模式不明都拒绝，`verified` 仅作模拟盘标注 |
| 单独授权恢复 | `allow_resume=true` 才允许恢复关键告警自动暂停。切换方案不算恢复（v2.56 恢复 v2.53 规则）：运行中也能切换，重载后回到运行；暂停中切换，重载后仍保持暂停。重载期间出现新的阻止条件时，新配置已加载但保持暂停，需人工核对 |
| 风险 | 系数在 [清单下限（示例 0.25）, 1] 内可调低也可回升（v2.56 恢复 v2.53 规则），永远不超过 1。切换间隔默认 24 小时，换策略或路由须空仓且无挂单 |
| 暂停和降级 | `agent-hold`、总开关（`fw_kill.json` 的 `killed` 为真，或文件损坏）、监控或行情过期都阻止操作。每次请求及重载后复查，降级不会平仓。重载失败还原文件，回退路径禁止自动启动 |

监控在日志旁维护同名 `.health.json`，有效期取持仓接口与最早行情到期时间的较早者，沿用监控阈值。只接受本次启动后、监控当轮确认从 running 触发的两类自动暂停。旧记录、后续人工代理暂停、恢复尝试结果未知、任意持仓缺交易所止损、部分成交未撤完、最近关键告警均阻止恢复。观察期默认 30 分钟。交易所止损以 Freqtrade 状态为准，无法确认时保持暂停。手动禁止恢复请保留 `agent-hold`，外部直接操作的暂停未必出现在代理日志中。

**决策记录**

交易员唤醒脚本先写 `agent_wake` 并传递 `wake_id`，失败则不启动该次分析。按 [交易员角色](deploy/hermes/roles/s03-trader.md) 提交 `maintain`、`preset` 或 `resume`。监控日志通过 `decision_id` 关联 `agent_decision`（依据、置信度、理由、请求）与 `agent_decision_result`（执行结果）。只有唤醒无决策表示缺报，只有请求无结果须人工核对，不能按维持或成功统计。旧版调用须补全 --wake-id、--evidence、--confidence。日志字段由调用者提供，勿写账户、密钥或原始外部消息。

每日 00:20 UTC、行情状态切换提醒时判断是否切换（默认维持），每小时检查到待恢复的自动暂停时判断是否恢复。OpenClaw 版不提供这项功能。

### 只读市场观察与模拟判断（v2.55）

使用 `s03ft market snapshot` 从本地行情固定当时可见的已收盘数据。通过 `s03ft market observe` 记录一份观望、多头或空头假设，使用 `s03ft market review` 查看依据和缺报。可选的 Hermes 观察员仅手动触发。无需启动交易服务或改变权限档位。

观察记录与交易员方案切换日志分开，所有记录均为 `executable=false`。明确指定 `--as-of` 的快照只标为历史回放。观察代码不发送订单、不计算模拟收益、不连接账户。行情来源由使用者提供。详见 [观察流程与可运行示例](docs/OBSERVATION.md)。

### 离线交易计划管理（v2.57 开发版）

人工使用 `s03ft plan` 导入已核验的前向方向性判断，记录计划状态、实验额度与离线事件。回放、观望和缺报不能生成计划。到期或取消时，已挂单的计划须先核对成交再释放额度。执行 `python examples/plan_demo.py` 可在临时目录验证独立进程间的恢复流程。详见 [离线计划管理](docs/PLAN_MANAGEMENT.md)。本版不接交易服务，不新增 Agent 权限。

### 官方模拟盘环境与权限（v2.58 开发版）

`s03ft gate policy` 新增 `environment` 和 `blocked_reason`。查询不授权。环境为 `DRY_RUN`（本地）或 `TESTNET`（官方）时，还须看 `can_apply` 和 `allow_resume`。缺少框架标记的 live 路径按 `LIVE` 处理，不能据此断定已连接真钱账户。`BACKTEST`、`LIVE`、`UNKNOWN` 都不能切换或恢复。

- `/etc/s03/agent-presets.json` 的 `testnet_target` 缺省或为 `null` 时只允许本地模拟。管理员可指定唯一目标，例如 `{"exchange":"okx","bot_name":"example-agent"}`，仅示意格式。支持 binance、okx 和 hyperliquid。绑定后不会回落到本地模拟。档位、清单启用、暂停恢复和总开关仍独立生效。
- 部署时应为独立实例隔离模拟账户、数据库、端口、监控日志、权限与叠加文件。实例必须以 `initial_state=paused` 启动，启用交易所止损并关闭强制入场。现有手动测试模板为 running，不能直接接受代理操作。本版不创建实例，不安装服务，不执行交易计划。
- `s03ft testnet check` 与 `run` 会核对合并后的附加配置。框架通过 `dry_run=false`、`fw_testnet_only=true`、关闭 WebSocket、同步和异步 ccxt 客户端的接口与模拟设置核验官方环境。数据库 URL 中的 testnet 标记只能作为提示，仍需人工核对隔离。
- 代理依赖受信任的本地 Freqtrade API 和经审核的策略代码。框架每次响应 `show_config` 时通过 `strategy_version` 返回环境标记与 `fw_agent` 摘要，供代理核对交易所、bot 名、启动模式和方案元数据。摘要不覆盖全部运行参数，也不能抵御恶意策略或伪造的 API。覆盖 `version()` 且未保留框架标记的策略无法获得官方模拟盘授权。
- 官方盘重载后必须先处于暂停状态。原来在运行的实例通过复查才能继续运行。重载超时且状态未知时只还原叠加文件，不再发起重载，需人工核对实例状态。旧的本地模拟方案不能带入官方盘或实盘。

## 11. 研究流程：从想法到上线

```
登记想法 → 筛因子 → 写成策略 → 偏差检查 → 组合回测 + 压力方案 → 上线判定 → 你批准 → dry-run ≥ 4 周 → 你关闭 dry_run（小额）
```

```bash
# ① 登记想法（假设、机制、证伪条件必填）；回测之前登记样本外起点（只能一次）
s03ft lab idea add --title "…" --hypothesis "…" --mechanism "…" --falsification "…" --source human
s03ft lab idea holdout --id I-… --start 2025-06-01

# ② 筛因子（至少 5 个币，跨币种比较）
s03ft lab factors --tf 1d --horizon 3

# ③ 偏差检查 + 组合回测（主证据，共享余额）+ 研究矩阵（诊断）
s03ft research g0 --timerange 20250101-
s03ft research portfolio --all --idea I-… --trials base,stop_floor,fill_exit --timerange 20220101-
s03ft research plan --idea I-… --pairs BTC,ETH,SOL,BNB,HYPE --years 2023-2025 --variants base,cost2x,delay1

# ④ 上线判定（唯一入口）
s03ft research verdict --idea I-…

# ⑤ 批准（只能由你在终端执行）
python -m fwresearch idea move --id I-… --to approved --reason "已审阅报告" --by human --approver <你的名字>
```

**研究流程的规则**：
- **压力方案**：手续费加倍、入场推迟一根 K 线、止损额外滑点、集中止损（`clusterstop`：前后 60 分钟内有 3 笔以上止损时，这些止损的额外滑点加倍；示例值）必须过；挂单策略另加成交压力 `fillthru`。
- **数据缺口**：缺 1 分钟撮合数据、新闻策略缺事件历史时，判定最多“证据不足”。
- **判定标准**：G0–G9 写在 `docs/STRATEGY_TEMPLATE.md`，统计检验（Deflated Sharpe、PBO 等）见 `docs/RESEARCH_LAB.md`。

Vibe-Trading 已在 v2.41 删除（用户决定 2026-12-11）：它的因子库在本框架数据上没有因子通过 FDR，回测口径也不能作为上线证据。
从它移植的统计检验（Bootstrap、Deflated Sharpe、PBO 等）保留在 `fwresearch/`，出处见 `fwresearch/NOTICE.md`。

## 12. 命令速查

| 目的 | 命令 |
|---|---|
| 自检 / 状态 / 每日例行 | `s03ft doctor` / `s03ft status` / `s03ft daily` |
| 启停服务 | `s03ft svc start|stop|restart freqtrade|monitor|gate` |
| 暂停新开仓 | `s03ft gate pause "原因"`（恢复只能由你操作） |
| 固定交易对列表（回测 / 下载数据） | `s03ft pairs freeze|show --config-file <配置>` |
| 本机模拟 | `s03ft sim list|pairs|data|backtest|dryrun --exchange <名>` |
| 官方模拟盘 | `s03ft testnet check|pairs|run|reconcile --exchange <名>` |
| 推导交易限制 | `python -m fwresearch limits --backtest <zip> --max-dd-pct <值>` |
| 新闻 | `python -m fwresearch news events|blocks|replay|history|shadow|eqn-check` |
| 研究 | `s03ft research g0|portfolio|plan|run|aggregate|verdict` / `s03ft lab factors|matrix|idea` |
| 复盘指标 | `s03ft metrics` |
| 测试 | `pytest -q` 或 `s03ft test` |

## 13. 常见问题

| 现象 | 原因与处理 |
|---|---|
| freqtrade 启动报“风险限制设置有问题” | 策略没有自带风险默认值，配置 `fw_limits` 也没填：填写单笔与总在险风险，或用 `fwresearch limits` 推导 |
| 启动后不开仓，状态是 PAUSED | 设计如此：确认无误后在 FreqUI 或 Telegram 执行 `/start` |
| 下载数据返回 451 | 所在地区访问不了 Binance：本地研究用 `config-test-okx.json`；实盘服务器必须能访问 |
| 某个币不再开某个方向的新仓 | 新闻守卫命中（利空拦做多、利好拦做空）。用 `python -m fwresearch news blocks` / `events` 查看原因和到期时间；不要为了恢复交易去改规则 |
| 一段时间内所有币都不开仓 | 宏观数据发布窗口、总开关或回撤保护。看日志里的拒绝原因 |
| 新闻文件状态 `stale` | 采集停了（Key 失效、限额、网络）。框架已自动忽略这个文件；修好采集后自动恢复 |
| 交易以 `fw_invalid_stop` 离场 | 成交后止损无效（在成交价错误一侧、超出上限、风险超预算或没有框架计划） |
| 交易以 `fw_no_exchange_stop` 离场 | 交易所上的止损单缺失超过 60 秒 |
| 回测报“Pairlist Handlers … do not support backtesting” | 配置是动态列表：先 `s03ft pairs freeze --config-file <配置>`，回测时加 `-c user_data/pairs/<配置名>.static.json` |
| 某一类不再开新仓，日志“持仓数上限” | 加密货币或美股永续的持仓（含挂单）已达上限：改 `fw_limits.max_positions` |
| 美股永续一直不开仓 | 开盘后 / 收盘前 15 分钟、财报窗口、持仓数上限；`closed_entry_risk_scale` 为 null 时休市也不开；或你把 `events_required` 改成了 true 却没有事件文件 |
| 美股永续休市时仓位很小 | 设计如此：单笔风险 × 0.5，且至少按 3% 跳空定仓（用户设定），交易记录里有 `fw_session_scale` |
| 某个信号优先级高却没有占用名额 | 它注定被拒（止损不合规、时段、财报、新闻守卫），名额让给后面的信号 |
| 测试网日志大量“Outdated history” | 动态列表混进了停滞市场：先跑 `s03ft testnet pairs`，`testnet run` 会使用体检过的白名单 |
| 恢复运行前不确定交易所和数据库是否一致 | `s03ft testnet reconcile`（官方模拟盘）；实盘在交易所页面与 FreqUI 人工核对 |
| 统计结论总是“证据不足” | 笔数不足、没登记样本外段、缺压力方案或数据缺口；按报告里的缺项补齐，不要降低门槛 |
| `s03ft doctor` 提示配置写了 timeframe | 删掉配置里的 `timeframe`：周期只由策略决定 |
| `openclaw` 提示 Node 版本不支持 | 需要 Node ≥ 24.22.1 或 ≥ 26.12.1 |
| Hermes 主 agent 自己执行了命令、没有派子 agent | 检查 `/srv/s03-agent/AGENTS.md` 和 `roles/` 是否装好、唤醒消息第一行是否是“任务类型：…”；`delegation` 是否追加进你的 `~/.hermes/config.yaml`；`/etc/s03/hermes.env` 的 `S03_HERMES_PROFILE` 是否留空 |

## 14. 文档地图

| 文档 | 内容 |
|---|---|
| [`AGENTS.md`](AGENTS.md) | 给 AI agent 的操作守则 |
| [`deploy/hermes/README.md`](deploy/hermes/README.md) | 交给 Hermes 运营（默认）：主 agent 调度、4 个角色子 agent、落地步骤、与 OpenClaw 版的权限差别 |
| [`OPENCLAW.md`](OPENCLAW.md) | 交给 OpenClaw 运营（`--agent openclaw`）：4 个独立 agent、权限、落地步骤 |
| [`docs/FRAMEWORK.md`](docs/FRAMEWORK.md) | 框架接口与内部机制 |
| [`docs/STRATEGY_TEMPLATE.md`](docs/STRATEGY_TEMPLATE.md) | 策略规格模板与验证门槛 G0–G9 |
| [`docs/RESEARCH_LAB.md`](docs/RESEARCH_LAB.md) | 研究流程、统计检验、新闻来源实测 |
| [`docs/OBSERVATION.md`](docs/OBSERVATION.md) | 市场快照、模拟判断、独立观察员和记录校验 |
| [`docs/PLAN_MANAGEMENT.md`](docs/PLAN_MANAGEMENT.md) | 离线计划、额度预留、取消、到期和重启核对 |
| [官方模拟盘环境与权限](#官方模拟盘环境与权限v258-开发版) | 目标绑定、环境识别、重载复查及信任边界 |
| [`docs/REFERENCE.md`](docs/REFERENCE.md) | 文件清单、已验证项、已知问题、MartinLukPullback 审查结论 |
| [`docs/manual-freqtrade.md`](docs/manual-freqtrade.md) | 交易流程手册与版本记录 |
| [`deploy/README.md`](deploy/README.md) | 部署细节与上线前演练 |
| [`fwresearch/NOTICE.md`](fwresearch/NOTICE.md) | 移植代码的来源与许可 |

## 15. 路线图：agent 代你交易

最终目标是 agent 代你完成交易（用户决定 2026-12-18）。权限分四步放开：第一步切换方案 → 第 1.5 步交易计划 → 第二步全权运营 → 第三步临场下单。
每一步只多给一类权力；单笔风险、总在险风险、净敞口、杠杆、交易所止损、总开关始终由框架代码执行，agent 改不了上限。每一步先在模拟盘跑出记录，是否进入下一步、是否用真钱都由你决定。
agent 的判断没法回测，只能靠向前的模拟记录评估。下文数值都是**建议值**，没有经过数据验证，等你确认。

### 四步分别放开什么

| 步骤 | agent 能做 | agent 不能做 | 状态 |
|---|---|---|---|
| 第一步：切换方案 | 在你写好的方案清单之间切换；风险系数 0.25–1；单独授权后恢复关键告警自动暂停 | 改清单、风险上限、总开关、交易对 | v2.58 增加官方模拟盘授权检查，默认关闭 |
| 第 1.5 步：交易计划 | 看盘、判断趋势、选入场区间，提交结构化计划（入场区间、挂单价、止损、失效价、分批目标、有效期、理由）；收紧止损；请求平掉自己计划开的仓 | 直接下单、放宽止损、加仓、反手、超出风险上限 | v2.55 已有只读观察，执行部分开发中 |
| 第二步：全权运营 | 在你写的边界文件（`/etc/s03/agent-bounds.json`）内改选币和风险参数；启用已合并进仓库且通过上线判定的策略；在默认策略和交易计划之间分配风险额度 | 改 `dry_run`、交易所、密钥、总开关；部署没合并的代码；越过边界 | 未开始 |
| 第三步：临场下单 | 自己决定开平仓，可用市价单；价格提醒触发即时唤醒 | 绕过代理直接调用 freqtrade；超过日亏损上限后继续开仓 | 未开始 |

### 版本计划

第 1.5 步按 CTO 的建议拆成小版本，每个版本单独验收：

| 版本 | 核心工作 | 完成标准 | 状态 |
|---|---|---|---|
| v2.54 | 权限体系与安全补强 | 恢复保护、权限档位（`/etc/s03/agent-level`）、决策日志、降级测试通过 | 完成 |
| v2.55 | agent 观察模式 | 能读取快照、生成结构化计划、记录判断，不产生订单 | 完成 |
| v2.56 | 审查修正 | 总开关误判修正；运行中切换与风险回升恢复 v2.53 规则 | 完成 |
| v2.57 | 交易计划管理 | 计划库（SQLite）、状态机、幂等、取消、过期和重启恢复 | 离线实现，待验收 |
| v2.58 | 官方模拟盘权限 | 核验运行环境、绑定单个 bot、复查重载结果 | 本地开发，待联调 |
| 之后 | 独立模拟执行 | 新策略 `AgentPlan` 在独立官方模拟盘 bot 上按计划挂限价单、定仓、止损、分批止盈，处理异常订单。拒绝实盘 | 未开始 |
| 之后 | 评估体系 | 对照组（同期默认策略模拟盘）、交易归因、决策质量、费用统计、周报（`s03ft agent report`） | 未开始 |
| 之后 | 前向验证 | 跑满门槛，形成第一轮完整评估和问题清单 | 未开始 |
| 后续 | 第二步、第三步 | 根据证据由你决定 | 未开始 |

v2.56 之后的版本号按实际合并顺序编。

### 第 1.5 步的建议值（待确认）

| 项目 | 建议值 |
|---|---|
| 唤醒 | 每天 00:20 UTC 完整分析；每 4 小时只检查持仓和计划状态 |
| 计划数量 | 每天最多新提交 3 份，同时有效最多 5 份 |
| 入场 | 计划有效期内（最长 7 天），15 分钟 K 线进入区间时挂限价单；60 分钟没成交撤单，下一根仍在区间内就重挂；触及失效价作废 |
| 计划校验 | 入场区间宽度 ≤ 现价 3%；止损距离在框架 `stop_min_pct`–`stop_max_pct` 内；第一目标盈亏比 ≥ 1.5；`risk_scale` 0.25–1 |
| 成交后 | 止损只能收紧，每次唤醒最多一次；可请求市价平掉自己计划开的仓（`agent_exit`） |

### 进入下一步的条件（建议值，均由你决定）

| 从 → 到 | 最少运行 | 报告看什么 |
|---|---|---|
| 1 → 1.5 | 第一步启用后 2 周 | 切换次数、理由是否前后一致、切换后 7 天结果 |
| 1.5 模拟 → 1.5 真钱 | 8 周且 30 笔已平仓 | 每笔 R、胜率、最大回撤、计划成交率，与同期默认策略模拟盘对比 |
| 1.5 → 2 | 1.5 真钱运行 8 周 | 同上，加上计划有没有违反过规则 |
| 2 → 3 | 第二步运行 8 周，期间没有触发自动回退 | 每次配置改动后的效果、回撤 |
| 3 模拟 → 3 真钱 | 8 周且 30 笔已平仓 | 同 1.5，另看市价单滑点和日亏损上限触发次数 |

降级：把 `/etc/s03/agent-level` 改小，代理下一次请求就按新档位放行；降级不会平掉已有仓位。第二、三步另设自动回退（回撤超过你设定的阈值时退回你最后确认的配置并降回 1.5 步）。
第三步另设兜底（建议值）：当日亏损超过 3R 停止开仓；连亏 4 笔冷却 48 小时并降回 1.5 步；每天最多 6 次开仓；同一交易对平仓后 4 小时内不反向开仓。

### 待你确认

- [ ] 第 1.5 步的建议值（上表）
- [ ] 交易计划能选哪些币：用默认策略同一份交易对列表，还是另给候选池
- [ ] 独立模拟盘 bot 及其模拟余额
- [ ] 评估门槛（8 周且 30 笔已平仓）
- [ ] 用真钱时交易计划与默认策略共用账户和风险额度，还是分开子账户
- [ ] 第二步：agent 只能启用已合并的策略（建议），还是可以部署研究 agent 新写的代码；自动回退的回撤阈值
- [ ] 第三步：能否平掉默认策略的仓；兜底数值
- [ ] 观察模式：快照 K 线根数（现为每周期 20 根）、前向判断的提交时限（现为快照所在 K 线收盘前）

