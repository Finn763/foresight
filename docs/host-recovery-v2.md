# 宿主自恢复与磁盘增长验收

2026-12-27 已在 Windows 独立副本做故障注入，并在私有主机切换常驻版本。故障注入仅针对隔离数据。新旧部署的看板通过数据目录标识区分。

## 常驻运行

1. Windows 现有入口应一起发布 `scripts/resident.py`、`scripts/supervisor.mjs`、`scripts/watchdog.py`。保留当前工作目录、独立 Python、项目 `.venv`、`prospective-1`、`paused`、`runtime.version` 和既有命名管道互斥。新版 Node 会传入 `--check-host`，旧巡检不认识该参数。旧监管进程也不会维护新版 `web.json`。文件更新不会改变内存中正在运行的监管逻辑。
2. 对接状态时读取 `resident.py status` 的退出码和 JSON。返回 0 要求 `enabled`、`worker`、`watchdog`、`disk_ok` 全部为真。存在 `supervisor.json`、`verifier.json` 或 `web.json` 任一项时，还要求 `supervisor`、`verifier`、`web` 都为真。失败返回 1。状态查询不获取任务锁、不建状态目录。启动入口 `host` 的成功只确认互斥持有者写出了新一轮有效状态，`supervisor.json.running` 只表示本轮运行时可用。
3. 独立巡检仍支持标准库单文件、`-I -S` 和原有 [心跳协议](ops-v2.md)。本机默认目录是项目内 `data/nextgen`。监管进程传入 `--check-host` 强制核对桌面角色，同时排除巡检自身上次的退出码，防止一次故障阻止后续恢复。独立调用在发现桌面状态时还会检查巡检角色。普通两角色常驻模式只额外核对已有的主循环状态。
4. Linux 维持 [现有双检查](linux-v2.md)，由 `verify.py` 核验看板和紧急队列。使用显式 `--heartbeat` 时不探测相邻宿主文件。需要磁盘指标时，可在原巡检参数中追加 `--storage-dir /var/lib/foresight/nextgen`，传入本机数据根目录。共享心跳使用 `--heartbeat FILE --skip-deps`，远程 `--url` 不接受 `--storage-dir`。本次未修改 Linux 单元。
5. 消费 `watchdog.py --json` 时保留原有 `status`、`issues[].code` 和退出码。0 表示启用的检查通过，1 表示发现故障且已写告警，2 表示参数错误或告警写入失败。后者保留原故障并追加 `alert_write_failed`。监控应同时看退出码。盘满时本机文件可能无法留下任何新记录。依赖导入、心跳、宿主及磁盘三组探测各受 `--timeout` 限制，默认每组 10 秒，另需为写告警留时间。心跳读取超时立即报告，跳过该轮宿主和磁盘读取。

## 判定与恢复

Windows 私有专库冷启动时，两条循环只在启动数据库的短步骤共用 `cluster-start.lock`。完成后各自收取任务，慢研究不会持有核验启动锁。外部数据库地址不触碰遗留的本机专库。2026 年 12 月 27 日 20:03 UTC 从停止的独立专库同时启动两条真实进程，核验用时 5.588 秒，主循环用时 13.683 秒，两者均返回 0 且回执更新。空库业务状态仍为降级。验证完成后仅停止演练专库。

读取 `resident.py status` 时先看 `issues` 和 `worker_receipt_ok`。状态字段为假可能表示进程已完成但上游不可用。状态文件遇 Windows 短暂共享冲突时，仅重试发布已经写好的内容。重试上限后仍报告失败，不重复创建业务进程。对同一次标记故障，日志与文件发布是否成功分别记录。

| 信号 | 通过条件 | 失败表现及处理 |
| --- | --- | --- |
| 主循环 | 业务心跳和成功时间有效，主循环状态可用。宿主传入 1,200 秒心跳上限和 10,800 秒成功上限 | 心跳标成 `ok` 但关键告警、逾期、漏研究或漏核验等阻断计数非零也报 `unhealthy`。失败进程报 `worker_unhealthy` |
| 监管进程 | 30 秒内更新、PID 存活、`running=true`、无待处理的状态写入和日志故障 | `supervisor_unhealthy`。版本清单失效会写 `running=false`，独立巡检继续。下轮重新验证选中版本 |
| 紧急核验 | 进程正常，`verifier-cycle.json.finished_at` 为 UTC，距检查时刻 0 至 300 秒，含两端。允许空任务列表，非空时只接受 `resolve` 或 `quote` 的 `done`、`skipped` | `verifier_unhealthy`、`verifier_invalid`、`verifier_stale`、`verifier_failed`。锁冲突可使 `service.py` 返回 0，过期回执仍会被发现 |
| 看板 | 回环地址 `/api/health` 返回 200、`X-Foresight: private-v2` 和与本次数据目录匹配的 `X-Foresight-Instance`，JSON `status=ok`。端口、版本及 30 秒内的探测记录一致 | `web_unhealthy`。合法 `degraded` 保留服务供排查。单次探测总时限 3.5 秒，上限 64 KiB。启动超过 45 秒后连续 3 次无有效应答才终止自有 Web 子进程 |
| 巡检 | 有效执行状态或新鲜的成功退出记录 | `watchdog_unhealthy`。读取宿主或磁盘超时报 `host_timeout`，无法读取报 `host_unavailable` |

`idle` 必须有整数退出码 0，主循环和巡检记录最多 420 秒，核验最多 180 秒。`checking` 需要有效 PID、时间和非失败重试状态，主循环、核验和巡检分别最多 3,000、180、60 秒。Windows 以同步句柄零等待检查存活，POSIX 使用信号 0。PID 不能单独证明业务进展。

Node 每 5 秒检查一次。冷启动等待看板应答和首轮核验，最多 45 秒后派发巡检。失败重试使用单调时钟，Web 等待 5 秒，其他角色等待 60 秒。端口依次在 8765、18765、28765 中选择，只对明确拒绝连接的端口尝试启动。暂停会取消未完成的探测，迟到的回调不会拉起看板。在途任务仍由原进程跟踪。状态写入失败只保留每个目标的最新待写结果，恢复可写后重试。单次写入失败或终止请求报错不会释放仍在运行的子进程。

## 磁盘和报告

- `host.log`、`host-{worker,verifier,web,watchdog}.log` 和 Python 常驻模式的 `worker.log`、`watchdog.log` 由父进程分块轮转。每个新写日志最多 1 MiB，另留一份 `.1`。既有超大文件没有就地裁剪。轮转目标被占用时继续排空输出，期间可能缺失日志。Node 在 `faults` 标记，Python 在没有其他错误码时返回 125。
- 数据卷报告 `disk_free_bytes`、`disk_reserve_bytes`、`analytics_files`、`analytics_bytes`、`backups_files`、`backups_bytes`。预警线为 **1 GiB 加最大一份自动命名 ZIP 和最大一份自动命名 DuckDB 的字节数**。只统计默认目录的直接子文件，不开库、不读取包内容、不跟随导出目录链接。低于预警线报 `disk_low`。读卷失败报 `disk_unavailable`，目录异常报 `analytics_unavailable` 或 `backups_unavailable`。
- 预警线用于提前排查。导出还需要临时 SQLite、压缩包和校验空间，文件统计不能证明备份可恢复。告警按 UTC 日、故障码与心跳中具体的异常类别合并。仅数量变化仍更新同一份未确认记录，新增错误类别单独保存。保留已确认的 `.ack.md` 及历史记录。告警只写固定标签和校验过的数字。Windows 写入失败时先关闭再清理本次临时文件。

同一份文件的首次出现时间可能早于最近检出时间。看板读取当日未确认的巡检记录时优先比较文件内的 UTC 检出时间。确认按钮绑定当前告警的文件身份、标题与项目内容。期间出现不同告警或数量发生变化，确认返回 409，保留新的告警。相同告警原样重报时可以继续确认。本机调用者可先查 `GET /api/ops/alerts` 的 `latest.receipt`，由所有者确认所见内容后再传入确认请求的 `seen` 参数。这个值只用于识别告警版本，不能证明故障已经解决。

### 备份、轮转和告警

自动 ZIP 和 DuckDB 每个 UTC 日各安排一次，默认各保留 14 份。自动轮换只处理可复验、属于本源及本位置的程序托管文件。DuckDB 还要求配套回执。无回执的早期文件、手工归档、异常包和演练目录保留。失去任务租约后禁止发布和继续轮换。当前目录没有对应文件时，即使原始库当天成功导出过，恢复后的调度也会另行安排导出。

心跳报告两次成功时间、`rotation_skipped`、`stale_exports` 和 `missing_exports`。应用检查配置指定的目标文件。标准库巡检统计本机默认目录的空间，独立卷仍应自行监控。新看板列出五类进程回执，分开显示服务是否应答和业务是否健康。PG 收集日志按星期轮换，启动日志和短时突发写入仍需关注。整机宕机需要异机监测。

遇到 `active-protocol` 缺失、损坏或暂时读不到时，暂停新业务，继续巡检、重读和报告异常。只有明确的 `paused` 表示所有者要求停止。恢复标记时按原业务时间继续，不补造过期预测。详见[独立故障审查](operations-audit-v2.md)。

## 隔离复现

以下 PowerShell 片段在项目根的新终端运行。每次分配独立路径，不复用其他 pytest 目录。宿主专项使用临时脚本副本、合成回执和临时输出进程，模拟 Node 的业务子进程、网络与互斥边界。跨脚本用例由真实的独立 Python 读取测试副本。原巡检测试还使用本机临时回环端口，备份测试使用临时 SQLite。

```powershell
$cache = (Get-Item -LiteralPath .pytest_cache).FullName
$env:TMP = $env:TEMP = $env:TMPDIR = $cache
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$base = Join-Path $cache ("host-v2-" + [guid]::NewGuid().ToString('N'))
if (Test-Path -LiteralPath $base) { throw '临时路径已存在' }
$cases = @(
  'tests/nextgen/test_host_recovery.py'
  'tests/nextgen/test_ops_watchdog.py'
  'tests/nextgen/test_linux_deployment.py::test_monitor_independence_and_urgent_contract'
  'tests/nextgen/test_linux_deployment.py::test_real_watchdog_only_on_fake_heartbeat'
  'tests/nextgen/test_ops_runner.py::test_standalone_watchdog_can_still_run_if_inadvertently_wrapped'
  'tests/test_run_silent_rotation.py'
  'tests/nextgen/test_backup.py::test_rotate_only_verified_managed_archives_after_success'
)
& .venv/Scripts/python.exe -B -X utf8 -m pytest -p no:cacheprovider --basetemp=$base --tb=short @cases
```

2026-12-27 的首批隔离回归在 Windows、Python 3.13.14、Node 26.12.1 上通过 89 项。后续标记异常复验包括即时读错、控制文件损坏和迟到的探测回调。独立中文路径安装中，12:44:54 UTC 确认隔离 PostgreSQL 停机，12:45:31 宿主已自动恢复数据库，主循环和核验都返回 0。12:46:09 结束该副本。此前和其间均未中断生产专库。

13:29:37 UTC 切换生产运行包，13:29:47 新宿主接管，研究和核验分别于 13:29:49 与 13:29:48 返回 0。独立巡检于 13:29:58 发出日历异常和业务降级信号。此时 `resident.py status` 的 worker、web、watchdog 均为 false，表示未达到全健康条件。实际回执显示工作已完成、页面可访问、巡检已告警。Linux 未做实机启停。

| 合成故障 | 修复前 | 回归证据 |
| --- | --- | --- |
| 阻塞 `worker.json` 原子替换，模拟经过 130 秒 | 同一角色拉起两次 | 保持一个活动进程，恢复写入后补发最新退出结果 |
| 单次子进程输出超过 2 MiB | 实测主日志 2,097,244 字节 | 当前日志与上一份各不超过 1 MiB，末尾诊断和退出码 7 保留 |
| 收集测试后模拟等待 180 秒 | 收集时构造的未来 90 秒变为过去 90 秒，`changes9` 错误地期待告警 | 在用例执行时构造偏移。原节点和 6 个固定 UTC 跨日、时区及边界断言均通过 |
| 模拟桌面状态及 0.05 秒心跳超时 | 再次调用同一阻塞读取，布尔值进入 JSON 长度检查，出现 `TypeError` | 原 `test_timeout_of_slow_heartbeat_still_writes_local_alert` 直接通过，带宿主文件的独立副本也通过 |
