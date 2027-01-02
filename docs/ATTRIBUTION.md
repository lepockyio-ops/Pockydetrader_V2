# 独立模拟盘交易归因（v2.63，v2.109 更新）

手动运行，只读本地数据，返回 JSON 和 `executable=false`。核对 agent 实际看到的快照、判断、计划和成交。不修改权重、计划或权限。原始数据库、行情和输出留在私有目录。

v2.109 起没有机构观点评分（`reports score`）：它要靠 LLM 先把报告整理成记录，周报改为原文直接入库后不再有这些记录（用户决定 2027-01-02）。以前的评分输出你自己存了的话仍然有效。周报有没有用，改看下面按**每份报告**的归因。

## 核对独立官方模拟盘交易

使用同一实例、同一时点的一致性 SQLite 备份，包括当时已提交的 WAL 内容。示例路径为占位。使用已有只读权限运行，勿向研究员开放交易库。

```bash
s03ft attribution --observations-db private/observations.sqlite \
  --execution-db private/execution.sqlite --trades-db private/tradesv3.agent-testnet.sqlite
```

- 只统计前向观察。用快照与判断哈希关联计划，核对审计末条、订单终态、进出数量、交易编号、标签、交易所、方向和合约。回放单列 `skipped_replay`。缺报、观望、未提交、等待、撤单和未平仓分别保留。数据矛盾时命令失败。
- 先看 `unlinked_plans`、`unlinked_closed_trades` 和 `outcomes`。缺交易或缺历史订单证据时不计盈亏。存在未关联项时不能把汇总当作完整账户业绩。旧库没有 v2.62 订单历史表时需先按[升级说明](AGENT_PLAN.md)处理。
- `total` 每笔平仓只计一次。净盈亏直接取 Freqtrade 的 `close_profit_abs`，按结算资金币种分列。R 为净盈亏除以交易库记录的 `fw_init_risk`。缺失、重复或无效的初始风险不估算，R 为 null。缺少净盈亏也不按零处理。`adverse_entry_bps` 为实际入场均价相对计划入场价的方向调整偏差，正值表示不利，不能代替成交时市场滑点。
- `by_usage` 把已判断记录分为至少采纳一份、看过但未采纳、没有周报三组。`report_usage` 逐份统计采纳、否决、只记录的次数。`by_source_stance` 按报告文件名和处理方式统计关联交易（v2.108 及以前按机构名），一笔交易可同时关联多份报告，不能跨组相加。关联盈亏无法证明报告使交易获利或亏损。多组前向对照留给 v2.64。

## 离线验证

`python -m pytest -q tests/test_v263_attribution.py` 使用临时库，不需要真实账户、付费报告或网络。
