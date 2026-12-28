# 新协议独立预测科学审查

## 修复后复验

初审末次复验留下的两条合并发布反例已修复。合并发布的周度记录按实际发布日检查可见性，无法在同批公布前取得输入的窗口不得评分。2026-12-27 15:05 UTC 结束的项目回归中，`test_science_review.py` 98 例全部通过。之后还复核了[提前量和跨队列时钟](metric-clocks-v2.md)及[实验晋升与回退](science-corrections-v2.md)。

初审关于同源冲击、存活偏差和容量的限制仍然成立。原面板与扩展面板独立计时，不把新增系列补入原窗口。尚无足够的真实已决数据支持优势声明。以下保留各项在初次复现时的结果和建议。

## 初审记录

审查日期为 2026-12-27 UTC。对象是共享工作树中 `predictor.nextgen` 的前瞻协议、研究和评测路径，以及它们调用的 ForecastBench 匹配器。按预测、判定、评分和实验的实际数据流审查。行号为首次阅读时的位置，函数名为复查锚点。未看生产账本、历史私有数据或运行凭据，未调用真实模型。以下例子均为确定性合成反例或容量计算，不代表实盘表现、实际污染率或已发生的数据事故。

**审查意见**　可以继续做隔离的前瞻观测。暂缓发布“稳定超越基线、普通模型和市场”的结论。建议在说明共同冲击和延迟揭晓下的检验目标、核验有效样本数之前，继续让新策略只作影子预测。保留旧批次、争议记录与未完成的题。变更目标、时间、样本选择或统计设计时另行前瞻登记，不能回填漏报或事后降低门槛。

## 复验结论与优先级

本报告保留每个问题**首次复现时**的现象与改法，下面的状态表用于判断最后复验时还剩哪些问题。共享工作树在审查中持续更新，生产代码的变化由主开发方完成。通过指所列反例和相应对照在复验时满足断言，不表示已检查生产存量、所有异常组合或真实预测表现。

**离线复验（2026-12-27 09:39 UTC）**　新增 64 个测试函数，共 98 个用例，96 通过、2 失败。包含新增用例的 20 个文件联合回归共 931 项，929 通过、2 失败。既有 833 项通过。两次失败集合相同，无跳过、无预期失败。新增测试通过 Ruff 检查和格式核对。仅需复现剩余问题时，在下文单文件命令末尾追加 `-k "simultaneously_published_weeks or simultaneous-release"`，已确认只选中这两个失败分支。S42 与 S44 在原油路径上涉及同一个样本，不应重复计算影响。

| 仍失败的用例 | 从哪里改 | 最小验收条件 |
| --- | --- | --- |
| `test_gas_replay_cannot_predict_the_second_of_two_simultaneously_published_weeks` | `sources.gas_release`、`replay._origins` 和 `replay._assess` | 保留 2023-11-10 调查周的排除记录，原始归档的前一期在目标公布前不可得，不能产生配对或服务分。 |
| `test_crude_inventory_replay_and_supplement_agree_on_pre_release_inputs[simultaneous-release]` | `transport._issue`、`expansion._weekly_samples` 和共享评分入口 | 同批次上周数值不可用时，原油库存适配器直接汇总和补充报告均应为 0 对。若保留原始观测供审计，必须独立记录样本失格。 |

| 级别与状态 | 编号 | 决策与验收 |
| --- | --- | --- |
| P0 · 反例已通过 | S01、S05、S06、S07、S23、S29、S31、S40 | 旧缓存不能认证阴性，实际揭晓时间不能反选答案，已知事件不能晋升，相关冲突要全量隔离。提前公告与补发文件不能把短提前量改长。撤销已传递到依赖上一轮假设的严格配对与独立核验。 |
| P1 · 统计设计仍有限制 | S04、S22 | 原面板约束下最多 289 题，市场年度约 12 个事件，均不足 300。扩展面板理论合计 1,027，仍需估算失访、早发、去重和依赖。共同冲击诊断尚未约束优势声明和晋升。 |
| P1 · 本轮仍可复现 | S42、S44 | 2023 年 11 月因 EIA 系统升级，两期数据合并发布。直接回放天然气、原油库存时各计入一对无法前瞻作答的样本。原油补充报告已单独排除。 |
| P1 · 反例已通过 | S02、S03、S08–S16、S18–S21、S24–S28、S30、S32–S36、S38、S39、S41、S43 | 维持严格研究与普通研究分流，绑定策略和日历版本、事件与观测键、实际配对时钟、回放切片、年度市场归属和来源证据。 |
| P2 · 反例已通过 | S17、S37 | 明确拒答与成本已能从离线调用收据分别还原。事件解释不再混用天与微秒。 |

**最重要的复现**　S05 在没有早期信号的情况下把 0.41 的首次 Brier 变成 0.01 并产生优势声明。S31 能将仅提前 1 天的事件放入 7 日比较。这两项反例在复验中均被挡住。S22 则说明即便每个标签都准确，多个合约来自一次共同冲击时，按题号或事件号计算的区间仍可能夸大证据。

## 首批复现与修复顺序

### P0 · S01　过期事件目录被认证为正式阴性

- `sources.Feeds.request` 只限制超前的服务器时间，`settlement._reported` 第 29–39 行检查抓取时间、起始覆盖和宽限期，`_proof` 第 134–141 行自行生成发布时刻并写 `complete=True`。即使来源快照早于窗口开端，重新拿到旧字节也能得到正式 0。此后 `settle` 复用原判，错误可传播到评分、归因和实验。
- 复现 `test_negative_event_needs_post_window_source_coverage`。2026-12-15 12:00 UTC 缓存一份发行目录，问题从 12:01 开始，14 日窗口结束三天后再次取到原缓存，状态为 `verified`、结果为 0。若确实在窗口后重新验证同一列表，阴性可以成立，故同时保留新鲜对照。
- 建议逐次绑定请求收据、来源时间、分页/覆盖证明和可核验的截止水位。以本次检查证明覆盖窗口终点，不能拿去重对象的首次抓取时间或本机时间代替。缺少证明时待决，已有冲突时复核。测试应覆盖旧缓存、有效重新验证、缺时间、分页截断和后续补登。

### P1 · S02　市场触发的研究记忆重新进入严格盲测

- `forecasting.issue` 第 176–179 行只看本轮信号和建题来源。`research.investigate` 第 335–370 行按题取最近假设，不筛来源轮的盲测标记，再交给 `_judge`。历史假设没有纳入本轮证据资格审查。`operations.schedule` 的最近更新时间同样混合两类研究。
- 复现 `test_market_triggered_hypothesis_cannot_reenter_a_strict_round`。第一轮严格，第二轮以报价证据触发并标非盲，第三轮无信号再次标严格，合成请求里却含第二轮的假设 ID。证明的是依赖关系和触发时机未隔离，未证明原始报价数值直接进入模型。当前正式概率默认跟随专业引擎，研究拒答仍可影响是否签发。
- 建议为严格轮只取截止前可证明独立的假设、案例和触发记录，单独维护严格更新时钟。保存依赖 ID 与来源轮，无法证明独立时沿依赖链降级，并从盲测、报价对照和实验中排除。

### P1 · S03　生产与回放的月度时间轴不同

- `sources.Feeds.macro` 第 325–342 行跳过缺值，`contracts.features` 第 239–249 行只检查末期早于目标，非利率月度序列一律按一步处理。`replay._origins` 遇到缺月则重置历史。`engines._macro` 和变化基线都按相邻索引建模。
- `test_live_monthly_lags_cannot_bridge_a_gap_that_replay_resets` 从 2024-01 至 2026-11 删除 2025-10。生产取 34 期，回放取连续 13 期，前者把两个月视为一个月，后者达不到模型最少误差数。`test_monthly_model_must_not_treat_an_older_release_as_the_immediate_lag` 对已冻结的 2026-12 目标重取历史，末期退至 2026-10 仍输出一步预测。
- 共用按月校验和切片逻辑，先验证序列、观察月、版本与可得时间，取连续尾段或明确拒答。多步预测须单独声明跨度。同步裁剪反例日期索引、输入摘要和统计参数，避免只裁剪数值。首报的水平变化也不能改称当期公告的环比增量。

### P1 · S04　原面板在首个检验周期内无法达到登记门槛

`events.PLAN` 要求 365 天内提前 7 天、至少 300 个事件。`discovery.panel_one/_live` 每系列仅一轮在途，常规流程要等窗口结束后才能判定。以 2026-12-27 启动、只按已落地的 2027 年日历和 12 个固定系列计算，假设每轮无间隔、无漏答、无提前揭晓、无争议、每题独立，仍有以下乐观上界。

| 领域 | 可用题数上界 | 推导 |
| --- | ---: | --- |
| 科技 | 36 | 14 日和 35 日窗口分别最多 26、10 轮 |
| 企业 | 18 | 35 日和 45 日分别最多 10、8 轮 |
| 宏观 | 44 | 三条月度序列各 12 期，按原静态表的 8 场会议计算。排除策略会议后减 1 |
| 供应 | 88 | BIS 按纽约 10 个日历日最多 36 轮，周报即便每轮有 7 个整日最多 52 轮 |
| 价格 | 104 | 两系列各按恰好满足 7 日提前量计算，各最多 52 轮 |
| **合计** | **290** | 排除 2027 年 10 月策略会议后为 289。事件复用、正常周报不足 7 日和提前触及还会压低实际数目 |

实际每领域、每队列独立晋升，不能把这 290 题合并用于某个领域。建议在新批次登记前模拟可评分事件数、覆盖率、检验功效与失访，扩大独立题源或延长新协议窗口。保持既有门槛和原年度结论。原方案中普通模型与市场只列为其他对照，`science._assess` 仅对正式臂与统计基线开放主检验。审查期间新增的独立检验见下文 S04 复核。

## 影响优势声明、晋升或真值的其他问题

### P0 · S05　用实际揭晓日倒推主截面，可事后挑出看似准确的一轮

`metrics.Question.deadline` 取原截止与首次可知时间的较早者，`evaluate` 第 712–719 行再倒推提前量。`evolution._statistics` 第 651–659 行重复此选择。`early_outcome` 仅拦截登记后不足 7 日即揭晓的题。若提前揭晓时距登记超过 7 日，规则仍可能按结果改变选用哪一轮，纵使所有概率都确实在事前发出。

`test_realized_event_time_cannot_select_the_winning_update_for_a_formal_claim` 用 300 个不同事件，统一第 1 天建题，第 22 天截止，第 2 天全报 0.9。150 个正例第 10 天发生，另 150 个未发生、在第 12 天统一更新为 0.1。基线总报 0.5。

| 组 | 实际可知日 | 回推 7 天 | 选中概率 | Brier |
| --- | ---: | ---: | ---: | ---: |
| 发生 | 10 | 3 | 0.9 | 0.01 |
| 未发生 | 22 | 15 | 0.1 | 0.01 |

首次 Brier 为 0.41，较基线差 0.16。按结果回推的 Brier 为 0.01，配对增益变成 +0.24，原实现给出 `can_claim=True`。这是**抽样时点依赖结果**，没有假设签发后篡改。正常预测服务无法在第 3 天知道哪些题应该在当日接受评分。

修复时分开报告两种问题。距实际首次可知尚有 7 日时的历史答案可作描述。正式检验应在结果出现前固定观察时刻与风险集，例如建题时的固定首次签发，或按预定日历在仍未决事件中重新定义未来窗口，按相同条件产生基线。若登记时要求全队列，已提前揭晓的题须单列并阻止原口径主张。避免事后筛掉所有提前发生的正例。实验、归因、年度声明和界面须用同一选择函数。增加价格触及、延期、第一根命中、恰好提前 7 天及差 1 微秒的双向测试。

### P0 · S06　登记后的跨队列已知事件仍能推动实验晋升

`science._load` 已构造 `prior_label_qids`，年度报告会用它排除样本外资格。`science.evolve` 和 `evolution._scope/_validate` 使用登记时冻结的训练事件集合，未吸收从登记到后续取数期间新揭晓的同事件标签。簇内平均不能解决已见标签的问题。

`test_experiment_rechecks_event_overlap_after_registration` 同时送入完整题表。第 0 天登记实验，另一队列第 10 天完成核验，评测题第 20 天登记、第 21 天签发。300 个事件的原始概率均为 0.1、基线 0.9、候选 0.42、结果均为 1，单题增益 0.4736。只改变另一队列的事件 ID，完全独立和全部重合两个分支原来都晋升。实验反例直接调用生产决策函数，没有将演练结果送进真实账本。

建议在建题、取数、封存、决策时统一按事件和时钟做资格判定。核验早于或等于登记/取数的同事件关联题须排除或冻结实验复核，包含其他队列及方案登记后才获得的标签。保存排除清单、理由和首次污染时间，时间后移不得改写早期批次。加测旧题在新题登记后、预测前才揭晓，以及核验撤销后仍已被训练读取的情况。

### P0 · S07　跨题矛盾只隔离第一个旧标签

`settlement._post` 首次冲突将新结果改为 `review`，原循环下次遇到非 `verified` 即跳出。`test_one_conflicting_price_must_quarantine_all_incompatible_sibling_labels` 对同一交易所同一期末用收盘 110 核验“大于 100”和“大于 102”，再用冲突的收盘 90 处理“大于 99”。初次结果仅隔离 1 条旧记录，仍有 1 条可评分，依赖数据库枚举顺序。

同一事务内固定新判定，收齐全部矛盾再统一送审，所有被影响的真值都退出评分、实验与校准。进一步应按标的、来源、版本、真实观测时点和统计量核对原始数值，即使两个数值恰好落在所有阈值的同一侧也要复核。原有分数可留在审计表，界面与训练视图应排除。

### P1 · S08　按已撤销的监测标签继续累计损害证据

`evolution._monitor` 比对晋升时的 `validation_labels`，但监测期的 `monitor_gains` 只保留事件平均增益。`test_revoked_monitoring_labels_cannot_keep_contributing_to_cumulative_gain` 先用合格验证集晋升，第一个 90 日窗口加入一条已核验监测样本，第二个窗口把该题恢复为未核验。累计事件数仍为 1。监测证据会影响保留与回退两种决定。

持久化每个监测批次的题号、事件、标签版本和配对摘要，逐轮比对撤销。失效时按登记规则停止、隔离受影响批次或从有效记录重新计算诊断，不能刷新已用检验预算。另查 `science.active_strategy`，在下一次 `evolve` 前也应检查候选支持事件和上游依赖的撤销。

### P1 · S09　策略读取越过声明的信息截止

`forecasting._policy` 在签发事务内读取最新的 `science.active_strategy`，没有传入 `study.cutoff`。`test_cutoff_cannot_silently_adopt_a_strategy_promoted_after_research` 在隔离 SQLite 内用真实研究、冻结与决策序列模拟交错。研究截止为 2027-02-03 11:59 UTC，12:00 才晋升，正式概率从 0.95 变为约 0.914146，截止仍为 11:59。复验仅构造了该事务顺序，不表示线上发生过。

先按截止绑定策略版本、决策 ID 和训练截止，冻结时再做安全否决。若期间策略被撤销，应拒绝旧轮或重新取数。若用新版本，必须重建相同有效截止的全部配对臂并重新核对提前量，不能只移动时间戳。

### P1 · S10　公开查阅和正式刊登之间的预测仍被当成未知

`sources.Feeds.bis` 将同一刊登日的文号合并，`settlement._reported` 用当地刊登日零点同时表示观察与首次可知。美国联邦公报办公室会在刊登前公开文件。真实文号 2025-19858 于 2025-11-10 08:45 美东公开查阅，11 月 12 日刊登。离线重建的 `test_bis_public_inspection_precedes_publication_and_must_bound_eligible_time` 得到首次可知 11 月 12 日 05:00 UTC，比公开查阅晚 **39 小时 15 分钟**。测试只用模拟响应重建相关字段，未发出网络请求。

仍可按刊登日判断事件归属，但须按文号另查公开查阅时刻、计划刊登日、取消和更正。对已公开且预定进入窗口的文件，保守截断严格签发资格，保留撤回可能性的独立合约。若无法还原最早公开时点，禁止据刊登日证明严格提前量。`test_bis_first_public_information_is_minimum_across_all_in_window_documents` 还覆盖较晚刊登的文件反而先公开的情形。

## 口径、配对和外部回放

### P1 · S11　严格市场配对需要独立的时间证据和同一标的

- `test_market_pair_excludes_reverse_order_and_late_quotes_even_with_same_group` 将报价签发相对独立臂设为 −1、+30、+301 秒。原 `metrics._select` 只看同题、同组、同截止，三个输入都配成 1 对，应为 0、1、0。此反例直接作用于内存接口，原账本读取路径已额外检查冻结、报价读取、报价时效和中点。
- `test_kalshi_ticker_alone_cannot_override_a_conflicting_reference_month` 使用 2026 年 12 月失业率题，合约编号和阈值正确，结算文字却指定 11 月，原 `market.parse` 仍接受。建议核对参考月、地区、季调、U-3、阈值含等号方向、首次发布与撤销条款，不能只验证若干关键词。
- 既有 `test_metrics.py::test_market_reference_does_not_require_market_to_be_blind_but_blocks_target_leakage` 使用两个完全相同的签发时间且没有实际报价读取时间。内存兼容分支允许这一输入，不能将该测试解释为市场隔离证明。应区分“已由账本审计的配对”与“对齐后的离线数组”。保留已有测试，正式主张另设需要读取收据的入口。
- Kalshi REST 的 HTTP Date 只说明响应时间。报价和状态可有缓存，不能证明最后一次变价时间。可单列近同期快照、报价延迟、价差和配对覆盖率。若要宣称精确同步，保留有时间戳的订单簿或行情记录，以及承诺后才读取的收据。共同信息截止无法替代真实读取时钟。

### P1 · S12　市场触发能挤掉定时盲测，人工择时也能影响实验

`test_quote_triggered_refresh_cannot_suppress_the_scheduled_blind_seven_day_update` 用完整月度序列和 `httpx.MockTransport` 走 `issue → market.observe → signal → issue → schedule`。先冻结，20 秒后读 0.50，7 天截面前 90 分钟看到 0.70 并产生非盲更新，截面前 60 分钟只得到 `watch`。原 `operations.schedule` 用最近任意轮计算时钟。应分别维护盲测轮与普通轮的到期时间、去重键和待运行条件，不能让非盲任务覆盖预定盲测。同一时刻既有市场信号又有日历更新时，必须分开处理。另须验证已排队、重试中和上一轮拒答的情况。

`test_user_selected_research_time_on_autonomous_question_is_not_strict` 在结构化来源的自主题上经 `interaction.ask(action="research")` 指定重估时间，原签发仍为严格盲测。基准题手动重报已经受限，风险集中在自主队列及其同域实验。建议由可信调度入口传入枚举化的触发来源，交互入口、人工补跑及缺少来源证明的轮默认降级。不得根据中文原因文字猜测资格。

### P1 · S13　判定时既要区分测量口径，也要检查原始取值

- `test_close_over_barrier_implies_touch_inside_the_same_venue_window` 用 Coinbase 同品种、同粒度、同版本的收盘与包含这根 K 线的触及窗口。最后一笔成交大于 105 必然触及大于 104。原 `rules.check_pair` 在测量类型不同时提前返回，漏报矛盾。反向不成立，不能将盘中高点当成收盘，也不可推断另一交易所或结算价。
- `test_conflicting_final_values_need_review_even_when_both_binary_labels_are_true` 对同一根收盘线先读 110 再读 111，分别问是否大于 100、102。两题二元结果同为 1，原实现两次都给 `verified`。单次 `rules.resolve` 能识别同版多值，但 `settlement._post` 跨题仅查看 0/1。建议按规范观测键核验同一 `final` 值，冲突的证据、题和引用者均须隔离。同一窗口的 high 和 low 属不同统计量，不应互比原值。
- 触及题只知道首根命中 K 线时，以该根开始作为最早可能触及时刻是保守做法。显示界面应注明实际首次触及在该区间内，记录的保守边界不能解释为精确成交时刻。日线无法证明阈值处恰好成交，故等于阈值的触及题应拒绝。

### P1 · S14　首发版本、公告与生效时刻的核验边界

`test_fed_vintage_known_before_decision_cannot_be_redated_to_the_meeting` 构造 2027-01-28 生效、1 月 26 日即已收录的合成利率行。原 `_reported` 把首次可知时刻强制设为计划会议日 1 月 27 日 19:00 UTC。应保守取早或复核。此为日期冲突场景，并非有关未来利率的事实。美联储历史实施说明显示公告日和生效日可不同。FRED 的 `output_type=4` 请求的是初版，ALFRED 日粒度记录不提供公告秒级证明。会议日同日是否提前仍需带时间的原始公告。

`test_declared_initial_release_cannot_be_satisfied_by_a_marked_revision` 与 `test_first_release_revision_flag_also_excludes_policy_rate_features` 分别把明确的 `revised=True` 传给宏观判定和政策利率特征入口。两者最初均接受。正常宏观适配器已指定 `output_type=4`，这两例是适配器输出自相矛盾时的防御检查，不能据此断言生产抓到了修订值。应在分支前统一检查首发标记、日历、有效日和版本可得时间。BLS 当前序列只可交叉核验，发生修订后应定位原发布档案，冲突未消除前不自动取最新值。

### P1 · S15　分段模型的新起点、解释样本和回放清单

共享修复引入缺月前连续分段后，对新实现追加三项验证。

| 用例 | 实测问题 | 修复与验收 |
| --- | --- | --- |
| `test_segmented_ar_forecast_uses_the_current_level_after_a_missing_month` | 旧段 1…21 每月 +1，缺一月，当前段只含 70。模型保留了以 21 为起点的预测 22 | 回归拟合仅用可比较的 20 段变化，最终位置必须代入最新 70，得到 71，或明确拒答 |
| `test_segmented_research_can_compute_a_reference_class_with_one_new_observation` | 模型已产生结果，`research.outside_view` 却对空变化数组取中位数 | 只汇总段内有效变化，最新 70，中位变化 +1，变动反例与日期也要对应 |
| `test_segmented_replay_provenance_covers_every_observation_used` | 实际用前 32 行，回放只记切片 [21,32)，按文档还原得不到原特征摘要 | 分开存连续尾段与完整模型输入的切片、摘要、方法版本和缺口位置，以原始归档重新计算特征进行字节级验证 |

分段训练和仅保留连续尾段是不同方法。指标表必须明确当期使用哪一种，旧回放成绩不能直接冠以新方法名。`test_segmented_history_requires_availability_for_all_training_rows` 检查 `available_at` 长度须与实际使用的所有段对应，避免只检查尾段而把时间摘要解读为全量证明。

### P1 · S16　回放目标的首次可知与跨期事件分组

- `test_bis_replay_excludes_publicly_filed_target_before_forecast` 对 S10 的同一公开文件在 2025-11-11 04:59 UTC 起报，归档中有更早公开时间。原 `replay._assess` 仅按正式刊登日算正例，仍记为 `verified`。应在预测之前固定起点，在裁决时排除已知目标，分别报告缺少公开证据和明确提前公开。不能用处理历史的逻辑时钟冒充当时抓取的证明。
- `test_forecastbench_same_contract_is_purged_despite_changed_question_wording` 发现同一 Polymarket 合约 777 跨期改名导致 `_event` 分裂。`test_forecastbench_numeric_contracts_do_not_split_a_threshold_family` 检查相反错误，按纯数字合约 ID 分组会把 777/778 的两个阈值拆成两个事件，旧同族阈值 776 还会进入基线训练。两例分别约束跨期同一性与跨阈值同一性。
- `test_forecastbench_report_does_not_recount_renamed_market_across_rounds` 进一步从 `prepare` 运行至 `summarize`，原辅助函数已能识别 777，最终报告仍按题干给两个簇。建议在不读结果的前提下，用稳定来源及合约 ID、可审计的题族关系生成连通分组，供训练剔除、逐期结果、总体表和聚类检验共用。保持同一合约两期各一次题等权成绩，事件计数只能为 1。不要无差别抹去年份、选区和地区编号。

### P2 · S17　研究臂的明确拒答被记成漏答，单题成本也丢失

`test_explicit_agent_refusal_and_cost_are_not_silently_treated_as_no_attempt` 产生一轮明确的研究拒答，合成调用记录为 50,000 微元，仍有真实统计基线。查询 `science.report(..., arm="agent")` 应得到拒答 1、缺失 0、成本 0.05 元，原结果为 0、1、空。原 `_load` 只给 `official` 补尝试行。应按实际调用的臂和尝试 ID 建账，区分模型未启用、领域引擎先拒答、调用失败、模型明确拒答。共用成本只在汇总时分摊一次。金额为测试输入，不涉及真实扣费。

## 时间和扩展面板的追加检查

### P1 · S18　天然气节假日回放使用了当时尚未公开的上期初值

`replay._origins` 将上期调查周的周五加 8 天作为固定起报日，`replay` 再按调查周加 13 天构造下一次常规发布。真实延迟可使特征日期越界。

`test_gas_replay_never_uses_delayed_christmas_report_before_release` 构造 262 个连续周，数量均为合成值。2025-12-19 对应的圣诞周报告实际延至 12 月 29 日美东 12:00，下一期在 12 月 31 日美东 12:00。原回放已于 12 月 27 日 05:00 UTC 使用前者作为最新输入，早了 **60 小时**。即使只用首发数值，错误的时间排序仍会泄漏信息。

逐周绑定实际发布时间及日历版本。先生成固定起报时刻，历史只留此前可得的周报。原时刻不满足条件的目标应保留排除记录，或在新方案中提前定义等候发布后再起报的规则，记录实际提前量。缺少历史发布时间只允许作明确标识的敏感性分析。生产天然气周报对下次发布日期统一配 10:30，也需核对假期的 12:00 等例外。

### P1 · S19　监管目录延迟被错误计为已知无事件的等待

`test_registry_delay_cannot_be_counted_as_confirmed_event_free_survival` 给 `expansion.fetch/propose` 一份合成 openFDA 目录。最后已收录决定为 2026-11-14，索引日期 11 月 15 日，12 月 15 日重新获取。通用 `contracts.features` 将次日窗口起点减去最近事件，得到 `age_steps=32`。即使把索引当日完全视为已覆盖，也只证明了最多两日。新抓取时间并不代表审批目录已经覆盖到起报时刻。FDIC 的生效日、处理日和索引时间亦应分列。

建议按历史可见版本建立已覆盖区间，未覆盖段应边际化潜在事件、改用带报告滞后的固定日历窗口频率，或者拒答。直接把等待期截短却仍然预测从旧索引开始的下一段，会改变目标。回放中的 FDA +31 日、FDIC 处理后 +7 日属于近似，需按实际可得日期审计并做滞后敏感性分析。监管阴性标签需要额外 45/60 日索引成熟期，年度停止入组日期也要留出该时间，否则年末未决与正例会不对称。

### P1 · S20　事件时间换算使右开边界变成命中

`test_event_history_exact_right_boundary_matches_half_open_resolution_rule` 令最后一次发布在 12:00:59，窗口 12:01:00 开始、持续 14 日。五个历史间隔恰为 14 日加 1 秒。按 `[start,end)`，五次都在窗口右端，命中数应为 0。原模型命中率却为 1，前后各差 1 秒的对照正确。原因是先分别换算成浮点天数，再在 `engines._event` 将串行化后的两段十进制天数相加。两条路径的舍入误差方向不同。

建议生产合约、模型、基准率说明和反例搜索统一用整数微秒作时间比较，只在展示和连续风险函数内换成天数。至少覆盖左右端点、端点两侧各一微秒、夏令时和时区转换。不能用任意全局容差把临界前的有效样本排除。

### P1 · S21　维护触发的重报与历史缺证据的单侧选择

- `test_owner_quarantine_does_not_create_a_manual_strict_benchmark_update` 在真实临时 SQLite 上执行 `operations.quarantine → jobs.claim → operations.dispatch`，原轮已被正确隔离，但人工选择时点产生的补偿任务仍签发为严格盲测。应让任务携带不可丢失的人工来源，单列服务更新，或等待下一次预登记的独立研究。旧轮失格时保持原批次失格，不得回头另选对成绩更有利的一轮。
- `test_unavailable_publication_clocks_cannot_produce_an_all_negative_bis_series` 对同一份缺预公开时间的归档，两个可观察窗口中一正一负。修正“已公开目标”后，曾出现正例全部待决、负例仍全部可评分，配对数 1、正例率 0。此时有样本也无法估计原任务的表现。缺失来源字段应先在整份归档或预定时间块上判断覆盖，再决定是否发布该分层。区分“原始事实可确认”和“提前量资格可确认”，分别报告正负目标的缺失数及最坏/最好情形。不能因真实正例率恰好为零就自动判定污染。

## 统计解释和上线条件

### P1 · S22　事件等权能去重，仍须说明共同冲击和延迟揭晓

`metrics.clustered_test` 的逐事件均值、Brier 增益符号、同权重 Brier Skill、有限网格校正和全局可求和预算与所列公式一致。关键风险在输入的可预测性和目标含义。Choe 与 Ramdas 第 4 节的顺序条件均值与附录 E 的滞后预测目标不同。若多项预测尚未揭晓时已经签发下一项，或事件同时受一个共同冲击，直接用事件 ID 排序不能证明原签发时点的平均条件优势。分箱校准图与题等权总分也不应拿来直接重算事件等权差值。

可复算的极端情形如下。300 个不同 ID 同时签发，全部依赖同一个公平二元冲击。两臂固定报 0.9 和 0.1，在签发时点期望 Brier 相同。若冲击为 1，300 个增益全为 +0.8，代入 `metrics.clustered_test([(str(i), 0.8) for i in range(300)], alpha=0.025)` 得区间约 [0.59993, 1]。冲击为 0 则得到对称负区间。因此对**签发时点无优势**的目标，若其他条件都满足，单方向误报概率可达 1/2。此算例不否定有界分差公式，也没有声称现实面板全部同向。

建议事前指定联合发布、共同政策、交易所与相关资产的分组原则，按同一揭晓批次汇总或使用与重叠结构匹配的滞后检验，保留签发批次与揭晓批次。展示按月/季度和去除高集中度来源的敏感性分析。任何统计假设无法建立时，把区间限定为探索性诊断。300 是下限。即使每个事件增益都恰为 0.03，首个年度检验 300 个事件的下界也仅约 −0.01682，仍未越过 +0.015。

复验时新增了 `metrics.timing_sensitivity`。`test_shared_shock_diagnostic_counts_one_revelation_day_for_300_synchronous_contracts` 验证这一算例的签发日和公开日各只有 1 天，最大重叠数为 300，按计划截止日分组的区间跨过 0，剔除最大来源后没有剩余事件。该诊断目前标为探索性，`metrics._claim_barriers` 和 `evolution._validate` 仍使用按事件计算的下界作决策。按日聚类只是检查之一，跨日重叠或跨日共同冲击也要处理。若保留现有检验，应明确其条件信息集，不能解释为已证明在每轮签发时可预期的优势。

### 比较与回放的使用边界

1. 前瞻服务要从登记表取分母，分别给出未决、提前可知、漏答、明确拒答、失格、实际回答与固定替代。拒答使用预先登记替代值时，不能把 0.5 填给缺失的市场或模型对照。看板上应同时显示每项比较的同题数、事件数、覆盖率和两臂在该交集的成绩。
2. 既有 `policy-v1` 的原始概率来自专业臂，Agent 有独立的条件情景臂并影响拒答。若 `raw=specialist`，向同一个专业臂再混合 30% 不提供新信息。研究策略的贡献应分别登记“有无研究”“研究能否拒答”“研究概率是否影响正式臂”，记录增量成本、失败和依赖版本。不能以正式服务胜出推断 Agent 推理带来增益。
3. 五领域回放只重用统计基线和专业臂。天然气生产特征可能含当时已知的历史修订，回放用原始值档案，两者的历史输入分布不同。原油滚动快照不能证明历史首报。PyPI、GitHub、SEC 数据存在撤回、补录或可见历史长度差异。应并排报告版本策略、覆盖时点、模型切片与拒答变化，不能把复算成功解释成历史可交易、提前可用或前瞻验证成功。
4. ForecastBench 的目标键包含题源、期次、题号和目标日，预测包中的结果只用于否决冲突。经典回放使用公开模型与经典集成，并未按当年信息运行生产研究流程。历史包、演练和旧协议均不得贡献晋升样本。 `legacy/carry` 的存档与跟踪记录须持续留在独立视图。DuckDB 导出的逐次分数不是按预登记提前量选定的独立样本。
5. 选题名单、参数和窗口应同批次冻结。现有 `selection` 名称无法单独证明当时的具体题源、停用原因、预计期数及失败的建题机会。应保存版本化的面板清单和每个应到窗口的状态，分别报告建题成功率和已登记题覆盖率。新增来源应只进入新方案，不能在观察旧成绩后变更旧检验的分母。

## 末轮复查发现和协议变更

### P0 · S23　日内公告改期已有告警，旧时钟仍可签发并得分

`test_intraday_calendar_change_can_veto_a_late_forecast_even_when_vintage_day_matches` 同时走日历刷新、签发、ALFRED 逻辑输入、BLS 模拟复核、判定、评分和最终截面。冻结题约定 2027-01-08 美东 08:30 公布。合成日历于前一日将其提前至 08:00，`calendars._compare` 已识别冲突。08:15 仍能根据未更新的上月序列签发，10:00 对应首发档案与交叉源一致，原实现给出 `verified` 和 5 条分数。未改期的 08:30 对照可以正常签发。时刻变动是测试情景，不是对 2027 年实际发布变更的断言。

`forecasting._check_open`、`settlement._reported` 和自动评分必须共同遵守最早可信边界。日粒度的 vintage 不能证明同日的具体发布时间。若官方日程提前，应暂停有风险的更新或隔离可疑时间段，核验原公告后再决定可评分范围。若延期，保留旧的签发截止，不能据改期向后补造。历史查询应重建当时日历版本，不能把最近的修订倒灌到旧签发。FOMC 日历把 2027 年 10 月会议标作策略会议，若目标是利率决定，需核对是否确有该项决定，不能只凭会议结束日期确定。

### P1 · S24　事后撤销盲测资格会重新选中更早的答案

`test_retroactive_withdrawal_cannot_replace_the_last_blind_answer_with_an_older_one` 先冻结两轮均合格的答案，核验后撤销后轮。原整轮 `forecast_exclusion` 能保留截面失格，只撤盲测的 `blind_exclusion` 却在选报前把它移出了严格流，导致原来的上一轮重新当选。后验撤销必须区别于签发时已标非盲的轮。正确处理是按原时钟和原资格确定候选，再否决已撤销者。盲测单独撤销时普通服务仍应保留这次实际回答，归因、影子实验和回退依据要同步失效。

### P1 · S25　零样本对照收据未覆盖系统提示

`test_zero_shot_receipt_checks_system_message_and_the_contract` 在隔离账本登记扩展题，仅替换模拟调用收据中的系统消息，追加一句明显的市场报价。原 `science._zero_receipts` 检查消息角色、用户合同、预测值和时间，未校验系统内容，正常与污染分支都配成 1 对。应绑定允许的系统模板、版本、模型、工具权限和规范请求摘要。对不匹配的对照禁用独立检验，同时保留合格的正式回答。此测试专门验证收据审核，未调用模型，也不证明已有模型收到类似内容。

### S04 复核　原面板和扩展面板必须分开解释

审查期间，`discovery.register_extension` 增加了独立的 `panel_protocol` 和 `PANEL_PLAN`。新面板在当时工作树中包含 28 个 PyPI、5 个 GitHub、12 个 SEC、FDA、FDIC 和 EIA 原油，共 48 个系列。同样按无人为中断、窗口无空隙、无重复簇、无提前或迟到计算，科技 728 + 75 = 803、企业 120 + 52 = 172、供应最多 52，名义合计 **1,027**。这是乐观上界。`test_fixed_panel_has_enough_slots_even_before_attrition` 逐批检查是否至少有一套实际调度的独立面板具有容量，没有把两批题数相加。

- 原 12 系列的上界经 S33 校正为 289。新系列不追加入旧窗口。新增批次即便总体名义容量足够，同一领域的晋升仍受限。就基准队列，即便把两个面板的同领域题都用于新实验，企业最多 190、供应 140、宏观 43、价格 104，均低于 300。按各系列实际提前量，正常周报会更少。不能以这一批总体超过门槛推断各领域都能自动晋升。
- 扩展登记新增独立零样本和市场检验。市场检验使用扩展登记时钟，取原面板在其后新增的、合同可匹配的 UNRATE 大于阈值题。`test_market_comparison_uses_only_new_matched_scope_even_when_quote_is_missing` 确认无报价的适用题仍留在分母，反向阈值不计。此设计每年约 12 个独立事件，不能支持 300 个事件的年度正式主张。建议在新协议预登记更多真正同口径的市场事件或更长的独立检验窗口。保留现有结果的描述性价值。
- 对每次扩容还应模拟完整年度的揭晓滞后、早发、失败与重复周期。`_claim_barriers` 中任何未决或过早揭晓都可阻断主张。一个高频发布系列就可能使整个年度检验无法通过资格门槛。先固定可在签发时判断的风险集、观察与入组停止日，按需为早发型事件单独登记方法。禁止在观察得分后从分母删题。
- 以同一举例窗口核对全局检验序号。旧年度主检验保留奇数，新实验使用 8k+2，扩展主检验、零样本和市场使用同一组剩余偶数。不能重复分配旧试验已用序号。面板切换时要展示比较所属批次。若看板主行使用原面板而零样本比较来自扩展面板，应逐行注明 `selection`、题号集合、实际配对分母和该子集上的正式臂损失，避免用户拿不同样本的两列作差。

### P1 · S26　算力榜单的联合证据时钟和十进制阈值

`test_top500_research_binds_chart_values_separately_from_publication_directory` 与 `test_top500_joined_fact_is_not_visible_at_the_earlier_catalog_request` 使用两个错开 30 秒的模拟请求，走 `compute.fetch → propose → features → Study.read` 和 `EvidenceStore.as_of`。初版读取器将目录错当成数值表，修复中间版本又将后取的数值复制到早先目录，目录到达后 1 秒即可查到 30 秒后才抓取的性能值。应分物件保存目录日期和数值图表，分别检查来源、时间与摘要，取较晚时间作为联合可用边界。若目录只有日期，不得声称知道公布秒数。

另一分支以合法固定小数 `0.00000000120` 建题，冻结后 `Decimal` 的默认字符串为科学计数法，原 `_check_rule` 重新构造时正则拒绝。应规范为固定精度字符串并复核同一规则。合成小数只是边界测试。TOP500 的 Sum 是上榜系统的 HPL Rmax 总和，讲解和告警均应限定在该样本，不外推到全球算力部署、云端可租容量或 AI 推理吞吐。

### P1 · S27　PyPI 文件没有下载地址，仍被认证为可下载

`test_pypi_no_download_location_cannot_certify_fresh_availability` 保留版本、上传时刻、类型、摘要、大小和未撤回标记，只删除新文件的 URL。原 `sources.Feeds.pypi` 用不以 `http:` 开头的条件筛选，空值也能进入并被 `settle` 判成 `verified/1`。建议核对可信分发主机、HTTPS、有效文件路径、包版本和文件状态。关键字段缺失时整次输入不可用于正式断言，不能简单丢掉异常文件再给出阴性。若只验证索引，命题应精确表述成“官方目录提供有效的未撤回分发链接”，不能据此推定安装成功或服务实际可用。

### S23 补充　先有日历、后建题也须检查

同一个模拟日内改期分别在建题前、建题后、签发后收到，覆盖基准与普通用户队列。先将提前公告写入日历，再于 08:05 登记、08:15 签发的情形尤其危险。原 `calendars.lookup` 拒绝返回已过时点，若所有 `DataError` 都降级成旧计划无日历，就会放行这一题。应区分无历史归档、已有归档但失效、明确已公开、发布时间待定和来源故障。检查应位于共同的登记及真值写入边界，不能只在严格实验配对或查询时排除。普通用户、人工重估、无市场对照的臂同样受结果可知时刻约束。

### P1 · S28　原油进口的当周复核表被当作历史全表

`test_imports_research_checks_different_payloads_for_history_and_current_week` 使用合成周序列及对应的测试摘要替代工作簿解析与历史核对基准，保留真实 CSV、发布元数据、证据入库、合约、特征与研究读取逻辑。表 1 保存连续 156 周，表 2 仅存一致的当周单行。`transport._validate` 和 `features` 通过，`research.Study.read` 却要求最后一份等于整个 `feed.rows`，抛出 `InvalidLedger`。这是新增模块与研究器的接入错误，发现时主路由尚未接入该适配器，不能据此声称线上已有漏报。

建议用来源与内容的配对关系验证每份证据。表 1 对全历史，表 2 对唯一的当周值，同时保留两份 ID，任一缺失或冲突须拒绝。复验已通过统一入口取数与建题。`test_imports_no_backfill_scoring_after_the_release_rolls_forward` 覆盖正常签发、当期判定与已滚动后禁止补判。补查分支 `_check_prior` 依赖 `www.eia.gov` 的逐期档案。初次审查时仅允许 `ir.eia.gov`，冷启动缺期会停止。复验时两个域均已获准，已有测试覆盖主机未获准、获准后补查不一致和未来收据。尚未验证外部站点可用性。

`test_imports_replay_cannot_use_delayed_christmas_history_on_the_ordinary_wednesday` 是时间正对照。EIA 逐期归档显示 2025-12-19 调查周的周报于 12 月 29 日发布，下一期为 12 月 31 日。回放以美东 12 月 30 日零点起报，使用前 104 期，目标在 [104,105)，未获得生产资格。该验证不覆盖真实工作簿字节和归档摘要的独立全量重算。

### P0 · S29　已知旧版本换文件后被核验为新版本

`test_pypi_wheel_for_an_already_seen_version_is_not_a_new_release` 在登记前已保存 1.0.0 的源码包。窗口内新增同版本的 wheel，原文件随后不再出现在目录中。结算时剩下的文件有合法地址、不同摘要和窗口内的上传时间。`sources.Feeds.pypi` 只取现存文件最早上传时间，`settlement._proof` 的变化核对仅查询窗口结束后的快照。原实现将该情形与真正的 1.1.0 都判为 `verified/1`。冻结问题问的是新版本，例外条款也明确剔除重传。此处未假设同名文件可被覆盖，亦未模拟单文件撤回。

应绑定规范项目名与版本号，跨建题时、窗口内及截止后的可信证据维护首次可见记录。旧版本仅补档不可构成发布。若无法还原原始时间，应待决或送审。需区分“这个版本是否首次发布”和“截止后检查时是否仍有可下载文件”。同样核对历史回放是否把幸存文件的上传日期倒推成首次发行日期。保留真正新版本的阳性对照和 S01 的新鲜阴性对照。

### P1 · S30　市场题跨年度重复入组

`test_market_target_is_not_counted_as_two_annual_replicates_during_rollover` 先在 2026-01-09 登记扩展方案。2026-12-28 起报的一道 14 日题超过首批 2027-01-09 的检验日，`events.register` 因而提前开出次批。随后在 2026-12-29 登记一张 2027-01-08 公布的失业率合约。该题满足两批的 7 日提前量，`science._assess.run` 仅按各自的开始与结束时间取题，两个年度市场检验均记入同一题号。复现时有两个不同的批次 ID，不需要报价或真值。

按预登记的唯一归属规则，在建题时固定市场检验批次。可按能容纳截止的最早已开批次分配，不能按是否收到报价或结果来决定。验收覆盖窗口交界、缺报价、延期、长期题引起的提前换批和重启。重复入组没有增加单个年度的事件数，也不会单凭这一点推翻多重检验的并集界，但两年度不能据此被当作两次独立的未来复验。

### P0 · S31　窗口内首个文件消失会把提前 1 日改成提前 9 日

`test_first_seen_release_cannot_move_past_seven_days_when_a_file_disappears` 保持真实版本号、登记和首发日不变，仅改变晚期目录能否看到最早文件。

| 时间（未标明时均为 UTC 12:00） | 合成事实 |
| --- | --- |
| 2026-12-15 | 签发 14 日窗口预测 |
| 2026-12-16 | 1.1.0 首个源码包上传 |
| 2026-12-17 | 账本已保存首发记录 |
| 2026-12-24 | 同一 1.1.0 增加 wheel，实验组此后不再列出源码包 |
| 2027-01-01 12:01 UTC | 取窗口结束三日后的新鲜目录并核验 |

对照组最早可知时刻为 12 月 16 日，7 日实际配对数为 0。删除首个文件的分支仍正确判发生，却将最早可知时刻后移至 12 月 24 日，7 日配对数变成 1。S29 的窗口前版本去重不足以捕捉窗口内首次公开。建议以同项目、同版本的全程可信记录取最早已证实时间。若版本资格、撤回或时间相互矛盾，先留在争议分母，暂停配对。复查时还须覆盖不同资产乱序、同一版本暂时消失后重新出现、第二个真正新版本和 GitHub 同标签重新发布。

### P1 · S32　宏观首次可知时刻被归档日期推后

`test_macro_first_known_is_not_postponed_by_an_archive_clock` 固定参考月、单位与首发值，分别设置官方时点和归档日期。日历在建题前已核准，没有事后改期。对照为美东 2027-01-08 08:30，另两组为当日 08:00 发布、当日收录，以及周五 08:30 发布、周一才有初版归档。原 `settlement._reported` 一律使用归档日 08:30，分别多出 30 分钟和 72 小时。原题的签发截止仍能挡住晚发预测。该例直接证明首次可知时钟错误，影响跨题样本外排除和审计，未证明额外分数已经落库。

应区分官宣计划、实际发布、归档版本和本系统收据。缺少实际发布证据时，以较早的可信边界否决或送审，归档日期较晚不能给预测增加提前量。ALFRED 会优先使用原始发布方提供的日期，资料不足时也可能使用数据提供方日期或首次在 FRED 可得的日期。样例中的周一是压力测试输入。

### P1 · S33　静态议息日历把策略会议当作利率决议

`test_fed_fallback_calendar_cannot_turn_october_strategy_meeting_into_rate_decision` 模拟 2027-09-20 的新账本。实时解析器 `calendars._Fed` 已将策略会议标成不可用，原 `contracts.FED_2027` 却经 `live_proposal` 生成 10 月 28 日“议息次日生效值”题。联储日历将 10 月 26–27 日标作策略会议，2026-10-28 记者会表示届时预计不作政策决定。按已知计划应跳过，下一场常规会议是 11 月 16–17 日，对应协议观察日 11 月 18 日。若后续官方计划改变，应另按届时的可得信息处理。

### P1 · S34　备用日历可以登记却不能完成冻结

`test_calendar_reference_accepted_for_enrollment_stays_consistent_at_freeze` 在隔离账本导入已核对的 2027 参考表，用模拟 403 响应走 `calendars.refresh → contracts.live_proposal → enroll → forecasting.issue`。题目登记于 2026-12-28，计划公布为美东 2027-01-08 08:30，备用规则提前在当天零点停报，时间线也已绑定参考证据。原 `science._registration_mismatch` 仍要求在线表可查，导致 `freeze_pairs` 在事务末尾拒绝整轮，形成可避免的漏答。

登记、签发和报告应按登记时点共用 `for_enrollment`，核对真实证据 ID、批准的备用条件和更早截止。已知改期、待定、过期和普通请求失败继续拒绝，不能为恢复覆盖率而跳过核验。OMB 第 4 页与代码中两条 2027 月度日序列相符，只能证明计划日期。

### P1 · S35　反例检索和价格引擎的最小报价单位不同

`test_price_counterexample_and_numeric_arm_share_tick_rounding_on_half_cents` 用两根 K 线从 100.00 到 100.50 的变化，重放到现价 125.00，得到精确的 125.625。按 `engines.round_to_grid` 的十进制半入法得到 125.63，满足大于 125.62。原 `research.counterexamples` 用浮点 `round` 得到 125.62，样本被放进未命中组。原始输入均在分位网格上，差异完全来自重新定基后的处理。建议保留十进制直到完成比较，调用与引擎相同的量化函数，测试大于、不低于、触及和临界前后一档。此处影响研究材料，未发现交易所最终真值也按这个错误路径计算。

### P1 · S36　合并发布的旧非农数据使后续假设一直无法判定

`test_past_joint_payroll_release_does_not_erase_an_unrelated_future_driver` 在失业率题下冻结“下一期非农就业初值高于上一期”和反面条件。2026 年 11 月至 12 月的两项合成初值为 150000 和 150100 千人，研究在两次公告之间。正常组得到支持 1、反驳 1。另一组只在更早历史前加两行，2025 年 10 月和 11 月调查的初值在 2025-12-16 一同发布，中间参考月保持连续。原 `hypothesis_review._macro` 要求全历史每个月的版本日期严格递增，结果两个条件都变为不确定。

BLS 确认这两个月的企业调查同批发布。应分别检查参考月唯一有序和发布批次可相同，重点核对本次冻结前后的目标相邻期与真正公开日。若合并发布恰落在待判断的分界，两个月不能假设可按先后独立预测，必要时保留不确定。不允许把未确认直接计为反驳。这里使用合成 ALFRED 结构，未查询线上历史库。

### P2 · S37　事件解释混用天数和微秒

`test_event_rationale_does_not_mix_elapsed_days_and_integer_microseconds` 给出 5、8、13、16、18 天的五个完整间隔，已过 2 天，再预测 14 天。数值结果正确，半开窗口 [2,16) 命中三项。原 `engines._event` 在解释中却把起点的天数与终点的微秒数拼成 [2,1382400000000)。建议计算继续使用整数微秒，生成文字时统一换算为天并注明单位。验收同时检查文字和 60% 的未平滑发生率。

### P1 · S38　首次命中已在冻结前，第二次命中却恢复了前瞻资格

`test_first_half_condition_already_true_at_freeze_cannot_be_rescued_by_a_second_hit` 对同一 14 天 PyPI 正式版题，在第 2 天冻结“窗口前半段出现新的预发布制品”及其反面。使用预览制品确保不直接满足正式版主目标。只在第 1 天发布时，两个条件都未给出前瞻性支持或反驳。只在第 4 天发布时，可核验正反各一次。两天都有发布时，`hypothesis_review._event` 先过滤早于冻结的记录，再取余下最早一项，又给出支持 1、反驳 1。三组均未产生主预测分数。

建议先取完整约定窗口内的最早已证实命中，再检查是否严格晚于冻结。对已成立的条件，分列事实状态与预测资格，不能把同一条件的再一次成立计为未知事件的成功验证。预期“冻结之后再出现一次”应在创建假设时明写剩余窗口。加测恰好同刻、右端点、早期记录已撤回、GitHub 预览版以及 SEC 其他表单。仅靠存在性证据可确认发生，未搜到时仍应保留不确定。不要用这种单向覆盖的子集估算假设准确率。

### P1 · S39　SEC 同版财报冲突随响应顺序改变

`test_sec_revenue_cannot_depend_on_order_of_conflicting_same_filing_facts` 使用虚构主体，固定收入标签、USD、2026-07-01 至 09-30 期间、申报日和 10-Q 申报编号。相同金额的重复记录可合并，另一份有更晚申报日的披露可单列为更新。仅将同一申报内的 100 万和 110 万换序，`reading._financial` 分别把 110 万和 100 万作为唯一值送入严格研究材料。该例是上游冲突的压力测试，未假定真实公司存在这种错报。

应以 CIK、分类标准、标签、单位、起止日期、表单与申报编号为同版键。相同数值可以去重，冲突时拒读、保留分歧，不能靠返回顺序或编号大小决定真值。收入是期间量，现金余额是时点量，不能仅按截止日合并。若使用较晚披露的重述，展示来源编号、可见日和原始版本，回放锁定当时的证据。总收入与扣除代收税的客户合同收入应各自成序列。

### P0 · S40　撤销上游盲测资格未传递给已使用假设的下游轮

`test_withdrawn_blind_origin_cannot_leave_a_dependent_hypothesis_in_the_test_set` 使用真实的研究计划、冻结与评测事务。两轮开始时都标为严格。实验组第二轮的合成请求确实收到了第一轮的假设 ID，对照组第二轮仅计算统计模型，未读第一轮假设。两组核验后均有 1 对。随后只向临时账本追加一条针对第一轮的 `blind_exclusion`。实验组仍有 1 对，预期为 0。对照组保留 1 对是正确的。当前例子只是合成撤销，不声称真实市场数据已泄露或数值模型一定改变了答案。

S02 修复过滤的是研究时已经失格的记忆。S24 处理的是被撤销轮自身的选报。这里是**先读取、后撤销**。建议读取 `research.plan` 的 `independent_hypotheses`，以假设 ID 关联来源研究和冻结组，在撤销可见时对已实际读取的后代逐层降级。未来研究也不能继续取用受影响的假设。严格报表、选报、实验、策略授权和独立条件核验要使用同一资格集合。普通服务保留当时回答及成本，历史查询以撤销生效时间为界。补测三代链、分叉、来源不明和不依赖记忆的同题更新，禁止按同题全量降级或回退替换答案。

S40 追加复验使用 `test_withdrawing_a_blind_origin_also_invalidates_downstream_driver_verification`。严格配对修复后，题目详情的 `verified_status` 一度仍将依赖轮的旧假设标为已支持。现已核实，撤销前按历史时点能读到支持结果，撤销后不再展示为有效的独立核验。

### P1 · S41　补充回放可接受缺少或越过截止的发布时钟收据

`test_supplemental_imports_replay_requires_a_coherent_publication_receipt` 把 `additional_replay.ROOT` 限定在独立临时目录，保存 WCRIMUS2 双表和发布时钟三份模拟收据，再对序列化归档单独改变一项。完整归档可恢复。删除 `psw00.json` 收据、将该收据服务器时间推迟到抓取后 24 小时，原 `_load_feed` 也都接受。原因是双表有归档文档，时钟只在引用中，而通用检查只验证服务器时间字段非空。该例直接检验读取接口，不代表在线采集能通过同样的错误响应，也不表示正式账本受到影响。

应根据适配器要求核对请求集合、每份来源时钟与抓取时间、适配器允许的偏差、当期发布时间与联合截止。核对过的时钟字段也需独立留存，不能用一个有日期的引用网址替代实际收据。核验不通过时仅隔离该系列，保留失败原因和覆盖率。补充回放按描述性结果单列，不能追加入原面板或晋升样本。

### P1 · S42　同一商业原油库存样本在两条回放路径中资格相反

`test_crude_inventory_replay_and_supplement_agree_on_pre_release_inputs` 使用 105 个连续调查周的合成 WCESTUS1 双表，分别执行 `expansion.replay` 和 `additional_replay._samples`。常规周对照各有 1 对。2025-12-26 目标周的起报为美东 12 月 26 日零点，上周库存取自 12 月 19 日调查，官方周报直到 12 月 29 日才发布。原适配器用调查日作最后输入时间，两臂均出分且标签为 `verified`。补充报告已经根据 `_LATE_ISSUES` 否决，所以**补充报告的正式描述性配对没有计入这一例**。直接汇总适配器原始返回值仍能计入，并让同一归档产生不同的可比较成绩。

复验增加了 2024 年圣诞周和 2023 年系统升级两种情形。2024-12-27 和 2025-12-26 目标的起报现已分别推迟至美东 2024-12-28、2025-12-30 零点，符合按上一期发布次日可得的设计。2023 年同批公开的例外见 S44。验收按实际 `replay.summarize` 的配对数、标签数和服务 Brier 判断，允许原始记录留在审计层。此处只讨论库存回放，不能与 S28、S41 的进口量链路混淆。

### P1 · S43　同一网址的正式版与预览版材料结构不同

`test_preview_document_before_enrollment_does_not_block_verifying_a_new_distribution` 在起始窗口之前已有 2.0.0rc0，第 2 天冻结研究，第 4 天出现全新的 2.0.0rc4。两轮对照都只使用官方结构化材料。仅查正式版时，独立核验得到支持 1、反驳 1。若研究器另读 `document:previews`，两项都变为不确定。原 `reading._previews` 只保存版本和时刻，`hypothesis_review._event` 按相同网址检索先前读过的所有材料，随后假定每条都有 `sha256`，导致补充材料无法核验。

建议为保留的各类材料登记结构版本和用途，按类型分别检查可用的标识。预览制品应保存足以判定同一文件的摘要、规范项目名、版本和上传时刻。核验时保留对旧摘要复用、冻结前已满足和缺字段的保护。新增证据不能在无冲突的前提下使一个可核验的正例失去资格。

### P1 · S44　两周合并发布没有一步提前预测的时间间隔

EIA 2023-10-19 预告系统升级。11 月 3 日、10 日两调查周的石油数据均于 11 月 15 日发布，天然气均于 11 月 16 日发布。即使归档数值都是初值，以第一周结果预测第二周也没有正的提前量。只把普通起报顺延到第一周公告之后，会同时越过目标的揭晓。

| 回放入口 | 合成输入与起报时刻 | 首次复现实测 |
| --- | --- | --- |
| `replay.replay` 天然气 | 262 个连续周，2023-11-11 美东零点起报 | 1 个已核验标签、1 对，上期库存比公告日早 5 个日历日进入模型 |
| `expansion.replay` 商业原油库存 | 105 个连续周，2023-11-10 美东零点起报 | 1 个已核验标签、1 对 |
| `additional_replay._samples` 同一原油归档 | 与上一行相同 | 补充报告已排除，0 个计分标签、0 对 |

`test_gas_replay_cannot_predict_the_second_of_two_simultaneously_published_weeks` 与 S42 的 `simultaneous-release` 分支直接检查上述三条路径。应在公共日历明确标示同批发布，保留原调查周、发布时间和排除原因，跳过该次计分并继续后续周次。不能抛错终止整个系列，不能以拒答替代值让它进入服务分母，也不能将合并发布时间视为两次独立验证。若改为从更早的已知周起报，须另列为两步任务，采用相同跨度的基线。影响限于历史可比性，未发现这些数据进入前瞻资格。

### 额外通过的隔离对照

`test_discovery_tracks_the_whole_candidate_set_when_freezing_blind_status` 给同一结构化目标加入来自开放目录的竞争题，模拟选题仍取原题。只有纯结构化候选集可以继承严格标记，扩展过的候选集会降级。该测试检查选题及签发联动，候选和搜索用本地替身。既有 `test_radar.py` 另外覆盖名称歧义、市场内容过滤、跨队列排除、缓存和请求限制。保留候选集全量证据，避免把自主选择样本的表现混入独立面板。

## 如何离线复验

在项目根目录运行下面的 PowerShell 命令。每次使用新的临时目录，禁用第三方 pytest 插件自动加载与缓存写入。新增测试的账本均通过 `Ledger(Config.model_construct(home=tmp_path, database_url=None, provider="none"), clock=...)` 创建，只用临时 SQLite。测试不需要环境配置、真实模型、私有文件或服务凭据。

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$env:TMPDIR = Join-Path $PWD '.pytest_cache'
$reviewTemp = Join-Path $env:TMPDIR ('foresight-sci-' + [guid]::NewGuid().ToString('N'))
.venv/Scripts/python.exe -X utf8 -m pytest -p no:cacheprovider --basetemp "$reviewTemp" --tb=short -rf tests/nextgen/test_science_review.py
.venv/Scripts/ruff.exe check --no-cache tests/nextgen/test_science_review.py
.venv/Scripts/ruff.exe format --check --no-cache tests/nextgen/test_science_review.py
```

联合回归使用以下文件集合。单跑时也可用 `-k "realized_event_time or first_seen_release or shared_shock"` 定位关键对照，或按各节给出的函数名选择。

```powershell
$names = @(
    'science', 'metrics', 'evolution', 'benchmark_pairing', 'engines', 'engines_blend',
    'engines_price', 'engines_replay', 'rules', 'replay', 'benchmark_replay', 'expansion',
    'science_safety', 'calendars', 'compute', 'transport_feed', 'hypothesis_review', 'radar',
    'additional_replay', 'science_review'
)
$files = $names | ForEach-Object { "tests/nextgen/test_$_.py" }
$reviewTemp = Join-Path $env:TMPDIR ('foresight-sci-' + [guid]::NewGuid().ToString('N'))
.venv/Scripts/python.exe -X utf8 -m pytest -p no:cacheprovider --basetemp "$reviewTemp" --tb=short -rf @files
```

**范围与限制**　覆盖收据与存证、选题与目录筛选、日历、研究材料、数值引擎、签发与报价、独立揭晓、假设验证、资格撤回、实验与报表，以及原始、补充和 ForecastBench 回放。对迁移、备份与运行队列只检查其预测科学边界。最后一次联合运行启动后出现的 `driver_contracts.py` 在检查时仅返回未完成状态，尚未接入研究或核验路径，未计为已验收能力。

未检查部署和生产数据。真实历史缺失率、公告延迟、可配对市场流动性和收费模型表现都未实测。生产修复后建议按原预登记批次只读核查受影响的题号、首次污染时间及分数变化，并检查依赖这些记录的校准、晋升与回退决策。该步骤由拥有相应数据权限的维护者执行。

## 核查来源

以下原始资料仅用于核对时钟、指标定义和统计解释。独立新增的测试使用本地合成输入，已有离线回归还包括公开历史数值的固定样例。日期来自指定的官方页面，复验不依赖外网响应。

| 资料 | 本次核对的事实或解释范围 |
| --- | --- |
| [Choe 与 Ramdas，Comparing Sequential Forecasters，§4 和附录 E](https://arxiv.org/pdf/2110.00115) | 有界分差的条件信息集、滞后和分组后的推断目标 |
| [FRED 观测参数](https://fred.stlouisfed.org/docs/api/fred/series_observations.html) 和 [ALFRED 说明](https://alfred.stlouisfed.org/help) | 初版查询、日期区间、修订入库与原发布的区别 |
| [BLS 2025 年停摆后的数据处理](https://www.bls.gov/bls/2025-lapse-revised-release-dates.htm) | 2025 年 10 月住户调查缺采，企业调查数据合并发布，跨缺月不能按一步 |
| [BLS 就业](https://www.bls.gov/schedule/news_release/empsit.htm)、[BLS CPI](https://www.bls.gov/schedule/news_release/cpi.htm)、[联储会议日历](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm)和[实施说明](https://www.federalreserve.gov/newsevents/pressreleases/monetary20240918a1.htm) | 参考月、公布日、会议类型和生效日。2027 年日期指公告的计划，不代表实际未来结果 |
| [美国国家档案馆公开查阅说明](https://www.archives.gov/federal-register/write/news-ofr/pi-special.html) 和 [BIS 2025-19858 原件，第 6 页末](https://public-inspection.federalregister.gov/2025-19858.pdf?1762782318=) | 公开查阅可以早于刊登，S10 采用实际归档日期 |
| [EIA 天然气周报日历](https://ir.eia.gov/ngs/schedule.html)、[修订说明](https://ir.eia.gov/ngs/revisions.html)、[石油周报日历](https://www.eia.gov/petroleum/supply/weekly/schedule.php)和[周度原油进口口径](https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=pet&s=wcrimus2&f=w) | 节日改期，初版和修订，当周进口日均流量与库存水平、四周均值的区别 |
| [Coinbase K 线](https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles) 和 [Kalshi 市场数据](https://docs.kalshi.com/api-reference/market/get-market) | 收盘、极值、无成交区间及买卖盘和合约规则字段 |
| [openFDA PMA](https://open.fda.gov/apis/device/pma/)、[GitHub Releases](https://docs.github.com/en/rest/releases/releases) 和 [PyPI JSON](https://docs.pypi.org/api/json/) | 监管目录更新频率、发布时刻和可下载文件元数据 |
| [TOP500 榜期](https://www.top500.org/lists/top500/)、[性能图](https://www.top500.org/statistics/perfdevel/)和[LINPACK 定义](https://www.top500.org/project/linpack/) | 榜期、目录公布日期和实际基准测试范围 |
| [EIA 逐期石油周报](https://www.eia.gov/petroleum/supply/weekly/archive/) 与 [表格说明](https://www.eia.gov/petroleum/supply/weekly/description.pdf) | 2025 年 12 月跨周发布例外，表 1 和表 2 的职责 |
| [PyPI 撤回规定](https://docs.pypi.org/project-management/yanking/) | 整个版本的撤回、文件删除以及同版本多份分发文件的区别 |
| [OMB 2027 年联邦经济指标日程，第 4 页](https://www.whitehouse.gov/wp-content/uploads/2026/10/FY2027-PFEI.pdf) 与 [联储 2026-10-28 记者会，第 7 页](https://www.federalreserve.gov/mediacenter/files/FOMCpresconf20261028.pdf) | 备用表的就业、CPI 计划日期，策略会议与常规议息的区别 |
| [SEC EDGAR 官方接口说明](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) | Company Concept 按公司、标签、单位返回多次披露，财务期间起止日期要分别核对 |
| [EIA 2023-10-19 系统升级公告](https://www.eia.gov/pressroom/releases/press545.php) | 石油与天然气两周数据分别于 11 月 15 日、16 日合并发布 |

## 简单来说

先确认每次预测在当时确实不知道答案，并把撤销资格传递给读过相关信息的后续研究。即使程序通过了这些反例，也需要足够多、能区分共同冲击的未来事件，才有依据宣称稳定领先。
