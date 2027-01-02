# 机构周报研究库（v2.59，v2.72 更新）

付费机构周报放进 Google Drive 指定文件夹，服务器**每周扫描一次**（用户决定 2026-12-20），新报告转成文字后交给研究 agent 整理成结构化记录，存进研究库，供之后的综合判断（路线图 v2.60）和机构观点评分（v2.63）使用。
周报没有任何交易权限：本模块不连交易引擎、白名单代理或交易所，所有输出都标 `executable=false`。

## 谁能碰什么

| 部分 | 运行账号 | 能读写 | 读不到 |
|---|---|---|---|
| 扫描下载 `s03ft reports fetch` | 专用系统用户 `s03reports` | Google 令牌、`/var/lib/s03-reports`（原件、文件库） | 交易数据、agent 主目录 |
| 研究员 `s03-reports` | 你的 Hermes 账号，**没有任何工具** | 只看到调度者给它的一份报告文字 | 令牌、文件、命令、网络 |
| 校验入库 `s03ft reports record` | 你的 Hermes 账号 | 只读文件库，写研究库 `~/.local/state/s03/research.sqlite` | 令牌 |

令牌用你个人 Google 账号授权，只申请 `drive.readonly`（只读）。这个权限本身能读你整个 Drive，程序只查询你指定的那一个文件夹；令牌文件只有 `s03reports` 能读。
付费报告能否自动处理、能否传给外部模型，请你自己核对订阅条款。原件、文字和研究库都只在你的服务器上，不提交到仓库。

## 第一次设置（都由你本人做，agent 不经手）

1. 在 Google Cloud Console 建一个项目，启用 Google Drive API，建 OAuth 客户端（类型选“桌面应用”），下载客户端 JSON。
2. 在有浏览器的电脑上（装好本仓库）运行：
   ```bash
   s03ft reports auth --client-secret client_secret.json --out gdrive-token.json
   ```
   浏览器打开它打印的地址，用存放周报的账号授权。只在服务器上操作时，可以先 `ssh -L 8765:127.0.0.1:8765 <服务器>` 再在服务器上运行。
3. 把令牌放到服务器：`sudo install -o s03reports -g s03reports -m 0600 gdrive-token.json /etc/s03/gdrive-token.json`，然后删掉本地副本。
4. 编辑 `/etc/s03/reports.env`，填 `S03_GDRIVE_FOLDER_ID`（浏览器打开文件夹，地址栏 `folders/` 后面那一串）。
5. 先手动跑一次：`sudo systemctl start s03-reports-fetch.service`，看 `journalctl -u s03-reports-fetch -u s03-reports-extract`。
6. 没问题再启用每周扫描：`sudo s03-modules on research`（v2.107；等于 `systemctl enable --now s03-reports-fetch.timer`）（周六 01:00 UTC 是示例值，可以改 timer）。

## 每周发生什么

1. `s03-reports-fetch` 列出文件夹里的 PDF、Word 和 Google 文档，只下载没见过的版本。Google 文档从 v2.72 起直接导出成纯文字（不转 PDF，避免表格和排版让文字错位），没有页码，引文只核对是否出现在原文里；之前已按 PDF 入库的版本不变。同一文件修改后算新版本，旧版本保留。
   原件按 SHA-256 存在 `/var/lib/s03-reports/raw/`，同时记下**系统实际收到的时间**。扫描件等转不出文字的报告会记下原因，不交给研究员。
2. 成功后触发 `s03-reports-extract`：每份待处理报告交给研究员（每次最多 10 份，示例值 `S03_REPORTS_MAX`）。
3. 研究员按 [角色说明](../deploy/hermes/roles/s03-reports.md) 返回一份 JSON，`s03ft reports record` 校验通过才入库，每份报告只记一次，禁止覆盖。失败的下次再试。

## 记录格式与校验

每条要点（`items`）分成四类：可核验数据 `data`、机构观点 `opinion`、机构预测 `forecast`、具体买卖建议 `recommendation`。agent 自己的推断不进这份记录（综合判断时另外记录）。
每个标的的整体判断（`views`）记观点周期、七个维度的倾向（市场、宏观、流动性、链上、ETF 资金、衍生品、技术）、支撑阻力、失效条件和风险。原文没写的留 null 或空数组。

程序拒绝以下记录（不替 agent 修补）：

- 引文（`quote`）在原文里找不到（比对时忽略空白和全半角），或不在所写的页码上；
- 支撑、阻力价位在原文里找不到（认 `42,000`、`42000`、`42k` 等写法）；
- 字段多了或少了、倾向取值不在 bullish / bearish / neutral / mixed / null 之内、类别不在四类之内；
- 发布时间晚于收到时间一天以上、时间不带时区、JSON 有重复字段。

## 查询

```bash
s03ft reports list                                   # 已入库的报告
s03ft reports show --doc <SHA-256>                   # 一份报告的完整记录
s03ft reports asof --time 2026-12-20T00:00:00Z --asset BTC   # 某一时刻能用的机构观点
s03ft reports pending                                # 还没有记录的报告
```

`asof` 从 v2.63 起只使用在查询时已发布（若有发布时间）、已收到且已提取入库的报告。迟入库的报告不会提前出现在历史回放中。同一机构同一标的只有最新一份是 `current`，较早的标为 `superseded`；
能读懂观点周期（例如 “1-4 weeks”）的，过了周期上限标为 `expired`，读不懂的不标。查询时重新校验每条记录的哈希，被改过会报错。

用 `s03ft reports score` 对照本地日线复核观点。计分口径与独立模拟盘复盘见 [机构评分与交易归因](ATTRIBUTION.md)。
