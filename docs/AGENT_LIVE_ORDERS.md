# 第三阶段模块 A：临场单执行（v2.79–v2.93 开发版）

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
| 仓位 | 单笔风险（`fw_limits.risk_per_trade`）× 交易员的 `risk_scale` × 风险份额（分配文件的 `live`，没有时 = 1，v2.96 起可由运营 agent 三方分配）× 弹性风险等，按止损距离换算 |
| 账户风险 | 已有临场单的止损风险只算一次，加本单不超过 `max_open_risk` × 份额；未匹配的持仓、缺少交易所止损都拒绝 |
| 次数 | 每份决定只尝试一次；当天（UTC）不超过 `max_new_per_day`，活动单不超过 `max_open`；同一合约只能一份；占用中或撤单待核对时不接受下一笔 |
| 离场 | 止损、框架强制离场（总开关、最长持有等），以及交易员的收紧 / 减仓 / 平仓（v2.80，见下节） |
| 风控（模块 B） | 占用前调用 `s03ft.live_risk.allow_entry`（当日亏损熔断、连续亏损冷却、单合约冷却）；v2.88 起模块不可用时拒绝开新仓（之前是放行） |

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
| 共同 | 只管本策略自己开、已成交且有交易所止损的单；同类请求上一次没执行完时不接受新的；已登记的减仓和平仓减少风险，撤权后也执行，收紧在撤权后不再执行。监控过期、设了 `agent-hold` 或 AgentLive 自动暂停时，仍可提交新的减仓和平仓请求（v2.102），收紧和开仓拒绝 |

每个请求的执行结果只追加记录：`applied`、`not_tighter`、`too_close_to_price`、`not_authorized`、`reduce_signalled`、`not_reducible`、`exit_signalled`。
`s03ft live-order show <单据编号>` 看请求和结果，`current_stop` 是已生效的止损。

交易员在 testnet 模式下的输入多了 `live_orders`（模拟盘上的实际单据）。纸面持仓和实际单据可能不同（例如限价没成交、成交价不同），
管理请求以实际单据为准；两者的差别由模块 C 的评估统计。

## 运维改进（v2.85）

用户决定 2026-12-22：下面 4 项都做，版本号 v2.85。

| 项 | 说明 |
|---|---|
| 跟随影子 | 影子持仓已结束（纸面止损、交易员平仓、到期、撤销）而临场单还在时，`s03ft live-order sync` 跟着处理：已成交的记一条跟随记录（新表 `shadow_follow` / `follow_outcome`，只追加；AgentLive 以离场原因 `al_shadow_exit` 平仓，之后不再接受交易员的管理请求），等待中的撤销，已占用的改为撤单中。只减少风险，撤权后也执行。`s03-hermes-live` 在每次唤醒转交完交易员的决定后调用一次，所以交易员自己的平仓请求优先 |
| 状态与对账 | `s03ft live-order status`（只读）：开仓为何被拦（边界、暂停、监控、总开关）、模块 B 风控状态、活动单、未执行的管理请求、持续异常，以及执行库和 freqtrade 未平仓交易的两种不一致（`trade_without_order` 交易库有仓但执行库没有对应单；`order_without_trade` 执行库显示持仓但交易库没有）。只列出，不改任何东西 |
| 异常告警 | 独立监控（`s03-ft-live-monitor`）配置 `live_book` 后每轮只读执行库。缺止损、撤单待核对（本地交易消失，等交易所零成交证明）、已占用但没有订单证据、撤单中挂单还在、管理请求没人执行，持续超过 `live_book_grace_s`（120 秒，示例值）发 `live_book_stuck`（critical）。模板把它加进 `[auto_pause]`，触发时暂停新开仓 |
| 逐笔导出 | `s03ft live-order export [--book --shadow --trades]`（离线只读，不经过代理）：每份交给模拟盘的决定 ↔ 影子持仓 ↔ freqtrade 交易，含实际开仓价相对影子纸面开仓价的滑点（`slippage_bp_vs_shadow`，正数 = 比影子差）、临场 R（`close_profit_abs / fw_init_risk`）、管理请求和跟随记录。执行库记录被改动或交易方向不符时拒绝导出。供模块 C 逐笔配对，接不接由 C 决定 |

## 加固（v2.86）

用户决定 2026-12-22（按推荐）：

- 交易员输入的 `live_orders` 每份单据多了 `manageable`（已成交、有交易所止损、没有平仓请求、没有在跟随影子平仓时才为 true）和 `issues`（已持续超过宽限期的异常，同监控的 `live_book_stuck`）。`manageable` 为 false 时不要再发收紧、减仓或平仓。
- `s03ft live-order status` 不加 `--json` 时输出中文摘要：开仓是否被拦及原因、每份活动单的方向、状态、订单阶段、止损、跟随和异常、未执行请求、对账结果。
- 补了重启和部分成交的测试：已占用时重启（挂单继续跟踪；本地交易被删且交易所证明零成交才释放；交易所显示有成交则保留；完全没有证据时保留并报 `unverified`）、重启时交易已平仓、限价单部分成交后撤剩余（已成交部分有止损则为 filled，没有则报 `stop_missing`）。现有代码全部通过，没有改逻辑。
- 不改为交易所原生 IOC：freqtrade 的挂单有效方式按实例统一设定，改了会让限价单也立即撤销，保留近似 IOC。

## 下单安全（v2.88）

用户决定 2026-12-24（按推荐）。共同原则：**有疑问时只拒绝开新仓，已有持仓的止损、收紧、减仓、平仓、对账照常。**

| 项 | 说明 |
|---|---|
| 风控不可用 | `live_risk` 导入失败（任何异常）时，AgentLive 仍会启动并管理已有持仓，但不发信号、不下新单，未成交的入场挂单撤掉；临场代理拒绝提交，`live-order status` 显示原因，启动预检在日志里告警 |
| 提交时重查边界 | 除合约池、风险系数、订单类型、次数外，再核对方向、最低信心、最长持有天数。滑点上限、冷却等无法事后重算，所以边界文件在决定之后有任何改动，这份决定就作废（按文件的修改时间和状态改变时间，取较晚的），等交易员下一次决定 |
| 账户绑定 | 开新仓前确认当前凭据连的是你指定的账户，并且不是 AgentPlan 等其他 bot 的账户。原有的持仓核对在两边都空仓时查不出混用。目前只支持 OKX，Binance 和 Hyperliquid 一律拒绝开新仓 |
| 暂停的三个时点 | 补测试：占用前暂停 → 不下单；挂单时暂停 → 下一次检查撤单；暂停后、撤单前成交 → 照常记录，计划止损照常交给 freqtrade 挂到交易所。暂停后已有持仓的保护和平仓照常 |

### 设置账户绑定（你在服务器上操作）

AgentLive 必须用独立的 OKX 子账户，不能和 AgentPlan 共用。UID 是纯数字，单纯的哈希可以被穷举，所以指纹用 HMAC，密钥由你在服务器上生成。

```
sudo sh -c 'umask 027; openssl rand -hex 32 > /etc/s03/agent-live/account.key'
sudo chown root:s03trader /etc/s03/agent-live/account.key && sudo chmod 0640 /etc/s03/agent-live/account.key
sudo /opt/s03/venv/bin/s03ft live-account fingerprint      # 输入 AgentLive 子账户的 UID（不回显）
sudo /opt/s03/venv/bin/s03ft live-account fingerprint      # 输入 AgentPlan 账户的 UID
sudo install -o root -g root -m 0644 /opt/s03/ft-s03/deploy/agent-live/account.example.json /etc/s03/agent-live/account.json
sudo editor /etc/s03/agent-live/account.json               # account 填第一个指纹，forbidden 填第二个
sudo -u s03trader /opt/s03/venv/bin/s03ft live-account check
```

两个指纹相同就说明两套凭据是同一个账户，`check` 会拒绝。命令不联网、不读凭据；UID 不要发给 agent。
AgentLive 每个进程读一次账户 UID（只读请求），读不到时每 60 秒（示例值，`ACCOUNT_RETRY_S`）重试，这期间不开新仓。改了密钥要重新算两个指纹。

## 入场答复丢失（v2.93）

用户决定 2026-12-24（4 点都同意）。freqtrade 先向交易所下单，收到答复后才写本地交易。答复丢失时单据停在已占用、本地没有交易，成交的仓位也没有止损。
AgentLive 每轮发现这种单据就向交易所查清（`s03ft/live_recover.py`），**只撤单或平仓，不重新下单**。

| 查到的结果 | 处理 | 记录 |
|---|---|---|
| 挂单中 | 撤单，确认零成交后释放占用 | `unfilled` |
| 部分成交 | 先撤剩余，再平掉已成交的部分 | `closed` |
| 全部成交 | 只减仓的市价单平掉。当天（UTC）不再开新仓，次日自动恢复 | `closed` |
| 已成交，但仓位持续为零 | 可能已被人工平掉，只记录 | `closed_elsewhere` |
| 连续 5 分钟（示例值，`MISSING_S`）查不到单和仓位 | 当作没有到达，释放占用 | `never_arrived` |
| 查询失败、多张单、合约、方向、数量、价格、时间或仓位对不上，或占用超过 6 天 | 不动任何单，保留占用，监控报 `unverified` | — |

- 只支持 OKX（`EXCHANGES`），其他交易所仍只告警。先核对账户绑定，账户不对时不处理。
- freqtrade 本地已有记录的单一律不碰。撤权或暂停后仍会执行，因为只减少风险。bot 停止运行时不执行，启动后接着处理。
- 每 10 秒（示例值，`RETRY_S`）处理一步。每步先写进执行库的 `lost_entry` 表（只追加，旧库自动补表），重启后不会重复平仓。
- 这笔盈亏**不在** freqtrade 交易库里，模块 B 的亏损统计看不到，账户权益总开关仍能看到。`live-order status` 显示最近 7 天的结果和毛盈亏，
  `live-order export` 的 `lost_entry` 字段有成交价和手续费；成交价不明时留空，不估算。
- 处理完监控发一次 `live_entry_recovered`（平仓为 critical，其余为 warning）。自定义了 `rules_enabled` 的要自己加上它。
- 超过 120 秒没处理完会先触发 `live_book_stuck`。`[auto_pause]` 含这条规则时 bot 会被暂停，**要你手动恢复**，不会次日自动恢复。

## 逐单确认（v2.98）

用户决定 2026-12-24（按推荐）。启用后，交易员的每份新开仓都要等你本人确认，AgentLive 才会下单。**只用于独立官方模拟盘，没有真钱路径。**默认不启用：没有 `/etc/s03/agent-live/confirm.json` 时行为不变。

| 你的答复 | 结果 |
|---|---|
| `yes` | 下一根 1 分钟 K 线起按原流程执行。授权、边界、风控、自动锁定、最新价和到期时间照样重查，价格超出决定的滑点范围就不下单 |
| `no` | 取消这份单。已经 `yes` 但还没执行的也可以改成 `no` |
| 没答复 | 到期自动作废。限价单按边界的 `limit_valid_min`，IOC 单按 `ioc_wait_min` |

- 收紧止损、减仓、平仓不需要确认，因为只减少风险。
- 答复是 root 拥有的文件，绑定这份单的内容。agent 账号、临场代理和 AgentLive 都写不了。**如果你给 agent 账号开了免密 sudo，它就能代你确认，这项保护不成立。**
- 影子记录照常进行，你拒绝或没答复的单在影子账本里仍会有结果。启用后模拟盘的成绩包含你的取舍，不再是交易员自己的成绩，评估时要分开看。
- 有单等确认时监控发一次 `live_confirm_needed`（自定义了 `rules_enabled` 的要自己加上）。

```bash
sudo install -o root -g root -m 0644 /etc/s03/agent-live/confirm.example.json /etc/s03/agent-live/confirm.json
sudo editor /etc/s03/agent-live/confirm.json      # enabled 改为 true；ioc_wait_min 示例值 30（分钟），未经数据验证
sudo s03ft live-confirm list                      # 等待中的单：方向、价格、止损、理由、失效条件、到期时间
sudo s03ft live-confirm yes <单据编号>            # 会再显示一遍并要求输入 y
sudo s03ft live-confirm no <单据编号>
```

真钱试点（v2.84）仍没有开发，要等关卡 3 由你决定。

## 命令

```
s03ft live-order submit <决定编号> <唤醒编号>   # 通常由 s03-hermes-live 调用
s03ft live-order manage <决定编号> <唤醒编号>   # v2.80：收紧 / 减仓 / 平仓，通常由 s03-hermes-live 调用
s03ft live-order list                           # 活动单（只读）
s03ft live-order guard                          # v2.97：自动回退检查，由 s03-live-guard.timer 调用，只会停止开新仓
s03ft live-order show <单据编号>
s03ft live-order cancel <单据编号>              # 撤未成交的单；已成交不能用它平仓
s03ft live-order sync                           # v2.85：跟随影子（通常由 s03-hermes-live 调用）
s03ft live-order status [--json]                # v2.85：只读汇总与对账；v2.86 起默认中文摘要
s03ft live-order export                         # v2.85：逐笔导出（离线只读）
s03ft live-account fingerprint|check            # v2.88：账户绑定，算指纹、离线检查（不联网）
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
7. 复制 `monitor.example.toml`（v2.85 起含 `live_book` 和 `live_book_stuck`）为 `/etc/s03/agent-live/monitor.toml` 并填合约；三个单元（`s03-freqtrade-live`、`s03-ft-live-gate`、`s03-ft-live-monitor`）复制到 systemd 后手动启动，
   bot 启动后保持暂停，核对无误再解除暂停。

   v2.88 起还要先按上面“设置账户绑定”写好两个文件，否则不开新仓。

停用：边界 `mode` 改回 `shadow`、`enabled=false`，或 `touch /etc/s03/agent-hold`（暂停开仓和收紧，v2.102 起减仓、平仓仍可用），或停掉三个单元。撤权后已有持仓的保护（止损、对账）照常。

## 模拟盘补充用例（v2.92）

超时和答复丢失、成交与撤单同时发生、重启对账的用例，以及剩下的缺口，见[补充用例](AGENT_LIVE_ORDER_CASES.md)。

## 给其他模块

- 执行库表结构见 `s03ft/live_order.py` 的 `SCHEMA`（`orders`、`audit`、`order_history`、`entry_request`），模块 C 只读。
- v2.85：跟随记录单独放在 `shadow_follow` / `follow_outcome`，不写进 `manage_request`（模块 C 按影子决定逐条核对那张表），库版本仍为 2，旧库首次写入时补表。
- v2.93：答复丢失的处理记录在 `lost_entry`。这类单据的最终状态是 `cancelled` 或 `closed`，但没有 `order_history`，`live-eval` 会报“执行证据不完整”，是否单独归类由 C 决定。
- v2.85：`s03ft live-order export`（或 `live_order.export(book, shadow, trades)`）给出逐笔配对的 JSON，字段见上面“运维改进”。
- 框架新增钩子 `entry_risk_scale(entry_tag)`（默认 1），AgentLive 用它乘上交易员的 `risk_scale` 和风险份额。
- 风险份额读分配文件的 `live` 键；AgentLive 只读这个键，写入由 `s03ft gate allocate` 负责（v2.96，见 [AGENT_OPERATOR](AGENT_OPERATOR.md#临场单份额v296)）。
