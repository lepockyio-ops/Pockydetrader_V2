# 多组前向验证 · v2.64

在同一份行情快照上比较三组输入：A 组只看行情和衍生品，B 组再加新闻事件数，C 组再加机构周报观点。三组由同一个观察员角色、同一个提示词版本和同一个模型分别判断，之后按 15 分钟 K 线离线模拟，扣费后比较。

结果只用于研究。没有下单接口，不改权限、风险上限或任何权重，所有命令返回 `executable=false`。是否采用某一组、是否把结果接到 AgentPlan 模拟盘，都由你决定。

## 三组的输入

每次唤醒先读一次行情，再从这份读数派生三份快照，所以三组的行情和衍生品部分逐字节相同。

| 组 | `sources` | `context` | 机构周报 |
|---|---|---|---|
| A | market、derivs | 无 | 无 |
| B | market、derivs | `news_event_count` | 无 |
| C | market、derivs、research | 同 B | 快照时刻有效的观点（[v2.60](SYNTHESIS.md)） |

- **新闻事件数**：读 EQN 事件扫描写的 `news_events.json`（`S03_NEWS_EVENTS_FILE`，默认 `/var/lib/s03-news/news_events.json`），统计该币（`target` 等于基础币代码）在快照前 `news.window_h` 小时内收到的事件。文件标记采集失败、超过 `news.max_age_min` 分钟没更新或时间在快照之后，整次唤醒失败，不把未知记成零。
- **编号**：三份快照用同一个唤醒编号加组后缀（`w1-A`、`w1-B`、`w1-C`），各自存进观察库（`S03_OBSERVATIONS_DB`）。
- **市场状态、持仓数和风险占用**（`regime`、`open_positions`、`open_risk_pct`）没有程序生成，三组都不带。

## 登记实验

开跑前先登记，配置写进哈希链后不能改。配置里的数值都由你填写，代码不预设。下面是格式示例，数值都是**示例值**：

```json
{
  "name": "abc_2027q1",
  "groups": ["A", "B", "C"],
  "venue": "binance",
  "research_pairs": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
  "confirm_pairs": ["SOL/USDT:USDT"],
  "tf": ["15m", "1h", "4h"],
  "format": "feather",
  "funding_tf": "1h",
  "mark_tf": "1h",
  "prompt_version": "s03-observer-v2.109",
  "periods": {
    "observe": {"start": "2027-01-04T00:00:00Z", "end": "2027-03-01T00:00:00Z"},
    "confirm": {"start": "2027-03-01T00:00:00Z", "end": "2027-04-01T00:00:00Z"},
    "holdout": {"start": "2027-04-01T00:00:00Z", "end": "2027-05-01T00:00:00Z"}
  },
  "wake_times_utc": ["00:01", "12:01"],
  "news": {"window_h": 24, "max_age_min": 30},
  "costs": {"fee_pct": 0.05, "stop_slip_pct": 0.05},
  "sim": {"max_hold_h": 72, "miss_move_pct": 3, "miss_window_h": 24, "extreme_quantile": 0.9},
  "criteria": {"min_trades": 30, "confidence": 0.95, "n_boot": 5000, "seed": 42, "block": "W", "segment_weeks": 4},
  "report_cost_monthly": 0
}
```

```bash
s03ft forward register --config abc_2027q1.json
```

| 字段 | 含义 |
|---|---|
| `research_pairs` / `confirm_pairs` | 研究币全程唤醒；确认币只在确认期和留出期唤醒，观察期的报告不含它们。两组不能重叠 |
| `tf` | 快照周期，必须含 `15m`（离线模拟和观察员时效都按 15m） |
| `prompt_version` | 判断里的提示词版本与这里不同时，这次调用记为 `mismatch`，不进入统计 |
| `model`（可省，v2.107） | 模型由 agent 自己选，建议不写：只记在每次判断里，不核对。写了就会核对，agent 换模型后的调用都记为 `mismatch`。v2.106 及以前必须写，已经登记的实验照登记时的内容执行，不能改 |
| `periods` | 观察期、确认期、留出期，必须在登记之后，按顺序且不重叠 |
| `wake_times_utc` | 每天唤醒时刻。不在某个时刻之后 30 分钟内的唤醒会被拒绝，防止事后挑时间 |
| `costs.fee_pct` | 每边手续费，占成交额的百分比 |
| `costs.stop_slip_pct` | 止损成交的额外滑点，占止损价的百分比 |
| `sim.max_hold_h` | 最长持仓，到时按那根 K 线收盘价平掉剩余部分 |
| `sim.miss_move_pct` / `miss_window_h` | 观望或没成交时，之后这么多小时内价格从快照收盘价波动超过这个百分比，记一次错过的机会 |
| `sim.extreme_quantile` | 快照时 15m 平均真实波幅 / 收盘价的分位数，高于它的唤醒单独统计 |
| `criteria` | 通过条件的参数，见下面“通过条件” |
| `report_cost_monthly` | 周报订阅费，由你填写，报告里原样列出 |

- 配置哈希与已登记的实验相同，直接拒绝，不算新的尝试；实验名重复也拒绝。两种拒绝都写进哈希链。
- 每次成功登记都计入尝试次数，报告里给出总数。

## 运行

安装后有 `s03-hermes-forward` 和 `s03-wake-forward.timer`，没登记实验时不启用。登记实验后，在 `/etc/s03/forward.env` 填实验名和行情目录，再由你打开（v2.107）。v2.108 起每次唤醒前自动更新行情，所以行情目录要让 agent 账号能写，建议用 `/var/lib/s03-live/forward/futures`；以前装的 `forward.env` 写的是 `/opt/s03` 下的目录，要自己改：

```bash
sudo s03-modules on research
```

定时器的 `OnCalendar` 要和登记的 `wake_times_utc` 一致（模板是 00:01 和 12:01 UTC，示例值）。

每次唤醒，对本期的每个交易对：

1. `s03ft forward snapshot` 派生三份快照，写观察库和哈希链。
2. 三组的调用顺序每次随机打乱，依次运行 `s03-hermes-wake s03-observer <编号>-<组>`（只开 delegation，角色说明内联）。
3. 每组结束后 `s03ft forward record` 记下顺序、耗时、退出码和观察库里是否有通过校验的判断。

某一组失败不影响其他组，这次唤醒记为不完整，不进入配对比较，单组结果照样保留。模型调用的 token 数拿不到，记为未知。

v2.60 的时效规则要求判断在快照所在的 15 分钟内写完，三组依次调用要在这段时间内完成。所以唤醒时刻建议紧跟 15m 收盘（如 `00:01`），交易对多时要留意耗时；超时的组会记为失败。

## 离线结果

```bash
s03ft forward settle --experiment abc_2027q1 --data-dir user_data/data/binance/futures
```

按判断记录之后的 15m K 线模拟，规则与 [AgentPlan](AGENT_PLAN.md) 一致，不碰交易所：

1. **入场**：判断记录之后第一根收盘在入场区间内的 15m K 线挂单，之后的 K 线触及计划入场价按入场价成交。挂单前触及失效价作废，到 `valid_until` 未成交就到期。
2. **离场**：止损和分批目标按判断里的价格和比例。成交那根 K 线也检查止损；同一根里止损和目标都触及时先算止损。超过最长持仓按收盘价平仓。
3. **成本**：手续费按入场和每笔离场的成交额；止损加滑点；资金费按 freqtrade 下载的实际费率，在持仓期间的每次结算按尚未平掉的比例计（多头在正费率时付费）。成本加倍只把手续费和滑点乘 2。
4. **R**：1R = 入场价到止损的距离。每笔按 1R 计，不引入仓位大小。

- 缺一根 15m K 线、没有资金费率文件，或观察库里的快照、判断与哈希链不一致：这一笔拒绝计算，列在 `errors` 里，不影响其他。
- 数据还没覆盖到结果（还没离场、资金费率还没结算到、错过机会的时间窗没走完）：这一笔留到下次 `settle`。
- 离线模拟没有队列位置、部分成交和盘口冲击，只用于三组之间的相对比较。

## 三段时间与留出期

| 期间 | 什么时候能看 |
|---|---|
| 观察期 | 随时 `settle`、`report`，只看结果，不判定 |
| 确认期 | 确认期结束后才计算，之前报告里显示 `sealed` |
| 留出期 | 留出期结束后用 `open-holdout` 打开，只能打开一次 |

```bash
s03ft forward open-holdout --experiment abc_2027q1 --data-dir user_data/data/binance/futures
```

先在哈希链里写一条不可改的打开记录，再计算。第二次打开直接拒绝。

## 报告

```bash
s03ft forward report --experiment abc_2027q1
```

每个期间给出：

| 字段 | 口径 |
|---|---|
| `groups.<组>` | 调用次数、失败数、多空观望分布、交易笔数、平均与中位净 R、成本加倍后的平均净 R、胜率、按时间累计净 R 的最大回撤、错误方向（成交后先打到止损）比例、错过的机会、极端行情下的笔数和平均净 R、平均耗时 |
| `paired` | 完整唤醒里逐次的净 R 差值（B−A、C−B，没交易记 0）的 bootstrap 区间；少于 5 次时给出原因 |
| `complete_wakes` / `incomplete_wakes` / `pending_wakes` | 三组都有判断且都算完 / 有组缺报或不合格 / 还在等数据 |
| `report_impact` | C 组判断至少采纳一条观点的比例，C 与 B 方向不同的比例 |
| `criteria` | 确认期和留出期按组判定，见下面 |
| `attempts_total` / `rejected_registrations` | 登记过的实验总数、被拒绝的登记次数 |

### 通过条件

四项同时满足才算通过（用户决定 2026-12-20），每项给出数值和是否通过：

1. 扣费后平均净 R > 0；
2. 成本加倍后平均净 R 仍 > 0；
3. 按 `criteria.block`（D 天 / W 周）分块的 bootstrap 下界 > 0（`criteria.confidence`、`n_boot`、`seed`）；
4. 从期间开始每 `criteria.segment_weeks` 周分一段，有交易的分段里超过一半为正。

路线图原来的“各年稳定”在几个月的前向里做不到，改成第 4 项的分段。笔数少于 `criteria.min_trades` 时判定为 `insufficient`，不给通过或不通过。组间比较看 `paired` 的区间，不参与判定。

## 重放与哈希链

```bash
s03ft forward replay --experiment abc_2027q1 --data-dir user_data/data/binance/futures
s03ft forward verify
```

- `replay` 从观察库重新核对每份快照和判断的哈希，按同样的数据重算每笔结果，必须与已存结果完全一致，不一致的列在 `mismatches`。模型本身的输出无法重新生成，重放只保证“同样的判断得出同样的结果”。
- 哈希链存在独立的 `forward.sqlite`（`S03_FORWARD_DB`，默认 `~/.local/state/s03/forward.sqlite`，必须与观察库分开）。登记、拒绝、唤醒、每组调用、每笔结果、打开留出期都只追加。每条记录包含上一条的哈希，数据库触发器禁止改和删；`verify` 逐条重算，中间任何一条被改、删或插入都会失败。每次写入前也会先核对整条链。

## 权限

- `forward.sqlite` 和观察库在 agent 用户的目录下；`news_events.json` 要对 agent 用户可读。
- 唤醒单元以 agent 用户运行，不读令牌，不调用 gate，不碰交易服务。
