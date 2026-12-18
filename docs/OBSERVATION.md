# v2.55 市场观察

本版本用于检查 Agent 在给定信息下做了什么判断。不会提交计划、计算仓位、模拟撮合、切换方案或恢复交易。历史回放、前向观察和已成交模拟交易要分别统计。

## 先跑离线示例

在仓库根目录、已有项目依赖的 Python 环境中运行 `python examples/observation_demo.py`。它创建临时数据库和 21 根合成小时线，通过 CLI 依次生成快照、记录观望并核对结果。第 21 根在回放时点尚未收盘，快照最后收盘价应为 119，缺报为 0。示例结束清理临时数据。无需 API 密钥或服务。

## 采集与判断

数据由你指定。每个合约、每个周期一个文件，命名为 `BASE_QUOTE_SETTLE-周期-futures.csv` 或同名 Feather。CSV 列为 `time,open,high,low,close,volume`，time 是带时区的 ISO 8601 开盘时间。Freqtrade Feather 使用带时区的 date 列。交易所标签由调用者提供，程序不判断文件真实来源。以下只演示合成数据的命名和流程。

```sh
s03ft market snapshot --wake-id sample01 --venue synthetic --pair TEST/USDT:USDT --tf 1h --format csv --data-dir ./candles --as-of 2020-01-01T20:30:00Z
s03ft market observe --wake-id sample01 < decision.json
s03ft market review --wake-id sample01
```

将下面的 snapshot_id 替换为第一步返回的哈希。第二步的标准输入只接受一个 JSON 对象，最多 16384 个字符。PowerShell 可用 `Get-Content -Raw -Encoding utf8 decision.json | s03ft market observe --wake-id sample01`，管道编码用 UTF-8。

```json
{
  "snapshot_id": "由快照返回",
  "view": "wait",
  "thesis": "只有价格信息，缺少本次判断所需的事件背景。",
  "evidence": ["1h.close", "1h.sma20"],
  "confidence": 0.5,
  "model": "human",
  "prompt_version": "manual-1"
}
```

- 周期可同时提供 1m、5m、15m、1h、4h、1d。每个周期使用截至观察时点最近 20 根连续收盘 K 线，按 UTC 对齐。拒绝重复、乱序、时间缺口、非法 OHLC 和负成交量。指标为末根收盘、末根成交量、相邻收盘变化百分比、20 根收盘均值、14 根真实波幅的算术平均。窗口为观察示例值，不构成策略阈值。
- 显式给出 `--as-of` 即为 replay，记录实际采集时间与回放时点。省略即为 forward，跨任一所选周期边界后旧快照不能继续提交。前向标签只说明本地时钟与文件时间一致，无法证明原始行情未修订或模型没有事后知识。
- 可选 `--context 文件` 只读脱敏 JSON。必需 venue、pair、available_at（带时区的实际可见时间）。可选 regime（up/down/range/unknown）、news_event_count、open_positions、open_risk_pct（百分数）。须匹配来源与合约，未到可见时间或已满最短周期则拒绝。缺项为未知，不能推断成零。程序不读取账户，不接受新闻原文。
- evidence 是非空引用列表，使用“周期.字段”或已提供的“context.字段”。行情字段为 ohlcv、close、volume、change_pct、sma20、tr_mean14。confidence 是 0 至 1 的自评值。model 和 prompt_version 是填报信息，不保证来源真实性。
- view 可选 wait、long、short。后两者另填 entry_zone、entry_price、stop、invalidate、targets、valid_until。targets 每项只含 price 和 fraction，按获利方向由近到远，正比例合计 1。valid_until 必须含时区。程序只检查结构、方向和时间，不验证交易优势、最小成交量、费用、风险预算或实盘适用性。不得传入下单动作、风险系数或杠杆。

## 可选的手动观察员

在已配置 Hermes 的环境中，用户决定使用该模型后，可用 `s03-hermes-wake s03-observer sample01` 代替上面的第二步，使用实际安装路径调用。只接受单个已存唤醒编号，且该编号只能有一份未判断快照、不能有其他记录。脚本把完整快照交给现有 Hermes 模型，包含用户提供的脱敏上下文。未获准提供给该模型的数据不要放入快照。此路径不经过交易代理，不使用聊天通知转发，不增加定时器。调度者读取角色文件并委派分析。角色指令不是系统级权限隔离。

同一用户和同一个数据库路径下运行三步。默认路径为 `~/.local/state/s03/observations.sqlite`，可用 `S03_OBSERVATIONS_DB` 指定独立本地文件，禁止复用交易库。观察记录由 wake_id、来源和合约唯一定位，每份快照只接受一次判断。重新采集用新编号，保留失败样本。review 中 missing 记录快照已有但判断缺报的数量，模型无响应、无效输出和主动 wait 需分开理解。快照及判断分别计算 SHA-256，供检查意外修改，不是数字签名。
