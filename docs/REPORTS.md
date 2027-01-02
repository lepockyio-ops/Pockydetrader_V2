# 机构周报（v2.59，v2.109 改为原文直接入库）

付费机构周报放进 Google Drive 指定文件夹，服务器**每周扫描一次**（用户决定 2026-12-20）。程序把新报告转成文字存好，快照需要时按标的截取相关段落，原样交给观察员。

**中间不再经过 LLM 整理**（用户决定 2027-01-02）。v2.108 及以前有一个研究 agent（`s03-reports`）先把报告整理成记录，机构评分也靠这些记录。两者都已停用：旧的研究库文件 `~/.local/state/s03/research.sqlite` 留在原处，不再读写。

周报没有任何交易权限：本模块不连交易引擎、白名单代理或交易所，所有输出都标 `executable=false`。

## 谁能碰什么

| 部分 | 运行账号 | 能读写 | 读不到 |
|---|---|---|---|
| 扫描下载 `s03ft reports fetch` | 专用系统用户 `s03reports` | Google 令牌、`/var/lib/s03-reports`（原件、文件库） | 交易数据、agent 主目录 |
| 截取 `reports.excerpts`（做快照时调用） | 你的 Hermes 账号 | 只读文件库 | 令牌 |
| 观察员 `s03-observer` | 你的 Hermes 账号，**没有任何工具** | 只看到快照里的摘录 | 令牌、文件、命令、网络 |

令牌用你个人 Google 账号授权，只申请 `drive.readonly`（只读）。这个权限本身能读你整个 Drive，程序只查询你指定的那一个文件夹；令牌文件只有 `s03reports` 能读。
付费报告能否自动处理、能否传给外部模型，请你自己核对订阅条款。原件和文字都只在你的服务器上，不提交到仓库。

## 第一次设置（都由你本人做，agent 不经手）

1. 在 Google Cloud Console 建一个项目，启用 Google Drive API，建 OAuth 客户端（类型选“桌面应用”），下载客户端 JSON。
2. 在有浏览器的电脑上（装好本仓库）运行：
   ```bash
   s03ft reports auth --client-secret client_secret.json --out gdrive-token.json
   ```
   浏览器打开它打印的地址，用存放周报的账号授权。只在服务器上操作时，可以先 `ssh -L 8765:127.0.0.1:8765 <服务器>` 再在服务器上运行。
3. 把令牌放到服务器：`sudo install -o s03reports -g s03reports -m 0600 gdrive-token.json /etc/s03/gdrive-token.json`，然后删掉本地副本。
4. 编辑 `/etc/s03/reports.env`，填 `S03_GDRIVE_FOLDER_ID`（浏览器打开文件夹，地址栏 `folders/` 后面那一串）。
5. 先手动跑一次：`sudo systemctl start s03-reports-fetch.service`，看 `journalctl -u s03-reports-fetch`。
6. 没问题再启用每周扫描：`sudo s03-modules on research`（周六 01:00 UTC 是示例值，可以改 timer）。

## 什么时候接入

8 周实测（2027-01-04 至 03-01）按时开始，**期间不接周报**，中途加入会让前后不能比较（用户决定 2027-01-02）。在 2027-03-01 之前 `s03-modules on` 会把扫描定时器关掉。之后按这个顺序：

1. 更新主程序到 v2.109 或更新（`sudo bash deploy/install.sh`），安装脚本会自动打开扫描。
2. 把 `/etc/s03/plan.env` 里的 `S03_PLAN_SOURCES` 改成 `market derivs research`。
3. 已经登记的前向实验绑定旧的提示词版本，要在新周期重新登记，见 [FORWARD](FORWARD.md)。

## 每周发生什么

`s03-reports-fetch` 列出文件夹里的 PDF、Word 和 Google 文档，只下载没见过的版本。Google 文档直接导出成纯文字，没有页码。同一文件修改后算新版本，旧版本保留。
原件按 SHA-256 存在 `/var/lib/s03-reports/raw/`，同时记下**系统实际收到的时间**。扫描件等转不出文字的报告会记下原因，不会被截取。

## 怎么截取（全部是示例值，没有经过数据验证）

做快照时，对这个标的：

1. 只看**最近 14 天**、快照时刻之前已经收到的报告，按 Drive 里的修改时间取最新的 **2 份**提到它的。同一个文件有新版时只用新版。
2. 每份取**开头一段**（约 1,500 字），再取提到这个标的的地方，前 250 字、后 450 字；挨得近的合成一段。
3. 两份合计不超过 **12,000 字**。放不下时先留提到次数多的段落，并写明“提到几处、给出几处”。

标的按代码和常用名识别（`BTC`、`Bitcoin`、`比特币`）。`SOL` 不会认成 `solid`，`WBTC` 不会认成 `BTC`；和英文单词相同的代码（如 `NEAR`）只认大写。不常见的别名可能漏掉。

## 怎么用

观察员对每份报告写采纳、否决或只记录。采纳和否决必须逐字引用摘录里的一句话，程序核对引文确实在摘录里，对不上整个判断作废。只凭周报不能给出方向。见 [SYNTHESIS](SYNTHESIS.md)。

## 查询

```bash
s03ft reports list                                   # 已入库的报告
s03ft reports show --doc <SHA-256>                   # 一份报告的全文
s03ft reports excerpt --asset BTC                    # 观察员现在会看到的摘录
s03ft reports excerpt --asset BTC --time 2026-12-20T00:00:00Z   # 某一时刻会看到的摘录
```

每份报告对交易的影响按报告统计，见 [交易归因](ATTRIBUTION.md)。
