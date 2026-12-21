# 第二步：全权运营（v2.66–v2.68 开发版）

agent 在你写的**边界文件**里运营默认 bot：从候选池里选交易对、在区间内调风险系数、从你列出的取值里换参数、启用你登记过的策略。
只能用于本地模拟盘，或在边界文件里授权的那一个官方模拟盘。**默认关闭**：档位不是 2、边界文件不存在或 `enabled` 为 `false` 时，代理拒绝一切第二步变更。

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

安装不会放置这个文件。由你（root）从 [示例](../deploy/agent/agent-bounds.example.json) 复制：

```bash
sudo install -o root -g root -m 0644 deploy/agent/agent-bounds.example.json /etc/s03/agent-bounds.json
```

文件必须是 root 拥有、组和其他用户不可写的普通文件（不能是符号链接），否则代理当作无效文件拒绝一切变更。以 `_` 开头的键是说明文字，会被忽略；其余的键必须正好是下面这些，多一个少一个都拒绝。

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
| `change_limits` | `min_interval_h` 两次变更最小间隔（小时）、`max_per_week` 7 天内最多次数（tune 和 strategy 合计）、`max_risk_step` 风险系数单次最大调幅、`safety_clear_min` 运行中变更前要求告警消失的分钟数 |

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
```

规则（代理强制执行）：

- **tune**：第一次必须指定交易对；交易对是候选池的子集且不超过 `max_pairs`；风险系数在区间内，且与当前值相差不超过 `max_risk_step`；参数编号来自 `gate bounds`；变更后与当前相同则拒绝。
- **strategy**：策略在 `strategies` 里、通过上面的核对、当前没有持仓和挂单、已经用 tune 选过交易对、当前风险系数在区间内。换策略时清掉路由（`fw_router`），需要的话再用 tune 选。
- 两者都受变更间隔和每周次数限制，`agent-hold`、总开关、监控日志过期、环境不符时拒绝；运行中变更还要求关键告警已消失 `safety_clear_min` 分钟。

框架侧：叠加配置里的 `fw_agent.pairs` 生效后，**只在这些交易对上开新仓**，已有持仓照常管理到平仓。

## 启用第二步（由你在服务器上完成）

1. 按上面复制并编辑 `/etc/s03/agent-bounds.json`，填好全部数值，把 `enabled` 改为 `true`。
2. 把档位改为 2：`echo 2 | sudo tee /etc/s03/agent-level`。改回 1 或 0 即降级，不会平掉已有仓位，也不会撤销已生效的叠加配置。
3. 重启代理：`sudo systemctl restart s03-ft-gate`。
4. 想让 agent 暂时别动：`sudo touch /etc/s03/agent-hold`；删掉解除。
5. 要撤销 agent 的所有调整：删除叠加配置 `sudo rm /var/lib/s03-ft/agent-overlay.json` 后重启 freqtrade。

专门的运营角色（定时唤醒、按评估自动回退）在 v2.70 加入；v2.66–v2.68 只提供代理接口和命令。

## 记录

- 监控日志：`agent_operate`（请求）、`agent_operate_refused`、`agent_operate_applied`、`agent_operate_rollback`、`agent_operate_result`，同一次操作共用 `decision_id`。
- 变更记录：`/var/lib/s03-ft/agent-bounds-state.json`（变更时间、最后一次变更、变更前的叠加配置）。
- 叠加配置里 `fw_agent.change_id` 与日志里的 `decision_id` 相同。
