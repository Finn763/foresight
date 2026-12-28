# 美国 BLS 月变化首发适配器

`predictor.nextgen.bls_changes` 提供两个独立指标。导入模块不会读配置、建库、联网、登记面板或启动任务。默认阈值来自任务预先指定的机械规则，全部回放沿用同一阈值。两条规则都是严格大于，等于阈值时结果为 0。

| 适配器 | 冻结指标 | 同版输入 | BLS 系列 | 默认条件 |
| --- | --- | --- | --- | --- |
| `bc.CPI` 即 `macro:CPI_MOM` | `CPI_MOM` | `CPIAUCSL` 季调 CPI-U 全项目 | `CUSR0000SA0` | 首发环比 > 0.2% |
| `bc.PAYROLLS` 即 `macro:PAYEMS_CHANGE` | `PAYEMS_CHANGE` | `PAYEMS` 季调非农就业总量，千人 | `CES0000000001` | 首发净增 > 100,000 人 |

只查阅了公开的 [CPI 条款 PDF](https://kalshi-public-docs.s3.amazonaws.com/contract_terms/CPI.pdf) 和 [PAYROLLS 条款 PDF](https://kalshi-public-docs.s3.amazonaws.com/contract_terms/PAYROLLS.pdf) 来核对 KXCPI 和 KXPAYROLLS 的统计口径。条款还涉及到期时取值、修订截止和缺报替代算法。这里固定为首发研究口径，缺报时保持未决。交易所规则等价性、市场匹配和行情均在模块范围外。

## 首版与修订

1. 使用现有 `Feeds.settings.fred_api_key`，通过 `Feeds.request` 查询 [FRED observations](https://fred.stlouisfed.org/docs/api/fred/series_observations.html)。从 2008-01-01 开始，保持原始单位 `lin`。用 `output_type=4` 取得参考月 M 的首次版本日 V 和当月初值，用 [release/dates](https://fred.stlouisfed.org/docs/api/fred/release_dates.html) 核对发布日。CPI 和就业的 release ID 分别为 10 和 50。
2. 先逐月核对首版水平。若 `output_type=2` 在 V 之前已有该月的非空值，或 V 当日的值与 `output_type=4` 初值不一致，抛出 `Conflict` 送复核。即使缺少计算该月变化所需的上月值，也要做这一步。再从同一个 `系列_YYYYMMDD` 列取 M 和 M−1 两行。缺列、点号、缺参考月或发布日无对应记录时，跳过无法计算的变化。禁止插值、跨月补位或将两个月各自的初值相减。重复期、错序列、截断和非法数值会中止本次解析。
3. CPI 按 [BLS 公式](https://www.bls.gov/cpi/factsheets/calculating-percent-changes.htm) 计算 `(current - previous) * 100 / previous`，用 Decimal 和 ROUND_HALF_UP 保留一位小数。0.2 表示 0.2%。非农计算 `(current - previous) * 1000`，保留负号，以人为单位。
4. 每行保存 `period`、`previous_period`、`vintage`、`column`、`initial`、`current`、`previous` 和 `value`。其中 `at` 为观察月美东月初零时转 UTC。持久化的单份结构化证据正文与 `feed.rows` 相同，引用保留去除授权参数的查询地址。回放前重新核对摘要、时间顺序和每行算式。

例如 [2025 年 1 月非农](https://www.bls.gov/news.release/archives/empsit_02072025.htm) 的 `PAYEMS_20250207` 列给出当月 159,069、上月 158,926，差额为 +143,000 人。2024 年 12 月在更早版本的初值 159,536 不能用作该月比较基数。[2025 年 1 月 CPI](https://www.bls.gov/news.release/archives/cpi_02122025.htm) 的同版两值为 319.086 和 317.603，环比 +0.5%。

### 两个月同日首发时如何处理缺月

在[离线审计反例](truth-audit-v2.md#宏观初值和缺月)中，11 月和 12 月同日首发，10 月缺失。11 月的增量无法计算，但 11 月的水平仍是 12 月的基数。下表使用合成的非农数据，水平单位为千人，假设其余核验均通过。

| 11 月初值 | 12 月首版列中的 11 月、12 月水平 | 12 月处理 |
| --- | --- | --- |
| 同次发布，158,900 | 159,100、159,100 | 同版相差 200,000 人，送复核，不给标签 |
| 同次发布，159,100 | 159,100、159,100 | 净增 0 人，严格大于 100,000 的结果为 0 |
| 更早版本，158,900 | 159,100、159,100 | 允许修订，使用同列基数，净增 0 人 |
| 同次发布，159,100 | 缺失、159,100 | 12 月缺基数，不能用初值接口代填 |

非农和 CPI 都按观察月与版本日核对同一个水平。若已有收据把它作为当月值保存，本次认证同版的上月值时要与之比对。读回归档时，相邻两行若共用同一版本列，也必须对共享的水平给出一致数值。即使两行的变化各自都能复算，矛盾仍会阻止核验。归档只保留可计算的月变化，无法从旧归档还原当时被跳过的首版记录。

## 在线接入

两项指标已通过 `series.specialist` 接入采集、建题、研究、独立核验和自主选题候选集。每天的总新增限额和 Agent 对预测价值的判断继续生效。它们不属于原有年度独立面板。以下接口中的 `bc` 代表 `from predictor.nextgen import bls_changes as bc`。

当独立臂严格冻结且交易所的参考月、方向、阈值、收盘时刻及规则全部匹配时，`market` 才会读 KXCPI 或 KXPAYROLLS。融合对照明确标记 `normal_release_only`。交易所另有缺报处理，不能以其结算替代本系统所需的同版官方初值。未匹配时保留缺失原因。

| 调用点 | 分派要求 |
| --- | --- |
| `sources.Feeds.fetch` | `bc.supports(name)` 为真时调用 `bc.fetch(self, name, end=end)`。正常建题和结算使用 `end=None`。保留原水平值适配器。 |
| `calendars.SOURCES` | 加入 `bc.CALENDAR_SOURCES` 的两个键值。CPI_MOM 复用 CPI，PAYEMS_CHANGE 复用 EMPLOYMENT。可以在日历模块内直接写这两项，避免循环导入。保持 `macro:` 加指标名的命名，使日历变动检查也能命中。 |
| `contracts.live_proposal / propose` | 在通用宏观构题前调用 `bc.propose(feed, now=now, _calendar=_calendar, ...)`。透传 `operator, threshold, days, steps, measurement, until`，保留外层人工日历提前停报和 `Proposal.enroll` 的事务内复查。无已核验日历时拒绝建题。 |
| `contracts.features` | 在通用月度特征分支前调用 `bc.features(rule, feed, cutoff=cutoff)`。结果可直接传入 `engines.predict`，样本数为 `history` 与所有 `prior_segments` 长度之和。 |
| `research.counterexamples` | 调用 `bc.examples(feed, rule, x)`，直接比较历史月变化与题目阈值。保留现有 `Study.read` 的全文比对。自然语言映射时明确季调、环比或月增减、单位、参考月和比较符。 |
| `settlement._reported` | 通过现有 `_proof` 严格读回证据后，调用 `bc.reported(rule, feed, saved_doc)`，返回 `(Decimal值, 观察月起点, 冻结发布时点, None)`。保持原有 `calendar_change(..., historical=True)` 否决机制。 |
| `settlement._crosscheck` | **在访问 `SERIES[feed.metric]` 前** 对这两个适配器返回 `None`。BLS 双水平值复核已在取数和 `reported` 内完成。通用分支只比较一个绝对水平值，会引发键错误或量纲错误。 |
| 独立回放 | `bc.replay(feed, start=..., end=...)` 逐项生成字典，可直接消费。全程无 I/O，`production_eligible=False`，不进入已登记面板。 |

独立研究可传入已有隔离账本 `db` 和绑定同一账本的 `feeds`。这里不调用登记函数。

```python
from predictor.nextgen import bls_changes as bc

feed = bc.fetch(feeds, bc.CPI)
samples = list(bc.replay(feed))
# 仅在该账本已有可用于下一参考月的核验日历时继续
proposal = bc.propose(feed, now=db.clock(), db=db)
x = bc.features(proposal.rule, feed, cutoff=db.clock())
cases = bc.examples(feed, proposal.rule, x)
```

独立模式的 `db=` 通过原始系列调用 `calendars.for_enrollment`。主线程传入的 `_calendar` 应来自同一个接口，形如 `(YYYY-MM-01, scheduled_utc, calendar_url)`。常规截止为美东 08:29，现有明确 403 且已导入核对版日历的路径在发布日美东零时截止。模块不会自动导入日历。自定义数值题支持 `gt/ge/lt/le/eq`，阈值须符合 1 位小数或整数精度，只支持下一参考月的 `first_release`。

## 何时保持未决

- 先核对冻结日历、目标月、美东 08:30 和抓取时刻。版本日必须与冻结发布日期相同。FRED 版本仅有日期，发布时分来自冻结日历。若本账本已留存同月的不同版本日或水平值，即使差额没变也送复核。首次抓取之前的同日更正仍可能无法辨认。
- 非历史查询还要核对 [BLS 数据 API](https://www.bls.gov/developers/api_signature_v2.htm) 的唯一最新月及上月。非农两行均须有初步值标记 P，CPI 两行不得含异常脚注。四次响应的服务器和抓取时间都必须达到该期计划时点。两份 ALFRED 结果的最新参考月须一致，当期首版仍有效，后续列没有改变这两个水平，且 BLS 两值分别匹配，才写入末行 `bls` 复核事实。
- 尚未到期、BLS 已滚动、无当期复核、初值缺失或修订不明确时，拒绝输出数值。缺证触发 `DataError`，身份、证据或改期冲突触发 `Conflict` 送复核。取数失败时沿用原重试流程。两类情况都不得记成否定标签。
- 指定 `fetch(..., end=t)` 会限制查询至版本日次日 UTC 12:00 已到达的记录，不请求当前 BLS 快照。历史研究也应将同一个 `end=t` 传给 `replay`。历史查询不能单独支持当期建题或结算。

## 复算与实测

回放从 2017 年开始。每一步在上期版本日次日 UTC 12:00 冻结历史，只根据已知前缀生成下月题，逻辑窗口结束于目标月结束。目标版本也须过次日 UTC 12:00 才可用。缺月、合并发布或上期太晚时切断相邻训练样本，保留更早的连续分段。回放的 `verified` 仅表示本次归档能按规则重算，真实历史抓取日志和逐月日历未重建。

2026-12-27 用既有 FRED 授权、BLS 公开 API 和独立临时 SQLite 验证。两组可复算历史都从 2008-02 到 2026-11。两次完整查询的结构化事实摘要分别一致。

| 指标 | 可复算月份 | 最近同版水平值，按本月、上月排列 | 最近首发 | 2017 年起回放 |
| --- | ---: | --- | --- | --- |
| CPI | 224 | 337.196、337.476 | [2026-12-10，−0.1%](https://www.bls.gov/news.release/archives/cpi_12102026.htm) | 116 可判定，1 未决 |
| 非农 | 226 | 159,209、159,215 千人 | [2026-12-04，−6,000 人](https://www.bls.gov/news.release/archives/empsit_12042026.htm) | 117 可判定，2 排除 |

[2025 年 10 月 CPI 缺报](https://www.bls.gov/news.release/archives/cpi_12182025.htm) 使 10 月与 11 月的单月环比均无法复算。10 月题保持未决，11 月和 12 月缺少相邻输入，未生成回放题。非农 [2025 年 10 月和 11 月数据同日发布](https://www.bls.gov/news.release/archives/empsit_12162025.htm)，其各自上一期可得时刻均已晚于目标月结束，两个回放窗口都排除。

另外将查询分别截到 2025-02-13 和 2025-02-08 的 UTC 12:00，与完整归档比较。每个指标的 204 行重叠事实和 97 个回放样本的规则、历史摘要、特征摘要、两套统计预测及标签均一致。本机直连 BLS 日历和历史网页返回 HTTP 403，新闻稿通过公开网页另行抽查。实时日历与 403 分支仅用模拟响应验证。没有登记正式问题或发起模型调用。

### 真实签发与独立算术复核

2026-12-28 UTC，Agent 自主选择了这两道 12 月首发题。两题均未揭晓。以下样本数只用于解释概率的计算，不能当作已核验的预测战绩。

| 冻结批次 | 正式概率 | 简单基线 | 研究臂 | 零样本 | 当期状态 |
|---|---:|---:|---:|---:|---|
| CPI 环比 `batch_f279738be45707fb42b6b731` | 23.13% | 12.33% | 34.50% | 45% | 00:23:18 签发 |
| 非农月增量 `batch_e293d363ce5878c31ffd10c5` | 71.40% | 17.63% | 40.00% | 45% | 00:37:20 签发 |

* CPI 的 224 个原始月变化中 95 个严格高于 0.2%。历史分为 212 和 12 个月。基线从上月 −0.1% 起步，叠加 222 段相邻变化，命中 27 次。直接回归估计约 0.04973%，叠加 213 个滚动误差，按一位小数判定后命中 49 次。
* 非农的 226 个原始月变化中 166 个严格高于 10 万人。历史分为 212、1 和 13 个月。基线从 −6,000 人重放 223 段相邻变化，命中 39 次。专业模型回归的斜率约为 −0.00618，估计值约为 102,660 人。加上 214 个滚动误差后，153 个样本严格超过门槛。真实差距来自两种方法对当前负增长是否持续的不同处理。

两种模型都按 `(命中次数 + 0.5) / (有效样本数 + 1)` 计算。按冻结的同版水平重新提取变化，用整数和分数运算独立拟合，核对数值、分段和计数，结果见本机 `data/nextgen/verify/macro-recompute-0039.json`。两项合约均未通过当轮市场配对，没有回填后续报价。

## 离线回归

[原适配器测试](../tests/nextgen/test_bls_changes.py)和[同次首发回归](../tests/nextgen/test_bls_initial_final.py)使用合成响应、`httpx.MockTransport` 和临时 SQLite，覆盖修订、缺报、两项 BLS 水平、早期非空列、历史收据、归档复算和冲突转复核。下面的 PowerShell 命令同时运行审计反例和原有路由测试。每次使用全新的临时目录，保留已有缓存。

```powershell
$root = (Resolve-Path -LiteralPath .pytest_cache).Path
$env:TEMP = $env:TMP = $env:TMPDIR = $root
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$env:PYTEST_ADDOPTS = ''
$env:PYTHONPATH = (Resolve-Path -LiteralPath src).Path
$base = Join-Path $root ("bls-initial-" + [guid]::NewGuid().ToString("N"))
if (Test-Path -LiteralPath $base) { throw "existing basetemp" }
& .venv/Scripts/python.exe -X utf8 -B -W error -m pytest -W error -p no:cacheprovider `
    -o addopts= --noconftest --basetemp "$base" -q --tb=short `
    tests/nextgen/test_bls_initial_final.py tests/nextgen/test_bls_changes.py `
    tests/nextgen/test_truth_crosscheck_final.py::test_joint_initial_conflict_survives_a_missing_earlier_month `
    tests/nextgen/test_monthly_quotes.py tests/nextgen/test_series_routes.py `
    tests/nextgen/test_calendar_crosscheck.py tests/nextgen/test_calendars.py `
    tests/nextgen/test_rules.py::test_bls_historical_vintage_crosses_threshold_without_changing_first_release
```
