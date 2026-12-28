# Foresight 私有运行与恢复手册

适用于项目根目录下的 Windows 个人部署。以下命令使用 PowerShell。已有生产库时从“日常使用”开始。首次安装、迁移与灾难恢复各有不同入口。

## 日常使用

```powershell
Set-Location -LiteralPath 'D:\code\Foresight'
$python = '.\.venv\Scripts\python.exe'
$lab = '.\.venv\Scripts\foresight-lab.exe'
& $python -I -X utf8 scripts/resident.py status
& $lab health
& $lab audit
& $lab research-check
& $lab report --cohort benchmark --horizon 7d
& $lab report --cohort benchmark --horizon first --reference market
& $lab checkpoints --horizon 7d
& $lab feasibility
& $lab ablations
& $lab challengers
& $lab delivery
& $lab reviews
& $lab triage
& $lab connections
& $lab calendar-status
```

* 双击 `open_foresight.bat` 或运行 `.\foresight.ps1`。输入 `/quit` 退出。单次提问可用 `.\foresight.ps1 --json -p '最近有哪些供应链判断发生变化？'`。工具只允许明确列出的操作，写入需逐次授权。[详细用法](pi-v2.md)
* 双击 `open_dashboard.bat`。启动器检查服务身份，优先使用 `data/nextgen/dashboard.port` 记录的端口。在本机该地址是 [Foresight 私有看板](http://127.0.0.1:18765/)。不要把这个页面、模型端点或数据库暴露到公网。
* 看板默认以七天提前量检验。首次签发、30 天、7 天、1 天和最终截面各自切换。每个队列的覆盖率只解释该队列。系统健康页的签发覆盖率涵盖尚未揭晓的问题，两者不宜比较。
* 看板“前瞻战绩”中的未决题进度列出各批次最近和即将到达的签发截面。命令 `checkpoints --horizon 30d`、`7d`、`1d` 可逐题检查。先看 `locked` 判断能否继续签发该截面的预测，再看 `status` 和 `holds`。已过截面且 `missing` 的题不能再补。辅助对照为 `null` 表示该题不在这项检验的范围内。对照齐全仍须等待独立结果和实际公开时间。
* 页面在前台每分钟检查一次重要提醒，回到标签页会立即检查。点击“查看提醒”打开运行状态和告警记录。“收起”仅收起本页当前提醒。连续两次读取失败会提示连接中断。页面关闭或电脑休眠后，重新打开“运行状态”查看记录。
* 查询单题时可用 `& $lab detail q_feaef96b6679297e14c3ca60`。从输出取 `freeze_id`，用 `& $lab replay batch_27e85285d5e3dbcb97cc2314` 复查失业率题 2026-12-27 12:06 UTC 这一轮。新安装的空账本没有这些编号。
* 私人日报写到 `data/nextgen/reports/YYYY-MM-DD.md` 和 `data/nextgen/daily-brief.md`，按 UTC 回顾最近 24 小时。系统定期生成并在正式揭晓后刷新。每题只列本期最新有效签发，隔离批次另列。揭晓按题汇总，并提示此前检查、重试耗尽和补偿。模型拒答说明不作为已核实事实。当前没有外部发信或下单功能。
* 每周先查看 `triage` 或看板“人工复核”。它把同题多次检查归在一起，最多先列 5 道建议人工处理的问题。优先核对正式争议和缺少有效检查的逾期题，再看旧档冲突。自动跟踪和参考线索分别列出。旧题可用 `& $lab detail legacy-69` 查看旧标签和原分数的差异。旧题没有新协议复核编号，不能通过注记生成真值。
* `connections` 只读展示仍有效的关联。常规假设核查也会同步关系。需要立即在本机按已留存的材料重新核对时，可用 `& $lab sync-connections`。它只追加可核对的关系及其来源和时间范围，不改变原预测或得分。相同依据重跑不重复追加。

年度检验使用 [七天样本与时钟检查](feasibility-v2.md)。`feasibility` 显示实际事件缺口和提前公开风险，也给出固定改善幅度下的数学边界。条件算例不能计入当前成绩。

## 从另一台电脑查看

让私有主机继续独立运行。个人电脑使用[只读终端](pi-install-v2.md#从个人电脑读取常在线主机)，通过已有的 SSH 回环转发访问看板。用主机 `reader-id` 的 32 位标识锁定目标，个人电脑无需持有生产数据库连接串。不要在个人电脑重复启用调度。连接故障时先核对 SSH 与端口，再核对主机、账本和版本。停止转发不会停止主机。

## 旧档核查进度和每月人工时间

只有主机所有者在本地执行本节命令。pi 和看板可查看待办，不能代替你确认旧档。旧题没有正式复核编号。使用 `triage` 列出的冲突题号代替这个例子中的 `legacy-69`。

```powershell
$item = & $lab legacy-review legacy-69 | ConvertFrom-Json
if (-not $item.ok -or -not $item.result.ticket) { throw '请先核对旧档版本和原件' }
$item.result | ConvertTo-Json -Depth 10
```

核对导入版本、旧评分、旧标签和市场对照。实际核查完该版本后才执行下一行。确认不会解决冲突，也不会把旧标签转入正式评分。原始复核列表继续列出这道题。

```powershell
& $lab legacy-review legacy-69 --checked $item.result.ticket
```

重新运行 `legacy-review` 可见处理时间和新的 `ticket`。需要把误确认的题放回待办时，用新回执执行 `--reopen`。后续证据或状态有实质变化会重新提示。连续相同的轮询不重复提醒。旧窗口打开的过期回执不能确认新材料。恢复后若没有旧档审计目录，先核对原始备份，缺失时不允许确认。

维护时间可选填。只读查询本月时，未填报的分钟数保持为空。结束检查后如需留账，填入本月**累计**的实际人工分钟数，包含人工巡检、核查和恢复。不计后台运行时间。

```powershell
$month = & $lab maintenance | ConvertFrom-Json
$month.result
if (-not $month.ok) { throw '请先核对维护记录' }
$minutes = Read-Host '本月已投入的人工分钟总数'
& $lab maintenance --month $month.result.month --minutes $minutes --ticket $month.result.ticket
```

月份按 UTC 归属，可用 `--month YYYY-MM` 查看往月。填错后重新读取回执，追加正确总数。保留每次记录，只用当时已经提交的最近版本统计。120 分钟是维护目标，单次填报不能证明长期达标。

## 日常检查和异常处理

| 现象 | 先查什么 | 如何处理 |
|---|---|---|
| 正常运行但 `health` 返回非零 | `details`、最后成功时间、来源时间、三类回执及未处理告警 | 先判断是上游、主循环、独立核验还是看板本身。保留原告警至问题核实 |
| 只有 BLS 日历报错 | `calendar-status` 的 `sources`、`unknown` 和 `review_questions` | 已核对的 2027 参考表只能在明确的 403 且无冲突时启用。未列出发布日期不能当成日期相符，禁止自动更改原截止。详见[日历](calendars-v2.md)与[日期核对](calendar-crosscheck-v2.md) |
| 某题没有概率 | `detail` 中的最近研究、拒答和排除原因 | 证据或可比样本不足时保留拒答。仍继续观察该题。0.5 替代值只在相应服务评分中使用 |
| 研究时钟警告 | `research-check` 的 `request_clocks` | `prompt_early` 表示请求声明过早，但核对的资料在回执和最终截止前取得。`late` 和 `unconfirmed` 需复核调用和原件。缺失的读取不得补写 |
| 有正式预测但无市场对照 | 查看同一冻结编号的 `quote_issue` 和原任务状态 | 口径、时间或双边报价不合格时不融合。旧任务只有通用原因时无法从后来价格复原。已拒绝的配对不得再次抽取 |
| 发行预测随等待时间变化 | 查看两次签发的 `duration_change` 与原始间隔 | 只有历史、模型、校准、窗口终点均可比时才作等待时间解释。停报证据另列，不将其视为早前预测已知的资料 |
| 同一任务反复失败 | `health` 的 `jobs`，数据库 `job_log` 及 `host-worker.log` | 先排除离线、限流、模型服务或磁盘问题。最终失败后用 `& $lab compensate $jobId` 补偿。复用原幂等键，未过期才能签发新判断 |
| 无新数据或看板打不开 | `supervisor.json`、`worker.json`、`verifier-cycle.json`、`web.json` 和 `watchdog.json` | 查最近有效时间和状态。用 `resident.py ensure` 唤醒已启用实例。遇端口冲突使用项目启动器，保留其他进程 |
| 官方结论冲突 | 完整规则、原始证据、前后版、时间区间、首发与修订、关联题 | 标记复核。不要把人工猜测、模型回答或市场报价填为真值。无法排除矛盾时继续隔离。旧协议问题单列处理 |
| 任务完成但磁盘持续增长 | `rotation_skipped`、`stale_exports`、导出目录磁盘余量、专库日志 | 先处理轮转权限、损坏包或空间不足。手工导出、无凭据历史文件及恢复演练目录不受自动清理管理 |
| 费用不明 | `spent_micro`、`uncertain_micro`、`blocked`、`recovery_blocked` | 缺回执按保留金额占用。不可手动降低历史用量。用供应方账单核查，流程见[计费手册](metering-v2.md) |

```powershell
& $python -I -X utf8 scripts/private_postgres.py status
& $python -I -X utf8 scripts/resident.py ensure
& $python -I -X utf8 scripts/resident.py status
Get-Content -LiteralPath data/nextgen/host.log -Tail 12
Get-Content -LiteralPath data/nextgen/heartbeat.json -Raw -Encoding utf8
Get-Content -LiteralPath data/nextgen/host-watchdog.log -Tail 2
py -3.13 -I -S -X utf8 scripts/watchdog.py --json
```

巡检退出 0 表示启用的检查通过，1 表示发现异常，2 表示参数或告警写入有问题。返回 1 时仍需检查具体原因。独立巡检会产生本机文件告警，不能在同一台机器完全断电时发出消息。异机巡检可读取已有受保护的只读共享心跳或内部 HTTPS 地址，见[巡检说明](ops-v2.md)。本次没有配置异机或云端凭证。

`resident.py status` 的顶层布尔字段表示各项健康条件是否满足。出现 `worker=false` 时看 `worker_receipt_ok` 与 `issues`。例如主循环刚执行成功，但两个日历源不可用，整体仍会降级。看板已经响应但返回降级与进程失联有不同的说明。进程恢复后，等候原租约到期和自动补偿，再看失败队列。首次研究已经存在费用预留且没有终态回执时，系统不会自动复制这次请求，先进行费用核对。

建议每周检查日历、积压与最新备份，每月隔离恢复并核对额度、磁盘、来源许可与软件版本。日常维护以每月两小时内为设计目标。上游规则变化、公开资料撤回和疑难复核需要额外人工时间，尚无长期工时记录。

## 暂停、恢复和版本切换

```powershell
& $python -I -X utf8 scripts/resident.py stop
Get-Content -LiteralPath data/nextgen/supervisor.json
Get-Content -LiteralPath data/nextgen/worker.json
Get-Content -LiteralPath data/nextgen/verifier.json
```

`stop` 写入暂停标记，停止新派发。允许在途任务结束，随后宿主释放互斥。等待 `running=false`、任务结束和原宿主进程退出，再做独占操作。它不会删除已有协议标记或数据库，也不会强行停掉其他程序。业务写入仍应避免手动并发执行。发布或恢复以后再启动。

```powershell
& $python -I -X utf8 scripts/resident.py enable
& $python -I -X utf8 scripts/resident.py status
```

本机使用按版本并存的可执行目录。构建和选择分开执行。先读取构建输出的版本号，校验全包清单并核对 `doctor`、账本与报告。早期没有旁车清单的包不能重新选入。详见[版本切换](runtime-switch-v2.md)。

```powershell
.\scripts\build-runtime.ps1
$version = Read-Host '输入本次构建的 UTC 版本号'
& $python -I -S -B -X utf8 scripts/switch_runtime.py --verify $version
if ($LASTEXITCODE) { throw '发布清单不一致' }
$exe = ".\data\nextgen\releases\$version\ForesightLab\ForesightLab.exe"
& $exe doctor
if ($LASTEXITCODE) { throw '运行包自检失败' }
& $exe lab check
if ($LASTEXITCODE) { throw '账本校验失败' }
& $exe lab audit
if ($LASTEXITCODE) { throw '签发和揭晓审计失败' }
& $exe lab report --horizon first
if ($LASTEXITCODE) { throw '报告复算失败' }
& $exe lab challengers
if ($LASTEXITCODE) { throw '候选协议或原始材料核验失败' }
& $python -I -X utf8 scripts/switch_runtime.py $version
```

`switch_runtime.py rollback` 选择上一个通过校验的程序。`switch_runtime.py source` 选择项目虚拟环境。运行中切换在下一次派发时生效，正在运行的任务保留原版本。更新 `supervisor.mjs` 本身时要按前述步骤暂停并重新启用。版本选择只改程序，不改变历史数据。发生协议或表结构变化时，先在隔离副本确认旧程序能读取新记录，不能只靠切回程序解决不兼容。

## 备份、恢复和迁移

一次可追溯的 Windows 备份演练可这样运行。把首次生成的摘要另存在受信任的位置，真正恢复时与该记录比对。

```powershell
$receipt = & $lab backup | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$receipt.ok) { throw '备份失败' }
$archive = $receipt.result.archive
$pin = $receipt.result.sha256
& $lab verify $archive --sha256 $pin
if ($LASTEXITCODE -ne 0) { throw '备份校验未通过' }
$target = Join-Path 'data\nextgen\verify' ("restore-" + [guid]::NewGuid())
& $lab restore $archive --target $target --sha256 $pin
if ($LASTEXITCODE -ne 0) { throw '恢复失败，保留现场' }
& $lab --home $target check
& $lab --home $target audit
```

此处恢复到全新的 SQLite 目录。`--home` 不使用环境里继承的数据库地址，但会读取所选目录自己的私有数据库配置。不要将它指向一个运行中的账本。恢复至 PostgreSQL 时必须使用新的专库和专用配置，操作及切换前后的增量核对见[恢复规程](recovery-v2.md)。

每月检查日常备份能否恢复时，优先验证最近一次成功的**自动备份**。下面的命令只读生产账本和已发布的 ZIP，用独立校验回执核对文件，再还原到新 SQLite 目录与同一专用集群中的新 PostgreSQL 演练库。它会保留这些材料，运行前检查磁盘余量。

```powershell
& $python -I -X utf8 scripts/verify_recovery.py --latest-scheduled --private-postgres
if ($LASTEXITCODE -ne 0) { throw '自动备份未能通过恢复演练，保留故障现场' }
```

只需验证 SQLite 时省略 `--private-postgres`。该选项只适用于本项目初始化的 Windows 私有集群。省略 `--latest-scheduled` 会从当前账本新建一次演练快照，可用于发布前检查。两个选项的组合互相独立。自动备份不存在、校验回执缺失、文件被换过或源库不符时，命令失败。先查原任务和备份目录，不要用另存的新文件代替故障包。即使演练成功，也要在健康页确认最新快照时间以及后续任务有无失败。

演练结果保存在 `data/nextgen/verify/recovery-…/report.json`。先看 `created_at` 对应的实际快照时间和 `billing_locked`，再比较各后端的 `replay_digest`。若已开启软件交付观察，另检查 `delivery` 中的日历、模型、逐题摘要、已签发数量和独立评分进度。恢复时按归档时钟重放，不拿演练所在日期判断当时是否漏签。已核验、尚未完成独立计分的条目保留在 `awaiting_assessment`。未登记的空库不会在演练中自动登记。

备份包含私有研究资料，需要受到与生产库同等级别的保护。密码、运行密钥、外部账户和模型文件单独管理。默认本机备份不能抵御同盘损坏。`FORESIGHT_BACKUP_DIR` 可设置为所有者已授权、独立保护的本地备份卷。本次没有擅自复制到其他卷或云存储。

迁移时，旧库逐表导出并保留原件。旧问题只进入复核与跟踪。重新预测须从真实新签发时刻开始。不要把旧校准参数、CSV 中的模型判断或旧得分直接合并进新库。`foresight-lab init` 会验证已知迁移链，拒绝未知或被改写的迁移。

## 全新机器

1. 在 Windows x64 准备 Python 3.12 或 3.13、uv、Node.js 22.19 以上和 npm。使用[终端安装](pi-install-v2.md)构建本地 pi。只装终端时使用独立空 SQLite。正式常驻部署的 PostgreSQL 应在创建首个应用账本前就绪。
2. 从已批准的离线包或固定官方下载源安装运行时，核验命令及模型初始化见[Windows 运行时](runtime-v2.md)。在全新数据根运行 `scripts/private_postgres.py init`，随后从项目根运行 `foresight-lab init`。已有专库用 `start` 或 `status`。
3. 以项目根为工作目录检查配置。个人生产默认连接本机模型。宏观原始数据需要所有者已有的 FRED 访问授权。`FORESIGHT_PROVIDER=none` 可关闭研究模型，`FORESIGHT_OFFLINE=true` 用于离线检查。更改环境后重新启动宿主，让工作进程继承新设置。
4. 运行 `foresight-lab check` 后用 `foresight-lab cycle --existing --limit 10 --seconds 180` 做首次基础检查，随后检查心跳和告警。`--existing` 禁止新增选题，仍会处理既有任务。只有确认使用正确账本、数据源和预算之后才启用常驻宿主。原任务 XML 和用户权限由系统所有者管理。
5. Linux 的服务单元、零预算默认值、安装、升级和回滚另见[Linux 手册](linux-v2.md)。该包适用于已有专用 PostgreSQL 与 systemd 的私有主机。首次部署默认保持服务停止。不要同时让两台主机独立生产同一条战绩。

## 成本和权限

日上限由 `FORESIGHT_DAILY_CNY` 控制，月上限由 `FORESIGHT_MONTHLY_CNY` 控制。默认值分别为 2 和 20 元，整型微元预留，默认给既有题跟踪保留四分之一额度。将上限设为 0 可禁止经该账本申请新的付费额度。机器电耗、存储、第三方账户其他应用以及网络成本不在此上限中。当前交互入口只允许本机模型。新建题与人工触发复查均不具备独立评测资格。

出错时优先保留原始日志和证据。排障材料只应提供去敏后的错误类别、题号、时间与批次，不要复制 `.env`、`private`、完整模型请求或未公开研究资料。
