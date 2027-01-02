# AgentPlan · v2.95 开发版

## 执行规格

独立官方模拟盘 bot 接受另行授权的交易员 Agent 提交的计划。每个实例绑定 Binance Demo、OKX Demo 或 Hyperliquid testnet 中的一家。默认关闭，没有指定交易所、账户、合约、风险金额或交易频率。本版不引入选币规则或收益假设。

1. 代理只接受独立授权生效后形成、仍在提交窗口内的前向多空判断。交易员必须通过独立接口发起一次新的提交。观察角色没有提交权，原始记录仍为 `executable=false`。离线实验计划簿、回放、观望和缺报均不能直接下单。
2. 提交后等待 15 分钟 K 线收盘。收盘价必须在区间内。多头低点或空头高点触及失效价即作废，失效优先于入场。策略的 `plan_trigger` 可附加条件，当前周期固定为 15 分钟。
3. 挂单前再次核对所选模拟盘的最新成交价、合约、时间戳、有效期、授权、方向、仓位及总风险。最新价须在区间内，取整后限价不能劣于计划价。拒绝市价入场、加仓和强制入场。仓位、杠杆和交易所止损沿用框架。
4. 成交后按绝对目标价和初始仓位比例分批止盈。最后一个目标退出剩余仓位，保护性止损和框架强制离场优先。撤权、到期和降级不会强行平掉持仓。v2.65 起交易员可以收紧止损或请求平掉这份计划自己开的仓，见[成交后管理](#成交后管理v265)。
5. 框架通过全部检查后才在 SQLite 事务内占用计划。每份计划只允许一次尝试。自动核对失败时保留占用，等待人工对账。

## 隔离与授权

[模板目录](../deploy/agent-plan/)在现有安装脚本的 systemd 安装路径之外，不会随主程序安装。v2.107 起由 `sudo s03-modules on plan` 安装和启动（安装时默认运行，密钥由你填，见 [MODULES](MODULES.md)）。模板沿用宿主服务用户 `s03trader`，仅隔离应用数据与访问入口，不提供单独的系统用户安全边界。

| 项目 | 独立实例 |
|---|---|
| 交易 bot | `s03-freqtrade-agent`，仅使用测试账户，API 只监听 `127.0.0.1:8081` |
| 交易库 | `sqlite:////var/lib/s03-ft-agent/tradesv3.agent-testnet.sqlite` |
| 执行记录 | `/var/lib/s03-ft-agent/execution.sqlite`，仅供受信任服务使用 |
| 输入记录 | 代理只读 `/var/lib/s03-plan-input/observations.sqlite`。受信任的观察工具通过 `S03_OBSERVATIONS_DB` 指向同一文件 |
| 计划代理 | `127.0.0.1:8775`，只接受独立令牌认证的 `POST /plan`。默认代理不接受计划请求 |
| 监控 | `/var/lib/s03-ft-agent/alerts.jsonl` 与 `alerts.health.json`，不复用默认监控心跳 |
| 权限 | `/etc/s03/agent-plan/agent-level` 与同目录 `policy.json` 须 root 所有，组和其他用户不可写。仅档位 `1.5` 且显式启用才允许提交 |
| 停止 | 全局 `/etc/s03/agent-hold`、降级、撤权、心跳过期或总开关触发时拒绝新入场。已挂余单由框架请求撤销，成交与撤单可能同时发生。设了 `agent-hold` 或心跳过期时，代理仍接受撤单和平仓请求（v2.102，只减少风险），收紧止损照旧拒绝；降级、撤权和总开关触发时全部拒绝 |

默认方案切换和恢复代理不能控制 AgentPlan。文件路径及 bot 名无法证明交易所账户隔离，需由管理员核实独立账户和凭据。管理员目录、服务代码和观察数据源均属于信任边界。Agent 不得获得修改这些文件和执行库的权限。

## 启用前的管理员核对事项

> v2.107 起没有独立实例时，`s03-modules` 会按第 1 到 7 条准备好 OKX 官方模拟盘的全部文件，只留第 6 条的交易密钥和解除暂停给你。用其他交易所或自己的数值时按下面手动做，已有的文件不会被改。

1. 单独准备用户目录 `/var/lib/s03-ft-agent/user_data` 及独立配置 `/etc/s03/agent-plan/ft-config.json`。以所选的 `user_data/config-testnet-*.json` 为起点，保留官方模拟环境地址、请求头、沙盒签名和禁用 WebSocket 的配置。官方模拟盘走 Freqtrade 的 live 代码路径，必须同时通过 `fw_testnet_only`、同步及异步客户端的实际环境检查。仅使用无真实资金权限的测试凭据。
2. 要求 `strategy=AgentPlan`、`bot_name=s03-freqtrade-agent`、`initial_state=paused`、逐仓永续、独立交易库及本地 API。使用限价入场、交易所止损、`fw_entry.limit_fallback=skip`、`position_adjustment_enable=true`、`max_entry_position_adjustment=0`、`use_exit_signal=true`，关闭强制入场。不得叠加默认 bot 的配置。模板中的离线预检会拒绝额外覆盖文件及非凭据类 Freqtrade 环境变量。
3. 用户设定 `fw_limits.risk_per_trade` 和 `fw_limits.max_open_risk`，核对净敞口、持仓数、方向和交易池。要求独立的 `fw_kill_switch.enabled=true` 和用户明确指定的 `daily_dd_pct`，状态文件使用独立用户目录下的 `fw_kill.json`。模拟余额由测试账户提供。
4. 参考 [policy.example.json](../deploy/agent-plan/policy.example.json)。指定 `exchange`、`pairs`、`allowed_sources`（至少含 `market`，可分别授权 `derivs` 和 `research`）、UTC 授权起点 `authorized_from`、每日上限 `max_daily`、活动上限 `max_active`、有效分钟数上限 `max_valid_minutes`、区间最大宽度 `max_zone_pct`（百分数）、首目标最低毛盈亏比 `min_first_r` 和行情最大年龄 `max_quote_age_s`（秒）。重新授权要更新授权起点，配置变化后旧待执行计划失效。
5. 在独立的 `monitor.toml` 明确填写监控合约并核对自动暂停。现有外部监控支持 Binance、OKX，对 Hyperliquid 会回退到 Binance。心跳无法证明 Hyperliquid 行情有效。策略另查所选模拟盘最新成交价，缺少合约标识或时间戳时拒绝入场。三家实际接口返回情况须分别验证。
6. `testnet.env` 仅供交易服务使用。`gate.env`、`monitor.env` 只配置本地 API 访问权限，仅前者另含独立的 `S03_PLAN_GATE_TOKEN`。客户端从同目录 `gate.token` 读取匹配令牌。凭据不进仓库，不复用默认令牌。
7. 管理员在全新独立目录中调用 `s03ft.plan_execution.init_book()` 一次。该函数拒绝覆盖已有文件。不能用重建库解除占用。配置核验、手动启动、解除暂停、分配新角色与正式授权均需独立人工操作。v2.65 的唤醒定时器 v2.107 起由 `s03-modules` 启用，见[定时唤醒](#定时唤醒v265)。

## 提交与状态

获独立授权的交易员 Agent 收到可信调度器提供的最新编号后，可自动调用以下接口。计划内容由代理从观察库重新读取，请求不能指定订单价格、数量、额度或交易所地址。

```text
s03ft gate plan submit <wake_id> <snapshot_id>
s03ft gate plan show <plan_id>
s03ft gate plan cancel <plan_id>
s03ft gate plan list                              # v2.65：活动计划（只读）
s03ft gate plan tighten <plan_id> <新止损价> <wake_id>   # v2.65：收紧止损
s03ft gate plan exit <plan_id> <wake_id>          # v2.65：请求平掉这份计划的仓
```

- 支持 v2.55 普通快照及 v2.60 综合快照。仅核对声明的来源，不能证明输入内容真实。授权 `research` 后，综合快照中的周报摘录也会保存在私有执行库。须先核实数据使用许可，原文及提取内容不能作为命令。
- 快照必须含 15 分钟数据。区间宽度以快照最后一根 15 分钟收盘价为基准。首目标毛盈亏比未计手续费、资金费和滑点，不能作为策略收益证据。
- 同一快照不可重复建立计划。单合约不能并行多空计划。每个 UTC 日按新增记录计数，取消不返还当天提交次数。实验计划簿的额度不参与仓位计算。
- `waiting` 等待确认。需要从提交所在 K 线到最近收盘的连续数据。首根包含提交前价格，整根极值触及失效价时保守作废。成交量异常、价格不自洽或历史窗口不足时拒绝入场。无法保证捕捉两次轮询之间的每一次触价。
- `claimed` 表示已准许一次尝试，挂单和成交仍需确认。`cancelling` 表示撤销待确认。两种状态均阻止全库新增计划和下一笔占用。
- `filled` 表示入场已结束且还有仓位。部分止盈后保持该状态。`closed` 要求交易已关闭、全数离场且无未结订单。未占用计划可进入 `expired`、`invalidated` 或 `cancelled`。

## 订单同步与恢复

**升级前**，停用独立实例和计划代理，备份执行库和交易库。首次执行库写事务自动添加请求表和订单历史表，保留原计划及审计。旧版占用没有原始委托量和限价记录，升级后只能核对已有标签、计划和交易证据。不要重建库、混跑两个版本或让不同账户共用执行库。

每轮循环和成交回调共用同一条对账路径。按完整计划号、交易所、合约、方向、交易编号和入场单号核对，新请求另查原始数量、价格和标签。回调丢失时从 Freqtrade 未平交易及相关历史交易补记。相同快照不重复写入。撤权后仍可核对存量，不能自动恢复暂停、补单或重挂。

使用 `s03ft gate plan show <plan_id>` 查询。主状态看 `state`，最近一次订单变化看 `last_order_phase` 和 `last_order_change`。变化时间不能证明心跳正常或订单仍有效。

| 最近订单阶段 | 解释与处理 |
|---|---|
| `unverified` | 尚无可绑定的订单证据。进程在占用与记录订单号之间中断时出现。OKX 由 v2.95 自动查清，其他交易所保留占用，人工核对 |
| `pending` / `partial` | 挂单或部分成交。部分成交按原有规则请求撤余单，卡住时沿用 `entry_partial_stuck` 告警 |
| `verify_cancel` / `cancelled` | 本地零成交撤单待核实 / 已核实。交易记录消失后，只查询此前绑定的模拟盘订单。须编号、合约、方向、类型和数量一致，交易所明确终止且成交量为零，刷新账户也无该合约持仓，才释放占用 |
| `stop_missing` | 已有仓位，未发现足量的在挂止损。拒绝新增风险，沿用框架止损检查和监控的 `stop_missing` 告警 |
| `protected` / `reduced` | 本地订单记录显示有覆盖持仓的止损单，后者已经减仓。仍须由交易所确认止损实际有效 |
| `closed` | 入场与离场成交量核平，无待结订单 |

### 入场答复丢失（v2.95）

freqtrade 先向交易所下单，收到答复后才写本地交易。答复丢失时计划停在已占用、本地没有交易，成交的仓位也没有止损。
AgentPlan 每轮发现这种计划就向交易所查清，**只撤单或平仓，不重新下单**。处理规则、时限和临场单完全相同，见[临场单的规则表](AGENT_LIVE_ORDERS.md#入场答复丢失v293)。

- 只支持 OKX，其他交易所仍只告警。撤权或暂停后仍会执行，因为只减少风险。
- 自动平仓后，当天（UTC）不接受新计划，等待中的计划也不入场，次日自动恢复。已有持仓照常管理。
- 这笔盈亏不在 freqtrade 交易库里，`agent report` 和归因看不到。`s03ft gate plan list` 的 `lost_entries` 显示最近 7 天的结果、成交价和手续费，`entry_blocked` 显示是否停止开仓。
- 处理期间不核对账户身份（账户绑定只有临场单有）。**有计划处于 `claimed` 时不要更换 API 密钥对应的账户**，否则可能把旧账户里的单当成没有到达。
- 部署时：现有的监控配置不会被覆盖，要手动加 `plan_book = "/var/lib/s03-ft-agent/execution.sqlite"`，才有 `live_entry_recovered` 和 `live_book_stuck` 告警。

**账户风险**按独立实例计算。等待中的计划占用计划名额，尚未占用资金。尝试入场时刷新钱包，将账户仓位与未平交易、已成交计划逐一匹配。已有仓位的止损风险只算一次，再加本次拟入场的止损风险，合计不得超过按权益和现有风险缩放计算的总额度。浮亏扣减预算，浮盈不提高预算。未知持仓、未完成的入场或离场、缺少保护、钱包刷新失败均拒绝开仓。额度和交易限制仍由用户设定。

**人工核对**时查看独立实例日志、交易库、执行库的 `audit` 与 `order_history` 以及模拟盘订单和持仓。遇到订单失联、同一计划对应多笔交易、回报矛盾或成交量回退时，先保持暂停，保留两库和原始回报。不得按超时推断撤单。本机制不扫描其他账户或手动委托，不替代账户隔离。

## 定时唤醒（v2.65）

`s03-hermes-plan`（安装到 `/usr/local/lib/s03/`）把观察员、交易员和计划代理串起来。模型都经 `s03-hermes-wake` 调用，只开 delegation，没有命令工具；调用计划代理的是脚本本身，且只用 `s03ft gate plan`，不调用默认代理，也不调用 freqtrade 的 forceenter / forceexit。

| 定时器（v2.107 起默认启用） | 时间（示例值） | 做什么 |
|---|---|---|
| `s03-wake-plan.timer` | 每天 00:16 UTC | `analyze`：`freqtrade download-data` 更新公开行情（K 线、资金费率、标记价）→ 每个交易对一份快照 → 观察员判断 → 判断为多或空时交给交易员 `s03-plan-trader` → 交易员选 submit 时调用 `gate plan submit` |
| `s03-plan-check.timer` | 每 4 小时的第 1 分钟 | `check`：`gate plan list` 取活动计划，有要检查的就先更新这些交易对的行情（v2.108；以前不更新，快照会因行情过期被拒），每份取一份新快照交给交易员，按返回的 hold / cancel / tighten / exit 调用代理 |
| `s03-plan-report.timer` | 每周一 01:00 UTC | `report`：上一周的 `s03ft agent report`，见[周报](#周报v265) |

- **时效**：判断和提交都要在快照所在的 15 分钟 K 线内完成（v2.60）。脚本在交易员前、提交前各核对一次，过了就记为 `timeout`，不提交。
- **交易员默认放弃**。返回的 JSON 字段、动作和计划状态不符（如对未成交计划请求平仓、对已成交计划撤单、放宽或缺少止损价）时视为无效，不调用代理。
- **代理拒绝照实记录**，不换方式重试。一个交易对失败不影响其他交易对。
- **记录**：每一步（下载、快照、观察、交易员决定及理由、置信度、耗时、代理返回）追加到 `S03_PLAN_DECISIONS`（jsonl，默认是运行账号的 `~/.local/state/s03/plan-decisions.jsonl`）。
- **配置**：`/etc/s03/plan.env`（参考 [plan.env.example](../deploy/plan.env.example)，不含密钥）。交易所、交易对和数据来源要与 `policy.json` 一致，不一致时代理拒绝。
- **权限（由你决定）**：唤醒以 Hermes 的 agent 账号运行。它需要写观察库（`S03_OBSERVATIONS_DB`，代理只读同一文件）和行情目录，`s03ft gate plan` 需要读 `/etc/s03/agent-plan/gate.token`。脚本本身不读令牌。给不给这些权限、用哪个账号，属于部署决定。

启用顺序（root 命令，先自己核对）：完成上面的管理员核对、填好 `/etc/s03/plan.env`，先手动跑一次 `sudo -u <agent 账号> /usr/local/lib/s03/s03-hermes-plan analyze` 看记录，再 `systemctl enable --now s03-wake-plan.timer s03-plan-check.timer s03-plan-report.timer`。

## 成交后管理（v2.65）

成交后交易员只能做两件事。两者都经计划代理写进执行库的只追加请求表（`manage_request` / `manage_outcome`，升级时自动添加，保留旧记录），由 AgentPlan 策略在自己的循环里执行。

**收紧止损** `gate plan tighten <plan_id> <新止损价> <wake_id>`

- 只接受 `filled` 且最近订单阶段为 `protected` 或 `reduced` 的计划。
- 新止损必须比当前止损更紧：多头更高，空头更低。不能放宽。上一次收紧还没有执行结果时拒绝新的收紧。
- 同一份计划每次唤醒最多收紧一次（按唤醒编号去重）。
- 策略执行时再查一遍：新止损须在当前价的保护侧，且离当前价至少 `stop_min_pct`，否则记为 `too_close_to_price`；不比当前止损更紧记为 `not_tighter`；授权已撤销记为 `not_authorized`。执行成功记为 `applied`，并追加到这笔交易的 `stop_history`。freqtrade 随后替换交易所止损单，替换期间沿用 `stop_missing` 检查。
- 分批止盈目标价不变：R 倍数按成交后第一次绑定的止损换算，不随收紧移动（v2.102：成交价更优、止损被放宽到下限时也不偏）。

**请求平仓** `gate plan exit <plan_id> <wake_id>`

- 只针对这份计划自己开的、还有仓位的交易。策略下一轮循环返回离场信号 `ap_agent_exit`，按配置的离场单类型平掉剩余仓位，然后照常对账到 `closed`。
- 请求不可撤回，重复请求视为同一次；请求平仓后不再接受收紧。

## 周报（v2.65）

`s03ft agent report --since <日期> --until <日期> [--out-dir 目录]` 只读执行库、AgentPlan 交易库、默认 bot 交易库（`/var/lib/s03-ft/tradesv3.sqlite`）和决策记录，输出 JSON；给 `--out-dir` 时另写一份 Markdown。

| 部分 | 内容 |
|---|---|
| 计划交易 | 每笔 R、胜率、最大回撤（按 R 累计），按多空和交易对分；计划成交率（成交 / 提交） |
| 对照组 | 同一时间段、同一批交易对上默认策略的同样指标。两个账户的资金和名额不同，只比每笔 R 和回撤，不比总盈亏；没有交易时写“无数据”，不估算 |
| 费用分项 | 开仓手续费、平仓手续费、资金费取自交易记录；价格盈亏按净盈亏倒推，四项加总等于净盈亏。分批平仓的笔数单独列出 |
| 决策统计 | 唤醒事件、交易员的提交和放弃（含理由）、代理拒绝、超时、成交后管理请求及执行结果 |
| 调用成本 | 观察员和交易员的调用次数、失败次数、平均耗时 |
| 路线图进度 | “8 周且 30 笔已平仓”只显示进度，不自动判定，进下一步由你决定 |

R 沿用 v2.63 口径：净盈亏除以交易库记录的初始风险 `fw_init_risk`，收紧止损不改变这个分母。

## 验证

安装仓库锁定的依赖后，使用 `python -m pytest -q tests/test_v261_agent_plan.py tests/test_v262_plan_sync.py tests/test_v265_plan_manage.py tests/test_v265_plan_wake.py`。测试使用临时数据库、合成 K 线和离线客户端。所有测试阈值仅作边界样例。正式模拟验收还需独立验证行情字段、最小下单量、成交回报、部分成交保护、交易所止损、撤单与断网行为。
