# Pockydetrader_V2 · Learner v2.109 开发版 · 含 v2.83 离线证据采集

Learner 基于 Freqtrade，支持加密货币和美股永续合约的策略研究、回测、模拟交易、订单执行与监控。

**默认配置使用本地模拟，启动后暂停新开仓。** 官方模拟盘使用交易所测试接口，配置与本地模拟不同。默认策略尚未通过研究判定，实盘启用和参数变更由用户决定。

## 先看：三类设置

| 类别 | 内容 | 入口 |
|---|---|---|
| 框架统一执行 | 入场检查、仓位与杠杆计算、止损、订单跟踪 | [框架说明](docs/FRAMEWORK.md) |
| 用户设定 | 交易方向、风险额度、持仓上限、总开关 | [交易条件](#5-交易条件) |
| 可替换组件 | 交易对、选币规则、策略、行情与新闻来源 | [信息层](#6-信息层) · [策略层](#7-策略层) |

**第二类（用户设定）的允许范围**：框架只规定允许范围，超出范围拒绝启动，不替你选具体数值。下表"当前默认"是示例值或按你给的条件推导的值，不代表适合你；也可以让 agent 用 `fwresearch limits` 按你给的可接受最大回撤推导。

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
| agent 风险系数 `fw_agent.risk_scale` | 白名单代理写进叠加配置 | 1 | 清单下限（示例 0.25）到 1，永远不超过 1 | 由你在方案清单 `limits` 里定下限 |

## 目录

[1. 五层结构](#1-运行方式五层结构) · [2. 默认设置](#2-当前默认设置一览) · [3. 本地试跑](#3-准备环境与本地试跑) · [4. 配置文件](#4-配置文件清单) · [5. 交易条件](#5-交易条件)

[6. 信息层](#6-信息层) · [7. 策略层](#7-策略层) · [8. 风控层](#8-风控层) · [9. 交易层](#9-交易层) · [10. 监控与运维](#10-监控与运维层)

[11. 研究流程](#11-研究流程从想法到上线) · [12. 命令速查](#12-命令速查) · [13. 常见问题](#13-常见问题) · [14. 文档地图](#14-文档地图) · [15. Agent 权限](#15-agent-权限) · [16. 路线图](#16-路线图)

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
| 九个模块（v2.107 到 v2.109） | 交易计划、研究、临场交易员（只记纸面）、0x9e8b、AI 因子、理由核对员（只出报告）、自检（每 3 天一次）、策略研究员（每周复查主力因子，只出报告）安装时默认开启，运营者从 2027-03-01 起。都没有真钱路径，可单独关掉，见[九个模块](docs/MODULES.md) |

## 3. 准备环境与本地试跑

在仓库根目录使用 Python 3.12 及以上版本。[项目依赖](pyproject.toml)指定 Freqtrade 2026.11。测试依赖包含校验 Hermes 和 OpenClaw 配置所需的 PyYAML 和 json5。以下两个示例使用合成行情和临时数据库，无需密钥或交易服务。

```bash
python -m pip install -e ".[trade,test,reports]"   # reports：v2.59 周报 PDF 转文字（pypdf）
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

[MartinLukPullback](user_data/strategies/MartinLukPullback.py) 用日线判断趋势，等待小时线回踩均线后确认入场。仓库另含 [MartinLukML05](user_data/strategies/MartinLukML05.py) 和按行情分配子策略的 [FwRouter](user_data/strategies/FwRouter.py)。[Follow0x9e8b](user_data/strategies/Follow0x9e8b.py)（v2.104）跟随一个 Hyperliquid 公开地址的首次建仓，只能用于本地模拟盘和回测（v2.105），v2.107 起默认开启，见[说明](docs/FOLLOW_0X9E8B.md)。[AgentFactor](user_data/strategies/AgentFactor.py)（v2.106）由 LLM 每天按因子表和交易风格决定开平仓，只能用于 OKX 本地模拟盘，v2.107 起默认开启，见[说明](docs/AI_FACTOR.md)。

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
| [多来源综合判断](docs/SYNTHESIS.md) | 行情快照可选加入资金费率、标记价和当前有效的机构周报的原文摘录（按快照时刻截断）；观察员必须逐份写明采纳、否决或只记录及理由，采纳和否决要逐字引用原文，由程序核对，支持和反驳的数据分开写，并给出重新评估条件；只凭周报不能给出方向。只产生研究记录，不下单 |
| [机构周报](docs/REPORTS.md) | 每周只读扫描 Google Drive 指定文件夹，新报告转成文字存好。做快照时由程序截取最近 14 天最新 2 份里提到该标的的段落，不经过 LLM 整理（v2.109）。没有交易权限，8 周实测（到 2027-03-01）期间不接入 |
| [交易归因](docs/ATTRIBUTION.md) | 独立模拟盘按观察、计划、平仓串联，汇总净盈亏和 R，并按每份周报统计采纳、否决后的结果。只读，默认不运行，不改变交易权重 |
| [策略研究员](docs/TRACK.md) | 每周日用新行情复查四个主力因子（低波动、接近高点、量价不同步、资金费率低）还灵不灵，只出报告（v2.109）。不自动找新因子，你的新想法用 `s03ft track add` 加进来 |
| [多组前向验证](docs/FORWARD.md) | 同一份行情读数派生三组快照（A 行情 + 衍生品，B 再加新闻事件数，C 再加机构周报），观察员分别判断，按 15m K 线离线模拟扣费后的每笔 R。先登记后运行，确认期结束后计算，留出期只能打开一次，记录写进只追加的哈希链并可重放。只产生研究记录，登记实验后由 `s03-modules` 启用 |
| [AgentPlan 独立模拟执行](docs/AGENT_PLAN.md) | 另行授权后，交易员 Agent 可自动提交新的前向判断。15 分钟收盘确认，入场前复查最新成交价，框架负责限价、定仓、止损和分批止盈。v2.107 起默认开启，密钥由你填 |
| [AgentPlan 交易计划闭环（v2.65）](docs/AGENT_PLAN.md#定时唤醒v265) | 定时唤醒观察员和交易员 `s03-plan-trader`，交易员决定提交或放弃；成交后可收紧止损（只能收紧）或请求平掉这份计划的仓，由策略执行；`s03ft agent report` 每周与默认策略对照。v2.107 起默认开启 |
| [AgentPlan 订单对账](docs/AGENT_PLAN.md#订单同步与恢复) | 核对订单、实际持仓和总风险，重启后补记成交与平仓。零成交撤单须有交易所回报和空仓证据，无法核实则保留占用，禁止重挂 |
| 官方模拟盘对账 | 只读比较交易所持仓、挂单、止损与本地数据库，列出差异 |

## 11. 研究流程：从想法到上线

1. 登记假设、机制与证伪条件，在回测前锁定样本外起点。
2. 筛选因子（v2.73 起加密和美股分开：加密池为成交额前 30 的永续，见[研究范围](docs/RESEARCH_LAB.md#研究范围v273)；v2.76 起美股池是交易所实际有永续的美股，先用正股长历史找候选（`--universe us-perps-long`），再用永续自己的数据复核（`--universe us-perps`），数据用 `s03ft lab usdata …` 手动下载，见[美股数据层](docs/RESEARCH_LAB.md#美股数据层v276)；v2.74 起每个候选都和 Alpha158、Alpha101、Hyper-Alpha-Arena 的已知因子比较，标出“换皮”，见[已知因子库](docs/RESEARCH_LAB.md#已知因子库与换皮检测v274)），检查数据缺口与前视偏差，使用共享余额进行组合回测。
3. 组合回测之前先跑预验证（v2.75）：`s03ft research prevalidate --idea <id>`，用开发段做 MCPT（打乱 K 线重跑回测）、参数平原和滚动前推；阈值写在 `user_data/fw_prevalidate.json`，由你设定，没设之前只出报告不拦截，见[预验证关卡](docs/RESEARCH_LAB.md#预验证关卡v275)。
4. 检验样本外表现，测试费用加倍、入场延迟、止损滑点、集中止损及挂单成交约束。
5. 用 `s03ft research verdict` 汇总证据。研究判定、人工批准、模拟记录和实盘结果分别保留，判定通过不会自动上线。

## 12. 命令速查

| 目的 | 命令 |
|---|---|
| 研究环境自检 | `s03ft doctor --research` |
| 运行测试并列出跳过原因 | `python -m pytest -q -rs -p no:cacheprovider` |
| 查看可用本地模拟配置 | `s03ft sim list` |
| 0x9e8b 跟随策略的回测（v2.105） | `s03ft follow data` 下载公开数据，`s03ft follow backtest` 核对并回测 |
| 九个模块的开关（v2.107 到 v2.109，`on` / `off` 只由你运行） | `s03-modules status`，`sudo s03-modules on`，`sudo s03-modules off <模块>` |
| AI 因子交易员（v2.106，只用于本地模拟盘） | `s03ft ai check` 看今天的因子表，`s03ft ai report` 看测试进度 |
| 查看官方模拟盘命令 | `s03ft testnet --help` |
| 查看观察与计划管理命令 | `s03ft market --help`、`s03ft plan --help` |
| 多来源快照（v2.60） | `s03ft market snapshot … --sources market derivs research`；`s03ft market review --wake-id <编号>` 含周报采纳统计 |
| 机构周报 | `s03ft reports list`、`s03ft reports show --doc <SHA-256>`、`s03ft reports excerpt --asset BTC` |
| 交易归因 | `s03ft attribution --help` |
| 策略研究员（v2.109，在 `/srv/s03-research-track` 里运行） | `s03ft track report` 看最近一份周报，`s03ft track list` 看在跟踪哪些因子 |
| 查看研究命令 | `s03ft lab --help`、`s03ft research --help` |
| 美股数据（v2.76，手动） | `s03ft lab usdata perps --exchange okx`、`usdata perp-data --tf 1d`、`usdata stocks`、`usdata fred`、`usdata cboe`、`usdata review --tf 1h` |
| 临场交易员影子模式（v2.77–v2.78，不下单） | `s03ft live-doctor --agent-user <账号>`（v2.87 上线体检，只读）、`s03ft live bounds`、`live scan`、`live record`、`live update`、`live positions`、`live report`；唤醒脚本 `s03-hermes-live scan`，见 [AGENT_LIVE](docs/AGENT_LIVE.md) |
| 临场单（v2.79–v2.80，限独立官方模拟盘） | `s03ft live-order submit|manage|list|show|cancel|sync|status`（只发编号给本机临场代理）、`live-order export`（v2.85 离线逐笔导出）、`live-account fingerprint|check`（v2.88 账户绑定，不联网），见 [AGENT_LIVE_ORDERS](docs/AGENT_LIVE_ORDERS.md) |
| 交易理由跟踪（v2.99，只出报告） | `s03ft thesis due|report --kinds live plan`，见 [AGENT_THESIS](docs/AGENT_THESIS.md) |
| 临场单熔断与冷却（v2.81，只读查询） | `s03ft live-risk status`、`live-risk check --pair <交易对> --side long`，见 [AGENT_LIVE_RISK](docs/AGENT_LIVE_RISK.md) |
| 临场评估（v2.82 评估部分） | `s03ft live-eval check/register/list/verify/shadow/compare/report/abort`，仅离线。未结算时用 `verify` 检查评估器兼容性。事前登记独立执行库后，`compare` 同时输出逐笔归因。见[评估协议](docs/AGENT_LIVE_EVAL.md) |
| 模拟盘验收（v2.83） | `s03ft live-eval collect --exchange okx --bundle <目录>` 可选采集摘要，`s03ft live-eval validate --exchange okx --bundle <目录>` 单家核验，`s03ft live-eval validation-report --root <目录>` 四家汇总。只读离线材料，见[验收手册](docs/AGENT_LIVE_VALIDATION.md) |
| 查看服务、权限和复盘指标 | `s03ft status`、`s03ft gate policy`、`s03ft metrics` |
| 第二步全权运营（档位 2） | `s03ft gate bounds`；`s03ft gate tune …`、`s03ft gate strategy …`、`s03ft gate allocate …`、`s03ft gate guard`；评估 `s03ft agent operator-report --min-trades <用户设定>`（见 [AGENT_OPERATOR](docs/AGENT_OPERATOR.md#命令给-agent)） |

## 13. 常见问题

| 现象 | 核对项 |
|---|---|
| 启动后没有新仓 | 查看是否为 `paused`，再查方向、时段、新闻和风险限制的拒绝日志 |
| Agent 无法切换方案 | 查看 `gate policy` 的 `environment`、`can_apply` 和 `blocked_reason` |
| 官方模拟盘重载超时 | 代理还原叠加文件，不重复重载。人工核对实例状态、挂单和持仓 |
| 离线计划取消后额度仍占用 | 有未确认的挂单或成交时，先用 `s03ft plan recover` 查看待核对记录 |
| 独立模拟盘计划一直占用 | 用 `s03ft gate plan show <plan_id>` 查看主状态及最近订单变化。对照独立 bot 交易记录和模拟盘回报，切勿通过重建库释放占用 |

## 14. 文档地图

| 主题 | 文档 |
|---|---|
| 架构和接口 | [框架](docs/FRAMEWORK.md) · [策略模板](docs/STRATEGY_TEMPLATE.md) · [参考与限制](docs/REFERENCE.md) |
| 研究与复盘 | [研究流程](docs/RESEARCH_LAB.md) · [市场观察](docs/OBSERVATION.md) · [离线计划](docs/PLAN_MANAGEMENT.md) · [策略研究员](docs/TRACK.md) · [机构周报](docs/REPORTS.md) · [多来源综合判断](docs/SYNTHESIS.md) · [多组前向验证](docs/FORWARD.md) · [统计工具来源](fwresearch/NOTICE.md) |
| 跟随策略 | [0x9e8b 首仓跟随](docs/FOLLOW_0X9E8B.md) |
| AI 因子交易员 | [LLM 按因子和风格交易](docs/AI_FACTOR.md) |
| 部署与运维 | [部署](deploy/README.md) · [操作手册](docs/manual-freqtrade.md) · [Hermes](deploy/hermes/README.md) · [OpenClaw](OPENCLAW.md) |
| 独立模拟盘 | [执行规范](docs/AGENT_PLAN.md) · [模拟盘验证手册](docs/AGENT_PLAN_TESTNET_VALIDATION.md) · [隔离模板](deploy/agent-plan/) · [策略](user_data/strategies/AgentPlan.py) |
| Agent | [操作守则](AGENTS.md) · [多 agent 协作交接](docs/HANDOFF.md) · [交易员角色](deploy/hermes/roles/s03-trader.md) · [第二步全权运营](docs/AGENT_OPERATOR.md) · [第二步验收手册](docs/AGENT_OPERATOR_VALIDATION.md) · [运营者角色](deploy/hermes/roles/s03-operator.md) · [第三阶段影子模式](docs/AGENT_LIVE.md) · [临场单执行](docs/AGENT_LIVE_ORDERS.md) · [临场单熔断与冷却](docs/AGENT_LIVE_RISK.md) · [临场评估、评估器兼容与逐笔归因](docs/AGENT_LIVE_EVAL.md) · [临场模拟盘证据采集与验收](docs/AGENT_LIVE_VALIDATION.md) · [临场单补充用例](docs/AGENT_LIVE_ORDER_CASES.md) · [临场交易员角色](deploy/hermes/roles/s03-live-trader.md) |

## 15. Agent 权限

Hermes 通过白名单代理操作。Agent 不接触密钥，不直接下单，不修改风险上限，也不能恢复总开关触发或用户手动设置的暂停。

| 权限 | 当前行为 |
|---|---|
| 观察 | 默认档位 0。允许查询和记录判断，禁止切换方案与恢复交易 |
| 切换模拟盘方案 | 档位 1 且管理员启用清单后，可在预设方案间切换。风险系数不超过 1，换策略或路由须空仓且无挂单 |
| 全权运营（v2.66–v2.70） | 档位 2 且你写好并启用边界文件 `/etc/s03/agent-bounds.json` 后，可在候选池内选交易对（框架只在这些交易对上开新仓）、在区间内调风险系数（上限不超过 1 = `fw_limits`）、从你列出的取值里换参数、启用登记过且上线判定通过、代码哈希一致的策略（须空仓）。受变更间隔和每周次数限制。v2.69 起可在默认策略和交易计划之间分风险份额（合计 ≤ 1）；v2.70 起回撤超阈值、总开关、监控过期、止损缺失或配置被绕过代理改动时自动退回你确认的基准配置并锁定第二步，解锁只能由你操作。运营者 `s03-operator` 没有工具，只返回 JSON。档位 2 包含第一步。见 [全权运营](docs/AGENT_OPERATOR.md) |
| 官方模拟盘授权 | `testnet_target` 默认空，仅允许本地模拟。绑定交易所和 bot 后仅接受该目标，要求暂停启动、开启交易所止损、关闭强制入场 |
| 恢复自动暂停 | 另需 `allow_resume=true`，仅处理监控确认的止损缺失和入场部分成交卡住两类自动暂停，并复查告警与持仓 |
| 独立计划授权 | 独立目录 1.5 档、明确启用且绑定单个测试环境，才允许通过专用代理提交和取消计划。独立令牌可查询状态。旧计划不会自动执行，未知订单不重挂 |
| 拒绝操作 | 实盘、回测、环境不明、档位无效、监控过期、总开关触发或存在 `agent-hold` 时，禁止切换和恢复 |

代理通过受信任的本地 Freqtrade API 核验环境和方案摘要。摘要不覆盖全部运行参数。官方模拟盘重载后必须先暂停，只有原本运行且复查通过的实例才能继续运行。

启用第二步（全权运营）的步骤见 [docs/AGENT_OPERATOR.md](docs/AGENT_OPERATOR.md#启用第二步由你在服务器上完成)：复制并填写边界文件（root 0644，含自动回退阈值），确认基准配置，先启用 `s03-agent-guard.timer`，档位改为 2，重启代理，再启用 `s03-wake-operator.timer`。v2.107 起默认在 2027-03-01（8 周实测结束后）由 `s03-modules` 自动完成，见[九个模块](docs/MODULES.md)。

### 启用第一步（切换方案）

默认不启用。下面每一步都由你在服务器上用 root 完成，agent 不能代做。

1. 编辑 `/etc/s03/agent-presets.json`（安装时从 [示例](deploy/agent/agent-presets.example.json) 放置）：写好方案，把 `enabled` 改为 `true`。每个方案的 `overlay` 只能写 `strategy`、`fw_trade_direction`、`fw_regime`、`fw_router`、`fw_selection`。方案通过上线判定后再把 `verified` 改为 `true`。
2. 需要 agent 恢复关键告警自动暂停时，另把 `allow_resume` 改为 `true`；要用官方模拟盘时，把 `testnet_target` 写成 `{"exchange": "<交易所>", "bot_name": "<bot 名>"}`，并让该实例以暂停状态启动、开启交易所止损、关闭强制入场。
3. 把档位改为 1：`echo 1 | sudo tee /etc/s03/agent-level`。改回 0 即降级，不会平掉已有仓位。
4. 重启代理和 freqtrade：`sudo systemctl restart s03-ft-gate s03-freqtrade`；启用唤醒：`sudo systemctl enable --now s03-wake-trader.timer s03-trader-check.timer`。
5. 允许恢复时，从你的 `~/.hermes/config.yaml` 的 `approvals.deny` 里删掉 `"*gate resume*"`（新模板已去掉）。
6. 想让 agent 暂时别动：`sudo touch /etc/s03/agent-hold`；删掉这个文件解除。

## 16. 路线图

最终目标是 agent 以**中长线波段交易**为主，代你完成交易（用户决定 2026-12-18、2026-12-20）。权限分步放开，每一步先在模拟盘跑出记录，是否进入下一步、是否用真钱都由你决定。
单笔风险、总在险风险、净敞口、杠杆、交易所止损、总开关始终由框架代码执行，agent 改不了上限。下文数值和优先级都是**建议值**，没有经过数据验证。

### 整体架构

```mermaid
flowchart TD
    subgraph IN[数据]
        R[机构周报原文<br/>程序入库并截取，不经过 LLM]
        M[K 线与技术指标<br/>资金费率、标记价]
        E[新闻、财报和价格事件]
        F[因子表]
        W[0x9e8b 钱包的公开成交]
        C[主力因子和每周新行情]
    end
    subgraph AG[LLM 岗位：只返回一个决定]
        O[观察员] --> P[计划交易员]
        L[临场交易员]
        A[AI 因子交易员]
        OP[运营者]
    end
    subgraph FW[框架代码：校验、定仓、止损、总开关]
        G1[交易计划代理]
        G2[临场边界核对]
        G3[AgentFactor 策略]
        G4[Follow0x9e8b 策略<br/>固定规则，没有 LLM]
        G5[默认策略<br/>固定规则，没有 LLM]
    end
    subgraph EX[执行：都没有真钱]
        D1[OKX 官方模拟盘]
        D2[纸面记录]
        D3[本地模拟盘]
    end
    R --> O
    M --> O
    M --> L
    E --> L
    F --> A
    W --> G4
    M --> G5
    P --> G1 --> D1
    L --> G2 --> D2
    A --> G3 --> D3
    G4 --> D3
    G5 --> D3
    OP -->|范围内调整| G5
    subgraph RP[只出报告，不影响交易]
        K[复盘与归因]
        T[理由核对员]
        S[策略研究员]
    end
    D1 --> K
    D2 --> K
    D3 --> K
    D1 --> T
    D2 --> T
    C --> S
```

“LLM 岗位”里的五个没有命令工具，只返回决定，由脚本核对后交给框架；下单、仓位、止损和风险上限由框架代码执行，agent 改不了上限。运营者只在你写的边界内调整。机构周报到 2027-03-01（8 周实测结束）之后才接入。其余岗位不参与交易决定，或默认关闭，见下表。

| 岗位 | 做什么 | v2.109 的默认状态 |
|---|---|---|
| [`s03-observer`](deploy/hermes/roles/s03-observer.md) 观察员 | 看快照，给出做多、做空或等待的判断 | 随交易计划开启 |
| [`s03-plan-trader`](deploy/hermes/roles/s03-plan-trader.md) 计划交易员 | 决定是否提交交易计划，管理已有计划 | 开启，官方模拟盘 |
| [`s03-live-trader`](deploy/hermes/roles/s03-live-trader.md) 临场交易员 | 盘中决定开仓、收紧止损、减仓、平仓 | 开启，只记纸面 |
| [`s03-factor-trader`](deploy/hermes/roles/s03-factor-trader.md) AI 因子交易员 | 每天按因子表打分，决定开仓和平仓 | 开启，本地模拟盘 |
| [`s03-operator`](deploy/hermes/roles/s03-operator.md) 运营者 | 在边界内调交易对、风险份额、参数和策略 | 2027-03-01 起开启 |
| [`s03-trader`](deploy/hermes/roles/s03-trader.md) 方案切换员 | 在你写好的方案之间切换 | 关闭 |
| [`s03-thesis-reviewer`](deploy/hermes/roles/s03-thesis-reviewer.md) 理由核对员 | 核对持仓理由是否还成立，只出报告 | 开启，每天两次 |
| [`s03-research-weekly`](deploy/hermes/roles/s03-research-weekly.md) 策略研究员 | 每周日复查主力因子还灵不灵，给周报写说明 | 开启，只出报告 |
| [`s03-research`](deploy/hermes/roles/s03-research.md) 策略研究员（按需） | 按你的新想法跑因子和回测研究 | 只由你发起 |
| [`s03-ops`](deploy/hermes/roles/s03-ops.md) 运维 | 每日检查、处理服务故障 | 开启 |
| [`s03-analyst`](deploy/hermes/roles/s03-analyst.md) 告警分析 | 解释监控告警 | 开启 |
| [`s03-review`](deploy/hermes/roles/s03-review.md) 每周复盘 | 读日志写复盘草稿 | 开启 |
| [`s03-selfcheck`](deploy/hermes/roles/s03-selfcheck.md) 自检 | 检查子 agent 能否正常派出 | 安装自检时 |

### 版本计划

| 版本 | 开发目标 | 状态 |
|---|---|---|
| v2.54–v2.56 | 权限档位、恢复保护、决策日志；审查修正 | 完成 |
| v2.55 | 只读市场观察：快照、结构化判断、缺报 | 完成 |
| v2.57 | 离线计划簿：状态机、幂等、取消、到期、重启核对 | 完成 |
| v2.58 | 官方模拟盘环境识别与授权 | 完成 |
| v2.59 | 机构周报导入、解析与研究数据库 | 完成（每周扫描默认不启用，设置见 [docs/REPORTS.md](docs/REPORTS.md)） |
| v2.60 | 多来源市场分析与 Agent 综合判断 | 完成（见 [docs/SYNTHESIS.md](docs/SYNTHESIS.md)） |
| v2.61 | AgentPlan 独立交易执行（官方模拟盘） | 已合并，默认关闭，待模拟盘验证（见[验证手册](docs/AGENT_PLAN_TESTNET_VALIDATION.md)） |
| v2.62 | 订单同步、异常恢复、账户持仓与风险核对 | 已合并，默认关闭，待模拟盘验证（见[验证手册](docs/AGENT_PLAN_TESTNET_VALIDATION.md)） |
| v2.63 | 交易归因与机构观点评分 | [离线开发版](docs/ATTRIBUTION.md)，未用实际周报和模拟成交验证 |
| v2.64 | 多组前向模拟验证 | [离线开发版](docs/FORWARD.md)，唤醒定时器默认不启用，尚未登记实验 |
| v2.65 | 交易计划闭环：交易员提交、成交后管理、对照周报 | [开发版](docs/AGENT_PLAN.md#定时唤醒v265)，定时器默认不启用，待模拟盘验证 |
| v2.66 | 第二步：边界文件、档位 2、`gate bounds` 只读查询 | [开发版](docs/AGENT_OPERATOR.md)，默认不启用，待模拟盘验证 |
| v2.67 | 第二步：`gate tune` 选交易对、调风险系数、换参数 | 同上 |
| v2.68 | 第二步：`gate strategy` 启用判定通过、哈希一致的策略 | 同上 |
| v2.69 | 第二步：`gate allocate` 在默认策略和交易计划之间分风险份额 | [开发版](docs/AGENT_OPERATOR.md#风险分配v269)，默认不启用，待模拟盘验证 |
| v2.70 | 第二步：运营者 `s03-operator`、自动回退与锁定 | [开发版](docs/AGENT_OPERATOR.md#自动回退v270)，定时器只安装不启用，待模拟盘验证 |
| v2.71 | 第二步：运营评估报告与验收手册 | [开发版](docs/AGENT_OPERATOR.md#评估v271)，[验收手册](docs/AGENT_OPERATOR_VALIDATION.md) |
| v2.72 | 机构周报：Google 文档按文字导出（不转 PDF） | [研究库](docs/REPORTS.md#每周发生什么) |
| v2.73 | 因子研究范围：加密池成交额前 30、美股纳斯达克 100，分开比较 | [研究范围](docs/RESEARCH_LAB.md#研究范围v273) |
| v2.74 | 因子真值表：Alpha158、Alpha101、Hyper-Alpha-Arena 已知因子库与换皮检测 | [已知因子库](docs/RESEARCH_LAB.md#已知因子库与换皮检测v274) |
| v2.75 | 预验证关卡：MCPT、参数平原、滚动前推；ml4t 检查清单写进研究角色 | [预验证关卡](docs/RESEARCH_LAB.md#预验证关卡v275)，阈值由你设定（设定前只报告） |
| v2.76 | 美股数据层：交易所美股永续（K 线、标记价、指数价、资金费、上线日期）为主，正股日线作长样本，FRED 与 VIX；永续复核（休市跳空、溢价、资金费） | [美股数据层](docs/RESEARCH_LAB.md#美股数据层v276)，只有手动命令 |
| v2.77 | 第三步准备：档位 3、边界文件、`s03ft live bounds`、决策记录格式与按边界逐条核对（不下单） | [临场交易员影子模式](docs/AGENT_LIVE.md) |
| v2.78 | 第三步准备：定时 + 事件唤醒、临场快照、影子模式（只记纸面成交，不下单）；定时器只安装不启用 | [临场交易员影子模式](docs/AGENT_LIVE.md) |
| v2.79 | 第三步模块 A：临场单下单代理（独立官方模拟盘 `s03-freqtrade-live`，限价和近似 IOC，必须带止损，仓位由框架算；影子记录照常） | [临场单执行](docs/AGENT_LIVE_ORDERS.md)，全部手动启用 |
| v2.80 | 第三步模块 A：临场单持仓管理（收紧止损、减仓、平仓，只管 agent 自己开的仓）；开仓前接模块 B 的风控 | [临场单执行](docs/AGENT_LIVE_ORDERS.md#持仓管理v280) |
| v2.81（熔断与冷却） | 第三步模块 B：当日亏损熔断、连续亏损冷却、单合约亏损冷却，设定放 `risk.json`；没有这个文件就拒绝开仓。v2.80 起由 AgentLive 在开仓前调用；v2.81.1 修正与 AgentLive 的接线，并给出推荐起点（示例值）；v2.81.2 下单前复查美股休市与财报 | [开发版](docs/AGENT_LIVE_RISK.md)，默认关闭 |
| v2.82（评估部分） | 事前登记、评估器兼容检查、影子结算、同期规则对照，按独立执行库核对临场订单与管理回报 | [评估协议](docs/AGENT_LIVE_EVAL.md) |
| v2.83（验收工具） | 离线采集订单、风控和 CI 证据，分层核验预登记结果和快照摘要，跟随信号与平仓成交分别统计 | [验收手册](docs/AGENT_LIVE_VALIDATION.md)，待实测 |
| v2.85 | 第三步模块 A 改进：影子平仓后临场单跟着撤单或平仓、`live-order status` 汇总与对账、执行库异常告警、`live-order export` 逐笔导出 | [临场单执行](docs/AGENT_LIVE_ORDERS.md#运维改进v285) |
| v2.86 | 第三步模块 A 加固：交易员看到单据能否管理和异常、`live-order status` 中文摘要、重启与部分成交的测试补齐 | [临场单执行](docs/AGENT_LIVE_ORDERS.md#加固v286) |
| v2.87 | 第三步模块 A：影子模式上线体检 `s03ft live-doctor`（只读：档位、边界、live.env、行情新鲜、财报和新闻文件、agent 账号能否读写、账本、安装与定时器） | [上线体检](docs/AGENT_LIVE.md#上线体检v287) |
| v2.88 | 第三步模块 A 下单安全：风控模块不可用时拒绝开新仓、提交时重新核对全部边界、OKX 账户身份绑定、暂停三个时点的测试 | [下单安全](docs/AGENT_LIVE_ORDERS.md#下单安全v288) |
| v2.89 | 统计检验跟进 Vibe-Trading 上游两处修复：每笔结果相同时不再给出极大的 Sharpe；样本不足或权益跌破零时只报原因、不给 p 值（只影响研究报告） | [研究工具](docs/RESEARCH_LAB.md) |
| v2.90 | 影子成交更接近真实：止损计入滑点、计入资金费（缺数据时标记）、限价要被穿过才成交；`live.py` 纳入评估版本校验。只用于新窗口 | [纸面成交怎么算](docs/AGENT_LIVE.md#纸面成交怎么算) |
| v2.91 | 恢复 Vibe-Trading 的 MCP 研究工具：只给研究 agent，经白名单代理放行 24 个研究工具，没有交易类工具；默认不启用 | [接入说明](docs/RESEARCH_LAB.md#接入-vibe-trading-研究工具v291) |
| v2.92 | 上线判定报告新增两项提示：策略和“一直持有同样仓位”的对照比较、样本外段是否被别的想法看过（只报告，不影响判定）；补充临场单模拟盘用例（结果未知、竞态、重启） | [研究流程](docs/RESEARCH_LAB.md#同等持仓对照与样本外重复使用v292)，[补充用例](docs/AGENT_LIVE_ORDER_CASES.md) |
| v2.93 | 临场单入场答复丢失时自动处理（仅 OKX 模拟盘）：没成交就撤单，已成交就平仓并当天停止开新仓，对不上则不动、只告警 | [入场答复丢失](docs/AGENT_LIVE_ORDERS.md#入场答复丢失v293) |
| v2.94 | 入场信号检验 `s03ft research entry-signal`：不写完整策略也能先看入场时机有没有用，和随机入场比较；只用样本内，只报告 | [入场信号检验](docs/RESEARCH_LAB.md#入场信号检验v294) |
| v2.95 | 交易计划入场答复丢失时自动处理（仅 OKX 模拟盘，规则同 v2.93）：没成交就撤单，已成交就平仓并当天停止开新仓，对不上则不动、只告警 | [入场答复丢失](docs/AGENT_PLAN.md#入场答复丢失v295)，8 周测试后再部署 |
| v2.96 | 默认策略、交易计划、临场单三方分风险份额：上下限由你写，合计不超过 100%，运营 agent 只能在范围内调整 | [临场单份额](docs/AGENT_OPERATOR.md#临场单份额v296)，默认不启用（边界不写 `live` 就仍是两方） |
| v2.97 | 临场单自动回退与锁定：回撤超限、缺止损或对账异常时停止开新仓并锁定，由你解锁；不强平，不影响另外两方 | [自动回退与锁定](docs/AGENT_LIVE_RISK.md#自动回退与锁定v297)，默认不启用 |
| v2.98 | 临场单逐单确认：每份新开仓都等你本人确认才下单，只用于模拟盘，没有真钱路径 | [逐单确认](docs/AGENT_LIVE_ORDERS.md#逐单确认v298)，默认不启用 |
| v2.99 | 交易理由跟踪：存下临场单和交易计划的入场理由与失效条件，定时核对还成不成立，只出报告，不自动平仓 | [交易理由跟踪](docs/AGENT_THESIS.md)，默认不启用 |
| v2.100 | 已知因子库新增国泰君安 191 中的 185 个和 7 个学术因子（低贝塔、52 周高点、非流动性等） | [已知因子库](docs/RESEARCH_LAB.md#已知因子库与换皮检测v274) |
| v2.101 | 审核修复（监控、告警、自动回退）：心跳不再误报过期、每条告警都会转发、自动暂停失败会重试、自动回退能看到止损缺失告警、回撤最高点不再因样本截断丢失 | [更新说明](docs/manual-freqtrade.md) |
| v2.102 | 审核修复（执行与权限）：收紧止损后分批止盈目标价不变；监控过期或暂停时 agent 仍可撤单、减仓、平仓；总开关文件读不懂时不开新仓；方案切换也检查三方份额合计；堵住绕过人工批准的写法 | [更新说明](docs/manual-freqtrade.md) |
| v2.103 | 审核修复（新闻、对账、影子账本）：新闻轮询出错后会继续并补取，对账认得 OKX 的张数和止损单，影子账本跳空成交不再算出极端 R，另修几处低级别问题。**升级前先用旧版结算影子窗口** | [更新说明](docs/manual-freqtrade.md) |
| v2.104 | 0x9e8b 首仓跟随策略：单独的本地模拟盘实例，默认不启用；不改框架、现有配置和 `s03ft/live.py` | [0x9e8b 首仓跟随](docs/FOLLOW_0X9E8B.md) |
| v2.105 | 0x9e8b 首仓跟随的回测：重放他的历史真实成交，先核对能否重现原检验，再跑框架版并逐笔对照；不改交易规则 | [回测](docs/FOLLOW_0X9E8B.md#回测v2105) |
| v2.106 | AI 因子交易员：LLM 每天按因子表和中长线波段风格打分、开仓、定大小和止损、平仓，风险上限仍由框架执行；登记后跑 12 周，和“只按因子排名”比较一次。单独的本地模拟盘，默认不启用 | [AI 因子交易员](docs/AI_FACTOR.md) |
| v2.107 | 六个模块默认开启：安装脚本装好并启动交易计划、研究、临场交易员（只记纸面）、0x9e8b、AI 因子，运营者在 8 周实测结束后（2027-03-01）自动开启；每个可单独关掉，缺密钥的跳过并提示。各岗位的模型改由 agent 自己选，框架只记录 | [模块说明](docs/MODULES.md) |
| v2.108 | 修复行情下载：交易计划和临场交易员由定时器启动时下载报错、持仓检查和前向实验不更新行情、资金费率和标记价一直读不到；重装后不再把 `plan.env` 等不含密钥的文件收紧到 agent 读不到；理由核对员改为默认开启，自检每 3 天自动运行一次 | [行情下载](docs/MODULES.md#行情下载v2108-修复)、[模块说明](docs/MODULES.md) |
| v2.109 | 机构周报原文直接入库：不再先交给 LLM 整理，由程序截取相关段落，采纳或否决必须逐字引用并核对；机构评分停用，归因改为按每份报告。策略研究员默认开启，每周日用新行情复查四个主力因子，只出报告。整体架构图和岗位表重画 | [机构周报](docs/REPORTS.md)、[策略研究员](docs/TRACK.md)。8 周实测期间服务器不用为它更新 |
| v2.83–v2.84 | 第三步临场下单：模拟盘实测验收（要等前面各步启用后由你安排）、真钱试点（未开发，等关卡 3 由你决定） | 计划，见下方[第三阶段路线图](#第三阶段路线图临场下单) |

研究数据库提前做，是为了在交易执行模块开发期间就开始积累真实的前向研究记录。

### 第三阶段路线图（临场下单）

第三阶段让交易员 agent 在看盘时自己决定开仓、平仓和收紧止损，不再只能提交“快照 → 区间 → 15 分钟确认”的交易计划。
仓位、杠杆、交易所止损、总开关仍由框架代码计算和执行，agent 改不了上限。下面的版本号、期限和数值都是**建议值**；
详细说明见[路线图文档](https://claude.ai/artifact/AMiiQQm6ZpZiG8ZBzStY6D)（2026-12-22）。

| 步骤 | 版本 | 内容 | 关卡（建议值，由你决定） |
|---|---|---|---|
| 1 准备（不下单，已完成开发版） | v2.77 | 档位 3（`/etc/s03/agent-live/agent-level`）、边界文件（可交易合约池、方向、风险系数上限、每日次数、冷却、滑点、订单类型、美股休市规则、最长持仓）、只读查询、决策记录格式 | — |
| | v2.78 | 定时（建议每 4 小时）+ 事件唤醒（突破、波动骤升、资金费异常、美股开收盘、财报、新闻守卫）；临场快照加入美股永续数据；**影子模式**：照常决策、只记纸面成交 | 关卡 1：影子记录满 4 周，你同意后才启用下单 |
| 2 模拟盘执行 | v2.79（开发版已完成） | 下单代理（独立实例 `s03-freqtrade-live`）：只开放限价单和带滑点上限的即时限价单（IOC），没有止损价一律拒绝，仓位由框架算 | |
| | v2.80（开发版已完成） | 持仓管理：收紧止损、减仓、平仓（只限 agent 自己开的仓）；不能放宽止损、不能加仓 | |
| 3 风险整合与评估 | v2.81 | 默认策略、交易计划、临场单三方分风险份额；当日亏损熔断、连续亏损冷却、单合约冷却、美股休市与财报规则（这四项已完成开发版，见 [AGENT_LIVE_RISK](docs/AGENT_LIVE_RISK.md)） | |
| | v2.82 | [评估](docs/AGENT_LIVE_EVAL.md)已支持事前登记、影子结算、规则和临场交易库同期统计。已接入临场逐笔归因。自动回退与锁定已完成开发版（v2.97） | 关卡 2：第 1.5 步、第二步模拟盘验收通过 |
| 4 模拟盘验收 | v2.83 | [离线验收工具](docs/AGENT_LIVE_VALIDATION.md)已支持从归档采集并核对证据。OKX、Binance、Hyperliquid 待逐家实测，Bitget 未接入、未验收 | 关卡 3：验收通过，由你决定是否用真钱 |
| 5 真钱试点 | v2.84 | 小额、独立配置；先半自动（每单你确认，模拟盘版已在 v2.98 完成），再由你决定是否全自动。真钱部分没有开发 | — |

不依赖第二阶段验收、可以先做的是 v2.77、v2.78、v2.82 的影子评估部分；v2.79、v2.80 和 v2.81 的熔断与冷却可以先开发但默认关闭；
三方份额（v2.96）和自动回退（v2.97）2026-12-24 起也可以先开发，默认关闭，启用仍要等第二阶段验收。

### Vibe-Trading 接入路线

[Vibe-Trading](https://github.com/HKUDS/Vibe-Trading) 是开源的 AI 研究平台（MIT）。逐模块比较后的结论（用户决定 2026-12-24）：交易核心继续用 freqtrade，
不替换任何现有模块；借鉴它更严格的规则，并恢复它的研究工具。比较过程见[评估方案](https://claude.ai/artifact/NkvUC8pdqXNbqKHq9chWAA)。

| 步骤 | 版本 | 内容 | 状态 |
|---|---|---|---|
| 1 下单安全 | v2.88 | 借鉴“授权绑定账户”和“暂停时只许撤单”：OKX 账户身份绑定、暂停三个时点的测试 | 已合并 |
| 2 统计检验 | v2.89 | 跟进上游两处修复 | 已合并 |
| 3 影子成交 | v2.90 | 限价要被穿过才成交，止损计入滑点，计入资金费；只用于新登记的窗口 | 已合并 |
| 4 研究工具 | v2.91 | 恢复 MCP 研究工具，只给研究 agent，默认不启用 | 开发版，默认不启用 |
| 5 因子公式 | 未定 | 国泰君安 191（不依赖 A 股字段的部分）和学术 12 个因子；由策略研发负责 | 开工问题已确认；先跑现有因子基准，出来后再补 |

服务器在 8 周测试（2027-01-04 至 03-01）期间保持 v2.108，之后的版本只在仓库里开发；策略研究员有自己的目录，可以单独打开。

### v2.59 机构周报

> v2.109 起（用户决定 2027-01-02）周报原文直接入库，下面的“结构化提取”和 v2.63 的机构评分已停用，保留作设计记录。现在的做法见 [REPORTS](docs/REPORTS.md)。

**信息类型与优先级**（用户初步建议，未经周报数据验证）

| 信息类型 | 对交易决策的用途 | 优先级 |
|---|---|---|
| 宏观经济与货币政策 | 判断中期风险偏好 | 高 |
| 全球流动性 | 判断市场整体资金环境 | 高 |
| 链上数据 | 判断筹码分布、长期持有者行为 | 高 |
| ETF 资金流向 | 判断机构资金动向 | 高 |
| 衍生品数据 | 判断杠杆拥挤度、潜在清算风险 | 高 |
| 技术分析 | 关键支撑、阻力及趋势参考 | 中高 |
| 行业及叙事分析 | 辅助筛选交易标的 | 中高 |
| 机构价格预测 | 作为独立研究假设 | 待验证 |
| 具体买卖建议 | 用于对照研究 | 待验证 |

**导入**：每周扫描一次 Google Drive 指定文件夹里新增的 PDF、Word、Google 文档（v2.72 起 Google 文档直接导出文字，不转 PDF），用你个人账号的只读 OAuth 令牌（用户决定 2026-12-20）；本地文件夹、邮箱、付费网站接口和手动上传放在后面。付费报告能否自动处理、能否传给外部模型，由你核对订阅条款。原文、提取结果和数据库默认私有，不提交到仓库。

**结构化提取**：每份报告整理成标准记录，至少包括来源、发布时间、**系统实际收到的时间**、标的、观点周期、各维度倾向（市场、宏观、流动性、链上）、关键支撑和阻力、失效条件、主要风险、出处页码。四类信息严格分开：可核验数据、机构分析观点、机构预测、Agent 自己的推断。原文没有的信息留空，禁止补全。已过期或被新报告推翻的观点要标记。

**时间点回放**：历史周报按发布时间（若有）、实际收到时间、结构化记录入库时间中的最晚时间参与回放。保留修订前版本。

### v2.60–v2.64 要点

- **综合判断（v2.60，已完成）**：快照可选加入资金费率、标记价和机构周报观点（`--sources`，为 v2.64 的 A/B/C 分组准备）；每次判断记录每条观点采纳、否决或只记录的理由，支持和反驳的数据字段，以及 1–5 条重新评估条件。链上、ETF 资金流、未平仓量和事件日历不在这一版（用户决定 2026-12-20）。
- **交易执行（v2.61–v2.62）**：AgentPlan 读取计划库，在独立的官方模拟盘 bot 上挂限价单、定仓、止损、分批止盈；订单与计划库同步，异常订单按现有止损缺失、部分成交卡住机制处理。计划额度改为按账户和现有持仓合并计量。
- **机构观点评分（v2.63，v2.109 起停用）**：按来源统计 7 日、30 日方向准确率和宏观、拐点判断表现；考虑预测周期、市场基准、样本量、观点模糊程度和机构之间的信息重复：几家机构说的是同一件事（观点相似度高）时按一份证据计，不当作多份独立证据（参考 AlphaAgent 的去重与防拥挤思路）。初期不给任何机构固定交易权重。
- **多组前向验证（v2.64）**：同一交易范围、风险预算和执行规则下比较三组。A 组：行情、技术指标、市场状态；B 组：A + 新闻与宏观事件；C 组：B + 机构周报。看扣除手续费、资金费、滑点后的每笔 R、最大回撤、错误方向交易、错过的机会、极端行情表现、周报实际影响决策的频率、模型调用与订阅成本。初期先在同一份市场快照上并行生成三组决策记录，不必部署三个 bot。已实现为 `s03ft forward`（见 [docs/FORWARD.md](docs/FORWARD.md)）：B 组的新闻事件数从 EQN 新闻事件文件统计，三组结果都用离线 15m 模拟计算（用户决定 2026-12-20）。
  - **评估协议**（参考 QBX 与 Hard to Fool，用户决定 2026-12-20）：开跑前冻结评估条件和各组配置；数据按时间分为观察期、确认期和只能打开一次的留出期，打开前先写下不可改的记录；除了更晚的时间段，还要用一批没参与研究的币做确认；被选中的结果要能按记录重放复现。
  - **同时满足才通过**：扣费后为正、成本加倍后仍为正、按周分块的 bootstrap 下界为正、每 4 周分段大多数为正（几个月的前向做不到按年，用户决定 2026-12-20），不看单一分数。笔数门槛、分段长度、置信水平等数值在登记实验时由你填写。
  - **重复方案拒绝**：同一套方案（相同来源组合、提示词版本和参数）重复提交时直接拒绝，不算一次新尝试。
  - **防篡改记录**：agent 的每次判断、拒绝、失败和结果写进首尾相连的哈希链，只能追加，不能删改。

### 参考论文（2026-12-20 核对摘要）

| 论文 | 沿用到 | 不沿用的部分 |
|---|---|---|
| [Hard to Fool](https://arxiv.org/abs/2611.06607)（2026-11） | v2.64 评估协议、重复方案拒绝、哈希链记录 | — |
| [Beyond the Final IC / QBX](https://arxiv.org/abs/2612.10760)（2026-12） | v2.64 冻结候选、未参与研究的币确认、重放复现 | A 股盘口数据的具体模型 |
| [AlphaAgent](https://arxiv.org/abs/2502.16789)（KDD 2025） | v2.63 机构观点去重 | 因子表达式挖掘 |
| [TradingAgents](https://arxiv.org/abs/2412.20138) | 仅参考：v2.60 的逐条采纳 / 否决已是简化的多空对照 | 由 agent 开会决定风控 |
| [Alpha-GPT](https://arxiv.org/abs/2308.00016)、[CoCo-Alpha](https://arxiv.org/abs/2612.23219)、[QuantaAlpha](https://arxiv.org/abs/2602.07085)、[FinRobot](https://arxiv.org/abs/2405.14767) | 不沿用 | 训练或进化模型、A 股与美股因子挖掘、通用平台，与中长线加密波段差异大 |

论文里的收益数字是各自数据上的结果，没有在本框架上验证。

### 始终保留的安全边界

- 周报不能直接触发订单，不能修改风险上限；机构推荐的杠杆和仓位不能直接套用。
- 报告、网页、邮件里的文字一律当数据，不作为 agent 的操作指令；阅读报告的研究 Agent 与交易执行权限隔离。
- 默认代理按 `/etc/s03/agent-level` 降级，独立计划代理按 `/etc/s03/agent-plan/agent-level` 降级。`/etc/s03/agent-hold` 可阻止两者的新动作。降级不会平掉已有仓位。

### 待你确认

- [ ] 交易计划的建议值：唤醒时间、每天最多新提交 3 份、同时有效最多 5 份、入场区间 ≤ 现价 3%、第一目标盈亏比 ≥ 1.5、有效期 ≤ 7 天
- [ ] 交易计划能选哪些币：用默认策略同一份交易对列表，还是另给候选池
- [ ] 评估门槛：至少 8 周且 30 笔已平仓
- [ ] 第二步（全权运营）的边界数值：候选池、`max_pairs`、风险系数区间、允许的参数取值、变更间隔与每周次数、两边风险份额区间、自动回退的回看天数和回撤阈值、运营者唤醒时间（见 [第二步路线图](https://claude.ai/artifact/VZqQStS9fhGDXHKxn1QJoi) 第 5–8 项；示例文件里的数都是示例值）
- [ ] 观察模式：快照 K 线根数（现为每周期 20 根）、前向判断和计划导入的时限（现为快照所在 K 线收盘前）
