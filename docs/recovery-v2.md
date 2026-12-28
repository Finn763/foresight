# 新协议备份与恢复

适用于 `prospective-1`。可移植恢复包是标准 ZIP，含 UTF-8 JSON Lines 全表导出和证据对象。DuckDB 文件用于隔离审计。旧协议的审计与归档见 [legacy-v2.md](legacy-v2.md)。

## 接口与操作

四个入口都在 `predictor.nextgen.backup`。`operations.dispatch` 中的 `backup`、`analytics` 任务调用默认路径。此模块不启动调度器、模型或网络采集。指定路径使用 `pathlib.Path`，成功结果可以直接编码为 JSON。

| 调用 | 参数和结果 |
| --- | --- |
| `backup(db, dest=None)` | 内置全表导出。默认目录取 `Config.backup_dir` 或 `db.home/backups`。传目录时自动命名，传新 `.zip` 文件时按指定文件名发布。返回 `archive` 和轮转结果。 |
| `verify(archive, *, expected_sha256=None)` | 离线重新创建临时 SQLite 并校验。`archive` 是待校验文件。可信 SHA-256 可用大小写十六进制。 |
| `restore(archive, target, *, expected_sha256=None)` | `target` 是指向独立目录和全新空库的 `Ledger`。返回 `restored`、`target`、`target_engine`、`requeued` 数量。`path` 和 `archive` 指向输入包。 |
| `analytics(db, dest=None)` | 默认写 `db.home/analytics` 并轮转。显式传目录或新 `.duckdb` 文件时为手动导出。返回 `diagnostic_only=true`、`views` 中各视图的行数和轮转结果。`objects` 表示校验过的唯一 CAS 对象数，DuckDB 仅复制账本表。 |

公共返回字段有 `ok`、`verified`、`path`、`sha256`、`protocol`、`engine`、`created_at`、`counts` 和 `objects`。`engine` 指源库，`created_at` 是读事务开始后记录的 UTC 时间。`counts` 包含空表。`sha256` 覆盖 `path` 指向的整个文件。导出、校验或恢复失败抛出异常，CLI 应退出非零。服务日志只记录错误分类及经过脱敏的消息，避免记录 SQL 参数、原始异常、提示词、凭据或证据正文。

两个导出任务的 `ok` 和 `verified` 描述新文件。**健康检查还要单独检查 `rotation_skipped > 0`**。已验证的新文件可以和轮转告警同时出现。

| 轮转字段 | 含义 |
| --- | --- |
| `pruned` | 本次实际删除的 ZIP 或 DuckDB 主文件名列表，不含目录和边文件。 |
| `rotation_skipped` | 因异常跳过的次数，等于 `rotation_errors` 各项之和。一次目录扫描失败记一次。 |
| `rotation_errors` | 按原因计数的对象。仅列出发生的 `permission`（权限或占用）、`io`（其他文件系统错误）、`invalid`（校验或安全检查未通过）。不含原始异常。 |

未触发轮转或全部正常且无须删除时，三个字段依次为 `[]`、`0`、`{}`。有告警时先查剩余空间、服务账户 ACL、文件占用和快照凭据。目录扫描失败不会删除旧文件。某一份校验失败不会阻止其他合格文件按策略轮转。

在项目根目录可运行下列 PowerShell 自检。只使用本次临时目录，关闭时由 Python 回收，不读取 `.env` 和环境中的数据库连接。这里的源库没有业务记录，后面的测试覆盖了真实冻结及回放链路。

```powershell
@'
from pathlib import Path
from tempfile import TemporaryDirectory
import json
from predictor.nextgen.backup import backup, verify, restore, analytics
from predictor.nextgen.common import Config
from predictor.nextgen.db import Ledger

def offline(home):
    cfg = Config.model_construct(home=home, database_url=None, offline=True, provider="none")
    db = Ledger(cfg)
    assert not db.pg
    return db

with TemporaryDirectory() as root:
    root = Path(root)
    live = offline(root / "source")
    live.init()
    receipt = backup(live, root / "vault")
    file = Path(receipt["archive"])
    pin = receipt["sha256"]
    checked = verify(file, expected_sha256=pin)
    target = offline(root / "restored")
    result = restore(file, target, expected_sha256=pin)
    assert checked["counts"] == target.integrity() == result["counts"]
    snapshot = analytics(target, root / "foresight-audit.duckdb")
    print(json.dumps({"tables": len(result["counts"]), "requeued": result["requeued"],
                      "views": snapshot["views"]}, allow_nan=False))
'@ | .venv/Scripts/python.exe -I -X utf8 -
```

## 真实恢复与切换

1. **保存可信凭据。** 在只允许服务账户访问的目录中生成备份。把归档复制到独立、加密且有版本保留的存储，另在可信的只读介质记录完整 `sha256`、时间和计数。恢复时取回当时记录的摘要，传给 `expected_sha256`。不要用待恢复文件现算的摘要替代独立记录。ZIP 内封印能检测损坏，能同时重写包和封印的人也能重算它。模块不管理密钥，不提供归档加密或签名。
2. **先离线校验。** 使用与 `meta` 迁移摘要匹配的代码和锁定环境运行 `verify`。准备足够空间存放临时验证库、解压的对象、目标库和日志。归档跨迁移版本时，先在匹配版本恢复并核对，再单独执行已审查的升级。未知版本会失败。
3. **隔离目标。** 停止对目标的所有任务分发和手工写入。选择新的 `home`，归档放在目标目录之外。SQLite 使用没有 `private/database.url` 的新目录并显式指定 `database_url=None`。PostgreSQL 使用单独建立的空业务数据库，凭据通过独立的私有配置提供。切勿让恢复命令沿用源库的 DSN。允许目标尚未初始化，也允许只有本地协议表和 `meta` 的空库。PostgreSQL 目录可以有自身的 `private` 和 `runtime`，但不能混有另一个账本或既存证据树。
4. **执行和核对。** 调用 `restore(file, target, expected_sha256=pin)`。对比 `counts` 与 `target.integrity()`，核对证据对象数，用 `predictor.nextgen.evidence.replay(target, freeze_id)` 抽查实际模型输入、概率及截止时间。恢复只处理快照内的提交。快照之后的任务或外部扣费要单独对账，过期预测不得倒填。
5. **单写者切换。** 完成验收前保持目标离线。切换时确保旧实例停止分发，再用独立配置将已验证的新实例接入服务，检查队列、费用预留、数据新鲜度和心跳。切换失败时保持新实例离线并保留现场。原库未被恢复操作改动，若新实例已经接收写入，应先对齐增量再决定回切，防止遗漏提交。

## 中断和重试

写入目标时先取得 SQLite 写事务或 PostgreSQL 事务锁。预初始化目标还要验证版本、表集合和不可变保护，并确认所有业务表为空。只在这样的空壳中允许在同一事务内还原 `meta.installed_at` 并恢复其保护。业务表从未解除保护。

在目标事务中逐表重新计算摘要，匹配后才处理队列。所有 `running` 租约都来自旧执行环境，即使租约尚未超时，也转成 `retry`，清空租约、将到期时间设为恢复时刻，退回本次未交付的尝试。原幂等键、上限、任务日志、其他任务和历史承诺原样保留。恢复本身不会执行任务。外部操作可能已经发生，需要原有幂等键及费用预留参与对账。

| 失败位置 | 处理 |
| --- | --- |
| 校验失败、发布前失败 | 不发布新文件，不轮换旧包。核查磁盘、归档摘要及来源对象，保留上次可恢复的版本。硬中断留下的私有临时目录不作为有效备份使用。 |
| DuckDB 已发布，轮转凭据未能发布或读回 | 保留新快照及全部旧文件，报告轮转异常。没有有效凭据的文件不会被自动补登记。 |
| 删除旧快照或凭据失败 | 先删主文件，成功后复核并删除凭据。主文件删除失败时保留凭据供下次复验。仅凭据删除失败时，主文件名仍列在 `pruned`，同时报告跳过。孤立凭据留待核查。 |
| 恢复事务提交前中断 | 数据库回滚。CAS 先在同卷准备，整体发布到 `objects` 后才提交数据库。若已发布，`objects/.foresight-restore` 标记绑定本次包和目标目录。确认目标仍为空后用同一包重试，程序会复核对象内容与全集。 |
| 提交结果不确定或提交后退出 | 保留现场。非空目标拒绝再次导入。先核对数据库、证据、队列和原始摘要，再决定是否启用。无法确认时使用另一个新空目录和空库重新恢复，避免盲目清理 CAS 或标记。 |
| 同名、其他库、不同恢复包或额外文件 | 停止并保留原文件。选择新的空目标。 |

## 导出内容与保留

- `manifest.json` 记录格式、协议、UTC 时刻、源引擎、位置摘要、对象数、每张表的行数和 SHA-256。每个 `tables/<表名>.jsonl` 含规范 UTF-8 JSON 行。行按主键的字节序稳定排列，`evidence` 先按版本排列以满足前序引用。整数和双精度值使用原值，时间使用协议的 UTC 微秒格式。跨数据库导入前先验证类型与范围，读回不一致会停止。读取工具须支持 64 位整数和二进制双精度，避免用电子表格重新保存原档。
- 事务内读取 `db.TABLES` 所有表及 `evidence.digest` 引用的完整集合。PostgreSQL 复用 `Ledger.tx` 的只读可重复读事务，按二进制游标提取数据。SQLite 按同一读事务读取 WAL 快照。`objects/<前两位>/<其余摘要>` 只保存按现存保留策略允许的对象，每个 SHA-256 一份。对象在账本引用前已写入。缺失、内容不符、文件链接、归档重名、缺项或额外成员会导致失败。
- 发布前将 ZIP 读回临时 SQLite，按随代码发布的本地迁移建表。检查实际行数、规范行摘要、外键、证据版本链、JSON 引用、研究输入、冻结概率、评分时点及市场读取顺序。只绑定已知列的值，不提取任意路径或执行归档中的 SQL。当前限制为每行 32 MiB、每个对象 8 MiB、清单 1 MiB，合计解压 64 GiB。需要更大规模时先在独立库评估空间与运行时间。
- 目录模式使用 UTC 和 32 位十六进制标识生成文件名。文件落在同卷私有临时目录，刷盘并通过校验后原子发布，拒绝覆盖同名文件。再次核对发布后的摘要才开始轮换。
- 文件白名单不包含 `.env`、私有目录、密钥文件、模型权重、旧库、未引用对象、日志或临时目录。遇到可识别的明文凭证会整次拒绝导出。文本检测不能穷尽未知格式。完整账本仍含研究文本、模型请求及响应、内部路径和个人问题。限制备份、临时目录、恢复目录及分析快照的访问权限，Windows 应检查 NTFS ACL，勿放进静态站点或公开仓库。

### 长期保留

`FORESIGHT_RETAIN_BACKUPS`（`db.config.retain_backups`）默认 14，范围 2 到 365。**ZIP 和 DuckDB 各自管理 K 份合格文件**，本次新文件计入 K。两类任务互不删除对方的文件。K 按份数计算，同一天的多次导出可分别占用名额。实际占用还包括手动导出、历史文件、异常文件和下一次导出所需的临时空间。

- **ZIP** 保持原格式。`FORESIGHT_BACKUP_DIR` 只控制 ZIP 目录。新包必须先在独立目录完整恢复和校验。轮换候选先记录文件身份，可能被删除的文件另记整包摘要。新包发布及读回后才开始旧包重建，防止 14 份旧包的复验阻塞新备份。
- **DuckDB** 只有 `analytics(db)` 或 `dest=None` 使用受管路径。若要长期另存，请显式传 `dest`（CLI 用 `export --dest`）。即使显式传入默认目录，也不会创建轮转凭据或触发轮转。旧版无凭据文件、手动文件和无关文件不参与计数或删除。

ZIP 以经验证的清单时间排序。新自动备份完成任务确认前，保留上一个已确认且可恢复的成功包，其余位置按快照时间分配。进程在验证后、任务确认前多次中断，仍至少保留上一处经确认的恢复点。核查文件身份、归档摘要、回执或执行权时发现变化，就跳过本次移除并记入巡检。任务回执额外记录来源与安装位置摘要。用同一备份目录恢复到新服务时，来源不符的旧回执不能占用当天的新备份名额。

应用队列完成 ZIP 全量重建后，在仍持有租约时追加不可改写的 `backup_validation` 回执。回执绑定原位置、ZIP 全文件摘要和快照时间，不保存凭据。每次轮换都重读留存包的压缩字节并核对封印。只有与此前完整重建的回执、安装记录、原位置、源库和快照时间相符的保留项，才可以复用那次重建结果。待删除的旧包和没有匹配回执的包都重新完整还原。每次删前仍要重查租约、新包、保留项和待删项的文件身份。手工 `backup` 与 `verify` 不给源库添加回执。

健康检查用快照 `created_at` 计算 26 小时限期和 UTC 日期。前一天晚上开始的导出即使在零点之后才结束，也不能替代当天快照。早期没有快照时间的回执仅能采用任务完成时间，格式异常或源时钟晚于完成时钟时报告异常。当前数据库索引在初始化时自动添加，可以由同一版本从空库重建，不改变备份协议。

自动导出先发布并核对单文件快照，再独占发布同名的 `.duckdb.json` 边文件。凭据绑定协议、引擎、账本位置、来源、安装表摘要、目录绝对路径及身份、创建时刻、文件身份、大小、修改时间以及整文件 SHA-256。SQLite 还绑定源库文件身份。自动快照文件名的标识取上述字段规范 JSON 的 SHA-256 前 32 位十六进制字符。凭据另含原文件名和完整校验值，未写入源库或 ZIP。原地改写文件后仅重算凭据仍会与文件名冲突。校验和不能防御能同时伪造文件名、内容与凭据的写入者，应只允许服务账户写入该目录。

轮转只从默认目录中的严格匹配文件名推导同目录快照路径，绝不按 JSON 中的路径访问文件。复核凭据和主文件摘要后，按快照 UTC 时间从新到旧计数，同一时刻按绑定的修改时间及文件名排序。未来时刻、改名、移入、替换、损坏、附有 WAL、硬链接、符号链接和 Windows 重解析点均不占名额。默认目录被重定向时拒绝导出。轮转只读取旧文件字节，不用 DuckDB 打开旧库。

## 从日常自动备份演练

在源码或完整宿主安装目录运行 `python -I -X utf8 scripts/verify_recovery.py --latest-scheduled`。用安装 Foresight 的解释器执行。对本项目创建的 Windows 专用集群追加 `--private-postgres`，就会在一个新建的 PostgreSQL 数据库里独立还原第二份。命令不启动任何工作进程，不解锁付费，也不切换生产位置。

1. 选择最近完成的成功自动备份。同一时刻完成多份时，先比较清单时间，时间相同再按任务号区分。复制前核对路径、安装标识、元数据表、来源、引擎、任务时间和独立的 `backup_validation` 记录。若更新的任务还在执行或已失败，仍要在健康检查中单独处理。
2. 复制到新的私有演练目录，比对复制前后的文件身份以及独立记录的 SHA-256。缺失、损坏或来源不符时停止，保留现场。不会向前尝试较旧的文件。
3. 核对所有表与对象，回收失效租约，实际检查付费请求会被拒绝，按组重放冻结记录。已登记未来周实验时，按 ZIP 创建时刻单独复算日历、签发和评分进度。两种引擎须返回相同的重放和实验摘要。最后从恢复得到的 SQLite 账本生成并回读 DuckDB，核对七个视图。

2026-12-28 00:02:17 UTC 的自动快照在 00:02:36 发布成功。取它原样演练后，两个引擎均还原 46 张表、197 个证据对象、68 道题、638 行概率记录和 94 组冻结，分别回收一个在途租约。两端重放摘要均为 `751f76502c2ca20c071c6cf5b4b00ce445f2457ba30b2095d405a03cd94eba7d`。当时 672 个项目周中两项已可签发，670 项仍待开窗。私有记录在 `data/nextgen/verify/recovery-20261228T000637Za4777/report.json`。该次演练验证了本机备份与恢复，不能覆盖整台主机或整块磁盘损坏。

## DuckDB 审计

从 SQLite 验证库向 DuckDB 传输时，程序使用固定列名、类型和顺序，按最多 1,024 行或约 2 MiB 切成批次。单条通过验证的大行可单独传递。用严格类型转换和参数绑定避免逐值寻找可选 Python 库，转换或读回失败时终止发布。该方法在 4,338 行的同一份恢复副本上重新生成了相同的 46 份表摘要和 7 项视图计数。一次完整落盘和读回约 4.79 秒，不能据此承诺其他设备的性能。

新导出直接使用最终文件名做发布前验证。建议保留原文件名。如果手工命名为 `audit.duckdb`、`official.duckdb`、`comparison.duckdb` 或 `experiment.duckdb`，对同名区域使用三段名称，例如 `SELECT count(*) FROM audit.audit.forecasts`。程序创建视图时也会处理同名冲突。旧文件请保留原件，必要时在另一目录复制一份并使用无冲突的文件名。详见 [DuckDB 名称解析](https://duckdb.org/docs/1.5/sql/statements/attach)。

分析导出复用源账本只读事务和临时 SQLite 核验逻辑。在隔离目录使用独立 DuckDB 连接，关闭外部访问，按本地列类型绑定数据。完成 `CHECKPOINT`、关闭连接并确认没有依赖的 WAL 后，重新只读打开，逐表比对行数和摘要。目标旁有同名 WAL 时拒绝发布。分析时只需复制已核验的 `.duckdb`，无需源库、边文件或 WAL。诊断快照不能用于恢复账本，也没有把历史标签和实验策略回写生产的入口。

| 对象 | 范围 |
| --- | --- |
| `audit.snapshot`、`audit.table_counts` | 快照时间、协议、源引擎、对象数量、诊断标记、每表计数与规范行摘要。 |
| `audit.<表名>` | 全部协议表，含实验、原始分数、冲突和未决记录。独立对象正文仅在 ZIP 中。 |
| `official.questions`、`official.forecasts` | 截至快照已登记且非回放的问题，以及按时冻结的 `official` 臂、`policy-v1` 方法。 |
| `official.inputs` | 限于实际读取且在当时已获取、已可得的证据投影。检查 `isolation`，`screened` 无法证明严格盲测。 |
| `official.scores` | 已独立核验、在首次可知时刻前提交且未被排除的正式分数，允许同一道题的多次冻结。 |
| `comparison.forecasts` | 同期专业模型、基线、零样本、研究、市场、融合、校准前后等对照记录。 |
| `experiment.forecasts`、`experiment.pairs`、`experiment.plans`、`experiment.decisions` | 回放、非正式方法、其他候选臂、影子实验配对与决策。 |

在已核对文件 SHA-256 的私有分析环境中读取，`path` 来自 `analytics` 返回值。

```python
import duckdb

with duckdb.connect(path, read_only=True, config={"enable_external_access": "false"}) as con:
    print(con.sql("SELECT * FROM audit.snapshot").fetchall())
    print(con.sql("SELECT status, count(*) FROM audit.jobs GROUP BY status").fetchall())
    print(con.sql("SELECT cohort, count(*) FROM official.scores GROUP BY cohort").fetchall())
    print(con.sql("SELECT count(*) FROM experiment.pairs").fetchone())
```

`audit` 和 `official.scores` 含预测时尚不可见的结果，禁止作为生产特征、提示词或回放时点的输入。行数不能替代独立事件数。正式前瞻评测及盲测资格仍按 [science-v2.md](science-v2.md) 的登记与配对规则计算。

## 本地离线验证

```powershell
$env:TMP = $env:TEMP = $env:TMPDIR = (Resolve-Path .pytest_cache).Path
$checks = @(
    "tests/nextgen/test_backup.py"
    "tests/nextgen/test_analytics_retention.py"
    "tests/nextgen/test_reliability_review.py::test_restore_after_freeze_before_ack_reuses_evidence_and_scores_once"
    "tests/nextgen/test_reliability_review.py::test_old_backup_must_not_reopen_the_same_spending_allowance"
    "tests/nextgen/test_host_recovery.py::test_daily_exports_are_counted_by_metadata_and_room_for_next_pair_is_checked"
    "tests/nextgen/test_host_recovery.py::test_low_space_and_unreadable_volume_alert_without_pruning_files"
)
.venv/Scripts/python.exe -X utf8 -m pytest @checks -ra --tb=short --basetemp="data/nextgen/test-$([guid]::NewGuid())"
.venv/Scripts/ruff.exe check src/predictor/nextgen/backup.py tests/nextgen/test_backup.py tests/nextgen/test_analytics_retention.py
.venv/Scripts/ruff.exe format --check src/predictor/nextgen/backup.py tests/nextgen/test_backup.py tests/nextgen/test_analytics_retention.py
```

覆盖临时 SQLite 的并发写入、证据去重与多版本、冻结回放、队列旧租约隔离、重算归档校验码后的错误引用与承诺不符、缺失对象、发布失败、保留策略、独立目标、事务中断重试，以及 DuckDB 的全表精度和分区审计。保留测试还覆盖单文件脱离源库读取、手动和历史文件隔离、目录替换、链接、凭据变更、权限拒绝与重试。

2026-12-27 15:29:09 UTC 从实际 PostgreSQL 获取同一份 ZIP，分别恢复到新建 PostgreSQL 数据库和独立 SQLite，逐表核对 46 张表、151 个证据对象、48 组冻结和 325 行预测。两端均处于付费锁定状态，相同的回放摘要为 `ce36ca5d92132384f89ba0066747f2aa20656aa1faede93ded98e0ae6d9b0bcc`。另在专用测试库验证并发租约、入队、跨日和额度保护。此演练仍在同一台主机。

中断测试在 CAS 发布后、数据库提交前分别注入异常和强制退出独立 Python 子进程，随后从原包重试并对比冻结回放。未模拟实际断电、介质损坏或 PostgreSQL 网络断连。

设计依据包括 [PostgreSQL 事务隔离](https://www.postgresql.org/docs/current/transaction-iso.html)、[触发器目录](https://www.postgresql.org/docs/current/catalog-pg-trigger.html)、[Psycopg 游标](https://www.psycopg.org/psycopg3/docs/advanced/cursors.html)、[SQLite 隔离](https://www.sqlite.org/isolation.html)、[DuckDB 检查点](https://duckdb.org/docs/current/sql/statements/checkpoint) 和 Pillai 等人的 [OSDI 2014 文件系统持久化研究](https://www.usenix.org/conference/osdi14/technical-sessions/presentation/pillai)。
