# 多来源综合判断（v2.60，v2.109 起周报用原文）

v2.60 让 `s03-observer` 在一份按时点截断的快照里同时看到行情、资金费率与标记价、机构周报摘录，并要求每个判断写明依据。产出只是研究记录（`executable: false`），不下单，不改风险上限、杠杆、仓位或权限档位。

用户决定（2026-12-20）：只接资金费率和标记价，不接新的外部数据源；不建事件日历，沿用 `context` 的新闻事件数；升级现有 `s03-observer`；每份周报都要处理；只凭周报不能给出方向。用户决定（2027-01-02）：周报原文直接入库，不先交给 LLM 整理。

## 快照

```bash
s03ft market snapshot --wake-id <编号> --venue <来源> --pair BTC/USDT:USDT \
  --data-dir user_data/data/<交易所>/futures --format feather --tf 1h 4h 1d \
  --sources market derivs research --funding-tf 1h --mark-tf 1h
```

| 来源 | 内容 | 时点规则 | v2.64 分组 |
|---|---|---|---|
| `market`（必选） | 各周期最近 20 根已收盘 K 线与指标（同 v2.55） | K 线收盘 ≤ 快照时刻 | A、B、C |
| `derivs` | 最近 9 期资金费率（示例值）、最新已收盘标记价，以及标记价周期在 `--tf` 里时的价差 `basis_pct` | 结算时间 ≤ 快照时刻；过期超过 2 期或文件不存在记入 `missing` | A、B、C |
| `research` | 最近 14 天里提到该标的的最新 2 份机构周报，每份是程序截取的原文（开头和提到它的段落，合计不超过 12,000 字，示例值），见 [REPORTS](REPORTS.md#怎么截取全部是示例值没有经过数据验证) | 快照时刻之前已经收到；同一文件有新版时只用新版 | C |

- 资金费率与标记价读 freqtrade 下载的 `<交易对>-<周期>-funding_rate.feather` 和 `<交易对>-<周期>-mark.feather`（`freqtrade download-data --trading-mode futures` 会一起下载）。freqtrade 2026.11 不管几小时结算一次都存成 `1h` 的费率文件，标记价只有 K 线周期和 `1h`；设置的周期没有对应文件时用实际有的（v2.108），费率是否过期按最近几期的实际结算间隔判断。
- `view_id` = 报告 SHA-256 前 16 位。v2.108 及以前的快照里是整理过的观点，编号另带序号；旧记录照原样保留，归因仍能读。
- `--sources` 的组合不同，快照哈希也不同。不带 `--sources` 时仍生成 v2.55 格式。
- `--context` 照旧可选，新闻事件数从这里来。

## 判断格式（快照 version 2.60）

| 字段 | 规则 |
|---|---|
| `sources` | 照抄快照 |
| `report_views` | 快照里每份周报恰好一项：`view_id`、`stance`（adopted / rejected / noted）、`reason`（300 字内）、`quote`。采纳和否决时 `quote` 必须逐字出自这份摘录（忽略空白和全半角，至少 6 个字），只记录时可以是 null |
| `supporting` | 非空，只能引用快照里实际存在的字段 |
| `contradicting` | 可为空，不能和 `supporting` 重叠 |
| `reassess_if` | 1–5 条（示例值）：`{field, op, value}`（数值字段，比较符 < <= > >=）或 `{at}`（晚于快照时刻） |
| 方向字段 | 与 v2.55 相同；long / short 时 `supporting` 至少要有一个行情或衍生品字段 |

不写 `evidence`，也不能出现杠杆、仓位等其他字段。校验不通过不入库，快照保持缺报。

## 复盘

`s03ft market review --wake-id <编号>` 的 `report_usage` 记录每份周报被采纳、否决、只记录的次数。[交易归因](ATTRIBUTION.md) 汇总前向使用情况。

## 唤醒

`s03-hermes-wake s03-observer <编号>` 由唤醒脚本把 `roles/s03-observer.md` 全文放进消息，只开 delegation，观察员没有任何工具。
