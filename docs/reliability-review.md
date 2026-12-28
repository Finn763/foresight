# Foresight 新协议独立可靠性审查

## 修复后复验

2026-12-27 15:05 UTC 结束的全量回归包含该文件 50 例，全部通过。早期 49 例以外补验了无冻结组的统计拒答仍会继续观察来源。随后又新增[早见观测回归](../tests/nextgen/test_early_observation.py)，覆盖首次研究或刷新先见事件、在途研究停止签发、跨阈值触发、收盘未变而盘中已触及，以及早期撤回与同版本时间冲突。实际运维与故障恢复见[运行复核](operations-audit-v2.md)。下文保留首轮时点及当时的范围。

## 初审记录

2026-12-27 · Windows PowerShell · 共享工作树，基线 HEAD `1f2e56d`。新协议包含尚未提交的代码，不能用 HEAD 单独重现。本次审查只交付本文和 [回归测试](../tests/nextgen/test_reliability_review.py)，生产改动由主 Agent 处理。

**2026-12-27 08:24:04 UTC 复测**　49 例，**49 通过，0 失败**，无跳过或预期失败。全部审查断言通过。新测试文件通过 Ruff 检查与格式校验。新协议、Web 路由与独立巡检脚本的 Ruff F821 检查通过。

R01–R14 的复现实例在本轮全部通过。生产改动来自共享工作树。08:25:41、08:26:11、08:26:39 UTC 三次追加复跑也各自通过 49 例，但运行前后存在源码变化。下列摘要及定位以 08:24:04 UTC 这一轮为准。

- **评分时点**　两次目录都命中但首次发生时间不同，揭晓进入复核。第 4 天的预测没有获得评分，也未被严格评测计为回答。
- **拒答与幂等**　同一请求的拒答与正式预测交错时，先提交的结果生效。两种顺序都只保留 1 条研究记录。
- **跨窗口调度**　按题号记录已观测窗口。题 A 停止刷新，题 B 仍得到首次研究任务。

仍有两个只做了静态检查的配置边界，见文末。此次结果不能替代生产环境验收。

08:24:04 UTC 这一轮开始、结束时主要源码的 SHA-256 一致。本轮关键文件摘要前 10 位为 `forecasting 733353FF74`、`settlement C4CEC55492`、`jobs E0BFB3BF0D`、`operations 04E19B3491`、`discovery 6D52D78356`、`models 6E53C5AF96`、`science 10EE6BDE63`、`web/server.py 4CF15C2959`。

## 复现环境

- 只对指定测试文件执行 pytest。每例独立 `tmp_path` 下用 `Ledger(Config.model_construct(home=tmp_path, database_url=None, provider="none"))` 和可控 UTC 时钟，恢复到另一个空目录。测试起点为 2026-12-01 12:00 UTC，日期和样本均为合成数据。
- 使用真实的 SQLite 事务、迁移、规则、证据存储、队列、逻辑备份恢复和进程内 ASGI。适配器输入为内存响应。模型回执由本地函数给出，只测解析和计量。中断使用明确写入点的异常，竞争通过固定顺序交错两个操作复现。未启动真实服务，未调用模型或外部 API，未读取生产配置、密钥、私有数据或生产库。
- P0 指阻断出报、产生错误真值、破坏隔离或突破费用上限。P1 指会漏做、重复做、误告警或失去可观测性。测试要求修复后的行为，失败保留为正常失败。`-k` 可按下文给出的测试名片段单独复跑。

Windows 默认临时目录返回 `WinError 5`。本次在独立 PowerShell 进程中把临时目录指向现有项目缓存，逐次使用新的随机子目录。不要把 `--basetemp` 指向已存在的共享目录。

```powershell
$env:PYTHONDONTWRITEBYTECODE = "1"
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
$env:TMPDIR = (Resolve-Path -LiteralPath .pytest_cache).Path
$reviewTemp = Join-Path $env:TMPDIR ("foresight-review-" + [guid]::NewGuid().ToString("N"))
.venv/Scripts/python.exe -X utf8 -m pytest -p no:cacheprovider --basetemp "$reviewTemp" tests/nextgen/test_reliability_review.py -ra --tb=short
.venv/Scripts/ruff.exe check --no-cache tests/nextgen/test_reliability_review.py
.venv/Scripts/ruff.exe format --check --no-cache tests/nextgen/test_reliability_review.py
.venv/Scripts/ruff.exe check --no-cache --select F821 src/predictor/nextgen/ scripts/watchdog.py src/predictor/web/server.py
```

## 问题复现与修正建议

以下记录修复前的复现实例和验收条件。优先级按原问题的影响标注。源码默认位于 `src/predictor/nextgen/`，Web 路由位于 `src/predictor/web/server.py`。

### R01 · 复测通过 · P0 · 首份完整快照可被后来补录的版本替代

`contracts.propose` 冻结了 PyPI 截止后首次完整快照。第 8 天快照无命中，已满足宽限期且写入 `checks`，在写 `adjudications` 前中断。1 分钟后目录补录第 3 天的版本，重试返回 `verified, 1`。`settlement._proof` 当时只在本次值为否时核对历史。

按题、规则、适配器和检查时点固定首次合格快照。双向检查新增、消失和首次时间变化。有冲突就转复核，禁止直接用第二份结果评分。内容未变时也要查 `checks`，不能只看证据的首次抓取时间。

复测用 `appeared_later`。

### R02 · 复测通过 · P0 · 恢复提交后中断可能重新开放已用额度

`backup.restore` 提交恢复事务后才调用 `target.integrity()` 并写 `recovery.json`。日、月上限同为 1 元，原账本备份后已用满。模拟在该完整性检查中断，重开目标后 `models.reserve` 又允许预留 1 元。当时正常完成恢复已经能阻止这次授权。

在目标变为可写前持久化禁止付费状态。至少让恢复中的对象标记、未完成的验证和异常标记都能阻止预留，直至对账完成。验证重启后仍有效，且免费揭晓和只读核查可用。

复测用 `post_commit_interrupt`。

### R03 · 复测通过 · P0 · 用量、模型身份和检索计费无法自证

`models.ResearchClient.ask/web` 收到输入 0、输出 0、总数 30 的回执后，把 12,876 微元的预留清零。未登记模型标识的回复能当作成功答案。检索只返回错误对象时，5,000 微元预留变成已确认零费用。

仅在模型标识或已登记别名匹配、分项及总量自洽且可核价时释放差额。身份不符的答案不能进入预测。收费无法确定时保留至少原预留并标记待核对。区分明确免费与未知。金额来自测试配置和代码计价，未核验供应商账单。

复测用 `contradictory_usage`、`unapproved_reply_model`、`ambiguous_search`。

### R11 · 复测通过 · P0 · 严格出报时引用未定义的策略标识

08:14 UTC 的共享工作树里，`science.freeze_pairs` 在写入严格预测时抛出 `NameError`，整个冻结事务回滚。Ruff F821 同时定位到当时 `science.py` 第 584、746 行的 `_OFFICIAL`，涉及配对和归因。这次 27 个失败包含前置出报中断导致的连带失败。

两处都应从已验证的题目登记方案取得 policy，保持与 `_read_forecast` 一致。先复跑冻结、恢复和归因，再复跑全部审查用例。

复测用 `mid_freeze_interruption`、`verified_attribution`。

### R12 · 复测通过 · P0 · 首次发生时间变化使事后预测获得评分

先在第 4 天出报。第 8 天的完整目录显示目标第 2 天已经出现。留存后在写判定前中断。重试时同一版本的时间变为第 6 天。两份快照都命中，`settlement._proof` 只比是否发生，`_post` 按后来的时间纳入第 4 天预测，新增 5 条评分，严格评测的首次预测报告也计入 1 道已回答题。

冻结首次合格检查的目标标识、最早命中时间、证据和规则摘要。命中时间不同也要复核。时间不确定时不能把已经可知之后的预测重新判为有资格。验收要求本例为 0 条评分、0 道合格回答，复核期间不供训练使用。

对应 `settlement.py` 的 `_proof` 和 `_post`，复测用 `shifted_first_observation`。

### R14 · 复测通过 · P0 · 同一幂等键同时接受正式预测和拒答

两个相同 token 的 `issue` 在取数阶段交错，其中一份样本不足。先提交拒答时，晚到者能再提交正式预测。先提交预测时，晚到者能再写拒答，后续重放优先返回拒答。`requests` 与 `freezes` 各有唯一约束，写入时没有跨表互斥。

对所有终态共用一个幂等键和题号绑定。写入拒答或冻结的事务内检查并占有该键，后到者返回先提交的结果。两种顺序都应只有 1 条研究记录，且只有首次成功预测才有正式概率。

此前两种顺序都观察到 2 条研究记录。对应 `forecasting.py` 的 `issue`、`freeze` 和 `attempt`，复测用 `one_issue_token` 的 `refuse` 和 `forecast` 参数。

### R04 · 复测通过 · P1 · 选题回执与登记分离，日限额检查过早

`discovery.discover` 的选题、登记、首次研究入队、写回执分开提交。在插入 `discoveries` 前中断，同一 token 再跑会跳过刚选的候选，得到 2 道自主题、1 条选题回执。将每日上限设为 1，在首次选题等待中完成另一次选题，也能落下 2 道题。

外部读操作置于事务外，写事务内重查 token、当日配额和同系列活动题，原子提交选择、登记和首次研究任务。重试返回最初 qid。

复测用 `discovery_retries`、`two_discoveries`。

### R05 · 复测通过 · P1 · 执行确认丢失后重复登记引擎拒答

`forecasting.issue/attempt` 把样本不足保存成拒答，随后模拟任务确认丢失，租约到期重领同一任务，得到 2 条拒答。复用逻辑只查 `freezes`，无预测的拒答没有对应冻结记录。

用原任务 token 持久化终态及其研究 ID，和拒答、信号回执一起提交。重放不能重新取数、重复拒答或改成正式出报。可重试故障另记尝试。

复测用 `unacknowledged_engine_refusal`。

### R06 · 复测通过 · P1 · 已观测到的事件仍被定期刷新

`operations.watch` 已在第 20 分钟记录窗口内事件。第 37 小时 `schedule/_recent` 仍安排例行刷新，`contracts.features` 检出目标已发生，任务进入 `retry`。即时信号路径已经停止重复刷新。

调度和执行两处都根据同题、同一冻结窗口的观测停止更新。目标已发生应结束研究并等待独立揭晓，保留此前预测，不能当作网络错误重试。

复测用 `routine_update_after_observation`。

### R07 · 复测通过 · P1 · SEC 同一目录下不同表单互相干扰

`sources.Feeds.sec` 对同一 CIK 复用目录 URL。窗口内只有 10-Q，目标为 8-K Item 2.02。先读 10-Q，再核验 2.02，`settlement._proof` 按 URL 和日期匹配，误判目标消失，转入人工复核。

给快照保存适配器、表单及项目的稳定标识。历史核对按相同口径筛选，并验证每行 form 与 item。保留同表单确实冲突的复核行为。

复测用 `same_sec_url`。

### R08 · 复测通过 · P1 · 有任务运行掩盖研究、揭晓或计费停摆

`jobs.progress/heartbeat` 用任一业务成功和任一主来源最近检查判健康。已登记 27 小时且零回答，其他来源刷新加一次 `evolve` 后，独立巡检返回空告警。连续 3 次空目录相隔 4 小时仍显示 `ok`。预留 400、回执 401 微元已阻止新调用，心跳仍为 `ok`。

分开统计应研究未执行、各来源最后有效数据、应揭晓未取得合格观测、连续取数失败、计费停用。不能把正常等待与无效响应混为一类。把降级状态和原因带入心跳，验证独立巡检能感知。

复测用 `missing_research`、`settlement_outage` 的 `empty` 参数、`critical_overrun`。

### R09 · 复测通过 · P1 · 评测建题在租约失效后仍可落库

`operations.dispatch` 在研究和监视分支传递租约校验，`panel` 分支直接调用 `discovery.panel_one`。在抓取期间接管租约，旧 worker 退出码为 3，却已登记 1 道题。

在写事务内复核租约，串联登记、去重、入队并一并提交。任务结束时才检查租约无法撤回已提交的写入。

复测用 `panel_cannot_enroll`。

### R10 · 复测通过 · P1 · 自定义账本目录可能显示旧库健康状态

给私有 Dashboard 指定目录名不为 `nextgen` 的活动账本，心跳明确为 `degraded`，同时旧库路径指向已有文件。`web/server.py` 中 `/api/health` 根据目录名选择路径，返回 HTTP 200 和 `ok`。

依据显式配置和活动标记选择协议，共用新账本的健康读取逻辑。测试放在进程内，未打开旧库。

复测用 `custom_active_home_health`。

### R13 · 复测通过 · P1 · 同一事件的一个观察窗口阻断了另一题的首次研究

同一事件下，题 A 从第 1 分钟开始，题 B 从第 61 分钟开始。第 120 分钟发现第 30 分钟发布的版本。`operations.watch` 写入事件级 `observed`，`schedule` 按 event_id 跳过两题，B 的首次研究任务为 0。

给观测附题号和窗口，或逐题按留存的实际发生时间计算是否停止更新。A 等待揭晓，B 应正常研究。新发现的历史观测只能作为 B 的已知输入。

对应 `operations.py` 的 `schedule` 和 `watch`，复测用 `observation_for_one_window`。

## 其他已通过的回归场景

这些行为在审查期间随共享工作树变化。表中记录了最早观测及覆盖它的断言。生产变更不在本次写入范围内。

| 方向 | 先前问题 | 复测选择片段与验收条件 |
|---|---|---|
| 真值 | 窗口开始前的缓存被定为否，并写入 5 条评分。较早启动的揭晓还可越过新生成的人工复核，写入 1 条真值及 5 条评分。 | `pre_window_cached`、`inflight_resolution`、`disappeared`。过时快照不产生真值和评分，复核先提交后不得再写标签。首份命中后条目消失，不能据后一份判否。 |
| 时点与盲测 | 时钟从第 6 分钟回拨至第 3 分钟，信号已被提前签收。严格轮次的模型输入也曾包含非盲轮次生成的假设。这里观察到假设传入，未观察到直接传入报价数值。 | `clock_rollback`、`nonblind_hypotheses`。禁止消费未来信号，严格轮次排除非盲假设或取消严格资格。 |
| 预测真实性 | 留存快照含 8 个发布日期，适配器投影漏掉其中一个，两个间隔变成 17 天，仍能正式冻结。 | `issue_rejects_adapter`、`settlement_checks`。使用前核对留存内容，不能在检测到差异后继续发布。 |
| 中断与拒答 | 失效租约写入失败研究或触发信号。短样本拒答被重试，503 被记为拒答。已发生事件触发新一轮重复刷新。 | `lost_lease`、`watch_cannot_publish`、`engine_abstention`、`temporary_source`、`observed_event`、`settlement_outage` 的 `http` 参数。已覆盖直接路径，仍需分别看 R05、R06、R08、R09。 |
| 数据及 API 隔离 | 已启用目录丢失主库后自动开空库。指定隔离目录后，工作进程环境中保留了未选中的数据库配置。旧健康刷新在离线、禁用模型、零预算时仍尝试聊天与搜索。 | `existing_installation`、`worker_cannot_inherit`、`dashboard_probes`。使用合成环境字典、进程启动替身和旧客户端替身，只断言选定路径、开库行为、调用次数，未启动真实子进程或探针。 |
| 恢复后费用 | 正常恢复历史快照曾允许再次授权同一计费期的额度。 | `old_backup` 覆盖正常恢复和提交后中断两种时序。实际扣费、付费服务端上限及对账解锁未验证。 |

## 已验证的对照

- 冻结事务写到正式预测后中断，预测与更新一并回滚。已冻结但未确认的任务经备份恢复，旧租约失效，重新领取后复用原预测和证据，未重复取数。再次揭晓不会重复评分。超过截止时间恢复的未出报任务不会补造历史。
- 明确拒答不产生正式概率，统计对照臂仍可追溯。读取截止后取得的文档、盲测读取报价、未冻结先读取市场均被拒绝。相同内容在窗口结束后有新鲜核查记录时仍可证明未发生。
- 账本重新打开后预留仍然有效，每日上限、每月上限、跟踪保留额度、超时保留和空回答拒绝有独立对照。公共模式未注册 v2 路由，内部 v2 仅有读操作，回放响应为 `no-store`。断言覆盖被测接口和本地账本，不构成对服务端费用或部署环境的保证。

## 仍需核实的边界

以下两项依据源码判断，未执行真实入口，也未读取宿主配置。

- **P1 · 工作进程的数据库选择**　`jobs.run_one` 过滤子进程环境变量后，工作进程入口仍调用默认 `Config()`，配置加载可能重新选择数据库。建议明确传递后端选择并禁止隔离 worker 从默认配置重新推断。
- **P0 · 外部对话费用**　`scripts/pi_agent.py` 启动外部对话时，需保证对话模型自身与预测工具共用费用控制，或限定使用本地模型。代码审查没有看到外层对话对新账本预留额度的明确调用，不能据此断言已发生真实超费。

仅验证 SQLite。PostgreSQL 锁竞争、真实断电、真实网络和账单、历史数据质量、恢复点之后的数据损失量均未验证。对已持久化的可疑标签建议追加排除记录，复核前停止纳入正式评测和训练，保留原始承诺及审计链。

## 简单来说

事件发生时间决定预测有没有资格计分，同一次请求只能留下一个结果。同一事件下的不同问题仍要按各自窗口独立跟踪。
