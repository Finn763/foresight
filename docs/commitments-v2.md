# 企业承诺兑现 · NVIDIA 季度 GAAP 毛利率

`corporate:0001045810:gaap_margin_guidance` 每季只问一件事，**下一季实际 GAAP 毛利率是否落入上一份业绩公告给出的区间，含两端**。超过上限和低于下限都记为区间外，另存方向。这里衡量管理层公开指引的准确性。超出上限可能对应更高的毛利率，不能据此评价经营优劣、认定法律违约或给出投资建议。

截至 2026-12-27，连续 16 期有原始指引。已结束的 15 期中，8 次区间内，6 次高于上限，1 次低于下限。最后一期保持待定。

在线系统已在自主选题队列登记 `q_20a4620408737f956298e14b`，2026-12-27 11:15:58 UTC 的首份正式概率为 **57.41%**。冻结编号 `batch_8e4e8c17a829a242e6d58725`。签发截止为 2027-01-03 00:00 UTC，独立结果必须等待原始披露。该题与下文的事后历史回放分别统计。

## 当前题与时间边界

[2026-11-17 的 8-K](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000088/nvda-20261117.htm) 随附[业绩公告 99.1](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000088/q3fy27pr.htm)。`Outlook` 明列 FY2027 第四季 GAAP 和非 GAAP 毛利率均预计在 **71.0% 至 72.0%**。只用 GAAP。EDGAR 接收时间为 2026-11-17 21:20:51 UTC。[年报会计政策](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000021/nvda-20260125.htm) 指明财年结束于 1 月最后一个星期日，FY2027 共 53 周，第四季 14 周。

- 本季从 2026-10-26 到 2027-01-31。以美国太平洋时间自然日为研究边界，右开终点为 2027-02-01 08:00 UTC。
- 研究协议统一在财季末日往前 28 个日历日的 00:00 UTC 停止预测，本题截止 **2027-01-03 00:00 UTC**。这条提前量由研究者设定，发行人给出的履约期限是财季末。至少提前两分钟建题。
- 指引与实绩各自按其申报日加两天的美东零点开始可用于历史模拟。接收时间仅证明 EDGAR 收件，申报日可能更晚。例如 FY2024 Q2 的 10-Q 在 2023-08-25 接收，2023-08-28 申报。FY2027 Q3 业绩在 11 月 17 日公告，原 10-Q 到 12 月 9 日才接收，直到 2026-12-11 05:00 UTC 才允许该期实绩进入历史。
- 实时输入还要求真实抓取不晚于预测时刻，20 分钟内核验三份数据。HTTP Date 最多落后 15 分钟或超前 3 分钟。证据库的 `available_at` 为首次实际取得该版本的时间，重复检查单列 `checked_at`。`fetch(end=...)` 始终取当前档案，不用今天的数据补造历史快照。
- 结算只读原财报。`reported` 返回绝对偏差、季末、季末、`None`。第二个季末用作保守的计分保护线。财报接收可能明显晚于公开业绩，季末和 HTTP 日期都不证明市场最早知情时间。审计时以 `actual.filing` 和凭据核对申报及取得时刻，不能把通用结算器的窗口时间当成真实发布时间。

## 逐期证据

日期链接指向上一季的 SEC 8-K 附件 99.1，实绩链接指向目标季的原 10-Q 或 10-K，第四季须再读上一行 10-Q 的九个月累计栏。时间列中的停止预测日统一为 UTC 零点。所有百分数均为单季合并口径。

| 目标季 | 公告原件 | 停止预测 | 财季末 | 指引 % | 实绩 % | 判定 |
| --- | --- | --- | --- | ---: | ---: | --- |
| FY2024Q1 | [2023-02-22](https://www.sec.gov/Archives/edgar/data/1045810/000104581023000014/q4fy23pr.htm) | 2023-04-02 | 2023-04-30 | 63.6–64.6 | [64.6](https://www.sec.gov/Archives/edgar/data/1045810/000104581023000093/nvda-20230430.htm) | 区间内 |
| FY2024Q2 | [2023-05-24](https://www.sec.gov/Archives/edgar/data/1045810/000104581023000087/q1fy24pr.htm) | 2023-07-02 | 2023-07-30 | 68.1–69.1 | [70.1](https://www.sec.gov/Archives/edgar/data/1045810/000104581023000175/nvda-20230730.htm) | 偏高 |
| FY2024Q3 | [2023-08-23](https://www.sec.gov/Archives/edgar/data/1045810/000104581023000171/q2fy24pr.htm) | 2023-10-01 | 2023-10-29 | 71.0–72.0 | [74.0](https://www.sec.gov/Archives/edgar/data/1045810/000104581023000227/nvda-20231029.htm) | 偏高 |
| FY2024Q4 | [2023-11-21](https://www.sec.gov/Archives/edgar/data/1045810/000104581023000225/q3fy24pr.htm) | 2023-12-31 | 2024-01-28 | 74.0–75.0 | [76.0](https://www.sec.gov/Archives/edgar/data/1045810/000104581024000029/nvda-20240128.htm) | 偏高 |
| FY2025Q1 | [2024-02-21](https://www.sec.gov/Archives/edgar/data/1045810/000104581024000028/q4fy24pr.htm) | 2024-03-31 | 2024-04-28 | 75.8–76.8 | [78.4](https://www.sec.gov/Archives/edgar/data/1045810/000104581024000124/nvda-20240428.htm) | 偏高 |
| FY2025Q2 | [2024-05-22](https://www.sec.gov/Archives/edgar/data/1045810/000104581024000113/q1fy25pr.htm) | 2024-06-30 | 2024-07-28 | 74.3–75.3 | [75.1](https://www.sec.gov/Archives/edgar/data/1045810/000104581024000264/nvda-20240728.htm) | 区间内 |
| FY2025Q3 | [2024-08-28](https://www.sec.gov/Archives/edgar/data/1045810/000104581024000262/q2fy25pr.htm) | 2024-09-29 | 2024-10-27 | 73.9–74.9 | [74.6](https://www.sec.gov/Archives/edgar/data/1045810/000104581024000316/nvda-20241027.htm) | 区间内 |
| FY2025Q4 | [2024-11-20](https://www.sec.gov/Archives/edgar/data/1045810/000104581024000315/q3fy25pr.htm) | 2024-12-29 | 2025-01-26 | 72.5–73.5 | [73.0](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm) | 区间内 |
| FY2026Q1 | [2025-02-26](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000021/q4fy25pr.htm) | 2025-03-30 | 2025-04-27 | 70.1–71.1 | [60.5](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000116/nvda-20250427.htm) | 偏低 |
| FY2026Q2 | [2025-05-28](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000115/q1fy26pr.htm) | 2025-06-29 | 2025-07-27 | 71.3–72.3 | [72.4](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000209/nvda-20250727.htm) | 偏高 |
| FY2026Q3 | [2025-08-27](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000207/q2fy26pr.htm) | 2025-09-28 | 2025-10-26 | 72.8–73.8 | [73.4](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000230/nvda-20251026.htm) | 区间内 |
| FY2026Q4 | [2025-11-19](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000228/q3fy26pr.htm) | 2025-12-28 | 2026-01-25 | 74.3–75.3 | [75.0](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000021/nvda-20260125.htm) | 区间内 |
| FY2027Q1 | [2026-02-25](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000019/q4fy26pr.htm) | 2026-03-29 | 2026-04-26 | 74.4–75.4 | [74.9](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000052/nvda-20260426.htm) | 区间内 |
| FY2027Q2 | [2026-05-20](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000051/q1fy27pr.htm) | 2026-06-28 | 2026-07-26 | 74.4–75.4 | [75.0](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000075/nvda-20260726.htm) | 区间内 |
| FY2027Q3 | [2026-08-26](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000073/q2fy27pr.htm) | 2026-09-27 | 2026-10-25 | 73.5–74.5 | [74.8](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000101/nvda-20261025.htm) | 偏高 |
| FY2027Q4 | [2026-11-17](https://www.sec.gov/Archives/edgar/data/1045810/000104581026000088/q3fy27pr.htm) | 2027-01-03 | 2027-01-31 | 71.0–72.0 | 待定 | 未结束 |

## 如何复核

1. **指引。** 逐份查阅表中 SEC 原始附件的下一季度展望，固定 `_GUIDES` 中的接收时间、申报号及上下限。双数字加 `respectively` 的句型取第一个 GAAP 数字，单个共同中点取该值，两者按原文加减 50 基点。直接给上下限的取原区间。只录这 16 份核对过的指引。`audit_release` 可用[发行人同步公告](https://investor.nvidia.com/news/press-release-details/2026/NVIDIA-Announces-Financial-Results-for-Third-Quarter-Fiscal-2027/default.aspx)复查发布日、标题、财季、展望和本季 GAAP 汇总首列。发行人副本与 SEC 附件来自同一家公司。本机直接请求 SEC 的 8-K 网页返回 HTTP 403，因此通过公开网页逐件查阅附件，程序化复查采用发行人官网原文。
2. **实时目录。** [SEC submissions](https://data.sec.gov/submissions/CIK0001045810.json) 每次重新核对 CIK、接收时刻、申报号、文件名、8-K 条目 2.02 和 9.01。目录只提供身份和时点。数值指引来自上表附件，程序不会根据申报间隔、新闻、价格或上期业绩推算承诺。新一期须另核原件后扩表，最后一期之后的一份正常业绩公告不能自动开新题。
3. **实绩。** 用 SEC [GrossProfit](https://data.sec.gov/api/xbrl/companyconcept/CIK0001045810/us-gaap/GrossProfit.json) 和 [Revenues](https://data.sec.gov/api/xbrl/companyconcept/CIK0001045810/us-gaap/Revenues.json) 两个 US GAAP 概念，严格匹配 USD、目标起止日、财年、财期、原始申报号、申报日及表单。若 XBRL 早于目录出现，或只有一项金额可得，等待两个来源同步。前三季度读取单季度列。第四季度分别以全年金额减当年原三季报九个月累计金额，再用毛利额除以营收。不能相减两个比率。FY2026 Q4 按百万美元计算为 `(153463 − 102370) / (215938 − 147811)`，结果 75.0%。
4. **精度与边界。** 通过整数运算将合并毛利率四舍五入到公告精度 0.1 个百分点，转为基点。比较 `abs(实绩 − 指引中点) <= 区间半宽`。FY2024 Q1 的 `4648 / 7192` 约为 64.627%，[发行人披露](https://www.sec.gov/Archives/edgar/data/1045810/000104581023000087/q1fy24pr.htm)为 64.6%，等于区间上限，记 1。金额列独立按百万美元列示，单季按每项正负 50 万、全年减九个月按每项正负 100 万作敏感性检查。若可能改变是否落在区间内，送复核。
5. **修订与拒判。** 九个月累计与前三季相加的差额仅允许逐项核实的三处，按百万美元，FY2025 Q3 毛利 −1，FY2027 Q3 毛利和营收各 +1。FY2027 Q4 要从 10-K 毛利减 **219,976**、营收减 **293,681**，均为百万美元。后报比较列只能触发冲突，不能填补原件。重复、回退、期间或单位错位、8-K/A、10-Q/A、10-K/A、4.02、额外预告或未核对的 7.01、8.01 均停用或送复核。既有七份其他公告已检查，例如 [H20 预计费用披露](https://www.sec.gov/Archives/edgar/data/1045810/000104581025000082/nvda-20250409.htm) 没有替代的季度毛利率区间。不会倒推费用影响或改写早期目标。缺报、延期、无法判别和超出目录覆盖均不生成负标签。
6. **边界与保密。** 只读上述免费公开材料，不接触未公开业绩、内部指引、账户、交易或外部模型。日常 `fetch` 仅向 `data.sec.gov` 发三次匿名 GET，遵循 [SEC 数据接口](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) 和[访问说明](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)。仅保留结构化事实、时间、来源和摘要。历史归档不能排除首次观察前的更改或其他渠道提前披露。前 15 个完整样本额外绑定本次交叉核验摘要。

## 回放与效果

现有 `engines.predict` 的企业分支处理事件等待时间。此处用 `commitments.predict` 处理季度绝对偏差。基线给每期相同权重，专用模型以四季为半衰期，最近一期权重为 1。都按本期容差重判历史偏差，以 `(1 + 命中权重) / (2 + 总权重)` 平滑。少于四期时拒答，仍保留可核验标签。

`replay` 在停止预测前一天，只用目标指引和已过可用时间的历史前缀，先固定规则、特征和两臂，再将目标交给 `rules.resolve`。`end` 同时限制实绩可用时间。全部属于 `retrieved_snapshot`、`cohort=replay`、`production_eligible=False`。结构化档案是事后取回的，样本选择也看过历史分布。`holdout` 仅沿用项目的日期分段，不能充当未看过的前瞻验证。

2026-12-27 实测得到 15 个标签，前 4 期拒答，其余 11 期配对，其中 7 次落入区间。基线 Brier 为 **0.29015**，四季衰减模型为 **0.28823**，都差于固定 50% 的 0.25。当前两臂分别为 52.94% 和 57.41%，仅作小样本方法演示。尚无预测优势证据。

## 主流程接入点

适配器只有一个标识 `commitments.MARGIN`。下列接口均可独立调用。共享流程按 `series.specialist(adapter)` 分发，无需在每个调用点重复登记，也无需修改既有正式面板。

| 调用位置 | 接法 |
| --- | --- |
| `sources.Feeds.fetch` | 先由 `series.specialist(name)` 匹配 `commitments.supports(name)`，再转发 `fetch(self, name, end=end)`。沿用 SEC 主机名单。 |
| `contracts.propose / features` | 本系列省略比较符时使用 `le`，也可显式传入 `**commitments.PANEL[commitments.MARGIN]`。不要传通用 `gt`、外部阈值或任意窗口。 |
| `research.Study.read` 与 `settlement._proof` | 每份原件均经 `series.verify_projection(feed, obj)` 调用 `verify_document`。校验成功后跳过通用的末份证据整表比较。第一份为联合样本，第二、三份分别是毛利和营收原始金额。 |
| `research.investigate` | 生成特征后走 `commitments.predict`。反例由 `research.counterexamples` 转发至 `examples(feed, rule, x)`。摘要分开读取 `row["at"]` 和 `row["actual"]["at"]`，当前未结算行的 `actual` 为 `None`。 |
| `settlement._reported` | 转发 `reported(rule, feed, doc)`，首个返回值为以基点计的绝对偏差。例如实际 74.8%、中点 74.0% 时返回 80，与上限 50 比较得到标签 0。仅有新 8-K 而无原财报时不判。 |
| 历史评估 | `replay.summarize(list(commitments.replay(feed)))`。独立消费，不进披露频率或价格回放。 |

下面是共享路由的最小核对示例，复用下节临时数据库中的 `db` 和 `feeds`，在截止前执行。此段只取数与计算，不登记问题或发布预测。

```python
from predictor.nextgen import commitments as c, contracts, series

assert series.specialist(c.MARGIN) is c
feed = feeds.fetch(c.MARGIN)
proposal = contracts.propose(feed, now=db.clock())
assert proposal.rule.operator == "le" and proposal.rule.threshold == 50
for eid in feed.ids:
    saved = feeds.store.read(eid, as_of=db.clock(), strict=True)
    assert series.verify_projection(feed, saved)
cutoff = db.clock()
x = contracts.features(proposal.rule, feed, cutoff=cutoff)
arms = c.predict(**x, cutoff_at=cutoff, available_at=[feed.fetched_at] * len(x["history"]))
```

2026-12-27 在新建的临时 SQLite 中另行核验了共享路由，无需替换分发函数。用上一季真实字段模拟时钟推进，`forecasting.issue` 冻结后，`settlement.settle` 从待定转为核验通过，标签为 0，重复调用复用原结果。本季联网核验仍待定、零计分。测试另用两份虚构年报检查改变待揭晓值不影响预测输入，均不纳入上表或回放统计。

## 复现

在项目根目录的 PowerShell 运行。下面使用现有虚拟环境，跳过环境文件、数据库地址发现、测试插件自动加载与缓存。临时目录退出时清理。

```powershell
@'
import os
import tempfile
from pathlib import Path

root = Path.cwd() / "data/nextgen/commitment-study"
root.mkdir(parents=True, exist_ok=True)
assert root.resolve() == root
with tempfile.TemporaryDirectory(dir=root) as temp:
    os.environ["TEMP"] = os.environ["TMP"] = tempfile.tempdir = temp
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    import pytest
    raise SystemExit(pytest.main([
        "-p", "no:cacheprovider", "--confcutdir=tests/nextgen", "--basetemp",
        str(Path(temp) / "work"), "-o", "addopts=", "-q", "--tb=short",
        "tests/nextgen/test_commitments.py",
    ]))
'@ | .\.venv\Scripts\python.exe -B -X utf8 -
```

联网取 SEC 结构化数据并离线回放。若希望逐份重查发行人副本，把 `audit_html` 设为 `True`，另发 16 次串行公开 GET，只在内存里解析。某期页面结构或指引改变即停止。日常路径无需请求这些页面。

```powershell
@'
import tempfile
import time
from pathlib import Path
import httpx
from predictor.nextgen import commitments as c, replay
from predictor.nextgen.common import Config
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import DataError, Feeds

class Lab(Config):
    def dsn(self):
        return None

audit_html = False
root = Path.cwd() / "data/nextgen/commitment-study"
root.mkdir(parents=True, exist_ok=True)
assert root.resolve() == root
with tempfile.TemporaryDirectory(dir=root) as temp:
    config = Lab.model_construct(home=Path(temp), provider="none", model_enabled=False,
                                 search_enabled=False, sec_user_agent="Foresight local research (non-commercial data client)")
    db = Ledger(config)
    assert not db.pg and db.home.parent == root
    db.init()
    feeds = Feeds(db, settings=object())
    feed = c.fetch(feeds, c.MARGIN)
    for eid in feed.ids:
        doc = feeds.store.read(eid, as_of=db.clock(), strict=True)
        c.verify_document(feed, doc)
        print(doc["title"], doc["digest"])
    if audit_html:
        for i in range(len(feed.rows)):
            url = c.issuer_url(i)
            page = httpx.get(url, headers={"User-Agent": config.sec_user_agent},
                             timeout=25, follow_redirects=False)
            page.raise_for_status()
            print(c.audit_release(feed, i, str(page.url), page.content))
            time.sleep(0.4)
    rows = list(c.replay(feed))
    report = replay.summarize(rows)
    print(report["labels"], report["paired"], report["baseline"]["brier"], report["specialist"]["brier"])
    try:
        p = c.propose(feed, now=db.clock())
    except DataError as exc:
        print(exc)
    else:
        x = c.features(p.rule, feed, cutoff=db.clock())
        arms = c.predict(**x, cutoff_at=db.clock(), available_at=[feed.fetched_at] * len(x["history"]))
        print(p.rule.claim, p.deadline, {k:v["probability"] for k,v in arms.items()})
        print(c.examples(feed, p.rule, x))
'@ | .\.venv\Scripts\python.exe -B -X utf8 -
```
