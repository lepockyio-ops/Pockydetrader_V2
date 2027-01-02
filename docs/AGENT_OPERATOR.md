# 第二步：全权运营（v2.66–v2.71 开发版）

agent 在你写的**边界文件**里运营默认 bot：从候选池里选交易对、在区间内调风险系数、从你列出的取值里换参数、启用你登记过的策略，并在默认策略、交易计划和临场单（v2.96，可选）之间分配风险份额。回撤或异常时自动退回你确认的配置并锁定第二步（v2.70）。
只能用于本地模拟盘，或在边界文件里授权的那一个官方模拟盘。**v2.107 起默认在 2027-03-01 自动开启**（8 周实测期间保持关闭，见 [MODULES](MODULES.md)），在那之前和关掉以后：档位不是 2、边界文件不存在或 `enabled` 为 `false` 时，代理拒绝一切第二步变更。

本页数值都是**示例值**，不是建议；边界里的每个数由你填写，代码不预设。

## 和第一步的关系

| | 第一步（档位 1） | 第二步（档位 2） |
|---|---|---|
| 能做什么 | 在你写好的整套方案之间切换 | 在边界内分别调交易对、风险系数、参数、策略 |
| 授权文件 | `/etc/s03/agent-presets.json` | `/etc/s03/agent-bounds.json` |
| 命令 | `gate preset` / `gate resume` | `gate bounds` / `gate tune` / `gate strategy` |
| 档位 2 是否包含第一步 | — | 包含（第一步的清单照旧可用） |

两步共用同一份叠加配置（`/var/lib/s03-ft/agent-overlay.json`，freqtrade 最后加载）、同一套环境检查和重载流程：先记请求，写叠加配置，重载 freqtrade，恢复到变更前的运行状态（原来暂停就保持暂停），新配置起不来就退回上一份。

## 永远不开放的

下单、平仓、forceenter / forceexit、`fw_limits`（单笔与总在险风险上限）、`dry_run`、交易所、密钥、总开关、`initial_state`、`max_open_trades`。
风险系数的上限不能超过 1，1 就是 `ft-config.json` 里 `fw_limits` 的值，所以 agent 能做的“上调”只是在你给的区间内往回调到上限。

## 边界文件

到 2027-03-01 还没有这个文件时，`s03-modules` 会按示例值生成（v2.107）。想用自己的数值，提前由你（root）从 [示例](../deploy/agent/agent-bounds.example.json) 复制后修改；8 周实测期间 `enabled` 要保持 `false`，结束后改为 `true`：

```bash
sudo install -o root -g root -m 0644 deploy/agent/agent-bounds.example.json /etc/s03/agent-bounds.json
```

文件必须是 root 拥有、组和其他用户不可写的普通文件（不能是符号链接），否则代理当作无效文件拒绝一切变更。以 `_` 开头的键是说明文字，会被忽略；其余的键必须是下面这些：前 9 项必填，`allocation` 可选，`rollback` 不写时第二步的变更一律拒绝；多出其他键也拒绝。

| 字段 | 含义 |
|---|---|
| `enabled` | `true` 才启用 |
| `authorized_from` | 授权生效时间（ISO 8601，须带时区），之前一律拒绝 |
| `testnet_target` | `null` = 只允许本地模拟盘；或 `{"exchange", "bot_name"}` 绑定一个官方模拟盘（同第一步的规则：暂停启动、交易所止损、关闭强制入场） |
| `pair_pool` | agent 只能从这里选交易对 |
| `max_pairs` | 最多选几个 |
| `risk_scale` | `[下限, 上限]`，须 `0 < 下限 ≤ 上限 ≤ 1` |
| `params` | 允许调整的键和取值列表，只能是 `fw_trade_direction`、`fw_regime`、`fw_router`、`fw_selection`；agent 按编号选 |
| `strategies` | 可启用的策略，见下 |
| `change_limits` | `min_interval_h` 两次变更最小间隔（小时）、`max_per_week` 7 天内最多次数（tune、strategy、allocate 合计）、`max_risk_step` 风险系数单次最大调幅、`safety_clear_min` 运行中变更前要求告警消失的分钟数 |
| `allocation`（v2.69，可选） | `{"default": [下限, 上限], "plan": [下限, 上限]}`：默认策略和交易计划各自的风险份额区间，各方下限之和不超过 1。可再加 `"live": [下限, 上限]`（v2.96），让临场单也参与分配 |
| `rollback`（v2.70） | `window_days` 回看天数、`max_dd_pct` 回撤阈值（%）、`max_sample_age_min` 权益数据和回退检查允许的最长间隔（分钟） |

### 登记策略（v2.68）

```json
"strategies": {
  "MyStrategyV2": {
    "idea": "<想法 id>",
    "verdict_file": "<s03ft research verdict 写出的 verdict-<时间>.json 的绝对路径>",
    "verdict_sha256": "<sha256sum 的结果>",
    "code_file": "MyStrategyV2.py",
    "code_sha256": "<sha256sum 的结果>"
  }
}
```

判定文件放在 agent 改不了的位置更稳妥（例如复制到 root 拥有的目录）。启用前代理逐项核对：判定文件的哈希与登记一致，判定结果为“通过”，判定里的想法和策略名与登记一致，`user_data/strategies/` 下已安装的策略文件（不能是符号链接）哈希与登记一致。
所以只有**已合并、上线判定通过、版本被你钉住**的策略能被启用；策略代码改过一个字节就要你重新登记哈希。哈希用 `sha256sum <文件>` 计算。

## 命令（给 agent）

所有变更都要写唤醒编号、数据依据、置信度和理由，代理先记请求、再记结果。选项要写在策略名和理由前面。

```bash
s03ft gate bounds                                   # 只读：边界摘要（参数带编号）、当前配置、最近 7 天变更次数、为什么被拒
s03ft gate tune --pairs BTC/USDT:USDT,ETH/USDT:USDT --risk-scale 0.75 --param fw_trade_direction=2 \
    --wake-id <编号> --evidence <数据摘要> --confidence <0–1> <理由>
s03ft gate strategy --wake-id <编号> --evidence <数据摘要> --confidence <0–1> <策略名> <理由>
s03ft gate allocate --default-share 0.5 --plan-share 0.4 [--live-share 0.1] --wake-id <编号> --evidence <数据摘要> --confidence <0–1> <理由>
s03ft gate guard                                    # 自动回退检查（由定时器运行）
```

规则（代理强制执行）：

- **tune**：第一次必须指定交易对；交易对是候选池的子集且不超过 `max_pairs`；风险系数在区间内，且与当前值相差不超过 `max_risk_step`；参数编号来自 `gate bounds`；变更后与当前相同则拒绝。
- **strategy**：策略在 `strategies` 里、通过上面的核对、当前没有持仓和挂单、已经用 tune 选过交易对、当前风险系数在区间内。换策略时清掉路由（`fw_router`），需要的话再用 tune 选。
- **allocate**（v2.69）：边界的 `allocation` 里有几方就要写几方的份额（写了 `live` 就必须带 `--live-share`，没写就不能带），各自在 `allocation` 区间内（默认策略的份额同时要在 `risk_scale` 区间内），合计不超过 1；调低不限幅度，调高每次不超过 `max_risk_step`；须先用 tune 选过交易对。默认策略的份额就是 `fw_agent.risk_scale`，变了才重载 freqtrade；交易计划和临场单的份额写进分配文件，不用重载。分配过以后，tune 调风险系数也要满足“加上其他各方份额不超过 1”。
- 分过份额之后，方案切换（`gate preset`）也检查合计（v2.102）：风险系数加上交易计划和临场单已占的份额超过 1 时拒绝。
- 这三种变更都受变更间隔和每周次数限制，第二步被锁定或自动回退检查超过 `max_sample_age_min` 分钟没运行时一律拒绝，`agent-hold`、总开关、监控日志过期、环境不符时拒绝；运行中变更还要求关键告警已消失 `safety_clear_min` 分钟。

框架侧：叠加配置里的 `fw_agent.pairs` 生效后，**只在这些交易对上开新仓**，已有持仓照常管理到平仓。

## 风险分配（v2.69）

默认策略和交易计划跑在两个独立账户上，按份额分风险，不在账户之间调动资金（用户决定 2026-12-21）。每边实际用的单笔与总在险风险 = 各自配置的 `fw_limits` × 份额。

- 分配文件：`/var/lib/s03-ft/agent-allocation.json`（`S03_AGENT_ALLOCATION`），由默认代理写入。
- AgentPlan 只读这个文件，把 `plan` 份额乘到自己的风险上；`policy.json` 的各项限制照旧，两者都要满足，所以只会更严。文件不存在 = 份额 1；文件无效 = 拒绝入场。下一次入场时生效，不影响已有持仓。
- 两个服务都以 `s03trader` 运行，AgentPlan 本来就能读这个目录，不需要额外授权。

### 临场单份额（v2.96）

边界文件的 `allocation` 加上 `"live": [下限, 上限]` 后，分配变成三方，合计仍不超过 1（用户决定 2026-12-24，按推荐）。不写就和以前一样只分两方。

- 三方各自的上下限由你写，运营 agent 只能在范围内调整；调高每次不超过 `max_risk_step`，调低不限幅度。
- AgentLive 把 `live` 份额乘到每单风险和临场单总在险风险上，下一次入场时生效，不影响已有持仓。
- 分配文件里没有 `live` 时 AgentLive 按 1 计算。所以边界加上 `live` 之后，要先做一次三方 allocate，份额才会生效；在那之前 tune 会因为“合计超过 1”被拒绝。
- 边界里去掉 `live` 之后，文件里已有的临场单份额会保留，不会自动变回 1。要恢复成 1，由你手动改分配文件。
- 自动回退时，临场单份额取基准配置里的值；基准没写就保持当前值。临场单账户的回撤不触发这里的回退，它有自己的回退与锁定（见路线图 v2.97）。

示例值：`{"default": [0.25, 0.7], "plan": [0.1, 0.4], "live": [0.05, 0.2]}`，未经数据验证。

## 自动回退（v2.70）

`s03-agent-guard.timer`（每 15 分钟，示例值）运行 `s03ft gate guard`。这个接口只会收回权限，任何持有代理令牌的调用都无害。触发下面任一条件就回退（用户决定 2026-12-21）：

- 两个账户分别算：回看 `window_days` 天内，权益相对最高点的回撤超过 `max_dd_pct`，任一边超过两边都回退。默认账户的权益来自 freqtrade `/balance`；交易计划账户的权益来自 AgentPlan 的总开关状态文件（`/var/lib/s03-ft-agent/user_data/fw_kill.json`），分配过份额后才计入。存款、取款也会被当成盈亏。
- 任一账户总开关触发；监控心跳过期；上次检查以来出现新的 `stop_missing` 告警；叠加配置的哈希与代理最后写入的不一致（有人绕过代理改了配置）；读不到默认账户权益，或交易计划账户的权益超过 `max_sample_age_min` 分钟没更新（这个值要大于 AgentPlan 总开关的 `write_interval_s`）。

回退做什么：

1. 写锁定标记 `/var/lib/s03-ft/agent-step2-lock.json`：之后第二步的 tune / strategy / allocate 一律拒绝，运营者也不再被唤醒；第一步切换方案和交易计划照常可用（相当于降回 1.5 步）。
2. 叠加配置换成你确认的基准配置 `/etc/s03/agent-baseline.json`（root 拥有、0644，内容和叠加配置相同，另可写 `"allocation": {"plan": 份额, "live": 份额}`，两个都可省）。没有基准配置就清空叠加配置，回到 `ft-config.json` 原样。
3. 交易计划和临场单份额改为基准里的值；基准没写就保持当前值，不会因为回退调高。
4. 重载 freqtrade 并恢复原运行状态（复查不过就暂停新开仓）。不平仓，不动交易所止损。

确认基准配置（在你认可当前配置时运行）：

```bash
sudo install -o root -g root -m 0644 /var/lib/s03-ft/agent-overlay.json /etc/s03/agent-baseline.json
```

解锁（核对回退原因之后）：`sudo rm /var/lib/s03-ft/agent-step2-lock.json`。

## 运营者（v2.70）

`s03-operator` 角色没有任何工具，只返回一个 JSON 运营变更（维持、tune、strategy 或 allocate）。`s03-hermes-operator` 先查 `s03ft gate bounds`：没启用、档位不是 2、已锁定或代理给出拒绝原因时都不唤醒；唤醒后校验输出的格式，再翻译成一条固定形式的 `s03ft gate` 命令交给代理。代理拒绝就如实记录，不重试。

- 每周一次：`s03-wake-operator.timer`（周一 01:30 UTC，示例值）。
- 关键告警：第二步启用时，`s03-hermes-alerts` 把 critical 告警和行情状态切换另交给运营者一次。
- 决策记录：`~/.local/state/s03/operator-decisions.jsonl`（`S03_OPERATOR_DECISIONS`）。
- 对话里的 agent 不直接调用 `gate tune / strategy / allocate`（Hermes 模板的 `approvals.deny` 已加上这三项），只由这个脚本调用。

## 评估（v2.71）

```bash
s03ft agent operator-report --since 2027-01-04 --until 2027-01-11 --min-trades <用户设定> --out-dir /srv/s03-review/agent-operator
```

只读监控日志（默认 `/var/lib/s03-ft/monitor/var/alerts.jsonl`）、默认 bot 交易库和交易计划交易库：

- 每次生效的变更：唤醒编号、理由、依据、置信度、变更内容、生效配置哈希（与日志 `agent_operate_applied` 的 `overlay_sha` 一致）。
- 前后对比：变更前后各取同样长的时间（不越过相邻的变更、自动回退和报告区间），比较已平仓交易的每笔 R、胜率、最大回撤；allocate 另看交易计划账户，分过临场单份额时再看临场单账户（`--live-trades-db`）。任一边少于 `--min-trades` 笔写“样本不足”。按平仓时间归入窗口，变更后的窗口可能含变更前开的仓；对比只是描述，不代表因果。
- 代理拒绝（按原因，单列与边界有关的次数）、自动回退（按原因）。
- 基准对照：没有保持原配置的影子 bot，报告不自动回测，而是给出“用基准配置回测变更后那段时间”的命令，由验收 agent 按 [验收手册](AGENT_OPERATOR_VALIDATION.md) 运行后对照。

## 启用第二步（由你在服务器上完成）

> v2.107 起第 1 到 5 步由 `s03-modules` 在 2027-03-01 自动完成（基准配置除外：没有它时，自动回退就清空叠加配置，回到 `ft-config.json` 原样）。下面是手动做法。

1. 按上面复制并编辑 `/etc/s03/agent-bounds.json`，填好全部数值（含 `rollback`；要分配风险再写 `allocation`），把 `enabled` 改为 `true`。
2. 确认基准配置（见上），然后启用自动回退检查：`sudo systemctl enable --now s03-agent-guard.timer`。
3. 把档位改为 2：`echo 2 | sudo tee /etc/s03/agent-level`。改回 1 或 0 即降级，不会平掉已有仓位，也不会撤销已生效的叠加配置。
4. 重启代理：`sudo systemctl restart s03-ft-gate`。
5. 启用运营者每周唤醒：`sudo systemctl enable --now s03-wake-operator.timer`（关键告警的唤醒随 `s03-hermes-alerts` 自动生效）。
6. 想让 agent 暂时别动：`sudo touch /etc/s03/agent-hold`；删掉解除。交易计划和临场单的撤单、减仓、平仓仍然可用（v2.102），因为只减少风险。
7. 要撤销 agent 的所有调整：删除叠加配置 `sudo rm /var/lib/s03-ft/agent-overlay.json` 后重启 freqtrade。下一次回退检查会因为配置与代理记录不一致而锁定第二步，解锁同上。

## 记录

- 监控日志：`agent_operate`（请求）、`agent_operate_refused`、`agent_operate_applied`、`agent_operate_rollback`、`agent_operate_result`，同一次操作共用 `decision_id`；自动回退记 `agent_rollback`（原因列表）。
- 变更记录：`/var/lib/s03-ft/agent-bounds-state.json`（变更时间、最后一次变更、变更前的叠加配置、叠加配置哈希、权益采样、最近一次回退检查）。
- 叠加配置里 `fw_agent.change_id` 与日志里的 `decision_id` 相同。
