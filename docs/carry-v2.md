# 旧协议复核与持续跟踪

`predictor.nextgen.carry` 在私有账本中维护独立队列。旧标签、旧概率和旧分数不写入账本。即使市场已经付款，平台的终局也只供合约对照。模块没有注册新题、写真实结果、触发研究或计分的路径。

## 调用方式

`db` 是已初始化的 `Ledger`。首次恢复后用 `foresight-lab watchlist` 或下方 Python 入口导入，再按需调用追踪轮。`operations.dispatch` 的 `carry` 分支调用 `follow(db)`。模块自己不创建计划任务。

```python
from predictor.nextgen.carry import follow, import_watchlist, list_reviews

report = import_watchlist(db)  # 默认 db.home / "legacy"
with db.tx() as t:
    queue = list_reviews(t, limit=100)
result = follow(db, limit=12)
```

- `import_watchlist(db, root=None)` 也接受直接包含 `summary.json` 的目录，包括固定批次 `legacy/runs/<run_id>`。默认目录不存在时返回 `available=False`。显式路径错误或批次损坏会抛错。`imported` 是新增数，`total` 和 `follow_up` 来自本批导出。`tracking` 和 `pm_pending` 统计首次登记时的轮询范围。当前状态用 `list_reviews` 查询。
- 只读 `summary.json`、`questions.jsonl`、`follow_up.jsonl`、`pm_comparison.jsonl`。校验摘要、协议、隔离标志、审计时间、三份逐行文件的 SHA-256、数量和题号集合，以及各题关联字段。拒绝混用不同源库。导入在单个写事务内执行，同题保留首次登记及历史检查，重读更新过的清单不会覆盖旧记录。若导出恰好正在切换批次，哈希不符会中止导入，可指定已发布的固定目录再试。摘要能发现误改，不能替代可信来源认证。
- `watchlist` 用 `origin='legacy'`、`original_id` 数字文本、`id='legacy-<数字>'` 和 `eligibility='legacy_only'`。`metadata` 留存批次、可见性、原来源、风险标志、等级、原判定类别、`resolution_spec_sha256`、开闭时间、市场对照摘要、初始状态和逐题理由。旧清单只提供规则哈希及相关字段，未导出完整判据。完整原文仍由原归档保存，模块不解密、读取或猜测缺失部分。
- `list_reviews(t, limit=100)` 每题返回 `question_id,title,reason,created_at,deadline,status,origin`。`created_at` 是旧题创建时间。`deadline` 取旧截止和导出市场结束时间中较早者，仅用于安排复核。`origin` 是 `polymarket`、`autopick` 或 `other`。内部 API 可见私有题面，不应接到公开接口、外部模型或搜索请求。列表排除 `archived`，主概览另过滤 `watching`。
- `follow(db, limit=12)` 返回 `checked,failed,pm_checked,leads,settled,feed_errors,offline,eligible_v2,reason` 等汇总。`checked` 含失败尝试，`settled` 含须人工核对的市场终局。整批失败返回 `ok=False`，部分失败可从 `failed` 和 `feed_errors` 识别。离线、无任务或检查上限为零时返回 `skipped=True`。`search_enabled=False` 仅关闭非市场检索。

## 状态及重试

初始状态写入 `watchlist.metadata`，实际尝试逐条追加 `watch_checks`。状态按最新 `checked_at,id` 折叠。联网期间不持有数据库写锁。保存检查时重新比较上一条检查 ID，同一轮只有一个写入者能追加。中断后可直接重跑。并发请求可能重复读取公共接口，证据先落库时也可能留下未关联检查的快照。

| 状态 | 含义 |
| --- | --- |
| `watching` | 未到期，按时复查 |
| `review` | 逾期、定义异常、规则漂移或旧揭晓缺少独立证明。有效未决题仍会轮询 |
| `conflict` | 旧答案与市场相反、市场未决时已有旧答案、跨题冲突或计分记录异常。未决市场继续核对 |
| `lead` | 收到匹配标题，须核对原始公告、观察期与判据。后续未见新增线索时转入 `review`，已有线索保留在检查历史中 |
| `changed` | 市场状态或定义变化，或终局证据有疑点，保留复查 |
| `retry` | 来源不可用或格式校验失败，保留重试 |
| `settled_review` | 市场终局一致，旧题仍须核对，停止市场轮询 |
| `archived` | 已核对市场且无已知冲突或关键定义漂移，停止轮询，仅作历史对照 |

首次检查立即具备资格，刚到期、过期市场、状态变化与新闻线索优先。其余按距离截止、已等待时长和题号排序，避免历史积压长期得不到处理。上次检查后跨过截止时立即具备复查资格。失败最早 1 小时后重试，市场变化后 2 小时，距截止前后 48 小时内市场 4 小时、其他题 12 小时，常规 24 或 72 小时。实际执行受主调度调用频率与每批上限约束。六小时一轮、每轮 12 题每天最多检查 48 题，全量初检需分批或显式提高 `limit`。

## 证据与隐私

市场只通过官方 [Gamma 市场详情](https://docs.polymarket.com/api-reference/markets/get-market-by-id)、[Data API 合约结算](https://docs.polymarket.com/api-reference/markets/get-resolution-state) 和必要时的 CLOB 合约详情查询。仅外发格式校验过的公开市场 ID 和条件 ID。禁止跳转，响应上限 2 MiB。复用 `legacy._compare`，核对关闭状态、停止接单、时间、交易或区块、命名方向和精确支付。负风险核对请求 ID，缺少 Gamma 问题 ID 的终局另核对 CLOB 获胜代币。旧截止、接近 0 或 1 的价格、单个端点都不能证明终局。并列支付、争议、缺失或重复记录不归档。

成功读取的合约快照保留所需原始字段、各响应摘要、实际接收时间和引用，使用 `trust=market`、`isolation=quote`，不保存开放市场的报价。规则文本仅存指纹，首次轮询后可检测变化。首次轮询前的判据变化只能依赖历史清单中的风险标志。请求失败只保留安全的异常类别，不能回放失败响应正文。

非市场题通过 `news.search` 获取固定的 BBC 商业与科技、美联储货币政策和 SEC 新闻订阅。每源最多 25 条、近 14 天。无论旧题是否公开都不拼接标题、关键词、用户内容或原有 URL。标题及引文按 `retention=metadata` 留存，文章正文不落库。匹配复用事件分词，并在本地对照中英名称、多个关键词和动作。订阅覆盖不全，题面匹配可能误报或漏报，无匹配不等于未发生。只要有一题到轮询时间，就可用同一批标题优先检查其他题的新线索。

`EvidenceStore.read` 在严格与非严格研究通道均拒绝上述两类证据。审计可在私有账本内按 `watch_checks.evidence_id` 关联 `evidence`、`citations` 与 `checks`，通过 `EvidenceStore(db).body(record)` 验证内容摘要。核查时钟使用 UTC，不回填到原预测时点。参考 [ForecastBench 的前瞻评测设计](https://arxiv.org/abs/2409.19839)。


## 官方数据候选映射

`watchlist.metadata.candidate_adapters` 给出可在 `sources.Feeds.fetch` 中查找的适配器名称。只给待查非市场题生成，允许为空或有多个。下表按导出批次 `1ddd0a2488f0d73fe3ccd66ef3bffc2abaa2dee8e4bec9a52f5a528cbc4a29f0` 逐题核对。数字均为 `legacy-` 后的原编号。共有 46 个不同题号，其中 29 道为 `follow_up`，17 道已逾期。没有一题能够仅凭清单和当前适配器证明同题，均不生成标签，不自动调用这些接口。

| 旧编号 | 已有适配器 | 需要再次核对的条件 |
| --- | --- | --- |
| 732、812 | `macro:DFEDTARU` | 2027-01-27 会议，题面为上调至少 25 bp，需核对声明、会前两端及会后两端 |
| 733、741 | `macro:DFEDTARU` | 同场会议，方向为上调，另核对“再次”所指的先前动作 |
| 773、828 | `macro:DFEDTARU` | 前者恰好上调 25 bp，后者下调。不得从“至少”或单日水平推导 |
| 66 | `macro:DFEDTARU` | 核对上限、下限或中点、期间是否发生下调及确切截止，题面日期与存储截止不同 |
| 3、47、72、73、74、86、112、163、175、185、186、190、195 | `macro:DFEDTARU` | 2026 年 9 月历史会议，人工查当日声明和生效日，注意多道题截止早于会议结束 |
| 707 | `macro:PAYEMS` | 美国 2026 年 12 月季调非农环比是否小于零。核对同一份首发报告中的本月和修订后上月，不能直接相减两个不同批次的水平初值 |
| 60 | `price:BTC-USD:3600` | 核对实际交易所、美元计价、是否严格大于 150000、盘中成交或收盘及两个端点。旧窗口从 2026-08-12 07:17:55.707934 UTC 到 2026-12-30 01:00 UTC，无法用单个整点窗口完整覆盖 |
| 652、805、827 | `supply:bis` | 分别核对特定实体清单、指定芯片出口政策与扩大限制。按文件号取正式文件确认主体、适用地区、修订、刊登和生效时间 |
| 709 | `corporate:0001045810:10-Q`、`corporate:0001045810:10-K` | NVIDIA 的申报类型和接收时间可查，仍需核对延迟的具体报告期与原因。NT 10-Q 不能代替 10-Q |
| 458、461、462、657、689、690、701、721 | `corporate:0001318605:1.01` | Tesla 重大协议申报，逐项核对交易对手、签署、公告渠道、董事会或投票条件和各自时窗 |
| 315 | `corporate:0001318605:2.02` | Tesla 业绩披露，须核对公告及电话会原文中的交付承诺 |
| 279、601、784 | `corporate:0000723125:2.02` 适用前两题，`corporate:0000723125:10-Q` 适用第三题 | Micron 的年度营收、预订比例与客户身份分别核对，表单到达不能证明内容 |
| 243、301、302、356 | `corporate:0002041610:2.01` | Paramount Skydance 的收购完成披露，要确认交易对手、交割日与是否在窗口内公告 |
| 355、621、651、662 | 依次为 `corporate:0000055785:2.01`、`corporate:0001327567:2.01`、`corporate:0001535527:2.01`、`corporate:0001717115:2.01` | 分别核实 Kimberly-Clark、Palo Alto Networks、CrowdStrike、Tempus AI 的指定交易。报告可能滞后，交割时点不能取申报时间代替 |

[美联储会议日历](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm)列出的 2027 年 1 月会议日期为 26–27 日。当前 `contracts.py` 以 1 月 28 日为候选观察日。[DFEDTARU](https://fred.stlouisfed.org/series/DFEDTARU) 是当日有效的上限。[BLS 发布日历](https://www.bls.gov/schedule/news_release/empsit.htm)列出的 2026 年 12 月非农预计发布时间为 2027-01-08 13:30 UTC。[PAYEMS](https://fred.stlouisfed.org/series/PAYEMS) 是季调水平序列，单位为千人。须再次核实实际发布日期和 [FRED 初值版本](https://fred.stlouisfed.org/docs/api/fred/series_observations.html)。本模块不读取 FRED 密钥。

企业编号依 [SEC EDGAR 申报元数据](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) 与 [Form 8-K](https://www.sec.gov/files/form8-k.pdf) 的条目区分，`1.01` 为重大协议，`2.01` 为资产交易完成，`2.02` 为经营结果。每次接入仍需核验 CIK 和申报主体。其他入口见 [Federal Register API](https://www.federalregister.gov/developers/documentation/api/v1) 和 [Coinbase K 线](https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles)。

以下相近概念刻意不映射。S-1 申报与保密提交不能用 10-Q 替代，`supply:gas` 不覆盖原油库存，`macro:CPIAUCSL` 不直接回答新闻稿同比涨幅，PyPI 的正式包版本不能证明某个模型已可用。市场题只按合约编号核对，不根据译文套用官方数据规则。


## 2026-12-27 实测

### 私有宿主上的实际运行

15:29 UTC 读取 PostgreSQL 账本。旧题观察表共 792 条。07:29:58 和 12:06:31 UTC 两轮跟踪共检查 24 道不同的题，其中继续观察 3 道、出现线索 10 道、待核对 9 道、冲突 2 道。它们是旧题工作流状态，均不作为新协议揭晓。下文的大批次测试在另一份临时 SQLite 上执行，不能把两处检查相加。

### 早期隔离演练

使用临时 SQLite、禁用模型、预算为零。只复制上述四份导出到临时目录，并复验源文件 SHA-256。审计截止为 06:59:40.011826 UTC。另一次检查中，旧题 75 确认官方支付一致，因仍需复审，进入 `settled_review` 分支。没有将样本的结算写成真实答案。

| 项目 | 结果 |
| --- | --- |
| 导入及重跑 | 792 题，重复导入新增 0。129 题市场归档，663 题仍在内部列表中 |
| 持续监测 | 230 道 `follow_up` 全覆盖，其中非市场 188、市场 42。另有 62 道逾期和 2 道旧模型已判但市场仍未决，共 294 道 |
| 中断恢复 | 07:40:16–07:42:22 UTC。默认 12 题轮和一次上限 294 题的全量尝试期间，进程两次提前退出。分别在已有 1 条和 133 条检查的临时账本上恢复。最后一批完成余下 161 条，再次检查为 0。共 294 条检查，去重题号也是 294 |
| 市场 | 45 个合约均成功读取且仍未决。其中 36 道常规观察、7 道需复核、2 道保留冲突。没有把历史贴标当成已结算 |
| 公开订阅 | 249 道非市场题均已尝试。最终仅 `legacy-805` 命中待查标题。订阅与主题匹配都不足以支持判定 |
| 隔离与展示 | 45 份市场快照、44 份标题元数据。全部对象通过摘要检查，两种研究读取模式均拒绝。内部概览过滤常规观察后有 440 道待处理，正式事件、研究、预测、揭晓、评分与模型支出均为零 |

这些数字是一次临时验证的记录，订阅内容、时间与市场状态会变化。另用 CLI 的参数解析器及 `execute` 在同一临时账本复验，`watchlist` 新增 0，`check` 返回 `verified=True`。没有写入在线库或修改调度。此验证不涵盖 PostgreSQL 实例。离线回归测试仅使用合成清单和 HTTP 替身，37 项通过。

```powershell
.venv/Scripts/python.exe -X utf8 -B -m pytest -p no:cacheprovider --basetemp="tmp-carry-$([guid]::NewGuid())" tests/nextgen/test_carry.py
.venv/Scripts/ruff.exe check --no-cache src/predictor/nextgen/carry.py tests/nextgen/test_carry.py
.venv/Scripts/ruff.exe format --check --no-cache src/predictor/nextgen/carry.py tests/nextgen/test_carry.py
```
