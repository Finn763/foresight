# 官方发布日期与冻结题复核

日历只给新题提供可追溯的计划发布时间，已登记的题始终保留原观察期、截止时间、规则、冻结记录和结果。日程有变时，先核对实际首次公开时刻，再决定怎样处理受影响的题。日历本身不能证明数据已经发布。

## 接入

由 `operations` 的定时任务集中调用 `calendars.refresh(db)`，建题前检查是否已有可用版本。网络请求放在数据库事务外。调用方可传入 `feeds=`，只需实现 `request(url) -> sources.Response`，来源必须可信。生产环境应保留现有 `Feeds.request` 的 HTTPS、主机、同源重定向、超时、重试、大小和离线限制。模块只请求下表三个固定网址，无须 API 密钥，不调用模型、搜索、FRED 数值接口或付费服务。

```python
from datetime import date, timedelta
from predictor.nextgen import calendars

report = calendars.refresh(db)  # 调度任务，不要放到每一道题的事务里

def calendar_metric(t, feed, now):
    target = None
    if feed.metric != "DFEDTARU":
        prior = date.fromisoformat(feed.last["period"])
        target = (prior.replace(day=28) + timedelta(days=4)).replace(day=1)
    return calendars.lookup(t, feed.metric, target, now)

with db.tx() as t:
    period, scheduled, url = calendar_metric(t, feed, db.clock())
```

- `lookup(t, metric, period, now)` 只读当前事务，返回与原 `_calendar_metric` 相同的三元组。依次为 ISO 日期字符串、带 UTC 时区的 `datetime` 和官方 URL。传入的 `now` 必须带时区，且应取自刷新完成后的时钟。
- BLS 要求精确的目标参考月首日，可传 `date` 或 `YYYY-MM-01`。示例只推进参考月，发布日期必须取自官网对应行。Fed 传 `None` 取下一次有政策决定的例会，也可传指定的次日观察键。选择下一场时只考虑严格晚于 `now` 的决定。
- 无可见版本、最近抓取失败、距最后成功核验超过 7 天、缺期、待定、策略会或时刻已过，均抛出 `sources.DataError`。调用方应暂停该期新题，不回退到静态表或其他月份。摘要冲突抛出 `InvalidLedger`。既有建题提前量和截止时间校验仍由合约层负责。
- `refresh` 返回 `sources` 及四项计数。分别用 `errors`、`retryable_errors`、`mismatches`、`alerts` 表示失败来源、其中暂时性失败、当前核验发现的未结算题偏差、本次新增告警。来源失败时无法判断该来源的偏差，不能把零偏差当成全部正常。按 `report["sources"][calendars.SOURCES[metric]]` 可取 `url`、`evidence_id`、`changed`、`error`、`http_status`、`retryable`、`rows`、`future`、`next_at`、`mismatches` 和 `alerts`。首次记录、内容变更及失败与恢复之间的切换均记为 `changed`。
- 调度层保留每个来源的结果。离线不安排日历请求。如果整批含 403 或 429，等待下一次正常调度。只有无上述限制且存在暂时性错误时才触发任务重试。其他成功来源可独立使用。健康告警保留直接访问失败，另见[日期交叉核对](calendar-crosscheck-v2.md)。
- 重新签发前用 `events.calendar_change(t, q, db.now())` 检查当前偏差，结算前传 `historical=True` 检查是否曾偏离冻结时刻。即使后来恢复，也需核实首次公开时间。抓取失败只说明来源不可核验，不能断言日程已变。

## 公开依据与口径

| 指标 | 官方网页 | 采用的字段 |
| --- | --- | --- |
| UNRATE、PAYEMS | [BLS 就业报告日程](https://www.bls.gov/schedule/news_release/empsit.htm) | 共用一张表，按参考月匹配发布日期和时刻 |
| CPIAUCSL | [BLS CPI 日程](https://www.bls.gov/schedule/news_release/cpi.htm) | 单独核对标题和三列表头，保留逐行时刻 |
| DFEDTARU | [美联储 FOMC 年历](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm) | 年度、同一会议行的月份、连续两日范围和会议类型 |

[BLS 月历](https://www.bls.gov/schedule/2027/01_sched_list.htm)注明时间为美国东部时间。按 `America/New_York` 转换 UTC，拒绝夏令时转换产生的歧义或不存在的时刻。新版页面缺行时不插值。日期或时刻明确待定时存空值。已知行仍能精确查询。缺列、错表、重复、倒序、非法日期、参考月结束前发布或距参考月首日超过 120 天的异常行使整张表停止供新题使用。

[美联储的常规发布说明](https://www.federalreserve.gov/newsevents/pressreleases/monetary20250905a.htm)给出美东时间第二天下午 2 时。[2026 年 11 月 12 日修订公告](https://www.federalreserve.gov/newsevents/pressreleases/monetary20261112a.htm)明确将 2027 年 10 月 26–27 日改为纯策略讨论，年历也有对应标注。该场会议不提供利率决议时间。跨月例会按结束日算，星号只表示经济预测材料。按原有合约用会议结束次日作 DFEDTARU 观察键，实际生效及首次可得时刻仍需独立核实。

Fed 日程可能再次修订。只解析正式年度区块，按目前每年八场例会校验，含策略会。略过标明的书面投票、临时会议和电话会。脚注中预告的下年单场会议不会自动建题。轮到新年度时以新出现的完整年度区块为准。会议数量、格式、特殊附注或常规声明时刻规则如有变化，应先人工核实。模块不监控年历以外的临时新闻稿。

## 证据和告警

- 解析器限制页面为 2 MiB，要求抓取时间不晚于本次时钟且距现在不超过 15 分钟。HTTP 日期若存在，容许快 3 分钟或慢 24 小时。只将日期键和 UTC 时刻或空值作为 `calendar-v2` 结构化事实归档。网页正文、链接、任意注释、响应错误正文和凭据不进入事实。证据首次可用时间取实际观察时刻，不能回填历史。
- 复用现有 `evidence`、`checks` 和只追加的 `artifacts`，无需迁移。内容未变只补核验记录，相同时刻重试去重。内容变更或恢复旧内容时追加版本。按时点读取 `calendar_v2` 索引，校验 URL、可信级别、隔离、解析器、摘要和核验签名。旧响应晚到不能覆盖新核验结果。
- 每次成功抓取都会比对尚无 `resolutions` 的宏观首发题，包括已过截止、仍待核验的题。BLS 取冻结的 `window_end`，Fed 取 `window_start`。发现提前、推迟、缺期、待定或纯策略会议时，按题写入 `review` 告警、`calendar_review` 和引用证据的 `calendar_change` 时间线。其他月份变化不会重复提醒同一偏差，恢复时追加 `calendar_restored`。Fed 改期导致旧观察键消失时，只报告缺期，不替旧题选择另一场会议。
- 来源失败、未来日程耗尽或缺期时可产生来源级 `important` 提醒。相同失败状态重复刷新不重复告警。失败不伪造证据，恢复后继续复用相同的有效证据。模块不会改题、自动结算、隔离预测、触发付费重研或发送外部通知。

## 2026 年 12 月 27 日实测

使用全新临时 SQLite，关闭模型、搜索及费用预算，不加载用户配置、私有目录或运行库。默认 HTTP 客户端直连 Fed 返回 200，BLS 两页各返回 403，形成两条来源告警，未保存拒绝页。另用浏览器打开两个 BLS 官网，将原始页面中的表格 DOM 在内存中传给同一解析器，配合直连 Fed 再做独立临时库测试。浏览器核验不代表服务器直接访问 BLS 已成功，模块不会自动绕过访问限制。部署时请遵守 [BLS 自动访问说明](https://www.bls.gov/bls/pss.htm)，控制频率并使用可联系的真实客户端标识。

依照 [BLS 官方 iCalendar 订阅说明](https://www.bls.gov/help/hlpiCAL.htm)，另用现有 `Feeds.request` 请求了 [bls.ics](https://www.bls.gov/schedule/news_release/bls.ics)，同样返回 HTTP 403。因此未把该渠道加入自动重试，也未从被拒绝的响应中提取任何日程。[BLS 公共数据 API](https://www.bls.gov/developers/api_signature_v2.htm) 未列出未来发布日历接口。[白宫 OMB 2027 年度发布表第 4 页](https://www.whitehouse.gov/wp-content/uploads/2026/10/FY2027-PFEI.pdf#page=4)列出的就业和 CPI 各 12 个日期与两张 BLS 表一致，可供人工复核。年度计划不能验证后续临时改期，且该表没有逐期时刻，未用于自动回退。

| 来源 | 已解析行 | 当时可用的未来时刻 | 首个可用时间（UTC） |
| --- | ---: | ---: | --- |
| BLS 就业 | 14 | 12 | 2027-01-08 13:30 |
| BLS CPI | 14 | 12 | 2027-01-13 13:30 |
| FOMC | 56 | 7 | 2027-01-27 19:00 |

两张 BLS 表的首个未来参考月都是 2026 年 12 月，Fed 首个观察键为 2027-01-28。上述数字只记录核验当日的官网内容。另用真实 Fed 年历比对按旧日程登记的模拟题，2027-10-28 观察键产生一条策略会复核告警，原题未修改。

离线回归运行 `python -m pytest -q tests/nextgen/test_calendars.py`，使用独立临时目录和合成页面，无须网络。测试覆盖来源隔离、日程变更和恢复、过期及乱序响应、签发与结算所用的当前和历史偏差查询，并在模拟改期前后用 `evidence.replay` 比对完整的冻结记录、预测和证据输入。
