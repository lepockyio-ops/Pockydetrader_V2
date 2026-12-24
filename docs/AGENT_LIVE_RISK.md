# 临场单的熔断与冷却（v2.81–v2.81.2，v2.97 自动回退与锁定）

模块 A 的下单代理在每次开仓前问一次 `s03ft/live_risk.py`：现在能不能开仓。这里只回答能或不能，**没有任何下单接口**。
默认关闭：安装只放示例文件，不创建 `risk.json`。三方风险份额见 [AGENT_OPERATOR](AGENT_OPERATOR.md#临场单份额v296)（v2.96）。

## 设定文件

`/etc/s03/agent-live/risk.json`，由你写，须为 root 拥有、组和其他用户不可写的普通文件。字段全部必填，代码不预设数值。

| 字段 | 含义 | 示例值（推荐起点） |
|---|---|---|
| `enabled` | `true` 才可能放行 | `false` |
| `daily_loss_pct` | 当日亏损达到账户权益的这个百分比就熔断 | 1.0 |
| `loss_streak.count` | 连续亏损几笔触发冷却 | 4 |
| `loss_streak.cooldown_h` | 连续亏损后停止开仓的小时数 | 24 |
| `pair_loss_cooldown_h` | 某个合约亏损平仓后，这个合约停止开仓的小时数；0 = 不加 | 24 |
| `max_data_age_min` | 权益数据最多允许多旧（分钟） | 5 |

右边一列是给模拟盘的**推荐起点**，仍属**示例值**：由框架现有的示例参数推算，没有经过数据验证。最终数值由你设定，依据见下节。

- `daily_loss_pct` 应小于 AgentLive 的 `fw_kill_switch.daily_dd_pct`，否则总开关会先触发并平掉全部持仓。代码看不到那份配置，不会替你检查。
- `max_data_age_min` 要大于 `fw_kill_switch.write_interval_s`。
- `bounds.json` 的 `pair_cooldown_h`（平仓后冷却，不分盈亏）由 `live.check_enter` 核对，这里不重复。两种冷却都要满足。

## 推荐值的依据（v2.81.1）

以下都是模型推断，前提是单笔风险 0.406%（MartinLukPullback 的默认值）、`max_risk_scale` 0.5、每天最多开 3 笔（`bounds.example.json` 的示例值）。每单风险因此是 0.406% × 0.5 ≈ 0.2%。你的 `fw_limits` 不同时要重算。

| 字段 | 推荐 | 依据 |
|---|---|---|
| `daily_loss_pct` | 1.0 | 约等于 5 笔全部止损（5 × 0.203% ≈ 1.0%）。当天新开的 3 笔全部止损约 0.6%，不会触发。原示例值 2.0 约等于 10 笔，正常情况下几乎用不上 |
| `loss_streak.count` | 4 | 连亏 3 笔很容易只是运气：假设每笔独立、胜率 40%，平均每 9 笔就碰上一次；连亏 4 笔约每 17 笔一次。胜率 50% 时分别是 14 笔和 30 笔 |
| `loss_streak.cooldown_h` | 24 | 停一整天，跨过一轮完整的交易时段。没有数据支持更精确的数值 |
| `pair_loss_cooldown_h` | 24 | 示例边界里平仓后不分盈亏冷却 12 小时，亏损后取两倍 |
| `max_data_age_min` | 5 | 总开关默认每 60 秒写一次权益，留出几次写入失败的余量 |

重算办法：`daily_loss_pct ≈ 5 × risk_per_trade（%）× max_risk_scale`，并且不超过 `fw_kill_switch.daily_dd_pct` 的一半。

## 启用（你在服务器上操作）

先按 [AGENT_LIVE_ORDERS](AGENT_LIVE_ORDERS.md) 准备好 AgentLive，再做下面几步。安装脚本不会做这些。

```bash
sudo install -o root -g root -m 0644 /etc/s03/agent-live/risk.example.json /etc/s03/agent-live/risk.json
sudo editor /etc/s03/agent-live/risk.json                        # 核对数值；准备好后把 enabled 改为 true
sudo install -D -m 0644 /opt/s03/ft-s03/deploy/agent-live/s03-freqtrade-live.service.d/risk.conf.example \
  /etc/systemd/system/s03-freqtrade-live.service.d/risk.conf     # 允许 AgentLive 写熔断状态
sudo systemctl daemon-reload                                     # 已在运行的 s03-freqtrade-live 要重启才生效
sudo -u s03trader /usr/local/bin/s03ft live-risk status          # errors 应为空
```

`enabled = true` 只表示风控可以放行，不会启动下单；下单还要档位 3、边界 `mode = "testnet"`，并由你启动 AgentLive。

## 规则

| 规则 | 怎么算 | 何时解除 |
|---|---|---|
| 当日亏损熔断 | `(当日起始权益 − 当前权益) ÷ 当日起始权益`，UTC 日，含浮动盈亏 | 下一个 UTC 日。当天权益回升、或你当天解除总开关，都不提前解除 |
| 连续亏损冷却 | 扣费后亏损的已平仓交易连续达到 `count` 笔；持平或盈利会中断计数 | 最后一笔亏损平仓后 `cooldown_h` 小时。冷却期内又有亏损平仓，从那时重新计时。结束后重新计数 |
| 单合约冷却 | 这个合约最近一次亏损平仓；之后的盈利不抵消 | `pair_loss_cooldown_h` 小时后 |

触发后只停止开新仓，不平仓，不动交易所止损。

### 美股休市与财报（v2.81.2）

影子记录时 `live.check_enter` 已经查过一次，但从决定到下单可能隔了一段时间。所以下单前再按 `bounds.json` 查一次，只针对 `pair_pool.us_equity` 里的合约：

| 规则 | 字段 | 怎么算 |
|---|---|---|
| 休市 | `us_closed_entry` | `false` 时，纽交所正常交易时段以外不开仓，含周末、节假日和提前收盘 |
| 财报 | `earnings_block_h` | 这只股票财报前后这么多小时内不开仓；0 = 不限制 |
| 财报数据 | — | 文件未配置、不存在、损坏，或生成时间超过 3 天（框架 `events_max_age_days` 默认值），就不开美股仓。`earnings_block_h = 0` 时不要求 |

财报文件由 `s03-equity-events` 每天生成，路径读环境变量 `S03_EQUITY_EVENTS_FILE`（AgentLive 的服务模板已设好）。
框架自己的时段规则照常生效，两边都放行才会开仓：模拟盘配置允许休市开仓（风险 × 0.5），所以休市能不能开由这里的 `us_closed_entry` 决定。

**宁可拒绝**：`risk.json` 或边界文件缺失、未启用或无效，权益数据过期，交易库读不到，熔断状态读不懂或写不进去，都拒绝开仓。

## 接口（给模块 A）

```python
allow_entry(pair, side, risk_scale, now) -> list[str]   # side 为 "long" / "short"；now 须含时区；空列表 = 放行
allow_manage(pair, action, now) -> list[str]            # action 为 tighten / reduce / exit / hold；撤单用 exit
```

- `allow_entry` 返回全部拒绝原因，不抛异常。它会更新熔断状态，须由 `s03trader` 账号调用。
- `allow_manage` 不拦任何减少风险的动作，熔断、数据过期时也一样，只拒绝未知动作。
- 影子模式不调用这两个函数，影子记录的口径不变。

| 环境变量 | 内容 |
|---|---|
| `S03_LIVE_TRADES_DB` | AgentLive 的 freqtrade 交易库（只读打开），默认 `/var/lib/s03-ft-live/tradesv3.agent-live-testnet.sqlite` |
| `S03_LIVE_KILL_FILE` | AgentLive 的总开关状态文件（只读），默认 `/var/lib/s03-ft-live/user_data/fw_kill.json`。AgentLive 强制开启 `fw_kill_switch` |
| `S03_LIVE_RISK_STATE` | 熔断状态，默认 `/var/lib/s03-live-risk/state.json` |

熔断状态目录归 `s03trader` 所有，agent 只读。它不能放在 `/var/lib/s03-live`：那个目录归 agent 账号，agent 可以删掉熔断记录。出于同样的原因，这里也不读影子账本。

## 查询

```bash
s03ft live-risk status                                          # 当日亏损、熔断、冷却
s03ft live-risk check --pair BTC/USDT:USDT --side long          # 这个合约现在能不能开仓，以及原因
```

两个命令都只读，不更新熔断状态。须以能读 AgentLive 数据目录的账号（`s03trader`）运行。

## 已知限制

- 熔断只在模块 A 调用 `allow_entry` 时检查。两次调用之间亏损曾超过阈值又回升，不会被记下来。以后的定时检查（自动回退部分）会补上这一点。
- 起始权益是 AgentLive 当天第一次记录的权益；如果当天中途才启动，就从启动时算起。
- 存款和取款会被当成盈亏。
- 休市和财报只在下单那一刻查。盘中挂出的限价单，收盘后到 `limit_valid_min` 到期前仍可能成交。
- Nasdaq 财报日历可能漏掉或改期，文件新鲜不代表内容完整。
- 目前只有离线测试，没有在模拟盘上验证。v2.80 起由 AgentLive 在开仓前调用。

## 自动回退与锁定（v2.97）

用户决定 2026-12-24（按推荐）。临场单出问题时自动**停止开新仓并锁定**，由你核对后手动解锁。已有持仓不强平，止损、收紧、减仓、平仓照常。
只管临场单，默认策略和交易计划不受影响。默认关闭：不创建 `guard.json` 时行为和以前完全一样。

| 情况 | 处理 |
|---|---|
| 临场单账户在 `window_days` 天内，相对最高点的回撤超过 `max_dd_pct` | 立即锁定 |
| 持仓缺少交易所止损，已持续 120 秒（示例值，`STUCK_S`） | 立即锁定 |
| 对账异常：执行库的单和 freqtrade 持仓对不上，或撤单待核对、没有订单证据、管理请求没人执行等持续超过 120 秒 | 第一次只拦开新仓；下一次检查还在才锁定。中间恢复正常就自动放行 |
| 权益过期、freqtrade 或执行库读不到 | 只拦开新仓，不锁定，恢复后自动放行 |
| 检查超过 `max_check_age_min` 分钟没跑 | 只拦开新仓 |

锁定后：临场代理拒绝新单，等待中的单取消；已经挂到交易所、没成交的入场单由 AgentLive 在下一次复查时撤掉，撤单前仍可能成交，成交后照常有止损。
监控发一次 `live_locked`（critical；自定义了 `rules_enabled` 的要自己加上），`s03ft live-order status` 显示原因。

### 设定

`/etc/s03/agent-live/guard.json`，由你写，root 拥有，字段全部必填。右边都是**示例值**，没有经过数据验证。

| 字段 | 含义 | 示例值 |
|---|---|---|
| `enabled` | `true` 才检查 | `false` |
| `window_days` | 回撤的回看天数 | 14 |
| `max_dd_pct` | 回撤上限（%） | 5.0 |
| `max_data_age_min` | 权益最多允许多旧（分钟），要大于 `fw_kill_switch.write_interval_s` | 5 |
| `max_check_age_min` | 检查最长间隔（分钟），要大于定时器的 5 分钟 | 15 |

`max_dd_pct` 建议大于 `daily_loss_pct`：一天的亏损先由当日熔断处理，这里管的是多天累计。存款和取款也会被当成盈亏。

### 启用（你在服务器上操作）

```bash
sudo install -D -m 0644 /opt/s03/ft-s03/deploy/agent-live/s03-ft-live-gate.service.d/risk.conf.example \
  /etc/systemd/system/s03-ft-live-gate.service.d/risk.conf       # 允许临场代理写状态和锁定标记
sudo systemctl daemon-reload && sudo systemctl restart s03-ft-live-gate
sudo install -o root -g root -m 0644 /etc/s03/agent-live/guard.example.json /etc/s03/agent-live/guard.json
sudo editor /etc/s03/agent-live/guard.json                       # 填数值，enabled 改为 true
sudo systemctl enable --now s03-live-guard.timer
s03ft live-order guard                                           # 应返回 locked = false
```

### 解锁（只由你操作）

核对原因、确认持仓和止损都正常后：`sudo rm /var/lib/s03-live-risk/guard-lock.json`。
解锁后回撤从那一刻重新计算，要等下一次检查通过才会恢复开新仓。原因没有解决的话会再次锁定。把 `enabled` 改成 `false` 不会解锁。

没有在模拟盘上验证。
