# 全球『AI 预测』赛道全景扫描报告

> 调研日期：2026-08-05 ｜ 用途：中国创业团队（预算 200–500 万人民币、从零起步）可行性研究之竞品/赛道扫描
> 方法：web_search + 关键页面提取；重要数据均附来源链接；查不到的融资/营收一律标注『未公开』，未编造数字。
> 注意：本报告为三路并行调研之一（另两路：技术路线、市场商业化），本报告聚焦『赛道格局：谁在做、怎么做的、为什么成/为什么败』。

---

## 一、总览表（18 个实体）

| # | 实体 | 一句话定位 | 技术路线 | 商业/融资信号 | 成败关键 |
|---|------|-----------|---------|--------------|---------|
| 1 | Metaculus | 全球最大开放预测平台 + AI 预测基准赛事主办方 | 超级预测者聚合 + 人类/AI 混合 + 概率评分 | 非营利社区起家；B2B 服务（Private Instances、Pro Forecasters、企业锦标赛）；营收未公开 | 成：12 年 320 万+预测、2.2 万题的评分数据库是护城河；目前人类 Pro 仍明显强于 AI |
| 2 | Good Judgment Project / Open / Inc | 超级预测者（Superforecaster）体系的开创者与商业化公司 | 超级预测者聚合（加权 + Brier 评分） | IARPA ACE 冠军→孵化 GJI 卖政企服务；营收/融资未公开 | 成：学术验证最扎实（比情报官员准 30%）；败：规模化难，靠人而非产品 |
| 3 | Polymarket | 全球最大加密预测市场（事件合约） | 预测市场（真金白银做市） | 累计融资约 $2.79 亿；ICE 拟投 $20 亿；2025 年两平台合计融资 $37.1 亿 | 成：2024 大选叙事破圈、成交量 $90 亿；风险：wash trading 约 25%、监管反复 |
| 4 | Kalshi | 美国唯一联邦持牌（CFTC DCM）事件合约交易所 | 预测市场（合规交易所） | Series D $3 亿、估值 $50 亿（2025.10）；年化交易量约 $500 亿 | 成：监管牌照 + 体育/政治合约放量；风险：CFTC 执法（内幕交易）、州与联邦监管之争 |
| 5 | Numerai | 众包 AI 量化对冲基金（全球数据科学锦标赛） | 真实数据集成 + 众包 ML 模型聚合 + 代币质押 | AUM $5.5 亿（3 年 10 倍）；JPMorgan $5 亿容量；Series C $3000 万、估值 $5 亿 | 成：唯一把『AI 预测』变成真金白银对冲基金的模式；2024 净收益 25.45% |
| 6 | Recorded Future | 全球最大威胁情报 SaaS（已属 Mastercard） | 真实数据集成（全网数据抓取）+ AI 分析 | Mastercard $26.5 亿收购（2024.9）；收购前年营收约 $3 亿、千人团队 | 成：安全领域『预测』有明确付费方（政企安全预算）；订阅制客单价高 |
| 7 | Palantir (Gotham/Foundry/AIP) | 政企『决策操作系统』（情报分析→AI 决策） | 真实数据集成 + 本体论 + LLM Agent 编排 | FY2025 营收 $45 亿、同比 +93%+；954 家客户 | 成：政府+大企业刚需买单；定位是决策/预测的基础设施而非预测产品本身 |
| 8 | MiroFish（盛趣孵化） | 开源 LLM 多智能体社会模拟『预测引擎』（69.9k stars） | LLM 模拟（千人智能体社会演化） | 无商业模式、无营收信号；AGPL-3.0；盛趣孵化+招聘 | ⚠️ 开发者热度极高但**市场验证为零**：无基准成绩、无客户、金融预测功能标注『coming soon』 |
| 9 | Cultivate Labs | 企业/政府内部众包预测 SaaS（芝加哥，15 年） | 超级预测者聚合（弃预测市场，改概率调查）+ AI 辅助 | 客户含 Shell、P&G、美国情报界项目；营收/融资未公开 | 成：政企内部预测有真实预算；教训：预测市场机制对 B2B 是负担，主动砍掉 |
| 10 | ForecastBench | LLM 预测能力动态基准（ICLR 2025） | LLM 评测基准（防数据泄漏） | 学术项目（MIT 开源）；无商业模式 | 成：定义『AI 预测能力』的度量标准；结论：人类专家仍领先、AI 追赶曲线陡峭 |
| 11 | IARPA ACE 项目 | 美国情报界预测锦标赛（2011 年起，GJP 夺冠） | 超级预测者聚合（政府资助研究） | 政府拨款（金额未公开） | 成：证明『聚合+加权』方法学；数据已公开，成为整个赛道的方法论源头 |
| 12 | DeepMind GraphCast / FourCastNet / GenCast | AI 天气预报模型家族 | 传统统计→GNN/扩散模型（物理数据） | GraphCast/GenCast 开源；GenCast 已进 Google 产品；Meteomatics 等 API 商用 | 成：唯一被严格验证的『AI 预测』领域（90%+ 指标超 ECMWF）；有明确付费方（能源/保险/物流） |
| 13 | PredPol / Geolitica | 预测警务公司（2012–2023，已倒闭） | 传统统计（余震模型→犯罪热点） | 客户约 38 城、年费 $1.5–6 万；2023 年底停业，IP 被 SoundThinking 收购 | 败：效果证据弱（预测与实发犯罪对不上）、种族偏见争议、政府客户流失 |
| 14 | Bloomberg (BloombergGPT 等) | 金融数据巨头的内嵌式 AI（非独立预测产品） | 真实数据集成（363B token 金融语料）+ 领域 LLM | 无独立定价；随 Terminal 订阅；BloombergGPT 论文 2023.3 | 成：数据护城河 → AI 是增值功能；对创业者的启示：没有独家数据别做金融预测产品 |
| 15 | OpenAI（Deep Research / Agent / o3-GPT-5） | 通用推理与研究产品（预测 agent 的基座层） | LLM 推理 + Agent 工具链 | ChatGPT Plus $20/月（DR 10 次/月）、Pro $200/月（120 次） | 成：通用能力碾压；但**未做预测专用产品**——这是空白带 |
| 16 | Anthropic（Claude 系列 / Claude Code） | 通用推理产品（无预测专用产品） | LLM 推理 + Agent | 营收未公开（第三方报道差异大） | 成：模型被广泛用作预测 bot 基座；同样未深耕预测赛道 |
| 17 | Google（Gemini Deep Research / WeatherNext / GleanGen） | 通用研究产品 + 天气预测平台化 + 内部预测市场实验 | LLM 推理 + 物理模型平台化 | WeatherNext 提供商业 API；Gemini DR 随订阅 | 成：Gemini 3 Pro 是当前 FutureEval 模型榜最高分；内部预测市场（Corral/GleanGen）多次失败/内部化 |
| 18 | Mantic AI（英国新锐） | AI 原生预测公司（B2B 卖预测） | LLM 聚合 + 信息检索（前 DeepMind 研究员创办） | Metaculus Cup 2025 夏季赛第 8 名；官网已卖 Meta EPS 等预测；融资未公开 | 成/风险并存：首个『AI 预测服务』创业信号；但单点赛事成绩≠产品化能力 |

---

## 二、分实体详述

### A. 预测平台与超级预测者聚合

#### 1. Metaculus
- **做什么**：全球最大的开放概率预测平台 + 面向 AI 的预测基准（FutureEval）+ 季度 AI Benchmark 锦标赛；为投资机构与企业提供预测服务。
- **技术路线**：超级预测者聚合（社区加权 + Brier/log 评分）+ AI bot 同场竞技。12 年积累 **320 万+ 预测、2.2 万道题** 的评分数据库（[metaculus.com/futureeval](https://www.metaculus.com/futureeval)）。
- **商业模式**：非营利社区起家；现通过 B2B 变现——企业定制锦标赛（Launch a Tournament）、私有实例（Private Instances）、Pro Forecasters 服务；赛事奖金由赞助方出资（如 2025 秋季 AI 基准系列奖金共 **$17.5 万**，[metaculus.com/tournament/fall-aib-2025](https://www.metaculus.com/tournament/fall-aib-2025)）。具体营收未公开。
- **成败关键**：成——评分数据与社区是 12 年积累的护城河，成为『AI 预测能力』事实上的度量场。关键事实（[FutureEval 排行榜](https://www.metaculus.com/futureeval)）：**人类 Pro 预测者 35.68 分 > 社区 25.82 分 > 最强模型 Gemini 3 Pro ≈14.6 分**；2025 Q2 锦标赛人类 Pro 显著战胜 top-10 bot（p=0.00001，[LessWrong](https://www.lesswrong.com/posts/Surnjh8A4WjgtQTkZ/q2-ai-benchmark-results-pros-maintain-clear-lead)）。即：截至 2026 年中，**AI 预测仍明显落后于顶级人类，但追赶极快**（Metaculus Cup：AI 2024 年约第 300 名 → 2025 年 Mantic AI 第 8 名）。

#### 2. Good Judgment Project / Open / Inc
- **做什么**：超级预测者体系的开创者——GJP 是 IARPA ACE 锦标赛总冠军（2011 起，5 支参赛团队中唯一获续期到第 4 年的团队，[doncio.navy.mil](https://www.doncio.navy.mil/CHIPS/ArticleDetails.aspx?ID=5976)）；GJ Open 是公开练习平台；Good Judgment Inc 是商业化公司。
- **技术路线**：超级预测者聚合——筛选 top 1–2% 预测者（现约 **180 名**超级预测者）、按历史表现加权、Brier 评分（[Good Judgment 官方](https://goodjudgment.substack.com/p/a-primer-on-good-judgment-inc-and)）。
- **商业模式**：GJI 向政府/非营利/企业卖预测服务（如与 The Economist 的年度合作已第 11 年）；营收与融资未公开。
- **成败关键**：成——学术验证最扎实（超级预测者比接触机密情报的情报官员**准 30%**，[Wikipedia](https://en.wikipedia.org/wiki/The_Good_Judgment_Project)），IARPA 已公开其四年数百万条预测数据（[iarpa.gov](https://www.iarpa.gov/newsroom/article/iarpa-announces-publication-of-data-from-the-good-judgment-project)）。局限——本质是『人 + 方法学』生意，规模天花板明显，未跑出大众级产品。

### B. 预测市场（真金白银模式，2024–2026 最大风口）

#### 3. Polymarket
- **做什么**：加密原生的事件合约预测市场（政治/体育/财经）。
- **技术路线**：预测市场——订单簿 + 自动做市，价格即概率；链上结算。
- **融资/营收**：2024 年 $5500 万（Blockchain Capital 领投，估值 $3.5 亿）+ 2025 年 1 月 $1.5 亿（Founders Fund 领投，估值 $12 亿），此前两轮未披露合计 $2.05 亿；ICE（纽交所母公司）拟投资最高 **$20 亿**（[Yahoo/Cryptonews](https://finance.yahoo.com/news/polymarket-reveals-205m-undisclosed-funding-134543194.html)）。成交量：2024 全年约 $90 亿；2025 上半年 $60 亿+；2025 年 10 月单月 $30.2 亿（体育类占未平仓 60%+，[Sacra](https://sacra.com/c/polymarket)）。2025 年 Polymarket+Kalshi 合计融资 **$37.1 亿**，为当年美国最大融资板块（[Bloomberg](https://www.bloomberg.com/news/articles/2025-12-31/polymarket-and-kalshi-hit-it-big-on-2025-fintech-funding-surge)）。
- **成败关键**：成——2024 美国大选正确押注特朗普破圈，数据分销（ICE、Google Finance、X）成为新商业模式。风险——①2022 年被 CFTC 罚 $140 万、禁止美国用户；②哥伦比亚大学研究：过去三年平均 **25% 成交量疑似洗量交易**（2024 年 12 月峰值 60%，[Sacra](https://sacra.com/c/polymarket)）；③中国不可做（外汇/赌博/政治敏感三重红线）。

#### 4. Kalshi
- **做什么**：美国联邦持牌（CFTC 指定合约市场 DCM）的事件合约交易所。
- **技术路线**：预测市场 + 合规交易所基础设施（监管牌照是最大壁垒）。
- **融资/营收**：Sequoia 领投 Series A $3000 万（2020/2021）→ Series B $7000 万（2021）→ Series C $1.25 亿（2025.6）→ **Series D $3 亿、估值 $50 亿**（2025.10，a16z/Paradigm/CapitalG/Coinbase Ventures 等，[NYT](https://www.nytimes.com/2025/10/10/business/dealbook/kalshi-prediction-market-fundraising.html)）。年化交易量从 2024 年约 $3 亿飙升至 **约 $500 亿**（2025 年底），已超 Polymarket 占全球预测市场 60%+ 份额（[Cryptonews](https://finance.yahoo.com/news/kalshi-raises-300m-5b-valuation-135442134.html)）。
- **成败关键**：成——监管先发 + 大选/体育合约放量 + 国际扩张（140+ 国家）。风险——CFTC 2026 年 2 月就内幕交易/非公开信息滥用发布执法指引并公布案例（[cftc.gov](https://www.cftc.gov/PressRoom/PressReleases/9185-26)）；州与联邦监管权之争可能打到最高法院（[CNBC 2026.5](https://www.cnbc.com/2026/05/27/prediction-markets-white-house-cftc-kalshi-polmarket-gensler.html)）。

### C. 众包量化金融预测

#### 5. Numerai
- **做什么**：众包 AI 量化对冲基金——全球数据科学家用加密脱敏数据提交股票预测模型，聚合为 Meta Model 操盘真实资金。
- **技术路线**：真实数据集成 + 众包 ML 模型聚合 + NMR 代币质押激励（'最赚钱的数据科学锦标赛'）。
- **融资/营收**：AUM 从三年前约 $6000 万增至 **$5.5 亿**（2025.11）；2024 年 Meta Model 净收益 **25.45%**（仅一个月亏损）；JPMorgan 资产管理承诺 **$5 亿**容量（[blog.numer.ai](https://blog.numer.ai/jpmorgan-secures-500m-capacity)）；2025.11 Series C **$3000 万、估值 $5 亿**（大学捐赠基金领投，USV/Shine/Paul Tudor Jones 参投，[fintech.global](https://fintech.global/2025/11/24/numerai-lands-30m-to-scale-ai-powered-hedge-fund)）；累计融资约 $5200 万；收费 2%/20%（第三方估计其营收约 $540 万/年，可靠性一般，标未公开更稳妥）。
- **成败关键**：**成——这是『AI 预测』赛道唯一跑通『预测→真实资金→收费』闭环的模式**，且证明『集体智能聚合优于单体模型』。壁垒：数据加密脱敏机制 + 社区网络效应 + 业绩记录。门槛极高（牌照/资本/社区），不适合小团队复制。

### D. 威胁情报与政企『预测』决策

#### 6. Recorded Future
- **做什么**：全球最大威胁情报平台——'预测'网络攻击、地缘风险，卖给安全团队。
- **技术路线**：真实数据集成（全网开源/技术/暗网数据抓取）+ AI 分析（分析数十亿数据点）。
- **融资/营收**：Insight Partners 2019 年以 $7.8 亿估值收购；2024.9 Mastercard 以 **$26.5 亿**收购（约 6.5 倍营收，[DarkReading](https://www.darkreading.com/threat-intelligence/mastercard-bet-recorded-future-win-cti)）；收购前年营收约 **$3 亿**、千人团队（[Cybersecurity Dive](https://www.cybersecuritydive.com/news/mastercard-recorded-future-acquisition-cybersecurity-banking-card-payments/726930)）。
- **成败关键**：成——『安全领域的未来预测』有明确的付费方（政企安全预算）和高续费；AI 是增强而非卖点。启示：**预测要有付费场景和数据源，安全/合规是比大众娱乐更稳的付费方**。

#### 7. Palantir（Gotham / Foundry / AIP）
- **做什么**：政企决策操作系统——Gotham（情报/国防）、Foundry（商业数据运营）、AIP（LLM Agent 平台）、Apollo（部署）；本质是『把预测/决策嵌入业务流程』。
- **技术路线**：真实数据集成 + 本体论（Ontology）+ LLM Agent 编排。
- **营收**：FY2025 营收约 **$45 亿**（政府 54%/商业 46%，954 家客户，剩余合同价值 $112 亿，[FY2025 10-K 摘要](https://mungomash.com/orgs/palantir/customers)）；Q1 2026 美国营收 $13 亿、同比 +104%；Q2 2026 总营收 $19.35 亿、+93%（[x.com 财报摘要](https://x.com/algotradingdesk/status/2084579789529354456)）。
- **成败关键**：成——AIP 把 LLM 变成政企可采购的决策工具，AI 需求直接转化为营收增速。对创业者的含义：**它证明政企愿意为『决策+预测辅助』付高价，但 Palantir 的坑位（政府关系+数据集成）小团队无法正面竞争**。

### E. LLM 预测基准（学术→赛道度量标准）

#### 8. ForecastBench
- **做什么**：动态、防数据泄漏的 LLM 预测能力基准（自动生成 1000 道未解决事件题，含人类对照组），ICLR 2025 论文（[arXiv:2409.19839](https://arxiv.org/abs/2409.19839)），作者含 Tetlock（超级预测之父）。
- **技术路线**：LLM 评测——只采用提交时未解决的真问题，杜绝泄漏；基线榜 + 锦标赛榜（允许工具/微调/集成）。
- **商业模式**：学术项目，MIT 开源（[github.com/forecastingresearch/forecastbench](https://github.com/forecastingresearch/forecastbench)），无商业。
- **成败关键**：成——成为『AI 预测能力』的标准度量（[forecastbench.org](https://www.forecastbench.org) 每日更新排行榜与『LLM 何时追平超级预测者』投影）。核心结论：**人类专家目前仍优于最强 LLM，但差距在快速缩小**——这是判断『现在入局是否太早/太晚』的关键参照系。

#### 9. IARPA ACE 项目（Aggregative Contingent Estimation）
- **做什么**：美国情报界（IARPA）2011 年启动的地缘预测锦标赛——5 支团队竞争，Good Judgment Project 以显著优势夺冠。
- **技术路线**：超级预测者聚合研究（加权、条件概率、认知风格校准；[IARPA 官方描述](https://www.iarpa.gov/newsroom/article/iarpa-announces-publication-of-data-from-the-good-judgment-project)）。
- **成败关键**：成——用政府资金证明了『聚合 > 个人』，数据已公开成为赛道公共资产；也孵化了 GJP/GJI 商业化。教训：**政府研究能验证方法学，但离产品化还很远**。

### F. 天气预测（唯一被科学严格验证的 AI 预测领域）

#### 10. DeepMind GraphCast / GenCast、NVIDIA FourCastNet
- **做什么**：用深度学习替代/增强数值天气预报（NWP）。
- **技术路线**：GraphCast——图神经网络，3700 万参数，单 TPU v4 上 1 分钟内出 10 天全球预报，对 ECMWF HRES 在 90%+ 指标上更优（[Science 2023.12](https://www.science.org/doi/10.1126/science.adi2336)，[articsledge 综述](https://www.articsledge.com/post/ai-weather-forecasting)）；GenCast——扩散模型概率预报，击败 ECMWF 51 成员集合预报（97.2% 指标，[Nature 2024.12](https://www.nature.com/articles/s41586-024-08252-9)）；FourCastNet——NVIDIA 傅里叶神经算子路线，20 天预报。
- **商业化**：开源模型被 Meteomatics 等天气 API 商用（[meteomatics.com](https://www.meteomatics.com/en/weather-api/fourcastnet-graphcast-now-available)）；GenCast 已进入 Google Search/Maps 与 WeatherNext 商业平台（[deepmind.google](https://deepmind.google/blog/gencast-predicts-weather-and-the-risks-of-extreme-conditions-with-sota-accuracy)）。
- **成败关键**：成——有客观验证标准（与权威 NWP 对拍）与付费方（能源交易、保险、物流）。启示：**『可验证 + 有预算的垂直场景』是 AI 预测成功的两个必要条件**。

### G. 预测警务（失败样本）

#### 11. PredPol / Geolitica
- **做什么**：预测犯罪热点软件（LAPD/UCLA 合作出身，2012 年起商用）。
- **技术路线**：传统统计——把地震余震模型（自激点过程）套用到犯罪事件。
- **商业信号**：2021 年约 38 个城市使用，年费约 $1.5–6 万（[Wikipedia/Geolitica](https://en.wikipedia.org/wiki/Geolitica)）。
- **成败关键**：**败**——①效果证据弱：The Markup 分析显示其预测与实发犯罪几乎对不上（[themarkup.org](https://themarkup.org/prediction-bias/2023/10/02/predictive-policing-software-terrible-at-predicting-crimes)）；②种族偏见争议导致 Santa Cruz 等城市立法禁用；③2021 年改名 Geolitica，2023 年底停业，团队/IP 被 SoundThinking（ShotSpotter 母公司）收购（[WIRED](https://www.wired.com/story/plainfield-geolitica-crime-predictions)）。教训：**预测结果无法验证 + 社会敏感 + 效果差 = 死路**。

### H. 金融数据巨头与大厂通用产品

#### 12. Bloomberg（BloombergGPT 及 Terminal AI 功能）
- **做什么**：金融数据巨头的内嵌 AI——BloombergGPT（500 亿参数金融领域 LLM，363B 金融 token 训练，2023.3 论文，[Bloomberg 官方](https://www.bloomberg.com/company/press/bloomberggpt-50-billion-parameter-llm-tuned-finance)），用于情绪分析、命名实体识别、问答等；无独立预测产品。
- **技术路线**：真实数据集成（独家终端数据）+ 领域 LLM。
- **商业模式**：无独立定价，随 Terminal 订阅分发；营收未公开。
- **成败关键**：成——**数据护城河让 AI 成为增值层**。对创业者的警示：在金融预测上，没有独家数据源的产品会直接被 Bloomberg/彭博终端生态碾压。

#### 13. OpenAI（Deep Research / ChatGPT Agent / o3-GPT-5 推理系）
- **做什么**：通用推理与研究 Agent 产品——Deep Research（2025.2.3 上线，Plus $20/月 10 次、Pro $200/月 120 次，[simonwillison.net](https://simonwillison.net/tags/deep-research)）、ChatGPT Agent 模式（2025.7）、AgentKit（2025.10）。**没有预测专用产品**。
- **技术路线**：LLM 推理 + Agent 工具链（搜索/代码/浏览器）。
- **成败关键**：模型在 Metaculus FutureEval 模型榜上表现靠前（GPT-5.2/5.4 High ≈9.9 分，[metaculus.com/futureeval](https://www.metaculus.com/futureeval)），但其定位是通用基座，**预测赛道留给了生态位创业者**——这是创业窗口，也是被大厂随时下场碾轧的风险。

#### 14. Anthropic（Claude 系列 / Claude Code）
- **做什么**：通用推理产品；无预测专用产品。Claude 系列模型在 Metaculus bot 锦标赛中表现优异（2024 Q4 的 Claude 3.5 Sonnet bot 是当季第二强 bot，[Metaculus 报告](https://www.metaculus.com/notebooks/35291/q4-ai-benchmarking-results)）。
- **技术路线**：LLM 推理 + Agent。
- **成败关键**：营收未公开（第三方报道差异大）。定位同 OpenAI——基座提供者，预测应用层留白。

#### 15. Google（Gemini Deep Research / WeatherNext / 内部预测市场）
- **做什么**：Gemini 系列通用研究产品 + WeatherNext 天气预测商业平台 + 内部预测市场实验史（Corral 曾失败，GleanGen 作为内部工具被用于 LLM 预测研究，[Pratt et al. 2024](https://aclanthology.org/2024.futured-1.5.pdf)；另见 [FutureSearch 相关复盘](https://futuresearch.ai/blog)）。
- **技术路线**：LLM 推理 + 物理模型平台化。
- **成败关键**：Gemini 3 Pro 目前是 FutureEval 模型榜最高分（≈14.6，仍低于人类 Pro 35.7）。**谷歌内部预测市场两度受挫说明：企业内部预测市场机制本身难落地**，是重要反面教材。

### I. 开源 LLM 社会模拟（本任务重点评估对象）

#### 16. MiroFish（github.com/666ghj/MiroFish，盛趣孵化）
- **做什么**：开源『群体智能预测引擎』——从真实世界种子信息（新闻/政策/金融信号）构建数字平行世界，数千个有独立人格、长期记忆的 LLM 智能体自由交互演化，从『上帝视角』注入变量后观察涌现结果来预测未来（舆论、金融、文学结局等）。
- **技术路线**：**LLM 模拟**——多智能体社会模拟（引擎基于 CAMEL-AI 的 OASIS，记忆用 Zep Cloud，兼容 OpenAI SDK 格式的 LLM API）。
- **项目数据**（2026-08 快照，[GitHub](https://github.com/666ghj/MiroFish)）：**69.9k stars / 10.9k forks / 428 watching**；AGPL-3.0；2025 年 12 月发布，半年左右从 0 涨到 6.9 万星（发布初期至 2026 年中约 1.7 万星，[Medium 介绍](https://medium.com/@balajibal/mirofish-multi-agent-swarm-intelligence-for-predictive-simulation-09771e60b188)）。获得盛趣集团（Shanda Group）战略支持与孵化，正在招聘（简历投 mirofish@shanda.com）。
- **商业模式与营收**：**无**——纯开源项目，无企业版、无 API 收费、无任何营收信号。
- **市场验证评估（关键结论）**：
  - ✅ 已验证的：开发者/开源社区热度（star 数量级罕见，国内大厂级开源影响力）；'LLM 多智能体社会模拟'作为研究/演示范式有吸引力；舆论模拟等场景有演示价值。
  - ❌ **未验证的**：①**没有任何基准/盲测/回测数据**证明其预测比基线（单 LLM 检索、Metaculus 聚合、传统统计）更准——GitHub Discussion #280 明确承认金融预测是 'coming soon'，代码库中**尚无任何金融示例或配置**（[讨论链接](https://github.com/666ghj/MiroFish/discussions/280)）；②无企业客户/付费案例；③无营收；④社区讨论中用户已自发质疑『智能体越多越准』的假设（[Discussion #193](https://github.com/666ghj/MiroFish/discussions/193)）。
  - **结论**：MiroFish 是**『开发者热度成功、商业模式与预测效果均未验证』**的典型——star 数不能证明预测能力；其『社会模拟→涌现预测』叙事与 ForecastBench/Metaculus 所确立的『可量化评分』标准完全脱节。对创业团队的参考价值：作为**产品形态与传播范式的灵感来源**（中国团队最擅长的开发生态打法），但**绝不能作为技术路线可行性的证据**。

#### 17. Halawi et al. LLM 预测系统（UC Berkeley，研究参照系）
- **做什么**：检索增强的 LLM 预测系统——自动搜索信息→生成预测→聚合多模型，接近并部分超过人类众包预测者水平（[NeurIPS 2024](https://proceedings.neurips.cc/paper_files/paper/2024/file/5a5acfd0876c940d81619c1dc60e7748-Paper-Conference.pdf)，[代码](https://github.com/dannyallover/llm_forecasting)）。
- **意义**：这是『LLM 预测』可复现的最强基线——**检索增强 + 多模型集成 + 概率校准**，成本约每问 1–6 小时 GPU。证明技术路线成熟度：**『RAG + 聚合』已学术验证，『多智能体社会模拟』未验证**。

#### 18. Mantic AI（英国）
- **做什么**：AI 原生预测公司，B2B 卖预测（官网已展示 Meta EPS 等标的预测）；联合创始人出自 Google DeepMind。
- **成绩**：Metaculus Cup 2025 夏季赛第 8 名（击败大量人类职业预测者，60 道题；2024 年 AI 还排 ~300 名，[The Guardian 2025.9.20](https://www.theguardian.com/technology/2025/sep/20/british-ai-startup-beats-humans-in-international-forecasting-competition)）。Metaculus CEO Deger Turan 评价 'impressive'，并预测 AI 或于 **2029 年前后**追平人类顶尖预测者（[NDTV](https://www.ndtv.com/science/ai-beats-humans-in-predicting-future-at-international-competition-9312972)）。
- **成败关键**：目前是『AI 预测服务』最接近 PMF 的创业样本（做预测并直接卖预测），但融资/营收/客户均未公开，尚无规模化证据。

---

## 三、赛道格局总结

### 1. 哪些模式被验证 ✅
| 模式 | 验证证据 | 代表 |
|------|---------|------|
| **预测市场（真金白银）** | 2025 年全球融资 $37 亿+、年交易量数百亿美元；监管路径明确（CFTC） | Polymarket、Kalshi |
| **众包模型聚合 → 真实资管** | 10 年业绩、$5.5 亿 AUM、JPMorgan $5 亿容量 | Numerai |
| **数据集成 + AI 的政企安全/情报订阅** | $26.5 亿收购、$3 亿年营收 | Recorded Future |
| **AI 天气预报（物理数据）** | 90%+ 指标超 ECMWF、已进大厂产品 | GraphCast、GenCast |
| **超级预测者聚合方法学** | IARPA ACE 实证 30 年研究、GJP 夺冠 | GJP、Metaculus |
| **LLM 检索+集成预测（研究层）** | NeurIPS 论文接近人类水平 | Halawi et al. |
| **LLM 预测能力度量** | ForecastBench/ FutureEval 成为行业标准 | ForecastBench、Metaculus |

### 2. 哪些是噱头/未被验证 ❌
- **LLM 多智能体社会模拟（MiroFish 模式）**：star 69.9k 但零基准、零客户、零营收——『涌现预测』目前是叙事不是能力。没有对照实验证明它比单 LLM + RAG 更准，且 token 成本高一个数量级。
- **预测警务（PredPol）**：已被证伪 + 社会抵制 + 倒闭。
- **企业内部预测市场**：Cultivate Labs 主动砍掉、谷歌 Corral 死亡——机制对 B2B 是负担。
- **纯『AI 预测大众娱乐』**：无人跑通付费；大众预测市场靠体育博彩赚钱而非预测本身。

### 3. 空白地带（机会所在）📍
1. **『AI 预测服务』B2B 化**：Mantic AI 刚起跑；把 LLM 预测卖给企业（供应链/地缘风险/营销/招聘）做订阅，直接对标 Metaculus Pro 服务但 AI 原生、成本低百倍。
2. **AI 预测的『度量+合规』中间层**：中国版 ForecastBench / 预测评分体系（面向监管与行业标准）。
3. **垂直场景 + 独家数据**：天气已验证，能源、大宗、气候风险、公共健康、跨境电商选品等『数据可得、可回测、有预算』的垂直面仍空。
4. **人机混合（AI + 专家加权聚合）**：Cultivate Labs 的 Hinsley 与 Metaculus 都指向『AI 与人类聚合优于任何单方』——组合层产品化没人做好。
5. **中国语境空白**：全球玩家（Polymarket/Kalshi/Recorded Future）全部无法进入中国；本土监管下『预测』只能以合规咨询/研究/企业服务形态存在。

### 4. 对 200–500 万人民币、从零起步的中国团队的直接启示
- 预测市场（Polymarket/Kalshi）模式在中国**不可行**（法律红线），且需要亿级流动性——排除。
- Numerai 模式需要牌照、资本、十年业绩——排除。
- **可做**的：①借鉴 Halawi/Metaculus 已验证的『RAG + 多模型集成 + 概率校准』管线做垂直 B2B 预测服务；②用中国独有的数据/场景（如电商、舆情、供应链）做可回测的预测产品；③把『人机混合预测』做成企业订阅 SaaS（对标 Cultivate Labs 但 AI 原生）。
- **不要**把 MiroFish 式『千人智能体模拟』当核心卖点——它可以做传播噱头，但必须配套可量化回测的预测管线，否则就是产品演示而非产品。

---

## 四、主要来源

- Metaculus FutureEval/排行榜/锦标赛：https://www.metaculus.com/futureeval ；https://www.metaculus.com/tournament/fall-aib-2025 ；https://www.metaculus.com/notebooks/35291/q4-ai-benchmarking-results
- Q2 2025 锦标赛（人类胜 bot）：https://www.lesswrong.com/posts/Surnjh8A4WjgtQTkZ/q2-ai-benchmark-results-pros-maintain-clear-lead
- GJP/GJI：https://en.wikipedia.org/wiki/The_Good_Judgment_Project ；https://goodjudgment.substack.com/p/a-primer-on-good-judgment-inc-and
- Polymarket 融资/数据：https://finance.yahoo.com/news/polymarket-reveals-205m-undisclosed-funding-134543194.html ；https://sacra.com/c/polymarket
- Kalshi：https://www.nytimes.com/2025/10/10/business/dealbook/kalshi-prediction-market-fundraising.html ；https://finance.yahoo.com/news/kalshi-raises-300m-5b-valuation-135442134.html ；https://www.cftc.gov/PressRoom/PressReleases/9185-26 ；https://www.cnbc.com/2026/05/27/prediction-markets-white-house-cftc-kalshi-polmarket-gensler.html
- Numerai：https://blog.numer.ai/jpmorgan-secures-500m-capacity ；https://blog.numer.ai/numerai-raises-30m-series-c-at-500m-valuation ；https://fintech.global/2025/11/24/numerai-lands-30m-to-scale-ai-powered-hedge-fund
- Recorded Future：https://www.cybersecuritydive.com/news/mastercard-recorded-future-acquisition-cybersecurity-banking-card-payments/726930 ；https://www.recordedfuture.com/newsroom/press-releases/mastercard-to-acquire-recorded-future
- Palantir：https://mungomash.com/orgs/palantir/customers ；https://investors.palantir.com/files/2025%20FY%20PLTR%2010-K.pdf
- MiroFish：https://github.com/666ghj/MiroFish ；https://github.com/666ghj/MiroFish/discussions/280 ；https://github.com/666ghj/MiroFish/discussions/193
- ForecastBench：https://arxiv.org/abs/2409.19839 ；https://www.forecastbench.org ；https://github.com/forecastingresearch/forecastbench
- IARPA ACE：https://www.iarpa.gov/newsroom/article/iarpa-announces-publication-of-data-from-the-good-judgment-project
- 天气：https://www.nature.com/articles/s41586-024-08252-9 ；https://deepmind.google/blog/gencast-predicts-weather-and-the-risks-of-extreme-conditions-with-sota-accuracy ；https://www.meteomatics.com/en/weather-api/fourcastnet-graphcast-now-available
- PredPol：https://themarkup.org/prediction-bias/2023/10/02/predictive-policing-software-terrible-at-predicting-crimes ；https://en.wikipedia.org/wiki/Geolitica
- BloombergGPT：https://www.bloomberg.com/company/press/bloomberggpt-50-billion-parameter-llm-tuned-finance
- Halawi et al.：https://proceedings.neurips.cc/paper_files/paper/2024/file/5a5acfd0876c940d81619c1dc60e7748-Paper-Conference.pdf
- Mantic AI：https://www.theguardian.com/technology/2025/sep/20/british-ai-startup-beats-humans-in-international-forecasting-competition ；https://www.mantic.com
- Cultivate Labs：https://www.cultivatelabs.com/posts/why-we-stopped-supporting-prediction-markets ；https://www.cultivatelabs.com/forecasts
