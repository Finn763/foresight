# 独立揭晓与旧标签复核

`predictor.nextgen.rules` 不发请求、不读数据库或系统时钟，也不读取预测、赔率、模型置信度。它把**建题时冻结的规则**和**应用层认证过的观测**变成一条可回放的判定。

## 交接边界

线上由 `settlement.settle` 从登记题读取适配器和原规则，获取官方快照、核对覆盖和冲突，必要时保持未决或进入复核。研究中发现发行窗口内已有记录，或完整行情中已出现目标极值时，记录来源并停止继续签发，读者能看到“暂停出报并等待独立核验”。这条提醒没有标签。只有独立判定才能写入揭晓和成绩。撤回、重传和首发时钟仍受原判据约束。稳定等待期、来源不足、冲突撤销与人工意见的处理见[真值审查](truth-audit-v2.md)、[行情一致性](price-consistency-v2.md)及[复核手册](owner-review-v2.md)。

1. 建题时填写 `Rule`。持久化 `model_dump(mode="json")` 的规范序列及哈希，预测和揭晓读取同一份记录。数值使用十进制，序列化为字符串，防止跨库浮点近似改变边界。
2. 数据接入层负责限定官方主机和请求参数，处理重定向，核实原始响应、指标、统计期、地区、发布时间、版本和覆盖范围。`evidence_id` 必须指向可回查的留存证据。仅看 HTTPS 地址无法确认发布者身份。禁止将用户、Agent、模型或任意 JSON 自报的观测直接接入写入路径。
3. 用 `Rule.model_validate_json` 还原并验证冻结定义。由可信解析器从证据建立 `Observation`，逐项比对目标。不得仅从题目复制地区、版本、覆盖声明来填补原始数据缺口。
4. 调用 `resolve(rule, observations, *, now) -> Resolution`。保存本次规则哈希、当时可用的输入、`now`、判定及证据 ID。仅在 `status == "verified"` 时尝试正式计分。`outcome == 0` 是有效的否定标签，不能用布尔真值测试替代状态检查。
5. 事务内用 `check_pair(left, left_outcome, right, right_outcome) -> str | None` 复查可比题。命中时记录原因、转人工复核并隔离双方成绩。纯函数不会修改既有记录。无矛盾或不可比时返回 `None`，不能据此认定证据充分。

## 最小可运行示例

以下是历史回放。美国劳工统计局 [2024 年 1 月 5 日首报](https://www.bls.gov/news.release/archives/empsit_01052024.htm)的 2023 年 12 月非农就业月增为 216,000。[2 月 2 日报告](https://www.bls.gov/news.release/archives/empsit_02022024.htm)将其修订到 333,000。以 250,000 为阈值会得到相反结论。示例的获取时间和证据 ID 只用于演示，不代表当时有一条实盘预测。

```python
from datetime import UTC, datetime
from predictor.nextgen.rules import Observation, Rule, check_pair, resolve

base = "https://www.bls.gov/news.release/archives/empsit_"
target = dict(
    subject="US-BLS-CES", metric="total_nonfarm_mom_sa", unit="jobs",
    measurement="first_release", region="US", period="2023-12",
    window_start="2023-12-01T05:00:00Z", window_end="2024-01-01T05:00:00Z",
)
rule = Rule(
    **target, claim="2023 年 12 月美国非农就业月增初值至少 25 万",
    timezone="America/New_York", operator="ge", threshold=250000, precision=0,
    source=base + "01052024.htm", exceptions=("剔除后续修订",),
    delay_policy="wait", cancel_policy="review", revision_policy="first_release",
)
read_at = datetime(2026, 12, 20, tzinfo=UTC)
first = Observation(
    **target, evidence_id="USDL-24-0006", source=rule.source,
    published_at="2024-01-05T13:30:00Z", available_at=read_at, retrieved_at=read_at,
    version="first_release", value=216000, exceptions_checked=True,
)
revision = Observation(
    **target, evidence_id="BLS-2024-02-02", source=base + "02022024.htm",
    published_at="2024-02-02T13:30:00Z", available_at=read_at, retrieved_at=read_at,
    version="revision", value=333000, exceptions_checked=True,
)
result = resolve(rule, [revision, first], now=read_at)
assert (result.status, result.outcome, result.evidence_ids) == ("verified", 0, ("USDL-24-0006",))
assert resolve(rule, [revision], now=read_at).status == "pending"
assert check_pair(rule, 0, rule, 1) == "同一事件的重复题结果相反"
```

## 字段与判定

- `subject` 和 `metric` 是稳定标识。`claim` 是人可读表述。`region` 默认为 `global`，地区题明确给出地区。`period` 用于统计期，`event_id` 用于事件标识。观测与规则的主体、指标、地区、统计期、事件标识、单位、测量口径、两个 UTC 边界和目标版本均需一致。
- `source` 是不带凭据的官方 HTTPS 规范地址，包含必要的路径和查询参数，按字符串精确匹配。证据文档原 URL 与规范地址不同时，接入层另存原始出处和映射依据。证据、观测与判定均须可追溯。
- 所有时间必须带 UTC 零偏移。`timezone` 是原始日历的 IANA 时区，夏令时换算由建题层完成。`window_start < window_end`，事件时间取左闭右开区间。版本发布可晚于统计期。`published_at <= available_at <= retrieved_at <= now`，未来才获取的证据在当前回放不可见。窗口结束前保持未决。
- `operator` 支持 `ge/gt/le/lt/eq`，数值题必须有有限 `threshold`。可选 `precision` 为 0 到 12 位小数。超出精度的观测不能自行舍入。`occurs` 仅用于事件且不接受数值阈值。
- `revision_policy` 默认为 `first_release`，另支持 `final` 和 `exact`。前两者对应观测 `version="first_release"` 和 `"final"`。`exact` 必须预先指定 `Rule.version`。`rule.expected_version` 可读取预期标签，只有原始来源确认了相应版本才能使用。证据库的网页抓取序号与官方数据版本分别保存。
- `exceptions` 是不可变文本序列，存在例外规则时，解析器须核查排除后明确传入 `exceptions_checked=True`。已触发例外可用 `kind="exception"` 送审。`kind="delayed"` 和 `"cancelled"` 分别代表官方延期和取消通知，三者均不携带 `value`。延期默认等候后续正式发布，可预设 `review` 或 `void`。取消默认 `void`，也可预设 `review`。缺数据或超时不会自动判否或作废。

| measurement | 所需证据 |
| --- | --- |
| `event` | `value=True` 需窗口内实际发生时刻 `observed_at`。`False` 需窗口结束后发布的完整阴性证明并设 `complete=True`。未搜到报道不足以证明未发生。 |
| `first_release` | 仅接受首发版本及对应统计期。不能把首次抓到的当前修订值认作首发。 |
| `close`、`settlement` | 必须是冻结口径的期末数值。若给出 `observed_at`，必须等于窗口终点。结算价格与最后成交价不得互代。 |
| `touch` | `ge/gt` 只用 `statistic="high"`，`le/lt` 只用 `"low"`。原始行情必须覆盖完整窗口且 `complete=True`。极值不能证明中间价实际成交，因此拒绝 `eq`。 |
| `value` | 对应整段统计期的确定数值，由上游适配器验证版本、单位和聚合方法。 |

无匹配数据、覆盖不足、时点不合格返回 `pending`。匹配目标的来源不一致、同一版本数值不同、取消与观测并存、例外或公告时序冲突返回 `review`。即便两个数值都在阈值同一侧，分歧也要复核。`pending/review/void` 的 `outcome` 均为 `None`。证据 ID 去重并按字典序排序。

## 跨题约束

互斥组 `exclusive_group` 用于预先定义的互斥结果。`implies` 是当前事件成立时必然成立的其他事件 ID 序列。使用显式关系时，ID 必须唯一指向相关条件，不可把整个主题当作一个命题。没有明确关系时仅对同口径、同来源、同版本的目标作推断。

同一数值观察按两个阈值分割数轴并保留端点，逐个检查标签组合是否可行。指定小数精度时，两个相邻刻度间没有其他有效取值。事件和盘中触及按存在性判断，较短窗口内达到更高价格，意味着包含该窗口的较低门槛也被达到。两个不同时刻可分别触及高价和低价。不同日期的收盘价没有这种包含关系。函数不根据标题猜测互斥性，不修正概率，不从别题推填结果。

## 旧路径及风险复核

- `registry.get_resolver("B", storage)` 直接返回 `None`。只读助手仍可返回与历史三元组兼容的 `LLMAdvice`。自动轮拒绝建议器和被包装后传出的建议，跳过 PM 来源。置信度与重复采样不会触发自动入账。
- `scripts/pm_resolve.py` 只处理旧协议市场题。`SettlementFeed` 验证原市场编号、关闭状态、明确的 Yes/No 顺序和精确 0/1 支付，再按 `clobTokenIds` 查询两个原始代币，逐项核对 `condition_id`、代币 ID、标签、索引、关闭及结算状态和 `final_price`。两端不一致、停牌未裁决、分摊支付或缺证据一律搁置。模型兜底已移除，三天仅为提醒复核的边界。网络异常隔离到单题并返回非零退出码。旧市场轮不触发校准训练。
- `binary_payout` 和直接传入普通 HTTP 客户端的旧 `market_outcome` 只用于快照解码，不能用于写入。旧式无编号、无状态的脱敏数组仍可按历史顺序解码。正式旧轮仅传入 `SettlementFeed`。新协议拒绝以市场来源作为官方事实。
- 旧 A 类拒绝无效价格、冲突日线、跨越判定边界的双源报价，以及用收盘序列冒充盘中或结算。历史未显式标明口径的阈值题仍沿用窗口内的日收盘极值，不具备新协议资格。
- 旧自动轮发现历史集中已有 LLM 或市场标签时，记录 `calibrator_refresh_skipped`，防止 A 类新结果触发混合重训。该检查只覆盖这个入口，既有校准文件和其他手动工具仍属旧协议。

### 2026 年 12 月 27 日只读复核

输入为 `data/backup/foresight-20261225-0230.db`，SHA-256 为 `ce8e8ee57b4b328d72094f3c20568e98d48859c60cc1fd048e1b8ee7aa735879`。790 题中 413 题有旧标签，178 题来自 `llm_websearch`，125 题来自 PM 的 LLM 兜底。这 303 题中 275 题已有 Brier 分数。来源风险不能直接等同错误率。

对备份中 133 道已揭晓的 PM 题，仅向公开接口提交市场 ID 和公开代币 ID。Gamma 的 133 条 `outcomePrices` 全部为 JSON 字符串，旧代码直接逐字符转浮点数会解析失败。单看已关闭且有明确 UMA 状态的 123 题，23 题与旧标签不符。进一步按 262 个原代币核对正式支付，计入缺少 UMA 字段的新合约，得到下表。

| 旧标签来源 | 已有标签 | 支付一致 | 支付相反 | 市场仍开放 | 相反且已计分 |
| --- | ---: | ---: | ---: | ---: | ---: |
| LLM 兜底 | 125 | 102 | 21 | 2 | 16 |
| 其他 | 8 | 5 | 3 | 0 | 3 |
| 合计 | 133 | 107 | 24 | 2 | 19 |

冲突的旧题 ID 为 `76, 77, 82, 84, 143, 158, 159, 161, 169, 256, 405, 497, 518, 542, 545, 573, 575, 586, 631, 664, 704, 712, 737, 770`。仍开放的旧题为 `402, 553`。这是与查询时市场合同支付的差异，无法单独证明原命题的真实结果、译文是否等价或旧揭晓时已经可知的事实。旧数据未回写。涉及旧成绩的正式归档和多来源审计另由迁移模块负责。

同一备份的 `--dry-run` 扫描 82 道到期未揭晓市场题，81 道获得一致的市场结果，1 道保持未决，执行未报错。文件摘要前后一致。复跑时结果可能随官方市场结算状态变化。

### 复验

```powershell
.venv/Scripts/python.exe -X utf8 -m pytest --basetemp="data/nextgen/test-validation-$([guid]::NewGuid())" tests/nextgen/test_rules.py tests/nextgen/test_rules_legacy.py tests/resolution tests/data/test_polymarket_source.py tests/test_evolve.py tests/test_resolve_cli.py tests/test_backfill_specs.py
.venv/Scripts/ruff.exe check src/predictor/nextgen/rules.py src/predictor/resolution/ src/predictor/data/polymarket_source.py scripts/pm_resolve.py tests/nextgen/test_rules*.py
.venv/Scripts/python.exe -X utf8 scripts/pm_resolve.py --db data/backup/foresight-20261225-0230.db --dry-run
```

另以 [PyPI JSON API](https://docs.pypi.org/api/json/) 的 httpx 0.28.1 发行档案做在线只读回放。wheel 于 2024 年 12 月 6 日 15:37:21.509172 UTC 上传。按 2026 年 12 月 27 日实际获取时刻核验，2024 年 12 月发布事件为 `verified / 1`。判断时钟退到获取之前为 `pending`。这项检查只检验事实判定和信息时点，不计入预测成绩。

## 设计依据

- [FRED 观测接口](https://fred.stlouisfed.org/docs/api/fred/series_observations.html) 将首发、修订和实时区间区分开，首发专用 `output_type=4`。
- [CME 结算说明](https://www.cmegroup.com/trading/about-settlements.html) 区分交易高低点、最终成交以及结算。
- [Polymarket 市场明细](https://docs.polymarket.com/api-reference/markets/get-market-by-id) 与 [公开数据 API](https://docs.polymarket.com/market-data/public-analytics) 分别提供市场元数据和代币最终支付。估计结算时间不等同实际裁定。
- [Consistency Checks for Language Model Forecasters](https://arxiv.org/abs/2412.18544) 讨论预测的逻辑一致性。此处只借鉴可验证的逻辑约束，直接检测已揭晓二元标签的矛盾，不通过优化分数生成标签。
