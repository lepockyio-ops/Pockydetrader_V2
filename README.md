# Pockydetrader_V2 · Learner v2.58.1 开发版

Learner 基于 Freqtrade，支持加密货币和美股永续合约的策略研究、回测、模拟交易、订单执行与监控。

**默认配置使用本地模拟，启动后暂停新开仓。** 官方模拟盘使用交易所测试接口，配置与本地模拟不同。默认策略尚未通过研究判定，实盘启用和参数变更由用户决定。

## 先看：三类设置

| 类别 | 内容 | 入口 |
|---|---|---|
| 框架统一执行 | 入场检查、仓位与杠杆计算、止损、订单跟踪 | [框架说明](docs/FRAMEWORK.md) |
| 用户设定 | 交易方向、风险额度、持仓上限、总开关 | [交易条件](#5-交易条件) |
| 可替换组件 | 交易对、选币规则、策略、行情与新闻来源 | [信息层](#6-信息层) · [策略层](#7-策略层) |

## 目录

[1. 五层结构](#1-运行方式五层结构) · [2. 默认设置](#2-当前默认设置一览) · [3. 本地试跑](#3-准备环境与本地试跑) · [4. 配置文件](#4-配置文件清单) · [5. 交易条件](#5-交易条件)

[6. 信息层](#6-信息层) · [7. 策略层](#7-策略层) · [8. 风控层](#8-风控层) · [9. 交易层](#9-交易层) · [10. 监控与运维](#10-监控与运维层)

[11. 研究流程](#11-研究流程从想法到上线) · [12. 命令速查](#12-命令速查) · [13. 常见问题](#13-常见问题) · [14. 文档地图](#14-文档地图) · [15. Agent 权限](#15-agent-权限)

## 1. 运行方式：五层结构

| 层 | 职责 | 主要代码 |
|---|---|---|
| 信息 | 整理行情、市场状态、新闻和事件 | [fw_regime.py](user_data/strategies/fw_regime.py) · [fw_news.py](user_data/strategies/fw_news.py) |
| 策略 | 选择标的，生成方向、入场价、止损和离场规则 | [策略目录](user_data/strategies/) |
| 风控 | 校验信号，计算仓位、杠杆和组合风险 | [framework_base.py](user_data/strategies/framework_base.py) |
| 交易 | 执行订单、跟踪成交、校验模拟环境 | [fw_entry.py](user_data/strategies/fw_entry.py) · [fw_venue.py](user_data/strategies/fw_venue.py) |
| 监控与运维 | 独立告警、权限检查、对账和复盘 | [monitor/](monitor/) · [s03ft/](s03ft/) |

## 2. 当前默认设置一览

下表对应 [config.json](user_data/config.json) 和默认策略 [MartinLukPullback](user_data/strategies/MartinLukPullback.py)。数值为当前配置或策略默认值，不代表已验证的交易参数。

| 项目 | 默认值 |
|---|---|
| 市场 | Binance USDⓈ-M 永续，逐仓，双向交易 |
| 运行状态 | `dry_run=true`，`initial_state=paused` |
| 策略 | 1 小时趋势回踩，日线过滤，默认止盈目标 3R |
| 风险 | 策略自带单笔 0.406%、总在险 2.03%，开启回撤降险 |
| 持仓 | 加密货币和美股永续各 5 个名额，含入场挂单 |
| 保护与权限 | 已配置交易所止损，日内回撤总开关关闭，Agent 默认无切换及恢复权限 |

## 3. 准备环境与本地试跑

在仓库根目录使用 Python 3.12 及以上版本。[项目依赖](pyproject.toml)指定 Freqtrade 2026.11。测试依赖包含校验 Hermes 和 OpenClaw 配置所需的 PyYAML 和 json5。以下两个示例使用合成行情和临时数据库，无需密钥或交易服务。

```bash
python -m pip install -e ".[trade,test]"
python examples/observation_demo.py
python examples/plan_demo.py
```

第一个示例从已收盘 K 线生成快照并核对观察记录。第二个示例验证部分成交、取消、重启和额度释放。

## 4. 配置文件清单

| 文件 | 用途 |
|---|---|
| [user_data/config.json](user_data/config.json) | 默认交易配置，部署后对应 `/etc/s03/ft-config.json` |
| `user_data/config-sim-*.json` | 本地模拟与回测，限制为模拟环境 |
| `user_data/config-testnet-*.json` | 交易所官方模拟盘，使用独立测试凭据 |
| [monitor.example.toml](monitor/monitor.example.toml) | 监控行情源、告警和自动暂停规则 |
| [agent-presets.example.json](deploy/agent/agent-presets.example.json) | 方案清单、目标实例、切换间隔与恢复授权 |

凭据与代码分开保存。官方模拟盘读取 `testnet-<交易所>.env`，生产凭据由管理员单独管理。不要将密钥提交到仓库或发给 Agent。

## 5. 交易条件

| 控制项 | 配置字段 |
|---|---|
| 交易池、排除列表、选币过滤 | `pairlists`、`exchange.pair_blacklist`、`fw_selection` |
| 全局及单个交易对方向 | `fw_trade_direction`、`fw_pair_directions` |
| 资产类别、交易时段与事件限制 | `fw_asset_classes` |
| 风险额度、敞口、持仓数、持有期限 | `fw_limits`、`fw_risk_scaling` |
| 行情过滤、策略路由、入场方式 | `fw_regime`、`fw_router`、`fw_entry` |
| 新闻规则与日内回撤总开关 | `fw_news`、`fw_kill_switch` |

`fw_limits` 中的单笔风险和总在险风险留空时使用策略默认值。非模板策略若两处都未提供有效额度，启动检查会拒绝运行。

## 6. 信息层

- **行情**　根据 K 线计算趋势、波动和市场广度。默认记录市场状态，可通过 `fw_regime` 启用方向过滤、策略槽位和分状态参数。
- **新闻**　支持 Odaily 和 EQN，按币种、交易所及宏观事件限制入场。实盘新闻信号默认只写入影子账本。
- **美股永续**　按资产类别应用交易日历、休市和财报事件规则。

## 7. 策略层

[MartinLukPullback](user_data/strategies/MartinLukPullback.py) 用日线判断趋势，等待小时线回踩均线后确认入场。仓库另含 [MartinLukML05](user_data/strategies/MartinLukML05.py) 和按行情分配子策略的 [FwRouter](user_data/strategies/FwRouter.py)。

自定义策略继承 `FrameworkStrategy`，可从 [MyStrategy.py](user_data/strategies/MyStrategy.py) 开始。策略提供 `enter_long` 或 `enter_short` 和绝对止损价 `fw_stop`，可另设挂单价、最差入场价及信号优先级。接口约定见[策略模板](docs/STRATEGY_TEMPLATE.md)。

## 8. 风控层

- **入场前**　检查方向、总开关、事件、交易时段、止损距离、持仓名额、净敞口和总在险风险。入场检查出错时拒绝开仓。
- **定仓**　根据权益、风险额度、止损距离和成本预留计算仓位，按强平距离约束选择杠杆。
- **成交后**　按成交价复核止损，跟踪交易所止损单。止损缺失超时触发保护性离场，部分成交且余单未撤完时阻止新开仓。
- **组合保护**　支持连续止损暂停、回撤保护、冷却、弹性降险和日内总开关。

## 9. 交易层

| 环境 | 订单处理 | 配置 |
|---|---|---|
| 回测 | 在历史行情上模拟成交 | Freqtrade 回测 |
| 本地模拟 | 使用公开行情，由 Freqtrade 模拟成交 | `dry_run=true` |
| 官方模拟盘 | 订单发送至 Binance Demo、OKX Demo 或 Hyperliquid 测试网 | `dry_run=false` 且 `fw_testnet_only=true`，校验实际接口 |
| 实盘 | 订单发送至生产环境，涉及真实资金 | 仅由用户配置和启用 |

`fw_entry` 可根据信号按对手价、同侧最优价或策略指定价挂限价单。框架将入场参数随订单保存，跟踪超时撤单、部分成交、止损和分批止盈。

**官方模拟盘与实盘都可能显示 `live`。** 框架核对同步和异步客户端的接口地址、模拟选项、请求头与 WebSocket 状态。官方模拟盘模板默认以 `running` 启动，不能直接用于 Agent 授权切换。

## 10. 监控与运维层

独立监控进程跟踪行情、资金费、持仓和止损。示例配置在止损缺失或入场部分成交卡住时暂停新开仓，继续管理已有仓位。复盘记录包含策略版本、入场依据、成交和滑点。

| 功能 | 作用 |
|---|---|
| [市场观察](docs/OBSERVATION.md) | 从本地已收盘数据生成快照，记录判断、依据和缺报，区分历史回放与前向观察 |
| [离线计划](docs/PLAN_MANAGEMENT.md) | 手动导入前向判断，在 SQLite 中登记实验额度、取消、到期和重启核对。记录标记为 `executable=false`，不会发送订单 |
| 官方模拟盘对账 | 只读比较交易所持仓、挂单、止损与本地数据库，列出差异 |

## 11. 研究流程：从想法到上线

1. 登记假设、机制与证伪条件，在回测前锁定样本外起点。
2. 筛选因子，检查数据缺口与前视偏差，使用共享余额进行组合回测。
3. 检验样本外表现，测试费用加倍、入场延迟、止损滑点、集中止损及挂单成交约束。
4. 用 `s03ft research verdict` 汇总证据。研究判定、人工批准、模拟记录和实盘结果分别保留，判定通过不会自动上线。

## 12. 命令速查

| 目的 | 命令 |
|---|---|
| 研究环境自检 | `s03ft doctor --research` |
| 运行测试并列出跳过原因 | `python -m pytest -q -rs -p no:cacheprovider` |
| 查看可用本地模拟配置 | `s03ft sim list` |
| 查看官方模拟盘命令 | `s03ft testnet --help` |
| 查看观察与计划管理命令 | `s03ft market --help`、`s03ft plan --help` |
| 查看研究命令 | `s03ft lab --help`、`s03ft research --help` |
| 查看服务、权限和复盘指标 | `s03ft status`、`s03ft gate policy`、`s03ft metrics` |

## 13. 常见问题

| 现象 | 核对项 |
|---|---|
| 启动后没有新仓 | 查看是否为 `paused`，再查方向、时段、新闻和风险限制的拒绝日志 |
| Agent 无法切换方案 | 查看 `gate policy` 的 `environment`、`can_apply` 和 `blocked_reason` |
| 官方模拟盘重载超时 | 代理还原叠加文件，不重复重载。人工核对实例状态、挂单和持仓 |
| 离线计划取消后额度仍占用 | 有未确认的挂单或成交时，先用 `s03ft plan recover` 查看待核对记录 |

## 14. 文档地图

| 主题 | 文档 |
|---|---|
| 架构和接口 | [框架](docs/FRAMEWORK.md) · [策略模板](docs/STRATEGY_TEMPLATE.md) · [参考与限制](docs/REFERENCE.md) |
| 研究与复盘 | [研究流程](docs/RESEARCH_LAB.md) · [市场观察](docs/OBSERVATION.md) · [离线计划](docs/PLAN_MANAGEMENT.md) · [统计工具来源](fwresearch/NOTICE.md) |
| 部署与运维 | [部署](deploy/README.md) · [操作手册](docs/manual-freqtrade.md) · [Hermes](deploy/hermes/README.md) · [OpenClaw](OPENCLAW.md) |
| Agent | [操作守则](AGENTS.md) · [交易员角色](deploy/hermes/roles/s03-trader.md) |

## 15. Agent 权限

Hermes 通过白名单代理操作。Agent 不接触密钥，不直接下单，不修改风险上限，也不能恢复总开关触发或用户手动设置的暂停。

| 权限 | 当前行为 |
|---|---|
| 观察 | 默认档位 0。允许查询和记录判断，禁止切换方案与恢复交易 |
| 切换模拟盘方案 | 档位 1 且管理员启用清单后，可在预设方案间切换。风险系数不超过 1，换策略或路由须空仓且无挂单 |
| 官方模拟盘授权 | `testnet_target` 默认空，仅允许本地模拟。绑定交易所和 bot 后仅接受该目标，要求暂停启动、开启交易所止损、关闭强制入场 |
| 恢复自动暂停 | 另需 `allow_resume=true`，仅处理监控确认的止损缺失和入场部分成交卡住两类自动暂停，并复查告警与持仓 |
| 拒绝操作 | 实盘、回测、环境不明、档位无效、监控过期、总开关触发或存在 `agent-hold` 时，禁止切换和恢复 |

代理通过受信任的本地 Freqtrade API 核验环境和方案摘要。摘要不覆盖全部运行参数。官方模拟盘重载后必须先暂停，只有原本运行且复查通过的实例才能继续运行。
