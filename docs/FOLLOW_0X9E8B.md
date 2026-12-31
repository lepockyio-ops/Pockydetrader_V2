# 0x9e8b 首仓跟随：本地模拟盘（v2.104）

策略 [Follow0x9e8b](../user_data/strategies/Follow0x9e8b.py) 跟随 Hyperliquid 公开地址 `0x9e8b1e51c642f4c8b87c6ba11c53d516a218afc4` 的首次建仓。**只能用本地模拟盘运行**：用 Hyperliquid 实盘的公开行情模拟成交，不需要任何密钥；配置不是本地模拟时拒绝启动。

## 规则

| 项 | 内容 | 来源 |
|---|---|---|
| 信号 | 他的一段持仓第一次达到 5 万美元。同标的同方向的上一段在 24 小时内才结束的不算；之后的加仓、减仓、平仓都不看 | 事先定好并检验过 |
| 进场 | 触发后的下一个整点，同方向，按对手价。整点后 5 分钟内没能进场就放弃 | 同上；5 分钟是执行上的限制 |
| 离场 | 从那个整点算起满 24 小时平仓 | 事先定好并检验过 |
| 止损 | 进场价外 20%，只防极端行情 | 用户决定 2026-12-31。检验过的规则没有止损，框架必须有 |
| 标的 | 他做的全部永续，含原油、黄金等框架默认排除的品种（只在这个策略的附加配置里放开） | 用户决定 2026-12-31 |

想法登记编号：`I-20261231-004`（登记簿在项目文件里，不在本仓库）。

## 已知的证据

样本外（2026-08-01 至 12-23）84 笔，扣成本后平均每笔 +0.20%，去掉最好的 3 笔后是 −0.25%，最大单笔亏损 −15.0%。样本外检验没有按原标准通过，只按放宽的标准列为候选。

- 20% 止损没有单独回测过。84 笔的最终亏损都不到 20%，但盘中有没有碰到过没有核对。
- 3% 止损（框架默认上限）在同一段数据里平均每笔 −0.43%，所以没有采用。

## 和检验过的规则有哪些不同

框架的检查照常执行，下面几项会让结果和原规则有差别：

| 框架规则 | 影响 |
|---|---|
| 同标的已有持仓时不再开 | 样本外 84 笔里 1 笔做不了 |
| 加密货币同方向净敞口最多 3 倍单笔风险 | 样本外约 1 笔做不了（β 都按 1 估算） |
| 每类最多 5 笔持仓；商品等单独一类，也是 5 笔 | 样本外没有碰到 |
| 美股休市时单笔风险减半；开盘和收盘前后 15 分钟不进场 | 金额变小，百分比收益不变 |
| 总在险风险上限、新闻守卫、回撤保护、平仓后同标的冷却 60 分钟 | 可能少做几笔。样本外同时持仓最多 6 笔，`max_open_risk` 低于 6 倍单笔风险时会漏单 |

每个信号都记在 `user_data/follow_0x9e8b/signals.jsonl`，没做成的也有，可以和交易库核对漏了哪些。

**判断标准**（用户决定 2026-12-31）：做满 50 笔且满 8 周后只判断一次。平均净收益为正、比同期持有多赚部分的 80% 下限为正、去掉最好一笔后仍为正，三项都满足才算通过。中途不改规则。

## 启动（由你执行）

装在单独的目录，不动主程序 `/opt/s03/ft-s03`，也不影响默认实例、交易计划实例和临场实例。等服务器的 v2.103 升级核对完再做。

```bash
sudo git clone <你的仓库目录或地址> /srv/s03-follow
sudo chown -R s03trader:s03trader /srv/s03-follow/user_data
sudo cp /srv/s03-follow/deploy/follow/follow-0x9e8b-limits.example.json /etc/s03/follow-0x9e8b-limits.json
sudo chmod 644 /etc/s03/follow-0x9e8b-limits.json
sudo nano /etc/s03/follow-0x9e8b-limits.json      # 填 risk_per_trade 和 max_open_risk

sudo cp /srv/s03-follow/deploy/follow/s03-follow-0x9e8b.service.example /etc/systemd/system/s03-follow-0x9e8b.service
sudo systemctl daemon-reload
sudo systemctl enable --now s03-follow-0x9e8b
sudo journalctl -u s03-follow-0x9e8b -f           # Ctrl+C 只退出查看，不会停止策略
```

每笔名义金额约等于 权益 × `risk_per_trade` ÷ 20%。例如权益 10,000、`risk_per_trade` 填 0.002，约开 100 美元（仅说明算法，不是建议）。

日志里出现 `读不到 0x9e8b 的成交` 是接口暂时不通，会自动重试。停止用 `sudo systemctl disable --now s03-follow-0x9e8b`。停机期间到点的持仓，恢复运行后第一轮就平。

也可以在自己的电脑上前台运行（窗口要一直开着）：

```bash
s03ft sim dryrun --exchange hyperliquid -c user_data/follow-0x9e8b.json -c <你的风险限制文件> --strategy Follow0x9e8b
```

## 限制

- 模拟成交按盘口估算，没有真实的排队和冲击，流动性差的小币会偏乐观。
- 他的历史成交接口只给最近 1 万笔。停机太久会接不上，这时看不清是不是新仓位的信号不做（`blind = true`）。
- 开发环境连不上 Hyperliquid。上线前只用假行情跑通过开仓和平仓，第一次启动请核对日志。
- 不支持回测：信号来自他的成交，框架的回测没有这份数据。
