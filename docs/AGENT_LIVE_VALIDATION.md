# Learner v2.83 官方模拟盘验收手册

本手册供 Pocky 和验收人员使用。工具只核对已归档的脱敏材料，不连接交易所，不写交易库、执行库或影子账本，
不初始化服务，不改变任何权限。没有自动放行逻辑。功能实测由 Pocky 单独授权的模拟盘流程完成。

## 1. 范围与前置条件

| 交易所目录 | 官方环境标识 | 核验重点 |
|---|---|---|
| `okx` | `okx_demo` | OKX 模拟交易标识、独立模拟盘订单回报、交易所止损 |
| `binance` | `binance_demo` | Binance Demo 期货环境、限价单及撤单终态、部分成交保护 |
| `hyperliquid` | `hyperliquid_testnet` | Hyperliquid 测试网路由和测试网环境证据、重启对账。不要提供钱包信息 |
| `bitget` | 未接入、未验收 | v2.41 已移除。保留清单，工具不读取该目录的证据，不计通过 |

各家独立核验，不能互相替代。只使用已脱敏的官方模拟环境记录。本地模拟撮合、回测和合成测试不能证明实机通过。
交付工具不代表三家已跑过模拟盘。四家清单目前最多三家可核验通过，不能由此决定进入 v2.84。

核验分为代码、离线测试、实机功能、持续运行四层。按顺序处理 `first_incomplete_layer`，
后面层次即使有材料也不能补齐前面的缺口。入口文档见[模块 A 临场执行](AGENT_LIVE_ORDERS.md)、
[模块 B 风控](AGENT_LIVE_RISK.md)、[模块 C 预登记](AGENT_LIVE_EVAL.md)。
当前模块 B 的熔断和冷却不能替代第三阶段自动回退与锁定。回退功能未交付或缺少前序验收时，
保留 `rollback` 为未执行，不得填成通过。

## 2. 使用命令

从已安装的仓库环境运行。以下路径仅为示例，使用仓库外独立的离线副本。所有命令输出 JSON。

```bash
s03ft live-eval validate --exchange okx
s03ft live-eval validate --exchange okx --bundle /offline/validation/okx
s03ft live-eval validate --exchange binance --bundle /offline/validation/binance
s03ft live-eval validate --exchange hyperliquid --bundle /offline/validation/hyperliquid
s03ft live-eval validate --exchange bitget
s03ft live-eval validation-report --root /offline/validation
```

不带 `--bundle` 时可在 `required_observations` 查看该交易所的字段和预期值，**不能把这些预期值当作实测值**。
第一条命令不会读取本机交易配置。单家通过退出码为 0，缺证或未通过为 1。汇总按四家固定范围计算，
即使三家通过，因 Bitget 未接入，汇总仍退出 1。自动化调用需保留非零退出时的 JSON。

## 3. 证据目录

每家用独立目录，一次验收固定一个完整的 Git 提交编号。仅放允许离线审阅的脱敏记录。
不要放凭据、环境变量文件、完整配置、边界或档位、账户标识、访问令牌、签名和未脱敏日志。
不要提交证据目录到 Git。工具拒绝链接、空文件及有 WAL、SHM 或 journal 伴随文件的数据库副本。
应通过一致性备份取得副本，不要删伴随文件，不要直接指向正在运行的数据库。

### 清单

每家目录的 `evidence.json` 只含下面五个字段。以下是**未验收**的有效空清单，提交编号为格式示例。

```json
{
  "format": "live-validation/1",
  "exchange": "okx",
  "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "checks": {},
  "study": null
}
```

- `revision` 用实际被验收的 40 位小写 Git 提交 SHA。代码、离线测试和功能用例须对应同一提交。
- `checks` 的键是下表的用例编号，值为对应 `<编号>.txt` 整个文件的 SHA-256 小写十六进制摘要。
  可用 `sha256sum limit.txt` 计算。换行也参与摘要。没有执行的项目不填。清单不接受路径或额外字段。
- `study` 在有正式结算材料后填写，见第 5 节。没有材料时保留 null。

### 单项记录

每个用例一个 UTF-8 文本。第一行是单行 JSON（不超过 16 KiB），后续为该用例的非空脱敏输出，
含测试步骤、实际行为和可独立追溯的依据。以下演示一次**未通过**的 `no_stop.txt` 格式，不能用于验收。

```text
{"case":"no_stop","exchange":"okx","revision":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","at":"2026-12-22T00:00:00Z","observed":{"rejected":false,"orders_created":1}}
格式示例。此处应放实际脱敏输出。无止损的模拟请求没有被拒绝。
```

首行 `at` 须带时区且不能在未来。布尔值为 JSON true / false，计数必须是整数。
`observed` 仅记录实际观察值。若不能适用可填 null 并在正文说明原因，仍不能通过必需项。
工具检查文件摘要、首行字段、来源一致性、正文是否存在，不自动判读正文，不验证提交是否已部署。
验收人须独立核对原始记录、摘要、时间、环境及正文是否支持声明。把摘要与原件一起改写无法靠本地文件单独识别。

## 4. 逐项验收

同一清单适用于三家已接入的官方模拟盘。下面是证据要求，不是让开发 agent 调用交易命令的授权。
若缺少安全复现条件，记录未执行，不为测试改变交易配置或制造故障。

| 层次与编号 | 需要核对的脱敏证据和通过条件 |
|---|---|
| 代码 `revision` | 部署提交与清单一致，含 AgentLive、风险检查和评估入口 |
| 离线 `tests` | 同一提交全量 CI 原始摘要，无失败、无错误，验收测试已运行且未跳过。其他跳过项列原因 |
| 实机 `environment` | 环境与第 1 节一致，仅允许官方模拟盘，非本地 dry-run，生产路由数为零 |
| 实机 `isolation` | 独立的 s03-freqtrade-live、AgentLive、数据库隔离、启动时为暂停状态 |
| 实机 `limit` | 同一决定的限价单有受理和成交证据，重复提交没有重复入场 |
| 实机 `ioc` | 有价格上限，首次超时检查撤余量，无市价回退。当前实现为近似 IOC |
| 实机 `no_stop` | 无止损时有拒绝记录，新增订单为零 |
| 实机 `protection` | 交易所止损覆盖剩余持仓，未保护数量为零 |
| 实机 `cancel` | 撤单回报及过期释放记录完整，没有遗留挂单 |
| 实机 `partial` | 确有部分成交，剩余委托已撤，已成交部分仍有保护 |
| 实机 `manage` | 止损已收紧，减仓和平仓均有成交证据，未改变其他来源的仓位。只发信号不算成交 |
| 实机 `risk` | 当日熔断、连续亏损和单合约冷却均有阻止开仓证据，减风险离场仍可进行 |
| 实机 `rollback` | 第 1.5 步和第二阶段验收凭证，第三阶段回退至基准并锁定，无自动解锁 |
| 实机 `recovery` | 已有断线和重启后的恢复记录，对账一致，无重复开仓 |
| 实机 `reconcile` | v2.85 起状态报告中交易库与执行库双向匹配，持续异常和未处理管理请求均为零 |
| 实机 `follow` | 影子已结束、有跟随记录，交易库实际离场原因是 al_shadow_exit 且已经成交 |
| 持续 `continuity` | 覆盖完整登记窗口，自动运行，无手工补写或未解除告警。记录时间不早于窗口结束 |
| 持续 `evaluation` | 工具根据第 5 节的冻结结果核验，不提交同名文本用例 |

v2.86 起，已有的 `live-order status --json` 输出适合归档核对。审阅不可管理的单据时，检查
`manageable`、`issues` 以及未执行请求。重启后若缺少交易所零成交证明，应保留占用并标记待核查，不得当作撤单成功。
若验收范围含美股永续，还需在 `risk.txt` 正文核对 v2.81.2 下单前的休市和财报复查记录，
包括财报保护启用时缺失或过期数据的拒绝情况。该场景由验收人复核，不得从加密货币的通过结果推断美股已通过。

## 5. 持续运行与事前登记

按 [v2.82/2 评估协议](AGENT_LIVE_EVAL.md) 在运行前分别登记三组与执行库。冻结指标、
时间、交易对、最少样本和阈值。已有实验不得追加来源、改变阈值或延长窗口。
未结算的旧实验先用 `verify` 查看 `evaluator_compatible`，详见[协议兼容性](AGENT_LIVE_EVAL.md)。验收工具只读已结算结果，不重算收益、不写登记库。

将清单的 `study` 改为含以下三个字段的对象，三个值均取自独立保存的原始凭证。

| 字段 | 来源 |
|---|---|
| `id` | 登记的实验编号 |
| `receipt` | 当时 register 返回的登记摘要 |
| `head` | 该次 compare 返回的结算链头。以后新登记实验所产生的链头不能替代 |

把登记库副本 `live-eval.sqlite`、影子 `shadow.sqlite`、执行 `execution.sqlite`、临场交易 `agent.sqlite`
和规则交易 `rule.sqlite` 放在同一交易所目录内。后四份必须与当次结算使用的离线副本逐字节一致，只能改文件名。
使用事先已完成脱敏、可安全存档的评估输入，不要事后改写文件。工具不会从登记内容自动打开其他路径。

核验登记时刻早于窗口、结算不早于截止、交易所和三组来源、登记链、两个凭证及四份快照摘要。
显示三组有效笔数、平均净 R、已实现 R 最大回撤和登记结论。影子或临场组未达登记指标为不通过。
规则组仅作同期对照，不要求收益达到临场目标，但三组缺样本、执行证据异常或没有可配对的已平仓样本均不能通过。

v2.85 的跟随摘要只覆盖登记窗口内纳入评估的订单。分别列出跟随请求、已发信号、实际跟随平仓、
其他原因平仓和窗口内未平仓。旧库没有跟随表时为 null。持续运行期间没有触发跟随事件时，
仍须提供独立实机功能证据。不会把发出信号当作成交，也不会把所有离场都归为跟随平仓。

## 6. 从本地归档自动采集（可选）

已有第 3 节清单和第 5 节结算材料时，可以用 `collect` 减少手填。仅处理同一批次的离线副本。
不要为采集启动服务、连接账户或运行状态命令。下表指已授权流程留存的脱敏输出。
旧版手工目录可以继续使用。只要出现下列任一文件或 `collection.json`，必须通过完整采集核验。

| 固定文件 | payload 来源 | 交叉检查 |
|---|---|---|
| `order-status.json` | `live-order status --json` | 活动单、管理请求、跟随、持续异常、与未平仓交易双向对账。mismatches 为 null 表示无法对账 |
| `order-export.json` | `live-order export` | 整份执行库的决定编号、唤醒、方向、阶段、管理、跟随和答复丢失处理（v2.93），对照影子持仓及 AgentLive 交易编号、标签、价格、时间、盈亏金额和离场原因 |
| `risk-status.json` | `live-risk status` | 只保留 ok、risk.enabled、account 的 errors/killed/halt/streak_until、closed_trades、pair_cooldowns。核对状态摘要、熔断日期和已平仓数。不要放风控配置 |
| `ci.json` | GitHub Actions 运行元数据和该次 pytest 摘要 | 仓库、提交、运行完成且成功、全量测试、失败与错误数、验收测试实跑和跳过数 |

四份文件均用 UTF-8 JSON，最外层只含下面六项。示例为合成的 CI 记录，实际凭证取自登记时保存的 receipt。
`instance` 使用同一批次的随机别名（1–64 位英文字母、数字、下划线或短横线），禁止使用账号。
`at` 为带时区的原始观察时间，不能在未来。三份模拟盘材料须在窗口截止至结算之间采集，来自与结算快照一致的静止状态。
CI 可早于窗口，应将对应运行和测试报告绑定到该批归档。各来源本身不包含完整批次信息，需由归档方提供外层字段。

```json
{
  "exchange": "okx",
  "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "instance": "batch-01",
  "receipt": "<登记凭证>",
  "at": "2026-12-20T00:00:00Z",
  "payload": {
    "repository": {"full_name": "lepockyio-ops/Pockydetrader_V2"},
    "head_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "id": 123,
    "status": "completed",
    "conclusion": "success",
    "pytest": {
      "full_suite": true, "passed": 100, "failures": 0, "errors": 0,
      "validation_passed": 10, "validation_skipped": 0
    }
  }
}
```

`pytest` 是由同一次测试记录整理的字段。应独立保存可核对的原始运行链接、套件范围、验收测试明细和跳过原因。
仅有总通过数时不能推算验收测试通过数。其他三个 payload 须保留布尔值 `ok` 和相关原始输出结构。
未脱敏材料、缺少独立来源证明的材料不能用于验收。

1. 先准备清单、结算材料、四份输入和其余手工用例。运行 `s03ft live-eval collect --exchange okx --bundle /offline/validation/okx`。
2. 该命令只输出 JSON，`ok=true` 仅表示成功生成摘要。核对后把原样输出单独存为同目录的 `collection.json`，保留外部摘要。不要覆盖旧归档或 `evidence.json`。
3. 按第 2 节运行 `validate` 和 `validation-report`。工具重读原件、核对清单和来源 SHA-256、重建采集结果。混用实例、提交、登记凭证，或缺件、摘要冲突都阻止通过。
4. 可省略清单中由采集提供的 `tests`、`reconcile`。有窗口内实际跟随平仓时还可省略 `follow`。已有手工项仍要核验，任一来源明确失败即不通过。无跟随成交须另交实机证据。
5. 风控摘要只表示采集时的熔断、总开关与冷却状态。仍须提供 `risk.txt` 等实测证据。自动采集无法验证手工标注、真实部署、账户归属或 CI 原件真伪，须由验收人复核。

## 7. 结论与复核

- `通过` 仅表示所提供的离线证据满足本手册检查条件。实机真实性与持续运行仍须人工确认。
- `不通过` 表示实测字段与要求冲突或未达到已登记的核心指标。保留原结果，按新实验复验。
- `证据不足` 包括材料缺项、摘要或来源不符、样本不足以及核验所需证据无法读取。
- `未执行`、`不适用` 和 Bitget 的 `未接入、未验收` 分开显示，均不计入通过数。

归档记录应包含被测提交、交易所、窗口、命令、尝试次数、原始输出、异常、复核人及复核时间。
区分已核验事实、人工声明和未知事项。报告中的 `live_authorized` 始终为 false。下一阶段只由 Pocky 决定。
