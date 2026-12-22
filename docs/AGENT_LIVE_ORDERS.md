# 第三阶段模块 A：临场单执行（v2.79–v2.80 开发版）

v2.79 让交易员 agent 的临场决定在**独立官方模拟盘**上真正下单。没有真钱路径；是否放开真钱是路线图里关卡 3 之后、由你决定的事（v2.84）。
用户决定 2026-12-22（7 个问题都按推荐）：新建独立实例、只认官方模拟盘、影子记录照常并行、限价和近似 IOC、仓位由框架算、
没有止盈目标、边界 `mode` 加 `testnet`。

## 流程

1. 定时器唤醒交易员（v2.78，`s03-hermes-live scan`），交易员返回决定。
2. `s03ft live record` 按边界逐条核对，记进影子账本（纸面成交照常记，用于 v2.82 对照）。
3. 边界 `mode = "testnet"` 时，唤醒脚本把**已接受的开仓决定的编号**交给本机临场代理：`s03ft live-order submit <决定编号> <唤醒编号>`。
4. 临场代理（`monitor/live_gate.py`，127.0.0.1:8776，只开 `POST /live`，独立令牌 `S03_LIVE_GATE_TOKEN`）按编号从影子账本重新读出决定，
   核对授权和目标 bot 后写进执行库 `/var/lib/s03-ft-live/execution.sqlite`。请求里不能带价格、数量、杠杆或交易所。
5. 独立 bot `s03-freqtrade-live`（策略 `AgentLive`，1 分钟 K 线）在下一根 K 线发出入场信号；下单前再查一次授权、最新价、账户风险，
   占用一次后下限价单。仓位、杠杆、交易所止损、总开关、最长持有都由框架执行。

## 订单规则

| 项目 | 规则 |
|---|---|
| 限价单 | 价格 = 交易员给的限价；挂到 `limit_valid_min` 到期撤单 |
| IOC | 价格 = 影子参考价按 `max_slippage_bp` 放宽后的上限（与影子纸面成交价相同）；必须在决定后 300 秒（示例值，`IOC_WINDOW_S`）内占用，挂单后第一次超时检查就撤（近似“立即成交否则撤销”） |
| 市价单 | 不开放 |
| 下单前复查 | 最新成交价不超过 30 秒（示例值，`QUOTE_AGE_S`）；多单最新价不高于下单价、空单不低于；最新价越过止损则作废 |
| 止损 | 必须有；止损距离要在框架的 `stop_min_pct`–`stop_max_pct` 之内，否则框架拒绝 |
| 仓位 | 单笔风险（`fw_limits.risk_per_trade`）× 交易员的 `risk_scale` × 风险份额（分配文件的 `live`，没有时 = 1，三方份额由模块 B 做）× 弹性风险等，按止损距离换算 |
| 账户风险 | 已有临场单的止损风险只算一次，加本单不超过 `max_open_risk` × 份额；未匹配的持仓、缺少交易所止损都拒绝 |
| 次数 | 每份决定只尝试一次；当天（UTC）不超过 `max_new_per_day`，活动单不超过 `max_open`；同一合约只能一份；占用中或撤单待核对时不接受下一笔 |
| 离场 | 止损、框架强制离场（总开关、最长持有等），以及交易员的收紧 / 减仓 / 平仓（v2.80，见下节） |
| 风控（模块 B） | 占用前调用 `s03ft.live_risk.allow_entry`（当日亏损熔断、连续亏损冷却、单合约冷却）；模块 B 合并前这一步放行 |

订单证据（`order_history`）只追加，和第 1.5 步同一套核对规则（见 [AGENT_PLAN 的订单同步与恢复](AGENT_PLAN.md#订单同步与恢复)）：
`pending` / `partial` / `verify_cancel` / `cancelled` / `stop_missing` / `protected` / `reduced` / `closed`。

## 持仓管理（v2.80）

交易员对影子持仓给出 `tighten` / `reduce` / `exit`，`s03ft live record` 按边界核对通过后，唤醒脚本把这条决定的编号交给临场代理
（`s03ft live-order manage <决定编号> <唤醒编号>`）。代理从影子账本读出决定，找到同一份开仓决定对应的临场单，记成请求；AgentLive 在自己的循环里执行。

| 动作 | 规则 |
|---|---|
| 收紧止损 | 只能比当前止损更紧（多单更高、空单更低），还要离当前价至少 `stop_min_pct`；由框架的 `tighten_stop` 执行，交易所止损随之更新 |
| 减仓 | 按剩余仓位的比例（0–1，不含 1）下一笔离场单，每个请求只下一次 |
| 平仓 | 走框架的离场流程平掉这份单；平仓请求之后不再接受其他请求 |
| 共同 | 只管本策略自己开、已成交且有交易所止损的单；同类请求上一次没执行完时不接受新的；减仓和平仓减少风险，撤权后也执行，收紧在撤权后不再执行 |

每个请求的执行结果只追加记录：`applied`、`not_tighter`、`too_close_to_price`、`not_authorized`、`reduce_signalled`、`not_reducible`、`exit_signalled`。
`s03ft live-order show <单据编号>` 看请求和结果，`current_stop` 是已生效的止损。

交易员在 testnet 模式下的输入多了 `live_orders`（模拟盘上的实际单据）。纸面持仓和实际单据可能不同（例如限价没成交、成交价不同），
管理请求以实际单据为准；两者的差别由模块 C 的评估统计。

## 命令

```
s03ft live-order submit <决定编号> <唤醒编号>   # 通常由 s03-hermes-live 调用
s03ft live-order manage <决定编号> <唤醒编号>   # v2.80：收紧 / 减仓 / 平仓，通常由 s03-hermes-live 调用
s03ft live-order list                           # 活动单（只读）
s03ft live-order show <单据编号>
s03ft live-order cancel <单据编号>              # 撤未成交的单；已成交不能用它平仓
```

## 启用步骤（你在服务器上操作，全部手动）

模板在 `deploy/agent-live/`，install.sh 不会安装或启动它们。

1. 准备独立官方模拟盘账户（Binance Demo、OKX Demo、Hyperliquid testnet 之一）和**只有模拟资金权限**的测试凭据，写进 `/etc/s03/agent-live/testnet.env`（不进仓库）。
2. 写 `/etc/s03/agent-live/ft-config.json`：以 `user_data/config-testnet-*.json` 为起点，要求 `strategy=AgentLive`、`bot_name=s03-freqtrade-live`、
   `initial_state=paused`、逐仓永续、`timeframe=1m`、`db_url=sqlite:////var/lib/s03-ft-live/tradesv3.agent-live-testnet.sqlite`、
   API 只监听 `127.0.0.1:8082`、限价入场、交易所止损、`fw_entry.limit_fallback=skip`、`position_adjustment_enable=true`、
   `max_entry_position_adjustment=0`、`use_exit_signal=true`、独立的 `fw_kill_switch`（`enabled=true`，`daily_dd_pct` 由你设定）和 `fw_limits`（由你设定）。
   root 拥有、组和其他用户不可写。`s03ft.live_preflight` 会在启动前离线检查这些。
3. 边界文件 `/etc/s03/agent-live/bounds.json` 的 `mode` 改为 `testnet`，`exchange` 与模拟盘一致。
4. 初始化执行库（只做一次，拒绝覆盖）：
   `sudo -u s03trader /opt/s03/venv/bin/python -c "from s03ft import live_order; live_order.init_book()"`（先 `sudo install -d -o s03trader -g s03trader -m 0750 /var/lib/s03-ft-live/user_data`）。
5. 令牌：生成一个 ≥ 24 字符的随机串，写进 `/etc/s03/agent-live/gate.env`（`S03_LIVE_GATE_TOKEN=...`，只给代理）和 `/etc/s03/agent-live/gate.token`（只给 agent 账号读）。
6. 让代理只读影子账本：`sudo setfacl -m u:s03trader:rx /var/lib/s03-live && sudo setfacl -m u:s03trader:r /var/lib/s03-live/shadow.sqlite`。
7. 复制 `monitor.example.toml` 为 `/etc/s03/agent-live/monitor.toml` 并填合约；三个单元（`s03-freqtrade-live`、`s03-ft-live-gate`、`s03-ft-live-monitor`）复制到 systemd 后手动启动，
   bot 启动后保持暂停，核对无误再解除暂停。

停用：边界 `mode` 改回 `shadow`、`enabled=false`，或 `touch /etc/s03/agent-hold`（全局暂停 agent 操作），或停掉三个单元。撤权后已有持仓的保护（止损、对账）照常。

## 给其他模块

- 执行库表结构见 `s03ft/live_order.py` 的 `SCHEMA`（`orders`、`audit`、`order_history`、`entry_request`），模块 C 只读。
- 框架新增钩子 `entry_risk_scale(entry_tag)`（默认 1），AgentLive 用它乘上交易员的 `risk_scale` 和风险份额。
- 风险份额读分配文件的 `live` 键；三方份额（`default` / `plan` / `live`）的写入和熔断接口由模块 B 提供，接好前 AgentLive 只读这个键。
