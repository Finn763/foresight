# 研究假设的独立核验

核验对象是研究登记时写下的一条可检验条件。例如，非农就业人数初值上升，只能说明这条条件成立。它不能证明就业变化导致了预测目标，也不能据此改变预测、真值、正式分数或实验归因。

## 先审查条件

审查范围为 `research.drivers`、`_judge`、`investigate` 与 `Study.save` 的登记逻辑，没有查询生产库。当前每个情景有一对互补假设，共用 `driver`。只有标题、反证和 `scenario.alternative` 与已知模板完全一致时，才能确定正反方向。核验器按题目的适配器区分同名条件。模型选择的 `prior_check` 继续留在 `hypothesis_checks`，不进入独立核验。

| 已登记条件 | 能否确定 | 本版核验依据 |
| --- | --- | --- |
| 宏观 `labor`、`jobs`、`prices` | 能确定序列、初值和方向。需用首发日期确定“下一期” | 依次为 PAYEMS 季调非农总人数（千人）严格上升、UNRATE 季调 U-3（%）严格下降、CPIAUCSL 季调 CPI-U 指数严格上升。比较相邻月初值，不用当月报道的变动量。排除与题目同一指标 |
| 行情 `volatility` | 冻结的 K 线窗口和粒度足够 | Coinbase 首根完整 K 线的高低差严格大于之前连续 20 根高低差的中位数。中位数为排序后第 10 与 11 个值的均值。收盘题的观察期只有题目指定的末根 |
| 行情 `peer` | 文字未指定交易对。仅当原研究确实读过唯一同粒度对照时可恢复 | 对照交易对在题目窗口末端的收盘价严格高于该研究时已完整收盘的价格。没有唯一基线时不套用今天的默认交易对 |
| 原油进口题 `inventory` | “同期”由 WCRIMUS2 题目的调查周确定 | WPSR 美国商业原油库存 WCESTUS1（不含战略储备，千桶）。目标周仍为当期，JSON 与 CSV 一致，前周值还须与研究截止前留存的前周双表相符 |
| BIS 题 `inventory` | “下一份”按 WNGSR 实际报告周和美东发布日历夹定 | 使用 WNGSR 的全国汇总行 Total，即美国本土 48 州地下工作气量（Bcf）。核对相邻两周的日期、数值、修订及重分类标志，并与 CSV 交叉核对。不使用滚动历史表倒推 |
| GitHub 与 PyPI 的 `preview` | 可证明明确发生，目录缺项不足以证明未发生 | GitHub 限登记仓库首个 100 条分页，校验 release ID、标签和归档地址，要求公开、非草稿、明确标记预览且更新时间等于发布时间。PyPI 只接受规范的 a、b、rc 制品，校验项目、上传时间、文件类型、地址、非撤回状态及 SHA-256 |
| EDGAR `filing` | 不同基础表单是“其他类别”的充分条件 | 以同一 CIK 的公开接收时间和唯一申报编号为据。仅认 8-K、10-Q、10-K、6-K、20-F、40-F 中与目标表单不同的类别。不同 8-K Item 和修订表不算 |
| `flow`、`trade`、`imports`、`production` | 本版保留不确定 | “东北部”与 EIA East 分区没有一一映射。“下一周”未指定周界及刊登日或预公开日。已有 WCRIMUS2 含战略储备，不能代替商业原油进口。产量还需绑定独立生产序列和报告版本 |
| `dependency`、`patch`、`calendar` | 本版保留不确定 | 缺少可证明的依赖关系、代码变更文件范围或可追溯的官网首次公告时刻 |
| TOP500 `leader`、`entry` | 新协议要求冻结第 1 和第 500 名的独立快照 | 逐榜比较同一名次的 HPL Rmax。前后两次排名可对应不同系统。只有总和的旧题不补判 |
| FDIC `small` | 新协议限定为 223 类交易中的 `ACQ_BRANCHES` 为 1 至 9 | 在美东完整自然日窗口内按生效日统计。旧文字未确定网点口径，保留不确定 |
| `revenue_growth`、`first_settlement` | 由 `financial_drivers` 绑定并核实 | 只允许该模块声明的适配器和条件组合，不与其他公司披露或现货 K 线共用规则 |
| FDA `supplement`、`review`，FDIC `filing` | 本版无独立取证规则 | 仍需补充审批、会议登记或并购申请目录 |

## 时间与证据

- 只处理严格盲测、正式冻结并且未隔离的研究。重放题、非盲研究、未来冻结或与合同哈希不符的记录不产生肯定或否定结论。核验器不读取报价、其他模型结论、预测臂、模型复查、结算或计分。只提取已登记条件、实际研究动作、所用官方证据的标识与结构化读数。
- 宏观仅使用 ALFRED `output_type=4`、原单位的初值。按美东时间取研究开始前最后一次及冻结后第一次首发，参考月必须相邻。允许与比较无关的历史月份同日联合发布。若所选上期或下期的首发日含多个参考月，或研究和首发同日且先后不明，保留不确定。可用时刻不得早于首发日美东 08:30。同一份就业报告还要匹配冻结的参考月及日程。后续多个月已发布也不能改取最新两期。
- 行情按 `window_start + 一根时长` 或 `window_end` 指定收盘边界，再等两分钟。实际取回的观测必须与原研究留存的重叠行情一致。缺根、未收盘、错交易所或错粒度不能产生结论。数值按十进制比较，严格不等式遇相等即不成立。
- 发布类的前半段为 UTC 半开区间 `[window_start, midpoint)`。检查整个前半段。只要存在冻结时或此前已经公开的窗内命中，原条件就已成立，后续再发布也不能把它变成可检验的未来假设。再查原研究读过的同一官方目录，排除先前已出现的发布编号或标签、制品摘要、申报编号。没有命中、条件已知、版本已被修改或身份不明都保留 `uncertain`。正例的互补假设才会得到 `refuted`。无命中时每六小时复查，直到中点后两天仍无证据便停止重试，结论仍为不确定。
- 复取的宏观初值及首次收录日与同一系列已存的官方版本有冲突时，即使方向未变也不判。原油在标准适配器投影前另查前周修订标记。
- 同一个 PyPI 网址可以留存正式版文件清单和 `document:previews` 的预发行时间表。前者核对文件摘要，后者用于识别冻结时已发生的窗内命中。窗口开始前的预发行不妨碍核验新制品。
- 每份证据都要通过结构化官方事实检查和留存对象摘要校验。HTTP 日期轻微领先时，真实时钟最多等两秒，直到本地时间已到再确认。未来观测不会因为等待而变成可用的历史值。每个结论写入当前时刻，没有回填过去的核验时间。
- 同一研究的互补条件共享一份证据。只交换 `supported` 和 `refuted`，两边缺证时都为 `uncertain`。核验时间、来源、版本、摘要、抓取和复查时间以及公式输入可以从记录重建。已有结论不会因重跑而覆盖。

## 调用方式

```python
from predictor.nextgen.hypothesis_review import review, verified_status

stats = review(db, feeds=feeds, limit=24, lease=lease)
with db.tx() as t:
    check = verified_status(t, hypothesis_id, db.now())
```

`review(db, *, feeds=None, limit=40, lease=None) -> dict` 按假设条数限制单轮工作，0 表示不处理。返回 `checked`、`supported`、`refuted`、`uncertain` 和 `written`。调用方可传入既有的 `Feeds` 和事务内租约检查函数。默认不读配置文件，宏观适配器需要调用方配置免费的 FRED API 密钥或通过进程环境提供 `FRED_API_KEY`。没有密钥不退回到修订序列。取证在写事务外执行，租约失效会阻止发布，已取得的官方快照可独立留存。

`verified_status(t, hid, as_of) -> dict | None` 在当前只读事务中使用带时区的时间或 ISO 字符串。尚未核验、当时还不可见、直接被隔离或依赖了当时已被隔离的研究均返回 `None`。有记录时返回最新可见核验，读模型可将模型意见另外展示。历史回看不会读到查询时刻之后的结论或撤销。

核验只在 `artifacts` 追加 `kind=hypothesis_verification`，取证沿用既有 `evidence`、`checks` 和 `citations`。无新迁移。记录中的主要字段如下表。

| 字段 | 用途 |
| --- | --- |
| `hypothesis_id`、`question_id`、`research_id`、`freeze_id`、`rule_hash`、`version` | 锁定原研究、冻结合同和核验器版本 |
| `driver`、`inverse`、`status`、`reason` | 条件标识、是否为反面、针对该条假设的结论与依据 |
| `observations`、`evidence_ids`、`evidence` | 精确观测值、时间、指标、单位、引用及复查凭据 |
| `attribution.scope`、`attribution.condition_met` | 固定范围 `driver_only`。原始正向条件是否成立，未知为 `null`。不把相关性解释为因果或得分贡献 |
| `retry_at` | 等待中的最早复查时间。已知发布或收盘时间直接等到该时点，临时来源错误通常待六小时。无可执行口径和已终结的记录为 `null` |
| `artifact_id`、`created_at` | 由读接口补充的记录标识和实际入账时刻 |

## 新登记的条件协议

`predictor.nextgen.driver_contracts.build_spec(study, driver, *, inverse=False)` 是本地纯函数。它使用冻结规则、题目标识、读取的结构化字段、已执行动作和截止时间，不访问数据库、网络或当前时钟，也不修改 `Study`。在研究完成取证且设定 `study.cutoff` 后、调用 `study.save` 和计算冻结摘要前，登记端对正反两条情景分别调用它。

```python
from predictor.nextgen.driver_contracts import build_spec

positive, negative = study.hypotheses
for item, inverse in ((positive, False), (negative, True)):
    scenario = item["scenario"]
    scenario["driver_spec"] = build_spec(study, scenario["driver"], inverse=inverse)
```

示例按 `investigate` 创建两个情景时的顺序执行。若直接在构造情景时赋值，正向使用 `build_spec(study, driver)`，反面使用 `build_spec(study, driver, inverse=True)`。不要在已经保存的行上执行这段代码。两份协议共享条件和数据，只有 `inverse` 和各自的 `spec_sha256` 不同。`Study.record()["hypotheses"]` 与 `hypotheses.scenario` 必须保留完全相同的协议，包括缺项。

例如，冻结题目是 2026 年 12 月美国失业率，研究采用同一就业报告的非农初值作为条件。以下是正向协议的部分字段。

```json
{
  "spec_version": "driver-v1",
  "driver_id": "labor",
  "inverse": false,
  "target_adapter": "macro:UNRATE",
  "adapter": "macro:PAYEMS",
  "metric": "PAYEMS",
  "unit": "千人",
  "operator": "gt",
  "comparison": "previous_initial",
  "reference_period": "2026-11-01",
  "target_period": "2026-12-01",
  "scheduled_at": "2027-01-08T13:30:00.000000Z",
  "earliest_verification_at": "2027-01-08T13:30:00.000000Z",
  "complete": true,
  "missing": []
}
```

### 协议如何约束核验

| 条件 | 冻结的依据 | 最早核验时间 |
| --- | --- | --- |
| 同一期就业报告中的 PAYEMS 和 UNRATE | 题目中的报告时刻和参考月、主资料的前一参考月。比较同一序列的两期初值 | 冻结的报告时刻 |
| CPI 等跨报告比较 | 已读取的该序列上期初值、参考月、首发日、数值及对应 BLS 日历。不得借用目标题的日程 | 独立日历对目标月登记的时刻 |
| 对照行情 | 计划明确选择并成功读取的唯一同粒度对照、基准收盘时刻、数值、证据 ID | 同期末收盘后两分钟 |
| 首根波幅 | 交易所、标的、粒度、首根开收盘时刻、回看 20 根的区间及中位数。高低差使用原始精度 | 首根完整收盘后两分钟 |
| 两类库存 | 研究时已读取的上期 WPSR 双表或 WNGSR 三份资料、调查周和数值、目标周、发布日历与滚动时刻 | 目标周发布后至下期发布前 |
| GitHub、PyPI、EDGAR | 项目或公司、官方目录、时间字段、身份键、准入类型、前半段半开窗口和缺席处理 | 窗口中点。仍要排除冻结时已经成立的条件 |
| TOP500 两个名次 | 原榜目录与总和、专用名次快照摘要、上榜期号、目标期号和原始精度 | 题目已冻结的窗口终点，要求目标榜仍为当期 |
| FDIC 小型合并条件 | 精确查询、交易类型、字段、取值范围、美东日期边界、索引成熟日 | 窗口结束后，且官方索引已覆盖窗口末端。未命中时另等索引成熟 |

主资料的证据 ID 来自同一研究中由 `specialist` 和 `agent` 都已读取的快照。补充指标需要 `plan` 中的实际选择及相符的 `agent` 读数，失败动作不能用作证据。跨报告日历的输入约定是 `study.readings[(evidence_id, "calendar")] = {"source": url, "entries": entries}`。其中 `entries` 是截止前已取得的官方 `calendar-v2` 完整时间表，键为参考月首日，值为 UTC 发布时间。核验时检查原件摘要和来源。未随研究保存该日历的跨报告条件会进入 `missing`，不会查询今天的日历补齐旧登记。

资料不足时仍保存协议。`complete=false`、`missing` 列出具体字段，`earliest_verification_at=null`。例如缺失同行情对照时包含 `peer`，没有前周库存快照时包含 `weekly_baseline`。尚无规则的驱动因素同样列出缺项。核验器不发起补猜请求，也不把这些记录按旧模板处理。

### 摘要、历史查询与兼容

1. 将除 `spec_sha256` 自身外的协议按 `common.dumps` 规范化，计算 UTF-8 字节的 SHA-256。题目 ID、`rule_hash`、原始适配器、条件方向、截止时间和证据 ID 都包含在摘要中。
2. 登记端原有的 `record_sha256` 覆盖含协议的 `Study.record()`，`reads_sha256` 覆盖按证据 ID 和消费者排序的原始读数。核验器在查询中对不透明字节校验摘要，检查冻结清单、题目、研究、时间、证据目录及情景的对应关系。只有重建的同版本协议与登记内容完全一致才可取证。
3. 核验前再次核对留存原件、基准值及日历。到点后取回的官方观测必须落在协议指定的序列、参考期和时间边界内。未到点时 `retry_at` 等于协议的最早核验时间。核验记录的 `contract` 字段包含协议版本、协议摘要、研究记录摘要、最早核验时刻和缺项。
4. `verified_status` 对新协议的肯定或否定结论重新检查绑定及时间边界。任一副本存在 `driver_spec` 时都要求完整校验。空对象、摘要错误、单边删除、与研究记录不一致均不能退回旧规则。只有两处都没有协议的旧登记继续按上文的历史口径核验。不会改写旧研究、旧假设或旧冻结。

## TOP500 和 FDIC 的新增条件

以下三个条件采用 `driver-v2`。既有条件继续使用原版本。旧研究未冻结名次或 FDIC 交易字段时，不允许从现在的官网反推当时的判断。两个核验器都只追加独立证据和核验记录，不调用签发、结算、评分或面板登记逻辑。

### 主线程接入

在 `research.investigate` 已经调用 `study.read(db, feed, "agent", primary)`，并且尚未设置 `study.cutoff` 时补取 TOP500 名次。调用一次即可同时覆盖 `leader` 和 `entry`。原来的 `build_spec` 正反两次调用保持不变。

```python
from . import compute, hypothesis_review

if feed.adapter == compute.TOP500:
    extra = hypothesis_review.capture_driver_inputs(study, feed, feeds)
    study.plan.append({"action": "verify_rank_baselines", **extra})
    if extra["status"] == "ready":
        docs["B"] = {k: extra[k] for k in ("name", "rows")}
        mapping["B"] = extra["evidence_ids"][0]
```

函数成功时自行登记 `study.readings[(evidence_id, "driver")]`，返回 `status`、`evidence_ids`、`name`、`rows` 和 `digest`。在模型可见资料中引用该行时要沿用返回的证据 ID。不要添加第二份 `specialist` 读数。遇到数据源缺失或两次读取矛盾时返回 `status="unavailable"` 和 `missing`，新协议会记录缺项。其他适配器直接返回 `skipped`。补取不改变原始总和、原始判据或签发决定。

FDIC 无需补取研究资料。仅为未来登记的 `small` 使用 `driver_contracts.FDIC_SMALL_TITLE`，即“同窗 FDIC 至少一笔无援助银行合并生效，登记字段 ACQ_BRANCHES 为 1 至 9”。原来的“涉及不足十家网点”没有限定是收购方网点、被收购网点还是合并后的网点。FDIC BankFind 的变量释义将 `ACQ_BRANCHES` 描述为收购机构的网点数，核验器只声明字段值，不把它解释为交易转移的网点总数。原有正式题的 ≥10 筛选、标题、取证及评分不变。

### TOP500 名次的证据边界

- 沿用 `compute` 已验证的官方榜单目录及 Performance Development 表格语法。补取同一官方图表时用单独的 `?view=rmax-ranks` 请求地址，以免覆盖 `compute.CHART` 下留存的 Sum 投影。该参数仅隔离归档，仍读取并完整校验整张图表。
- 同时核对榜期、目录公布日期、跨时区缓冲、三列关系、数值与提示标签。按原始 GFlop/s 数字列精确换算为 11 位小数的 EFlop/s，保留完整历史的摘要。排名比较不使用四舍五入的图表提示，也不从 Sum 反解。
- 到期复查独立的官方目录和图表，要求恰好新增一个目标榜期，所有历史行与冻结时一致。两个名次分别作严格大于比较，持平即不成立。缺页、已滚动、任一历史名次被更改、错位或口径不清均不判。当前页尚未更新时保留不确定并允许重试。

### FDIC 合并目录的证据边界

- 只接纳窗口开始前已冻结的明确条件。按 `America/New_York` 计算 `[window_start, window_end)`，查询范围为起始日到末端前一日。使用 `banks/history` 查询所有 `CHANGECODE=223` 的生效交易，在本地检查 `REPORT_TYPE`、无援助合并描述、机构证书号、唯一 `TRANSNUM`、`EFFDATE`、`PROCDATE`、索引及网点数。
- 正例需要完整、未截断且已覆盖末端的正式目录。索引更新时间不得在未来或过期。无命中还必须满足官方索引的美东日期至少为窗口结束日期加 60 个自然日。0、空值、重复交易、字段不明、索引回退或已见交易被移除或改写，均不证明反面成立。
- `ACQ_BRANCHES` 为 10 及以上的交易仍保留在同窗核查中，以便发现类别被事后改写。此前已经登记的大型交易不能复用原编号充当新的小型交易。

### 财务核验扩展接口

`driver_contracts` 和 `hypothesis_review` 显式导入 `financial_drivers`。先调用 `supports(adapter, driver)`，按 `TITLES[driver]` 严格匹配登记文字。`bind(spec, study, cutoff)` 原地补全协议，`anchors(db, row, spec)` 返回原始资料的证据 ID 列表。完成摘要核验后，`verify(db, feeds, row, rule)` 从 `row["spec"]` 取得解码后的协议字典，返回 `(met, reason, facts, evidence_ids)`。`facts` 包含 `metric`、`unit`、`operator`、`previous` 和 `current`。两条观测各自带 `period` 和 `value`。期间与方向会再次对照已冻结的 `reference_period`、`target_period`、`frequency` 和 `operator`。缺少协议时不调用财务取证，不退回现货或普通披露路径。

## 后续接入的交付与区域库存

* [铁路交付](rail-v2.md)把目标周前一周的交付率与该轮已读的最近一周比较。数字来自两种格式，来源是同一份 STB 周报。条件与目标分别核验。
* [天然气四区](energy-conditions-v2.md)逐区核对中西部、山区、太平洋和南中部的工作气量变化。只有新条件 `gas_regions_v1` 具有具体地区、版本和日期的约束。没有完整收据的旧 `flow` 仍保留为无法确认的假设。
