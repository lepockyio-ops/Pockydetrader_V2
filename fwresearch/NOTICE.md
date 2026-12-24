# fwresearch — 来源与许可

本目录的部分代码移植或改写自以下项目。移植时保留了原有数学定义，改动了接口以适配本框架（逐笔 R、少标的时间序列 IC），并补充了测试。

## Vibe-Trading（MIT License）

- 仓库：https://github.com/HKUDS/Vibe-Trading
- 参考提交：`d01ea76`（2026-10-28），包版本 `vibe-trading-ai==0.1.18`
- Copyright (c) 2026 Vibe-Trading Contributors

移植内容：

| 本目录 | 上游文件 | 内容 |
|---|---|---|
| `stats.py` | `agent/backtest/validation.py` | Monte Carlo 排列检验、Bootstrap Sharpe 置信区间、滚动分段（walk-forward）一致性 |
| `stats.py` | `agent/src/quantlib/multipletesting.py` | Probabilistic / Deflated Sharpe、期望最大 Sharpe、Benjamini-Hochberg、CSCV 过拟合概率（PBO） |
| `factors/evaluate.py` | `agent/src/factors/factor_analysis_core.py`、`bench_runner.py` | 截面 Rank IC、IC 统计、alive / reversed / dead 分类阈值、不重叠的 h 期前向收益 |
| `factors/ops.py` | `agent/src/factors/base.py` | 时间序列算子的语义（NaN 传播、禁止负位移） |

v2.89 跟进上游两处修复（对照提交 `3177e15`，v0.1.21）：`d5a0c475`（无法计算时只返回错误，不给 p 值占位；权益不为正时拒绝计算）、
`26e9cb94`（离散度为 0 时 Sharpe 记为 0）。

v2.91 恢复的 `mcp_guard.py`、`vtcheck.py` 是自写代码，只调用用户另装的 `vibe-trading-ai==0.1.21`，不含上游源码。

MIT 许可全文：

```
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## 因子公式

- `factors/zoo.py` 中 `q158_*` 因子按 Microsoft Qlib 的 Alpha158 特征定义重新实现（Qlib 采用 Apache License 2.0，
  https://github.com/microsoft/qlib ，`qlib/contrib/data/handler.py` 的 `Alpha158`）。这里只复用公式定义，没有复制 Qlib 代码。
- `a101_*` 因子按 Z. Kakushadze, "101 Formulaic Alphas"（2015，arXiv:1601.00991）的公式从头实现。
- `crypto_*` 因子为本框架自写。
- v2.74 `factors/known.py`（已知因子库，用于换皮检测和候选）：
  - `alpha158_*`：Qlib Alpha158 全部 158 个特征的公式（Apache-2.0，同上；`qlib/contrib/data/loader.py` 的 `Alpha158DL`），重新实现，未复制代码。
  - `alpha101_*`：Kakushadze (2015) 的公式，收录不需要行业中性化和市值的 82 个，从头实现。
  - `haa_*`：Hyper-Alpha-Arena（Apache License 2.0，https://github.com/HammerGPT/Hyper-Alpha-Arena）
    `backend/services/factor_registry.py`、`backend/services/factor_expression_engine.py` 与
    `backend/database/migrations/insert_builtin_expression_factors.py` 列出的因子表达式，只复用公式和名称，按本框架算子重新实现；
    原实现调用的 pandas_ta 指标在 `factors/ta.py` 按公开定义重写（未复制 pandas_ta 代码，测试中仅用 pandas_ta 做数值对照）。
- v2.100 `factors/gtja191.py`、`factors/academic.py`：
  - `gtja191_*`：国泰君安证券《基于短周期价量特征的多因子选股体系——数量化专题之九十三》（2017）附录的公式，代码自写。
    研报排印有歧义处参照 Vibe-Trading（MIT，提交见 docs/RESEARCH_LAB.md）的读法，并与它的实现做过逐值对照；未复制代码。
  - `academic_*`：Carhart (1997)、George & Hwang (2004)、Frazzini & Pedersen (2014)、Amihud (2002)、Harvey & Siddique (2000)、
    Jegadeesh (1990) 的定义；`academic_corr_rewire` 的定义来自 Vibe-Trading（MIT），代码自写。

v2.92 的 `exposure.py`（同等持仓对照）和 `ideas.py` 的样本外重复使用提示是自写代码，思路参考
[claude-trading-skills](https://github.com/tradermonty/claude-trading-skills)（MIT，a9328fc）的 exposure-matched control 与 holdout protection。

v2.94 的 `entry_signal.py`（入场信号检验）是自写代码，“先单独检验入场信号”的思路参考 [jesse](https://github.com/jesse-ai/jesse)（MIT）的
rule significance testing；持有时间、对照和随机检验的做法不同。

## 不包含的内容

Vibe-Trading 的大模型 agent、数据加载器、交易连接器、回测引擎都**没有**复制进来。
v2.41 起也不再调用 Vibe-Trading 本体（因子库桥接、MCP 白名单代理已删除）；上面列出的移植代码保留。
