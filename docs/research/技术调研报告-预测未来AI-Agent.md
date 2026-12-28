# 如何构建一个真正有效的"预测未来 AI Agent"——技术路线与方法论调研报告

> 调研日期：2026-08（基于 2023–2026 年公开实证研究）
> 用途：中国创业团队可行性研究（预算 200–500 万人民币，从零起步）技术路线部分
> 方法：web_search 验证 + 论文/官方报告原文核对；重要结论均附来源链接；查不到的数字标注"未公开"

---

## 0. 核心结论（TL;DR）

1. **LLM 直接预测（检索增强 + 多模型集成）是目前唯一被实证验证"接近人类顶级水平"的自动化路线**：ForecastBench 榜单（2025-10 数据）上，超级预测者难度调整 Brier 分数 0.081，最强模型 GPT-4.5 为 0.101；LLM 已超越非专家公众（公众中位数排名从第 2 跌至第 22）。FRI 线性外推：**LLM 约在 2026 年 11 月追平超级预测者**（95% CI：2025-12 ~ 2028-01）。来源：[FRI 分析](https://forecastingresearch.substack.com/p/ai-llm-forecasting-model-forecastbench-benchmark)、[forecastbench.org](https://www.forecastbench.org)
2. **预测市场（Polymarket/Kalshi）是最高质量的"免费校准信号"**，但不是圣杯：2024 大选研究显示 86% 的活跃市场优于抛硬币、整体校准良好，但存在长期冷门偏差（longshot bias）、跨所价差、操纵事件，且准确率由约 3% 的知情交易者驱动（非"群众智慧"）。
3. **多智能体社会模拟（Smallville/OASIS/S3/AgentSociety/Concordia）没有外部世界事件预测的有效性证据**——综述研究明确结论：验证（validation）是生成式社会模拟的核心未解难题，多数研究停留在"可信度"主观评估。该路线可作为观点多样性生成器，不能作为预测引擎。
4. **已被证明有效的组合 = 超级预测者方法论（工程化为提示与流程）+ LLM 检索增强（RAG）+ 多模型集成（silicon crowd）+ 预测市场/人类预测作为先验 + 持续回测校准**。
5. **人对回路不是可选项而是增益项**：预注册实验显示 LLM 助手能把人类预测者的准确率提升约 23%（Brier 分数维度）。产品定位应为"AI 概率分析师 + 人类决策"，而非"机器预言机"。

---

## 1. 超级预测方法论（Philip Tetlock / Good Judgment Project）

### 1.1 研究背景
- **Good Judgment Project（GJP，2011–2015）** 是美国 IARPA "ACE" 项目下的预测竞赛，约 10 万人参赛，产出数百万条预测；数据已于 IARPA 官网公开发布。来源：[IARPA 公告](https://www.iarpa.gov/newsroom/article/iarpa-announces-publication-of-data-from-the-good-judgment-project)
- **超级预测者（Superforecasters）**：准确率处于前 1–2% 的预测者，GJP 证明其技能可跨年保持且不均值回归，领先优势甚至扩大（而非运气）。来源：[Good Judgment 官方](https://goodjudgment.substack.com/p/a-primer-on-good-judgment-inc-and)、[AI Impacts 对 GJP 证据的梳理](https://aiimpacts.org/evidence-on-good-forecasting-practices-from-the-good-judgment-project-an-accompanying-blog-post)

### 1.2 Brier 分数：预测评估的黄金标准
- 定义：Brier = 预测概率与结果的均方误差。二进制问题中恒报 50% 得 0.25，完美预测得 0，**分数越低越好**。它是"诚实评分规则"（proper scoring rule）：预测者报出真实信念才能期望得分最优，因此无法通过操纵得分。来源：[Translational Ethics FAQ](https://www.translationalethics.com/faq)、[Wharton 论文](https://faculty.wharton.upenn.edu/wp-content/uploads/2015/07/2015---item-response-models-of-probabability-judgments_1.pdf)
- 工程意义：Brier/对数分数是校准层的"仪表盘"指标，也是 ForecastBench、Metaculus 的官方评分口径。

### 1.3 被验证有效的超级预测实践（可直接工程化为 LLM 提示/流程）
据 GJP 与《Superforecasting》（Tetlock & Gardner, 2015）总结，以下实践有实证支撑：
1. **分解问题（Fermi 式）**：把复杂问题拆成可估算的子问题；
2. **外部视角优先（基准率 base rate）**：先问"这类事件历史上发生频率"；
3. **频繁更新**：新证据出现即修正概率，避免锚定；
4. **去偏差**：对抗过度自信、确认偏误、沉没成本（Kahneman 双系统理论的应用）；
5. **团队协作**：团队预测比个体准确约 23%（[笔记整理](https://www.scattered-thoughts.net/blog/2016/01/28/notes-on-superforecasting-the-art-and-science-of-prediction)）；GJP 发现普通团队相对商业预测市场落后约 20%，而超级预测者团队领先市场 15–30%——**预测市场 vs 顶级人类预测者互有胜负，且高度相关**；
6. **德尔菲法（Delphi）**：匿名多轮预测 + 反馈聚合，用于消解权威偏差与从众效应（经典群体预测方法，GJP 采用了类似"独立预测+聚合"机制）。
7. **评审结论的严谨性**：2020 年对专家池的重复研究仍支持"超级预测技能可被识别与复现"。来源：[PMC 研究](https://pmc.ncbi.nlm.nih.gov/articles/PMC7333631)

> 关键点：这套方法论不需要真人也能"跑"——Metaculus 机器人竞赛冠军就是用"你是超级预测者 + 解释 proper scoring + 历史上你过度自信"的提示词打出来的（见 §2.4）。

---

## 2. LLM 能否当超级预测者：2023–2026 实证研究全景

### 2.1 时间线证据

| 时间 | 研究 | 结论 |
|---|---|---|
| 2023-10 | Schoenegger & Park，LLM 参加真实预测锦标赛 | ChatGPT 开箱即用表现差，仅略优于随机（[arXiv:2310.13014](https://arxiv.org/abs/2310.13014)） |
| 2024-02 | **Halawi et al.（NeurIPS 2024）** | 检索增强+微调+集成的系统，平均 Brier **0.179** vs 人类人群聚合 **0.149**（差距 0.03），超越绝大多数个体预测者（[arXiv:2402.18563](https://arxiv.org/abs/2402.18563)、[代码](https://github.com/dannyallover/llm_forecasting)） |
| 2024-02 | **Schoenegger et al.（Science Advances 2024）"硅谷人群智慧"** | 12 个 LLM × 3 次预测，取中位数聚合：Brier **0.20** vs 925 名人类预测者人群 **0.19**（等价性检验 p=0.014）——**LLM 集成追平人类人群**（[arXiv:2402.19379](https://arxiv.org/abs/2402.19379)、[PMC](https://pmc.ncbi.nlm.nih.gov/articles/PMC11800985)） |
| 2024-09 | **ForecastBench（ICLR 2025）** | 动态、防污染基准；顶尖 LLM 仍逊于专家预测者，尤其在组合问题上（[arXiv:2409.19839](https://arxiv.org/abs/2409.19839)、[GitHub](https://github.com/forecastingresearch/forecastbench)） |
| 2024-12 | Metaculus Q4 机器人竞赛 | 最佳机器人（o1-preview）peer score 6.6；**最佳人类用 3×gpt-4o + 5×claude-3.5-sonnet 集成 + 超级预测者提示词夺冠**（[Metaculus 报告](https://www.metaculus.com/notebooks/35291/q4-ai-benchmarking-results)） |
| 2025-07 | 464 道 Metaculus 题评估（[arXiv:2507.04562](https://arxiv.org/abs/2507.04562)） | 前沿模型 Brier 表面超过人类人群，但**显著落后于 Metaculus 雇用的专家预测者**（专家子集 Brier 0.0225 vs o3 更高；作者提醒 30 题子集统计功效有限） |
| 2025-10 | FRI 更新版 ForecastBench 榜单 | 超级预测者 **0.081** vs GPT-4.5 **0.101**；LLM 已超越公众中位数（[FRI 分析](https://forecastingresearch.substack.com/p/ai-llm-forecasting-model-forecastbench-benchmark)、[Good Judgment 评论](https://goodjudgment.com/human-vs-ai-forecasts)） |

### 2.2 ForecastBench 关键数字（防污染基准，2025-10-08 榜单）
- 超级预测者中位预测：难度调整 Brier **0.081**（捕捉了 0.25→0 可能改进空间的 68%）
- 最强 LLM GPT-4.5：**0.101**（捕捉 60%）——差距约 8 个百分点，约 20% 的相对劣势
- 模型年进步约 0.016 Brier/年；**外推预测 LLM 于 2026-11 追平超级预测者**（95% CI：2025-12 ~ 2028-01）
- 一年前公众中位数排名第 2（仅次于超级预测者、高于所有 LLM），现在第 22——**"LLM 超过普通人"这一里程碑已达成**
- 基准设计要点：所有问题在提交时无已知答案（防泄漏）；每晚自动入库、每两周抽样新问题；采用 50 天规则（预测须在揭晓前≥50 天做出）以降噪
- 来源：[forecastbench.org](https://www.forecastbench.org)、[FRI 分析](https://forecastingresearch.substack.com/p/ai-llm-forecasting-model-forecastbench-benchmark)、[Wharton 版论文 PDF](https://faculty.wharton.upenn.edu/wp-content/uploads/2026/02/ForecastBench_A_Dynamic_.pdf)

### 2.3 被证明有效的 LLM 预测技术（按证据强度排序）
1. **检索增强（RAG）**：Halawi 管线 = LLM 生成搜索词 → 新闻 API 检索（限时前文章）→ 相关性过滤 → 摘要 → 基准率估计 → 预测。检索增强使准确率相对提升约 50%（与零样本/scratchpad 相比）。来源：[arXiv:2402.18563](https://arxiv.org/abs/2402.18563)、[代码库](https://github.com/dannyallover/llm_forecasting)
2. **多模型/多次采样集成（取中位数）**：硅谷人群研究（12 模型）与 Metaculus 冠军实践（8 次运行取中位）都验证有效。来源：[Science Advances](https://www.science.org/doi/10.1126/sciadv.adp1528)、[Metaculus Q4](https://www.metaculus.com/notebooks/35291/q4-ai-benchmarking-results)
3. **超级预测者提示策略（scratchpad）**：分解、基准率、去偏差指令；Metaculus 官方机器人即用此提示。来源：[Metaculus Q4](https://www.metaculus.com/notebooks/35291/q4-ai-benchmarking-results)
4. **概率极端化（extremizing）**：LLM 概率趋于保守（如 acquiescence bias——硅谷人群研究中 LLM 系统性偏向 >50%），向 0/1 方向适度外推可提升分数。来源：[Can Language Models Use Forecasting Strategies?（arXiv:2406.04446）](https://arxiv.org/abs/2406.04446)、[硅谷人群论文](https://arxiv.org/abs/2402.19379)
5. **微调**：用历史预测+理由微调小模型做最终预测器（Halawi 的 base rate 模型）。来源：[arXiv:2402.18563](https://arxiv.org/abs/2402.18563)
6. **参考预测市场/他人的历史预测作为先验**：Q4 竞赛 3 名获奖者专门检查了 Metaculus/预测市场相关预测。来源：[Metaculus Q4](https://www.metaculus.com/notebooks/35291/q4-ai-benchmarking-results)

### 2.4 成本观察（对 MVP 预算决策很重要）
Metaculus Q4 竞赛：**约 75% 的获奖者用了不到 100 次 LLM 调用，50% 不到 20 次，25% 不到 10 次**；只有 1 人用了微调模型；获奖者平均使用 1.8 个不同模型。来源：[Metaculus Q4](https://www.metaculus.com/notebooks/35291/q4-ai-benchmarking-results)

### 2.5 人机结合
- **AI 助手提升人类预测者准确率约 23%**（预注册实验，991 名被试，GPT-4 助手 vs DaVinci-003 对照组），且对新手和熟手都有效。来源：[arXiv:2402.07862](https://arxiv.org/abs/2402.07862)、[ACM TiiS 2025 正式版](https://researchonline.lse.ac.uk/id/eprint/127059/3/3707649.pdf)
- 推论：**"AI 超级预测分析师 + 人在回路"是当下准确率上限最高的产品形态**。

---

## 3. 预测市场聚合：Polymarket / Kalshi 作为校准信号

### 3.1 有效性证据
- **2024 美国大选研究**（约 2200 个活跃政治市场、平台报告成交超 32 亿美元）：86% 的活跃市场表现优于抛硬币；整体校准良好；存在温和的长期冷门偏差；不同交易所对相同合约的定价存在分歧（Polymarket–Kalshi 相关性 0.91，PredictIt–Kalshi 0.77）。来源：[OSF 工作论文](https://osf.io/download/d5yx2)
- **Kalshi 宏观市场（美联储工作论文 2026-010）**：Kalshi 的通胀、非农、美联储决议市场产生**校准良好、更新迅速的密度预测**，与现有市场衍生预测相比有竞争力，且部分指标无替代品。来源：[Federal Reserve FEDS 2026-010](https://www.federalreserve.gov/econres/feds/files/2026010pap.pdf)
- 历史证据：Wolfers & Zitzewitz（2004）发现预测市场在 1988–2004 年 74% 的美国选举中胜过民调。来源：[TradeAlgo 综述](https://www.tradealgo.com/trading-guides/prediction-markets/prediction-markets-information-theory)

### 3.2 局限与陷阱（必须在工程上处理）
1. **不是群众智慧，是"少数人智慧"**：耶鲁/LBS 研究（Gómez-Cram, Guo, Jensen, Kung）分析 Polymarket 全部交易数据后发现，**价格准确率由约 3% 的熟练交易者驱动**，多数参与者持续亏损。来源：[Yale Insights](https://insights.som.yale.edu/insights/wisdom-of-the-few-prediction-markets-are-driven-by-small-number-of-skilled-traders)、[相关报道](https://bitcoinfoundation.org/news/prediction-markets/polymarket-research)
2. **可操纵性**：研究记录了事件前"精准下注"账户群（如委内瑞拉 Maduro 事件前交易，每美元影响力是普通交易者的 7–12 倍）；Kalshi 曾处罚三名自我下注的政客。来源：[bitcoinfoundation 报道](https://bitcoinfoundation.org/news/prediction-markets/polymarket-research)
3. **长期冷门偏差（favorite-longshot bias）**：小概率事件系统性高估。
4. **流动性约束**：薄市场可长期错误定价；跨所价差可持续数小时至数天。来源：[TradeAlgo 综述](https://www.tradealgo.com/trading-guides/prediction-markets/prediction-markets-information-theory)
5. **覆盖与视野**：大选、宏观等热门事件覆盖好；长周期（1 年以上）、小众问题覆盖差甚至无市场——不能作为唯一信号源。
6. **合规与访问**：Polymarket 对中国大陆/美国部分州用户受限；预测市场的法律地位在中国不明确（详见 §8 风险）。

### 3.3 数据可获取性（免费、公开）
- Polymarket：Gamma API（市场元数据，免认证）、CLOB API（实时价格/订单簿）、Data API、WebSocket。来源：[docs.polymarket.com](https://docs.polymarket.com/getting-started/api)、[Chainstack 介绍](https://chainstack.com/polymarket-api-for-developers)
- Kalshi：公开 REST API（美联储论文即用其高频数据验证，见上）。
- 工程用法：市场价作为**外部先验注入**推理层（如"当前市场隐含 65%"），并作为校准层的参照系；注意将 0.01–0.99 的价格区间做流动性加权（成交量过滤）。

---

## 4. 多智能体社会模拟路线：有效性证据、校准与外效度

### 4.1 代表系统
| 系统 | 规模/场景 | 有效性证据 | 局限 |
|---|---|---|---|
| **Generative Agents / Smallville**（斯坦福，[arXiv:2304.03442](https://arxiv.org/abs/2304.03442)，[代码](https://github.com/joonspk-research/generative_agents)） | 25 个智能体的小镇 | 人类评审认为行为"可信"（believability） | 仅主观可信度评估，无数值校准；UIST'23 |
| **OASIS**（CAMEL-AI，[arXiv:2411.11581](https://arxiv.org/abs/2411.11581)，[代码](https://github.com/camel-ai/oasis)） | 最高 100 万智能体模拟 X/Reddit | 复现 198 个真实 Twitter 信息传播案例，均值归一化 RMSE < 0.2（使用真实发帖节奏时）；更大的群体产生更丰富的互动 | 验证的是**传播动力学**（可观测行为分布），不是事件概率预测 |
| **S3**（清华，[arXiv:2307.14984](https://arxiv.org/abs/2307.14984)） | 真实社交网络数据 + 人口学推断 | 模拟用户行为分布与真实用户对比 | 行为分布相似 ≠ 未来事件可预测 |
| **AgentSociety**（[arXiv:2502.08691](https://arxiv.org/abs/2502.08691)） | 1 万+ 智能体、约 500 万次交互 | 城市/社会动态场景复现 | 同左，外效度未解决 |
| **Concordia**（DeepMind，[代码](https://github.com/google-deepmind/concordia)，实验指南 [arXiv:2411.07038](https://arxiv.org/abs/2411.07038)） | 生成式 ABM 通用框架（GM 机制） | "类比验证"（用已知实验复现检验）+ NeurIPS 2024 Concordia Contest | 官方指南承认验证是核心难题 |
| **Generative Agents of 1,000 People**（斯坦福，[arXiv:2411.10109](https://arxiv.org/abs/2411.10109)，[HAI 政策简报](https://hai.stanford.edu/assets/files/hai-policy-brief-simulating-human-behavior-with-ai-agents.pdf)） | 1000 个真人访谈+LLM 智能体 | 访谈锚定智能体复现 GSS 问卷作答的准确率约为真人两周后重测一致率的 85%；**无访谈的通用人口智能体仅约 60%** | 这是"复现个体态度"任务，不是预测外部事件 |
| **AgentTorch/Chopra et al.** | 860 万智能体 COVID 传播+失业模拟 | 混合 ABM（LLM 只做部分决策） | 机制模拟，非概率预测 |

### 4.2 关键批判证据（决定路线取舍）
- **系统综述结论（Larooij & Törnberg，2025，Artificial Intelligence Review）**：验证是生成式社会模拟的中心挑战；LLM 的黑箱性、文化偏差与随机输出**可能加剧而非缓解**传统 ABM 的验证难题；多数研究仅用"可信度"主观评估，最严谨的验证也未能充分证明操作有效性（operational validity）。来源：[Springer 论文](https://link.springer.com/article/10.1007/s10462-025-11412-6)
- **另一份批判综述（arXiv:2504.03274）**：LLM 生成式 ABM 对历史验证争论缺乏意识；验证普遍薄弱。来源：[arXiv:2504.03274](https://arxiv.org/html/2504.03274v1)
- 校准方法现状：主流做法是"与已知真实实验/真实数据分布对比"（类比验证、行为分布匹配），**没有任何系统证明其概率输出可校准**；2026 年出现 TRAILS 鲁棒性审计分类法，呼吁把鲁棒性作为验证的一等公民（见 [Semantic Scholar 条目](https://www.semanticscholar.org/paper/5cd29f769cced349fb7c5affb5c6d27fb387a69c)）。

### 4.3 结论（验证了前序讨论的判断）
- **纯 LLM 多智能体模拟预测外部世界：缺乏外部效度证据，不能作为预测引擎。** 它擅长：(a) 机制探索与假设生成；(b) 个体/群体态度与行为复现（如 1000 人、疫苗犹豫研究 [arXiv:2503.09639](https://arxiv.org/html/2503.09639v2)）；(c) 信息传播动力学。
- 在预测 Agent 架构中，多智能体仅适合作为**观点多样性生成器**（不同人格/视角的智能体各自预测，再聚合——本质是硅谷人群集成的变体），且必须接受与 §2 相同的校准层约束。

---

## 5. 数据层：真实数据源盘点（含开源/免费可用性）

### 5.1 新闻与实时信息（LLM 检索增强的核心）
- **GDELT**：全球新闻事件/实体/主题数据库，约 40 万篇/天、15 分钟更新、65+ 语言，**完全免费、无注册**，有 15 年以上历史归档；数据在 AWS S3 开放。学习曲线陡（需数据工程）。来源：[GDELT](https://www.gdeltproject.org)、[AWS Open Data](https://registry.opendata.aws/gdelt)、[对比评测](https://www.newscatcherapi.com/blog-posts/top-4-free-open-source-news-api-alternatives)
- NewsAPI.org：免费档 100 次/天，**免费档禁止商用**；The Guardian Open Platform：5000 次/天（免费）；NewsData.io / NewsCatcher / Currents：免费档 100–600 次/天不等。来源：[cloro.dev 对比](https://cloro.dev/blog/news-api-free)
- 商用备选：NewsAPI.ai（历史+实时）、GDELT 付费服务。
- 中文语境：可自行采集国内新闻站/微博数据（合规前提下），或使用商业中文资讯 API——**开源中文新闻数据集稀缺，属自建项**。

### 5.2 预测集与人群预测数据（训练/回测/校准用）
- **ForecastBench 数据集**：每晚更新、含问题/解析/LLM 预测/理由/Brier 分数，GitHub [forecastbench-datasets](https://github.com/forecastingresearch/forecastbench-datasets)；基准代码 [forecastbench](https://github.com/forecastingresearch/forecastbench)。
- **IARPA ACE / GJP 历史数据**：数百万条人类预测，官方发布（见 §1.1）。
- **Metaculus API**：公开 REST API（api.metaculus.com），含问题、解析、社区预测。
- **Good Judgment Open**：无官方公开 API，社区脚本可抓取（[EmilDimanchev/Good-Judgment-Open](https://github.com/EmilDimanchev/Good-Judgment-Open)）。
- **Polymarket / Kalshi / PredictIt**：市场数据免费公开（见 §3.3）。

### 5.3 宏观经济（宏观类问题）
- **FRED API**（圣路易斯联储）：利率、GDP、通胀、就业等数万序列，免费（[API 说明](https://www.federalreserve.gov/data/data-download-fred-information.htm)）。
- World Bank Open Data、IMF（SDMX）、OECD、Eurostat、ECB：全球宏观/贸易/发展指标，免费 API。（[综合清单](https://guides.lib.usf.edu/API/open-source)）

### 5.4 卫星/地理与供应链（硬数据信号）
- **NASA Open APIs**（api.nasa.gov）：EONET 灾害事件、GIBS/Worldview 影像、EPIC——免费。
- **ESA Copernicus / Sentinel**：免费开放地球观测数据（需较大工程处理）。
- **UN Comtrade**：全球贸易数据（免费档）；AIS 船舶轨迹（Spire 等为商业付费）；集装箱运价指数（商业）。
- 说明：卫星/供应链数据对特定行业问题（航运、农业、能源）价值高，但**MVP 阶段不建议自建采集管线**，优先用可订阅的成品数据服务。

### 5.5 数据层铁律：时间戳纪律（防泄漏）
ForecastBench 的核心设计之一就是防污染：**只允许使用预测时点之前的数据**（检索 API 加 `before: 日期` 参数、缓存每日快照）。Halawi 管线用 50 天规则（预测须早于揭晓 ≥50 天）降低噪声。违反时间戳纪律的"高准确率"在真实部署中会瞬间蒸发。来源：[arXiv:2409.19839](https://arxiv.org/abs/2409.19839)、[arXiv:2402.18563](https://arxiv.org/abs/2402.18563)

---

## 6. 推荐技术栈：可落地 MVP 架构

### 6.1 总体架构（四层）

```
┌─────────────────────────────────────────────────────────────┐
│ 输出层：可解释报告（概率 + 置信区间 + 分解 + 证据链 + 市场对比）│
│        人机界面：AI 分析师 + 人类决策（人在回路，+23% 增益）    │
├─────────────────────────────────────────────────────────────┤
│ 校准层：50 天规则回测、Brier/Log 分数仪表盘、概率极端化、        │
│        保序回归/Platt 缩放、集成权重在线学习、持续巡检泄漏       │
├─────────────────────────────────────────────────────────────┤
│ 推理层：LLM（GPT-4o/Claude 或 Qwen/Llama 开源）+ RAG 检索管线  │
│        （Halawi 五步式） + 5~12 模型×多次采样取中位数集成       │
│        + 超级预测者提示策略 + 预测市场/人类预测先验注入          │
├─────────────────────────────────────────────────────────────┤
│ 数据层：GDELT/新闻 API（限时检索） + FRED/WorldBank（宏观）    │
│        + Polymarket/Kalshi（市场信号） + ForecastBench/       │
│        Metaculus/GJO（历史预测集，训练+回测）                  │
└─────────────────────────────────────────────────────────────┘
```

### 6.2 各层实现要点
- **数据层**：MVP 用 GDELT（免费）+ NewsAPI.org 付费档（约 $100–400/月）双源；宏观用 FRED；市场信号用 Polymarket Gamma/CLOB 与 Kalshi API；每天把检索结果快照入库（SQLite/Postgres）以强制时间戳纪律。
- **推理层**：直接复用 Halawi 开源管线骨架（query gen → retrieve → relevance filter → summarize → base rate → forecast）；主模型可用 GPT-4o / Claude Sonnet 或国产开源 Qwen2.5-72B（降低中国部署风险与成本）；集成 5–8 个不同模型/温度采样，取中位数；提示词内置超级预测者原则（分解、基准率、去偏差、历史过度自信警告）；把 Polymarket 价、Metaculus 社区预测作为显式先验输入。
- **校准层**（决定"有效"与否的一层）：
  1. 用 ForecastBench 数据集 + Metaculus 历史题做持续回测（50 天规则）；
  2. 追踪 Brier/对数分数、可靠性图（reliability diagram）、ECE；
  3. 极端化处理（对 LLM 保守概率向 0/1 外推，参数回测调优）；
  4. 保序回归/Platt 缩放修正系统性偏差；
  5. 集成权重按滚动窗口在线学习（类指数加权）。
- **输出层**：每个预测输出——概率+区间、Fermi 分解、关键证据与来源链接、基准率、市场对比、不确定性声明；**产品叙事必须是"概率决策支持"，不是"预测未来"**（Palantir 模式的正确化：真实数据集成+人在回路，但输出概率判断而非情报罗列）。

### 6.3 MVP 开源组件清单（全部可免费获得）
| 组件 | 用途 | 来源 |
|---|---|---|
| forecastbench + forecastbench-datasets | 回测基准、评估数据集 | [GitHub](https://github.com/forecastingresearch/forecastbench)、[datasets](https://github.com/forecastingresearch/forecastbench-datasets) |
| llm_forecasting（Halawi） | 检索增强预测管线参考实现 | [GitHub](https://github.com/dannyallover/llm_forecasting) |
| py-clob-client / gamma-api | Polymarket 数据 | [docs.polymarket.com](https://docs.polymarket.com/getting-started/api) |
| GDELT 文档/示例 | 免费新闻数据 | [gdeltproject.org](https://www.gdeltproject.org) |
| FRED API | 宏观数据 | [fred.stlouisfed.org](https://fred.stlouisfed.org) |
| Metaculus API | 问题+社区预测 | api.metaculus.com |
| LangGraph / AutoGen / CAMEL | 多智能体编排（可选，观点多样性） | 对应官方仓库 |
| FastAPI + PostgreSQL + 简单前端 | 服务与展示 | — |
| 概率校准 | 保序回归可用 sklearn `IsotonicRegression`；Brier/ECE 自己实现（<50 行） | — |

### 6.4 里程碑与成本（200–500 万人民币预算下）
- **M1（1–2 月）**：数据管线 + Halawi 式单模型 RAG 预测 + ForecastBench 回测跑通，目标：在 200 题样本上达到或超过 GPT-4.5 基线水平。
- **M2（3–4 月）**：多模型集成 + 市场先验 + 极端化/保序校准，目标：Brier 逼近 0.10 区间（对照：超级预测者 0.081）。
- **M3（6 月）**：产品化输出层 + 人类在环工作台（AI 助手 +23% 增益的产品化）。
- **M4（12 月）**：垂直领域数据集（如中国宏观/产业事件）自建预测集，跑通"持续评估-发布"闭环。
- 成本结构：LLM API 是最大变量——按每问题 10–50 次调用、每次 $0.01–0.05 计，**单题成本约 $0.1–2.5**；中文开源模型自托管可再降一个量级。200–500 万人民币完全覆盖 MVP 全部开销（数据订阅 <5 万/年、算力自托管可选、人力 6–10 人）。

---

## 7. 技术路线对比表

| 维度 | LLM 直接预测（RAG+集成） | 预测市场聚合 | 超级预测者方法（人类） | 多智能体社会模拟 |
|---|---|---|---|---|
| **准确性** | 高：Brier 0.101（GPT-4.5，ForecastBench）；集成后追平人类人群（0.20 vs 0.19）；2026 年底预计追平超级预测者 | 高：86% 活跃市场优于抛硬币、校准良好；宏观市场密度预测有竞争力；但受流动性/覆盖限制 | 最高：0.081（ForecastBench 超级预测者），GJP 长期验证 | 低–中：无外部事件预测的有效性证据；仅行为复现/传播动力学有验证（OASIS RMSE<0.2 等） |
| **可解释性** | 中–高：可生成分解与证据链，但需防幻觉 | 低：价格无理由，需解释层补 | 高：理由+过程+评审 | 中：有机制叙事，但不可验证（黑箱+随机性） |
| **成本** | 低：单题 $0.1–2.5；100 次调用内可出预测（Metaculus 75% 获奖者） | 低–中：数据免费，但需自己清算/交易才有信号深度；无中国市场接入 | 高：人力网络、慢、扩展差 | 高：百万级智能体推理成本巨大，且产出不可用 |
| **落地难度** | 低–中：开源管线现成（Halawi/forecastbench），主要难点在校准 | 低：API 成熟；主要风险是合规与访问限制 | 中–高：需组织预测者网络与竞赛机制 | 高：工程复杂 + 验证方法论未解决 |
| **主要风险** | 校准漂移、数据泄漏、幻觉、模型换代 | 操纵、长期冷门偏差、薄市场、监管 | 人力不可扩展、主观偏差残留 | 无外部效度、过度自信、学术玩具化 |
| **MVP 角色** | **主引擎** | **校准信号/先验** | **方法论框架（提示策略化）** | **观点多样性生成器（可选）** |

**推荐组合**：以"LLM 直接预测（RAG + 硅谷人群集成）"为主引擎，超级预测者方法论为推理框架，预测市场与人群预测为校准先验，多智能体模拟仅作锦上添花。这与 ForecastBench/Metaculus 竞赛中所有已验证胜者的做法一致。

---

## 8. 风险与合规提醒（中国语境）

1. **预测市场合规**：Polymarket 等平台在中国大陆不可直接访问，参与交易有法律风险；建议只做**境外公开数据的只读信号源**，产品内不提供交易功能。
2. **产品定位**：避免"预测未来/占卜"式宣传，定位为"概率决策支持系统/事件风险管理工具"；参照 Palantir 叙事但输出概率判断。
3. **数据合规**：新闻采集需遵守著作权与个人信息保护法；自建中文数据源是必要投入。
4. **校准是生命线**：未经校准的高"准确率"演示（尤其用事后数据）会快速崩塌——持续回测与泄漏审计必须内置为产品功能而非研发后置项。
5. **模型供应链**：为规避断供风险，推理层需支持国产开源模型（Qwen 系列）与闭源 API 双轨切换。

---

## 附：主要来源索引

**基准与综述**：[ForecastBench 官网](https://www.forecastbench.org) | [arXiv:2409.19839](https://arxiv.org/abs/2409.19839) | [FRI 2025-10 分析](https://forecastingresearch.substack.com/p/ai-llm-forecasting-model-forecastbench-benchmark) | [Good Judgment 评论](https://goodjudgment.com/human-vs-ai-forecasts)

**LLM 预测实证**：[Halawi et al. NeurIPS 2024](https://arxiv.org/abs/2402.18563) + [代码](https://github.com/dannyallover/llm_forecasting) | [硅谷人群 Science Advances](https://arxiv.org/abs/2402.19379) | [AI 增强人类预测](https://arxiv.org/abs/2402.07862) | [LLM 用预测策略](https://arxiv.org/abs/2406.04446) | [Metaculus Q4 竞赛](https://www.metaculus.com/notebooks/35291/q4-ai-benchmarking-results) | [464 题评估](https://arxiv.org/abs/2507.04562) | [反驳性讨论（AI Alignment Forum）](https://www.alignmentforum.org/posts/uGkRcHqatmPkvpGLq/contra-papers-claiming-superhuman-ai-forecasting)

**超级预测**：[Superforecasting 笔记](https://www.scattered-thoughts.net/blog/2016/01/28/notes-on-superforecasting-the-art-and-science-of-prediction) | [AI Impacts GJP 证据](https://aiimpacts.org/evidence-on-good-forecasting-practices-from-the-good-judgment-project-an-accompanying-blog-post) | [IARPA ACE 数据发布](https://www.iarpa.gov/newsroom/article/iarpa-announces-publication-of-data-from-the-good-judgment-project) | [GJP 重复研究](https://pmc.ncbi.nlm.nih.gov/articles/PMC7333631)

**预测市场**：[2024 大选市场研究（OSF）](https://osf.io/download/d5yx2) | [少数交易者驱动（Yale）](https://insights.som.yale.edu/insights/wisdom-of-the-few-prediction-markets-are-driven-by-small-number-of-skilled-traders) | [Kalshi 宏观市场（Fed 2026-010）](https://www.federalreserve.gov/econres/feds/files/2026010pap.pdf) | [Polymarket 文档](https://docs.polymarket.com/getting-started/api) | [操纵证据报道](https://bitcoinfoundation.org/news/prediction-markets/polymarket-research)

**多智能体模拟**：[Smallville](https://arxiv.org/abs/2304.03442) | [OASIS](https://arxiv.org/abs/2411.11581) + [代码](https://github.com/camel-ai/oasis) | [S3](https://arxiv.org/abs/2307.14984) | [AgentSociety](https://arxiv.org/abs/2502.08691) | [Concordia](https://github.com/google-deepmind/concordia) + [指南](https://arxiv.org/abs/2411.07038) | [1000 人模拟](https://arxiv.org/abs/2411.10109) + [HAI 简报](https://hai.stanford.edu/assets/files/hai-policy-brief-simulating-human-behavior-with-ai-agents.pdf) | [批判综述 1（Springer）](https://link.springer.com/article/10.1007/s10462-025-11412-6) | [批判综述 2](https://arxiv.org/html/2504.03274v1)

**数据源**：[GDELT](https://www.gdeltproject.org) | [新闻 API 对比](https://cloro.dev/blog/news-api-free) | [FRED](https://fred.stlouisfed.org) | [NASA API](https://api.nasa.gov) | [World Bank](https://data.worldbank.org) | [GJO 抓取脚本](https://github.com/EmilDimanchev/Good-Judgment-Open)
