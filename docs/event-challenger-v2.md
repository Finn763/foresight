# 事件时间候选的影子核查

## 计算候选成绩前锁定的方案

本次只检验一个候选 `discounted_aj_hazard_pool`，版本 `event-shadow-1`。不按项目、公司或输赢分配权重。已读[主回放](replay-v2.md)和[补充回放](additional-replay-v2.md)公布的现役成绩。以下设计于 2026-12-27 在首次计算候选归档成绩前写定，未做外部预登记。独立复算可以发现错误，无法恢复从未看过的测试集。禁止用这批成绩训练、选参、自动晋升或计入前瞻战绩。

### 问题和观测

* 预测同口径历史下，已等到时长 `a` 时，在 `[a, a+h)` 内先发生目标的概率。只收 `tech/corporate/supply` 的 `event`、`occurs`、空阈值。历史从旧到新，标签依次为目标、竞争终止或右删失，省略时全为目标。每条可得时刻必须是 UTC，非降序且不晚于 UTC 截止，允许整份快照同刻可得。拒绝缺少时钟或时刻不匹配的输入。
* 正式发行、同类 SEC 申报、BIS 刊登使用相邻时刻差。延期后继续从原事件累计已确认的等待，当前间隔仅计一次暴露，不能把延期写成一次完成或取消。真正阻止目标发生的终止才记 `competing`。未知后续的随访只到最后确认时刻。变更目标、明确取消当前问题、已经命中或缺少完整观察应由上游停止预测。
* FDA 原始 PMA 和 FDIC 合并生效问一个完整美东窗口中是否至少一件。只用已过索引等待的非重叠窗口，取首个命中日中点，未命中在右端删失。登记延迟期间没有存活证据，重查仍须 `a=0`、保持原跨度。对这两个指标校验上述形状。已见但尚未成熟的记录不能充当已判负例。
* 日数先分别按十进制转到整数微秒（最近值，正中取偶），再加起点和跨度。历史和跨度必须严格为正且至少一格，已等待不能为负。未声明日单位的等距步长按精确十进制处理。所有相等时刻先同时处理两类终止，再移除删失。右端上的观测仍支持随访，但窗口内不跳变。

### 固定估计式

1. 先检查全部输入，再取最近 128 条，按原序距离最新记录的条数 `j` 赋权 `w = 2^(-j/16)`。半衰期 16 条，保留 8 个半衰期。先折扣再按年龄筛选，避免仅剩的老记录恢复满权。样本顺序按可比间隔或成熟窗口计，不按不等长的抓取批次计。
2. 条件风险集取 `t ≥ a`。以 `F=0, S=1` 起算，各 `t < a+h` 处的在险权重、目标和竞争终止权重为 `Y,d,c`。用跳前存续率更新 `F ← F + S d/Y` 与 `S ← S (1 − (d+c)/Y)`。全程没有删失时等于折扣后的在险样本命中比例。
3. 固定收缩强度的依据为风险集中终止记录和最远随访点删失记录的权重之和 `m`。更早删失者仍参与在险分母和暴露时间，不能像完整轨迹一样增加置信权重。此保守计数与查询跨度无关，避免扩大窗口时权重变动引起概率下降。少于 5 条、没有历史目标、起点在险少于 3 条、`m < 2`，或最远随访早于右端且仍有删失未决时拒答。
4. 用取样范围内全部记录估计平滑参照。令 `D` 为目标权重，`K` 为两类终止权重之和，`L = a + Σ w t`。恒定总风险率按折扣似然和尺度先验 `1/λ` 得到形状为 `K`、率为 `L` 的 Gamma 分布。将未来存续率对其积分，按目标份额分配，得 `B = (D/K) [1 − (L/(L+h))^K]`。当前未完间隔只加入 `L`。有竞争退出时不能将其当作普通失访。
5. 唯一输出为 `p = (m F + 4 B + 0.5)/(m + 5)`。四份平滑参照使小风险集更多借用全程信息，两端各半份防止断言必然。折扣限制长期历史的总权重。两部分使用同一资料，合并是工程正则化，不能解释成独立样本的精确后验。给定相同历史和起点，两个分量随跨度非降。

### 评分计划

| 只读目录 | archive SHA-256 | samples SHA-256 |
| --- | --- | --- |
| `data/nextgen/replay` | `f760a07ca0e2117fb91eaccd4a40be9ec1b363e0715c7a166be17f30a82b4165` | `b42f6cc74742503dc9706b57910a82e959c2782c8f56b44d3f026f752b20dc13` |
| `data/nextgen/supplemental-replay` | `53c8dd96607809b06aee4eed425266a7c4b72f41e0b32c8ca27d7004889b941a` | `890d9e866646568b0303f2d847180957a34c3bc00b734875ef3f4b2bee1b89c6` |

* 固定两批归档内全部 11 个事件系列。沿用 2017-01-01 至 2026-12-27 UTC 的原始滚动起点和冻结规则。按起报时刻从 2024-01-01 UTC 留出，跨界只进全期，含早期或跨界同簇的留出另做剔除核对。每期重新裁剪可见事实，允许使用此前已公开的留出观测。特征、规则和标签与归档逐题核对，待定和排除保留数量但不计损失。
* 每系列以留出共同作答窗口的现役专业臂 Brier 减候选 Brier 为主，正为胜，负为负，零为平。另核对恒定风险基线、自然对数损失、候选及现役覆盖、早期和全期、仅新事件簇、事件等权及服务分。已判定的拒答仅在各臂服务分中按 0.5 代算。不能把筛掉难题当作增益。
* 将事件簇整体归到第一次配对所在 UTC 季度，按季度有放回抽 5,000 次，种子 0，按抽到的窗口数加权，取排序后第 125 与 4,875 项。少于 8 个季度不报区间。只有同题主增益至少 0.005、区间下端大于零、对数损失不升、服务和仅新簇增益均正才记为值得继续前瞻核查。门槛只用于描述，不能触发部署。
* 预先分查三个风险点。候选起点风险集 3 至 7 条，现役概率不高于 0.10 或不低于 0.90，以及最近 8 个完整间隔中位数相对前 8 个至少翻倍或减半。第三组仅适用于相邻事件间隔。分组可重叠，检查方向和样本量，不能据此再选参数或声称因果关系。

方法依据见 Kaplan 与 Meier（1958，doi 10.1080/01621459.1958.10501452）的乘积极限估计、Aalen 与 Johansen（1978，Scandinavian Journal of Statistics 5, 141–150）的删失多状态转移估计、Roberts（1959，Technometrics 1, 239–250）的几何加权及 Chen 与 Ibrahim（2000，doi 10.1214/ss/1009212673）的折扣似然。权重、阈值和组合式均为本次候选的事前设计。

## 留出核对与结论

### 2026-12-27 成熟时钟更正

上方评分计划原样保留，表中的 `b42f6c…` 是初算输入。**本次主样本只读 `4727cfa7cb438bb89b6cc01877bad2a6ac32382c79ed78b6b4fb85e7898b1f84`**。主归档和补充两文件的 SHA-256 沿用上表。新旧主样本各 2,008 行，逐行比对只有零起第 1195 行 `sample_f135ea931dad16925b70c28d` 的 `stage` 由 `early` 改为 `boundary`。IBM 8-K 该题在 2023-11-25 23:59 UTC 起报，窗口于 2023-12-31 00:00 UTC 结束，计入两天等待后于 2024-01-02 00:00 UTC 成熟。原标签为 0，现役和候选概率分别为 0.033333 和 0.118827，仍计入全期。

初算按主档窗口终点分段，早期为 846 窗、845 可判、745 现役作答、743 配对，跨界为 18 窗、18 可判、17 现役作答、17 配对。IBM 早期原为 27 / 38，增益 −0.03427，跨界原为 1 / 1。更正后 IBM 早期现役与候选 Brier 分别为 0.05807、0.09316，两个跨界窗口属于同一簇。下表均用新版分组。全期、留出及新簇留出不变。

### 留出结论

**Loki 和 FDA PMA 达到继续前瞻核查的门槛。** 11 个系列中，候选对现役专业臂的留出 Brier 七胜四负。四个系列的季度分块区间不含零，其中两胜两负。这个计数没有按样本量加权，也没有控制多重比较。保留单一候选及全部输赢，未按留出成绩重调参数。

### 两批归档如何对齐

初算在 Python 3.13.14 中只读核对两对文件指纹、21 份官方结构化证据对象、源记录及 97 个 BIS 文号对应的查阅时间。以 2017-01-01 日历为锚，独立生成每个起点，起报比开窗早一分钟。仅当已见历史且窗口可在归档边界内结束时入列。逐题对照规则、历史及特征摘要、事件簇与最后已见时刻的对应关系、时间分段、引擎 2.4.0 的两臂或拒答。用归档中落入左闭右开区间的原记录及收录条件另算目标与待定状态。此次按新版成熟时钟复核主档 458 窗、补充档 1,074 窗，共 1,532 窗。

* PyPI 两个项目各 14 天，IBM 8-K Item 2.02 为 35 天。GitHub 中 DuckDB 和 ONNX Runtime 各 30 天、Rust 21 天、Loki 14 天、scikit-learn 45 天，以上均用 UTC。BIS 按美东日历 10 天，间隔用实际 UTC 时差，保留夏令时造成的小时差。只取截止前及恰在截止的发行、接收或刊登记录，窗口内已预公开的 BIS 记录仅用于判定提前量。间隔题沿用合约在窗口起点的条件年龄，无法从特征单独推断起报到开窗这一分钟内的新事件。
* FDA 按决定后 31 天、FDIC 按同一生效日最早处理后 7 天模拟可见，再剔除超过截止的记录。FDIC 有 48 个起点的可见行不是按行数截断的前缀。从目标起点向前逐个切 14 个美东日，只取窗口末日加 45 或 60 天不晚于当时索引代理日的窗口。当前目录的索引日仅用于核对标签成熟。实际迟录可能超出这些代理期。
* 主档全部事件与补充 GitHub 均在窗口结束后再等两天。FDA、FDIC 从窗口结束的美东日期分别加 45、60 个日历日，取当地零时转 UTC。起报不早于 2024-01-01 00:00 UTC 的归留出。此前起报且严格早于分界成熟的归早期，恰在分界或之后成熟的归跨界。超过 2026-12-27 00:00 UTC 仍未成熟的不得计分。新簇核查从留出中剔除所有与早期或跨界同簇的记录，包括这些阶段未配对的记录。调度、判定与统计均在候选外完成。
* 每个裁好的截面以 `[cutoff_at] * len(history)` 表示该次逻辑快照的可得时间。没有把实际归档抓取时间倒签为历史收据。这批数据无法还原当时删除、撤回、补录、更正或提前获知的全部信息。

| 分段 | 调度 | 待定 | 可判 | 现役作答 | 候选作答及配对 | 候选覆盖 |
| --- | --- | --- | --- | --- | --- | --- |
| 早期 | 845 | 1 | 844 | 744 | 742 | 87.91% |
| 跨界 | 19 | 0 | 19 | 18 | 18 | 94.74% |
| 留出 | 668 | 26 | 642 | 619 | 609 | 94.86% |
| 全期 | 1,532 | 27 | 1,505 | 1,381 | 1,369 | 90.96% |

全期待定包括 BIS 已预公开的 19 窗及两登记库末端各 4 窗，没有其他排除。可判中候选拒答 136 次，其中 70 次缺少近期可比历史或目标、56 次在险不足 3 条、10 次折扣权重不足。留出相应为 2、23、8 次。留出现役覆盖 96.42%，候选少答 10 窗（Transformers 5、BIS 3、Loki 与 scikit-learn 各 1）。没有现役拒答但候选作答的可判窗口。

### 留出期同题比较

三个 Brier 均只在共同作答题上计算。各行先按未舍入概率逐题相减，再取均值。分母可能比原报告小。簇数和非空季度数用于解释区间，不能把同一等待周期的多次起报当成独立试验。

| 系列 | 配对 / 现役 / 可判 | 簇 / 季度 | 恒定风险 | 现役专业 | 候选 | 增益 | 季度分块 95% 区间 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Transformers | 72 / 77 / 77 | 60 / 12 | 0.17883 | 0.18513 | 0.17430 | +0.01083 | [-0.00443, +0.02871] |
| vLLM | 75 / 75 / 77 | 59 / 12 | 0.20766 | 0.19973 | 0.19709 | +0.00263 | [-0.01029, +0.01662] |
| IBM 8-K | 30 / 30 / 30 | 12 / 12 | 0.23642 | 0.01028 | 0.03205 | -0.02177 | [-0.02739, -0.01752] |
| BIS | 66 / 69 / 90 | 41 / 12 | 0.26028 | 0.26511 | 0.24838 | +0.01673 | [-0.00511, +0.03785] |
| DuckDB | 35 / 35 / 35 | 25 / 12 | 0.25314 | 0.22896 | 0.23472 | -0.00575 | [-0.02173, +0.00952] |
| Rust | 51 / 51 / 51 | 33 / 12 | 0.24955 | 0.16971 | 0.17726 | -0.00755 | [-0.01679, +0.00686] |
| ONNX Runtime | 35 / 35 / 35 | 26 / 12 | 0.24925 | 0.24159 | 0.24034 | +0.00126 | [-0.02089, +0.02453] |
| Loki | 76 / 77 / 77 | 44 / 12 | 0.26805 | 0.31155 | 0.26290 | +0.04864 | [+0.01877, +0.08166] |
| scikit-learn | 23 / 24 / 24 | 13 / 9 | 0.26281 | 0.23211 | 0.24275 | -0.01063 | [-0.01964, -0.00107] |
| FDA PMA | 73 / 73 / 73 | 52 / 11 | 0.20614 | 0.20250 | 0.18143 | +0.02107 | [+0.00356, +0.03812] |
| FDIC 合并 | 73 / 73 / 73 | 38 / 11 | 0.24723 | 0.24687 | 0.24460 | +0.00227 | [-0.01166, +0.01652] |

### 改变权重和计入拒答

对数损失与上表使用相同配对。事件等权先对各簇内的增益取平均，再对簇取平均。去除跨分段旧簇后仍有 600 对。服务列在每个系列的全部可判题上计算，各臂独立处理缺答。

| 系列 | 现役对数损失 | 候选对数损失 | 事件等权增益 | 新簇配对 / 增益 | 现役服务 Brier | 候选服务 Brier | 服务增益 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Transformers | 0.55809 | 0.53114 | +0.02228 | 70 / +0.01086 | 0.18871 | 0.17921 | +0.00949 |
| vLLM | 0.59191 | 0.58265 | +0.00368 | 75 / +0.00263 | 0.20103 | 0.19847 | +0.00256 |
| IBM 8-K | 0.09170 | 0.18907 | -0.02236 | 30 / -0.02177 | 0.01028 | 0.03205 | -0.02177 |
| BIS | 0.72070 | 0.68931 | +0.00373 | 66 / +0.01673 | 0.25409 | 0.24881 | +0.00528 |
| DuckDB | 0.64464 | 0.66225 | -0.00117 | 34 / -0.00246 | 0.22896 | 0.23472 | -0.00575 |
| Rust | 0.47212 | 0.52342 | +0.00266 | 51 / -0.00755 | 0.16971 | 0.17726 | -0.00755 |
| ONNX Runtime | 0.67127 | 0.67297 | +0.00024 | 34 / +0.00497 | 0.24159 | 0.24034 | +0.00126 |
| Loki | 0.82950 | 0.72020 | +0.07714 | 74 / +0.04942 | 0.31386 | 0.26274 | +0.05113 |
| scikit-learn | 0.65564 | 0.67820 | +0.00161 | 22 / -0.01360 | 0.23286 | 0.24305 | -0.01019 |
| FDA PMA | 0.59689 | 0.55023 | +0.01679 | 72 / +0.02087 | 0.20250 | 0.18143 | +0.02107 |
| FDIC 合并 | 0.68690 | 0.68229 | -0.00862 | 72 / +0.00056 | 0.24687 | 0.24460 | +0.00227 |

### 时间滚动

下表的损失及增益均用 Brier。vLLM 早期只有 6 对。BIS 没有可判的早期窗口，不能用全期与留出同向来声称跨期复现。

| 系列 | 早期配对 / 可判 | 早期增益 | 跨界配对 / 可判 | 全期配对 / 可判 | 全期现役 | 全期候选 | 全期增益 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Transformers | 97 / 110 | +0.00574 | 1 / 1 | 170 / 188 | 0.21355 | 0.20595 | +0.00760 |
| vLLM | 6 / 13 | +0.04181 | 1 / 1 | 82 / 91 | 0.20786 | 0.20226 | +0.00560 |
| IBM 8-K | 26 / 37 | -0.03508 | 2 / 2 | 58 / 69 | 0.03139 | 0.05932 | -0.02793 |
| BIS | 0 / 0 | — | 0 / 1 | 66 / 91 | 0.26511 | 0.24838 | +0.01673 |
| DuckDB | 35 / 44 | +0.01521 | 1 / 1 | 71 / 80 | 0.24964 | 0.24309 | +0.00655 |
| Rust | 41 / 49 | -0.01257 | 1 / 1 | 93 / 101 | 0.17505 | 0.18508 | -0.01003 |
| ONNX Runtime | 51 / 61 | -0.00788 | 1 / 1 | 87 / 97 | 0.24056 | 0.24478 | -0.00422 |
| Loki | 93 / 118 | +0.00977 | 1 / 1 | 170 / 196 | 0.25220 | 0.22525 | +0.02694 |
| scikit-learn | 36 / 55 | +0.00592 | 1 / 1 | 60 / 80 | 0.24028 | 0.24117 | -0.00089 |
| FDA PMA | 179 / 179 | -0.00097 | 4 / 4 | 256 / 256 | 0.22941 | 0.22404 | +0.00537 |
| FDIC 合并 | 178 / 178 | +0.00919 | 5 / 5 | 256 / 256 | 0.25431 | 0.24681 | +0.00750 |

### 三个预设风险点

每格为留出的“配对数/可判数 · 同题 Brier 增益”。小风险集按最近 128 条在起点仍在险的条数筛选，先分组再处理拒答。破折号表示没有可判案例或该分组不适用。

| 系列 | 小风险集 | 现役极端概率 | 间隔中位数突变 |
| --- | --- | --- | --- |
| Transformers | — | — | 29/30 · +0.00579 |
| vLLM | 5/5 · -0.01496 | 1/1 · +0.20207 | 16/17 · +0.00900 |
| IBM 8-K | — | 20/20 · -0.01968 | — |
| BIS | 12/15 · +0.05288 | 3/3 · -0.06571 | 5/5 · -0.00730 |
| DuckDB | 4/4 · -0.10681 | 1/1 · -0.08805 | 3/3 · +0.00824 |
| Rust | — | 18/18 · -0.02480 | — |
| ONNX Runtime | — | 1/1 · -0.10075 | 10/10 · -0.01228 |
| Loki | — | — | 42/42 · +0.04585 |
| scikit-learn | 1/2 · -0.05069 | — | — |
| FDA PMA | — | — | — |
| FDIC 合并 | — | — | — |

* **小风险集没有普遍改善。** 26 个可判窗口仅配对 22 个。BIS 的 12 对改善较大，但把另外三次拒答计入后，该组按 15 窗算的服务增益只剩 +0.00039。DuckDB 四个小风险集窗口全部命中，平均预测从 0.829 降到 0.625，收缩反而有害。
* **极端概率未必过度自信。** IBM 的 20 个极端预测和 Rust 的 18 个高概率预测方向全部正确。统一收缩削弱了规律性很强的时间信号。vLLM 的极端组仅有一题，不能据这一题证明改善。scikit-learn、Rust 和 FDIC 在事件等权下与窗口等权方向相反。
* **间隔变化的效果依系列而异。** Loki 在 42 个突变窗口的平均预测从 0.298 升到 0.432，实际频率 0.548。ONNX Runtime 同组反向，全留出虽小幅改善 Brier，对数损失却上升。Transformers 突变组的同题增益为正，服务增益为 −0.00157。没有分离折扣、参照和边界平滑的各自贡献。
* **进一步检查稳定性。** 这项按年和逐季剔除的描述检查在看过结果后追加。Loki 在 2024、2025、2026 年的增益依次为 +0.02604、+0.05686、+0.06422，但候选的留出 Brier 0.26290 仍高于固定 0.5 的 0.25。FDA 的年度增益依次为 +0.01668、−0.00294、+0.05624，且早期略输。按簇首个配对季度每次去掉一整块，Loki 的增益范围为 [+0.03663, +0.05723]，FDA 为 [+0.01665, +0.02849]。季度分块无法消除跨季依赖、事后选题或目录存活偏差。
* **适用边界。** 这里的申报仅是 IBM 的同类披露，审批是成熟窗口内至少一件获批，FDIC 是同口径合并生效，BIS 是规则刊登。不能外推单项申请成功、交易交割、政策实施或实际供货概率。归档不含显式竞争终止和窗内提前删失，这两种机制只有合成验证。若删失和结局相关，风险集可能有系统偏差。

## 调用与复算

用 `predictor.nextgen.event_challenger.predict(**x, cutoff_at=t, available_at=times)`，其中 `x` 为合约给出的事件特征，`times` 与全部历史等长，单条对应一个间隔或一个成熟窗口。返回字典本身就是一臂，可读 `probability`、`method`、`version`、`parameters`、`rationale`。将 `engines.Abstain` 保留为拒答。仅有这些特征无法检查目录完整性、确认某事件是否推迟，或从任意标题识别竞争终止，必须由调用方保证同口径、顺序和可得性。

`parameters` 记录了原始历史及可得时刻摘要、使用条数、起点在险数、折扣权重、两种概率成分和暴露。日单位另存整数 `start_us`、`end_us`。实现按时长倒序累加在险分母，递推与正向公式等价，可避免从总权重反复减小数。相同结果不代表有相同证据。对同一条时间序列，有效收据变更只影响收据指纹。

* 本文件最初写定的方案为开头 6,296 个 UTF-8 字节（LF），SHA-256 为 `60bff8b5538a6b62d7e35c53260dabd007dc63d41010fd9c62801b463eb43dcc`。初算后仅为候选增加十进制上下文隔离，防止指数大小写影响历史摘要。模型文件 SHA-256 从 `5743856b591ebd76647f90e4d8f592ea3d7d6ecf5e4ef12e3d9fd8a465fc8d6d` 变为 `1bc09ba147274f9bbc4a4ba1bea0d5c3592e334654231719d26fd604b1144103`。没有修改预测式或判定门槛。
* 在归档中，删失只发生在登记窗末端。初算另用 55 位十进制直接求加权命中比例和参照积分，含待定共复核 1,391 个概率、141 次拒答，最大绝对误差 `6.67e-16` 以内。把逻辑快照时刻再换成间隔终点或登记窗成熟日期与命中可见日的较晚者，按历史顺序取累计最晚时刻，全部概率和拒答仍一致。
* 更正后直接执行下方片段。另用不导入候选或回放模块的进程，从归档重建可见历史、目标、待定状态与分段。按整数微秒和 55 位十进制重算候选，以均匀随机数选择季度下标复算区间。11 个系列的留出主表、服务与新簇、时间滚动、风险分组共 44 行均与表中精度一致，含留出 609 对和新簇 600 对。两种算法共用同批历史资料。
* 按样本编号排序的 `[sample_id, probability 或 null]` 列表，紧凑 UTF-8 JSON、不含换行，SHA-256 为 `c0bf007fe58f0066663cde352cb6053af08eeaaafee98d2ce108ae16cda418f0`。该指纹包含待定窗口预测，便于核对完整性。评分始终只取已判定窗口。平台数学库的末位舍入可能影响摘要。
* 概率指纹不含分段，故与初算相同。另将全部 1,532 个 `[sample_id, stage, ready.isoformat(), status]` 按样本编号排序，用同一编码取 SHA-256，得 `e8fd707b989094bd80841ff41e5a1c448898a6845d1e0cbe6da846042aada6e8`。成熟时刻统一转 UTC，保留 `+00:00`。其中 1,012 窗按两天等待，520 窗按登记库日历。
* [合成测试](../tests/nextgen/test_event_challenger.py)另外枚举 5 个位置各 3 种状态、4 个等待起点和多个窗口终点。用正向逐时风险分母与倒序实现核对 3,402 个可答窗口，另有 972 个超过删失尾部的窗口全部拒答。测试不依赖上述本地归档。

<details>
<summary>在仓库根目录用 PowerShell 复算分段、指纹、留出主表和区间</summary>

此处只读四个固定文件。先用留存投影重算候选，再独立计算每题成熟时刻并核验分段。输出两项指纹、各段数量及逐系列指标。`brier` 依次为恒定风险、现役、候选，`log_loss` 和 `service` 依次为现役、候选。`early`、`boundary`、`full` 依次给出配对数、可判数、同题增益。不能用 `-O` 关闭断言。

```powershell
$env:TMP = $env:TEMP = $env:TMPDIR = (Resolve-Path .pytest_cache).Path
$env:PYTHONDONTWRITEBYTECODE = '1'
@'
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import log
from pathlib import Path
from random import Random
from statistics import fmean
from zoneinfo import ZoneInfo
import json

from predictor.nextgen import engines, event_challenger

if not __debug__:
    raise RuntimeError("Audit requires enabled assertions")
pin = {
 "replay": ("f760a07ca0e2117fb91eaccd4a40be9ec1b363e0715c7a166be17f30a82b4165", "4727cfa7cb438bb89b6cc01877bad2a6ac32382c79ed78b6b4fb85e7898b1f84"),
 "supplemental-replay": ("53c8dd96607809b06aee4eed425266a7c4b72f41e0b32c8ca27d7004889b941a", "890d9e866646568b0303f2d847180957a34c3bc00b734875ef3f4b2bee1b89c6"),
}

def digest(x):
    raw = json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()

dt = datetime.fromisoformat
split, end = datetime(2024, 1, 1, tzinfo=UTC), datetime(2026, 12, 27, tzinfo=UTC)
ny = ZoneInfo("America/New_York")
lags = {"corporate:fda:pma": 45, "corporate:fdic:mergers": 60}
results, groups, seen = [], defaultdict(list), set()
clocks, counts = [], defaultdict(Counter)
for folder, (a, b) in pin.items():
    root = Path("data/nextgen") / folder
    data = json.loads((root / f"archive-{a}.json").read_bytes())
    samples = (root / f"samples-{b}.jsonl").read_bytes()
    assert digest(data) == a and sha256(samples).hexdigest() == b
    for line in samples.splitlines():
        r = json.loads(line)
        rule, key, t = r["rule"], r["series"], dt(r["cutoff_at"])
        if rule["measurement"] != "event":
            continue
        assert r["cohort"] == "replay" and r["production_eligible"] is False
        assert digest(rule) == r["rule_sha256"]
        s, e = dt(rule["window_start"]), dt(rule["window_end"])
        assert t + timedelta(minutes=1) == s < e <= end
        if "features" in r:
            v, x = r["history"], r["features"]
        else:
            lo, hi = r["model_history_slice"]
            v = data["datasets"][key]["feed"]["rows"][lo:hi]
            dates = [dt(z["at"]) for z in v]
            x = dict(domain=r["domain"], metric=rule["metric"], operator="occurs",
                     measurement="event", precision=None, threshold=None, time_unit="days",
                     history=[(u-l).total_seconds()/86400 for l, u in zip(dates, dates[1:])],
                     age_steps=(s-dates[-1]).total_seconds()/86400,
                     horizon_steps=(e-s).total_seconds()/86400)
        assert max(dt(z["at"]) for z in v) <= t and digest(v) == r["history_sha256"]
        assert digest(x) == r["features_sha256"]
        try:
            arm = event_challenger.predict(**x, cutoff_at=t, available_at=[t]*len(x["history"]))
            p = arm["probability"]
        except engines.Abstain:
            p = None
        results.append([r["sample_id"], p])
        if key in lags:
            date = e.astimezone(ny).date() + timedelta(days=lags[key])
            ready = datetime.combine(date, datetime.min.time(), ny).astimezone(UTC)
        else:
            ready = e + timedelta(days=2)
        stage = "holdout" if t >= split else "boundary" if ready >= split else "early"
        status = r["resolution"]["status"]
        assert stage == r["stage"] and status in ("verified", "pending", "excluded")
        assert status != "verified" or ready <= end
        clocks.append([r["sample_id"], stage, ready.isoformat(), status])
        counts[stage]["scheduled"] += 1
        counts[stage][status] += 1
        event = (key, r["event_id"])
        if stage != "holdout":
            seen.add(event)
        if status == "verified":
            old = r["arms"].get("specialist", {}).get("probability")
            base = r["arms"].get("baseline", {}).get("probability")
            assert (old is None) == (base is None)
            counts[stage]["specialist"] += old is not None
            counts[stage]["candidate"] += p is not None
            counts[stage]["paired"] += old is not None and p is not None
            groups[key].append((t, event, stage, r["resolution"]["outcome"], old, p, base))
assert len({r[0] for r in clocks}) == len(clocks) == len(results) == 1532 and len(groups) == 11
clock_digest = digest(sorted(clocks))
assert clock_digest == "e8fd707b989094bd80841ff41e5a1c448898a6845d1e0cbe6da846042aada6e8"
print("predictions", len(results), digest(sorted(results)))
print("label_clocks", len(clocks), clock_digest)
print("stages", json.dumps(counts, sort_keys=True))

def brier(p, y):
    return ((0.5 if p is None else p) - y)**2

def summary(rows):
    d = [brier(a, y) - brier(b, y) for _, _, _, y, a, b, _ in rows
         if a is not None and b is not None]
    return [len(d), len(rows), fmean(d) if d else None]

for key, rows in groups.items():
    hold = sorted(r for r in rows if r[2] == "holdout")
    pairs = [r for r in hold if None not in r[4:]]
    blocks, clusters, first, gains = defaultdict(list), defaultdict(list), {}, []
    for t, event, _, y, old, p, base in pairs:
        d = brier(old, y) - brier(p, y)
        gains.append(d)
        clusters[event].append(d)
        blocks[first.setdefault(event, (t.year, (t.month-1)//3))].append(d)
    totals = [(sum(g), len(g)) for g in blocks.values()]
    rng, draws = Random(0), []
    if len(totals) >= 8:
        for _ in range(5000):
            draw = rng.choices(totals, k=len(totals))
            draws.append(sum(d for d, n in draw) / sum(n for d, n in draw))
        draws.sort()
    losses = [fmean(brier(r[j], r[3]) for r in pairs) for j in (6, 4, 5)]
    logs = [fmean(-log(r[j] if r[3] else 1-r[j]) for r in pairs) for j in (4, 5)]
    service = [fmean(brier(r[j], r[3]) for r in hold) for j in (4, 5)]
    service_gain = fmean(brier(r[4], r[3]) - brier(r[5], r[3]) for r in hold)
    fresh = [d for d, r in zip(gains, pairs) if r[1] not in seen]
    print(key, json.dumps(dict(
        paired=len(pairs), specialist=sum(r[4] is not None for r in hold), verified=len(hold),
        clusters=len(clusters), quarters=len(totals), brier=losses, log_loss=logs,
        gain=fmean(gains), interval=[draws[124], draws[4874]] if draws else None,
        service=service, service_gain=service_gain,
        event_gain=fmean(map(fmean, clusters.values())), fresh=[len(fresh), fmean(fresh)],
        early=summary([r for r in rows if r[2] == "early"]),
        boundary=summary([r for r in rows if r[2] == "boundary"]), full=summary(rows))))
'@ | .venv/Scripts/python.exe -X utf8 -B -W error -
if ($LASTEXITCODE) { throw 'Event audit failed' }
```

</details>

### 简单来说

折扣旧间隔能帮助部分节奏变化快的系列，但也会压低规律性披露的正确高概率。小风险集和极端概率都没有一致改善，保留影子诊断，不改变正式预测。
