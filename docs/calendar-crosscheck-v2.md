# BLS 就业与 CPI 发布日交叉核对

`predictor.nextgen.calendar_crosscheck` 提供独立的日级预警。它只向 FRED 官方 API 取数，不请求 BLS 网页，不改客户端身份或访问路径。原日历的 HTTP 403 仍然是 403。人工导入的 BLS / OMB 参考表继续由 `calendars` 管理。

**结论只有日期精度。** 即使 `match is True`，也没有验证美东 08:30、首次公开时刻或截止时刻的安全性。未来日程未列出、尚未收录初值、来源失败时都不能据此放行签发。原有签发与结算检查继续独立生效。

## 接入

```python
from predictor.nextgen import calendar_crosscheck as crosscheck

report = crosscheck.refresh(db)  # 可传 feeds= 绑定同一账本的 Feeds
current = crosscheck.status(db)  # 只读，不加载 Settings，不联网

reviews = {qid: current["questions"][qid] for qid in current["review_questions"]}
next_payroll = current["reference"]["PAYEMS"].get("2026-12-01")
unconfirmed = next_payroll is None or next_payroll["match"] is None
```

两个函数返回相同结构。刷新时仅用现有 `Settings` 中的 FRED 授权，离线或无授权时不请求。正常一轮共 8 次请求，两个就业系列共用一次发布日查询。遇到 401、403、429 或来源限流就停止本轮后续请求。若有 `retry_at`，由调度端等到该时刻再查。已跳过的系列标明 `blocked_by`，没有虚构的 HTTP 状态。

| 字段 | 使用方式 |
| --- | --- |
| `checked_at`、`precision` | 最近可见核对快照的 UTC 写入时间和精度 `date`。从未刷新时前者为空。相同失败状态可能复用快照。 |
| `sources[series]` | 查看预期和实际报告编号、`identity_verified`、最后列出的非未来日期 `latest_date`、`future_dates`、最新非空初值参考月 `latest_period`、凭据及失败原因。原日历有记录的 HTTP 状态单列为 `bls_http_status`。 |
| `reference_id`、`reference[series][period]` | 只读取已导入的 `calendar-reference-2027`，按原系列和参考月首日查找。没有导入时编号为空、各系列映射为空。不补表、不按月份推算。 |
| `reference_summary` | `entries` 统计原表日程数，`checks` 统计系列核对数。就业每期两个系列，CPI 每期一个。其余计数按系列核对行统计。 |
| `questions[qid]` | 逐题重读未结算的宏观首发规则，包含已过截止的题。按 `rule_hash` 校验并取 `window_end`，转换成纽约当地日期。后续新登记或已结算的题会在只读查询时反映出来。 |
| `errors` | 暂无可用完整核对结果的系列数。看 `sources` 的 `error`、`detail` 和可选的 `stage`、`http_status`、`retry_at`。 |
| `mismatches`、`unknown`、`review_questions` | 分别为登记题中明确不同的数量、未知数量、需复核的题号列表。参考表另计。三个字段都为空或零时仍需检查来源和覆盖范围。 |

在有相关未决题时，常驻调度每 6 小时执行 `calendar_check`，调用 `reconcile`。按题号、原因、候选日期、版本日和参考表差异去重，追加本机复核提醒。可靠的日期矛盾会写入 `calendar_hold`，暂停相关签发和正式核验。仅未列出未来日程时保留未知。原始日期、历史签发和成绩不回写。

可用 `foresight-lab calendar-status` 只读查看。截至 2026-12-27 13:30 UTC，线上 4 道相关问题都没有独立的未来日期证明，系列核对未报错，也未产生确证冲突。该状态与 BLS 两张官网日历返回 403 同时存在。

## 依据和判定

| 登记指标 | 基础系列 | FRED 发布报告 |
| --- | --- | --- |
| UNRATE | UNRATE | 50 · Employment Situation |
| PAYEMS、PAYEMS_CHANGE | PAYEMS | 50 · Employment Situation |
| CPIAUCSL、CPI_MOM | CPIAUCSL | 10 · Consumer Price Index |

1. 用 [series/release](https://fred.stlouisfed.org/docs/api/fred/series_release.html) 逐系列核对当日唯一的报告编号、名称和新闻稿标记。验证响应与实际请求的对应关系，不跟随响应正文提供的链接。
2. 用 [release/dates](https://fred.stlouisfed.org/docs/api/fred/release_dates.html) 取得自 2008 年起的发布日列表，包含暂无数据的日期，不在今天截断。FRED 说明来源发布日与数据在 FRED 上的可得时间可能不同。列表本身没有关联参考月。
3. 用 [series/observations](https://fred.stlouisfed.org/docs/api/fred/series_observations.html) 的初次发布口径获取逐月非空初值的版本日。只存参考月到版本日的映射，不保存经济数值。必须按精确参考月查找，不能靠同月、最近日期或相邻记录配对。一个发布日可能包含多个参考月。
4. 每行给出 `scheduled_at`、`expected_date`、`candidate_dates`、`vintage`、`actual_date`、`match`、`reason`、`detail`、`review` 和证据编号。只有该月版本日也见于对应报告日列表，才有日级交叉印证。这里的 `actual_date` 是这两个 FRED 字段共同支持的日期，不能证明 BLS 的实际首发时分。

| 原因 | 日期结论与复核动作 |
| --- | --- |
| `date_match` | `True`。仅表示日期相符。 |
| `earlier`、`later` | `False`。比登记日或参考日早、晚，复核原截止时刻和实际公开依据。跨月时仍使用该参考月的版本日。 |
| `unlisted`、`listed_only` | `None`。尚无该发布月日期，或仅列有计划日。常规未知不触发逐题提醒，不能判断取消或如期发布。 |
| `other_dates`、`listing_removed` | `None`。同一发布月另有候选日，或前一版列出的计划日消失。查阅两版列表核实，不能自动改期。 |
| `due_unverified`、`unconfirmed_vintage`、`early_visibility` | `None`。已到时仍缺初值、版本日未获发布表印证，或在计划时刻前已见同日初值。需区分收录滞后、提前公开和改期。 |
| `employment_conflict`、`vintage_changed` | `None`。就业两个系列的版本日冲突时不确认相符，已有明确日期偏差的一侧仍报早晚。前版初值日被改写或消失时也要复核。 |
| `binding_conflict`、`identity_mismatch` 或其他来源错误 | `None`。检查登记来源、系列归属、授权、限流、数据完整性或时效。错误不会回退为上次的成功结论。 |

另查 `reference_conflict`。登记时刻与人工参考时刻不同会独立触发 `review`，即使日期相同也要复核。比较仍以登记规则为准。只有 `match is False` 才是明确的日级偏差，不能用 `not match` 统计改期。

## 凭据与边界

```python
import json
from predictor.nextgen.evidence import EvidenceStore

source = current["sources"]["UNRATE"]
if source.get("evidence_id"):
    doc = EvidenceStore(db).read(source["evidence_id"], as_of=db.clock(), strict=True)
    facts = json.loads(doc["content"])
```

每个系列的公开永久链接标识合并凭据，引用记录只列实际采集成功的官方接口路径。事实包括返回的报告编号、名称是否匹配、新闻稿标记，以及通过校验的日期列表和初值版本日映射。部分成功时只保留已取得的事实，是否能核对以当前 `error` 为准。凭据不含请求串、密钥、响应正文或异常原文。

沿用 `evidence`、`checks` 和只追加的 `calendar_crosscheck` 类型索引。沿用来源客户端的 `source_pause` 限流记录。读回时核对快照摘要、可得时间、来源、结构化隔离、解析器、核验签名和对象摘要。规则或归档破损应停止使用并复核。不会写入 `calendar_v2`、`calendar_reference`、`calendar_review`、登记、规则、预测、成绩或时间线。

时效按本轮最早的抓取或服务器时间保守计算，超过 24 小时转为 `stale`。来源的 `first_seen_at` 是这一版凭据首次入库对应的抓取时刻。重复核验会更新 `checked_at`，不能抹去同一版初值提前可见的记录。账本时钟回退时仍可按时点只读查看，刷新会抛出 `InvalidLedger`。

比较上一份内容不同的完整凭据，短暂失败不丢弃此前依据。可从行内 `previous_evidence_id` 和来源的 `peer_evidence_id` 查阅前版及另一就业系列。更早版本仍留在账本中。当前视图不代替历史告警记录，调用方可保留触发复核时的题号和凭据编号。

[OMB 年度发布表目录](https://www.whitehouse.gov/omb/information-resources/guidance/us-principal-federal-economic-indicators/) 中的 2027 年表第 4 页列出了就业与 CPI 的月份和日期。它可供人工复核，未提供逐期时刻，也不能保证临时变更会及时体现在年度 PDF 中。本模块无需新增依赖，不访问该站点，不扩展现有来源白名单。

## 快照时间与当前在途题

一次检查只说明当时存在的问题。两次检查之间可能加入新的宏观指标。健康查询在同一只读事务内使用已取得的官方回执，重新核对当前在途题，不会发起新的外部请求。原检查记录保留原来的计数。资料过期或回执缺失时必须提示。

2026 年 12 月 28 日 00:02 UTC 的检查当时有四题未列日期。随后自主新增 CPI 环比和非农月增减。02:15 UTC 使用原材料复算时应有六题待确认。旧版仍显示四题。修正后两项原反例和相关回归共 166 项通过，本机记录为 `data/nextgen/verify/calendar-health-0220.json`。独立参考日程仍不能确定真正的公布时刻。

## 2026 年 12 月 27 日验证

仅用现有授权访问 FRED，在全新 SQLite 中装入同一份人工参考表，未接触运行库。三个系列的身份均核对通过。2026 年 11 月参考月对应的版本日与报告日相符，就业为 12 月 4 日，CPI 为 12 月 10 日。两个报告均未返回未来日期。24 期参考日程产生 36 项系列核对，**36 项全部未知**。只读重查与刷新结果一致，账本计数不变。本次没有登记真实题目，改期与故障场景使用合成响应验证。

离线测试只使用独立的临时 SQLite 和模拟 HTTP。以下命令为每次运行生成新目录并保留结果。

```powershell
$env:TMP = (Resolve-Path -LiteralPath '.pytest_cache').Path
$env:TEMP = $env:TMP
$env:TMPDIR = $env:TMP
$env:PYTHONDONTWRITEBYTECODE = '1'
.venv/Scripts/python.exe -X utf8 -m pytest --basetemp="data/nextgen/test-$([guid]::NewGuid())" -p no:cacheprovider tests/nextgen/test_calendar_crosscheck.py
```
