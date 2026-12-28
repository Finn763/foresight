# 前瞻评测与策略实验

## 研究方法对照与部署约束

正式概率与研究概率分别保存。初始正式策略是领域模型加恒等校准。模型给出的条件概率只构成独立研究臂。看到某次个例恰好更接近结果，不会改变下一次正式策略。

`foresight-lab ablations` 展示登记在 `research-design-1` 下的局部对照。它只针对协议生效后新登记的独立评测题。原始研究先独立出报，另一个低优先级任务只拿到当时的请求体和相同的本机模型，按事件分组分别移除补充资料、正反案例、显式基准率摘要或先前记忆。保留原始观察，即使去掉摘要，模型仍可能从原始观察估算基准率。实验只衡量材料对最后一次合成的影响，无法衡量整套研究规划的因果效果。

* 在建题时按事件编号的固定散列分配一种条件。每日最多四个新事件，排除短时验收、可匹配报价的题和提前量不足的题。同一事件只允许一个问题进入。只有确实使用过该材料的首个合格单模型盲测研究可绑定。
* 两次判断距原始信息截止最多 20 分钟，且至少提前七天。去除材料后会同步约束可引用的证据编号和驱动变量。重新读取本机模型收据，复算请求、模型身份、条件概率、时间和资格。撤销盲测、早知结果、同事件已公开、证据矛盾和晚到的对照不会成为有效配对。登记或入队出错时只回滚实验保存点，保留正式冻结和错误分类。
* 观察期 365 天。已绑定、可核验的题保留在服务分母，缺少对照或拒答用 0.5。另列实际配对损失、拒答、缺失、推理时间和事件等权改善。改善值取删减后 Brier 减完整研究 Brier，正数表示完整研究臂在该子集误差更小。四个区间各按 0.0125 计算，只作诊断。它们没有获得正式声明或策略晋升权。
* 看板的“策略实验”选“独立评测”查看，pi 询问实验也能读到。首次出现数据的时间取账本内的真实登记和任务执行时间。切换程序版本不会对早已签发的题回填对照。

首次完整回答中的正反材料相同、输出无效或证据无法绑定，记作无效，不能重抽直到得到想要的判断。2026-12-27 时一个案例发生在 Gradio 的删减对照，历史三次尝试均保留，重放只使用首次完整回执。服务分母保留无效项，不能计作真实配对。首个成功对照为 LangChain，完整研究 67.8%，去掉显式基准率摘要为 26%。二者尚无可用真值。每个臂单独检查七天提前量，以真正的签发时间为准。

### 领域方法的独立候选

2026-12-27 12:34:27.915852 UTC 登记 `domain-methods-1`，实际来源是 `artifacts.method_protocol`。保存了两个候选源码摘要及版本。登记后新增的独立事件仅取首题的第一次终态，要求登记时有七天加二十分钟以上的余量。报价题、短时验收、事先已知、人工干预或无法隔离的材料不参加。方法使用专家臂实际读取的结构化官方事实，不调用外部 API 或模型，20 分钟后不追补。用 `foresight-lab challengers` 核对。

| 方法 | 历史核查 | 能否影响正式成绩 |
|---|---|---|
| [近期发行与等待时间](event-challenger-v2.md) | 留出段 642 个有标签窗口中，609 个有三方实际配对。有改善也有明显退步 | 无晋升权 |
| [稳健数值变化与波动](numeric-challenger-v2.md) | 1,805 个三方配对，695 个位于留出段 | 无晋升权 |

对照改善方向为同批专业臂 Brier 减候选 Brier。真实配对与服务分开，后者按各自缺答状态使用 0.5 替代。登记以后才发现事件提前公开时，失去提前量的判断不能作为实际作答，已经事前分配的服务题仍在分母。明确拒答取真实签发时刻，真正遗漏才等到允许出报的窗口关闭。对照期为 365 天，每方法 α 为 0.025。300 事件、95% 覆盖、0.015 最小改善是诊断参照，通过参照也不会升级。

### 历史暴露与诊断

实际签发、对应题首次公开、同事件最早有效公开以及历史暴露分别记录。旧真值撤销后，历史暴露仍会影响样本外资格。已关闭的年度记录按当时能够核验的材料重建，当前授权另受后续争议约束。时间窗不足七天的短时链路检查单列，不能用于训练。旧归因原文在账本内保持不动。详见[评测时钟](metric-clocks-v2.md)和[晋升与回退复核](science-corrections-v2.md)。

在首个真实候选试验出现前，2026-12-27 09:48 UTC 登记了 `deployment-safety-20261227`。对外声明与实际晋升还须通过 `governance.py`，它只能否决。按计划截止日聚类时改善区间下界须大于登记改善幅度，按真实公开日聚类时下界须大于零。依次等前一事件核验后再选下一事件的非重叠序列至少有八个事件且平均改善为正。至少覆盖三个季度，至少四分之三的季度改善为正。多来源比较剔除最大来源后仍要求正改善。这些压力检验没有改变既有分数，也无法保证所有宏观共振或选择偏差已消除。

`metrics.py` 和 `evolution.py` 只处理内存数据，`science.py` 负责对接不可变账本。所有时间参数均为带时区的 UTC `datetime`，ID 用非空字符串，结果可用 `json.dumps(result, allow_nan=False)` 落库。演练单独运行 `python -X utf8 -m predictor.nextgen.evolution demo`，或调用 `run_demo()`，不读写数据库。

## 账本接入

直接使用已经绑定目标账本的 `Ledger`。数据库版沿用 001、002、003 三版表结构，不需要另做迁移。只读操作从单次事务快照提取数据，写操作复用账本的互斥事务。模块不申请模型、不发起外部请求，也不自行查找数据库。

```python
from predictor.nextgen import science

summary = science.report(db)
primary = science.report(db, "benchmark", "7d", "baseline", strict=True, arm="official")
view = science.dashboard(db, "autonomous", "first")
changes = science.evolve(db)
```

| 入口 | 调用时机与保证 |
| --- | --- |
| `active_strategy(t, domain, cohort)` | 生成正式概率前，从当前事务读取按领域和队列隔离的最新有效策略。没有通过验证的候选时返回 `identity`。对晋升标签的排除会在下次演化轮前阻止该策略继续生效。 |
| `freeze_pairs(t, qid, freeze_id, issued_at, cutoff, raw, baseline, specialist)` | 在同一事务写入正式冻结组和四个必需的臂之后调用。原始输入是未经本轮变换的概率。逐项核验题号、时刻和输入，配对写入 `experiment_pairs`。返回本次新增行数，幂等重试为 0，冲突由调用事务回滚。 |
| `evolve(db)` | 在独立核验或撤销落库后运行。每轮在同一个写事务中追加归因、实验、决策、经验和告警。返回本次实际新增的 `attributions/registered/testing/promoted/retired/rolled_back/decisions/lessons/alerts` 数量。登记必须晚于所用真值的核验时刻，同一时刻刚落库的归因可在后续轮次登记。 |
| `report(db, cohort="autonomous", horizon="first", reference="baseline", *, strict=True, arm="official")` | 返回完整评测及 `annual`、`exploratory`、`research`、`refusals`、`disputed`、`alpha_family`、`alpha`。各领域成绩在 `domains`，逐题主截面在 `primary_rows`。 |
| `dashboard(db, cohort, horizon)` | 返回 `metrics/experiments/lessons/errors`。总分取全部可评分题的服务表现。比较行的 Brier 取同组对照，`delta` 取对照减正式服务的事件等权损失，正值表示正式服务较优。无配对时区间两端均为空。用户队列按实际非盲服务呈现并明确标记。 |

每道题按注册表绑定的 `cohorts.id`、原始计划、策略版本和检验日期评测。读取时逐项核对当前授权计划或原版 `prospective-1 / policy-v1` 计划，题目登记必须与批次一致。保留既有 365 天检验时钟，禁止用新面板参数解释旧批次。不同批次的综合表现只供描述，正式结论查各自的 `annual`。原版仅登记了 `benchmark` 队列、`official` 对 `baseline`、严格盲测、提前 7 天的主检验。

### 原面板、扩展面板与独立对照

原 12 系列继续使用 `PLAN`。扩展主体使用 `PANEL_PLAN`，选题标识为 `independent extension 2026-12-27`。两个窗口分别按登记的 UTC 时刻起算，以各自的检验截面为准。选题标识中的日期不能代替实际登记时间。扩展面板核对开窗前已冻结的 `panel_protocol` 登记、题源、主对照和辅助对照清单。缺登记时只展示成绩，事后不能补成正式声明。

| 检验 | 冻结分母 | 时钟 | 全局检验号 |
| --- | --- | --- | --- |
| 原面板主检验 | 仅原窗口题目，正式服务对统计基线 | 各自原登记时钟 | 第 j 个原窗口用 `2j−1` |
| 策略挑战 | 本领域、本队列的新事件 | 实验登记时钟 | 新登记用 `8k+2` |
| 扩展面板主检验 | 仅扩展主体，正式服务对统计基线 | 扩展登记时钟 | `8k+4` |
| 零样本独立检验 | 扩展窗口的全部适用题，要求真实模型回答及调用记录 | 扩展登记时钟 | `8k+6` |
| 市场独立检验 | 仅在扩展开窗后、检验时点前新登记的原 `PLAN` 可匹配失业率题 | 扩展登记时钟 | `8k+8` |

原窗口的 j 从 1 开始，偶数号的 k 从 0 开始。原有实验编号不变。历史实验占用扩展窗口的任一编号时，扩展检验整组跳过该区段。新策略取大于既有实验编号的首个 `8k+2`。所有编号共用 0.05 的可求和预算，不借用主检验预算，不因缺样、回退或换队列重新分配。

调用 `science.report(db, "benchmark", "7d")` 后，逐个检查 `annual` 的 `cohort_id`、`selection`、`plan` 和 `alpha`。扩展窗口的 `independent_tests` 下分别有 `zero_shot` 和 `market`。指定第四个参数为这两个臂名之一，返回独立辅助检验和逐题数据。重叠期优先显示最先到期的开放辅助窗口，全部到期后显示最近一期。主视图优先保留原面板，多个原窗口的合并仅供描述。任何扩展主体都不能补足原主检验的独立事件数。

零样本只接受冻结在同一截面的真实 `zero_shot` 预测。研究记录中的唯一调用 ID 须对应同题的 `local_calls`，或有成功计量收据的 `model_calls`。`research-1.1`、`research-1.2` 和 `research-1.3` 使用相同零样本系统提示，研究记录的版本必须与签发臂完全一致。逐项验证调用时钟、模型、系统提示、无工具请求格式、仅含冻结合同和时间的用户输入、合同摘要与响应概率。模板被改写、附加历史或赔率、缺调用、跨组复用、输出不同或晚到，均不构成有效配对。可通过逐题 `model_call_id` 和 `request_digest` 追溯。`foresight-lab research-check` 另行核对所有签发的收据，不能赋予原面板或自主选题辅助检验资格。

市场题单由登记时的 `macro:UNRATE`、美国失业率首发、严格大于的方向、精度、参考月、来源与可构造的合约代码确定。先锁题单再查看报价。原面板可在扩展期内换年度，符合条件的新题仍使用各自的原登记归属。扩展窗口交叠时，市场题只分给满足 `扩展开窗 < 建题登记 < 原定截止 ≤ 扩展检验时刻` 的最早窗口，后来开窗不能追收旧题。市场辅助检验只读取同期原题，不更改其原年度判定。尚无完全匹配登记的 PAYEMS 和扩展主体都不进入市场分母。每月一个独立失业率事件无法在 365 天内达到 300 个事件，保留原门槛并报告样本不足。

两个辅助检验分别用 `reference_audit` 展示真实配对、未配对、适用范围及原始批次。缺调用、缺报价、无效收据和服务漏答均不从适用题单删除。只有全部适用题完整核验、真实答案齐全且该项单独通过全部统计门槛，才可对该项声明优势。任何一项通过都不能代替其他检验。

看板比较行的 `selection` 和 `source_selection` 分别说明检验时钟和题目来源。`question_ids` 列出该行配对交集，`denominator` 是当前可评分题数，`coverage` 是配对数占比。比较 `service_brier` 与 `brier` 才能还原同一批事件上的增益。各行的交集可能不同，不能与主视图总分直接相减。

### 撤销与追溯

撤销真值用 `exclusions`。该题保留登记，退出评分。已经公开的关联信息仍用于防止同事件泄漏。若仅某次预测的特征或证据不合格，由上游追加一条 `artifacts` 记录，`kind` 为 `forecast_exclusion`，`detail` 形如 `{"freeze_id":"...","reason":"月度特征缺月"}`，`created_at` 为实际排除时间。ID 由写入方分配。这里不生成记录，不改动冻结组、标签和分数。

排除生效后，同一冻结组的所有臂均未合格。待决题仍待决。该组若为所选答案，核验后记作 `disqualified`，以登记替代概率评估整体服务，保留实际成本。不能回找更早的答案，也不能用于同组对照、样本外得分、归因支持、晋升或监测。其他截面若选中未被排除的独立冻结组，仍可评测。报告和看板提供 `excluded_freezes`，它计冻结组，`disqualified` 计当前截面的题。

仅撤销隔离资格时，追加同格式的 `blind_exclusion`，按 `created_at` 生效。同组各臂的有效盲测标记均为假。严格截面若原先选中该组，只记未合格及服务替代值，不能退回旧的盲测回答。非严格描述保留真实概率、对照与成本。该组不能进入策略候选、影子实验、晋升或监测。两种排除同时存在时按更严格的整组排除执行。

在正式签发前调用 `active_strategy(t, domain, cohort, cutoff)` 可检查研究截止后的策略切换。冻结配对时再次检查。默认读当前事务已提交的撤销，禁止因研究开始得早而继续使用已撤销的策略。训练支持、验证或监测证据失效时，授权立即停止，相关后继同样失效。看板用 `suspended` 区分最后一次决策和当前授权，隐藏失效的增益与经验，下一次演化追加终止或保护性回退。

宏观首发还要在建题时钟检查当时已经存在的官方日程。若已知时刻与冻结规则冲突，或存在逐题 `calendar_review` 历史冲突，暂停严格配对或隔离既有核验，不能用同一日期的首报记录证明日内时刻。旧库缺日历档案时不从后来的抓取反推早期日历。这里不会重新签发、改写截止或回填分数。

### 尝试与成本

逐题计费使用两类时钟。预留发生时间决定费用属于哪个信息截面，可见的计费或人工确认回执决定报告当时能否确定金额。丢失租约、无效回答和重试也可能产生费用。融合查看对应独立冻结前的研究开销。参见[按题归属与恢复](metering-v2.md)和[跨年边界](science-corrections-v2.md)。

研究记录单列 `forecast/refuse/failed/defer` 和拒答原因。按研究 ID 或冻结组还原尝试。正式服务与 Agent 各自展示非零样本调用的研究费用，汇总两臂须扣除共用部分。零样本调用单独计费，不重复计入已冻结的零样本答案。明确的 Agent 拒答记入该臂，未调用 Agent 的引擎拒答只记入正式服务。失败或延迟不算明确拒答。微元除以一百万得到人民币元，缺失费用保持空值。

### 市场时间与价格

独立臂与报价须同题、同组、同信息截止。先冻结独立臂，再读取并签发报价，原计划允许的签发间隔为 `(0, 300]` 秒，读取时的响应年龄为 `[0, 90]` 秒。要求有效双边价、价差至多 0.12、报价臂与双边中点精确一致。重新验证旧证据时，收据要同时匹配读取时刻和来源时间。HTTP 响应时间不能证明最后变价时间。逐题 `quote` 提供证据 ID、读取时间、响应时间、时差和价差。`quote_audit` 分列配对数、可核查收据数和各自占服务分母的比例。

内存 `evaluate` 兼容两臂均省略 `cutoff_at` 且时间完全一致的离线对齐数组，标记为 `market_clock="aligned_only"`。显式时间戳标记为 `issued_at`，账本核对读取收据后才升级为 `receipt`。内存层 `can_claim` 只判断所给数组的统计条件。对外市场优势必须另外检查 `can_claim_market`，内存层恒为假。账本要求预登记市场主对照、完整收据、严格隔离和全部主检验条件。原版计划中市场比较只供探索。

注册状态原样保存在 `experiments.plan`，每次变更后的完整状态在 `decisions.stats.state`。按决策时间和追加序号取最新状态。一个领域和队列只并行验证一个挑战者，前任策略可继续受监测。只有新出现的重复失误能发起下一轮。前任被撤销时，依赖其作为对照的后继实验也会停止。经验按 `candidate → validated → revoked` 或 `candidate → retired` 追加，界面只显示各实验的最新经验状态。历史决策和分数均不覆盖，争议题由 `exclusions` 隔离。

## 评测接口

```python
from predictor.nextgen.metrics import EvaluationPlan, Forecast, Question, evaluate

plan = EvaluationPlan(
    plan_id, registered_at, test_at, cohort,
    arm="official", reference="baseline", horizon="7d",
    question_ids=tuple(frozen_ids), training_event_ids=tuple(training_ids),
    trial_index=trial_index, strict_blind=True,
)
q = Question(question_id, event_id, domain, cohort, enrolled_at, closes_at,
             outcome=outcome, resolved_at=verified_at, verified=verified,
             known_at=first_public_result_at)
f = Forecast(question_id, group_id, arm, issued_at, probability,
             cost=cost, blind=blind, cutoff_at=cutoff_at, method_version=version)
report = evaluate(plan, questions, forecasts, as_of=now)
```

传入完整登记表，包括无任何预测的题。每个 `group_id` 标识同题同一轮信息截面，`cutoff_at` 是共同信息截止时间，`issued_at` 是该臂实际冻结时间。没有回答行表示漏答，`probability=None, refused=True` 表示明确拒答。成本采用同一币种，每行填该臂本次增量费用，未知传 `None`。结果中 `horizons` 按 `first, 30d, 7d, 1d, final` 分层，`primary` 为登记截面，`can_claim` 和 `reasons` 控制主张。不同队列分别建计划，历史回放仅作描述。

把 `plan.to_dict()` 作为不可变登记载荷保存，读取后调用 `EvaluationPlan.from_dict(payload)`。以 `trial_index` 为全局检验流水号，所有主评测和实验共用同一序列。建题前登记问题 ID、队列、被测臂、对照、主截面、Brier、检验时刻、训练事件清单、替代概率和改善门槛。若只评估指定模型版本，同时冻结 `arm_version` 和 `reference_version`。未锁定版本的结果描述该协议下实际运行的服务，不能归于某个固定模型。

| 上游输入 | 对接规则 |
| --- | --- |
| `questions`、`registrations`、`events` | 用注册时间、实际截止时间、稳定的事件和题目 ID。只接受 `tech/macro/corporate/supply/price` 和 `benchmark/autonomous/user/replay`。同一事件的阈值题必须使用同一事件 ID。 |
| `resolutions`、`exclusions` | 只有独立核验且未撤销的 0/1 标签可设 `verified=True`。冲突、无效、未决、撤销都保留登记题，并设为未核验。核验时间与结果首次公开时间分列。 |
| `forecasts` | 将 `freeze_id` 传给 `group_id`。传入冻结真实时刻、信息截面、完整方法版本、布尔型 `blind` 和 `eligible`。后者表示证据、时点和方法已通过上游资格审计。 |
| `research` 的拒答及失败 | 明确拒答生成概率为空且 `refused=True` 的尝试记录。失败可记录空概率和实际尝试成本，不能伪造正式预测。 |
| 成本记账 | 例如统一将人民币微元除以一百万。只列单臂单次新增费用，包含无效尝试。共用费用按登记的归集口径处理。汇总跨臂成本前需消除重复归集。 |

臂名为 `baseline`、`zero_shot`、`agent`、`specialist`、`market`、`blend`、`raw`、`calibrated`、`official`。每个计划仅有一项主对照。要分别判断是否超过简单基线、普通大模型和市场，须分别预登记并分别通过。市场独立优势只接受 `strict_blind=True`，且市场与融合臂不能充当盲测被测臂。对照行情本身无需盲测。无法证明隔离的回答不会进入严格盲测的实际回答分数。

## 分母、样本外和费用

### 在结果公布前检查签发

运行 `foresight-lab checkpoints --horizon 7d` 可在当前开放的每个独立评测窗口中核对登记分母。另支持 `30d` 和 `1d`。输出包括短于所需提前量、晚于年度检验、已核验及其余未决的题数。未决题按题和事件分别计数。关闭的窗口请用 `report` 复查。

每道未决题的 `cutoff` 是登记的停止出报时间减去提前量。到达该时刻才标记 `locked`，之后的新预测不能填补这个截面。截止前的 `provisional_pairs` 只是当前已有同轮正式作答和基线，截止后的 `locked_pairs` 仍须等到独立揭晓才能确定实际提前量和最终计分资格。两者均不生成分数。没有答案时保留拒答、缺答或失去资格的区别。已有日程冲突、提前观测、已撤销的真值或同一事件先前暴露时，`holds` 说明风险。

严格盲测版本选择与正式评测共用 `metrics.select_versions`。仅在原先已登记的辅助范围内复验零样本和市场回执。范围外返回空值，不能解释成漏取报价。这个检查不修改登记、任务、费用、策略或预测。即使所有未决题都已配对，也不能据此判断系统优于任何对照。

### 计分规则

1. 登记范围为 `[registered_at, min(as_of, test_at))`。已有冻结题单时再取交集。检验后重放不会纳入新预测或迟到真值。未核验样本计入待决数，不构成零标签。空样本的分数、区间和比率为 `null`。
2. `too_short` 和 `due_after_test` 仅由建题日历决定。固定提前量先锁定 `T = closes_at − lead`，在相应版本和盲测流中选取不晚于 T 的最后一次实际签发，按冻结组 ID 确定同刻顺序。随后核验该次签发距最早可知时间是否仍满指定天数，恰好满足可用，差 1 微秒即否决，不重选。结果早于 T 时保留服务分母并用替代概率。恰在 T 公开时，只能描述此前已经发出且提前量足够的答案。凡结果在 T 或之前公开，均计入 `early_outcome` 并禁止整批主张或晋升。首次及最终截面按实际可知时间之前的首答和末答描述，不能作正式检验。
3. 每道可评分题进入 `service`。真实作答进 `answered`，其余标为 `missing`、`refused` 或 `disqualified`，按登记值 `fallback` 替代，默认 0.5。明确拒答率和实际覆盖率均以可评分登记题数为分母。不能通过删除没有预测的题改善成绩。对照缺失不会用 0.5 补成真实市场或模型预测。
4. `paired` 只比较两个真实答案，`service_paired` 同时包含替代答案。普通预测臂必须同题、同组、同截止、同签发时刻。完全没有被测臂行时，允许常数替代与该截面的真实非市场对照比较。没有独立冻结不进行市场配对。`primary_rows` 保留来源、状态、两侧签发时间、损失、配对增益和额外成本。额外费用为正时才计算单位额外成本的增益。
5. `training_event_ids=None` 表示训练范围不明，`()` 表示确认无训练事件。还须传入完整登记表，含其他线上队列，或提供 `prior_events` 记录每个事件最早已知时间。若同事件别题在登记或本截面任一配对臂签发时已公开，本截面全簇退出 `oos` 和 `oos_paired`，服务照计。后续更新不能污染较早截面。回放与线上分开。滚动训练要求真值在窗口起点前核验，剔除本期测试事件，绝不补造答案。
6. `domains` 和 `rolling` 是描述性分层。正式主张仅限 `benchmark` 队列中预先冻结的主提前量与主对照，要求题单无缺失、适用题已核验、无资格失败、全部事件样本外、同截面对照齐全、达到独立事件数门槛，且双侧区间下界严格超过预设改善量。题等权和事件等权覆盖率 `event_coverage` 均须达标，防止大量同事件阈值题掩盖真实漏答。默认覆盖率 95%，300 个事件，改善量 0.015。一次通过无法证明其他领域、提前量、未来时期也有优势。

## 统计口径

实际题单和条件容量分开查看。运行 `foresight-lab feasibility` 检查七天签发余量、停报风险、已决配对和假定各簇改善相等时的最小事件数。参见[样本和时钟](feasibility-v2.md)。此命令不能改变年度窗口或批准任何策略。

题等权的原始 Brier 为 `mean((p-y)²)`。对数损失用自然对数，真实类别的预测概率下限为 `1e-9`，避免无穷值。十个等宽校准箱只显示有样本的箱，1 归入最后一箱。可靠性是箱内平均预测和观察频率的加权均方差，分辨率是分箱频率对总发生率的加权方差。报告同时给出不确定性和分箱残差，以便核对

```text
原始 Brier = 可靠性 - 分辨率 + 不确定性 + 分箱残差
```

配对推断在每题算「对照 Brier − 被测 Brier」，同事件先平均，再对事件等权。增益为正表示被测臂损失较低。配对 Brier Skill Score 为 `1 − 被测损失 / 对照损失`，分子和分母使用同一批事件及相同权重。对照损失为零时留空。`delta_vs_half` 是服务相对于常数 0.5 的题等权增益，不能代替同期基准。

事件平均差在 [−1, 1] 内。采用 Choe 与 Ramdas 的有界分差经验 Bernstein 界，预测中心固定为零、跨度取 2。预定十个 λ 的有限网格，双侧和网格搜索均用并集界校正。设 `n` 为事件数，`V = Σ差值²`，`K` 为网格大小，计算

```text
ψ(λ) = (−log(1−2λ)−2λ) / 4
半宽 = minλ { [log(2K/α) + ψ(λ)V] / (nλ) }
单侧 p = min(1, minλ K exp[ψ(λ)V − nλ(平均增益 − 登记改善量)])
```

区间截在 [−1, 1]。`p_value` 是对应方向的保守上界，最小以 `exp(-700)` 呈现。区间针对这批事件按先后信息条件化的平均分差。确定性聚类依赖上游事件身份正确、预测与检验选择在结果可得前冻结。漏并的同源事件、时点污染、选择性送样会破坏解释。跨事件存在共同冲击时，事件数也不能直接当作独立同分布样本量。

多题同时签发、前题尚未核验就开始下一题时，上述顺序条件均值不能解释为每个原始签发时点的条件优势。Choe 与 Ramdas 第 4 节和附录 E 区分这两个目标。`timing_sensitivity` 先合并同事件，再按该事件最晚的预定截止 UTC 日合并，列出签发日数、首次公开日数、同时在途事件峰值、月度与季度增益，以及去掉最大题源后的增益。若 300 个不同 ID 同日截止且全部受一个冲击影响，按日诊断只有 1 组，区间为 [−1, 1]。这些诊断不额外授权晋升或回退。看不到足以支持签发时点解释的独立性或滞后设计时，只能报告登记口径下的事件分差，不能宣称签发时点的普遍预测优势。

最少事件数是一道下限，不能当作检验功效承诺。用纯算例检验边界，若每个事件的配对增益恰为 0.03、α 为 0.025，300 个事件的下界约为 −0.01682，1,000 个事件约为 0.01501。实际结果有波动、重复检验占用预算时，所需样本还可能更多。

## 策略实验接口

```python
from predictor.nextgen.evolution import (
    advance_experiment, attribute_error, predict_strategy, propose_candidates,
    register_experiment, shadow_pair,
)

attribution = attribute_error(q, probability, baseline=baseline, raw=raw)
candidates = propose_candidates(attributions)
state = register_experiment(
    candidate, experiment_id=experiment_id, registered_at=now, test_at=test_at,
    trial_index=trial_index, cohort=cohort, incumbent="identity", horizon="7d",
)
pair = shadow_pair(state, open_question, group_id=group_id, issued_at=now,
                   probability=p, baseline=baseline, specialist=specialist)
state = advance_experiment(state, pairs, questions, as_of=now)
production_p = predict_strategy(state["active_strategy"], p, domain=domain,
                                baseline=baseline, specialist=specialist)
```

实验输入的 `p` 是新旧策略共用的原始系统输出。以实验、题号和冻结组为键，在揭晓前追加影子配对。晋升前维持原策略，晋升后继续冻结配对。正式账本调用 `advance_experiment(..., complete_ledger=True)` 并提供全部队列的登记题与本实验全部配对。内存演练可增量提交整批数据，已提交批次若重送必须完整。未重送的历史批次无法检查删除，因此不能用增量接口代替正式全量重放。

### 自动归因与候选边界

`attribute_error` 接收独立揭晓题、预测概率和同截面的 `baseline`、`specialist`、`raw`。可传入 `cutoff_at` 与 `latest_evidence_at` 检查时间污染，传入 `evidence_count` 检查资料缺失。来源校验、题义审计、揭晓复核、论证检查的异常分别通过 `source_error`、`definition_error`、`resolution_error`、`reasoning_error` 传入。模型仅观察一次结果无法识别真实因果。输出是可审计的排查线索。

| `cause` | 用途 |
| --- | --- |
| `data_missing`、`source_error`、`time_leakage`、`definition_error`、`resolution_error` | 优先隔离和复核。须由独立核验层对问题记录另做排除，算法不会改写真值。 |
| `randomness`、`pending`、`ok` | 分别表示保留随机性解释、待核验和无方向错误信号，不生成候选。 |
| `base_rate_error` | 候选 `base-v1`，系统概率占 60%，同期基准率占 40%。 |
| `reasoning_error` | 候选 `expert-v1`，系统概率占 70%，同期领域模型占 30%。 |
| `model_bias` | 候选 `shrink-v1`，向 0.5 收缩 25%。 |
| `calibration_error` | 候选 `temper-v1`，将对数几率减半，保留端点。 |

同领域同类错误至少涉及 3 个不同事件才生成候选。每个候选保留支持事件、全部已见训练事件、最新训练核验时刻和可证伪假设。所有策略令牌均有固定版本和领域，例如 `base-v1:macro`。缺少指定输入或跨领域时原样返回。未知策略直接报错。不可通过载荷指定可执行代码、任意权重、评分规则、提示词或外部模型。无活动策略时使用 `identity`。

### 登记、验证和回退

- `register_experiment` 必须晚于全部训练核验。冻结假设、候选和现役策略、队列、领域、固定提前量、检验日、最少事件数和改善量。通用内存函数保留 `1d` 的默认参数。正式账本显式使用登记计划的 `7d`，隔离演练也显式选择 `7d`。状态的 `experiment_id`、`strategy`、`hypothesis` 映射实验表，完整 JSON 放入计划字段。`status`、`reason`、`stats` 和完整新状态一并追加到决策日志。以该实验最新状态驱动下一次调用。
- `shadow_pair` 在正式冻结轮中用一次输入同时计算现役和候选概率，既不额外调用模型，也不读取真值。跨队列、跨领域、训练事件、迟于指定提前量或不能在验证期内到期的题返回 `None`。已知结果的题拒绝补造。非空结果原样保存在 `experiment_pairs.pair_json`，以实验和冻结组联合去重。勿用已经切换过策略的概率作为下一次输入。
- 登记时冻结训练集。之后还要跨队列复查建题和签发时已公开的同事件信息。实验记录最早暴露时刻，撤销、遗漏或换队列都不能消除已见信息。截面用建题日历锁定，实际提前量只作否决。按同一规则选择归因样本，没有该截面时不能用更晚版本生成候选。
- 进入 `testing` 后核对已知题目、配对和真值摘要。相同输入幂等，检验前只报告计数。正式签发流决定应有的末次配对，严禁因末次漏写而退回旧配对。晋升要求全部核验、所需输入完整、全部同组配对、无提前揭晓或同事件污染、至少 300 个独立事件，且双侧置信下界严格高于 0.015。检验日只检验一次，未通过即 `retired`。
- 晋升时保留真实前任和已用事件。验证与监测逐题保存 `evidence`，包括题号、事件、窗口序号、签发时刻、冻结组、标签摘要和配对摘要。撤销或改写导致保护性回退时，清空有效累计值，保留已消耗窗口序号及历史决策，不宣称策略表现退步。
- 从实际晋升时刻起，每 90 日按登记截止时间分组，左开右闭。每事件仅使用首次所属批次。窗口末仍未核验者与漏配对一样保留在该批次，迟到真值不能改写或重进下一轮。漏跑按日历顺次补检。默认至少 50 个完整事件才可判断本期或累计损害。双侧上界严格低于 −0.015 才作统计回退。
- 若存在任何不完整事件，完整样本的均值和区间仅供描述，单侧 p 值留空。对每个不完整事件，将缺失阈值的增益按上界 +1 代入事件内平均。计算 `best_case_upper` 时，均值取这些事件上界和完整事件实测值的等权平均，平方和 V 则给每个不完整事件计 1。部分缺失时均值上界的平方可能小于实际平方，分开取界才能覆盖所有补全。累计实测值 `monitor_gains` 和未完整事件的上界 `monitor_bounds` 分开存放。缺失不能重启累计序列、重置预算或被当作真实增益。
- 正式与演练共享同一算法。演练必须使用 `demo:` 实验号、`replay` 队列和 `isolated=True` 的候选。CLI 只打印合成数据摘要，不返回可部署状态。未晋升的经验只能保存为候选，淘汰与回退是终态。若要另测，须重新登记新试验并使用新事件。
- 第 i 次全局检验预算取 `0.05 / (i(i+1))`，全序列总和不超过 0.05。实验用一半作晋升检验，另一半按第 k 个窗口 `1 / (k(k+1))` 分配，再平分给本期与累计回退检验。晋升与监测均用双侧区间作决策。回退时单侧 p 检验损害方向，区间和增益仍保持正值表示新策略更好。不可事后挑选最低 p 值、时间窗或队列。
- 数据库必须在同一事务内分配全局检验号、冻结计划、保证每个领域活动版本的顺序、追加决策并切换策略。摘要只用于发现损坏或错误重放，不提供授权认证。算法无法检测调用方在首次读取前故意省略题目、伪造时间或分裂事件，也无法保证多进程不重复分配检验号。调用方需保证只读获授权的真实数据和完整不可变快照。

## 验证与来源

`foresight-lab demo` 用四个合成训练事件提出隔离候选，在 365 天的模拟日历内对 360 个验证事件执行晋升与部署审查，另用 360 个退化事件检查 90 天回退，再用独立的 360 个验证事件走淘汰路径。每份输出标为 `official=false` 和 `isolated=true`。另有独立临时数据库的治理测试，验证共同公告日和单一来源集中可分别否决晋升。生产中尚无策略晋升。当前实库核验和实际签发见[交付报告](delivery-v2.md)。

隔离回归可在 PowerShell 运行以下命令。新增用例以 `Config.model_construct(home=tmp_path, database_url=None, provider="none")` 构造独立账本。模拟模型收据、市场快照和 300 事件数据仅用于断言统计与授权边界。未对生产数据、真实模型调用、实际市场流动性或 PostgreSQL 做验证。

```powershell
.venv/Scripts/python.exe -X utf8 -m pytest -p no:cacheprovider tests/nextgen/test_metrics.py tests/nextgen/test_evolution.py tests/nextgen/test_science.py tests/nextgen/test_science_safety.py tests/nextgen/test_science_review.py
```

运行 `.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.evolution demo` 可在无数据库与外部服务的目录验证完整路径。合成演练有单独淘汰分支，输出 `official=false`，不能作为预测成绩。

迁移前只读快照有 57 道已揭晓题完全没有预测，166 道已揭晓题有多条预测，旧臂共 2,251 行均无配对组号。对 354 条旧分数按当时表内标签做算术复核，有 1 条不符。题 69 的预测 63 为 0.56，表内真值为假，重算应得 0.3136，旧分为 0.1936，恰好对应相反标签。另有 4 条已计分记录的创建时刻不早于题目截止。该核对只说明旧分数与记录之间的一致性，无法核实标签本身。旧样本不能补造严格同期对照，原分和历史记录均不改写。真实前瞻结论须等待实际登记队列到期。

- Gneiting 与 Raftery，*Strictly Proper Scoring Rules, Prediction, and Estimation*，2007，DOI `10.1198/016214506000001437`。二元概率的适当评分及其解释。
- Murphy，*A New Vector Partition of the Probability Score*，1973，DOI `10.1175/1520-0450(1973)012<0595:ANVPOT>2.0.CO;2`。可靠性、分辨率与不确定性。
- Stephenson、Coelho 与 Jolliffe，*Two Extra Components in the Brier Score Decomposition*，2008，DOI `10.1175/2007WAF2006116.1`。连续预测分箱后要交代箱内误差。
- Choe 与 Ramdas，*Comparing Sequential Forecasters*，DOI `10.1287/opre.2021.0792`，arXiv `2110.00115` 定理 2、3。有界分差的区间和序贯检验。有限网格、事件聚合、门槛和预算分配由本协议预先选定。
- Tashman，*Out-of-sample tests of forecasting accuracy: an analysis and review*，2000，DOI `10.1016/S0169-2070(00)00065-0`。滚动起点和样本外测试。
