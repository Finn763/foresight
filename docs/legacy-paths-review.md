# 旧预测入口切换审计

## 修复后复验

### 隔离旧库的性能与精度

2026-12-27 两轮全量测试中，模拟两路 400 毫秒采样的总用时曾超过 750 毫秒。跟踪时看到两次请求确实并发，之后的写库会反复查找未安装的可选数据框依赖。收敛同一行的参数绑定后，包含创建测试账本的跟踪中，文件状态查询从 1,042 次降为 522 次。仍以原有上限验证端到端耗时。

保留已验证的日期对象原生传参，继续按原规则处理空链接、同题冲突和整体事务。临时数据库用含中文及特殊字符的文档、时区偏移、原始概率与校准概率做往返检查，另核对 10,005 个双精度值。60 项回归通过。生产旧档的写保护仍然有效。

初审 41 例中 32 例失败。2026-12-27 15:05 UTC 结束的全量回归已包含并通过 `test_retired_paths.py` 全部 41 例。原库及快照写保护、试跑与正式执行的区分、两种数据库参数写法、原调度入口、旧模型与外部提交拦截、证据留存、训练与计分边界均保留测试。

生产上旧任务的定义保持原样。已观察到旧市场抓取和结算入口各自唤醒独立巡检，未向旧协议追加预测或揭晓。34 份原始备份的摘要与 11 份任务定义均另行核对。旧系统的历史限制不会因入口修复而消失，旧战绩与新成绩继续分开。下文是原始缺口与复现方法。

## 初审记录

审计日为 2026-12-27。范围包括旧 CLI、DuckDB、预测与揭晓、计划任务包装器、ForecastBench 和 Pi 扩展。以下结论来自当前源码、合成数据和模拟调用。没有读取实际配置、私有目录、工作库或宿主计划任务，没有访问外部服务、运行生产任务或付款。无法据此推断机器上有几个任务在运行、发生过多少次扣费。

**优先堵住旧任务启动、旧客户端发送和归档库写入。** 这三处互相独立。旧任务可以先花钱再碰库，也可以完全不碰库。原库拒写也无法阻止已经打开的连接、共享校准文件或自动上传。

## 1. 切换与调度

| 入口 | 复现及影响 | 最小修复 |
| --- | --- | --- |
| `scripts/run_silent.py:53–72` | 只有 `len(args) == 2` 时才改道。合成有效标记下，`evolve.py job.log predict`、`resolve`、`all --db data/foresight.db` 均启动旧脚本。无日志的 `autopick.py`、附带选项的采集、巡检和 ForecastBench 也照旧启动。仓库历史记录 `docs/cc-agent-first-review-2026-09-09.md` 确实列过带轮次参数的调度。 | 先按规范化目标和协议判断，再处理参数。把已退役入口集中列出。常规触发可安全退出或只唤醒唯一值守进程。试跑不能变成正式工作。只向新入口传固定参数。 |
| `src/predictor/cli.py:199–268`、`scripts/predict_cli.py` | 独立 `--db` 跳过切换分支，随后调用项目配置加载器。模拟隔离库下 classic、websearch 和存量 `--qid` 都到达旧模型客户端构造点。`--db=路径` 却转交新 CLI。无 `--db` 时仅按首参数拦三个旧选项，裸词 `cycle` 会被转发为新队列命令。 | 解析后统一识别两种写法，先判断操作及目标。保留隔离库 `--publish` 的单行 JSON 和无题面错误语义。纯本地操作无需加载模型配置。生产写命令只接受明确的新协议请求，避免把自由题面解释成新任务。 |
| `src/predictor/data/storage.py:57–65`、`src/predictor/ops/legacy.py:97` | 默认 `data/foresight.db` 在标记下拒写，但检查只匹配文件名和父目录下的 `nextgen/active-protocol`。合成 `data/nextgen/preflight/foresight.db` 能以写方式打开。切换前已持有的连接在标记出现后仍能完成 `resolve_question`。 | 保护规范化的原库、实际配置的旧库及核验备份。备份始终只读。切换时先停止接单，取得旧轮次锁并排空在途写入，再发布标记。关键写操作提交前复检，覆盖 `publish_question` 的直写 SQL。保留 `:memory:` 和独立测试库。 |
| `scripts/schedule_questions.py:23–37` | 对同一隔离库重复排 `2030-01-07`，题数从 4 变成 7。只按标题过滤了 CPI，其余三题重复。 | 在旧写锁内按模板及窗口去重。相同周次重放保持原 ID，新一周仍能排同名题。保留 CPI 月度去重。 |

**协议判断要一致。** CLI 和 Storage 检查标记是否存在，包装器还要求文件内容等于 `prospective-1`。空文件或未知内容会让包装器重新运行旧任务。Linux 的 `deploy/linux/admin.py` 还会写入含协议、数据库名和 OID 的绑定记录。统一识别部署位置和支持的标记格式，未知或损坏状态停止业务并报告。暂停时保留归档保护。不能把任意 `--db` 或切换工作目录当作运行旧生产轮的许可。

**重复唤醒的边界。** `scripts/deploy-windows.ps1` 可直接触发 `service.py` 和 `watchdog.py`，旧触发器又可经 `resident.py` 和 `supervisor.mjs` 启动常驻轮。后者有单实例互斥，`service.wake` 还有 `cycle.lock` 和 `urgent.lock`。普通轮与紧急核验轮职责不同。固定时钟下对空的临时 SQLite 账本两次执行 `schedule(new=False)`，任务和入队日志未增加。这只验证同一时隙的计划幂等。直接触发与常驻轮仍可能先后执行，独立巡检也可能多次被唤醒。部署时选择一个生产触发来源，所有生产启动方式统一遵守暂停状态。不要由旧触发器直接发起第二轮业务。

## 2. 费用和外部提交

- `src/predictor/llm/client.py` 的聊天、搜索和 Responses 走 `_post_with_retry`，`afetch` 自行发送。四种调用在模拟已切换环境中都到达了被替换的 HTTP 发送层。`_record_usage` 统计进程内的用量，无法替代 `nextgen/models.py::_paid` 每次尝试前的 `reserve` 和后续结算。最小改动是在旧客户端真实发送前统一拒绝，保留注入的离线测试传输。确需付费的流程接入现有预算核算，逐次覆盖重试和未知费用。
- `scripts/autopick.py:268–306,483–535` 自建同步 `LLM`。试跑也会解析配置、拉新闻并在检查当日名额前执行初筛。禁止在退役入口加载密钥、抓取新闻或启动模型，同时封住独立的发送函数。先查名额，再决定是否需要处理候选。
- `scripts/fb_submit.py:41–115` 在试跑判断前开写库、建题并跑 classic。即使显式选择隔离库，默认 ledger 和输出路径也跟随工作目录。`src/predictor/data/forecastbench_official.py:161–217` 生成草稿后会在桶配置和命令可用时尝试上传，失败只打印告警。模拟命令确认能到达上传点。试跑只使用注入样本和临时输出。保留草稿生成接口，外部提交另行明确授权，区分已生成、已上传和已获接收。
- 还要覆盖 `scripts/truthset_replay.py` 的内存回放、`pilot_b_resolve.py` 和 `backlog_b_review.py` 的只读复核、`pm_fetch.py` 的翻译、`health_check.py` 调用的 `ops/probes.py::_probe_llm`。只读或内存存储均不能限制费用。旧巡检还会查询宿主任务，隔离巡检保留 `--no-probe --no-notify`。旧 agent 的 `--ops` 不再授予 Pi 写权限，仍应避免从 `agent_daily.py`、`agent_smoke.py` 直接拉起旧会话。上述分支仅静态核对。

## 3. 证据和正式标签

| 问题 | 已核对的行为 | 最小修复 |
| --- | --- | --- |
| 搜索结果只有链接 | `llm/evidence.py::evidence_block` 先收 URL，正文缺失或只有空白仍可进入采样。`websearch_predictor.py::_asample` 只检查 URL 集。合成模型引用该地址即可出预测。 | 收集 URL 前要求至少一个非空文本字段，跳过纯空白。没有可读证据时在模型采样前停止。保留现有逐样本引用白名单。 |
| 模型看过的文本丢失 | `websearch_predictor.py::websearch_predict` 把标题设为 URL，正文硬编码为空串，发布时间为 NULL。即使检索有正文和日期也会丢失。`Storage.add_document` 在同题同 URL 冲突时返回旧 ID，可能继续引用旧空行。 | 让每次采样携带实际提供给模型的片段、来源和可验证时间。写入后核对同题、正文和引用的一致性。旧空行或同 URL 内容已变时，保存新版本或放弃本次预测，不能改写历史。缺失发布时间保留未知，不能用抓取时刻填补。 |
| classic 仍可引用空文档 | `inference/retrieve.py::retrieve_and_store` 核对发布时间，未过滤空白正文。`pipeline.py::run_prediction` 只要相关文档有 ID 就可能落库。合成 GDELT 空文档产生了预测。`Storage.add_prediction` 也仅检查 ID 列表非空。 | 检索阶段丢弃空正文，签发前核对全部引用。不要全局改变历史夹具对任意 ID 的使用方式。旧归档留存原始缺陷，新协议继续拒绝无证据签发。 |
| 建议进入正式结果 | 默认 B 类注册表、`advisory_only` 和 `LLMAdvice` 已挡住自动写入。普通三元组不带类型标记，`auto_resolve.py` 仍接收带模型来源的模拟元组。`scripts/resolve.py` 接受人工 CSV 里的 ` LLm_websearch ` 并写入正式 outcome。批量复核 CSV 使用 `qid`，没有可直接导入的 `id,source`，需要另行转换。 | 在正式回填入口核实独立来源，拒绝空白、模型及兜底来源，保留普通人工来源。只允许确定性判定器产生正式自动结果。保持旧建议解包和历史样本读取。旧测试 `test_auto_resolve_class_b_uses_llm_resolver_and_merges_extra` 模拟的是普通元组，不能用来证明当前注册表仍会实际调用模型。 |
| 共享校准器被覆盖 | `auto_resolve` 对历史模型或市场结果有保护，`scripts/resolve.py:74–97` 在人工揭晓后直接调用 `refresh_from_storage`。用独立库中 29 个历史模型标签和 1 条新人工结果可覆盖临时工作目录下的 `data/calibrator.json`。`calibration_pairs` 本身不筛来源。 | 在共享刷新入口统一校验训练资格。隔离旧库禁止读写共享校准文件，确需重放时显式指定隔离路径。保留历史查询，禁止混入新协议训练。 |
| 重放改写结果并重复计分 | `Storage.resolve_question` 无条件更新 outcome，随后选择尚未计分的最后一条预测，再遍历所有已计分行更新统计。合成题有两条预测，两次相反结论使计分行从 1 变为 2，模型计数从 1 变为 3。 | 在原更新中加 `AND outcome IS NULL`，只有首次命中才计分和记录成功。仅更新本次新增分数涉及的模型。保持延迟归档、异常日志与显式调试计分，冲突走人工更正流程。 |

**DuckDB 1.5.5 实测。** 在同时有文档和预测外键的合成库中，带 `RETURNING id` 的题目更新触发外键约束异常。使用不带 `RETURNING` 的条件更新，立即读取 `execute(...).fetchone()[0]`，先后得到 1 和 0，首次结果未变。不要依赖 `rowcount`。对同题重试也要避免重复写 `resolution_ok`。

## 4. 应保留的隔离边界

- `.foresight/extensions/foresight-tools.ts` 的 `contractTool` 先核对定义，再按模式注册。新协议公开 `foresight`，归档仅开放 `questions`、`question`、`leaderboard`、`scoreboard`、`calibration` 和 `events`。六段 Python 都以 `read_only=True` 开库。旧搜索、抓取、日志、运维、提交及写脚本仍有定义，未进入可用名单。不要按通道清单推断实际权限。建议把归档读取中的 `Settings().db_path` 改为只解析路径，避免加载模型配置。
- `src/predictor/nextgen/legacy.py` 核对备份并只读打开，恢复查询使用内存副本。`nextgen/carry.py` 要求 `eligible_v2=false` 并保留 `legacy_only`。旧统计和后续跟踪均不应变成正式样本。`scripts/pm_resolve.py` 要求市场终局一致，三天后只提示复核。`scripts/backtest.py` 和 `compare_backtest.py` 已转向公开历史回放。
- 保留 `scripts/daily.py` 与 `evolve.py` 共用的 `ops/legacy.py::run_legacy`、旧时间换算和锁。显式隔离库的揭晓、无探针巡检、日志轮转、参数和退出码继续工作。旧锁只覆盖参加该锁的入口，不能替代切换时的全局排空。

## 5. 离线回归

在项目根目录执行下列测试。用例将工作目录切到临时目录，拦截 HTTP 和真实进程，独立构造 DuckDB、SQLite 和协议标记。Pi 用例解析源代码中的 Python 字面量，未启动真实终端。测试不会自动修复主代码。

```powershell
.venv/Scripts/python.exe -B -I -X utf8 -m pytest -o pythonpath=. --disable-plugin-autoload -p no:cacheprovider --basetemp=".pytest_cache/retired-$([guid]::NewGuid())" tests/nextgen/test_retired_paths.py
```

初审共 41 个用例，9 通过、32 失败。每个失败均按修复后的目标行为断言，未使用跳过或预期失败标记。失败数包含同一路径的不同参数组合。另选 204 个现有离线兼容用例通过，未运行 Windows 用户级保护用例。

| 复核范围 | 通过 | 失败 | 定位提示 |
| --- | ---: | ---: | --- |
| 旧库、备份和切换中写入 | 2 | 2 | 默认旧轮在进入回调前已被挡住。先查备份和已打开的连接 |
| CLI 路由 | 0 | 5 | 两种发布参数写法、两种预测引擎、存量题 |
| 任务包装器 | 3 | 9 | 两参数 daily 已改道。隔离揭晓和禁探针巡检保留原参数与退出码 |
| 新旧调度 | 1 | 1 | 同时隙队列幂等，旧周排期重复建题 |
| 旧客户端、选题和 ForecastBench | 1 | 8 | 五处发送拦截、配置加载、试跑预测、隐式上传。模拟传输仍可用 |
| 证据 | 0 | 4 | 空摘要、有效摘要、新旧同 URL、classic 空正文 |
| 标签、校准与计分 | 1 | 3 | 建议类型已拦截。人工导入、混合重训、重复揭晓仍需修复 |
| Pi 归档查询 | 1 | 0 | 六个内联体的只读参数和直接调用检查 |

### 简单来说

先让旧任务在读取配置和发请求前停下，同时保护原库、备份和已打开的写连接。再补齐证据、人工来源校验和幂等计分，才能让旧工具继续供隔离复核使用。
