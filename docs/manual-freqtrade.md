# 交易框架模板手册（freqtrade · 默认策略 MartinLukPullback · Learner v2.109 开发版 · 含 v2.83 离线证据采集（基于 Fool v2.53））

本手册描述**当前代码**的行为。旧版 S-03 策略（S03Strategy、日线 9 日 EMA、3R/5R 分批、4 个标的等）只存在于 git 历史 v1.x，与本模板无关。
命令细节以 `README.md` 为准；框架接口见 `docs/FRAMEWORK.md`；研究与统计口径见 `docs/RESEARCH_LAB.md`；已知问题见 `docs/REFERENCE.md`。

证据标签：**已核验事实**（读代码或运行得到）/ **来源方观点** / **模型推断** / **未知**。阈值标签：**用户设定** / **示例值** / **经数据验证**。本手册里的数值除特别说明外都是示例值。

## 结论摘要

- 这是一个**策略留空**的框架。默认策略 `MyStrategy` 是空白模板，不会开仓；`examples/strategies/SmaCrossExample.py` 只用来验证链路能跑通，它在测试数据上的结果不代表任何优势。
- 框架负责风控与执行（只要策略不覆盖框架回调）：入场计划随订单保存、止损护栏、按风险定仓、强平距离、入场前检查、交易所端止损、分批止盈、最长持有、Protections。
- 研究流程：登记想法 → 筛因子 → 写策略 → 偏差检查 → **组合回测（主证据）** + 研究矩阵（诊断）→ 统计检验 → 你批准 → dry-run → 小额实盘。
- 本手册不预测收益。任何策略都要先过 G0–G9；实盘（关闭 `dry_run`）只能由你本人操作。

## 1. 适用范围

| 项目 | 当前设置 | 标签 |
|---|---|---|
| 交易所 | Binance USDⓈ-M 永续，逐仓 | 用户设定 |
| 交易方向 | 多空都做（`fw_trade_direction: both`）；可改为只做多 `long` 或只做空 `short`，或用 `fw_pair_directions` 按交易对设置 | 用户设定 |
| 交易对 | 全市场永续（加密货币 + 美股永续）+ 流动性过滤（`pairlists`；见 README 第 4 节“交易对范围”） | 用户设定 |
| 同时持仓 | 加密货币 5 笔、美股永续 5 笔（`fw_limits.max_positions`）；freqtrade 的 `max_open_trades` 保持 -1 | 用户设定 |
| 运行模式 | `dry_run: true`（改为 false 属于 G9，只能由你操作） | 用户设定 |
| 周期 | **只由策略的 `timeframe` 决定**；配置里不要写 `timeframe`（会覆盖策略，`s03ft doctor` 会检查） | 已核验事实 |
| 本地试跑 | `user_data/config-test-okx.json`（OKX 公开数据，不需要账号）；本机专属设置（例如代理证书）放在仓库外，用 `S03_FT_EXTRA_CONFIG` 附加 | — |

## 2. 流程总览

```
登记想法 → 筛因子 → 写成策略 → G0 偏差检查 → 组合回测 + 研究矩阵 → 统计检验 → 你批准 → dry-run ≥ 4 周 → 小额实盘
 lab idea   lab factors          research g0     research portfolio / run   lab stats / lab matrix   idea move --by human
```

每一步的命令见 `README.md` 第 11 节。每换一次参数都是一次新的尝试，要登记（`lab idea move --to backtesting`），它会进入 Deflated Sharpe 的尝试次数。

## 3. 框架保证什么、不保证什么

| 保证（策略不覆盖框架回调时） | 实现 | 限制 |
|---|---|---|
| 止损与订单绑定 | 信号行的 `fw_stop`、`fw_entry_cap`、信号时间写进 `enter_tag`，随订单存进数据库；定仓、杠杆、入场检查、成交后的止损都只读这份计划 | 手动开仓（没有框架计划）会被立即平仓 |
| 止损护栏 0.8%–3% | 按下单价检查；成交后按成交价再查：止损必须在成交价的正确一侧（多单低于、空单高于）、距离不超过上限、实际风险不超过预算，否则立即市价离场（`fw_invalid_stop:<原因>`）；成交价更优导致距离不足下限时按 `better_fill_policy` 处理（默认放宽到下限，可选立即离场或保留原止损） | 跳空穿过止损时按交易所实际成交价离场，亏损可能超过 1R |
| 单笔风险（v2.23 起必填，配置 `fw_limits.risk_per_trade`） | 名义价值 = 权益 × 单笔风险 /（止损距离 + 往返成本 0.16% + 资金费预留），且 ≤ 1 倍权益 | 成本与资金费只是**预留**，不代表回测已按这个口径扣费 |
| 强平距离 ≥ 3 × 止损距离 | 逐仓杠杆公式，维持保证金率用估计值，杠杆 ≤ 30 与交易所上限 | 维持保证金率未逐笔核对交易所档位表（HYPE 2.5% 为估计） |
| 入场前检查 | 新闻守卫（按方向；宏观发布窗口拦全部，v2.25）、总在险风险 ≤ `fw_limits.max_open_risk`（v2.23 起必填；挂单按下单数量和下单时生效的止损计入）、同方向净敞口 ≤ `max_net_exposure_r`（按 β 折算；相关性限制已在 v2.45 删除）；有部分成交、未撤完的入场单时一律拒绝 | 检查本身出错一律拒绝入场；缺日线、缺止损信息也拒绝 |
| 交易所端止损 | 按绝对价格挂出，按**标记价**触发（`stoploss_price_type: mark`） | 市价止损的滑点由交易所决定 |
| 分批止盈 | 每一档按实际成交量确认完成；有未完成订单时不重复下单；同一档 3 次未成交就跳过并告警 | 回测在每根 K 线开盘价评估，实盘约每 5 秒评估一次 |
| 最长持有 30 天、Protections | 6 次止损 / 7 天 → 停 1 天；日回撤 2%、周回撤 4% 停新仓；平仓后冷却 60 分钟 | Protections 只按已实现盈亏计算，不是浮亏的实时熔断 |

## 4. 接入策略

1. 按 `docs/STRATEGY_TEMPLATE.md` 写规格（想法 id、假设、证伪条件、参数表）。
2. 修改 `user_data/strategies/MyStrategy.py`（删掉 `is_template = True`），或另建策略类并把配置的 `"strategy"` 改成它。
3. 在 `populate_entry_trend()` 写 `enter_long = 1` 或 `enter_short = 1` 和 `fw_stop`（绝对止损价：多单在下方、空单在上方），可选 `fw_entry_cap`（最差可接受的入场价：多单是限价上限、空单是限价下限）；可选 `take_profit_legs()`、`strategy_exit()`、`populate_exit_trend()`。
4. 不要覆盖 `advise_entry`、`custom_stake_amount`、`leverage`、`custom_stoploss`、`confirm_trade_entry`、`order_filled`、`adjust_trade_position`、`custom_exit`、`check_entry_timeout`、`bot_loop_start`；覆盖 `informative_pairs()` 时要合并 `super().informative_pairs()`（框架靠它订阅相关性检查要用的日线）。
5. `pytest -q`、`s03ft research g0`，再进入回测。

## 5. 回测与验证门槛

| 工具 | 用途 | 注意 |
|---|---|---|
| `s03ft research portfolio --all --idea <id> --trials base,stop_floor` | 白名单全部交易对、连续时间、共享余额的组合回测，**上线主证据** | 权益曲线按已平仓交易计算，不含浮亏 |
| `s03ft research plan --idea <id>` / `run` / `aggregate` / `verify` | 单币 × 单年的研究矩阵，用于拆解贡献；只作诊断（v2.10 起上线判定的 PBO 改用组合回测的候选方案） | 测不到组合约束，年末强制平仓，合并结果不是一个账户的路径 |
| `s03ft research verdict --idea <id>` | **唯一的上线判定**：组合回测 + 策略声明的全部压力方案 + 事先登记的样本外段 + PBO | 30–99 笔、缺任一压力方案、样本外未登记（或登记晚于回测）、有数据缺口、算不出 PBO，最多判“证据不足”；只采用同一实验（时间段、交易对、版本）的运行 |
| 压力方案（框架最低要求 `cost2x`、`stopslip`；`delay1` 默认要求，去掉须在 `research_stress_waivers` 写理由） | `cost2x`（每边 0.19%）、`delay1`（入场推迟一根 K 线）、`stopslip`（止损离场额外扣滑点，事后近似） | 跳空、资金费 × 2、未成交排队**未实现** |

门槛 G0–G9 见 `docs/STRATEGY_TEMPLATE.md` 第 10 节。要点：G1 ≥ 100 笔；G2 回测之前登记样本外起点（目标约 30%，程序接受 20%–50%，这是门槛变更，理由见 `docs/STRATEGY_TEMPLATE.md`）；G3 的“分段一致性”不是训练-测试的滚动验证；G4 尝试次数如实登记；G8 dry-run ≥ 4 周且 ≥ 20 笔；G9 小额实盘须你书面授权。

研究结果可复核：任务清单与版本指纹、`--cache none`、复核哈希包含净盈亏、费用、资金费、止损与订单（详见 `docs/RESEARCH_LAB.md`）。
freqtrade 回测按 K 线内成交假设，不模拟排队、冲击与完整的部分成交；止损按止损价成交，只有整根 K 线都在止损价之下时才按开盘价成交（来源方观点：freqtrade 文档“Assumptions made by backtesting”）。

## 6. 执行与异常处理

| 情况 | 框架行为 |
|---|---|
| 入场单未成交 | 直接成交单 3 分钟、挂单 60 分钟（`fw_entry.taker_wait_min` / `max_wait_min`，示例值）由框架撤单；freqtrade 的 `unfilledtimeout.entry`（60 分钟）是硬上限（v2.20） |
| 入场单部分成交 | 立即撤掉剩余部分（`check_entry_timeout`），已成交部分在下一轮循环（约 5 秒）绑定止损并挂到交易所 |
| 部分成交但撤单没完成（**部分修复**） | 已成交部分低于最小下单额时 freqtrade 拒绝撤单，单子一直挂着，已成交部分没有止损也不能下离场单。框架拒绝一切新开仓；`bot_loop_start` 每轮检查（不受 3 分钟超时分支影响，首次发现时间存数据库），60 秒（示例值）后记 ERROR；监控进程从 `/status` 发 critical 告警 `entry_partial_stuck`；需要你在交易所手动处理 |
| 价格已穿过止损、引擎还没采用这个止损（首次绑定前已跌破、重启恢复、成交确认延迟） | 立即市价离场，原因 `fw_stop_crossed`，记 ERROR；离场失败时每轮重试；监控按 critical 告警 |
| 成交后止损无效 | 立即市价离场，原因 `fw_invalid_stop:<原因>`，并写错误日志 |
| 进程重启 | 计划在数据库的 `enter_tag` 里，第一次 `custom_stoploss` / `custom_exit` 调用时重新绑定 |
| 新闻守卫文件过期 | 守卫失效（不卡交易）并告警；一家来源失败时状态 `degraded`，另一家照常 |

## 7. 监控、日历、新闻与 OpenClaw

- 行情监控与告警、复盘指标：见 `docs/REFERENCE.md`。复盘的“最长连亏”按全账户平仓顺序计算。
- 新闻事件守卫（Odaily，可加 EQN；只收紧、只看正文）：见 `docs/RESEARCH_LAB.md`。
- OpenClaw 4 个 agent 通过 `s03ft` 操作，唯一能影响交易的动作是暂停新开仓；见 `OPENCLAW.md`。

## 8. 已知限制（未解决）

- 维持保证金率、资金费口径、交易所实际费率未按账户核对（未知）。
- 研究矩阵与组合回测都没有实现止损额外滑点、跳空、资金费 × 2、未成交排队；结论里要写明。
- “分段一致性”不是滚动的训练-测试验证；真正的滚动验证需要逐段选参、冻结、测试（框架未自动化）。
- 统计检验按逐笔或按周抽样；多币同时持仓、行情阶段聚集时，区间可能仍偏窄（模型推断）。
- 入场单部分成交后 freqtrade 拒绝撤单（碎仓）或撤单未确认时，已成交部分没有止损，框架只能暂停新开仓并告警，需要人工处理（部分修复）。
- 上线判定的 PBO 用组合回测候选方案的已实现盈亏（按平仓时间），不含持仓期间的浮动盈亏（模型限制）。
- 部分成交撤单没完成时，没有止损的部分有多大不确定（交易所没确认撤单时可以是任意大小）；不支持无人值守，需要人工按 `docs/FRAMEWORK.md` 的步骤处理。
- 上线判定的尝试次数只计入想法登记簿与研究矩阵里的方案；在矩阵之外试过的参数不会自动计入，必须如实登记。
- FreqAI 未启用，没有任何实现。

## 9. 版本记录

| 版本 | 内容 |
|---|---|
| v1.x | 原 S-03 策略（已移除，见 git 历史） |
| v2.0 | 改为策略留空的框架模板 |
| v2.2 | 研究前端：想法登记、因子库、统计检验；加入 HYPE 与跨币种比较 |
| v2.3–v2.5 | 新闻事件守卫（BlockBeats + Odaily，规则只看正文） |
| v2.6 | 按外部审查修正：止损随订单绑定、入场检查出错即拒绝、周期以策略为准、分批止盈按成交确认、总风险含挂单、缺数据即拒绝、组合回测、可复核的研究流程、更严格的统计判定、标记价止损、最长连亏口径；本手册重写 |
| v2.7 | 按第二轮审查修正：部分成交时立即撤剩余并挂止损（撤单失败的情形见 v2.8）、挂单风险按下单数量计、上线判定单一入口、必需压力方案随策略声明、样本外起点事先登记并按入场时间归属、失败运行不留可用旧结果、指纹覆盖最终配置与数据内容、`better_fill_policy` 参数 |
| v2.8 | 按第三轮审查修正：挂单风险用下单时实际生效的止损（与定仓一致）；部分成交撤单失败时拒绝新开仓并告警（文档改为“部分修复”）；上线判定加入 PBO 与矩阵尝试次数；只采用同一实验（时间段、交易对、版本）的运行，缺哈希、清单过期一律拒绝；样本外起点须落在回测区间内、登记早于回测；组合回测中途出错不留旧结果；数据缺口查起点、终点与内部断档；研究方案参数优先于策略参数，与 base 相同的方案不运行；G2 门槛变更写明理由 |
| v2.9 | 按第四轮审查修正：价格已穿过止损而引擎未采用时立即离场（`fw_stop_crossed`）；部分成交监测移到 `bot_loop_start` 并持久化，监控新增 critical 告警、修正普通挂单的 `stop_missing` 误报；每次回测自动记入想法登记簿，样本外须早于想法的第一次回测、组合回测与矩阵须属于同一想法；PBO 的矩阵证据须完整且哈希一致；框架最低压力方案；手填 Sharpe 离散度不能小于矩阵值 |
| v2.10 | 按第五轮审查修正：研究、组合回测、复盘的 R 共用同一口径（成交量 × 初始止损，不用兜底价）；`fw_stop_crossed`、`fw_invalid_stop` 计入 stopslip 压力与框架止损保护；监控读不到状态时保留计时并告警；PBO 改用组合回测的候选方案、只用开发区间；部分成交裸露规模的文档更正 |
| v2.11 | 按第六轮审查修正：R 未知的交易逐层清点、最多判“证据不足”（不再静默排除）；研究端 R 的分母改用回测时记录的初始风险，复盘端读 freqtrade 数据库；事后推算用策略实际的止损上下限；PBO 周网格首尾覆盖并核对守恒；版本指纹补上风险模块 |
| v2.12 | 按第七轮审查修正：候选方案的风险完整性独立判定，手填离散度不能替代缺失的证据；复核比较最终 R（新增 `portfolio-verify`）；复盘 R 只用记录、估算单列并报告读不到的原因；登记顺序用登记簿行号；指纹路径跨平台一致 |
| v2.13 | freqtrade 升级到 2026.10（需要 Python ≥ 3.12）；支持多单与空单（止损、定仓、杠杆、止损穿越、分批止盈、相关性、风险记录、R、监控都按方向处理）；交易方向在配置里设置（`fw_trade_direction` 全局、`fw_pair_directions` 按交易对），默认多空都做；`s03ft doctor` 检查方向设置和监控交易对与白名单一致 |
| v2.14 | 资产类别接口：配置 `fw_asset_classes` 把交易所的美股永续（例如 Binance TSLA/USDT:USDT）归到 `us_equity`，按 NYSE 交易日历（休市、提前收盘、夏令时）限制开仓，可选收盘 / 长假 / 个股事件前平仓，风险参数只能更严格；没声明的 TradFi 合约拒绝入场；新日历用 `register_calendar` 接入；`s03ft doctor` 检查类别配置。默认不启用 |
| v2.15 | 模拟盘与回测的交易所端口：Binance / OKX / Hyperliquid 三套配置（加密货币 + 美股永续，标 `fw_sim_only`，实盘模式拒绝启动，不需要密钥）；`s03ft sim list / data / backtest / dryrun`；Hyperliquid 用逐对下载累积最近 5000 根 K 线；TradFi 识别补上 OKX `instCategory` 与 Hyperliquid HIP-3；README 标注推荐的新闻 API（EQN、BlockBeats、Odaily） |
| v2.16 | 交易所官方模拟盘：Binance Demo Trading 与 Hyperliquid testnet 两套配置（`dry_run = false`、标 `fw_testnet_only`、单独数据库、关闭 WebSocket）；凭据只放权限 600 的 env 文件（模板 `deploy/testnet-*.env.example`），`s03ft testnet check / run`；框架守卫 `fw_venue.py` 核对 freqtrade 实际使用的接口全部是测试环境、Hyperliquid 按测试网签名，否则拒绝启动与入场 |
| v2.17 | 官方模拟盘增加 Bybit（原生 demo_trading）、Bitget（同域名 + PAPTRADING 头）、OKX（同域名 + x-simulated-trading 头）、Gate（新测试网域名 api-testnet.gateapi.io，旧域名不允许）；守卫按交易所规则核对主机、ccxt 选项与请求头；OKX、Bitget 凭据含 Passphrase |
| v2.18 | 模拟配置与官方模拟盘配置开放所在交易所的全部永续：freqtrade 动态列表（模拟配置加流动性过滤：成交额、上线天数、价差，示例值）；`us_equity.auto_tradfi` 按交易所元数据自动归类股票合约，默认排除商品、外汇、非美股、未上市公司（`DEFAULT_TRADFI_EXCLUDE` + `pair_blacklist`）；TradFi 识别补上 Bitget `isRwa`；`s03ft sim pairs` 存固定列表供回测与下载数据（有幸存者偏差）；实盘模板 config.json 不变 |
| v2.19 | 挂单入场：配置 `fw_entry.mode` = taker（默认，行为不变）/ maker（同侧最优价）/ limit（策略的 `fw_entry_price`）；挂单期间按等待时间、止损先穿、反向信号、入场闸门撤单；定仓与止损护栏按挂单价；post-only 用 freqtrade 的 `order_time_in_force`；研究压力方案 `fillthru` 在挂单模式下自动必需；`s03ft doctor` 检查设置一致性 |
| v2.20 | 入场方式默认 auto：三种都开放，策略在信号行写 `fw_entry_mode` 逐个选（没写时有挂单价就挂 limit，否则直接成交）；配置仍可锁定一种；`unfilledtimeout.entry` 改为 60 分钟硬上限，直接成交单 3 分钟由框架撤单；auto 下只用直接成交的策略可写理由豁免 `fillthru`；核对了阶段挂单止盈止损的可行范围（未实现） |
| v2.21 | 按外部审计修正：重启后 PAUSED（不再 STOPPED）并告警；下单价越过计划边界拒绝入场、价格夹取比例 0.05；交易所上没有止损单不算采用，缺失 60 秒以 `fw_no_exchange_stop` 离场；研究回测用 1 分钟撮合明细并检查数据；实盘配置的入场方式参与 `fillthru` 判断；可选总开关 `fw_kill_switch`；maker 无订单簿拒绝；新闻守卫失效告警；记录版本 / 参数哈希、完整计划快照与执行质量 |
| v2.22 | 新闻从“只拦截”改为辅助交易：事件带方向倾向（rule / tag 两种归属）作为数据列交给策略（`uses_news`）；守卫按方向（利空拦做多、利好拦做空、交易所级拦全部）；EQN 事件触发扫描（WebSocket + REST 5 秒兜底，`s03-news-eqn`），新事件立即重新评估相关交易对；新闻单同一事件只开一次；实盘默认只写影子账本（`fw_news.live_orders`）；回测用事件历史（`S03_NEWS_EVENTS_HISTORY`），没有就判“证据不足”；示例策略 NewsEventExample |
| v2.23 | 默认策略改为 MartinLukPullback（全市场配置下也能产生信号）；单笔风险与总在险风险没有默认值，必须在配置 `fw_limits` 填写，没填拒绝启动；最大同时持仓数默认不限（`max_open_trades = -1`）；相关性限制与最长持仓默认关闭；`fwresearch limits` 按回测推导交易限制的实测值与候选值；README 列出建议检查的交易条件与杠杆风险 |
| v2.24 | MartinLukPullback 自带默认风险配置：单笔 0.406%、总在险 2.03%（用户设定的 15% 最大回撤 ÷ 测量回测最大回撤 36.95R，持仓峰值 5）；弹性风险 `fw_risk_scaling`：按已实现回撤分档缩放单笔与总在险风险（33% / 50% / 67% → 0.75 / 0.5 / 0.25，示例值），收复后恢复；配置填了值就覆盖策略 |
| v2.25 | 宏观事件守卫并入新闻：Odaily / BlockBeats / EQN 快讯确认了发布时间（预告）或已公布（确认）的 CPI、PPI、非农、FOMC、PCE、GDP、鲍威尔讲话，在发布前 120 分钟到后 60 分钟拦截全部新开仓（`fw_news.macro_guard`，可关闭）；没有快讯就不拦；官方日历守卫改为可选、默认关闭（`S03_EVENT_CALENDAR_GUARD=1` 恢复），`s03ft doctor` 只在开启时检查日历 |
| v2.26 | 项目改名 Pockydetrader；官方模拟盘交易对体检 `s03ft testnet pairs`（只保留可交易、行情新鲜、有成交的交易对，`testnet run` 默认使用）；只读对账 `s03ft testnet reconcile`（交易所持仓 / 挂单 ↔ freqtrade 数据库） |
| v2.27 | freqtrade 升级到 2026.11（要求 pandas ≥ 3.0；Hyperliquid 只减仓订单的成交数量修正；回测回撤计入合约持仓浮动盈亏；价格取整重写）。框架代码不需要改动：全部测试通过，MartinLukPullback 同一区间回测 224 笔逐笔一致，新闻触发重新评估在 dry-run 实测正常；新增 `tests/test_freqtrade_internals.py` 核对框架依赖的 freqtrade 内部行为 |
| v2.28 | 所有配置默认全市场（加密货币 + 美股永续）+ 流动性过滤（实盘模板与本地试跑配置也改为动态列表，美股个股事件文件不再是必要条件）；按资产类别的持仓数上限 `fw_limits.max_positions`（加密货币 5、美股永续 5，用户设定，可改、可写 null 不限）；`s03ft pairs freeze` 生成固定列表供回测、下载数据和研究矩阵使用 |
| v2.29 | 按审查修复：总开关按实时标记价计算浮亏、触发时撤入场挂单；同方向净敞口上限（按对 BTC 的 β 折算，`max_net_exposure_r` 3.0，示例值）与集中止损压力 `clusterstop`；维持保证金用交易所分档并在成交后复核强平距离；下单价取整到安全一侧、按取整后的价格核对，配置加 `PriceFilter`；弹性风险按平仓笔数缓存；名额按策略优先级 `fw_priority` 与当时 24 小时成交额分配；回测按当时的成交额与上市天数选币，冻结列表缺这些条件时判定最高“证据不足”；修正相关性检查在回测里使用未来日线的问题 |
| v2.30 | 美股合约（OKX、Hyperliquid、Bitget、Binance 的股票永续）：休市时可以开仓，单笔风险 × 0.5（`closed_entry_risk_scale`，用户设定）；接入 Nasdaq 公开财报日历（无需 Key，`s03-equity-events` 每天更新，`s03ft equity-events build` 回填历史），财报前 24 小时到后 1 小时不开新仓、持仓在财报前平掉（示例值）；财报按代码匹配，可用 `event_aliases` 把杠杆 ETF 映射到标的 |
| v2.31 | 按审查修复：休市可开仓时开盘前 / 收盘后同样有 15 分钟缓冲；盘前、盘后财报的禁止开仓延续到下次开盘缓冲结束；休市开仓至少按 3% 跳空定仓（`closed_gap_floor_pct`，用户设定）；财报日历严重失败时不刷新生成时间、个别远期日期失败不告警；每日快照与按当时可见的财报历史（`s03ft equity-events pit`）；研究提示检查财报文件覆盖范围；总开关一次批量取价、不重试；注定被拒的高优先级信号不再占名额 |
| v2.32 | 交易所级新闻事件（被盗、宕机、暂停提现等）不论哪个交易所、包括本交易所，都当作全市场利空：只拦新开多单，空单照常（用户设定） |
| v2.33 | 交易所级新闻事件按“件”算（用户设定 2026-12-09）：同一交易所、同一类别的后续报道并入同一事件，不再续期，守卫最多 12 小时；后续 / 利好报道不生成事件；enforcement 只认真正的执法。交易行为：交易所出事后的做多拦截时间大幅缩短 |
| v2.34 | MartinLukPullback 可选模式（默认关闭）：退出模式 `luk_exit` V0–V3、日线回撤入场背景 `luk_entry`。默认不改变交易行为，打开任何一个都是新的研究尝试 |
| v2.35 | 行情状态（`fw_regime.py`）：在信息层和策略层之间按参考标的已收盘日线判断上涨 / 下跌 / 震荡（EMA50 方向 + ADX(14) ≥ 20，连续 2 天确认；加密货币看 BTC，美股永续看自己），每根 K 线带 `regime` 列给策略用；默认只算不拦，`fw_regime.gate` 打开后按状态清掉不允许的方向（用户设定）。阈值都是示例值 |
| v2.36 | 策略槽位（`fw_regime.slots`，震荡槽空置、趋势槽 MartinLukPullback）与按行情改参数（`fw_regime.params`：只调上涨 / 下跌；入场参数按信号行、离场与 `risk_scale` 按开仓时状态，持仓期间不变；`risk_scale` ≤ 1）。入场计划新增 `g=` 记录开仓时行情，复盘按它拆分。默认都关闭，关闭时 MartinLukPullback 信号与 v2.35 逐行相同。用户设定 2026-12-11 |
| v2.37 | 删除官方事件日历（美联储 FOMC、BLS、BEA；v2.25 起默认关闭）：去掉 `monitor/events_calendar.py`、`s03-events` 服务与定时器、`/etc/s03/events.env`、`s03ft events` 命令、框架的 `event_*` 参数与日历检查；宏观事件只由新闻宏观守卫处理。默认关闭时交易行为不变。用户决定 2026-12-11 |
| v2.38 | 按开仓时行情状态复盘：组合回测的逐笔 CSV 加 `regime` 列、结果加 `by_regime`（行情 × 方向：笔数、净盈亏、胜率、每笔平均 R）；`s03ft metrics` / `status` / `daily` 输出 `by_regime`。只读统计，交易行为不变 |
| v2.39 | 选股 / 选币并入框架：`luk_selection` 改名 `fw_selection`（旧键启动报错），由框架在策略信号之后对所有策略统一调用，默认关闭（MartinLukML05 默认打开）；合并 MartinLukML05 策略。两级趋势：市场级 `fw_regime`（BTC EMA50 + ADX），单币级 `fw_regime.asset`（收盘 > EMA50 > EMA150 = 领先，示例值），每笔入场计划记开仓时分桶 `a=`，复盘加 `by_asset`。只记录不拦信号，默认设置下交易行为不变。用户设定 2026-12-11 |
| v2.40 | 策略路由：新策略 `FwRouter`（`fw_router.py`），配置 `fw_router` 写槽位 → 子策略类名，默认只在趋势槽位挂 MartinLukPullback、震荡空置（用户设定 2026-12-11）；按 `fw_regime.slots` 每根 K 线选一个子策略，入场计划记 `k=`，离场交回开仓的子策略，风险和名额统一计算；版本快照加入子策略文件和 `fw_regime` / `fw_selection` / `fw_router`。只挂 Pullback 时与单独运行逐笔相同（OKX 3 币 1h，420 笔，已核验）。不用 FwRouter 时行为不变 |
| v2.41 | 精简（用户决定 2026-12-11）：删除 Bybit / Bitget / Gate 的官方模拟盘配置和代码分支（保留 Binance、OKX、Hyperliquid）；删除 Vibe-Trading 接入（因子库桥接、`vt-check`、MCP 白名单代理 `mcp-guard`，移植的统计检验保留）；删除 BlockBeats 接口、MCP 与数据快照（`s03-news-data`），`fwresearch/blockbeats.py` 改名 `news_rules.py`，新闻守卫规则不变、周期采集只用 Odaily；OpenClaw 配置片段不再有 MCP 服务器。交易行为不变 |
| v2.42 | 可选的 Hermes Agent 运营方式（用户决定 2026-12-12）：一个 agent + 普通子 agent（`deploy/hermes/`，`install.sh --agent hermes`）。合并后的规则 `AGENTS.md` 与技能由 root 拥有；唤醒改为 `s03-hermes-wake`（systemd drop-in，`--oneshot`，只开 terminal / file / delegation / skills / todo）；监控告警可写进文件队列 `[agent_spool]`。Hermes 没有命令白名单、子 agent 继承全部工具，所以权限只有一份（底线 sudoers、文件权限、交易所端止损、总开关不变）。默认仍是 OpenClaw 4 个 agent，交易行为不变 |
| v2.43 | 默认 agent 改为 Hermes（用户决定 2026-12-12）：`install.sh` 不带 `--agent` 时装 Hermes，OpenClaw 用 `--agent openclaw`。主 agent 只调度：按任务类型读 `roles/<角色>.md`，用 `delegate_task` 交给一个角色子 agent，自己不执行命令；研究、复盘的角色子 agent 可再派一层叶子（`max_spawn_depth: 2`，最多 4 个并行）。README 开头加“交给 agent 运营”。交易行为不变 |
| v2.44 | Hermes 版直接用你已经装好的 Hermes agent（用户决定 2026-12-12）：`install.sh` 不再要求专用账号 `hermes`，`--agent-user` 默认是执行 sudo 的账号；不新建 profile，`S03_HERMES_PROFILE` 留空 = 用这个账号当前的 agent；`hermes.env` 写入 hermes 的绝对路径。配置片段只保留 S03 必需项（技能目录、无人值守 deny、S03 黑名单、delegation），不再关掉日常工具。新增 `s03-dispatch` 技能，平时对话里提到 S03 也按调度流程走。账号能 sudo 任意命令时只警告、照常安装。交易行为不变 |
| v2.45 | 精简（用户决定 2026-12-12）：删除相关性限制 `corr_threshold`（默认关闭，同方向风险由按 β 折算的净敞口 `max_net_exposure_r` 管）；已部署配置里写着 `null` 照常启动，写了数值会拒绝启动并提示删掉。删除根目录的 v2.0 旧手册；OPENCLAW.md、FRAMEWORK.md 不再写“默认空白模板”；手册补 v2.33、v2.34 并按版本排序。交易行为不变 |
| v2.46 | 全量审核 A8 / A9 / A11 / A12 / A13（用户决定 2026-12-12）：波动状态（参考标的日线 ATR 一年百分位 ≥ 0.7 = 高波动，示例值），入场计划记 `v=`，复盘加 `by_vol`（行情 × 波动 × 方向），`fw_regime.vol.risk_scale` 默认 1.0 不缩放；`fw_regime.class_reference` 可给资产类别指定参考合约（仓库里的 OKX 配置设为美股永续看 QQQ 永续，其他交易所不设）；`fw_regime.notify` 实盘 / dry-run 里状态切换写 `fw_regime_events.jsonl` 并发消息，监控转给 agent；新增 `s03-hermes-check` 在服务器上实机核实 Hermes 的技能目录、两层子 agent、命令黑名单和 `hermes send`；监控 `[auto_pause]` 在 `stop_missing`、`entry_partial_stuck` 出现时直接暂停新开仓。默认设置下开仓、离场、仓位不变（自动暂停打开后只会多停新开仓） |
| v2.47 | Hermes 实机自检第 3 项（两层子 agent）改用任务类型 `s03-selfcheck`：实机运行时主 agent 按规则拒绝了没写任务类型的派生请求（规则本身生效）。新增角色模板 `roles/s03-selfcheck.md`（只派 1 个叶子回口令，不执行命令），主 agent 规则表加一行。交易行为不变 |
| v2.48 | 按 dry-run 实测调整（用户决定 2026-12-12）：止损缺失告警的等待时间 `stop_missing_grace_s` 由 20 秒放宽到 60 秒（实测成交后止损晚挂 21.6 秒就触发了自动暂停）；Binance 配置（sim / testnet）的美股永续也看 QQQ 永续（`fw_regime.class_reference`），美股合约照旧由 `auto_tradfi` 自动归类、按美股规则管。已部署的 `/etc/s03` 配置不会被覆盖，需手动改 |
| v2.49 | 全量审核 A7 市场广度（用户决定 2026-12-12）：同类别白名单里单币趋势为领先、落后的占比 → 广度向上 / 分化 / 广度向下（30% / 30%，至少 5 个，示例值），每根 K 线带 `regime_breadth`，入场计划记 `b=`，复盘加 `by_breadth`。`fw_regime.breadth.combine` 打开后，上涨但广度不向上、下跌但广度不向下改判为震荡；默认关闭，交易行为不变 |
| v2.50 | 全量审核 A10（用户决定 2026-12-13）：监控的行情来源跟着 freqtrade 的交易所走（`venue = "auto"`，支持 Binance USDⓈ-M、OKX 永续，新增 `monitor/venues.py`；参考价取另一家），并自动盯所有持仓的交易对（`follow_positions`），修正以前只盯写死的 5 个币、其他持仓的价格类告警不触发的问题。仓库默认配置仍是 Binance。交易行为不变 |
| v2.51 | 外部检查 7 项中先改 1、2、3、6、7（用户决定 2026-12-14）：① 幸存者偏差：`pairs freeze` 默认放宽成交额和上市天数（`--current` 保留旧行为），回测里选币排名和市场广度的成员池按当天的条件过滤，上线判定报告新增“研究提示”；② 美股永续同方向净敞口：类别 params 单独写 `max_net_exposure_r` 才生效，β 对 `class_reference`（QQQ），默认不变；③ 总开关每 15 秒检查一次、状态文件按需写（`check_interval_s` / `write_interval_s`，示例值）；⑥ MartinLukML05 的 +1R 跟踪门槛在回测里只用截至上一根 K 线的最优价（去掉一根 5 分钟 K 线的前视），实盘不变；⑦ 监控 WebSocket 换代与登记连接加锁，旧连接不漏关、旧消息丢弃。第 4、5 项（波动预热、QQQ 历史短）默认配置下无影响，暂不改 |
| v2.52 | README 新增“先看：三类设置”（用户要求 2026-12-14）：固定不变的框架、你在允许范围内设定的风控（列出程序校验的范围）、你自己导入的选币与策略（不导入就用默认）。只改文档，交易行为不变 |
| v2.53 | agent 代你交易·第一阶段（用户决定 2026-12-18，5 条规则按建议）：白名单代理新增 `/policy`、`/preset`、`/resume`（`s03ft gate policy|preset|resume`），agent 只能在 `/etc/s03/agent-presets.json` 的方案之间切换（叠加配置 `/var/lib/s03-ft/agent-overlay.json`），风险只能调低到 0.25–1 倍（`fw_agent.risk_scale`），两次切换至少隔 24 小时，空仓才能换策略，只恢复关键告警自动暂停（原因消失 ≥ 30 分钟）；`/etc/s03/agent-hold` 让 agent 别动。Hermes 新增 `s03-trader` 角色与两个唤醒定时器（只安装不启用）；模板去掉 deny 的 `*gate resume*`。默认不启用，交易行为不变 |
| Fool | v2.53 定为版本 Fool（用户决定 2026-12-18），保留在旧仓库 `lepockyio-ops/Pockydetrader`（分支 `fool`）。只改文档 |
| Learner | 第二阶段起点（用户决定 2026-12-18）：完整历史搬到新仓库 `lepockyio-ops/Pockydetrader_V2`，版本名 Learner，版本号接着 v2.x；README 与 OPENCLAW 的仓库地址改为新仓库（克隆目录名仍为 `Pockydetrader`，服务器路径不变）。只改文档，交易行为不变 |
| v2.54 | Learner 权限补强。默认观察，模拟盘切换与恢复分权，风险系数不得回升。检查监控时效、暂停来源、止损和部分成交，记录唤醒与维持决策。见 README 第 10 节 |

| v2.55 | 只读本地市场快照、模拟判断和核对。新增手动 s03-observer，区分回放、前向观察、观望与缺报。无下单路径。见 docs/OBSERVATION.md |
| v2.56 | 修正 v2.54 审查发现的问题（用户决定 2026-12-18）：总开关状态文件平时没有 `killed` 字段，v2.54 误判为已触发、开着总开关时 agent 一律被拒，改为只有 `killed` 为真（或文件损坏）才算触发；运行中切换方案不再要求 `allow_resume`，重载后回到切换前的状态（恢复 v2.53 规则，其余检查照旧）；风险系数可在 [下限, 1] 内回升（恢复 v2.53 规则）。README 末尾新增第 15 节路线图（agent 代你交易四步与版本计划，数值是建议值）。交易行为不变 |
| v2.57 开发版 | 新增 s03ft plan 离线计划簿。手动导入前向观察，按计划预留实验额度，跟踪取消、部分成交、失效、到期和重启核对。仅本地记录，不生成订单，见 docs/PLAN_MANAGEMENT.md |
| v2.58 开发版 | 代理区分本地和官方模拟盘。testnet_target 默认 null，官方模拟盘须单独绑定交易所与 bot，核对实际接口、启动时暂停、交易所止损和重载结果。修正 Windows 对账数据库路径，保留只读模式。未接入计划执行。详见 README 第 10 节 |
| v2.58.1 开发版 | CI 更新 checkout 和 setup-python 至 v7，补全配置测试依赖并列出跳过原因。研究矩阵、组合导出和集中止损压力测试显式按 UTC 转换时间，保留原有时间与滑点计算口径。 |
| v2.58.2 开发版 | 只改文档（用户决定 2026-12-20）：README 末尾新增第 16 节路线图（机构周报研究库提前到 v2.59、多来源综合判断 v2.60，周报来源为 Google Drive 指定文件夹；之后是 AgentPlan 执行、订单同步、归因与机构评分、多组前向验证）；补回 v2.58 精简时删掉的第二类允许范围表和第一步启用步骤（第 15 节）。交易行为不变 |
| v2.59 开发版 | 机构周报研究库（用户决定 2026-12-20）：`s03ft reports`。专用系统用户 `s03reports` 用你个人账号的只读 OAuth 令牌（`drive.readonly`，由你本人 `reports auth` 生成）每周扫描一次 Google Drive 指定文件夹（`s03-reports-fetch.timer`，周六 01:00 UTC 是示例值，只安装不启用），新版本按 SHA-256 保存原件、PDF / Word 转文字、记收到时间；成功后 `s03-hermes-reports` 把每份报告交给没有任何工具的研究 agent `s03-reports`，输出经 `reports record` 校验（引文与页码、支撑阻力价位必须在原文出现，四类信息分开，原文没有的留空，不覆盖）后写进研究库；`reports asof` 按收到时间做时点查询并标记被取代 / 过期观点。新增可选依赖 `[reports]`（pypdf）。没有交易权限，交易行为不变。见 docs/REPORTS.md |
| v2.60 开发版 | 多来源综合判断（用户决定 2026-12-20）：`s03ft market snapshot --sources market [derivs] [research]` 生成 2.60 格式快照，可加入 freqtrade 下载的资金费率（最近 9 期，示例值）与标记价、以及按快照时刻截断的当前机构周报观点（每个来源每个标的最新一条，附原文摘录，编号绑定报告哈希）；`s03-observer` 升级到 v2.60，判断须逐条处理观点（采纳 / 否决 / 只记录 + 理由）、分开写支持与反驳字段、给出 1–5 条重新评估条件（示例值），方向判断至少要有一个行情或衍生品字段支持；`market review` 增加观点采纳统计；计划簿兼容两种格式。不带 `--sources` 仍为 2.55 格式。修正 v2.59：研究员唤醒只开 delegation 却要调度者读角色文件，现在由唤醒脚本把角色说明放进消息，观察员也改为只开 delegation。交易行为不变 |
| v2.60.1 开发版 | 只改文档（用户决定 2026-12-20）：README 第 16 节路线图按 8 篇论文的核对结果补充：v2.63 机构观点去重；v2.64 评估协议（冻结条件、留出期只开一次、未参与研究的币确认、重放复现）、同时满足才通过、重复方案拒绝、哈希链记录；新增参考论文表。交易行为不变 |
| v2.61 开发版 | AgentPlan 独立官方模拟盘和专用代理，默认关闭。单独授权后可自动提交，15 分钟收盘和最新价格双重确认，未知订单保留占用。见 [执行规范](AGENT_PLAN.md) |
| v2.62 开发版 | 独立模拟盘每轮同步订单，恢复缺失的成交和平仓回报，核对零成交撤单。新开仓前核对账户、存量止损与风险总额。旧执行库首次写入时升级，升级前备份。见 [订单同步与恢复](AGENT_PLAN.md#订单同步与恢复) |
| v2.63 开发版 | 新增 `reports score` 与 `attribution`。按观点可用时刻复核 7 日、30 日表现并去重，按前向判断与成交记录归因。只读，不给机构分配权重。见 [评估与归因](ATTRIBUTION.md) |
| v2.63.1 开发版 | 只改文档（用户要求 2026-12-20）：新增 [AgentPlan 官方模拟盘验证手册](AGENT_PLAN_TESTNET_VALIDATION.md)，供执行验证的 agent 使用。写明 agent 与用户各自的步骤、准备与离线检查、拒绝路径、正常生命周期、作废 / 到期 / 取消、部分成交与止损缺失、重启断线恢复、行情字段六组用例，以及报告模板和建议通过标准；所有额度与上限为用户设定。交易行为不变 |
| v2.64 开发版 | 多组前向验证（用户决定 2026-12-20）：`s03ft forward`。登记并冻结实验配置（配置哈希相同或实验名重复则拒绝，计入尝试次数）；每次唤醒从一份行情读数派生 A（行情 + 衍生品）、B（再加新闻事件数，从 EQN 新闻事件文件统计）、C（再加机构周报）三份快照，`s03-hermes-forward` 按随机顺序叫醒观察员并记录耗时和失败；按 15m K 线离线模拟入场、止损、分批止盈、最长持仓，扣手续费、止损滑点和实际资金费，算出每笔净 R；报告按组统计并给出配对差值，确认期和留出期按四项同时满足判定；确认期结束后才计算，留出期只能打开一次；全部记录写进只追加的哈希链，`replay` 重算比对。所有数值由登记配置填写。`s03-wake-forward.timer` 只安装不启用。交易行为不变。见 [多组前向验证](FORWARD.md) |
| v2.65 开发版 | 交易计划闭环（用户决定 2026-12-20，7 项均按推荐）：新角色 `s03-plan-trader`（无工具，只返回 JSON）审阅观察员的多空判断，决定提交或放弃；`s03-hermes-plan analyze` 先用 `freqtrade download-data` 更新公开行情，再快照 → 观察员 → 交易员 → `gate plan submit`，判断和提交须在同一根 15m 内完成；`check` 每 4 小时对活动计划 hold / cancel / tighten / exit。计划代理新增 `list`、`tighten`、`exit`，执行库新增只追加的请求表；收紧止损只能收紧、离当前价至少 `stop_min_pct`、每次唤醒每份计划最多一次，分批目标按原始计划止损换算不变；请求平仓只平这份计划自己的仓，不可撤回，由 AgentPlan 返回 `ap_agent_exit` 执行，不用 forceexit。未成交挂单仍只尝试一次。`s03ft agent report` 只读统计每笔 R、胜率、回撤、成交率、费用分项、决策与调用成本，并与默认策略同期同交易对对照（无数据不估算）。三个定时器（00:16 UTC 分析、每 4 小时检查、周一 01:00 UTC 周报，均为示例值）只安装不启用。见 [AgentPlan](AGENT_PLAN.md#定时唤醒v265) |
| v2.66 开发版 | 第二步（全权运营）开始，用户决定 2026-12-21：新增边界文件 `/etc/s03/agent-bounds.json`（root 拥有、组和其他用户不可写，示例 `deploy/agent/agent-bounds.example.json`，`enabled: false`，数值均为示例值，安装不放置）；档位 2 启用第二步且包含第一步；代理新增只读 `GET /bounds`（`s03ft gate bounds`），列出边界摘要、参数编号、当前配置和最近变更。见 [全权运营](AGENT_OPERATOR.md) |
| v2.67 开发版 | `s03ft gate tune`（`POST /tune`）：在候选池内选交易对（≤ `max_pairs`），框架用 `fw_agent.pairs` 只在这些交易对上开新仓；风险系数在边界区间内（上限 ≤ 1 = `fw_limits`），单次调幅 ≤ `max_risk_step`；`fw_trade_direction`、`fw_regime`、`fw_router`、`fw_selection` 只能从边界列出的取值里按编号选。两次变更最小间隔、7 天最多次数由边界设定；写叠加配置、重载并恢复原运行状态，起不来就退回上一份 |
| v2.68 开发版 | `s03ft gate strategy`（`POST /strategy`）：只能启用边界 `strategies` 里登记的策略，代理核对上线判定文件哈希、判定为“通过”、想法与策略名一致、已安装策略文件哈希一致（不跟随符号链接）；须空仓无挂单、已选交易对；换策略时清掉路由。仍然没有下单、平仓、改风险上限、`dry_run`、总开关的接口 |
| v2.69 开发版 | 第二步风险分配（用户决定 2026-12-21，5 项均按建议）：边界文件新增可选 `allocation`（两边份额区间）；`s03ft gate allocate --default-share X --plan-share Y`（`POST /allocate`）在默认策略和交易计划之间分份额，合计 ≤ 1，调高受 `max_risk_step` 限制、调低不限。默认策略份额即 `fw_agent.risk_scale`（变了才重载）；交易计划份额写进 `/var/lib/s03-ft/agent-allocation.json`，AgentPlan 只读并乘到自己的单笔与总在险风险上，与 `policy.json` 同时生效（只会更严），文件无效则拒绝入场。分配过以后 tune 的风险系数加计划份额也不能超过 1。见 [全权运营](AGENT_OPERATOR.md#风险分配v269) |
| v2.70 开发版 | 自动回退与运营者：边界文件新增 `rollback`（回看天数、回撤阈值、最长间隔，没有它第二步变更一律拒绝）；`s03ft gate guard`（`POST /guard`，`s03-agent-guard.timer` 每 15 分钟，示例值）按两个账户分别算回撤，任一边超阈值或总开关触发、监控过期、新的止损缺失告警、叠加配置哈希不符、权益读不到或过期时回退：写锁定标记（第二步全部拒绝、第一步照常），叠加配置换成 `/etc/s03/agent-baseline.json`（没有就清空），计划份额按基准（没写就不变），重载并恢复原状态，不平仓。回退检查超时未运行时也拒绝第二步变更。新角色 `s03-operator`（无工具，只返回 JSON）由 `s03-hermes-operator` 每周（`s03-wake-operator.timer`）和关键告警时唤醒，脚本校验后调用 `gate maintain / tune / strategy / allocate`；Hermes 模板的 `approvals.deny` 加上这三个命令。两个定时器只安装不启用。见 [全权运营](AGENT_OPERATOR.md#自动回退v270) |
| v2.71 开发版 | 第二步评估与验收（用户决定 2026-12-21，3 项均按建议）：`s03ft agent operator-report --since --until --min-trades N`（N 没有默认值，由你给出）只读监控日志和交易库，每次生效的运营变更前后各取同样长的时间（不越过相邻变更、回退和报告区间）比较已平仓交易的每笔 R、胜率、最大回撤，任一边少于 N 笔写“样本不足”；allocate 另看交易计划账户。列出唤醒编号、理由、依据、置信度、变更内容、生效配置哈希（代理的 `agent_operate_applied` 现在记录生效配置和哈希），统计代理拒绝和自动回退的原因。不自动回测：每次变更给出用基准配置回测变更后时段的命令，由验收 agent 运行对照。新增 [第二步验收手册](AGENT_OPERATOR_VALIDATION.md) |
| v2.72 开发版 | 机构周报导入（用户决定 2026-12-21）：Google 文档改为用 Drive 导出纯文字（`text/plain`，UTF-8），不再转 PDF，避免表格和排版造成的文字错位。文字版没有页码，研究员的 `pages` 填空数组，引文和价位仍须在原文里逐字找到；原件存为 `<SHA-256>.txt`。已入库的旧 PDF 版本不变，文档下次修改后按新版本以文字导入。PDF、Word 不变 |
| v2.73 开发版 | 因子研究范围（用户决定 2026-12-21，按推荐）：`lab factors` 默认不再固定 5 个币，改为加密池 `crypto-top`：数据目录里的 USDT 永续，排除稳定币和配置里的美股永续，每月初按此前 30 天成交额取前 30 个（只用当时已有的数据），上市满 90 天才进池；截面每天的标的数可以不同，少于 10 个的日期跳过。美股另用 `--universe ndx100`（纳斯达克 100 正股，`--source csv`），成分股按日期存快照（`lab universe fetch|import|show`），早于第一份快照的日期有幸存者偏差并写进报告，截面至少 50 只。两者分开出报告。`--coins` 仍可指定标的。数值都是示例值。新增 `fwresearch/universe.py`。用户决定 Learner 不使用 hyper-trader，`fwresearch/` 暂不同步 |
| v2.74 开发版 | 因子真值表（用户决定 2026-12-21，按推荐）：新增已知因子库 `fwresearch/factors/known.py`，按原公式重写 Qlib Alpha158 全部 158 个、Alpha101 中不需要行业 / 市值的 82 个、Hyper-Alpha-Arena 86 个中只用 OHLCV（和资金费率）的 82 个；技术指标 `fwresearch/factors/ta.py` 与 pandas_ta 对照测试。`lab factors` 默认做换皮检测：每个候选与已知因子的最大相关（`dup_of` / `dup_corr` / `dup_flag`，|相关| ≥ 0.7 为示例值，只作提示），`--library` 可把已知因子加入候选，`--no-dup-check` 关闭。只复用公式，来源见 `fwresearch/NOTICE.md` |
| v2.75 开发版 | 预验证关卡（用户决定 2026-12-21，3 项均按推荐）：新命令 `s03ft research prevalidate --idea <id>`，只用开发段（必须先登记样本外起点），跑 MCPT（Masters 的 K 线打乱，重跑组合回测，默认 100 次，可中断续跑）、参数平原（`regime_params` 数值参数上下各 ±20%，经新的环境变量 `S03_STRATEGY_PARAMS` 只在回测里生效，每组参数记入想法登记簿）和滚动前推（每段用此前累计最好的参数）。阈值文件 `user_data/fw_prevalidate.json` 由用户设定（样例 `fw_prevalidate.example.json`，全为示例值）；没有文件时只出报告不拦截。`research verdict` 报告显示最近一次预验证，不改变判定逻辑。`s03-research` 角色加入参考 ml4t 的 10 项检查清单。新增 `fwresearch/prevalidate.py`、`research/prevalidate.py` |
| v2.76 开发版 | 美股数据层（用户决定 2026-12-21，按推荐第二版：你的美股全部在加密货币交易所以永续交易）：新命令 `s03ft lab usdata perps|perp-data|stocks|fred|cboe|review|show`，只有手动命令、不加定时器，数据写到 `research/data/us/`（带 manifest）。主数据是交易所美股永续：登记表（上线日期，识别规则与实盘 `fw_assets` 相同）、K 线 + 标记价 + 指数价 + 资金费（增量下载）；正股日线（Yahoo）作长样本；FRED（BLS、纽约联储、国债利率，带发布延迟 `available_from`，示例值）与 CBOE VIX。`lab factors` 新增 `--universe us-perps`（永续数据，上线满 7 天进池，至少 20 只，示例值）和 `us-perps-long`（正股长历史，报告写明选择偏差）；`usdata review` 统计各时段成交占比、相对指数价溢价、资金费和休市跳空（只有描述统计，没有阈值）。加密池自动排除登记表里的美股永续。OKX 已实测；Binance、Bitget、Hyperliquid、Yahoo、FRED、CBOE 在开发环境访问不到，未实测。SEC 财报数据往后放。新增 `fwresearch/usdata.py` |
| v2.77–v2.78 开发版 | 第三阶段准备（用户决定 2026-12-22，2.78 完成后暂停）：**不下单、没有下单接口**。v2.77：档位文件 `/etc/s03/agent-live/agent-level`（内容 3）与边界文件 `bounds.json`（root 拥有、组和其他用户不可写，字段全部必填、没有默认值），`s03ft live bounds` 只读查询，决策记录格式（开仓 / 收紧 / 减仓 / 平仓 / 维持 / 不交易，必须带理由、证据、置信度）与按边界逐条核对。v2.78：`s03ft live scan`（定时 + 突破、波动骤升、资金费、美股开收盘、财报、新闻事件，同一事件有冷却）、`live record`（核对后记成纸面成交）、`live update`（已收盘 1 小时 K 线结算限价、止损，按最不利处理）、`live positions`、`live report`（描述统计，不是上线判定）；唤醒脚本 `s03-hermes-live`、无工具角色 `s03-live-trader`、定时器 `s03-wake-live.timer`（只装不启用）。示例边界文件里的数值都是示例值。见 `docs/AGENT_LIVE.md`。新增 `s03ft/live.py` |
| v2.78（协作文档） | 多 agent 协作（用户决定 2026-12-22）：Codex 和另一个平台的 Claude 加入开发。新文档 `docs/HANDOFF.md`（第三阶段拆成三个模块：A 下单执行 v2.79–v2.80、B 风控与回退 v2.81、C 评估与验收 v2.82–v2.83；共享契约、分支前缀、共享文件改法、GitHub Issue 任务板、合并只由用户操作）、`CLAUDE.md`（指向 AGENTS.md 和 HANDOFF.md）；AGENTS.md 加一行入口。不改代码 |
| v2.79 开发版 | 第三阶段模块 A·临场单执行（用户决定 2026-12-22，7 个问题按推荐）：只用于独立官方模拟盘实例 `s03-freqtrade-live`（策略 `AgentLive`，1 分钟 K 线，API 127.0.0.1:8082），没有真钱路径。边界 `mode` 新增 `testnet`；`s03-hermes-live` 在该模式下把已接受的开仓决定的编号交给临场代理（`monitor/live_gate.py`，127.0.0.1:8776，只开 `POST /live`，独立令牌），代理按编号从影子账本读出决定写进执行库 `s03ft/live_order.py`；AgentLive 下单前复查授权、最新价（30 秒内，示例值）与账户风险后占用一次。限价单按交易员限价、挂到 `limit_valid_min`；IOC 按影子参考价加滑点上限、第一次超时检查即撤（近似）。仓位由框架算，新增钩子 `entry_risk_scale`（交易员 `risk_scale` × 分配文件 `live` 份额）。新命令 `s03ft live-order submit|list|show|cancel`、预检 `s03ft.live_preflight`、模板 `deploy/agent-live/*.service.example`（不自动安装）。见 `docs/AGENT_LIVE_ORDERS.md` |
| v2.80 开发版 | 第三阶段模块 A·临场单持仓管理：交易员对影子持仓的 `tighten` / `reduce` / `exit` 经影子核对后，由 `s03-hermes-live` 把编号交给临场代理（新操作 `manage`，`s03ft live-order manage`），代理找到同一份开仓决定的临场单记成请求（执行库升级到版本 2，新增 `manage_request` / `manage_outcome`，只追加；v2.79 的库首次写入时自动升级）。AgentLive 执行：收紧走框架 `tighten_stop`（只能更紧、离价至少 `stop_min_pct`），减仓按剩余比例下一笔离场单（每请求一次），平仓走框架离场；只管本策略自己开、已成交且有交易所止损的单，减仓与平仓撤权后也执行。开仓占用前调用模块 B 的 `s03ft.live_risk.allow_entry`（未合并时放行）。testnet 模式下交易员输入增加 `live_orders`。见 `docs/AGENT_LIVE_ORDERS.md#持仓管理v280` |
| v2.81 开发版（熔断与冷却） | 第三阶段模块 B 的第一部分（用户决定 2026-12-22，按推荐）：**没有下单接口，默认关闭**。新增 `s03ft/live_risk.py`：`allow_entry` 供模块 A 开仓前调用，核对当日亏损熔断（AgentLive 账户权益，UTC 日，含浮亏，到下一个 UTC 日解除）、连续亏损冷却、单合约亏损冷却；`allow_manage` 不拦减少风险的动作。设定放独立的 `/etc/s03/agent-live/risk.json`（字段必填、没有默认值，示例文件全为示例值），缺失、未启用或账户数据过期都拒绝开仓。熔断状态放 `/var/lib/s03-live-risk`（s03trader 所有，agent 只读）。只读查询 `s03ft live-risk status|check`。影子模式不受影响。三方份额与自动回退等第二阶段验收后再接。v2.79–v2.80 由模块 A 开发，尚未合并。见 `docs/AGENT_LIVE_RISK.md` |
| v2.81.1（熔断接线修正） | 模块 B 与模块 A 合并后接不上：AgentLive 的服务模板没有设交易库和总开关路径，也不能写熔断状态目录，会一直拒绝开仓。改为默认读 `/var/lib/s03-ft-live` 下的文件，并新增附加配置模板 `s03-freqtrade-live.service.d/risk.conf.example`（由你手动安装）。`risk.example.json` 的示例值改为推荐起点（当日亏损 2.0% → 1.0%，连续亏损 3 笔 → 4 笔），仍默认关闭、未经数据验证，依据写在 `docs/AGENT_LIVE_RISK.md` |
| v2.81.2（美股休市与财报） | 用户决定 2026-12-22（按推荐）：原来只有影子记录按 `bounds.json` 查美股休市和财报，下单前不再复查，模拟盘配置又允许休市开仓、财报文件缺失时放行。现在 `allow_entry` 对美股合约在下单前再查一次 `us_closed_entry` 和 `earnings_block_h`；财报文件未配置、损坏或超过 3 天就拒绝美股开仓，加密货币不受影响。不加新字段。见 `docs/AGENT_LIVE_RISK.md` |
| v2.81.3（影子模式财报口径） | 用户决定 2026-12-22（按推荐，改共享文件 `s03ft/live.py`）：影子记录遇到财报文件未配置、不存在、损坏或超过 3 天时，原来当作“没有财报”放行，现在拒绝美股开仓，与 v2.81.2 的下单前检查一致；`earnings_block_h = 0` 时不要求文件，加密货币不受影响。`live.env` 模板默认填 `/var/lib/s03-events/equity_events.json`，已有的 `/etc/s03/live.env` 不会被覆盖，要自己填。`s03-equity-events.service` 的 `UMask` 由 `0027` 改为 `0022`（用户决定 2026-12-24），影子模式的 agent 账号才读得到财报文件（Nasdaq 公开日历，不含密钥）。合并前后美股开仓的拒绝口径不同 |
| v2.82（评估部分） | 新增 [临场评估](AGENT_LIVE_EVAL.md) 和 `s03ft live-eval`。只读离线快照，独立登记库冻结窗口、指标、策略哈希和用户阈值，截止后一次结算。支持影子与同期交易库描述统计。无交易权限。 |
| v2.82（逐笔归因） | [临场评估协议](AGENT_LIVE_EVAL.md) 第 2 版。事前登记独立执行库快照 `execution` 后，`live-eval compare` 按决策编号、交易编号和标签核对配对净 R、入场价差、成交证据延时及管理结果。旧登记仍按原评估器结算。只读，不改交易配置。 |
| v2.83（模块 C 模拟盘验收） | 新增 `s03ft live-eval validate` 和 `validation-report`。按交易所核验代码、离线测试、实机功能、持续运行四层材料，校验 v2.82 登记链与四份快照，区分跟随信号和实际成交。Bitget 保留未接入、未验收状态。工具只读，无交易权限。见[验收手册](AGENT_LIVE_VALIDATION.md) |
| v2.85 开发版 | 第三阶段模块 A 改进（用户决定 2026-12-22，4 项都做）：`s03ft live-order sync` 在影子持仓结束（纸面止损、平仓、到期、撤销）后让临场单跟着处理（已成交 → 跟随记录 `shadow_follow`，AgentLive 以 `al_shadow_exit` 平仓，不混进 `manage_request`；等待 → 撤销；已占用 → 撤单中），只减少风险，撤权后也执行，`s03-hermes-live` 每次唤醒转交完后调用；`live-order status` 只读汇总开仓拦截原因、风控、活动单、未执行请求、异常和执行库与交易库的不一致；监控新增 `live_book` 配置和 `live_book_stuck` 告警（宽限 120 秒，示例值，模板加入 `[auto_pause]`）；`live-order export` 离线逐笔导出决定 ↔ 影子 ↔ 交易，含相对影子的滑点和临场 R |
| v2.82–v2.83（模块 C 加固） | [评估协议](AGENT_LIVE_EVAL.md)把评估器哈希改为只覆盖计算代码，以后增加验收命令不影响已登记的窗口；用 `live-eval verify` 检查能否结算，v2.90 以前登记的窗口仍须用原版本结算。[模拟盘验收](AGENT_LIVE_VALIDATION.md)新增 `live-eval collect`，离线核对订单状态、导出、风控、CI 和结算快照。仍需逐家实测与人工验收 |
| v2.86 开发版 | 第三阶段模块 A 加固（用户决定 2026-12-22，按推荐）：`live-order list` 和交易员输入的 `live_orders` 每份单据加 `manageable`、`issues`；`live-order status` 默认输出中文摘要（`--json` 为完整内容）；补齐重启（已占用、零成交撤单、交易所显示有成交、无证据、已平仓）和限价单部分成交的测试，现有逻辑全部通过；不改为交易所原生 IOC |
| v2.87 开发版 | 第三阶段模块 A·影子模式上线体检（用户决定 2026-12-22，按推荐）：新增 `s03ft live-doctor --agent-user <账号>`，只读检查档位与边界文件（含属主和权限）、`/etc/s03/live.env`（行情目录、1h 周期）、合约池 1 小时 K 线是否新鲜、财报与新闻文件（按边界是否用到决定是否必需；是否过期；agent 账号能否读，按属主、属组、权限位判断，有 ACL 给警告）、影子账本目录可写、唤醒脚本、交易员角色、定时器单元；定时器没启用只给警告。不改文件、不启用定时器、不联网、不切换账号；有一项不通过退出码为 1 |
| v2.88 开发版 | 第三阶段模块 A·下单安全（用户决定 2026-12-24，按推荐）：风控模块导入失败时 AgentLive 和临场代理拒绝开新仓（之前放行），已有持仓照常管理；`live-order submit` 再核对方向、最低信心、最长持有天数，边界文件在决定之后改过则整份决定作废；新增账户身份绑定（`/etc/s03/agent-live/account.key`、`account.json`，HMAC 指纹，`s03ft live-account fingerprint` / `check`），只支持 OKX，其他交易所不开新仓；补暂停前、挂单中、暂停后成交三个时点的测试。不影响 AgentPlan 和影子模式。**升级后没有这两个文件，AgentLive 不开新仓** |
| v2.89 开发版 | 统计检验修复（用户决定 2026-12-24）：移植 Vibe-Trading 上游 `d5a0c475`、`26e9cb94`。`bootstrap_sharpe_ci` 在结果全部相同时 Sharpe 记为 0（之前约 50 亿）；`monte_carlo_permutation` 在不足 3 笔、权益曾不为正、每笔结果相同时只返回原因，不给 p 值；研究报告写明没有计算的原因。两项都只报告、不参与判定，上线判定不变 |
| v2.90 开发版 | 影子成交口径（用户决定 2026-12-24，借鉴 Vibe-Trading 的保守成交规则）：止损成交再按边界的 `max_slippage_bp` 变差；按已下载费率计入资金费，没覆盖整段持仓时留空、标记并在之后补上；限价要被价格穿过才成交。账本新增 `settlements` 表（逐次平仓的费用明细），`positions` 的列不变，旧账本自动补表；`live report` 把旧口径平仓单独列出。评估登记增加 `settlement_sha256`，影子平仓缺资金费或按旧口径结算时列为证据不足。**升级后旧窗口不能结算，先在原版本结算完再升级** |
| v2.91 开发版 | 恢复 Vibe-Trading 的 MCP 研究工具（用户决定 2026-12-24，推翻 v2.41 的删除）：从 v2.40 取回 `mcp-guard`、`vt-check`、`s03-vt-mcp` 和 `install.sh --with-vibe-trading`，固定 0.1.21，名单按现在的 76 个工具重新核对，放行 24 个。新增：代理拒绝 resources / prompts 等其他请求；用 `VIBE_TRADING_DENY_TOOL_PREFIXES` 管住多智能体讨论内部的调用；Hermes 配置片段 `config.vibe-trading.yaml` 和 `S03_VT_MCP`（只有 s03-research 的唤醒会带上）。默认不启用；因子库桥接没有恢复。README 路线图新增“Vibe-Trading 接入路线” |
| v2.92 开发版 | 研究判定两项提示与验收用例（用户决定 2026-12-24，参考 claude-trading-skills 与 nautilus_trader，代码自写）：`s03ft research verdict` 的报告新增同等持仓对照（`fwresearch/exposure.py`，按周配对，整段与样本外段各一次）和样本外段是否被别的想法看过（`IdeaBook.holdout_reuse`），`lab idea holdout` 登记时也会提示。两项都只报告，不改变判定。新增 `docs/AGENT_LIVE_ORDER_CASES.md`：19 条临场单模拟盘补充用例，并写明入场答复丢失时仓位没有止损的已知缺口。交易代码没有改 |
| v2.93 开发版 | 临场单入场答复丢失的自动处理（用户决定 2026-12-24，4 点都同意）：新增 `s03ft/live_recover.py`，AgentLive 发现已占用但本地没有交易时向 OKX 查单，没成交撤单、已成交用只减仓市价单平掉、连续 5 分钟（示例值）查不到才释放，对不上不动任何单。自动平仓后当天（UTC）不再开新仓。执行库新增只追加的 `lost_entry` 表，`live-order status` / `export` 显示结果，监控新增 `live_entry_recovered` 告警。只在 AgentLive 生效，AgentPlan 没有改 |
| v2.94 开发版 | 入场信号检验（用户决定 2026-12-24，思路参考 jesse，代码自写）：新增 `s03ft research entry-signal --idea <id>`（`research/entry_signal.py`、`fwresearch/entry_signal.py`），用 freqtrade 算出策略的原始入场信号，看 1、3、7、14 天（示例值）后的收益是否好过同币、同方向的随机入场，按多个持有时间校正。先把行情截到样本外起点之前，策略读不到样本外数据。只出报告，不影响预验证和上线判定。原定和“同月份”比，测试发现会误判突破类和抄底类信号，改为和整段样本内数据比 |
| v2.95 开发版 | 交易计划入场答复丢失的自动处理（用户决定 2026-12-24，规则沿用 v2.93）：`s03ft/live_recover.py` 改为临场单和交易计划共用，AgentPlan 发现已占用但本地没有交易时向 OKX 查单，没成交撤单、已成交用只减仓市价单平掉、连续 5 分钟（示例值）查不到才释放，对不上不动任何单。自动平仓后当天（UTC）不再提交和开新仓。计划执行库新增只追加的 `lost_entry` 表（旧库自动补表），`gate plan list` 多返回 `lost_entries`、`entry_blocked`，监控新增 `plan_book` 配置 |
| v2.96 开发版 | 三方分风险份额（用户决定 2026-12-24，按推荐）：边界 `allocation` 可加 `live` 区间，`s03ft gate allocate` 可带 `--live-share`，三方合计 ≤ 1，调高限幅、调低不限。分配文件里已有的 `live` 不会被两方分配或自动回退丢掉（丢了 AgentLive 会变回 1）；基准配置的 `allocation` 可写 `live`；`agent operator-report` 分过临场单份额时一并比较临场单账户。不写 `live` 时行为不变 |
| v2.97 开发版 | 临场单自动回退与锁定（用户决定 2026-12-24，按推荐）：新增 `s03ft/live_guard.py` 和 `s03ft live-order guard`（`s03-live-guard.timer` 每 5 分钟，示例值，默认不启用）。`/etc/s03/agent-live/guard.json` 由你写，没有它行为不变。回撤超限或缺止损立即锁定，对账异常连续两次检查都在才锁定；锁定后不开新仓、撤未成交的入场单，已有持仓照常管理。只由你删除 `/var/lib/s03-live-risk/guard-lock.json` 解锁。监控新增 `live_locked` 告警 |
| v2.98 开发版 | 临场单逐单确认（用户决定 2026-12-24，按推荐；只用于官方模拟盘，没有真钱路径）：新增 `s03ft/live_confirm.py` 和 `s03ft live-confirm list / yes / no`（yes、no 只能用 root 运行）。`/etc/s03/agent-live/confirm.json` 由你写，没有它行为不变。启用后发信号、定价、占用三步都要有绑定这份单内容的确认，确认不绕过任何检查；减少风险的操作不需要确认。监控新增 `live_confirm_needed` 告警 |
| v2.99 开发版 | 交易理由跟踪（用户决定 2026-12-24，按推荐；只出报告，不下单、不平仓、不改止损）：新增 `s03ft/thesis.py`、`s03ft thesis due / record / report`、`s03-hermes-thesis` 和没有工具的 `s03-thesis-reviewer`（`s03-wake-thesis.timer` 每天两次，示例值，默认不启用）。入场理由第一次看到时存下、不能改；代码算的事实和模型判断分开写；有需要看的才发消息。计划代理新增只读的 `theses`。说明见 `docs/AGENT_THESIS.md` |
| v2.100 开发版 | 已知因子库新增两个来源（用户决定 2026-12-24，按推荐）：`fwresearch/factors/gtja191.py`（国泰君安 191 中的 185 个）和 `fwresearch/factors/academic.py`（7 个学术因子），公式重写、代码自写。缺 A 股指数、市值或财务数据的不收录，也不用价格代理。`--library all` 与换皮检测默认包含它们，候选从 377 个增加到 569 个，结果不能直接和旧版的 `all` 比较显著个数。只影响研究工具，不改变策略和下单 |
| v2.101 开发版 | 全量审核后的修复之一（用户决定 2026-12-25），只改监控、告警和自动回退：①监控每轮读 freqtrade API 期间到达的行情不再让心跳误判为过期（以前会间歇性拒绝开仓和收紧，第二步开启时会误触发回退）；②告警转发写日志时参数重名会抛错，OpenClaw 转发线程在第一次成功后停止、Hermes 文件队列一轮只写出第一条，现在每条都转发；Hermes 队列在 agent 处理期间新来的告警也会处理，另加 `s03-hermes-alerts.timer`（每 5 分钟，示例值）兜底，重跑 `install.sh` 时随原有的 path 单元启用；③告警日志的时间统一写成 UTC 文字，自动回退检查能看到止损缺失告警，日志里有坏行时按“无法确认”处理、不再报错退出；④自动暂停调用失败后每轮重试（以前失败也开始冷却，最长 1 小时内不再暂停），并且每轮都记下暂停前是否在运行；⑤回撤最高点不再因为样本条数上限丢失（以前默认账户约 52 天、临场单约 69 天）；⑥临场代理的管理请求不再误报“未确认”，也不再偶发“时钟回退”。没有改策略、下单和风险设定 |
| v2.102 开发版 | 全量审核后的修复之二（用户决定 2026-12-25），改执行与权限：①分批止盈的 1R 改为按入场时的止损计算，收紧止损后目标价不变（以前会提前止盈，止损收到入场价以上时不再分批止盈；成交价更优、止损被放宽到下限时目标价也会偏）；②监控过期、设了 `agent-hold` 或 AgentLive 自动暂停时，代理仍接受撤单、减仓、平仓（只减少风险），开仓和收紧照旧拒绝；档位、授权和总开关触发时的拒绝不变；③总开关状态文件存在但读不懂时，以前当作没触发过，现在不开新仓、撤掉入场挂单、不覆盖文件、每小时提醒一次（示例值），持仓照常管理、不平仓；写文件时落盘，断电不会留下空文件；④三方分过风险份额之后，方案切换（`gate preset`）也检查合计不超过 1；⑤`s03ft lab` 按解析后的参数判断是否以人的身份批准想法，`--by=human` 和参数缩写不再能绕过，两份 agent 命令限制同步补上；⑥收紧已生效但结果没写成功时，下一轮记为 `applied`；取不到日线时 β 和市场广度不再缓存一整天。没有改 `s03ft/live.py` |
| v2.103 开发版 | 全量审核后的修复之三（用户决定 2026-12-25）：①EQN 新闻轮询遇到写盘失败或没想到的错误时不再永久停下，没处理完的那一批下一轮重新取，WebSocket 和轮询同时写事件文件时加锁；②`testnet reconcile` 把张数乘合约面值再和数据库比，OKX 的止损单按 `ordType=conditional` 查，Binance 不指定交易对也能查挂单（以前会误报数量不一致、没有止损或直接报错）；③影子账本的限价挂单跳空时也按限价成交，以前按开盘价，跳空到止损附近或越过止损时会算出 −34R 甚至负无穷；**这一条改了 `s03ft/live.py`，正在跑的影子窗口要先用旧版结算再升级**；④没有上线时间的美股永续用首个有效 K 线算上线满几天（以前从不进池）；⑤`usdata` 分页遇到一段空档会继续往后取；⑥机构周报的点位按完整的数核对，不再是子串；⑦MCPT 失败的那次打乱回测在续跑时会重跑；⑧OpenClaw 版研究 agent 的白名单补上手册里已有的 `prevalidate`、`entry-signal`、`portfolio-verify`，另删几处没用到的变量 |
| v2.104 开发版 | 0x9e8b 首仓跟随（用户决定 2026-12-31）：新策略 `Follow0x9e8b` 和信号模块 `fw_follow.py`，只读 Hyperliquid 公开成交，只能用本地模拟盘运行。附加配置 `user_data/follow-0x9e8b.json`（独立数据库和 bot_name，交易对随他的持仓变化，商品等默认排除的品种只在这里放开），止损 20%，风险额度由用户填写。服务模板 `deploy/follow/` 不自动安装。不改框架文件、现有配置和 `s03ft/live.py`。见 [0x9e8b 首仓跟随](FOLLOW_0X9E8B.md) |
| v2.105 开发版 | 0x9e8b 首仓跟随的回测（用户要求 2026-12-31）：新命令 `s03ft follow data / backtest`（`s03ft/follow.py`）下载他的公开历史成交和行情，按原规则重算核对（84 笔、+0.20%），再用同一个策略跑 freqtrade 回测并逐笔对照。`Follow0x9e8b` 新增回测模式：重放 `user_data/follow_0x9e8b/fills.jsonl.gz`，信号只用触发时刻及以前的成交，不联网；模拟盘的规则、参数和行为不变。12-24 以后的成交不读，留给模拟盘判断。`sim.snapshot` 新增可选的逐对停顿，`sim data` 行为不变。不改框架文件、现有配置和 `s03ft/live.py`。见 [回测](FOLLOW_0X9E8B.md#回测v2105) |
| v2.106 开发版 | AI 因子交易员（用户决定 2027-01-01，5 点按推荐）：新命令 `s03ft ai check / run / register / report`（`s03ft/ai.py`、`s03ft/ai_eval.py`），每天日线收盘后取 OKX 公开行情，对成交额前 30 的加密永续算因子表，经没有工具的新角色 `s03-factor-trader` 问 LLM 3 次，2 票以上才执行。新策略 `AgentFactor` 按决定开平仓，单笔 0.5%、总在险 3%、最多 5 笔、最长 30 天（用户设定，附加配置 `user_data/ai-factor.json`，独立数据库和 bot_name）；止损 5% 到 20%（示例值）只在这个策略里放宽。登记后冻结规则、代码和模型名，满 12 周只判断一次。服务模板 `deploy/ai-factor/` 不自动安装。`s03-hermes-wake` 只新增一个角色；不改框架文件、现有配置和 `s03ft/live.py`。见 [AI 因子交易员](AI_FACTOR.md) |
| v2.107 开发版 | 六个模块默认开启（用户决定 2027-01-02）：新脚本 `s03-modules on / off / status`（`deploy/bin/s03-modules`，只由用户以 root 运行），`install.sh` 最后运行它，可加 `--without 模块` 或 `--no-modules`。缺的授权文件和边界文件按已定数值生成，已有的一律不覆盖；缺密钥或数值的模块跳过并说明；关掉的记在 `/etc/s03/modules.json`，重装不再打开。交易计划没有独立实例时建好全部文件，只留 OKX Demo 密钥和解除暂停；临场交易员只开影子模式，体检通过才启用；0x9e8b 单笔 0.2%、总风险 2%（用户设定）；运营者由 `s03-operator-on.timer` 在 2027-03-01 00:00 UTC 开启，日期可改，之前不写边界文件、不改档位。也可以从新克隆的目录单独运行，不更新主程序。各岗位用什么模型由 agent 自己决定：`s03ft ai register` 去掉 `--model`，前向实验登记的 `model` 改为可省，`s03-hermes-wake` 从 Hermes 的会话记录里查出实际用的模型并记录，中途换模型继续计时。没有真钱路径，不改框架文件、交易配置和 `s03ft/live.py`。见 [六个模块](MODULES.md) |
| v2.108 开发版 | 修复行情下载（用真实 freqtrade 2026.11 和 OKX 公开行情复现并验证）：`s03-hermes-plan`、`s03-hermes-live` 下载时加 `--userdir <行情目录>/ft-userdir`（定时器从 `/` 启动，以前找不到 `user_data` 就报错退出）；`s03-hermes-plan check` 和 `s03-hermes-forward` 先更新行情再取快照；下载失败原因写进 `download` 事件；`market` 快照和前向结算在设置的周期没有文件时用实际有的资金费率文件，标记价退到 `1h`，费率过期按实际结算间隔判断。`install.sh` 重装后把 `plan.env`、`live.env`、`forward.env`、`thesis.env` 恢复成 `0644`、`reports.env` 恢复成 `0640`（以前变成 `0600`，临场交易员的体检不通过）。`plan.env`、`live.env` 模板的两个周期改为 `1h`，`forward.env` 的行情目录改为 agent 能写的 `/var/lib/s03-live/forward/futures`。理由核对员默认开启、自检每 3 天一次并把结果发给用户（用户决定 2027-01-02）：`s03-modules` 新增 `thesis`、`selfcheck`；理由核对的时间从 00:20、12:20 改为 04:10、16:10 UTC |
| v2.109 开发版 | 机构周报原文直接入库（用户决定 2027-01-02）：删除研究 agent `s03-reports`、`s03-hermes-reports`、`s03-reports-extract.service` 和 `s03ft reports pending / input / record / asof / score`，不再读写 `research.sqlite`（旧文件保留）。快照的 `research` 改为程序截取：最近 14 天、最新 2 份提到该标的的报告，各取开头和提到它的段落，合计不超过 12,000 字（示例值）。`report_views` 新增 `quote`，采纳和否决必须逐字出自摘录；观察员提示词为 `s03-observer-v2.109`，用旧版本登记的前向实验要在新周期重新登记。旧快照仍可归因。2027-03-01 之前 `s03-modules` 不打开周报扫描。新增策略研究员 `s03ft track`（模块 `track`）：每周日东京 12:00 先记录四个主力因子的值，一周后按 OKX 实际涨跌结算，每满 52 周才下一次结论，只出报告；公式有改动就停止；新想法用 `track add` 加入，最多 6 个。新角色 `s03-research-weekly` 没有工具，只写说明，数字由程序核对。README 整体架构图和岗位表重画。下单、风控和默认配置不变。见 docs/REPORTS.md、docs/TRACK.md |

## 来源

- freqtrade 2026.11 文档：[Strategy callbacks](https://www.freqtrade.io/en/stable/strategy-callbacks/)、[Backtesting](https://www.freqtrade.io/en/stable/backtesting/)、[Configuration](https://www.freqtrade.io/en/stable/configuration/)
- 外部审查报告（2026-10-30，审计提交 `eb44d2b`），修正记录见 git 提交 v2.6
