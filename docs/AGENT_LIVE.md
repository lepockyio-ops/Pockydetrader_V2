# 第三阶段准备：临场交易员影子模式（v2.77–v2.78）

第三阶段（临场下单）让交易员 agent 在看盘时自己决定开仓、收紧止损、减仓和平仓，而仓位金额、杠杆、交易所止损和总开关仍由框架决定。
v2.77–v2.78 只做准备，**不下单，也没有任何下单接口**。交易员的决定按你写的边界核对后记成纸面成交，用之后的已收盘 K 线结算。
这些记录就是路线图里关卡 1 的证据（建议跑满 4 周，示例值）。是否开发、启用下单代理（v2.79）由你决定。完整路线见 README 的[第三阶段路线图](../README.md#第三阶段路线图临场下单)。

## 组成

| 部分 | 位置 | 作用 |
|---|---|---|
| 档位文件 | `/etc/s03/agent-live/agent-level` | 内容为 `3` 才放行。root 拥有，组和其他用户不可写 |
| 边界文件 | `/etc/s03/agent-live/bounds.json` | 合约池、方向、风险系数上限、每日次数、冷却、滑点、订单类型、美股规则、唤醒事件等。字段全部必填，没有默认值。权限同上 |
| 只读查询与影子账本 | `s03ft live bounds|scan|record|update|positions|report`（`s03ft/live.py`） | 见下表 |
| 唤醒脚本 | `/usr/local/lib/s03/s03-hermes-live scan` | 定时器每 15 分钟（示例值）跑一次，到期才唤醒交易员 |
| 交易员角色 | `deploy/hermes/roles/s03-live-trader.md` | 没有工具，只返回一个 JSON |
| 定时器 | `s03-wake-live.timer` | v2.107 起默认启用（影子模式，体检通过才启用），见 [MODULES](MODULES.md) |
| 影子账本 | `/var/lib/s03-live/shadow.sqlite`（`S03_LIVE_DB`） | 唤醒、决定（含拒绝原因）、纸面持仓 |

| 命令 | 作用 |
|---|---|
| `s03ft live bounds` | 档位、边界、是否放行（`blocked_reason`） |
| `s03ft live scan --data-dir …` | 只算不写：定时是否到期（距上次唤醒 ≥ `wake.interval_h`），各交易对触发了哪些事件 |
| `s03ft live record --data-dir …` | 从标准输入读 `{wake_id, events, decisions, status}`，逐条核对后写进账本。同一个 `wake_id` 只能记一次 |
| `s03ft live update --data-dir …` | 用已收盘 1 小时 K 线结算：限价挂单成交或作废，持仓触及止损 |
| `s03ft live positions` | 未结束的持仓和挂单 |
| `s03ft live report [--since 时间]` | 汇总：胜率、平均 R、中位 R，按置信度、按事件分组，拒绝原因计数。只有描述统计，没有阈值，不是上线判定 |

## 唤醒事件

`wake.events` 里选（全部只用已收盘 K 线）：`interval` 定时、`breakout` 日线收盘突破前 N 天高低点、`vol_spike` 最近 1 小时真实波幅是前 N 小时中位数的若干倍、`funding` 资金费率绝对值超过阈值、`us_open` / `us_close` 美股开盘后或收盘前若干分钟（NYSE 日历）、`earnings` 财报临近（`S03_EQUITY_EVENTS_FILE`）、`news` 新闻（`S03_NEWS_FILE`）。
同一交易对同一事件在 `event_cooldown_h` 内只触发一次。定时唤醒时把整个合约池交给交易员，事件唤醒只给触发的交易对。

## 核对规则（`s03ft live record`）

开仓 `enter_long` / `enter_short` 会逐条检查，并记下所有不符合的原因：

- 交易对在 `pair_pool`，方向在 `directions`，`risk_scale ≤ max_risk_scale`，`order_type` 在 `order_types`（只有 `limit` 和 `ioc`，没有市价单）。
- `confidence ≥ min_confidence`，`expected_hold_days ≤ max_hold_days`。
- 当天（UTC）接受的开仓数小于 `max_new_per_day`，持仓加挂单小于 `max_open`，同一交易对没有持仓或挂单（不加仓、不反手），平仓后过了 `pair_cooldown_h`。
- 有 `max_price_age_min` 分钟内收盘的 1 小时 K 线（否则算行情过期），止损在参考价和限价的正确一侧，限价不比参考价追出 `max_slippage_bp`。
- 美股：休市时只有 `us_closed_entry = true` 才能开；财报前后 `earnings_block_h` 小时内不开；财报文件（`S03_EQUITY_EVENTS_FILE`）未配置、损坏或超过 3 天时也不开（v2.81.3，`earnings_block_h = 0` 时不要求）。新闻守卫（`fw_news.guard`）拦截的方向不开。

管理持仓：`tighten` 只能更紧，也不能越过参考价；挂单未成交时只能 `exit`（撤单）或 `hold`；行情过期时不记 `reduce` / `exit`。
格式不合格或被拒绝的决定都会如实记录。交易员输出整体不合格时，脚本仍记一次唤醒（`status = trader_invalid`），避免每 15 分钟重复唤醒。

## 纸面成交怎么算

- 即时限价单（`ioc`）按参考价（最近一根已收盘 1 小时 K 线的收盘价）加满额滑点上限成交（买入更高、卖出更低）。
- 限价单只用决定之后开始的 1 小时 K 线判断，价格**穿过**限价才成交，刚好碰到不算（v2.90）；跳空时也按限价成交（v2.103，以前按开盘价，跳空越过止损时会算出 −34R 甚至负无穷），挂满 `limit_valid_min` 分钟作废。
- 止损：K 线最低（空单最高）触及止损就平仓，跳空时按开盘价，再按 `max_slippage_bp` 变差（v2.90，用你在边界里设的同一个值）；同一根 K 线里先成交后止损按最不利处理。
- 超过 `max_hold_days` 只在 `update` 里提醒，不强制平仓（是否强制由你决定）。
- R 以初始止损距离为 1R，扣 `shadow.fee_bp` 的双边费用和资金费（v2.90）。没有盘口深度和部分成交，结果偏乐观的地方要另外考虑。
- 资金费（v2.90）：用已下载的费率，按持仓期间每次结算累计，名义价值按入场价近似；多头在正费率时付，空头收。费率没覆盖整段持仓时**留空并标记，不当作 0**，之后数据到了由 `live update` 补上。记录间隔超过 8 小时（示例值，`FUNDING_MAX_GAP_H`）算缺数据。
- 每次平仓在账本的 `settlements` 表记一行：成交价、滑点、费用、资金费（都以 R 计）。`live report` 的 `costs` 是合计，`funding_missing` 是还缺资金费的笔数。
- v2.90 之前结算的持仓没有这张表的记录，`live report` 单独列在 `closed_before_v290`，不合并统计。**口径变了，只用于升级后新登记的窗口**；升级前先结算旧窗口。

## 启用步骤（你在服务器上操作）

> v2.107 起这些步骤由 `sudo s03-modules on live` 代做（安装时默认运行）：没有边界文件和档位文件时按影子模式生成，体检通过才启用定时器，已有的不改。下面是手动做法。

1. `sudo bash deploy/install.sh`（已装过就重装一次）：装好脚本、角色、定时器和 `/etc/s03/agent-live/bounds.example.json`，不创建档位文件和边界文件。
2. 复制示例写边界文件，示例里的数值全部是**示例值**，按你的判断改：
   ```
   sudo cp /etc/s03/agent-live/bounds.example.json /etc/s03/agent-live/bounds.json
   sudo editor /etc/s03/agent-live/bounds.json          # enabled 改为 true，填合约池和各项数值
   echo 3 | sudo tee /etc/s03/agent-live/agent-level
   sudo chown root:root /etc/s03/agent-live/*; sudo chmod 0644 /etc/s03/agent-live/*
   ```
3. 编辑 `/etc/s03/live.env`（不含密钥）：行情目录、周期、新闻与财报文件。
4. 自检：v2.87 起先跑 `s03ft live-doctor --agent-user <agent 账号>`（只读，见下面“上线体检”），全部通过再继续。`s03ft live bounds` 的 `blocked_reason` 应为 null。手动跑一次 `sudo -u <agent 账号> /usr/local/lib/s03/s03-hermes-live scan`，看 `~/.local/state/s03/live-shadow.jsonl`。
5. `sudo systemctl enable --now s03-wake-live.timer`。停用：`systemctl disable --now s03-wake-live.timer`，或把边界文件 `enabled` 改为 false，或把档位改成别的值。

agent 不能改档位文件和边界文件；被拒绝的决定如实记录，不换方式绕过。影子模式和第二步的档位文件（`/etc/s03/agent-level`）互不影响。

## 上线体检（v2.87）

用户决定 2026-12-22（按推荐）。关卡 1 一开始就是 4 周计时，中途发现配置错了要重来，所以启用定时器前先体检：

```
s03ft live-doctor --agent-user <agent 账号>          # 中文结果；--json 为完整内容；有一项不通过退出码为 1
```

只读：不改文件、不启用定时器、不联网、不读密钥、不切换账号（按属主、属组、权限位判断 agent 账号能否读写；有 ACL 的文件给警告）。检查项：

| 项 | 不通过的情况 |
|---|---|
| `live.env` | 文件不存在；`S03_LIVE_TF` 缺 1h；`S03_LIVE_DATA_DIR` 没填或 agent 账号进不去 |
| 档位与边界文件 | 档位不是 3、`enabled = false`、没到 `authorized_from`、字段不全，或两个文件不是 root 拥有、组和其他用户可写；agent 账号读不到 |
| 行情新鲜 | 合约池里有合约没有 `max_price_age_min` 内收盘的 1 小时 K 线（开着自动下载时只算警告，因为唤醒脚本会先下载） |
| 财报文件 | 合约池有美股且边界用到财报（`earnings_block_h > 0` 或唤醒事件 `earnings`）时：没配置、不存在、无效、超过 3 天没更新（示例值，与框架默认相同），或 agent 账号读不到 |
| 新闻文件 | 唤醒事件里有 `news` 时：没配置、过期（30 分钟，示例值，与监控相同）或 agent 账号读不到 |
| 影子账本 | 目录不存在或 agent 账号不能写；账本已存在但不能读写 |
| 安装 | 唤醒脚本、交易员角色、`s03-wake-live` 单元没装；定时器没启用只给警告 |

## 后续版本

影子模式之后的功能都已完成开发版，默认关闭：[下单、持仓管理、逐单确认](AGENT_LIVE_ORDERS.md)、[熔断、冷却、自动回退与锁定](AGENT_LIVE_RISK.md)、
[三方风险份额](AGENT_OPERATOR.md#临场单份额v296)、[对照评估](AGENT_LIVE_EVAL.md)、[交易理由跟踪](AGENT_THESIS.md)。
还没做的是各交易所官方模拟盘的实测验收，以及真钱试点（由你决定）。
