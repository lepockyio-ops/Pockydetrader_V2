# 研究前端：找想法、筛因子、统计检验（v2.41）

本框架的研究前端由 `fwresearch/` 提供，hyper-trader 与 Pockydetrader 两个模板共用同一份代码。
统计检验部分移植自 [Vibe-Trading](https://github.com/HKUDS/Vibe-Trading)（MIT）；**交易逻辑、回测口径和上线门槛由本框架负责**。

> v2.91（用户决定 2026-12-24）：恢复 Vibe-Trading 的 MCP 研究工具（`mcp-guard` 白名单代理、`vt-check`），默认不启用，见[接入 Vibe-Trading 研究工具](#接入-vibe-trading-研究工具v291)；因子库桥接没有恢复。
>
> v2.41（用户决定 2026-12-11）：删除 Vibe-Trading 接入（因子库桥接、`vt-check`、MCP 白名单代理 `mcp-guard`）和 BlockBeats 接口 / MCP / 数据快照；
> 移植的统计检验保留；`fwresearch/blockbeats.py` 改名 `news_rules.py`，新闻守卫规则不变，周期采集只用 Odaily。
> 下文标了版本号的 Vibe-Trading / BlockBeats 段落是当时的记录，保留作背景，其中的命令已不能用。


| 环节 | 用什么 | 由谁执行 |
|---|---|---|
| 找想法 | 你给的主题、放进研究副本的文档、筛因子报告、新闻存档汇总 | `s03-research` agent、你 |
| 筛因子 | 默认用跨币种比较（截面 IC）。v2.73 起默认范围是加密池：成交额前 30 的永续，每月初按当时数据重选；美股另用纳斯达克 100 正股，两者分开。见[研究范围](#研究范围v273)；内置因子库 55 个 | 程序 |
| 回测 | 本框架：freqtrade 回测（FrameworkStrategy，止损按 K 线内触发） | 程序 |
| 统计检验 | 从 Vibe-Trading 移植的检验 + 本框架补充的逐笔 R 检验 | 程序 |
| 批准 | 想法登记簿里的 `approved`，以及把策略写进手册第 4–5 节 | 只能是你 |

## 一条想法的完整流程

```
proposed ──▶ screening ──▶ backtesting ──▶ validated ──▶ approved（只能由人）
   └──────────────┴──────────────┴──────────────┴──▶ rejected（写原因）
```

1. **登记想法**（假设、机制、证伪条件三项必填）：
   ```bash
   s03ft lab idea add --title "资金费极端后的反转" \
     --hypothesis "资金费 21 期均值处于过去 120 期最高的 5% 时，之后 3 天收益为负" \
     --mechanism "多头拥挤、杠杆被动平仓" \
     --falsification "样本外 3 日收益不为负，或因子检验 FDR 不显著" \
     --source human --ref <文档名或链接> --factors crypto_funding_mean21
   ```
2. **筛因子**：
   ```bash
   s03ft lab factors --tf 1d --horizon 3      # v2.73：默认加密池（成交额前 30）；指定标的用 --coins BTC,ETH,…；默认读 user_data/data/<交易所>/futures（freqtrade download-data 生成，交易所名取自配置）
   s03ft lab idea attach --id I-20261028-001 --kind factors --path research/lab/factors-….json
   s03ft lab idea move --id I-20261028-001 --to screening --reason "因子 alive 且 FDR 显著"
   ```
3. **回测**：把想法写成策略插件（`docs/STRATEGY_TEMPLATE.md`），跑研究矩阵；进入回测前改状态（每次都计入尝试次数）：
   ```bash
   s03ft lab idea move --id I-20261028-001 --to backtesting --reason "写成插件 v1"
   s03ft research plan --idea I-… --pairs BTC,ETH,SOL,BNB,HYPE --years 2022-2025 --variants base,stop_floor,cost2x
   s03ft research run --job BTC-2024-base         # 每格一条，逐笔 R 另存 research/results/trades/
   ```
   **入场信号检验（v2.94，可选，最先跑）**：登记样本外起点后先看入场时机有没有用，见下文“入场信号检验”：
   ```bash
   s03ft research entry-signal --idea I-20261028-001
   ```
   **预验证（v2.75，组合回测之前）**：先登记样本外起点，再跑 MCPT、参数平原、滚动前推（只用开发段，见下文“预验证关卡”）：
   ```bash
   s03ft research prevalidate --idea I-20261028-001          # 默认三项全跑；--checks plateau,walk_forward 可只跑快的两项
   ```
4. **统计检验**：
   ```bash
   s03ft lab matrix                     # 研究矩阵全部方案：DSR、PBO、成本压力 + 基准方案的合并检验
   s03ft lab idea attach --id I-20261028-001 --kind stats --path research/lab/matrix-….json
   s03ft lab idea move --id I-20261028-001 --to validated --reason "统计检验通过"   # 结论不是“通过”会被拒绝
   ```
5. **批准**（只能由你在终端执行，agent 通过 `s03ft lab` 调用时会被拒绝）：
   ```bash
   python -m fwresearch idea move --id I-20261028-001 --to approved --reason "已审阅报告" --by human --approver Pocky
   ```
   批准只是记录。真正让策略生效的仍然是你把插件放进只读的代码目录、并按 G6–G9 走完影子运行与小额实盘。

## 统计检验与判定阈值

阈值全部是**示例值**（`fwresearch/stats.py` 的 `DEFAULT_GATES`），未经数据验证；改动时在研究报告里写明。

| 检验 | 回答的问题 | 判定（示例值） | 来源 |
|---|---|---|---|
| 交易笔数 | 样本够不够 | < 30 笔 → “证据不足”，不做其余判定 | 手册 G1 |
| 期望 R 的 Bootstrap 区间 | 平均每笔是否真的 > 0 | 95% 区间下限 > 0 | 本框架 |
| 符号翻转检验 | 同上，换一种方法 | p < 0.05 | 本框架 |
| 滚动分段（5 段） | 优势是否集中在某一段行情 | 期望 R > 0 的段数占比 ≥ 60% | Vibe-Trading `walk_forward_analysis`，改为逐笔 R |
| Deflated Sharpe | 扣掉“试了很多次挑最好的”之后还剩多少 | DSR > 0.95（尝试 ≥ 2 次时才判） | Vibe-Trading `multipletesting` |
| PBO（CSCV） | 挑出的最佳方案在样本外是否仍好于中位数 | < 0.5（方案 ≥ 2 个时报告） | Vibe-Trading `multipletesting` |
| Monte Carlo 排列 | 回撤路径是否特殊 | 只报告，不判定；权益曾不为正、每笔结果相同或不足 3 笔时只给原因（v2.89） | Vibe-Trading `monte_carlo_test` |
| Bootstrap Sharpe 区间 | 每笔 Sharpe 的不确定性 | 只报告；结果全部相同时记为 0（v2.89） | Vibe-Trading `bootstrap_sharpe_ci` |

两点说明：

- **Monte Carlo 排列不检验优势**：打乱交易顺序不会改变平均值，它只说明回撤路径是否偶然。所以“有没有优势”交给 Bootstrap 与符号翻转检验。
- **尝试次数要如实记录**：DSR 的尝试次数 = 研究矩阵的方案数（不含 `cost2x` 这类压力方案）+ 想法登记簿里其他回测过的想法数。少记会让结论偏乐观。

## 同等持仓对照与样本外重复使用（v2.92）

用户决定 2026-12-24。`s03ft research verdict` 的报告新增两节，**只报告，不改变判定**。

**同等持仓对照**回答“赚的钱是不是只因为一直拿着多单（或空单）”。对照组始终持有策略在每个交易对上的平均净仓位，不择时；
两者按周相减，再对周差值做 Bootstrap（95%）。整段和样本外段各算一次。

| 结果 | 含义 |
|---|---|
| 优于对照 | 入场、离场的时机有贡献 |
| 分不出高下 | 一直持有同样的仓位可能就能得到相近结果。也可能只是样本太短，不等于策略无效 |
| 差于对照 | 择时反而少赚 |

- 单位是 R。对照计资金费（缺数据时写明），不计手续费和滑点，对策略偏严。
- 近似：持仓期间数量不变，按周用日线开盘价估值；与真实盈亏的差额记在平仓那一周，所以策略合计等于真实 R 合计。
- 缺日线数据、有初始风险未知的交易、不足 20 周（示例值）时不计算，只写原因。

**样本外段重复使用**回答“这段数据真的没看过吗”。否掉一个想法、换个编号再登记同一段时间，单看新想法是事先登记，数据其实已经看过。
登记时（`lab idea holdout`）和判定报告里都会列出用过这段数据的其他想法，分为登记之前和之后。只按时间段判断，不区分交易对；没有时间段的旧记录写“无法确认”。

## 研究范围（v2.73）

用户决定 2026-12-21（按推荐）：筛因子的范围扩大，**加密和美股分开**，各用自己的池子，不放在同一个截面里排序
（两者的收益来源、交易时段、资金费不同，混在一起排出来的主要是资产类别差异）。也不用“交易所支持的全部币种”：
流动性差、上市太短、已下架的标的会带进噪声和幸存者偏差，筛出的因子在它们身上也交易不了。下面的数值都是**示例值**。

| 范围 | 怎么选 | 默认值（示例值） |
|---|---|---|
| `crypto-top`（默认） | 数据目录里的 USDT 永续，排除稳定币和美股永续（`s03ft lab factors` 自动排除配置 `fw_asset_classes` 里的美股永续，也可以 `--exclude`）。每月初按此前 30 天成交额（close × volume）取前 N 个，只用该月初之前的 K 线；上市（首个有效日期）不满 90 天的不进池，已停止交易的出池 | `--top-n 30`、`--min-listing-days 90`、`--liquidity-days 30`、`--min-assets 10` |
| `ndx100` | 纳斯达克 100 成分股的**正股**日线（`--source csv`，目录里每只股票一个 `{代码}.csv`）。v2.76 起美股研究主要用下面两个范围（你的美股都在交易所以永续交易），`ndx100` 保留作对照 | `--min-assets 50` |
| `us-perps`（v2.76） | 交易所**实际有永续的美股**，用永续自己的日线（`usdata perp-data --tf 1d`），按登记表的上线日期进池（上线满 7 天） | `--exchange okx`、`--min-listing-days 7`、`--min-assets 20` |
| `us-perps-long`（v2.76） | 同一批股票的**正股长历史**（`usdata stocks`）。永续历史不到一年，先在这里找候选因子，再到 `us-perps` 上复核；报告写明选择偏差（股票池是交易所现在挑的热门股） | `--min-assets 30` |
| `--coins A,B,…` | 你指定的标的，不建成员表（v2.72 及以前的做法） | `--min-assets 5` |

- **每天的标的数可以不同**：截面 IC 只用当天在池子里、同时有因子值和前向收益的标的，少于 `--min-assets` 的日期跳过。
  不再像以前那样只统计“所有币同时有数据”的日期，所以新上市的币不会把整体样本截短。
- 因子在全部载入的标的上按时间序列计算，评估时才限制到当天的成员；截面算子（rank、zscore）仍在全部载入的标的上计算，
  加密池只载入进过池子的标的，影响有限。
- **成分股快照**：`s03ft lab universe fetch` 抓取当前的纳斯达克 100 名单（Nasdaq 网站公开接口，无需 Key），存成带日期的快照
  `research/lab/universe/ndx100-YYYY-MM-DD.json`，同一天不覆盖；也可以 `universe import --file 名单.txt --as-of 日期` 导入。
  某个日期用当时最近的一份快照。**早于第一份快照的日期只能用第一份名单，存在幸存者偏差**，报告里会写明；
  建议从现在开始定期（例如每季度）抓一份，以后的回看就是时间点正确的。
- 正股日线用 `usdata stocks` 下载（v2.76，见下一节）；也可以用任意来源放进 `{代码}.csv`（列 time/open/high/low/close/volume）。
- 少量标的（例如几个美股永续）照常用时间序列 IC（`--coins … --mode time_series`）。

## 美股数据层（v2.76）

用户决定 2026-12-21（按推荐，第二版）：你的美股全部在加密货币交易所以**股票永续**交易，所以数据层以交易所数据为主，
正股和官方数据为辅。全部是公开数据，不需要 Key，不下单；全部是**手动命令**，不加定时器。数据写到 `research/data/us/`
（不提交），每份文件旁边有 manifest（来源、下载时间、行数、SHA-256）。

| 命令（`s03ft lab usdata …` 或 `python -m fwresearch usdata …`） | 内容 |
|---|---|
| `perps --exchange okx` | 美股永续登记表 `perps/okx.csv`：交易对、正股代码、上线日期。判断方法和实盘相同（`fw_assets`：交易所标成 TradFi，排除商品、外汇、非美股、未上市公司）。合约代码和正股代码不同时用 `--aliases 文件`（每行“合约代码,正股代码”）补映射 |
| `perp-data --exchange okx --tf 1h`（或 `--tf 1d`） | 每个永续一个文件 `perps/okx/<周期>/<代码>.csv`：K 线、`mark_close`（标记价）、`index_close`（交易所的标的参考价）、`funding`（这根 K 线内结算的资金费之和）。增量更新，可中断续跑；最后一根没走完的 K 线不存 |
| `stocks`（默认取登记表里的股票；`--universe ndx100` 或 `--tickers` 也可以） | 正股日线（Yahoo 公开图表接口，复权 OHLC + `close_raw` 未复权收盘价），默认从 2015-01-01 起，每只间隔至少 1 秒，连续 5 只失败就停 |
| `fred` / `cboe` | FRED：CPI、核心 CPI、失业率、非农（BLS），EFFR、SOFR（纽约联储），2 年、10 年国债和利差；每行带 `available_from` = 日期 + 发布延迟（示例值）。CBOE：VIX、VIX3M 日线 |
| `review --exchange okx` | 永续复核（见下） |
| `show` | 已下载数据的汇总 |

**研究流程**：`us-perps-long`（正股多年历史）找候选因子 → `us-perps`（永续自己的数据，按上线日期进池）复核 →
`review` 看正股历史里没有的东西。

**`review` 输出**（`research/lab/usperps-review-<交易所>-*.json|md`，只有描述统计，没有阈值）：
- 各时段的成交占比：正常时段、盘前盘后、休市（夜间、周末、假日），按 1 小时 K 线的开始时间划分（近似）；
- 永续相对指数价的溢价（bp）：各时段的中位数、平均绝对值、95% 分位；
- 资金费：结算次数、非零占比、年化；
- 休市跳空：每次“收盘 → 下次开盘”，永续在休市期间的涨跌对比正股的实际开盘跳空（未复权），给出相关、方向命中率、β、
  平均误差；周末与长假单独一行。相关和命中率高，说明休市时永续的走势已经包含开盘信息；低，则休市时段的价格主要是噪声。

**已核验 / 未核验（2026-12-21）**：
- OKX：已实测。股票永续 `instCategory = 3`，上线时间 `listTime`；最早一批 2026-02-25 上线，按框架规则识别为美股的有 228 个；
  K 线、标记价、指数价能从上线起取到；资金费历史只能取到最近约 3 个月，更早的靠以后每次更新累积。
- Binance（上线时间 `onboardDate`）、Bitget（`launchTime`）、Hyperliquid（HIP-3，没有上线时间和指数价历史，取最近 5000 根）：
  本环境访问不到，字段名来自交易所文档，未实测。第一次在服务器上运行时请看输出。
- Yahoo、FRED、CBOE：本环境访问不到（限频或网络拦截），解析代码按公开格式写并有测试，未实测。

**时间点**：FRED 的历史值是修订后的最新值（不是当时公布的初值），只能在 `available_from` 之后使用；Yahoo 的复权价会随以后的
拆股、分红整体改写；永续数据按下载时间记 manifest。SEC 财报数据往后放（季度数据在不到一年的永续样本里只有 2 到 3 个点，
财报日期已经有 v2.30 接的 Nasdaq 日历）。

## 入场信号检验（v2.94）

用户决定 2026-12-24。`s03ft research entry-signal --idea <id>` 只回答一个问题：**信号出现后的涨跌，是不是比随便挑个时间入场更好？**
不看止损、止盈、仓位和手续费。信号没用的想法可以早点放弃。**只出报告，不影响预验证和上线判定。**

| 项目 | 做法 |
|---|---|
| 信号 | 用 freqtrade 的回测流程算出，含框架的方向、行情状态、选币过滤，不受持仓名额限制。策略里要先写好入场条件；连续多根都有信号只算第一根；下一根开盘价入场 |
| 持有时间 | 1、3、7、14 天（示例值，`--horizons` 可改） |
| 对照 | 同一个币、同一个方向，在整段样本内随便挑时间入场的平均收益 |
| 随机检验 | 把全部币的信号整体循环平移一段随机时间，做 2,000 次。信号的聚集、币与币同涨同跌都保留 |
| 多重检验 | 四个持有时间一起校正，校正后 p ≤ 0.05（示例值）才下结论 |
| 样本要求 | 至少 30 次入场、分布在 12 个月；数据不足 180 天的币不参与（都是示例值） |
| 样本外 | 必须先登记样本外起点。行情先截到起点之前、写进临时目录，策略读不到之后的 K 线；`--start` 晚于起点直接拒绝 |
| 尝试次数 | 每次运行记入想法登记簿。同一组参数之后再回测，不重复计数 |

- **为什么不和同一个月比**：突破类信号出现在上涨之后，同月更早的时间点吃到了这段上涨，信号却吃不到。在没有任何规律的随机行情上测试，
  只和同月比时，突破信号几乎总是显得“差于随机”，抄底信号几乎总是显得“优于随机”。和整段比时，各类无效信号被误报为“优于”的比例不超过 5%
  （300 组合成行情，每类）。
- **怎么读**：“优于随机入场”只说明时机有用，还要扣成本、通过后面的关卡。“分不出高下”不等于无效，也可能是次数太少。
  只在大行情阶段出现的信号也可能显得有用，要另看不同年份是否稳定。
- 结果写到 `research/lab/entry-signal-<想法>-*.json|md`，并作为 `entry_signal` 证据附到想法上。

## 预验证关卡（v2.75）

用户决定 2026-12-21（按推荐）：组合回测和上线判定之前加一步 `s03ft research prevalidate --idea <id>`，回答三个问题：
“在打乱的行情上也能赚吗”“换一点参数还赚吗”“换个时间段还赚吗”。只用**开发段**（`--start` 到登记的样本外起点），
所以必须先登记样本外起点；打乱的数据目录里根本不放样本外的 K 线。

| 检查 | 做法 | 示例阈值 |
|---|---|---|
| MCPT（蒙特卡洛排列检验） | Masters 的 K 线打乱：对数价格下，K 线内部（高、低、收相对开盘，连同成交量）与跳空分别打乱，保留收益分布、破坏时间结构；每个交易对各自打乱，更长周期与标记价由打乱后的基础周期合成，资金费率照抄。对打乱后的数据重跑组合回测 n 次，p = (1 + 打乱盈亏 ≥ 真实盈亏的次数) / (1 + n) | `n_perm` 100、`max_p` 0.05 |
| 参数平原 | 以策略当前参数为中心，`regime_params` 里每个数值参数上下各挪一步（±`step_pct`，整数至少 1，不越过声明的范围），其余不动；最差邻居 ≥ 中心盈亏 × `min_neighbor_ratio`，盈利邻居占比 ≥ `min_positive_share` | `step_pct` 0.2、`min_neighbor_ratio` 0.5、`min_positive_share` 0.75 |
| 滚动前推 | 开发段按时间切 `n_windows` 段；第 k 段用前 k−1 段累计最好的那组参数（锚定，只看过去），记录它在第 k 段的盈亏；合计 > 0 且盈利段占比 ≥ `min_positive_share`。只有中心参数时退化为分段一致性 | `n_windows` 5、`min_positive_share` 0.6 |

- **阈值由你设定**：把 `user_data/fw_prevalidate.example.json` 复制成 `user_data/fw_prevalidate.json` 并改成你的数值，
  之后它是关卡（不通过或证据不足时命令返回 1，研究角色停下、如实报告）。没有这个文件时用示例值，**只出报告、不拦截**。agent 不写这个文件。
- **尝试次数**：参数平原的每组参数都记入想法登记簿（是新的尝试，上线判定的尝试次数会变大，更保守）；MCPT 的打乱回测记一条压力类记录，不算新的参数组合。
- **耗时**：MCPT 默认 100 次组合回测。每次的结果追加到 `research/results/prevalidate/<想法>/mcpt-<键>.jsonl`，中断后再跑会接着做；
  `--n-perm` 只能比阈值文件里的次数多，不能少。只想先看快的两项用 `--checks plateau,walk_forward`。
- **局限**：打乱数据没有更细的成交周期，MCPT 的真实盈亏也按不用 `--timeframe-detail` 的设置重算；各币分别打乱，币间相关被破坏，
  按 β 折算的同方向敞口限制在打乱数据上更宽松。参数平原只挪 `regime_params` 里声明过的数值参数（框架用环境变量 `S03_STRATEGY_PARAMS` 传入，只在回测里生效）。
- **结果**：`research/results/prevalidate/<想法>/latest.json`、`research/lab/prevalidate-<想法>-*.json|md`，并作为 `prevalidate` 证据附到想法上。
  `research verdict` 的报告里会显示最近一次预验证（版本不一致时提示重跑），**但不改变上线判定的逻辑**。
- 研究角色的检查清单（参考 ml4t 的回测检查项）写在 `deploy/hermes/roles/s03-research.md`。

## 已知因子库与换皮检测（v2.74）

用户决定 2026-12-21（按推荐）：把公开的经典因子按原公式重写成一张“真值表”（`fwresearch/factors/known.py`），两个用途：

1. **换皮检测（默认开启）**：`lab factors` 对每个候选算出与已知因子的最大相关，表里多三列：`dup_of`（最像的已知因子）、
   `dup_corr`（平均相关，带符号）、`dup_flag`（|相关| ≥ 0.7）。0.7 是**示例值**，只作提示，不是剔除规则。
2. **作为普通候选**：`--library alpha158,alpha101,haa,gtja191,academic`（或 `all`）把它们加进候选，和内置 55 个一起检验、一起做 BH 多重检验。

| 库 | 收录 | 没收录 |
|---|---|---|
| `alpha158` | Microsoft Qlib Alpha158 全部 158 个（K 线形态 9、价格 4、滚动 29 类 × 窗口 5/10/20/30/60） | — |
| `alpha101` | Kakushadze (2015) "101 Formulaic Alphas" 中 82 个 | 19 个需要行业中性化或市值（48、56、58、59、63、67、69、70、76、79、80、82、87、89、90、91、93、97、100） |
| `haa` | Hyper-Alpha-Arena 内置 86 个中的 82 个（注册表 18 + 表达式 64） | CVD、持仓量变化、主动买入比、盘口深度 4 个需要逐笔或盘口数据 |
| `gtja191`（v2.100） | 国泰君安 191 因子中的 185 个 | 75、149、181、182 需要 A 股指数；30 需要风格因子收益；143 是没有初值的递归，结果取决于数据起点 |
| `academic`（v2.100） | 低贝塔、动量（跳过最近一个月）、52 周高点、短期反转、非流动性、收益偏度、相关性重构，共 7 个 | 市场、规模、价值、盈利、投资 5 个需要市值或财务数据（不用价格代理冒充） |

- **只复用公式，不复制代码**（来源与许可见 `fwresearch/NOTICE.md`）。论文里的小数窗口按论文约定向下取整；
  `adv{d}` 为平均成交额（vwap × volume）；K 线没有逐笔 VWAP，`vwap` 用典型价 (H+L+C)/3 近似，用到的因子在 notes 里注明。
- HAA 原实现基于 pandas_ta；这里的技术指标（`fwresearch/factors/ta.py`）按同样的定义重写，测试里与 pandas_ta 逐值对照（去掉开头预热段后相对误差 < 1e-4，KAMA < 1e-3）。
- 少数原式是价格或成交量的**水平值**（ATR14、MACD、OBV、AD 线等），跨标的比较会受量级影响，notes 里注明；照原式收录，是为了换皮检测时“认得出来”。
- **怎么算相关**：在样本里均匀取最多 500 个时间点；截面口径每个时间点分别对两个因子做截面排名后求相关，再对时间平均；
  时间序列口径每个标的对时间排名后求相关，再对标的平均。只和别的因子比，不和自己比。
- **怎么读**：
  - `dup_flag = True`：候选和 `dup_of` 很像。写想法时要说明它比 `dup_of` 多了什么，否则直接用 `dup_of`。
  - 内置的 `q158_*` 本来就是 Alpha158 的子集，必然被标记（相关 1.0），这是对的。
  - 相关低不等于新颖（可能是已知因子的非线性变换或组合）；相关高也不等于无效。它不能代替 IC 检验。
  - 候选越多，BH 多重检验越严：`--library all` 时显著的因子会比只用 `core` 少，这是预期行为。
- 选项：`--dup-against alpha158,haa`（只和部分库比较）、`--dup-threshold 0.8`、`--no-dup-check`（省时间）。
- 每个已知因子都有防前视测试（截断前后结果一致），也检查不产生 ±inf。
- **v2.100 的注意点**：
  - 国泰君安 191 是为 A 股写的，其中 105 个的数值或排名随报价单位变化（价格或成交量的水平值，notes 里逐个注明）。
    比如收盘价差：BTC 的价差天然比低价币大，排序很大程度上在比币价高低。这类因子显著时，先确认它不是在按价格高低挑标的。
  - 研报排印有歧义处（17、36、165、166、183 等）的读法写在 notes 里。与 Vibe-Trading `3177e15` 的实现在合成数据上逐值对照过，
    差异只来自平滑的预热方式、并列排名的舍入，以及 159（它最后一项的乘数与研报不同，这里按研报）。
  - `all` 现在包含这两个库：候选从 377 个增加到 569 个，多重检验更严，结果不能直接和 v2.94 及以前的 `all` 比较显著个数。
    要复现旧口径用 `--library core,alpha158,alpha101,haa --dup-against alpha158,alpha101,haa`。

## 因子检验的口径

- **默认：跨币种比较（截面 IC）**。每个时刻把池子里的标的按因子值排序，看它和之后收益的排序是否一致（Spearman），再对时间取平均。
  回答的是“因子高的币，之后是否比因子低的币涨得多”，对应在几个币之间挑强弱的策略。所有币同涨同跌的部分被排序抵消，所以它**不检验择时**。
  - v2.73 起每天的标的数可以不同（见上一节）；`--coins` 指定标的时，仍只统计至少 `--min-assets` 个同时有数据的日期。
  - 每个时刻参与排序的标的越少，单期 IC 噪声越大，结论靠时间维度累积。
- **可选：时间序列 IC**（`--mode time_series`），回答“这个因子高的时候，这个币之后涨得多不多”，对应择时型策略。
  因子用过去 120 根 K 线的均值和标准差标准化，收益用过去 120 根的波动率标准化，所有标准化只用 t 时刻已知的数据，逐根相乘后按月平均。
  一个踩过的坑：如果在每个月内部直接算 Spearman，月内均值和方差会用到当月后面的数据，纯随机游走上 MA60 会得到 t≈15 的假显著。测试专门防止这个问题复发。
- **分类**：alive（IC > 0.02、正 IC 占比 ≥ 55%、|t| > 2）、reversed（IC < −0.02、|t| > 2）、dead。阈值来自 Vibe-Trading，属于示例值。
  另做 Benjamini-Hochberg 多重检验（FDR 0.1）；`fdr_significant = True` 才算候选。
- **观测数下限（v2.2 新增，示例值）**：截面 IC 少于 60 个、时间序列 IC 少于 12 个月的因子记为 `insufficient`，不参与显著性判断。
  起因：OKX 只能下载约 3 个月的资金费率，资金费因子只有 6 个截面观测，却得到 t=4.4、FDR 显著。
- 每个内置因子都有防前视测试；截面与时间序列两种口径在随机游走上都有 null 测试。
- **真实数据试跑（2026-10-28，OKX 永续日线，5 个币，截面口径，613 个日期 2025-02-21 → 2026-10-27）**：
  内置 55 个 + Vibe-Trading 408 个 = 463 个因子（Vibe-Trading 因子库 v2.41 已删除）；0 个通过 FDR；15 个名义上 reversed（多重检验后不显著），14 个样本不足。
  这个结果符合预期：不到两年的数据、5 个高度相关的币，不足以支持任何因子结论。

## 接入 Vibe-Trading 研究工具（v2.91）

给研究 agent（`s03-research`）找想法、粗筛用，**默认不启用**，不接交易。用户决定 2026-12-24，推翻 v2.41 的删除；代码从 v2.40 恢复，工具名单按 v0.1.21 的 76 个工具重新核对，放行 24 个。

| 用途 | 放行的工具 |
|---|---|
| 找想法 | `web_search`、`read_url`、`read_document`、`list_skills`、`load_skill`、研究目标 4 个（`start_research_goal`、`get_research_goal`、`add_goal_evidence`、`update_research_goal_status`）、多智能体讨论 3 个（`list_desk_presets`、`run_desk`、`desk_runs`，需要大模型 Key） |
| 行情与宏观 | `get_market_data`、`get_macro_series`（需要 FRED Key）、`search_symbol`、`pattern_recognition` |
| 因子与粗筛回测 | `factor_analysis`、`alpha_zoo`、`alpha_bench`、`backtest`、`list_runs`、`get_run_result`、`read_run_artifact`、`project`（只读） |

和 v2.40 相比：`run_swarm` 等 3 个改名为 `run_desk`、`list_desk_presets`、`desk_runs`；策略库的 3 个查询工具上游合并成了 `project`。
没有放行：`trading_*`、`paper_*`、`project_write`、写文件类，以及财报、A 股数据、期权等其余研究工具（要加由用户决定）。

**四层限制**

1. `mcp-guard` 只列出并放行名单里的工具，其余请求在到达 Vibe-Trading 之前就被拒绝；交易、模拟盘、写文件、shell 类即使误加进名单也拒绝。每次调用和拒绝写入 `research/lab/mcp-audit.log`。
2. 代理给它设 `VIBE_TRADING_DENY_TOOL_PREFIXES`：多智能体讨论在它自己的进程里调用工具，不经过代理，所以在它那边也拦掉交易和模拟盘工具；环境文件里也打不开 shell 工具。
3. 子进程只拿到白名单环境变量，交易所、钱包、券商相关的变量一律过滤。
4. agent 配置里再列一次同样的名单。OpenClaw 只有 `s03-research` 能用；Hermes 的唤醒只有 `s03-research` 且 `S03_VT_MCP=1` 才带上，但**启用后你平时和这个 agent 对话时也会有这些工具**（Hermes 不能按角色收窄）。

**启用步骤**（由你在服务器上做；会升级框架，8 周测试结束前不要做）

```bash
sudo bash deploy/install.sh --with-vibe-trading   # 建 /opt/s03/vt-venv（约 1 GB），装 vibe-trading-ai==0.1.21，最后自动自检
sudo editor /etc/s03/vibe-trading.env             # 可选：大模型 Key、FRED Key；agent 账号能读，不要放交易所密钥
s03ft lab vt-check                                # 全部 ok 才继续
```

- Hermes：把 `/etc/s03/hermes-templates/config.vibe-trading.yaml` 追加到 `~/.hermes/config.yaml`，`enabled` 改成 `true`，运行 `hermes doctor`；要在唤醒研究任务时使用，再把 `/etc/s03/hermes.env` 的 `S03_VT_MCP` 改成 `1`。
- OpenClaw：合并 `openclaw.s03.json5` 里 `mcp` 一段，`enabled` 改成 `true`，运行 `openclaw doctor`。
- 停用：`enabled` 改回 `false`。

**使用限制**：它的回测按“下一根开盘调仓”成交、不模拟止损单，行情是 OKX 现货、日线按 UTC+8 切日，所以只用于找想法，不能作为上线证据。`backtest` 会运行 agent 写的 Python 代码，权限等于 agent 账号。

**验证记录（2026-12-24，v0.1.21，开发机）**：`vt-check` 全部通过：握手成功，24 个工具都在；`trading_account` 被拒；`alpha_zoo` 可用（478 个因子加载成功）；上游自己的拒绝名单生效；注入的假密钥没有传过去。
没有验证：真实的 Hermes / OpenClaw 上的配置、配了大模型之后的 `run_desk`、服务器上的安装。

## 接入 Vibe-Trading（v2.2–v2.40 的记录，v2.41 删除）

```bash
sudo bash deploy/install.sh --with-vibe-trading   # 建 /opt/s03/vt-venv，安装 vibe-trading-ai==0.1.18 与 s03-vt-mcp
sudo editor /etc/s03/vibe-trading.env             # 只填大模型配置（不填也能用因子库与行情工具）
# OpenClaw 配置：mcp.servers["vibe-trading"].enabled 改为 true，然后 openclaw doctor
# 全量因子库：VT_PYTHON=/opt/s03/vt-venv/bin/python s03ft lab factors --zoo all
```

安全设计：

- Vibe-Trading 装在独立虚拟环境 `/opt/s03/vt-venv`，固定版本 `vibe-trading-ai==0.1.18`；升级前先跑 `tests/test_fwresearch.py`。
- OpenClaw 启动的是 `s03-vt-mcp` 包装脚本，它经 `python -m fwresearch mcp-guard` 再启动 `vibe-trading-mcp`：
  - `tools/list` 只返回白名单里的 26 个研究工具；
  - 白名单外的调用由代理直接拒绝，不会到达 Vibe-Trading。`trading_*`、`paper_trade_step`、`write_file` 等即使误加进白名单也会被拒绝；
  - 子进程只拿到白名单环境变量，交易所、钱包、券商相关的变量一律过滤；每次调用和拒绝都写入 `research/lab/mcp-audit.log`。
- OpenClaw 配置里另有 `toolFilter.include`、`codex.agents`、各 agent 的 `vibe-trading__*` 允许 / 拒绝规则，以及研究 agent 的沙箱工具闸门 `tools.sandbox.tools.alsoAllow`。只有 `s03-research` 能用（已用 OpenClaw 2026.10.8 实测）。
- MCP 服务器运行在 Gateway 主机上，而不是研究沙箱里，所以 `/etc/s03/vibe-trading.env` 只放大模型配置，不放任何交易所密钥。
- 装好后运行 `s03ft lab vt-check` 自检。
- 不装 Vibe-Trading 也能用：筛因子（内置因子库）、统计检验、想法登记簿都不依赖它。

## 安装验证记录（2026-10-28，v2.2；v2.41 已删除）

在一台干净的 Linux 机器上，按本文件的方法安装 Vibe-Trading 和 OpenClaw，逐项验证。**加粗**的是因此修改了配置或代码的地方。

| 项目 | 实测结果 | 处理 |
|---|---|---|
| 安装 `vibe-trading-ai==0.1.18` | 需要 Python ≥ 3.11；独立虚拟环境约 1.1 GB，约 2 分钟。安装后的顶层包名是 `src`、`backtest`、`cli` | 必须放在独立虚拟环境（`/opt/s03/vt-venv`），不能和框架装在一起 |
| CLI | `vibe-trading --version` 输出 0.1.18；`alpha list` 列出 478 个因子 | 无 |
| **因子库桥接的数据格式** | 用 pickle 传 DataFrame 时，Vibe-Trading 环境缺 pyarrow，无法反序列化 | **改为 numpy npz（allow_pickle=False）+ JSON**，两边的 pandas 版本可以不同，也不再有 pickle 风险 |
| **Vibe-Trading 因子缺列** | 83 个因子要求 `vwap` 或 `amount` 列，K 线里没有 | **按近似补上**：vwap = (high+low+close)/3，amount = volume×close；报告里注明这是近似值（模型推断） |
| 真实数据全量因子 | 5 个币、613 个日期上算出 408 个；38 个因缺行业标签或输出几乎全为 NaN 被跳过；耗时约 10 秒 | 无 |
| **小样本假显著** | 资金费因子只有 6 个观测，却得到 t=4.4、FDR 显著 | **新增观测数下限**（截面 60、时间序列 12），不足记为 `insufficient` |
| MCP 握手（经 mcp-guard） | 协议 2025-06-18；服务器提供 82 个工具，代理只放行 26 个，白名单里的工具上游全部存在 | 无 |
| 拒绝交易类工具 | `trading_account`、`paper_trade_step`、`write_file` 均被代理拒绝，并写入审计日志 | 无 |
| 放行研究类工具 | `alpha_zoo`、`get_market_data`（BTC-USDT、HYPE-USDT）、`start_research_goal` 调用成功 | 无 |
| 密钥过滤 | 注入的交易所密钥类变量没有传到 Vibe-Trading 子进程 | 无 |
| `run_swarm`（多智能体讨论） | 没有配置大模型时返回 `LANGCHAIN_MODEL_NAME is not set` | 需要在 `/etc/s03/vibe-trading.env` 填大模型配置（不是交易所密钥）；本次未配置，未验证讨论结果 |
| `web_search` | 验证机所在网络下没有返回结果 | 未验证；与网络环境有关 |
| Vibe-Trading 的加密行情 | `get_market_data` 的 BTC-USDT 是 **OKX 现货**，日线以 **UTC+8** 切日（时间戳 16:00 UTC） | 只用于找想法；回测和因子检验一律用框架自己的永续、UTC 切日数据，两者不要混用 |
| 写入位置 | 只写 `VIBE_TRADING_HOME`（会话库、记忆、swarm 记录），没有写用户主目录 | 包装脚本已把它设为 `/srv/s03-research/.vibe-trading` |
| OpenClaw 版本 | 2026.10.8 需要 **Node ≥ 24.22.1 或 ≥ 26.12.1**；Node 22 会提示 node:sqlite 截断问题 | 写入 README 的环境准备 |
| 配置键名 | `openclaw config patch --file deploy/openclaw/openclaw.s03.json5 --dry-run` 通过（校验器对未知键会报错） | 去掉了原来的“核对”标记 |
| MCP 工具名 | 规范名是 `<服务器>__<工具>`，`vibe-trading__*` 写法正确（OpenClaw 自带文档 tools/multi-agent-sandbox-tools） | 无 |
| **沙箱工具闸门** | `openclaw doctor` 告警：研究 agent 在沙箱里运行，MCP 工具会在发给模型前被过滤 | **`s03-research` 增加 `tools.sandbox.tools.alsoAllow: ["vibe-trading__*"]`**；修改后告警消失 |
| **Codex 运行时的投射范围** | schema 说明：不写 `codex.agents` 时，服务器会投射给所有 Codex 运行时的 agent | **增加 `codex: { agents: ["s03-research"] }`** |
| MCP 自检 | `openclaw mcp doctor`：ok；`openclaw mcp probe vibe-trading`：26 个工具 | 无。probe 提示这些工具没有安全注解，在需要确认的会话模式下调用前会请求批准 |
| 命令白名单导入 | `openclaw approvals set --file deploy/openclaw/exec-approvals.s03.json` 导入成功；以 `_` 开头的注释键会被忽略，不必删除 | 无 |
| doctor 其他告警 | s03-ops / s03-analyst 只有 exec（受命令白名单和 sudoers 限制）；各 agent 不含 `skill_workshop` | 有意为之：agent 不应该自己编写技能 |
| HYPE 交易对 | Hyperliquid：HYPE 永续，平台最大杠杆 10 倍（API 实测）；OKX：HYPE-USDT-SWAP 于 2025-02-21 上市（API 实测）；Binance：HYPEUSDT 永续 2025-05-30 前后上线（来源方观点，验证机所在地区无法访问 Binance API） | 两个模板都已加入 HYPE |

**一条命令复查**（装好后、升级 Vibe-Trading 后都应运行）：

```bash
s03ft lab vt-check --vt-bin /opt/s03/vt-venv/bin
```

它依次检查版本、因子库桥接、MCP 握手、白名单、拒绝交易工具、密钥过滤，全部通过时 `ok: true`。

## BlockBeats（律动）新闻：接入判断与接法（v2.3，2026-10-29；v2.41 已删除）

> v2.4 更正：BlockBeats 历史可以回填到 2020-01，事件规则已重写，并加入 Odaily 作为第二来源，见下一节“新闻来源：BlockBeats 与 Odaily”。

**结论：有限接入。** 只做两件事：

1. 重大事件守卫：按币种暂停新开仓，只收紧不放宽。
2. 新闻和市场数据存档：几个月后作为候选因子去检验。

**不做**：用新闻情绪调整仓位、杠杆、止损或入场。没有历史数据能证明它有用；新闻发出时价格多半已反应（模型推断）。

### 优劣势

| | 内容 | 证据 |
|---|---|---|
| 优势 | 被盗、下架、执法、暂停提现、脱锚、宕机、大额解锁这类事件发生时，避免在可能跳空的时候开新仓 | 模型推断；现在没有历史可回测 |
| 优势 | 免费、整理好的全市场数据（ETF 资金流、稳定币市值、持仓量、美债、美元指数等），可做候选因子 | 已核验接口存在；有没有用待检验 |
| 优势 | 研究 agent 找想法时能读到中文加密圈最快的快讯 | — |
| 劣势 | 没有情绪字段和币种标签，只能用可复现的关键词规则判断（规则与时长都是示例值） | 已核验官方文档 |
| 劣势 | ~~历史能取多深未知~~（v2.4 实测：可回填到 2020-01）；时间口径为北京时间字符串 | 已核验 |
| 劣势 | 调用限额与使用条款未公开 | 未知 |
| 劣势 | 新闻正文是外部文本，可能夹带针对 AI 的指令 | 只交给沙箱里的研究 agent，或先转成结构化字段 |

### 两个官方库的审阅结果

| 库 | 结论 | 原因（已核验事实） |
|---|---|---|
| [blockbeats-MCP](https://github.com/BlockBeatsOfficial/blockbeats-MCP) 1.0.4，MIT | **采用，但要修一处**，只给 `s03-research` | 源码 388 行，只有 GET 请求，没有文件或进程操作；npm 包与 GitHub 上的 dist 一致。**但 `BASE_URL` 写的是 `http://`**，服务器在 HTTP 上直接返回 200、不跳转，API Key 会明文传输。`s03-install-blockbeats-mcp` 安装时固定版本，改为 `https://` 并校验；`s03-bb-mcp` 启动前再检查一次 |
| [blockbeats-skill](https://github.com/BlockBeatsOfficial/blockbeats-skill) 1.0.3 | **不采用**，只当接口参考 | 让 agent 自己执行 `curl`，等于给 agent 一条往外发数据的通道；还内置了未经验证的买卖规则，例如“情绪指标 < 20 → 潜在买入”“ETF 单日净流入 > 5 亿美元 → 强烈买入信号”，不符合“未经检验不进策略” |
| [RESTful-API](https://github.com/BlockBeatsOfficial/RESTful-API) | 不采用 | 只有一份 README，描述 2023 年的旧免 Key 接口；验证机连接被重置 |

框架自己的 BlockBeats 采集器（v2.41 已删除；分类规则改名 `fwresearch/news_rules.py` 保留）当时直接调用官方 Pro API，只用 HTTPS，Key 不进日志和输出。

### 接法

| 部分 | 文件 / 命令 | 行为 |
|---|---|---|
| 采集与存档 | `s03-news.timer`（每 5 分钟）→ `python -m fwresearch news collect` | 拉取“全部”和“重要”快讯；按（id, 分类）只追加存档，记录收到时间；生成 `news_blocks.json` |
| 事件规则 | `fwresearch/news_rules.py`（v2.41 前叫 `blockbeats.py`）的 `COINS`、`VENUES`、`CATEGORIES`、`EXCLUDE` | 同一段文字同时出现“币种或交易所”和“风险类别”才命中。封禁时长：被盗 24 小时、下架 72 小时、执法 12 小时、暂停提现 12 小时、脱锚 6 小时、宕机 6 小时、大额解锁 6 小时（均为示例值）。交易所级事件封禁该交易所上的全部币种。v2.33（用户设定）：交易所级事件按“件”算：同一交易所同一类别，与上一条报道相隔不到 12 小时的后续报道都并入同一事件、不续期（连续报道只拦一次），封禁从第一条报道起最多 12 小时；静默满 12 小时后再出现的报道才算新的一件；冻结 / 追回 / 已覆盖损失 / 恢复提现 / 资金流入 / 回购 / 黑客转移资产等后续或利好报道不生成交易所级事件；执法只认罚款、起诉 / 诉讼、禁令、吊销牌照和有执法主体的指控 |
| 交易程序读取 | `framework_base.py` 的 `_news_block()`：`s03-freqtrade.service` 已设置 `S03_NEWS_FILE`，在 `confirm_trade_entry` 里检查；`s03ft status` 显示 `news_guard` | 只在守卫状态为 `ok` 时封禁；文件超过 30 分钟未更新就忽略并记日志，不会卡住交易；回测不应用（没有历史） |
| 市场数据快照 | `s03-news-data.timer`（每天 00:40 UTC）→ `news data` | 存 ETF、稳定币、持仓量、美债、美元指数、Bitfinex 多头、顶底指标等原始返回 |
| 研究 agent | MCP 服务器 `blockbeats`（默认关闭）经 `mcp-guard` 放行 18 个只读工具 | 只给 `s03-research`，其他 agent 一律拒绝 |
| 以后的检验 | `news daily --out research/news_daily.csv`，再 `factors --tf 1d --news-csv research/news_daily.csv` | 存档满 60 天以上才有意义；按币新闻量、重要新闻量、风险命中数作为候选因子，过了 FDR 才写进策略 |

### 安装验证记录（2026-10-29）

| 项目 | 结果 |
|---|---|
| 官方 MCP 安装与修补 | `blockbeats-mcp@1.0.4` + `@modelcontextprotocol/sdk@1.32.2` 固定版本安装；`http://` 改为 `https://`，校验通过 |
| 经 mcp-guard 握手 | 18 个工具全部放行；`write_file`、`trading_place_order` 等被拒绝 |
| 走 HTTPS 访问真实接口 | 用无效测试 Key 调用，服务器返回 `Invalid API key`，说明请求经 HTTPS 到达官方服务器 |
| 框架采集器 | `news check` 用无效 Key 返回 `status 101`，输出里没有 Key；不设 Key 时给出申请指引 |
| OpenClaw 2026.10.8 | `config patch --dry-run` 通过；`mcp probe blockbeats` 显示 18 个工具；`mcp doctor` 正常；没有沙箱过滤告警 |
| 代理环境 | Node 自带的 fetch 默认不走 `HTTPS_PROXY`，要设置 `NODE_USE_ENV_PROXY=1`（mcp-guard 已放行这个变量） |
| 真实 Key（v2.4 补测） | `news check` ok；10 个数据接口全部可用；时间为北京时间字符串；未见限频响应头 |

## 新闻来源：BlockBeats 与 Odaily，同时接入（v2.4，2026-10-29；v2.41 起只用 Odaily）

用真实 BlockBeats Key 和 Odaily 公开接口实测后的结论：**两家同时接入，但各有分工**；接入前先修好了事件规则（v2.3 的规则误报严重，见下）。

### 实测对比（已核验事实，2026-10-29）

| 项目 | BlockBeats Pro API | Odaily 公开接口 |
|---|---|---|
| 认证 / 费用 | 需付费 Key | 不需要 Key |
| 快讯历史 | 约 16.8 万条，可翻页回到 2020-01（每页最多 50 条） | 约 38 万条，可翻页回到 2018-05（每页最多 100 条） |
| 最近一周数量 | 1,099 条（“重要”636） | 1,106 条（“重要”519） |
| 早期密度 | 2023–2024 年约为 Odaily 的一半 | 更全 |
| 时间字段 | `create_time` 为北京时间字符串（与框架的解析一致） | `publishTimestamp` 毫秒 UTC |
| 分类 | 重要、原创、首发、链上、融资、预测市场、AI | 交易所公告、链上数据、宏观政策、项目动向等 12 类 |
| 结构化数据 | 有：ETF 资金流、稳定币市值、合约持仓（含 Hyperliquid）、Bitfinex 多头、美债、美元指数等 10 个接口全部可用 | 没有 |
| 文档与实际不符 | `size` 超过 50 也只返回 50 | `isImportant=true` 过滤不生效（每条自带该字段，可用） |
| 限频 / 条款 | 无限频响应头；条款未查 | 无限频响应头；使用条款未知 |

**速度与覆盖**：同一周按标题相似度匹配到的同一条新闻，发布时间中位差约 30 秒（Odaily 略早，四分位 −5 分钟到 +1.5 分钟），可以视为一样快。事件层面高度重合；但在 6 个历史事件复核里，有 2 个只被其中一家用可识别的标题报道（币安认罪和解只在 Odaily 命中，Hyperliquid 订单系统故障只在 BlockBeats 命中）。所以第二个来源主要带来**冗余**（一家断了守卫照常）和少量**召回**。

### v2.3 事件规则的问题与修正

用两家最近一周的快讯回放 v2.3 规则，封禁时间占比：ETH 88%、BTC 56%、SOL 29–49%、`@binance` 21–25%，几乎全是误报。原因是规则看整段正文：第三方协议被盗时“损失 8.5 枚 BTC”、交易对的计价币（AAVE/BTC）、“星球午讯”汇总帖、“成功阻止攻击”“没有发生黑客攻击”这类否定句都被当成事件。

v2.4 规则（`fwresearch/blockbeats.py` 的 `classify`，v2.5 已改为只看正文，见下文）：

- 只看标题；
- 被盗 / 宕机按币种封禁时，币种必须是主语（“以太坊主网…”“Solana 网络…”“Solana：…”官方声明）；
- 下架 / 解锁 / 脱锚要求币种紧挨风险词，交易对、杠杆对下架不算；
- 交易所级事件要求交易所名和风险词都在标题里；交易所暂停个别代币充提不封整个交易所；Hyperliquid 平台事件同时封 HYPE；
- 排除汇总帖、已恢复 / 否认 / 未受影响 / 判决 / 例行维护类标题。

修正后：同一周两家的封禁时间占比都是 0（这一周没有涉及这 5 个币及 3 个交易所的真实事件）；6 个历史事件里命中了 Solana 主网停摆（2024-02-06）、Hyperliquid 朝鲜黑客地址交易（2024-12-23）、币安认罪和解（2023-11-21）、Hyperliquid 订单系统故障（2025-07-29），未误封 JELLY 下架当天的 HYPE（只剩 1 条边缘标题命中）。**这套规则是在 1 周快讯和 6 个事件上人工调的，有过拟合风险**（模型推断）；上线前用 `news backfill` + `news replay` 在别的年份复核误报和漏报。

### v2.5（2026-10-29）：两家同时作为必需来源；事件规则改为只看正文

按你的决定做了两处改动：

1. **两家都是必需来源。** 采集默认 `odaily,blockbeats`，`/etc/s03/blockbeats.env` 不再可选。某一家这一轮失败时，守卫状态为 `degraded`：剩下那家的封禁照常生效，交易程序记日志告警（HL 写 `news_guard_degraded`，FT 打 warning，`s03ft status` 显示各来源状态）。
2. **规则只看正文，不看标题。** 去掉媒体开头（“BlockBeats 消息，10 月 29 日，”“Odaily星球日报讯”）后逐句判断，同一句里要同时有币种或交易所和风险词：
   - 汇总帖（正文是“1. … 2. …”编号列表）整条跳过；整条里有“已恢复 / 否认 / 没有发生 / 未受影响 …”整条跳过；
   - 背景回顾句（“此前…”“去年…”）、假设和提醒句（“若…”“建议…”“谨防…”）、“黑客松”不算；
   - 币种被盗 / 宕机要求币种是主语（币种后 12 个字内跟“主网 / 网络 / 验证者…”）；“在 BNB Chain 上铸造”、个人私钥被盗不算；
   - 交易所被盗类：资金“存入 / 转入 / 还款”交易所、“在 Hyperliquid 上交易 / 做多”不算；“比特币安全”“代币安全港”里的“币安”不算；
   - 整条提到升级维护时，不判暂停提现。

**同样的数据上对比（已核验事实；规则与时长仍是示例值）：**

| 数据 | v2.4 只看标题 | v2.5 只看正文 |
|---|---|---|
| 最近一周（两家合并） | 封禁占比都是 0 | HYPE 4%（HyperLabs 申请赎回 18 万枚 HYPE），其余 0 |
| 6 个历史事件（调规则用的样本） | Solana 停摆只有 Odaily 识别；币安和解只有 Odaily；订单系统故障只有 BlockBeats | Solana 停摆两家都识别；币安和解两家都识别（共 25 条）；另识别出 2023-05 以太坊信标链出块故障；订单系统故障仍只有 BlockBeats |
| 2026-04 至 10 月 Odaily 回放（**调规则时没看过的数据**，3.3 万条） | 22 次命中，单个目标封禁占比最高 2.4% | 48 次命中（38 条快讯），最高 3.6%（`@binance`、ETH） |

**结论（模型推断）：** 只看正文召回更好（同一事件两家都能识别，冗余更有意义），代价是误报约翻倍。在没调过规则的 7 个月里，两种规则的命中**大多数都是误报**（第三方协议被盗、诉讼评论、行业报告等），真实相关事件只有少数几条（例如 2026-10-09 美国司法部审查币安合规、HYPE 大额解除质押）。因为封禁总时长占比不到 4%，代价有限；但上线前仍应在更长的历史上回放，再决定要不要继续收紧，或改成“标题和正文同时命中才封”。

### 分工（v2.41 起）

| 用途 | 来源 | 原因 |
|---|---|---|
| 周期事件守卫（`news_blocks.json`） | Odaily（`S03_NEWS_SOURCES=odaily`，也可写 `odaily,eqn` 让 EQN 作备份；多个来源时一家失败状态为 degraded） | BlockBeats 已删除 |
| 实时事件（`news_events.json`） | EQN（`s03-news-eqn`） | 推送 + 5 秒兜底 |
| 新闻因子 / 事件研究 | **只用一家**，建议 Odaily（`news daily --source odaily`） | 历史最长、早期更全；多家合并会重复计数 |

v2.41 以前的分工里还有 BlockBeats 的市场数据快照（`news data`，ETF 资金流、稳定币、持仓量）和研究 agent 用的 BlockBeats MCP，都已删除。

**回填数据的偏差**（写进任何结论里）：回填的是现在还在网站上的快讯，删掉的不会出现，正文可能被改过，“重要”标记可能是事后补的；回填行的“收到时间”用的是发布时间。BlockBeats 里 `bottom_top_indicator` 自带“小于 20 潜在买入、大于 80 潜在卖出”的说明，是来源方观点，未经检验，不进策略。

### 命令

| 命令 | 作用 |
|---|---|
| `python -m fwresearch news check` | 来源的连通性自检（应 ok: true） |
| `python -m fwresearch news collect` | 一轮采集（定时器每 5 分钟跑一次）；`--sources odaily,eqn` 可指定来源（v2.41 起不接受 blockbeats） |
| `python -m fwresearch news backfill --sources odaily --since 2020-01-01` | 回填历史到 `research/news/news/backfill-odaily.jsonl`；默认每页间隔 1 秒，可中断续跑 |
| `python -m fwresearch news replay --source odaily --since 2024-01-01 --verbose` | 用当前规则回放：每个币 / 交易所被封的时间占比和命中标题 |
| `python -m fwresearch news daily --source odaily` | 按币每日新闻计数，给 `factors --news-csv` |

## 上线判定与研究流程（v2.7–v2.12，来自 v2.6–v2.11 的外部审查）

**上线判定只有一个入口**（Pockydetrader：`s03ft research verdict --idea <id>`；hyper-trader：`python3 scripts/research_matrix.py verdict --idea <id>`），
只用组合回测的逐笔记录，并要求：

1. **样本外段事先登记**：`lab idea holdout --id <id> --start <日期>`，只能在想法进入 backtesting 之前登记一次，之后不能改。
   判定读登记值；命令行 `--holdout-start` 只作参考（判“证据不足”）。
   v2.8：登记时间必须**早于**判定用到的每一次组合回测的开始时间（运行记录里的 `started_at`），否则不算事先登记（判“证据不足”）。
   v2.9：`research plan` 和 `research portfolio` 必须带 `--idea`，每次开始回测都自动往想法登记簿追加一条记录（只追加）。登记时间还必须早于
   **这个想法的第一次回测**；有回测记录后 `idea holdout` 直接拒绝。v2.8 只比本次运行：看完结果再登记、原样重跑一次就能通过。
   组合回测清单和研究矩阵清单都记录想法 id，不属于这个想法的结果不采用。直接调用 freqtrade、不经过研究脚本的回测，技术上拦不住，只能靠 `AGENTS.md` 的流程约束。
2. **样本外按入场时间归属**：切分日之后入场的交易才算样本外；之前入场、之后平仓的跨边界持仓两边都不算，单独报告笔数。
   v2.8：起点必须严格落在组合回测的时间段之内；样本外段占时间段的比例在 20%–50% 之间（示例值，见 `docs/STRATEGY_TEMPLATE.md` G2）。
   v2.7 起点早于数据开始时比例会大于 1，照样通过。
3. **必需压力方案随策略声明**：Pockydetrader 的策略类属性 `research_stress`（默认 `cost2x`、`delay1`、`stopslip`，`research_stop_slip` 默认 0.2%）；
   v2.9：框架最低要求 `cost2x`、`stopslip`，策略不能去掉；去掉 `delay1` 要在 `research_stress_waivers` 里写理由（写进清单与判定报告）。
   hyper-trader 的插件属性 `research_stress`（默认 `cost2x`、`funding2x`）。`plan` 与 `portfolio --all` 把它写进清单。
   每个方案四种状态：没有运行、运行失败 → 证据不足；基准有交易而压力方案零交易 → 不通过；否则期望 R > 0 为通过（示例门槛）。
   改动 `research_stress` 要写进策略规格，并在回测之前定好。
4. **研究数据缺口**存在时，最多判“证据不足”。v2.8 按最终配置里的交易对，检查主周期 K 线、标记价、资金费率、日线：
   起点和终点是否覆盖回测时间段（终点开放时与其他交易对比较），区间内部有没有断档（资金费缺一期就算；K 线与标记价超过 4 小时或缺失 > 0.5%；日线缺一天就算；示例值）。
   v2.7 只查起始日期。freqtrade 在缺资金费的时段按 0 计算、不会报错，所以资金费断档必须在这里查出来。另外没有历史事件文件也算缺口。
5. **过拟合概率 PBO（v2.8 进入上线判定，v2.10 改用组合回测）**：候选方案在 `research portfolio --all --trials base,stop_floor[,fill_exit,…]` 里
   和 base、压力方案一起跑组合回测——同一币池、同一连续区间、同一起始权益、同一执行规则的共享账户。每个候选按统一的周网格汇总已实现盈亏
   （按平仓时间，含手续费与资金费；没有交易的周记 0），**只用开发区间**（入场与平仓都在登记的样本外起点之前；没登记样本外 → PBO 不计算），
   再做 CSCV。必须 < 0.5（示例值）；候选少于 2 个、任一候选运行不合格（同一实验、哈希等校验同第 6 条）、开发区间太短 → 证据不足。
   DSR 的尝试次数取“想法登记簿的次数（不同参数组合）”与“候选数 + 其他回测过的想法”中较大者；Sharpe 离散度用候选在开发区间的每笔 Sharpe；
   手填的 `--trial-sharpe-std` 只有比自动值大（更保守）时才采用，自动值缺失时才能单独使用，报告写明来源。
   v2.8–v2.9 用研究矩阵（单币 × 单年合并的月度 R）算 PBO，而且包含样本外段；现在矩阵只作诊断（`lab matrix`）。
   **限制**：freqtrade 回测导出只有已平仓交易，候选收益按平仓时间计，不含持仓期间的浮动盈亏；数据缺口不补零，由第 4 条的数据缺口检查处理。
   尝试次数按“不同的实际参数组合”计（策略文件内容 + 最终配置 + 生效参数），原样重跑和压力方案不算新尝试。
6. **只采用同一个实验的运行（v2.8）**：`portfolio --all` 写清单时生成实验标识（版本指纹 + 策略 + 必需压力方案 + 时间段 + 最终配置里的交易对），
   每次运行也记录它和开始时间。判定时：清单缺实验标识或属于旧版本 → 直接拒绝；运行的实验标识或时间段与清单不同、缺逐笔文件哈希、缺开始时间 → 这个方案不采用。
   v2.7 不比对时间段、缺哈希时跳过校验、清单过期只打印警告。
7. 符号翻转检验只报告、不参与判定（零假设下 R 关于 0 对称的前提，在止损截断、盈利长尾时不成立）。
8. `lab matrix`（单币 × 单年）只出“诊断”，不给上线判定，也不再提供上线判定的 PBO（v2.10）。
9. **逐笔 R 的口径（v2.10）**：研究矩阵、组合回测、复盘指标共用 `monitor/trade_risk.py`：入场订单的**成交量** × (开仓价 − 初始止损)。
   初始止损优先用 `stop_loss_abs`；它不像框架止损时（距离超过 `stop_max_pct`，或低于按计划能得到的最低止损——典型情况是 `fw_stop_crossed`
   离场时引擎止损还停在兜底的 −99% ÷ 杠杆），改用 `enter_tag` 里的计划止损按下单价过护栏；都不行记为“未知”（R 为空），不拿兜底价当策略风险。
   v2.9 一律用 `stop_loss_abs`：−2R 的亏损会算成约 −0.2R。组合回测的运行记录列出各笔风险来源的计数（`risk_sources`）。
   **v2.11：研究端只用成交时记录的事实。** 回测时框架在绑定止损的那一刻，把每笔的成交量、绑定止损、初始风险和实际生效的止损参数
   写进这次运行的 `risk.jsonl`（`S03_RISK_LOG`，研究脚本按运行设置；止损无效、立即离场的交易按下单时的风险预算记）。研究端按
   “交易对 + 开仓时间”对上，缺记录即 R 未知，不再事后推算；运行记录带 `risk_log_sha256`、`risk_params`、`n_r_unknown`。
   实盘复盘时 `s03-ft-export` 只读打开 freqtrade 数据库读 `fw_init_risk`（REST 接口不返回 custom data），读不到才按策略的止损上下限事后推算。
11. **R 未知的交易不能被静默排除（v2.11，外部审查 v2.10 P0）**：上线判定先清点证据——总笔数、R 有效笔数、R 未知笔数、未知部分净盈亏，
   基准、每个压力方案、样本外段都算。任何一笔 R 未知：基准的 `risk_known` 检验判“无法判定”、对应压力方案状态 `risk_unknown`，
   结论最多“证据不足”，报告写明笔数与盈亏。止损类离场但风险未知的交易，`stopslip` 记为未知，不按原 R 放行；候选方案有未知 R 时
   Sharpe 离散度不计算（DSR 无法判定）。v2.10 的统计层直接删掉 R 为空的交易，30 笔亏损可以消失而判定仍“通过”。
12. **PBO 周网格（v2.11，外部审查 v2.10 P1-1）**：第一个边界取开始日所在周的周一，左闭右开，最后一个边界在结束时刻之后；
   每个候选都核对分箱前后盈亏守恒，不守恒就不算 PBO。v2.10 从开始日之后的第一个周一起算，开头不满一周的交易被丢掉。
13. **版本指纹（v2.11，外部审查 v2.10 P1-3）**：固定清单 `fingerprint_files()` 补上 `monitor/trade_risk.py`；测试检查研究流程导入的仓库内模块都在清单里。
   v2.12：路径一律用正斜杠（`as_posix()`），Windows 与 Linux 上同一份代码得到同一个指纹。
14. **候选方案的风险完整性（v2.12，外部审查 v2.11 P1）**：最终判定独立一项 `candidates_risk_known`——任一候选在开发区间有 R 未知的交易，
   这一项“无法判定”，结论最多“证据不足”，不受任何命令行参数影响。此时手填的 `--trial-sharpe-std` 被忽略（报告写明）；
   只有候选完整但个数不足以计算离散度时，才允许只用手填值。v2.11 候选有未知 R 时手填 0.01 就能让判定通过。
15. **登记顺序用行号（v2.12）**：“样本外登记是否早于这个想法的第一次回测”按登记簿的行号比较（登记簿只追加，行号就是真实顺序），
   时间戳只作参考；时钟精度（Windows）或时钟调整不会再造成误判。
16. **复核（v2.12，外部审查 v2.11 P2-2）**：`research verify --job …` 与新增的 `research portfolio-verify --variant …` 重跑一次并比较
   成交哈希、**结果哈希**（按交易排序的初始风险、R、风险来源、净盈亏）、版本与未知 R 笔数。只有全部一致且没有 R 未知才报告“完整复现”；
   成交一致但有 R 未知报告“成交一致、风险证据不完整”（退出码 1）。`portfolio-verify` 不改 latest、不记入想法登记簿。
17. **复盘的 R（v2.12，外部审查 v2.11 P2-1）**：只用 freqtrade 数据库里记录的初始风险；缺记录时 R 为空，不和有记录的交易混算。
   `s03-ft-export` 按服务器上策略实际的止损参数（`S03_FT_CONFIG_FILE`、`S03_FT_STRATEGY_DIR`）另算“估算 R”，单独列出；
   数据库读不到的原因（不存在、没有权限、没有表）写进 `metrics.json` 的 `risk_evidence` 和 `metrics.md`。
10. **止损滑点压力 `stopslip` 覆盖框架的止损类离场（v2.10）**：`fw_stop_crossed`、`fw_invalid_stop:*` 也是市价止损离场，一样扣额外滑点。

**结果可复核**：组合回测每次运行一个独立目录 `research/results/portfolio/<方案>/run-<时间>/`，`latest.json` 原子替换。
v2.8：运行开始时 latest 先写成 `running`；运行失败、或中途任何一步出错（读结果、算统计、写文件）都写成 `error`——v2.7 遇到异常会留下上一次成功的 latest。
判定时核对状态、版本指纹、实验标识、时间段和逐笔文件的 sha256。

**研究方案必须真的不同（v2.8）**：方案参数通过 `S03_RESEARCH_OVERRIDES` 传给框架，优先于策略的 `framework_params`（只在回测里生效）。
每次运行记录实际生效的参数（`effective_params`）；方案与 base 的实际参数相同时（例如策略本身就用 floor，再跑 `stop_floor`），这个方案记为失败、不运行。
版本指纹包含：代码、解析后的最终配置（Pockydetrader 用 `freqtrade show-config`，含附加配置与 `FREQTRADE__…` 环境变量，密钥显示为 REDACTED；
hyper-trader 用解析后的策略 / 成本 / 风控设置）、依赖版本、历史事件文件、数据文件的**内容**校验和。
`verify` 要求两次都成功且都有哈希；订单哈希包含 freqtrade 导出的全部订单字段（回测导出本身不含挂单状态）。

**回放的事件窗口（hyper-trader）**：回放现在读取历史事件文件，事件前后不新开仓、撤掉已挂入场单，与实盘一致。

**对比方案 `fill_exit`、`fill_keep`（Pockydetrader）**：成交价更优、止损太近时“立即离场”或“保留原结构止损”，与 base（放宽到下限）做组合回测对比；它们是不同的方案（计入尝试次数），不是压力方案。

**止损滑点压力 `stopslip`（Pockydetrader）**：对止损离场的交易，事后再扣“额外滑点 × 入场名义价值”，按初始风险折成 R。
这是近似：不改变触发时点，部分止盈后的剩余仓位按全部名义价值扣（偏保守）。

**仍未解决（结论里要写明）**：真正的滚动“训练 → 冻结 → 测试”未自动化；尝试次数仍靠登记与矩阵方案数（矩阵之外试过的参数不会自动计入）；资金费翻倍（Pockydetrader）、
跳空与排队未实现；hyper-trader 的组合回测是交易层近似；回测不应用新闻守卫。

## 研究流程的修正（v2.6，来自外部审查）

**统计判定（`fwresearch/stats.py`）**：

| 情况 | v2.5 及以前 | v2.6 |
|---|---|---|
| 30–99 笔 | 可以判“通过” | 最多判“证据不足”（G1 要求 ≥ 100 笔） |
| 某项检验无法判定（DSR 缺数据、未指定样本外段等） | 被排除，其余通过就算通过 | 判“证据不足”，并列出缺哪项 |
| PBO、成本压力 | 计算了但不进总判定 | `lab matrix` 的总判定：任一部分不通过 → 不通过；缺任一部分 → 证据不足 |
| 样本外 | 没有 | `--holdout-start <日期>`：之后的交易单独检验，期望 R > 0 且 ≥ 10 笔（示例值）；不指定 → 证据不足 |
| 逐笔不独立 | 只有逐笔 Bootstrap | 另加按周汇总 R 的 Bootstrap（必需检验） |
| `walk_forward` | 名字像滚动验证 | 报告里改叫“分段一致性”：同一批结果按时间切段，不是“训练 → 冻结 → 样本外”的滚动验证 |
| 只登记 1 种方案 | DSR 未判定 | DSR 退化为 PSR 判定，并提示如实登记尝试次数 |

符号翻转检验假设零假设下 R 关于 0 对称；止损截断在 −1R、盈利长尾时只作参考，以 Bootstrap 为主。

**可复核性**：`plan` 写入任务清单 `research/jobs.json` 和版本指纹（代码、配置、数据文件清单等的哈希）；`run` 先删旧结果再跑；
`aggregate` 与 `lab matrix` 只用清单里、成功、指纹一致的任务（被排除的会列出来）。Pockydetrader 的回测一律 `--cache none`
（freqtrade 的缓存不包含框架基类和外部文件）；复核哈希包含净盈亏、费用、资金费、止损和全部订单。`base` 方案固定 `stop_min_mode = skip`。

**组合回测是主证据**：研究矩阵（单币 × 单年）只作诊断——测不到组合约束、年末强制平仓、合并的逐笔记录不是一个账户的路径。

| 模板 | 命令 | 做法 |
|---|---|---|
| Pockydetrader | `s03ft research portfolio --variant base --timerange 20220101-` | freqtrade 原生的多交易对、连续时间、共享余额回测（含框架全部入场检查） |
| hyper-trader | `python3 scripts/research_matrix.py portfolio --since 2022-01-01` | 每个币连续时间回放，再按同时持仓数、总风险取舍、共享权益复利（`fwresearch/portfolio.py`，交易层近似：被挡掉之后的信号不重算、不查相关性） |

组合回测的逐笔 CSV 在 `research/results/portfolio/<方案>.csv`，可交给 `lab stats --trades … --holdout-start …`。CSV 有 `regime` 列（开仓时行情：u / d / r / ?），结果里的 `by_regime` 按“行情 × 方向”给出笔数、净盈亏、胜率、每笔平均 R（v2.38，只描述，不做显著性判断）。v2.39 起另有 `asset` 列（开仓时单币趋势分桶：l / n / g / ?）和 `by_asset`。
权益曲线按已平仓交易计算，不含持仓浮亏。

**压力方案（每个只改一个因素）**：Pockydetrader 有 `cost2x`（每边 0.19%）、`delay1`（入场推迟一根 K 线，只在回测生效）；
hyper-trader 有 `cost2x`（手续费 × 2、滑点 × 3，止损单也按此滑点）、`funding2x`。`lab matrix --stress auto` 用清单里跑过的压力方案，`cost2x` 必须有。
**仍未实现（结论里要写明）**：Pockydetrader 的止损额外滑点与跳空、资金费 × 2、未成交与排队；hyper-trader 回放不应用事件窗口与新闻守卫。

## 命令一览

| 命令 | 作用 |
|---|---|
| `s03ft research entry-signal --idea <id> [--start 20220101] [--horizons 1,3,7,14]` | v2.94 入场信号检验：和随机入场比较（只用样本内，只报告） |
| `s03ft research prevalidate --idea <id> [--checks mcpt,plateau,walk_forward] [--start 20220101] [--n-perm N]` | v2.75 预验证：MCPT、参数平原、滚动前推（只用开发段）；阈值文件 `user_data/fw_prevalidate.json` 由你设定 |
| `s03ft lab factors [--universe crypto-top|ndx100|us-perps|us-perps-long] [--coins …] [--mode auto|cross_section|time_series] [--horizon N] [--library core|alpha158|alpha101|haa|gtja191|academic|all] [--no-dup-check]` | 筛因子（v2.73 默认加密池前 30，跨币种比较；v2.74 默认做换皮检测，`--library` 加入已知因子库），输出 `research/lab/factors-<范围>-*.json|md` |
| `s03ft lab universe fetch|import|show` | v2.73：纳斯达克 100 成分股快照 |
| `s03ft lab usdata perps|perp-data|stocks|fred|cboe|review|show` | v2.76：美股数据层（交易所美股永续、正股长样本、FRED、VIX；手动命令） |
| `s03ft lab stats --trades <csv> --holdout-start <日期>` | 对一份逐笔交易做统计检验（不指定样本外段 → 证据不足） |
| `s03ft lab matrix --holdout-start <日期> [--stress auto]` | 研究矩阵的多方案检验（含 PBO、压力方案的总判定） |
| `s03ft lab idea add|list|show|move|attach|trials` | 想法登记簿（`research/ideas.jsonl`，只追加，建议提交到仓库） |
| `s03ft lab news check|blocks|daily|backfill|replay` | 新闻（Odaily，可加 EQN）：自检、当前守卫、每日汇总；另有 `collect`、`backfill`、`replay`（见上一节） |

来源与许可见 `fwresearch/NOTICE.md`。
