# 五个领域的概率计算与市场对照

`predictor.nextgen.engines` 只做内存计算。调用方先冻结问题、历史快照、信息截止时间和证据编号，得到预测后持久化独立结果，最后读取同题报价做融合。不得把预测市场的报价、摘要或搜索结果塞进独立输入。

## 调用约定

```python
from datetime import UTC, datetime, timedelta
from predictor.nextgen.engines import Abstain, blend, predict

parts = predict(
    domain="tech", metric="stable_release", operator="occurs", threshold=None,
    measurement="event", history=[7, 9, 5, 8, 10, 6, 12, 7],
    horizon_steps=5, age_steps=3,
)
p = parts["specialist"]["probability"]
t = datetime(2026, 1, 1, tzinfo=UTC)
pooled = blend(p, 0.60, frozen_at=t, market_read_at=t + timedelta(seconds=1))
```

这是可复现的算例，不能计入战绩。成功时 `parts["baseline"]`、`parts["specialist"]` 和 `pooled` 都是可 JSON 序列化的字典，包含 `probability`、`method`、`version`、`parameters`、`rationale`。数据不足或口径冲突会抛出 `Abstain(ValueError)`，由上层记录拒答原因。拒答不得生成概率为 0.5 的实际作答记录。题目已有合格真值时，评测器另按[事先登记的服务口径](science-v2.md)使用 0.5 作为缺答替代，并同时披露覆盖率和仅实际作答的成绩。

| domain | measurement | history 口径 | 其他输入 |
| --- | --- | --- | --- |
| tech | event | 同项目正式公开发布的完成间隔 | `age_steps` 为当前已等待时长 |
| corporate | event | 同公司同类披露间隔，或同类交易自公告至后续状态的时长 | `age_steps`，可传 `statuses` 区分 `event`、`competing`、`censored` |
| macro | first_release | 同口径官方初值，按期升序 | `precision` 为小数位数 |
| supply | value、first_release、close 或 event | 库存等同口径数值，或独立的政策事件间隔 | 可传 `season_steps`，如周频年季节性用 52 |
| price | close、touch、settlement、value | 完成的收盘、结算或定盘序列，触及用收盘及同期高低 | 必传 `precision`，触及另传等长 `highs`、`lows`，可传 `start_offset_steps` |

事件题用 `operator="occurs", threshold=None`，时长单位必须一致。数值题用 `ge/gt/le/lt/eq` 和同单位阈值。步长由采集方按正式日历、发布频率或交易时段确定，绝不从标题猜测。可传 `history_measurement` 核对历史口径。可传 `cutoff_at` 与逐条 `available_at` 核对已知时间，均须 UTC aware datetime。没有逐条时间时，模型只接受上游已按截止时间裁剪的序列，无法独自证明历史无泄漏。

上例基线约为 0.449548，专业结果为 0.5，融合为 0.55。事件恰好发生在窗口右端时不计入。接入时使用 `predict(**features(rule, feed, cutoff=t), cutoff_at=t)`，其中 `features` 来自 `predictor.nextgen.contracts`。保存原始输入与证据 ID，`history_sha256` 只用于校验序列内容和顺序。时间点、报价隔离以及报表版本由调用方的证据和冻结记录证明。

## 方法与解释

### 发行、披露、交易与政策事件

基线 `constant_hazard` 假定风险率恒定。设历史目标事件数为 D，所有终止数为 E，总暴露时间 T 包括历史随访及当前等待时间，未来跨度 h 的概率为 `D/E × (1 − exp(−E h/T))`。当前未完成间隔只计一次，不能再放进历史。

专业模型估计窗口 `[age_steps, age_steps + horizon_steps)` 内的发生率。只在持续到窗口开始的历史样本中估计，按时间排序并合并同一时点的终止和删失。每个时点有 n 个仍在观察中的样本，出现 d 个目标、c 个竞争终止，累积发生率增加 `S × d/n`，存续率 S 乘以 `1 − (d+c)/n`，最后移除同一时刻的删失。没有竞争终止时退化为 Kaplan–Meier，有竞争终止时使用 Aalen–Johansen。至少五个历史间隔，起点风险集至少三项，缺少历史目标、删失造成的未识别尾部均拒答。最小样本量为工程保护条件，不能保证估计稳定。

* 发行事件只说明约定制品已公开。GitHub 按 `published_at` 且排除草稿和预发布；PyPI 使用符合版本规范且未撤回文件的首次有效上传。它们不能证明产品已向所有客户开通或性能承诺已经兑现。
* SEC 8-K Item 2.02 是业绩披露。并购交割题必须另建公告与完成的匹配样本，不能把所有 8-K 当成交割。放弃交易传 `competing`，截止仍未决传 `censored`，成交传 `event`。删失独立性和样本可比性由上游研究确认。
* Federal Register BIS 规则刊登与实际货运、交期或库存是不同问题。前者用事件模型，后者按量化口径单独建模。公告间隔不提供政策因果效应。

### 宏观初值与供应数量

两类的主要对照 `historical_change_replay` 将每段已完成的同跨度净变化加到末值，得到 `x[n] + x[i] − x[i−h]`。共 n−h 段，保留零和负变化。当前水平随趋势上升时，直接对历史水平计数常常会虚低。旧频率及其平滑值只在 `historical_level_hits`、`historical_level_frequency`、`historical_level_probability` 中保留，用于诊断。

* `direct_ar_first_release` 在初值上拟合 `x[t+h] = a + b x[t] + ε`。每个历史起点只用因变量也在当时已知的样本估计 a、b，再计算 h 步误差。当前拟合值加这些滚动误差形成经验分布。要求每次至少八对训练观测且至少八个可用滚动误差。不可将修订后历史当初值，不能把缺报月份悄悄压缩成连续月份。ALFRED 的 `output_type=4` 和 BLS 的 1st 列可用于初值。PAYEMS 人数水平与 BLS 的净变化初值是不同指标。
* `DFEDTARU` 单独使用 `policy_change_transition`。按最近一期升、平、降匹配历史起点，对未来 h 期的离散净变化计数，以每个已见步幅半个样本的多项 Jeffreys 先验平滑。至少三项匹配转移，历史须覆盖至少两种步幅。保留不变概率质量，升、平、降使用同一分布。当前采集方以月末上限作为近似参照，包含未开会的月份，不能将其解释为逐会议历史，也不能把生效日当成信息首次公开时刻。
* `seasonal_change` 的 h 步预测中心为 `x[t] + x[t+h−s] − x[t−s]`，叠加历史同跨度滚动误差。s 对周频天然气库存可设 52，要求两周期以上、h 不超过 s、至少八项误差。无已知周期的 `conditional_change` 按最近一期变动方向选取历史，再重放后续 h 步变化，至少八段可比样本。历史修订和跳周会改变模型输入，需要存档。

### 价格与延后开始的触及

`close` 只看第 h 根完整收盘。`settlement` 必须另传 `history_measurement="settlement"`，使用真实结算序列。`value` 用于定义清楚的单一时点数值，如官方定盘。不得把现货收盘价标为结算价。历史至少有 24 个已完成收益及三段 h 步数据，单次上限 366 步。仅支持正价格。精度为 0 到 12 的整数小数位，输入阈值与观测须落在同一刻度上。模拟输出使用十进制半入舍入后比较；真实观测不会被四舍五入来通过校验。

`touch` 的上行比较使用高点，下行比较使用低点。高低价序列必须完整且包含对应收盘。最高和最低无法证明某个价位恰好成交，故拒绝 `touch + eq`。可设置 `start_offset_steps=k`，只计第 k+1 至 h 根，0 ≤ k < h。默认 k=0，其余口径必须为零。例如最后收盘在 00:00，按小时模拟至 04:00，但从 01:00 才允许命中，就用 h=4、k=1。第一小时仍影响后面三小时的价格和波动。已触及或已开始但缺少完整历史的情形须由上游拦截。

* `circular_historical_returns` 从每个历史起点把相对路径平移到当前价格，跨尾部时循环拼接。起点集合不随跨度改变。跨尾部路径是重放样本，不是连续实盘成交记录。
* `filtered_block_bootstrap` 计算对数收益，前八步均方值初始化波动。候选半衰期为不超过样本长度的 2 的整数次幂，逐步用上一时刻方差 v 对本期收益 r 评价 `log(v) + r²/v`，再用 `λv + (1−λ)r²` 更新，选择平均损失最小的 λ。该选择只使用预测截止前历史，得分仅供拟合诊断。
* 对波动标准化收益去均值并归一化，保留同根高低点相对收盘的距离，按环形连续块抽样并递推波动。块长用可用残差数的四次方根取整，是经验选择，需样本外验证。每条路径有独立本地随机源，固定 `seed=0` 共 4096 条。相同输入改变门槛、延后观察起点或延长预测期共享已有路径，保持嵌套关系。记录 `decay`、`qlike`、`block_length`、`volatility`、`seed`、`hits`、`draws` 与原始命中比例的蒙特卡洛标准误。后者只衡量有限模拟次数带来的波动，不能代表模型置信区间。

一般二元样本比例 q 采用 `(m q + 0.5)/(m + 1)` 平滑。完整独立二项样本对应 Jeffreys 后验均值。重叠窗口、删失或模拟样本下只是边界正则化，不能解释成有 m 个独立事件。路径模拟的平滑样本数取历史残差数和模拟次数的较小值。独立二元平滑适合按题评分；如需一个总和为一的完整离散预测分布，应直接使用共同的分布或计数，不能把各二元阈值平滑结果当作互斥多分类相加。

### 独立冻结与市场融合

`predict` 不接受盘口、市场先验或自由文本。由上层筛选证据并核对同一目标、同一观察窗与规则摘要，先把独立概率及方法参数写入冻结记录，再读取同题报价。纯计算函数无法约束外部网络访问，也不能自行证明提问过程未接触市场。存在间接赔率信息、时间证据不足或缺少独立冻结记录的样本不得参加严格盲测。

`blend` 强制 `frozen_at < market_read_at`，若提供报价时刻还须满足 `market_as_of <= market_read_at`。可用 `max_quote_age=timedelta(...)` 拒绝陈旧报价，指定时必须提供报价时刻。默认 `equal_linear_pool` 是独立概率和同题市场概率的算术平均，只作对称实验对照。无有效报价时不调用。2026-12-27 的旧库只读备份有 2251 条预测、零个非空配对组，无法用它们拟合权重。

显式传入 `training` 及当前 `event_id` 时，采用 `experimental_brier_pool`。每个 `BlendPair` 需要历史事件标识、两臂概率、真值、`verified=True`、`blind=True` 和四个 UTC 时间，依次满足 `frozen_at < market_read_at < known_at <= verified_at < 当前冻结时间`。每事件仅一个历史配对，排除当前事件；同题同口径、预先指定的预测期和版本由上游保证。令 a 是独立概率，b 是市场概率，d=b−a，y 是已核验结果。最小化同题 Brier 的凸组合权重为 `w = clip(Σ d(y−a)/Σ d², 0, 1)`，输出 `(1−w)a + wb`。两臂完全相同时权重不可识别，拒绝拟合。保存训练集摘要、事件数和权重。训练集不能充当评测集，结果不自动晋升，不能把线性池称作校准后概率。

## 真实样本验证与复现

2026-12-27 UTC 经公开接口读取，未使用密钥、交易或付费模型。下表是扩展窗口的**探索性历史回放**。取指定范围内末 20 个目标，每次只使用目标前已经完成的历史，Brier 为同题 `mean((p−y)²)`，越小越好。每行均完成 20 次，重叠窗口、重复来源及同一资产的不同目标不可合并计作独立证据。历史接口反映抓取日可见的版本，可能有修订、撤回、存活偏差。没有当时逐次抓取的证据链，不计前瞻战绩，不用于调参、提升权重或证明市场优势。

| 样本与目标 | 留出目标 | 主基线 | 专业 |
| --- | --- | ---: | ---: |
| GitHub CLI 下次正式发布，14 天内 | 2025-04-30 至 2025-12-10 | 0.211653 | 0.220004 |
| PyPI FastAPI 下次正式发行，14 天内 | 2025-12-02 至 2025-12-27 | 0.080100 | 0.063812 |
| Apple SEC 8-K Item 2.02，92 天内 | 2021-01-27 至 2025-10-30 | 0.154132 | 0.107207 |
| BLS 季调非农净变化初值 ≥ 150 千人 | 2024-02 至 2025-09 | 0.234216 | 0.202622 |
| EIA 原油库存 ≥ 上周，52 周周期 | 2025-08-15 至 2025-12-26 | 0.252595 | 0.267793 |
| EIA 原油库存 ≥ 上周，不设周期 | 同上 | 0.252595 | 0.261014 |
| EIA 天然气库存 ≥ 上周，52 周周期 | 同上 | 0.228472 | 0.044913 |
| EIA 天然气库存 ≥ 上周，不设周期 | 同上 | 0.228472 | 0.051673 |
| Coinbase BTC-USD 7 日末收盘 ≥ 当前 | 2025-04-21 至 2025-09-01 | 0.261453 | 0.245786 |
| 同一资产 7 日内触及当前价的 102% | 同上 | 0.220290 | 0.204883 |

GitHub CLI 和原油的专业结果落后。天然气的留出期横跨注气和采暖季，方向高度相关，不能据这段样本宣称稳定优势。旧水平对照在非农、原油、天然气上的 Brier 分别为 0.365107、0.267456、0.471379，仅供比较。更换主基线依据是历史水平与当前趋势目标错位，未按留出结果筛选参数。

### 样本构造

1. [GitHub Releases](https://docs.github.com/en/rest/releases/releases) 在 `cli/cli` 取 v2.39.1 至 v2.83.2 的公开非预览版。[PyPI](https://docs.pypi.org/api/json/) 取 FastAPI 2023—2025 年三段数字版本的首个有效 wheel 或 sdist，排除撤回项。[SEC submissions](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) 取 CIK 0000320193 在 2016-01-26 至 2025-10-30 的 8-K，按 [Item 2.02](https://www.sec.gov/forms/form8-k.pdf) 严格筛选。按公开或接收时间升序，用秒为单位构造间隔，起点为上次事件后一秒。每次仅用此前完整间隔，留出的下一次实际时间用于判定。
2. [BLS CES 版本表](https://www.bls.gov/web/empsit/cesnaicsrev.htm) 使用 2021-01 至 2025-09 连续 57 个月季调月变化的 1st 列。[2025-09 初值](https://www.bls.gov/news.release/archives/empsit_11202025.htm) 为 119 千人，实际公布日为 2025-11-20。[2025-10 没有单独的就业报告](https://www.bls.gov/bls/2025-lapse-revised-release-dates.htm)，企业调查随 11 月合并发布。校验 [FRED 初值参数](https://fred.stlouisfed.org/docs/api/fred/series_observations.html) 与 [联储利率调整记录](https://www.federalreserve.gov/monetarypolicy/openmarket.htm) 时需区分公告和生效时间。
3. [EIA WCESTUS1](https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=WCESTUS1&f=W) 为不含战略储备的商业原油库存，千桶。[EIA 天然气周报](https://ir.eia.gov/ngs/) 使用历史表中的 EIA-912、Lower 48，单位 Bcf。两者取 2021-01-01 至 2025-12-26 每周五共 261 个调查期，精度 0，h=1。历史表不能充当原始首报证明，见 [修订规则](https://ir.eia.gov/ngs/revisions.html)。[Federal Register](https://www.federalregister.gov/developers/documentation/api/v1) 的 BIS 政策题只检查独立时间窗，不和库存数量拼接。
4. [Coinbase Exchange](https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles) 取 BTC-USD 的 86400 秒成交 K 线，UTC 开始日期从 2025-01-01 至 2025-09-01，检查 244 根连续。自最后一根向前每七天一个目标，日期按 K 线开启日标识。每次以窗口前一天的收盘为起点，触及阈值四舍五入至分，精度 2、偏移 0、种子 0。时间窗内缺失交易记录不得擅自插值。

`tests/nextgen/test_engines_replay.py` 固化五个较短的公开历史切片与单独留出值，覆盖同一规则进入预测、未决、核验、评分的流程。测试逻辑时钟只用于检查可得时间，绝不写入正式账本。重跑这些小切片与上表滚动回放的样本量不同。

### 版本和原始研究

* 2.0.0 引入事件、初值、供应、路径模拟与独立融合。2.1.0 加入触及起点偏移。2.2.0 将宏观与供应主对照更换为同跨度变化重放，无周期供应专业模型采用方向条件频率。2.3.0 增加政策利率离散转移。2.3.1 加强标识符及数字校验，回归先减去首个已知观测再计算，降低大数相减的精度损失。
* [Kaplan 与 Meier，1958](https://doi.org/10.1080/01621459.1958.10501452) 和 [Aalen 与 Johansen，1978](https://www.jstor.org/stable/4615704) 用于删失与竞争风险。
* [Hyndman 与 Athanasopoulos](https://otexts.com/fpp3/tscv.html) 说明滚动起点评估。[Hall、Horowitz 与 Jing，1995](https://doi.org/10.1093/biomet/82.3.561) 说明块长依赖统计目标。[Patton，2011](https://doi.org/10.1016/j.jeconom.2010.03.034) 讨论带噪波动代理的损失函数。
* [Gneiting 与 Ranjan，2013](https://doi.org/10.1214/13-EJS823) 讨论概率分布聚合与校准限制。本项目未声称等权或拟合权重天然校准。
