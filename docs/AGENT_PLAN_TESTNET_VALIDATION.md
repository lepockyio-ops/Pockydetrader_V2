# AgentPlan 官方模拟盘验证手册（v2.61 / v2.62 / v2.65）

本手册交给执行验证的 agent 使用。目标是在官方模拟盘（Binance Demo、OKX Demo 或 Hyperliquid testnet）上，逐项确认 v2.61 的计划执行和 v2.62 的订单同步与恢复按 [AgentPlan 执行规范](AGENT_PLAN.md) 工作，并留下可复核的证据。验证结论用于决定 README 路线图中 v2.61、v2.62 能否从“已合并，默认关闭，待模拟盘验证”改为“完成”，这一改动由用户决定。

- 适用版本：Learner v2.63 及以后的 main（含 v2.61、v2.62）。G 组用例需要 v2.65 及以后。
- 只用官方模拟盘和无真实资金权限的测试账户。任何一步发现可能连到真实账户，立即停止并报告。
- 文中所有数值（风险额度、计划上限、价格偏移）都写成 `<用户设定>`。执行 agent 不得自行编造或替用户选择这些值。

## 0. 执行 agent 必须遵守

在开始前完整阅读仓库根目录的 `AGENTS.md`，以下规则在本次验证中同样适用。

| 可以做 | 不可以做 |
|---|---|
| 运行测试、`s03ft testnet check --online`、离线预检 | 运行 `freqtrade trade`、`s03ft testnet run`，或启动、重启、停止任何 systemd 服务 |
| 用 `sqlite3 -readonly` 只读查询执行库和交易库 | 写入、重建或删除 `execution.sqlite`、`tradesv3.agent-testnet.sqlite` |
| 在用户授权后，用 `s03ft gate plan submit/show/cancel` 走计划代理（客户端会自己读取 `gate.token`，执行 agent 不查看其内容） | 直接调用 freqtrade REST API 的 forceenter / forceexit，或绕过代理下单 |
| 读取日志、`alerts.jsonl`、`alerts.health.json` | 创建、读取、复制或输出 `testnet.env`、`gate.env`、`monitor.env`、`gate.token` 或任何凭据 |
| 把需要 root 的命令整理成清单请用户执行 | 修改 `/etc/s03/agent-plan/` 下的文件、`agent-level`、`policy.json`、`fw_kill.json`、`agent-hold` |
| 在测试账户页面上查看订单和持仓 | 在测试账户页面上手动下单或撤单，除非某条用例明确要求且用户同意 |

标记说明：**[用户]** 表示需要 root、凭据或服务操作，由执行 agent 列出命令，用户确认后由用户执行；**[agent]** 表示执行 agent 可以直接做。

遇到以下情况立即停止，保留现场，报告用户：订单失联、同一计划对应多笔交易、回报互相矛盾、成交量回退、出现不认识的持仓、计划代理返回与本手册不符的状态、任何疑似真实资金账户的迹象。不得按超时推断撤单，不得重试提交。

## 1. 准备（全部完成后才能进入第 2 节）

### 1.1 代码与离线测试 [agent]

```bash
cd /opt/s03/ft-s03            # 以服务器实际安装路径为准
git log -1 --oneline           # 记录被验证的提交
/opt/s03/venv/bin/python -m pytest -q tests/test_v261_agent_plan.py tests/test_v262_plan_sync.py
/opt/s03/venv/bin/python -m pytest -q
```

通过条件：两组专项测试和全量测试无失败。记录通过数、跳过数和提交号。

### 1.2 选定交易所和测试账户 [用户]

- 每轮只验证一家交易所。三家都要验收时，第 2 节对每家完整重复一遍。
- 测试账户必须是独立的模拟账户，不与默认 bot 或其他服务共用。执行 agent 只记录“用户已确认账户独立”，不读取账户凭据。
- 用户按 [AGENT_PLAN.md 的管理员核对事项](AGENT_PLAN.md#启用前的管理员核对事项) 第 1 到 7 条准备独立目录、`ft-config.json`、`policy.json`、`monitor.toml`、三份 env 文件和 `gate.token`。

`policy.json` 需要用户填写的字段（全部为用户设定，执行 agent 只核对格式）：

| 字段 | 填写说明 |
|---|---|
| `enabled` | 验证开始时为 `true` |
| `exchange` | `binance`、`okx` 或 `hyperliquid` |
| `pairs` | `<用户设定>`，建议只放 1 个流动性好的合约，便于观察 |
| `allowed_sources` | 至少 `["market"]`；要验证综合快照时加 `derivs`、`research` |
| `authorized_from` | 本轮授权起点，UTC 时间 |
| `max_daily`、`max_active`、`max_valid_minutes`、`max_zone_pct`、`min_first_r`、`max_quote_age_s` | `<用户设定>` |

`ft-config.json` 中 `fw_limits.risk_per_trade`、`fw_limits.max_open_risk`、`fw_kill_switch.daily_dd_pct` 也都是 `<用户设定>`。

### 1.3 离线检查 [agent]

```bash
s03ft testnet check --exchange <交易所> --online
stat -c '%U %a %n' /etc/s03/agent-plan/agent-level /etc/s03/agent-plan/policy.json /etc/s03/agent-plan/ft-config.json
sudo -n true 2>/dev/null && echo "注意：当前账号有免密 sudo，本手册不使用"
```

通过条件：

- `testnet check` 全部通过，且指向模拟盘地址。
- 三个文件属主为 `root`，组和其他用户不可写（权限如 `644` 或 `600`）。
- `ft-config.json` 中 `strategy=AgentPlan`、`bot_name=s03-freqtrade-agent`、`initial_state=paused`、`force_entry_enable=false`、API 只监听 `127.0.0.1:8081`。执行 agent 只读取这些非凭据字段并记录。

### 1.4 初始化与启动 [用户]

以下命令由执行 agent 列出，用户确认后执行：

```bash
# 只做一次；函数会拒绝覆盖已有文件
sudo -u s03trader /opt/s03/venv/bin/python -c "from s03ft import plan_execution as b; b.init_book()"
sudo -u s03trader /opt/s03/venv/bin/python -m s03ft.plan_preflight      # 预检，失败会拒绝启动
sudo cp deploy/agent-plan/*.service.example /etc/systemd/system/        # 去掉 .example 后缀
sudo systemctl daemon-reload
sudo systemctl start s03-ft-agent-monitor s03-freqtrade-agent s03-ft-agent-gate
```

启动后 bot 处于 `paused`。计划代理只在 bot 状态为 `running` 时接受提交，所以 B 组之前需要解除暂停；是否解除、何时解除由用户决定并执行。执行 agent 所用账号需要能读取 `gate.token` 才能提交，这一授权也由用户决定。A 组的大部分用例在 `paused` 状态下也会被拒绝，因此要在 `running` 状态下各做一次，确认拒绝来自对应的检查。

### 1.5 启动后核对 [agent]

```bash
systemctl status s03-freqtrade-agent s03-ft-agent-gate s03-ft-agent-monitor --no-pager
cat /var/lib/s03-ft-agent/alerts.health.json
sqlite3 -readonly /var/lib/s03-ft-agent/execution.sqlite "PRAGMA user_version; SELECT count(*) FROM execution;"
```

通过条件：三个服务运行中；`alerts.health.json` 的 `expires` 晚于当前时间；执行库为空。

## 2. 验证用例

每条用例按“操作、预期、证据”记录。证据至少包括：命令输出原文、`s03ft gate plan show <plan_id>` 的输出、执行库查询结果、模拟盘页面上的订单号和状态截图或文字记录。时间一律写 UTC。

常用只读查询 [agent]：

```bash
DB=/var/lib/s03-ft-agent/execution.sqlite
sqlite3 -readonly $DB "SELECT id,pair,state,submitted,expires,updated FROM execution ORDER BY submitted;"
sqlite3 -readonly $DB "SELECT seq,id,at,state FROM audit ORDER BY seq;"
sqlite3 -readonly $DB "SELECT seq,id,at,phase,detail FROM order_history ORDER BY seq;"
tail -n 50 /var/lib/s03-ft-agent/alerts.jsonl
```

计划来源：每条需要提交的用例，都先用观察流程生成一份新的前向快照和判断（`s03ft market snapshot` 加 `s03-hermes-wake s03-observer`，快照须含 `15m`），取得 `wake_id` 和 `snapshot_id`。入场区间、止损、目标由观察员给出，执行 agent 不手工改写判断内容。若某条用例需要特定价格关系（例如区间离现价较远），在报告中写明使用的快照编号和当时的价格，不伪造判断。

### A. 拒绝路径（不应产生任何订单）

这些用例先做。每条执行后确认模拟盘没有新订单，执行库没有进入 `claimed`。

| 编号 | 操作 | 预期 |
|---|---|---|
| A1 | [用户] 把 `policy.json` 的 `enabled` 设为 `false`，然后 [agent] 提交一份合格计划 | 代理拒绝，返回“计划请求未确认，请核对状态”，`alerts.jsonl` 记 `agent_plan_refused` |
| A2 | [用户] 把 `agent-level` 改为 `1.5` 以外的值，再提交 | 拒绝 |
| A3 | [用户] 创建 `/etc/s03/agent-hold`，再提交 | 拒绝；删除后恢复 |
| A4 | 提交不在 `pairs` 里的合约的快照 | 拒绝 |
| A5 | 提交使用了未授权来源的快照（例如 `allowed_sources` 只有 `market` 时提交带 `research` 的快照） | 拒绝 |
| A6 | 提交回放快照（带 `--as-of`）、观望（`wait`）判断、或缺报快照 | 拒绝 |
| A7 | 提交 `authorized_from` 之前形成的判断 | 拒绝 |
| A8 | 同一 `snapshot_id` 提交两次 | 第二次拒绝，执行库只有一条 |
| A9 | 同一合约已有 `waiting` 计划时再提交该合约 | 拒绝 |
| A10 | 当天提交数达到 `max_daily` 后再提交 | 拒绝；取消不返还次数 |
| A11 | [用户] 让监控心跳过期（停止 monitor 服务），再提交 | 拒绝；恢复后再继续 |
| A12 | 请求体中夹带价格、数量或额外字段（直接向代理发请求） | 拒绝，返回 `ok: false`，`kind` 为 `ValueError`，`alerts.jsonl` 记一条 `agent_plan_refused` |

### B. 正常生命周期

| 编号 | 操作 | 预期与证据 |
|---|---|---|
| B1 | 提交一份合格的前向多头或空头计划 | 状态 `waiting`；`audit` 有一条 `waiting` |
| B2 | 等待 15 分钟 K 线收盘且收盘价在区间内 | 状态变为 `claimed`；`order_history` 出现 `pending`；模拟盘出现一张限价单，价格不劣于计划价，标签与计划号对应 |
| B3 | 限价单成交 | 状态 `filled`；模拟盘出现交易所止损单，`last_order_phase` 为 `protected` |
| B4 | 价格到达第一目标 | 按初始仓位比例部分止盈；状态保持 `filled`，阶段为 `reduced`；止损数量随剩余仓位调整 |
| B5 | 最后目标或止损触发 | 状态 `closed`；入场和离场数量核平；模拟盘无该计划的未结订单 |
| B6 | 核对审计链 | `audit` 依次为 `waiting → claimed → filled → closed`，`one_attempt` 保证只有一次 `claimed` |

记录：从收盘到挂单的延迟、限价与计划价的差、止损单在交易所上的订单号和触发价。

### C. 作废、到期与取消

| 编号 | 操作 | 预期 |
|---|---|---|
| C1 | 提交后，价格先触及失效价（多头低点或空头高点） | `invalidated`，没有挂单。同一根 K 线同时触及入场和失效价时，失效优先 |
| C2 | 提交后一直未进入区间，直到 `valid_until` | `expired`，没有挂单 |
| C3 | 对 `waiting` 计划执行 `s03ft gate plan cancel` | `cancelled`，当天提交数不返还 |
| C4 | 计划进入 `claimed` 且限价单未成交时取消 | 先 `cancelling`，再经 `verify_cancel` 到 `cancelled`。只有交易所明确终止、成交量为零、账户无该合约持仓时才释放占用 |
| C5 | 收盘价在区间内但最新成交价已离开区间 | 不挂单，计划保持 `waiting` 或按规则作废，记录实际结果 |

### D. 部分成交、止损缺失与风险核对

| 编号 | 操作 | 预期 |
|---|---|---|
| D1 | 让限价单只部分成交（流动性低时较容易出现；无法人为制造时记“未覆盖”） | 阶段 `partial`；按规则请求撤余单；卡住时 `alerts.jsonl` 出现 `entry_partial_stuck`，自动暂停生效 |
| D2 | [用户同意后] 在模拟盘页面手动撤掉一笔持仓的交易所止损 | 出现 `stop_missing` 告警并自动暂停；新计划被拒绝；不会自动补单或恢复 |
| D3 | 已有持仓时提交新计划，使已有止损风险加新风险超过 `max_open_risk` | 新计划尝试入场时被拒绝 |
| D4 | [用户同意后] 在同一模拟账户手动开一笔不属于计划的小仓位 | 未知持仓导致拒绝开仓 |
| D5 | 让计划仓位低于交易所最小下单量（调低 `risk_per_trade` 需用户操作） | 不下单，记录拒绝原因；不得放大仓位去凑最小量 |
| D6 | 查看 `fw_kill.json` 的日内回撤逻辑：[用户] 把 `daily_dd_pct` 临时设到当前回撤以下 | 总开关触发，新提交被拒绝，已有持仓不被强制平仓 |

### E. 重启、断线与恢复（v2.62 重点）

| 编号 | 操作 | 预期 |
|---|---|---|
| E1 | [用户] 在 `claimed` 且订单已挂出时停止 `s03-freqtrade-agent`，等订单在模拟盘成交后再启动 | 启动后同步补记成交，状态到 `filled`，不重复下单 |
| E2 | [用户] 在 `filled` 时停止 bot，期间让止盈或止损在模拟盘触发，再启动 | 补记离场回报，状态正确推进到 `closed` 或 `reduced` |
| E3 | [用户] 停止 `s03-ft-agent-gate`，提交 | 客户端报告失败；执行库无新增；恢复后不自动重放 |
| E4 | [用户] 短时断开服务器网络（或屏蔽交易所地址）再恢复 | 无重复订单；同步恢复后状态与模拟盘一致；断网期间不新开仓 |
| E5 | 检查 `unverified` 阶段：若出现进程在占用后、记录订单号前中断 | 保留占用，等待人工核对，不自动释放 |
| E6 | [用户] 撤销授权（`enabled=false` 或改档位）时仍有持仓 | 新提交被拒绝；已有持仓和止损保持，不被强制平仓；存量同步继续 |

### F. 行情字段（每家交易所单独确认）

| 编号 | 操作 | 预期 |
|---|---|---|
| F1 | 在 bot 日志或策略检查结果中确认最新成交价、合约标识、时间戳都存在 | 三项齐全才允许入场；缺任何一项时拒绝 |
| F2 | 行情年龄超过 `max_quote_age_s` | 拒绝入场 |
| F3 | Hyperliquid：监控回退到 Binance 行情 | 记录这一点；心跳正常不能当作 Hyperliquid 行情有效的证据，以策略自身的最新价检查为准 |

### G. 成交后管理与定时唤醒（v2.65）

前提：B3 之后有一份 `filled`、阶段为 `protected` 的计划。`tighten` 和 `exit` 的唤醒编号每次用新的。定时器在本组验证期间不启用，`s03-hermes-plan` 由 [用户] 手动运行一次。

| 编号 | 操作 | 预期 |
|---|---|---|
| G1 | `s03ft gate plan list` | 列出活动计划及 `current_stop`、`last_order_phase`、`requests`；执行库无新增 |
| G2 | 对 `waiting` 计划执行 `tighten` | 拒绝，`manage_request` 无新增 |
| G3 | 对 `filled` 计划提交比当前止损更宽的止损（多头更低 / 空头更高） | 拒绝 |
| G4 | 提交更紧、离现价足够远的止损 `<用户设定>` | 代理返回 `seq`；下一轮循环 `manage_outcome` 记 `applied`，交易的 `stop_history` 追加一条，模拟盘止损单被替换为新价；替换期间若出现 `stop_missing` 按 D2 处理并记录；目标价不变 |
| G5 | 用同一唤醒编号再收紧一次 | 拒绝 |
| G6 | 提交离现价比 `stop_min_pct` 更近的止损 | 代理接受请求，策略记 `too_close_to_price`，止损不变 |
| G7 | 对 `filled` 计划执行 `exit` | 下一轮离场原因为 `ap_agent_exit`，按配置的离场单类型平掉剩余仓位，状态推进到 `closed`；默认 bot 和其他计划的仓位不受影响 |
| G8 | 再次 `exit` 同一计划，或在 `exit` 后 `tighten` | 前者返回 `duplicate: true`，不新增；后者拒绝 |
| G9 | [用户] 手动运行 `s03-hermes-plan analyze` | `plan-decisions.jsonl` 依次有 download、observer、trader（或 wait / timeout）；交易员选 submit 时只出现一次 `gate_submit`；超过 15m 的记 `timeout`，不提交 |
| G10 | [用户] 手动运行 `s03-hermes-plan check` | 每份 `waiting` / `filled` 计划各一次交易员决定；动作与状态不符时记 `trader_invalid`，不调用代理 |
| G11 | `s03ft agent report --since <开始> --until <结束>` | 只读；计划交易、对照组（默认 bot 无交易时写“无数据”）、费用分项和决策统计与执行库、交易库、决策记录一致 |

## 3. 结束与复原 [用户]

1. 撤销授权：`policy.json` 的 `enabled` 改回 `false`，或改档位。
2. 确认模拟盘无未结订单和持仓；有的话由用户在模拟盘手动处理并记录。
3. 停止三个服务。保留执行库、交易库、`alerts.jsonl` 和日志的副本，供复核。

## 4. 报告模板

执行 agent 按下面格式提交报告，每条结论标注证据类型（已核验事实 / 模型推断 / 未知）。

```markdown
# AgentPlan 模拟盘验证报告

- 被验证提交：<git 提交号>
- 交易所：<binance / okx / hyperliquid>，测试账户独立性：用户已确认 / 未确认
- 时间范围（UTC）：<开始> – <结束>
- 用户设定值：policy.json 与 fw_limits 的实际取值（照抄，不评价）
- 离线测试：专项 <通过数>/<跳过数>，全量 <通过数>/<跳过数>

| 用例 | 结果（通过 / 失败 / 未覆盖） | 计划号 | 证据 | 备注 |
|---|---|---|---|---|
| A1 | | | | |
| … | | | | |

## 失败与异常
逐条写：现象、时间、相关计划号和订单号、执行库与模拟盘的差异、是否已停止。

## 未覆盖的用例
逐条写原因（例如模拟盘无法制造部分成交）。

## 结论
只写哪些用例通过、哪些失败或未覆盖。是否把路线图状态改为“完成”由用户决定。
```

## 5. 通过标准（建议，最终由用户决定）

- A、B、C、E 组全部通过，D 组和 F 组除确实无法在模拟盘制造的情形外全部通过，且未覆盖项写明原因。验证 v2.65 时 G 组也须全部通过。
- 全程没有重复下单、没有未知持仓被当作计划持仓、没有在未核实时释放占用。
- 需要上线到多家交易所时，每家都完成一轮。
