# AgentPlan · v2.61 开发版

## 执行规格

独立官方模拟盘 bot 接受另行授权的交易员 Agent 提交的计划。每个实例绑定 Binance Demo、OKX Demo 或 Hyperliquid testnet 中的一家。默认关闭，没有指定交易所、账户、合约、风险金额或交易频率。本版不引入选币规则或收益假设。

1. 代理只接受独立授权生效后形成、仍在提交窗口内的前向多空判断。交易员必须通过独立接口发起一次新的提交。观察角色没有提交权，原始记录仍为 `executable=false`。离线实验计划簿、回放、观望和缺报均不能直接下单。
2. 提交后等待 15 分钟 K 线收盘。收盘价必须在区间内。多头低点或空头高点触及失效价即作废，失效优先于入场。策略的 `plan_trigger` 可附加条件，当前周期固定为 15 分钟。
3. 挂单前再次核对所选模拟盘的最新成交价、合约、时间戳、有效期、授权、方向、仓位及总风险。最新价须在区间内，取整后限价不能劣于计划价。拒绝市价入场、加仓和强制入场。仓位、杠杆和交易所止损沿用框架。
4. 成交后按绝对目标价和初始仓位比例分批止盈。最后一个目标退出剩余仓位，保护性止损和框架强制离场优先。撤权、到期和降级不会强行平掉持仓。
5. 框架通过全部检查后才在 SQLite 事务内占用计划。每份计划只允许一次尝试。状态不明时保留占用，等待人工对账。

## 隔离与授权

[模板目录](../deploy/agent-plan/)在现有安装脚本的 systemd 安装路径之外，不会自动安装、启动或重启。模板沿用宿主服务用户 `s03trader`，仅隔离应用数据与访问入口，不提供单独的系统用户安全边界。

| 项目 | 独立实例 |
|---|---|
| 交易 bot | `s03-freqtrade-agent`，仅使用测试账户，API 只监听 `127.0.0.1:8081` |
| 交易库 | `sqlite:////var/lib/s03-ft-agent/tradesv3.agent-testnet.sqlite` |
| 执行记录 | `/var/lib/s03-ft-agent/execution.sqlite`，仅供受信任服务使用 |
| 输入记录 | 代理只读 `/var/lib/s03-plan-input/observations.sqlite`。受信任的观察工具通过 `S03_OBSERVATIONS_DB` 指向同一文件 |
| 计划代理 | `127.0.0.1:8775`，只接受独立令牌认证的 `POST /plan`。默认代理不接受计划请求 |
| 监控 | `/var/lib/s03-ft-agent/alerts.jsonl` 与 `alerts.health.json`，不复用默认监控心跳 |
| 权限 | `/etc/s03/agent-plan/agent-level` 与同目录 `policy.json` 须 root 所有，组和其他用户不可写。仅档位 `1.5` 且显式启用才允许提交 |
| 停止 | 全局 `/etc/s03/agent-hold`、降级、撤权、心跳过期或总开关触发时拒绝新入场。已挂余单由框架请求撤销，成交与撤单可能同时发生 |

默认方案切换和恢复代理不能控制 AgentPlan。文件路径及 bot 名无法证明交易所账户隔离，需由管理员核实独立账户和凭据。管理员目录、服务代码和观察数据源均属于信任边界。Agent 不得获得修改这些文件和执行库的权限。

## 启用前的管理员核对事项

1. 单独准备用户目录 `/var/lib/s03-ft-agent/user_data` 及独立配置 `/etc/s03/agent-plan/ft-config.json`。以所选的 `user_data/config-testnet-*.json` 为起点，保留官方模拟环境地址、请求头、沙盒签名和禁用 WebSocket 的配置。官方模拟盘走 Freqtrade 的 live 代码路径，必须同时通过 `fw_testnet_only`、同步及异步客户端的实际环境检查。仅使用无真实资金权限的测试凭据。
2. 要求 `strategy=AgentPlan`、`bot_name=s03-freqtrade-agent`、`initial_state=paused`、逐仓永续、独立交易库及本地 API。使用限价入场、交易所止损、`fw_entry.limit_fallback=skip`、`position_adjustment_enable=true`、`max_entry_position_adjustment=0`、`use_exit_signal=true`，关闭强制入场。不得叠加默认 bot 的配置。模板中的离线预检会拒绝额外覆盖文件及非凭据类 Freqtrade 环境变量。
3. 用户设定 `fw_limits.risk_per_trade` 和 `fw_limits.max_open_risk`，核对净敞口、持仓数、方向和交易池。要求独立的 `fw_kill_switch.enabled=true` 和用户明确指定的 `daily_dd_pct`，状态文件使用独立用户目录下的 `fw_kill.json`。模拟余额由测试账户提供。
4. 参考 [policy.example.json](../deploy/agent-plan/policy.example.json)。指定 `exchange`、`pairs`、`allowed_sources`（至少含 `market`，可分别授权 `derivs` 和 `research`）、UTC 授权起点 `authorized_from`、每日上限 `max_daily`、活动上限 `max_active`、有效分钟数上限 `max_valid_minutes`、区间最大宽度 `max_zone_pct`（百分数）、首目标最低毛盈亏比 `min_first_r` 和行情最大年龄 `max_quote_age_s`（秒）。重新授权要更新授权起点，配置变化后旧待执行计划失效。
5. 在独立的 `monitor.toml` 明确填写监控合约并核对自动暂停。现有外部监控支持 Binance、OKX，对 Hyperliquid 会回退到 Binance。心跳无法证明 Hyperliquid 行情有效。策略另查所选模拟盘最新成交价，缺少合约标识或时间戳时拒绝入场。三家实际接口返回情况须分别验证。
6. `testnet.env` 仅供交易服务使用。`gate.env`、`monitor.env` 只配置本地 API 访问权限，仅前者另含独立的 `S03_PLAN_GATE_TOKEN`。客户端从同目录 `gate.token` 读取匹配令牌。凭据不进仓库，不复用默认令牌。
7. 管理员在全新独立目录中调用 `s03ft.plan_execution.init_book()` 一次。该函数拒绝覆盖已有文件。不能用重建库解除占用。配置核验、手动启动、解除暂停、分配新角色与正式授权均需独立人工操作。没有添加自动唤醒任务。

## 提交与状态

获独立授权的交易员 Agent 收到可信调度器提供的最新编号后，可自动调用以下接口。计划内容由代理从观察库重新读取，请求不能指定订单价格、数量、额度或交易所地址。

```text
s03ft gate plan submit <wake_id> <snapshot_id>
s03ft gate plan show <plan_id>
s03ft gate plan cancel <plan_id>
```

- 支持 v2.55 普通快照及 v2.60 综合快照。仅核对声明的来源，不能证明输入内容真实。授权 `research` 后，综合快照中的周报摘录也会保存在私有执行库。须先核实数据使用许可，原文及提取内容不能作为命令。
- 快照必须含 15 分钟数据。区间宽度以快照最后一根 15 分钟收盘价为基准。首目标毛盈亏比未计手续费、资金费和滑点，不能作为策略收益证据。
- 同一快照不可重复建立计划。单合约不能并行多空计划。每个 UTC 日按新增记录计数，取消不返还当天提交次数。实验计划簿的额度不参与仓位计算。
- `waiting` 等待确认。需要从提交所在 K 线到最近收盘的连续数据。首根包含提交前价格，整根极值触及失效价时保守作废。成交量异常、价格不自洽或历史窗口不足时拒绝入场。无法保证捕捉两次轮询之间的每一次触价。
- `claimed` 表示框架已准许一次尝试，不能当作挂单或成交证明。`cancelling` 表示请求撤销，尚未证明已撤。两种状态均阻止全库新增计划和下一笔占用。零成交撤单、回报丢失或崩溃后须人工对账，无自动重挂。
- `filled` 由成交回调确认，止盈按成交价与绑定止损换算。`closed` 仅在平仓回调后记录。未占用计划可进入 `expired`、`invalidated` 或 `cancelled`。
- `show` 按需检查到期，持独立令牌可在撤权后核对状态。执行库审计表记录变更，代理日志记录提交、取消与拒绝。尚无自动订单对账和恢复。

## 验证

安装仓库锁定的依赖后，使用 `python -m pytest -q tests/test_v261_agent_plan.py`。测试使用临时数据库、合成 K 线和离线客户端。所有测试阈值仅作边界样例。正式模拟验收还需独立验证行情字段、最小下单量、成交回报、部分成交保护、交易所止损、撤单与断网行为。
