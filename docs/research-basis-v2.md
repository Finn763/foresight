# 预测科学与工程依据

调研截点为 2026 年 12 月 27 日。下面列的是对本系统设计有直接影响的原始研究、数据说明及采用边界。研究论文中的成绩不转移到 Foresight，后出的工作论文只提供可检验的设计思路。

## 怎样获得可信的预测增益

| 原始资料 | 本项目采用的做法 | 限制 |
|---|---|---|
| Mellers 等的[地缘政治预测锦标赛](https://pubmed.ncbi.nlm.nih.gov/24659192/) | 先找参照组和基准率，再讨论反例。保留从初次判断到结果揭晓的完整轨迹 | 人类团队中的训练和筛选效果不能直接用于模型，重复调用同一个模型不构成独立专家群体 |
| Yao 等的 [ReAct](https://arxiv.org/abs/2210.03629) 与 Halawi 等的[检索增强预测](https://arxiv.org/abs/2402.18563) | Agent 根据首轮材料选择下一项原始资料、停止或拒答。保留动作、实际读取、摘要以及反证 | 约束允许操作。研究模型不能自行写真值、任意访问网址、修改评分或自行激活策略 |
| Karger 等的 [ForecastBench](https://arxiv.org/abs/2409.19839) 与[官方数据仓库](https://github.com/forecastingresearch/forecastbench-datasets) | 固定数据版本，按题目、来源和目标日匹配。保留未匹配、缺真值和已过期的分母 | 历史结果无法证明某个今天的语言模型没有见过答案。外部复算只计可重建的算法臂，不冒充当期参赛成绩 |
| Choe 与 Ramdas 的[序贯预测比较](https://arxiv.org/abs/2110.00115) | 同题概率转为损失差，按事件分组，预设比较方向、最小效应、检验日和错误预算。重叠窗口另作压力诊断 | 本项目有延迟揭晓、同一机构多题和经济共同冲击。有效性依赖相应序贯假设，事件聚类无法消除所有依赖，保守区间可能很宽 |
| Dimitriadis、Gneiting 与 Jordan 的[可靠性图研究](https://arxiv.org/abs/2008.03033) | 展示分箱样本量、平均概率、发生率、可靠性、分辨率和分箱残差 | 看板采用固定分箱便于审计。小样本曲线不稳定，不能根据一两个分箱直接更新校准器，也不声称实现了论文中整套非参数方法 |
| Hyndman 与 Athanasopoulos 的[滚动起点评估](https://otexts.com/fpp3/tscv.html) | 每次预测仅使用当时可得的历史前缀，按预测跨度评估。缺月分段，正式与对照使用相同观察目标 | 以今日取得的过去档案模拟的信息集弱于持续留存的真实收据。开发时看过的数据即使位于时间留出段也按探索性证据解释 |
| Wolfers 与 Zitzewitz 的[市场价格解释](https://www.nber.org/papers/w12200) | 分开存买卖价、价差、中点和时间，只接受同方向、同阈值、同发布期、双边可用的既定合约 | 中点是可观察的对照。风险偏好、费用、流动性和临时缺报规则都会影响其解释。没有成交或收益假设 |
| 美联储的[公告时点与冲击识别](https://www.federalreserve.gov/econres/feds/files/2024011r1pap.pdf)及[会后记者会的事件研究](https://www.federalreserve.gov/econres/notes/feds-notes/questions-and-answers-the-information-content-of-the-post-fomc-meeting-press-conference-20211012.html) | 区分观察期、决定公布、首次可得、后续修订和具体影响。将政策文本与库存、到货等影响分别建题 | 没有足够识别条件时只记录先后关系、相关或假设。无法从同日变化推断政策因果效应 |

## 近期研究及反例

[Forecast-Dojo](https://arxiv.org/abs/2609.28876)（2026 年 9 月 24 日）按连续历史日期提供新闻和市场问题，研究工具改善了该实验的预测，但所有受测模型仍落后于历史市场。它观察到新增材料与改善的关联。我们同时报告首次、提前 30 天、7 天、1 天和最终有效签发，禁止从不同截面挑最优数字。

[FABench](https://arxiv.org/abs/2610.40940)（2026 年 10 月 29 日）结合离线归档和经过时点筛选的在线检索，在历史问题上评价 Agent。其 54 道匹配市场的题上，部分方法接近或略优于市场。这与前述研究用到的样本、检索环境和受测模型都不同。Foresight 要求同题、同期、相同首发口径和事前明确的检验日。自主选题和固定题单分开报告，禁止将两类题的均分差当成方法增益。

[ForecastGym](https://arxiv.org/abs/2611.23045)（2026 年 11 月 17 日）在问题未揭晓时多次保存搜索返回，再离线比较方法。论文提示事后按日期搜索仍可能泄漏结局，搜索源的变化也会改变分数。Foresight 保存每轮实际读入内容、可得时间、检索回执及与具体输入的对应关系。新闻只能帮助非盲规划。无法完整保留的目录和文章要注明限制，不能用今天的搜索填补当年的空白。

[WorldReasoner](https://arxiv.org/abs/2606.11816)（2026 年 6 月 10 日）分别评价结果、证据和推理。这里对应三项不同检查。正式概率用独立真值评分。引文回到实际投递的材料，检查具体数值方向、版本以及基准率和例子的范围。驱动条件按事先约定的来源和时间独立复核。材料能复算不代表模型能正确解释，条件分支也不代表已证明因果关系。

[自动建题和判定研究](https://arxiv.org/abs/2601.22444)展示了扩大题目覆盖面的可能性，同时给出了非零的误判率。本系统将自由研究和正式判定分开。模型可以拒绝或提出验证线索，只有符合冻结规则的官方观测才能进入正式战绩。早期超级预测者研究也有[关于混杂因素的后续分析](https://pubmed.ncbi.nlm.nih.gov/39630638/)，因此多模型、团队协作或反例检索是否有效均需单独实验。

ForecastBench [榜单方法](https://www.forecastbench.org/docs/)使用难度调整以比较不完全重合的题集。[公开数据说明](https://www.forecastbench.org/datasets/)说明问题与真值按不同周期更新。这里用固定归档做同题配对，不能把本机 Brier 与榜单的难度调整指数直接换算或排序。没有向比赛或预测平台提交私人记录。

在本机出现的真实反例包括将“尚未发布未来值”错当作资料不可用、对低概率事件给出拒答，以及终端模型在自由概括中错误比较两个数值。原始决定和异常保留。交互界面的确定性字段由账本生成，预测阶段的误差需通过前瞻实验分别评估。材料删减实验只改变合成输入，不赋予研究模型控制权。

## 原始口径与数据版本

* [圣路易斯联储序列观测接口](https://fred.stlouisfed.org/docs/api/fred/series_observations.html)区分实时区间、指定版本全部值与初始发布。水平题读取初版，月度增量题还需要同一个首发版本中的前月数据。发布日核对参考 [FRED 发布日期](https://fred.stlouisfed.org/docs/api/fred/release_dates.html)，不能以缺行证明发布日期未变。
* [BLS 就业日历](https://www.bls.gov/schedule/news_release/empsit.htm)、[CPI 日历](https://www.bls.gov/schedule/news_release/cpi.htm)、[OMB 2027 主要经济指标日程](https://www.whitehouse.gov/wp-content/uploads/2026/10/FY2027-PFEI.pdf)和[联储会议日历](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm)用于计划时点。官网对本机程序拒绝访问的情况留在告警中。人工交叉核对的日历有单独的证据类型和使用时间。
* [Kalshi 市场公开接口](https://docs.kalshi.com/api-reference/market/get-market)与单独的 [U-3](https://assets.kalshi.com/contract_terms/U3.pdf)、[CPI](https://assets.kalshi.com/contract_terms/CPI.pdf)、[非农就业](https://assets.kalshi.com/contract_terms/PAYROLLS.pdf)条款分别核对。研究端在签发前只有数据源和判据。交易所保留的延期、替代值或酌情处理条款不能用于代替本项目的正式真值。
* [SEC 公开申报与 XBRL 接口](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)中的业绩披露、合并报表和后期比较列必须区别对待。财务指引额外锁定原始公告、会计期间和容差，见[指引逐期复核](commitments-v2.md)。
* [EIA 2023 年同期发布通知](https://www.eia.gov/pressroom/releases/press545.php)说明相邻调查周可能同日公布。前一条在这种情况下不能作为下一条的预测输入。进口、商业库存和天然气需要分别核对官方表号、单位及战略储备范围。
* [GitHub 正式发布 API](https://docs.github.com/en/rest/releases/releases)、[PyPI 项目元数据](https://docs.pypi.org/api/json/)、[TOP500 榜单](https://www.top500.org/lists/top500/)、[上期所日结算参数](https://www.shfe.com.cn/reports/businessdata/prmsummary/)各有自己的版本、观测精度与覆盖范围。接口变化或缺少必要字段时停止判定。资料在本机留存与公开再分发是不同权限。

## 对当前成果的解释

按[正式比较协议](science-v2.md)读取真实前瞻成绩。历史[主回放](replay-v2.md)、[补充回放](additional-replay-v2.md)与 [ForecastBench](forecastbench-v2.md)分别保留来源、样本单位和不可比较项。个别模型在某些系列上比基线差，市场题也可能输给当时的市场。原始对照、拒答与失败应和正面结果一起呈现。
