# Pockydetrader 框架说明（Binance USDⓈ-M 永续 · freqtrade · 策略留空）

## 框架与策略的分工

| 由框架完成（`user_data/strategies/framework_base.py` 与运维工具；策略只要不覆盖框架回调就不能绕过） | 由你的策略完成（继承 `FrameworkStrategy`） |
| --- | --- |
| 入场计划随订单保存（`enter_tag`）：定仓、杠杆、入场检查、成交后止损只读这一份计划 | `timeframe`（周期只由策略决定，配置里不要写）、`startup_candle_count` |
| 止损护栏：按下单价检查距离在 `stop_min_pct`–`stop_max_pct`；成交后再按成交价检查，不合格立即离场 | |
| 仓位：单笔风险（含成本与资金费预留）、名义价值 ≤ 1 倍权益 | `populate_indicators()`：指标 |
| 杠杆：强平距离 ≥ 3 倍止损距离，且不超过上限与交易所上限 | `populate_entry_trend()`：`enter_long` 或 `enter_short`、`fw_stop`（绝对止损价）、可选 `fw_entry_cap`、`fw_entry_price`（v2.19，挂单价）、`fw_entry_mode`（v2.20，这一笔的下单方式） |
| 交易方向：按配置 `fw_trade_direction` / `fw_pair_directions` 清掉不允许方向的信号，下单前再查一次 | |
| 行情状态（v2.35，`fw_regime.py`）：每根 K 线带 `regime` 列（1 上涨 / -1 下跌 / 0 震荡 / NaN 未知，加密货币看 BTC 日线）；`fw_regime.gate` 打开时按状态清掉不允许方向的信号（默认关闭） | 可选：在 `populate_entry_trend()` 里读 `regime`（`populate_indicators()` 里还没有这一列） |
| 策略槽位与按行情改参数（v2.36）：`fw_regime.slots` 只放行当前状态槽位的策略；`fw_regime.params` 按状态覆盖参数，入场计划记开仓时的状态 `g=`，`risk_scale` 乘进单笔风险 | 可选：声明 `regime_slot`、`regime_params`；入场参数用 `regime_param(df, 名)` / `regime_param_values(名)`，离场参数用 `trade_param(trade, 名)`；自己的配置校验写在 `validate_settings()`（不要覆盖 `bot_start`） |
| 策略路由（v2.40，`FwRouter.py` + `fw_router.py`，只在 `--strategy FwRouter` 时生效）：按 `fw_regime.slots` 每根 K 线选一个子策略的信号，入场计划记 `k=`，离场和分批止盈交回开仓的子策略，风险与名额统一计算；风险参数用主策略（第一个挂了策略的槽位）的 | 可选：声明 `regime_slot`（必须与挂的槽位同名）；周期与路由相同；子策略照常写 `populate_entry_trend` / `strategy_exit` / `take_profit_legs`，不需要知道自己被路由 |
| 选股 / 选币（v2.39，`fw_selection.py`，默认关闭）：信号之后统一按流动性、单币趋势、强势日、延伸、止损上限、广度过滤，并写 `fw_priority`；单币趋势分桶 `regime_asset` 列（1 领先 / 0 中性 / -1 落后，`fw_regime.asset`），入场计划记 `a=` | 可选：覆盖 `selection_settings()` 改本策略的默认开关（MartinLukML05 默认打开）；不要自己调用 `_apply_selection` |
| 入场前检查：新闻守卫（含宏观发布窗口，v2.25）、总在险风险、相关性；检查本身出错一律拒绝 | 可选 `take_profit_legs()`：分批止盈（R 倍数、比例、标签） |
| 交易所端止损（按绝对价格）、最长持有天数、Protections（连亏暂停、日/周故障保护、冷却） | 可选 `strategy_exit()`、`populate_exit_trend()`：离场 |
| 监控告警、复盘指标、研究矩阵、`s03ft` 命令、agent 运维（默认 Hermes，可选 OpenClaw）、一键部署 | 可选 `framework_params`：覆盖框架默认值 |

## 接入策略

1. 按 `docs/STRATEGY_TEMPLATE.md` 写好规格。
2. 另建策略文件（可以从空白模板 `user_data/strategies/MyStrategy.py` 复制，删掉 `is_template = True`），并把 `user_data/config.json`（部署后为 `/etc/s03/ft-config.json`）的 `"strategy"` 改成你的类名。
3. `pytest -q`；`s03ft research plan --idea <id> / run / aggregate`（研究矩阵）；`s03ft research g0`（偏差检查）。
4. 按 G1–G9 逐级上线；`s03ft doctor` 会检查是否仍在用空白模板。

默认策略是 `MartinLukPullback`（v2.23 起；未通过研究判定，dry_run 默认开启）。`MyStrategy` 是空白模板，选它时整套流程都能运行但不会产生任何入场，
`s03ft daily` 的 problems 会提示“仍在使用空白策略模板”。示例 `examples/strategies/SmaCrossExample.py` 只用于验证框架能跑通。

## 研究前端（v2.2：找想法 → 筛因子 → 回测 → 统计检验）

`fwresearch/`（两个模板共用）提供想法登记簿、内置因子库（55 个）与因子检验（v2.73 起默认加密池成交额前 30、美股纳斯达克 100 分开做跨标的比较）、逐笔 R 的统计检验（Bootstrap、符号翻转、滚动分段、
Deflated Sharpe、PBO）。（v2.41 删除 Vibe-Trading 接入，移植的统计检验保留。）
入口：`s03ft lab …`；详见 `docs/RESEARCH_LAB.md`。

## 注意

- **止损绑定（v2.6）**：信号行的 `fw_stop`、`fw_entry_cap` 和信号时间由框架写进 `enter_tag`（策略自己的 `enter_tag` 保留在 `u=` 之后），随订单存进数据库。
  成交（含部分成交、重启后第一次检查）时按成交价校验：止损在成交价的正确一侧（多单低于、空单高于）、距离不超过上限、实际风险不超过预算；成交价比下单价更优导致距离不足下限时，按 `better_fill_policy` 处理（见下）。
  起点是**下单时实际生效的止损**（v2.8）：计划止损按下单价过护栏，`stop_min_mode = floor` 时已经抬到下限——与定仓、挂单风险用的是同一个值。
  距离正好落在下限到下限 + 0.02 个百分点之间（例如 floor 模式按下单价成交）时，只为价格取整留出 0.02 个百分点，不算“成交价更优”。
  不满足、或仓位没有框架计划（例如手动开仓）：`custom_exit` 立即以 `fw_invalid_stop:<原因>` 市价离场。
- **分批止盈（v2.6）**：目标价的 1R 按入场时的止损算，收紧止损后目标价不变（v2.102）；每一档是否完成按实际成交量判断（初始数量 − 当前数量，允许 2% 取整误差），不在下单前标记；有未完成订单时不重复下单；
  同一档下单 3 次仍未成交（拒单、低于最小名义等）就跳过并告警。
- **价格已穿过止损（v2.9）**：成交后第一次设置止损时、重启恢复时或成交确认延迟时，价格可能已经跌破框架止损。freqtrade 的 `stoploss_from_absolute` 这时返回 0，而引擎把 0 当成无效值丢掉，止损停在兜底价（−99% ÷ 杠杆，10 倍约 −9.9%），交易所端止损也挂在那里。现在 `custom_stoploss` 不返回 0，`custom_exit` 发现“现价 ≤ 框架止损且引擎止损还没采用它”（`trade.stop_loss` 低于框架止损超过 `stop_adopted_tol` = 0.05%）就以 `fw_stop_crossed` 立即市价离场，记 ERROR 和 `stop_crossed_at`；离场单失败时 freqtrade 每轮重新询问，自动重试。引擎已经采用止损时交给引擎 / 交易所端止损，避免重复离场。
- **多单与空单（v2.13）**：基类 `can_short = True`。框架的每一步都按方向处理：止损护栏（多单止损在下方、空单在上方，floor 模式向外抬到下限）、
  定仓和杠杆（用止损距离的绝对值；强平距离多空用同一近似，模型推断）、`fw_entry_cap`（多单是限价上限、空单是限价下限）、
  成交后绑定（成交价更优：多单更低、空单更高）、交易所端止损（`stoploss_from_absolute(is_short=…)`）、止损穿越（多单价格 ≤ 止损、空单 ≥ 止损）、
  分批止盈（空单目标价在入场价下方）、在险风险、初始风险记录与 R。相关性检查按方向：同向且相关 > 0.8 拒绝；反向且相关 < −0.8 拒绝（等于同向下注）；
  反向强正相关（对冲）不拒绝，但总在险风险仍相加。资金费预留多空相同（空单可能收到资金费，预留偏保守）。
- **交易方向设置（v2.13，用户设定）**：配置 `fw_trade_direction`（`both` / `long` / `short`，默认 `both`）和 `fw_pair_directions`（按交易对覆盖）。
  `advise_entry` 清掉不允许方向的信号（回测与实盘一致），`confirm_trade_entry` 再查一次；取值无效时 `bot_start` 报错、入场检查拒绝。
  子类覆盖 `bot_start` 时要调用 `super().bot_start()`。
- **资产类别（v2.14，`fw_assets.py`、`fw_sessions.py`）**：配置 `fw_asset_classes` 把交易对归到类别（例如 `us_equity`）。
  `confirm_trade_entry` 在事件窗口之后检查：交易所标为 TradFi 却未声明 → 拒绝；类别日历休市、开盘 / 收盘缓冲内 → 拒绝；
  个股事件文件不可用（`events_required`，回测除外）或在事件窗口内 → 拒绝。`custom_exit` 在止损检查之后、`max_hold` 之前：
  `fw_session_close`（每日收盘前）、`fw_session_gap`（长假前，或已经身处超过 24 小时的休市）、`fw_equity_event:<类型>`（事件前）。
  定仓、杠杆、止损护栏、成交绑定、风险记录、最长持有天数都用 `fw_for(pair)`：框架参数 + 类别 `params`，只允许更严格（`STRICTER`），
  放宽时 `bot_start` 报错、入场检查拒绝。日历是接口：`fw_sessions.register_calendar(name, factory)` 注册新市场（例如港股），
  `NyseCalendar` 用 `zoneinfo` 处理夏令时，规则与 NYSE 公布的 2026–2028 休市 / 提前收盘表逐日核对（`tests/test_sessions.py`）。
  TradFi 的识别（`fw_assets.TRADFI_MARKERS`，可用配置 `fw_tradfi_markers` 整个替换）：OKX `instCategory` 不是 1（3 = 股票、4 = 商品，已核验）；
  Hyperliquid `hip3 = true`（第三方部署的 HIP-3 市场一律要求声明，已核验）；Binance `contractType` 含 TRADIFI（来源方观点，未直接核验）；`underlyingType` 兜底（模型推断）。
  个股事件按代码匹配，HIP-3 的部署方前缀会去掉（`XYZ-TSLA` 也匹配 `TSLA`）。
- **模拟专用配置（v2.15）**：配置里 `"fw_sim_only": true` 时，`bot_start` 在实盘模式或 `dry_run = false` 时报错，机器人不能启动。
  `user_data/config-sim-{binance,okx,hyperliquid}.json` 都带这个标记，由 `s03ft sim` 使用（`s03ft/sim.py`）。
- **自动归类（v2.18，`fw_assets.auto_class`）**：类别打开 `auto_tradfi` 时，`asset_class(pair)` 先看 `pairs` 的显式声明，再用 `dp.market(pair)`
  判断交易所是否标为 TradFi，且代码（含去掉 HIP-3 前缀后的代码）不在 `DEFAULT_TRADFI_EXCLUDE`（`exclude_defaults`）和 `exclude`（正则）里，满足就归到这个类别。
  只能有一个类别打开它。被排除的 TradFi 合约不属于任何类别，入场检查照旧拒绝（fail-closed）。
- **宏观事件守卫并入新闻（v2.25）**：`fwresearch/news_events.macro_events_for_item` 逐句识别美国宏观数据 / 美联储关键词，
  预告（`SCHEDULE` + 时间表达，北京时间或 ET / UTC）生成 `scheduled_utc`，确认（`RELEASED`）按快讯时间；事件 `target = "*:<类别>"`、
  `category = "macro"`、`bias = "neutral"`。Odaily 写进 `news_blocks.json`（`build_blocks`），EQN 写进 `news_events.json`。
  `fw_news.guard` 先查 `in_macro_window`（收到之前不算知道），命中拦全部方向。（官方事件日历守卫 v2.37 已删除。）
- **按审查修复（v2.31）**：
  - `fw_assets.entry_block`：休市可开仓时，`next_open − now` 小于 `entry_after_open_min` → “开盘前缓冲”；
    `now − cal.prev_close(now)` 小于 `entry_before_close_min` → “收盘后缓冲”（`NyseCalendar.prev_close` 新增）。
  - `event_end` / `event_hit(..., cal=)`：休市时段的事件，截止时间 = max(t + event_after_min, 下次开盘 + entry_after_open_min)。
    事件可带 `first_seen` / `dropped_after`（快照历史），只在当时可见的时段生效。
  - `sizing_distance` / `_sizing_dist`：休市开仓定仓用 max(止损距离, `closed_gap_floor_pct`)；杠杆仍按真实止损距离。
  - `monitor/equity_events.py`：`critical()`（近 3 个交易日失败或失败 > 5 天）才退出 1 并保留上一版 `generated_at`，
    另记 `last_attempt_at`、`failed_dates`、`fetched_from/until`；事件带 `first_seen`；`--snapshot-dir` 每日快照；
    `--build-pit` 合成历史（`s03ft equity-events pit`）。研究提示 `equity_events_notes(path, timerange)` 检查覆盖起点。
  - `_live_prices`：总开关一次 `exchange._api.fetch_tickers(持仓)`，不重试、不写 freqtrade 的 tickers 缓存，失败用收盘价。
  - `_record_signals` 另登记（做空, 收盘价, 计划止损）；`_priority_reason(..., now)` 统计更高优先级信号前先用
    `_signal_viable`（方向、止损护栏、资产类别、新闻守卫）排除注定被拒的信号。
- **美股合约休市开仓与财报日历（v2.30）**：
  - `fw_assets.CLASS_DEFAULTS` 加 `closed_entry_risk_scale`（None = 休市拒绝；0 < x ≤ 1 = 休市可开）和 `event_aliases`；
    `parse_classes` 校验取值，并拒绝与 `flat_before_close_min` / `flat_before_gap` 同时使用。
  - `entry_block` 在休市且设了系数时不拦；`session_risk_scale` 给出系数；`FrameworkStrategy.session_scale(pair, now)` 乘进
    `custom_stake_amount` 与 `_notional_estimate`（按 K 线时间，回测无前视）；`_bind_stop` 记 `fw_session_scale`。
  - 个股事件按 `event_symbols(pair, cls)` 匹配：`symbol_aliases` + 去符号（`norm_symbol`，BRK.B → BRKB）+ `event_aliases`。
  - `events_status`：`events_file` 为空时读 `S03_EQUITY_EVENTS_FILE`。文件由 `monitor/equity_events.py` 生成（Nasdaq
    `api.nasdaq.com/api/calendar/earnings?date=`，失败日期保留上一版），部署为 `s03-equity-events.timer`（06:40 UTC），
    `s03ft status` / `daily` 报告 `equity_events`，研究结果写 `equity_notes`。
- **审查修复（v2.29）**：
  - `_live_price`：标记价 → 最新价 → 收盘价；`_equity_with_upnl` 与总开关用它；`check_entry_timeout` 在总开关触发后撤入场挂单。
  - `_mm(pair, notional)`：`dp._exchange.get_maintenance_ratio_and_amt`，失败用 `maint_margin_est`；`leverage()` 先用 `_notional_estimate` 估名义价值；
    `_bind_stop` 按实际名义价值复核，杠杆超过允许值记 `liq_too_close`。
  - `_round_price`：`custom_entry_price` 取整到安全一侧，`_confirm_entry` 按 freqtrade 下单时的取整方式核对。
  - `risk_scale`：按 `_closed_trades_key()`（平仓笔数）缓存 `O.pnl_stats`，回撤由 `O.drawdown_from_stats` 用当前权益算出。
  - `advise_entry`：计算 `_vol24`（与 VolumePairList 同一算法）；研究模式下有 `fw_pit_filters` 时用 `_pit_ok` 屏蔽当时不满足条件的信号；
    `_record_signals` 登记信号（优先级、成交额），`_priority_reason` 在剩余名额不足时把名额留给排在前面的信号。
  - `_net_exposure_reason`：`_risk_by_trade` × `_beta`（30 日日收益对 BTC 回归，限制 0–3，数据不足按 1）。
  - `_daily_returns`：回测里只取当时已收盘的日线；相关性检查以前直接取全部数据的最后 31 天（回测前视），已改用它。
- **持仓数上限（v2.28）**：`FW_DEFAULTS["max_positions"] = {"crypto": 5, "us_equity": 5}`，配置 `fw_limits.max_positions` 按类别合并覆盖。
  `position_class(pair)` = 资产类别名，没有归类为 `crypto`；`_confirm_entry` 在总在险风险之前检查同类别的未平交易（含挂单）数。
  freqtrade 的 `max_open_trades` 保持 -1。配置用动态交易对列表时，研究矩阵自动附加 `user_data/pairs/<配置名>.static.json`
  （`s03ft pairs freeze` 生成；`S03_PAIRS_OVERLAY` 可指定）。
- **弹性风险（v2.24，`fw_ops.scale_settings / realized_drawdown_pct / scale_factor`）**：设置合并顺序为框架默认（关闭）< 策略 `risk_scaling`
  < 配置 `fw_risk_scaling`。`risk_scale(now)` 用已平仓交易（数据库，重启不丢；可按 `lookback_days` 只看近期）算已实现回撤，按 `tiers`
  得到系数；`custom_stake_amount` 的单笔风险与 `_confirm_entry` 的总在险上限都乘这个系数。不含持仓浮亏（浮亏由止损与总在险约束）。
  成交后写 custom data `fw_risk_scale`。回测里同样生效。
- **风险限制（v2.23）**：`risk_per_trade`、`max_open_risk`、`max_hold_days` 在 `FW_DEFAULTS` 里是 None（v2.45 删除 `corr_threshold`：配置里写着 `null` 忽略，写了数值拒绝启动）。
  参数优先级：`FW_DEFAULTS` < 策略 `framework_params` < 配置 `fw_limits`（`config_limits()`）< 研究方案覆盖。
  `limits_problems()`：前两项必填（0 到 1 之间，总在险 ≥ 单笔），`bot_start` 不通过就报错（空白模板除外），`_confirm_entry` 也会拒绝；
  `stake_for` 没有单笔风险时抛错（定仓返回 0）。`max_hold_days` 为 None 时不按时长离场。
  资产类别的 `params` 在框架值为 None 时直接生效（视为更严格）。配置的 `max_open_trades = -1` 时 freqtrade 要求 `stake_amount` 是数字，
  框架按风险定仓、不使用它。测试用 `tests/conftest.py` 注入 v2.22 以前的示例值（`TEST_LIMITS`），`@pytest.mark.real_defaults` 测真实状态。
- **新闻辅助交易（v2.22，`fw_news.py`；采集在 `fwresearch/news_events.py`、`fwresearch/eqn.py`）**：
  - 事件：`target`（币或 `@交易所`）、`category`、`bias`（bearish / bullish）、`attribution`（rule / tag）、`received_utc`、
    `published_utc`、`until_utc`。来源文件：`news_events_file`（EQN，实时）、`news_file`（Odaily，按类别换算），
    回测用 `news_history_file`。同一（目标, 类别）30 分钟内合并。
  - `uses_news = True` 的策略：`advise_entry` 先加 `fw_news.COLUMNS` 再调用 `populate_entry_trend`。实盘只有最后一行可能带事件
    （事件收到后 `signal_max_age_s` 秒内，且发布时间不早于 `max_publish_age_s`）；回测放在“收盘时间 ≥ 收到时间 + `backtest_latency_s`”
    的第一行（下一根开盘成交）。周期越长，回测与实盘的入场时间差越大，新闻策略建议用短周期。
  - 信号行写 `fw_news_ev` → 入场计划 `n=`。`_confirm_entry`：同一事件同一交易对只开一次；`_live_real()`（dry_run = false 且不是
    `fw_testnet_only`）且 `fw_news.live_orders = false` 时写影子账本并拒绝。成交后写 custom data `fw_news_event`。
  - `_news_block(pair, now, is_short)`：利空拦做多、利好拦做空、任何 `@交易所` 事件当作全市场利空只拦做多（v2.32）；`news_venue` 为空时取配置里的交易所。
    回测只在设置了事件历史时生效。
  - `_news_trigger`（`bot_loop_start` 调用，在 freqtrade 的 `analyze` 之前）：出现新事件时删掉 freqtrade 记住的
    `_IStrategy__last_candle_seen_per_pair[pair]`，本轮就会重新分析这个交易对。依赖 freqtrade 2026.11 的这个私有属性，升级 freqtrade 时要复查
    （测试 `test_trigger_reanalyzes_affected_pairs` 与 dry-run 实测）。
- **运行安全（v2.21，外部审计）**：
  - `_confirm_entry` 在计划解析后核对下单价不越过 `cap`（limit 方式还有 `entry`），容差 `stop_adopted_tol`；原因是 freqtrade 实盘的
    `get_valid_price` 会把 `custom_entry_price` 夹到对手价 ± `custom_price_max_distance_ratio`，回测不夹。
  - `_stop_adopted`：`_live_exchange_stop()`（`dry_run = false`、开着交易所端止损、非回测）时，`trade.open_sl_orders` 为空就不算采用。
    `_exchange_stop_missing`：有持仓、没有挂着的止损单，首次发现记 `sl_missing_since`，超过 `stop_missing_exit_sec` 返回 `fw_no_exchange_stop`
    （计入止损类离场 `FW_STOP_EXIT_PREFIXES`）。
  - 总开关 `fw_ops`：`bot_loop_start` 按当日起始权益计算回撤并写状态文件；`custom_exit` 最先检查（`fw_kill`），`_confirm_entry` 拒绝入场。
    状态文件存在但读不懂时（v2.102）不知道以前是否触发过：不开新仓、撤掉入场挂单、不覆盖文件，每小时提醒一次；持仓照常管理，不平仓。核对后删除或改好文件即恢复。
  - `version_info()`：代码文件 SHA-256 与最终生效参数（去掉凭据字段）的哈希，启动时记日志；`_bind_stop` 写 `fw_version`、`fw_plan`；
    `order_filled` → `_record_execution` 写 `exec_entry` / `exec_exit`（回测里 freqtrade 同样调用 `order_filled`）。
- **入场下单方式（v2.19，`fw_entry.py`；v2.20 默认 auto）**：配置 `fw_entry.mode` = auto / taker / maker / limit。auto 时每个信号的方式由
  `fw_entry.effective_mode`决定：信号行 `fw_entry_mode`（存进计划的 `m=`），没写时有挂单价 → limit，否则 → taker；
  撤单规则也按每笔订单实际的方式（直接成交单 `taker_wait_min` 后由框架撤单）。`custom_entry_price` 按模式定挂单价（maker 读
  `dp.orderbook(pair, 1)` 的同侧最优价，回测里没有订单簿时用 freqtrade 的价格；limit 读计划里的 `e=` 挂单价），都不超过 `fw_entry_cap`。
  freqtrade 先算价格、再按这个价格调用 `leverage` 和 `custom_stake_amount`，所以定仓和止损护栏都按挂单价。`check_entry_timeout` 在部分成交规则之后
  调用 `_pending_entry_cancel`（`fw_entry.cancel_reason`）：挂满 `max_wait_min`、最新收盘价穿过计划止损、反向信号、入场闸门（事件窗口、
  `_asset_block`、新闻守卫）都撤单；检查本身出错也撤单。回测里同样逐根 K 线调用。`bot_start` 校验 `fw_entry` 与 `unfilledtimeout`、`order_time_in_force` 的一致性。
  计划标签增加 `e=`（挂单价），`decode_plan` 兼容旧标签，用户标签里可以有 `|`。
- **官方模拟盘守卫（v2.16，`fw_venue.py`）**：配置 `"fw_testnet_only": true` 时，`bot_start` 和 `confirm_trade_entry` 读取 `dp._exchange`
  的 `_api` 与 `_api_async`（freqtrade 实际使用的 ccxt 对象），检查 `urls["api"]` 里每个主机都在 `TESTNET_HOSTS` 白名单里；Hyperliquid 还要求
  `options["sandboxMode"]` 为 true（ccxt 按它决定签名用测试网还是主网的链标识）；`_exchange_ws` 必须为空（WebSocket 关闭）。不满足：启动报错、入场拒绝。
  拿不到交易所对象也按不满足处理。回测 / hyperopt 不下单，不检查。
  v2.17 起规则按交易所（`fw_venue.RULES`）：独立域名的交易所（Binance、Hyperliquid）查主机白名单；同域名的 OKX 查主机是正式域名
  **且**带切换开关（`headers["x-simulated-trading"] == "1"` 与 `sandboxMode`）。v2.41 删除 Bybit、Bitget、Gate 的规则。
  WebSocket 地址（ws:// / wss://）不在检查范围内，因为 WebSocket 必须关闭。
- **框架止损保护（v2.10）**：freqtrade 的 StoplossGuard 只统计 `stop_loss`、`stoploss_on_exchange`、`trailing_stop_loss`、`liquidation`，
  框架以 `custom_exit` 发出的 `fw_stop_crossed`、`fw_invalid_stop:*` 不计数。框架在入场检查里按同样的参数（`stop_guard_trades` 6 次、
  `stop_guard_lookback_min` 7 天、`stop_guard_duration_min` 1 天，示例值，与 protections 共用）把两类合并计数：最近一笔止损类亏损离场
  之前的回看期内达到 6 次、且距今不到 1 天，就拒绝新开仓。成交绑定止损时把初始风险写进 `fw_init_risk`（复盘 R 的分母）；回测 / hyperopt 时再把它连同绑定止损、实际生效的止损参数写进研究脚本指定的 `S03_RISK_LOG`（v2.11，研究端 R 的分母，实盘与 dry-run 不写）。
- **总风险（v2.7 修正，v2.8 再修正）**：入场已走完的仓位按绑定的止损 × 持仓数量；入场还在进行（未成交或部分成交）的按**下单时实际生效的止损** × 下单数量（`amount_requested`）和下单价计入。
  freqtrade 新建交易时 `amount = 0`、挂单期间不更新，v2.6 用的是 `amount`，挂单风险实际按 0 计算；v2.7 用的是计划里的原始止损，floor 模式下比定仓用的止损近，风险少算（v2.8 改为同一个值）。
  任何一笔缺止损、缺计划、计划止损按下单价已不合规、数量读不出或已判为无效时，不再新增风险。
- **成交价更优时的止损（v2.7，参数 `better_fill_policy`，由你决定）**：按成交价算的止损距离低于下限时，`widen`（默认，v2.6 的行为）放宽到下限 + 0.02 个百分点，
  风险仍在预算内但止损不在原结构位；`exit` 立即离场；`keep` 保留原结构止损（违反距离下限）。研究方案 `fill_exit`、`fill_keep` 可与 `base` 做组合回测对比，
  看交易数、亏损尾部、成本和回撤，不只看收益。决定后写进 `framework_params` 和策略规格。
- **部分成交（v2.7，v2.8 补上撤单失败的情形）**：freqtrade 在入场单仍挂着时不更新持仓数量，交易所上不挂任何止损。框架在 `check_entry_timeout` 里发现入场单已部分成交，就撤掉剩余部分；
  已成交部分随即成为正式仓位，下一轮循环（约 5 秒）绑定止损并挂到交易所。
  **撤单不一定完成**：已成交部分低于交易所最小下单额时 freqtrade 拒绝撤单（否则会留下无法平仓的碎仓），交易所也可能没确认撤单。这期间已成交部分没有止损，而且 freqtrade
  不能对它下离场单（还没有仓位）。框架的处理：只要还有部分成交的入场单挂着，**拒绝一切新开仓**；`bot_loop_start` 每轮检查（v2.9：订单超过 `unfilledtimeout` 后 freqtrade 不再调用 `check_entry_timeout`，v2.8 放在那里的告警会被跳过；首次发现时间存进数据库，重启不丢），超过 `partial_fill_alert_sec`（60 秒，示例值）仍未解决，
  记 ERROR 日志（监控按错误告警），并在交易上记 `entry_stuck_since`，需要你在交易所核对并手动处理（撤单或补挂止损）。
  没有止损的部分有多大**不确定**：freqtrade 拒绝撤单时是低于最小下单额的那一小部分；但撤单请求发出、交易所没有确认时，已成交部分可以是任意大小
  （v2.9 文档写“最多是低于最小下单额的部分”，不对）。它不是完整修复，不支持无人值守。人工处理步骤：① 在交易所核对持仓与挂单；
  ② 撤掉剩余挂单，或为已成交部分补挂只减仓的止损单；③ 在 FreqUI 核对交易状态与持仓一致后再恢复新开仓。
  可选的根本办法（模型推断，**未验证**）：入场单用 IOC（`order_time_in_force` 的 entry 设为 IOC），没成交的部分由交易所立即撤掉，
  不会出现“部分成交后挂着”的状态；代价是入场单不能挂着等价格。Binance 期货是否接受、dry-run 怎么模拟、freqtrade 怎么处理 IOC 部分成交，
  要先在测试网验证，所以没有改成默认。
- **研究方案的参数（v2.8）**：`stop_floor`、`delay1`、`fill_exit`、`fill_keep` 通过环境变量 `S03_RESEARCH_OVERRIDES` 传入，优先级高于策略的 `framework_params`，
  只允许 `stop_min_mode`、`research_entry_delay_bars`、`better_fill_policy` 三个参数，只在回测 / hyperopt 里生效。v2.7 用 `S03_STOP_MIN_MODE` 等环境变量改默认值，
  策略在 `framework_params` 里写了同名参数就会把方案覆盖掉（方案等于没跑）；这些旧环境变量已不再读取，实盘与 dry-run 不受任何研究环境变量影响。
- **相关性（v2.6）**：框架在 `informative_pairs()` 里固定订阅白名单全部交易对的日线（子类覆盖时要合并 `super().informative_pairs()`）；
  日线缺失、不足 31 根或算不出相关系数时拒绝入场。回测需要先下载 1d 数据。
- **周期**：`timeframe` 只写在策略里。配置里写了会覆盖策略（freqtrade 规定配置优先）；`s03ft doctor` 会检查。
- 框架的止损用 freqtrade 的 `stop_loss_abs`；`initial_stop_loss_abs` 是兜底的 −99% 止损，不代表策略止损（复盘指标已按此计算 R）。
- `s03` 是框架的命名空间（包名、服务名、agent 名），与策略无关。原 S-03 策略在 git 历史 v1.x 中。
