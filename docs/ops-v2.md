# Foresight 运行巡检与旧入口兼容

## 值守方式

新队列负责写心跳。独立巡检每次只读一次心跳，必要时另起进程验证主环境，输出本机告警后退出。它不申请轮次锁，不开业务库，不读取项目配置，不发外部通知。监控进程和私有服务放在同一台机器时，停电或整机停机期间无法产生本机告警。另机巡检应使用不同主机、独立解释器、独立触发源和本机可写的告警目录。

本机检查可以直接从项目根运行。这里的 `py -3.13` 是独立安装的 Python，部署时也可以换成独立解释器的绝对路径。

```powershell
py -3.13 -I -S -X utf8 scripts/watchdog.py --json
```

另一台机器只需复制 `scripts/watchdog.py`。下列两种方式任选其一。地址和路径为示例，使用已有的私有 HTTPS 服务或只读共享目录。服务端只需返回心跳 JSON，禁止公开项目目录、数据库或其他文件。

```powershell
py -3.13 -I -S -X utf8 .\watchdog.py --url https://foresight.internal/heartbeat.json --alert-dir .\alerts --json
py -3.13 -I -S -X utf8 .\watchdog.py --heartbeat '\\foresight\health\heartbeat.json' --skip-deps --alert-dir .\alerts --json
```

- `--url` 使用系统 TLS 验证，禁止重定向、URL 内凭证和查询串。HTTP 仅允许本机回环测试。默认略过监控机的主环境检查。共享盘探测需要显式加 `--skip-deps`。
- 读取、DNS 和慢速响应共用一次 `--timeout`，默认 10 秒。主环境导入单独使用同样的时限。两项均执行时应给进程至少两倍时限，另留磁盘写入余量。
- 本机默认使用项目 `.venv/Scripts/python.exe`，非 Windows 使用 `.venv/bin/python`。可用 `--python` 指定被检解释器。子进程实际导入项目和依赖，包括 `pydantic_settings`、`httpx`、`duckdb`、`psycopg`。空环境、损坏的原生扩展、超时和异常退出均告警。探测不会联网安装依赖或修改环境。
- 主环境正常时建议配合 30 分钟的心跳周期，每 5 分钟从独立位置检查。默认心跳容忍两次漏报并预留 15 分钟，实际检出还要加一次巡检间隔和探测耗时。服务另有运行周期时调整阈值。

## 心跳契约

默认路径为项目根下的 `data/nextgen/heartbeat.json`。由运行进程写入临时文件，关闭后在同一文件系统原子替换。时间必须是实际发生的 UTC 时间。以下为格式示例，不能用固定值充当活性证明。

```json
{
  "updated_at": "2026-12-27T06:30:00Z",
  "last_success_at": "2026-12-27T06:20:00+00:00",
  "status": "ok",
  "failed_jobs": 0,
  "details": {"dependencies_ok": true}
}
```

| 字段 | 判定 |
| --- | --- |
| `updated_at` | UTC ISO 时间。超过 `--max-age-seconds` 默认 4500 秒判为停摆，超前超过 60 秒报时钟异常 |
| `last_success_at` | 最近一次业务成功的 UTC ISO 时间。空值表示尚无成功，超过 `--max-success-age-seconds` 默认 93600 秒告警。不得晚于 `updated_at`，空转和失败不能刷新它 |
| `status` | 接受 `ok`、`healthy`、`running`、`success`、`idle`，忽略大小写。其他状态告警 |
| `failed_jobs` | 非负整数。大于 0 即告警，应反映待处置的失败任务数 |
| `details` | 对象。可附布尔值 `dependencies_ok`，为假时即使心跳还在更新也会告警。不要写入密钥、提示词、原始异常或私人数据 |

上限为 64 KiB，UTF-8 编码。重复字段、无时区时间、非 UTC 偏移、负任务数和截断 JSON 都算错误。心跳只说明被监控进程报告的状态。部署到另一台机器时，还应让主机把本地依赖检查结果写入 `details.dependencies_ok`，或在主机单独执行导入探测。

带 `--json` 时 stdout 提供 `checked_at`、`status`、`dependencies` 和 `issues`。每个异常含稳定的 `code` 和中文 `message`。心跳有效时另有 `age_seconds`、`success_age_seconds`、`failed_jobs`。原始内容和 URL 不进入告警。未设置 `--json` 时故障写 stderr。

| 退出码 | 含义与排查顺序 |
| --- | --- |
| 0 | 本次启用的检查通过。远端默认 `dependencies=skipped`，不能据此确认监控机的业务环境可用 |
| 1 | 已发现故障并写入告警。先查 `python_missing`、`dependency_failed`、`dependency_timeout`，再查 `heartbeat_missing`、`heartbeat_unreachable`、`heartbeat_timeout`、`heartbeat_invalid`、`heartbeat_stale`、`clock_skew`。心跳新鲜时继续查 `no_success`、`success_stale`、`unhealthy`、`failed_jobs` |
| 2 | 命令参数错误或 `alert_write_failed`。先查本机目录权限、磁盘空间和独立巡检本身的 stdout、stderr |

单独执行脚本时，默认告警目录为 `data/alerts`。部署后的 Windows 常驻宿主指定 `data/nextgen/alerts`。同一 UTC 日按故障类型和具体异常类别合并，文件名通常为 `alert-YYYYMMDD-HHMMSS-watchdog-签名.md`。处理同秒复发时会附加独立标识，保留原有 `.ack.md` 文件。看板以记录中最近的 UTC 检出时间决定当日巡检告警的顺序。独立脚本不删除历史告警，旧巡检保留原有 30 日清理规则。没有向公网发送任何消息。

确认只针对所见的版本，不会解除未修复的故障，也不影响评分。若提示告警发生变化，返回看板重新查看。API 返回的 `latest.receipt` 标识本次显示的条目。确认接口必须带上匹配的 `seen` 参数，巡检记录更新为不同内容时返回 409，写入失败时返回 503。

## 旧入口

**启用新协议后，旧生产写路径已停用。** 旧计划任务仍可唤醒新宿主或独立巡检。2026-12-27 12:00 UTC 实际观察到旧 PMFetch 入口走新巡检，返回 1 对应两张 BLS 日历异常。旧协议逻辑仅保留作兼容和隔离回归。下列说明描述其原有行为和接口，不要据此另开生产写入口。原来依靠模型判断的结果不具备新协议评分资格。

- `scripts/run_silent.py target.py [log] [args...]` 以项目根解释相对路径。基础 `pythonw.exe` 只启动子进程。业务使用项目解释器、`-I -X utf8 -u` 和 Windows 无窗口标志，校验 `sys.prefix`，保留参数、退出码、1 MiB 日志轮转和 UTF-8。环境损坏时明确失败，避免猜测其他 Python 或重复执行写操作。独立 watchdog 推荐直接由基础 Python 启动。
- `scripts/agent_common.run_agent` 仍返回五元组 `(rc, tools, failures, text, events)`。进程失败保留原码，环境故障为 -1，超时 -2，执行证据不完整为 -3。校验每个工具的开始和结束事件、唯一调用 ID、非空结果、错误信封、最终 assistant 正常停止和 `agent_end`。错误诊断不复制原始 stderr。超时后先查写操作是否已经完成。
- `scripts/agent_daily.py` 只允许 `health`、`events`、`questions`、`autopick`。四项必须都有成功证据。健康检查可返回服务异常，空题池和空事件列表也是合法结果。选题要求 `dry_run=false`、四题配额、一次调用、脚本退出 0 和完成标记。配额耗尽可正常结束。使用 `--dry-run` 仅预览提示词。真实运行和 `scripts/agent_smoke.py` 可能计费。权限冒烟要求真实拦截记录，模型未尝试调用不能通过。
- `scripts/daily.py --db PATH` 与 `scripts/evolve.py [predict|resolve|all] --db PATH` 共用 `predict_round` 和 `predictor.ops.legacy.run_legacy`。兼容原 `_predict_safely` 两种签名、`predict_round(..., sources=...)`、`resolve_round`、`write_scoreboard` 和 `write_weekly_review`。存量题失败计入 `skipped`，新增题失败单列 `families_skipped`。有待预测题却全部失败时写 `round_failed` 并退出 1。`all` 中预测异常仍尝试揭晓，整体保留失败状态。
- `evolve.lock`、清单、用量日志和快照都跟随旧库目录。内核锁文件 `evolve.lock.guard` 允许长期存在，进程退出后操作系统自动释放锁。`evolve.lock` 保持原 `pid|unix_ts` 格式。等待使用单调时钟，超时非零退出。不要手工删除正在使用的锁文件。
- `scripts/health_check.py --db PATH --no-probe --no-notify` 只读检查已有 DuckDB。默认探针可能调用计费模型并查询旧计划任务，隔离诊断务必保留 `--no-probe`。缺库不会建空库，依赖异常、锁超时、探针失败、预测缺口和 24 小时执行错误写入数据库同级的 `alerts`。等待数据窗口或证据不足保留未决。旧库的无时区字段按北京时间解释，所有新运行时刻和心跳使用 UTC。

### 任务退出与恢复

主进程通过账本回执确认完成。即使子进程返回 0，没有同一租约的有效回执也会进入失败处理。外部错误输出不会被作为业务证据。工作进程捕获的启动与提交故障仅以固定类别返回，主进程不收集原始标准输出或错误输出，防止参数、凭据或请求正文出现在异常报告。

| 工作进程退出码 | 说明 |
|---:|---|
| 1 | 业务失败或没有进一步分类的异常，先查同一任务回执和重试日志 |
| 2、3 | 参数或后端不匹配、租约失效 |
| 64、65 | 配置无效、依赖加载失败 |
| 66、67、68 | 内存分配失败、数据库访问失败、账本完整性检查失败 |
| 69、70、71 | 权限不足、操作系统调用失败、未处理异常 |

这些是单项工作进程的退出码。巡检返回 1 表示发现异常并报告。2026-12-28 01:35:01 UTC 的原有 `Foresight-Health` 入口就返回了 1。对应告警包含两项官方日历未更新、上次巡检告警和看板响应降级。后续巡检显示依赖正常、失败任务为零，日历仍降级。另在 00:25 至 00:44 之间记录过一次导入超时和重试期间的主循环告警，均保留在原日志。

## 故障回归

在 Windows PowerShell 项目根运行，临时路径使用单独的随机目录。以下测试使用隔离库和本机回环，不调度真实任务，不运行付费模型。

```powershell
New-Item -ItemType Directory -Force -Path data/nextgen | Out-Null
$opsTests = (Get-ChildItem -LiteralPath tests/nextgen -Filter 'test_ops*.py').FullName
& .venv/Scripts/python.exe -X utf8 -m pytest --basetemp="data/nextgen/test-ops-$([guid]::NewGuid())" $opsTests tests/ops tests/test_health_check.py tests/test_alert_dedup.py tests/test_run_silent_rotation.py
```

包括空虚拟环境、依赖探测超时、心跳丢失或损坏、远程端口关闭、告警磁盘错误、同日合并和确认后复发。还覆盖 Windows 基础 `pythonw` 到真实空库揭晓和巡检的链路、进程异常退出后的接管、预测重放与部分故障。已构建本地 pi 时，测试使用固定的离线模型响应，真实调用其 `questions` 扩展两次，以临时库成功读取和缺库报错分别校验。

## 2026 年 12 月 27 日排查记录

旧日志和 DuckDB 的时间按北京时间解读。只读核查发现，最后一条旧预测写于 12 月 25 日 09:10:43，最后一次旧揭晓完成于 12 月 24 日 16:32:19。此后 `daily.log`、`evolve.log`、`health.log` 出现 `pydantic_settings` 导入失败，`backup.log` 缺少 `duckdb`，`autopick.log` 与 `pm-resolve.log` 缺少 `httpx`。12 月 27 日 08:20 的 `agent-daily.log` 同时记录了零工具和空输出。旧的 JSON 模式允许进程成功退出，扩展的只读调用还可能把 Python 异常包装在正常返回的 JSON 内。原始日志不足以断定空输出的上游原因。

恢复虚拟环境后，独立巡检于 07:02 UTC 在实际项目目录验证了所有导入。该时刻默认心跳尚未生成，返回 1 和 `heartbeat_missing`，仅在测试临时目录写入告警。这个结果是切换前的一次观测。启用新队列后，应从独立位置复核最新心跳和实际业务成功时间。旧巡检的告警写入失败同样返回 2，供外层区分。

新宿主按约两分钟一次主循环、一分钟一次紧急核验、三分钟一次独立巡检运行。应用显式传入 `--check-host`、1200 秒心跳阈值及 10800 秒业务成功阈值，本机告警在 `data/nextgen/alerts`。13:29:58 UTC 的真实检查确认依赖齐全，主循环和独立核验均已成功。巡检保留 BLS 两张日历的异常，页面可响应但业务仍降级。

`verification_attempt` 按每次核验记录来源是否合格。判定内容去重后，正常等待收录的同一判据仍有独立的核查时钟。到期超过 24 小时的题中，`missing_settlements` 表示近期没有核验尝试，`invalid_settlements` 表示近期尝试都没有合格的来源证据。冲突题另进入[复核队列](owner-review-v2.md)。主心跳还区分首次空库、来源时钟异常、超过 26 小时未访问一手来源、业务长时间停顿以及本地导出缺失。不得将未核实的缺报计为否。

设计参考包括 Python 3.13 官方文档中的 venv、隔离模式、subprocess 与 msvcrt.locking，Google SRE 的《Monitoring Distributed Systems》，以及 Chen 等的《Path-Based Failure and Evolution Management》（NSDI 2004，第 4.1 节）。单纯探测进程存活会漏掉业务执行错误，因此分别检查心跳和成功任务。默认阈值按本项目心跳周期设定。

## 当前增补的恢复边界

同一外部主机的有效限流回执对普通复查、研究和独立核验共同生效，跨 UTC 日期仍保留。主机不同的任务可以继续。若请求成功但剩余配额为零，本次结果可以使用，下次请求等待额度恢复。旧的 BLS 网页 403 不会因等待名单复核而自动视为可用。

超过最后一次执行租约后，核验先查属于该任务的持久化回执。已完成的核验不再次结算。没有回执的中断核验按原任务恢复，不必等至下一档轮询。领取下一项时，紧急核验在首位，随后给仍位于五分钟窗口内的同期报价一次机会。初次研究已经保留费用但没有终态时需先核账。没有费用且仍在原停止出报时间前时，允许冷却后按原任务补偿。

每日后续问题由既有循环统一管理。`delivery_issue`、`delivery_verify`、`delivery_assess` 只在所有者登记未来周的独立诊断后有任务，分别处理研究签发、按来源核对结果、离线计分。相同观察编号的同类工作不能并发领取。前瞻主成绩和生产晋升不读取这些诊断行。
