# 美国原油日均进口量

`supply:eia:crude_imports` 衡量油轮、跨境管道等渠道送入美国的原油总量。EIA 以进口商抽样调查估计当周的日均实物流入，包含运入战略石油储备的原油。它可用于跟踪到货变化，无法单独说明船舶数量、港口拥堵、终端消费或某项政策的因果影响。

截至 2026 年 12 月 27 日，[EIA 的 WCRIMUS2 序列](https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?f=w&n=pet&s=wcrimus2) 与[最新归档周报](https://www.eia.gov/petroleum/supply/weekly/archive/2026/2026_12_23/wpsr_2026_12_23.php)均显示，12 月 18 日当周为 **6,453 千桶/日**，12 月 23 日公布。默认问题是 **截至 12 月 25 日当周，日均进口量会高于 6,453 千桶/日吗？**

| 时点 | 美东时间 | UTC |
| --- | --- | --- |
| 调查周结束 | 2026-12-25 07:00 | 2026-12-25 12:00 |
| 停止预测 | 2026-12-30 00:00 | 2026-12-30 05:00 |
| 官方计划发布 | 2026-12-30 10:30 | 2026-12-30 15:30 |

这是对尚未公布的周报数值做预测。建题时调查周可能已经结束。下一期的日期来自工作簿的 `Next Release Date`，时间按 [WPSR 官方发布日历](https://www.eia.gov/petroleum/supply/weekly/schedule.php)确定，遇节假日使用公布的例外安排。日历与文件不一致时停止建题。

## 数据与许可

来源为 U.S. Energy Information Administration（EIA），*Weekly Petroleum Status Report*（WPSR），核验版本覆盖 2024-01-04 至 2026-12-23。中文说明由 Foresight 整理。[EIA 复用说明](https://www.eia.gov/about/copyrights_reuse.php)允许使用、分发政府公开数据，建议注明来源和发布日期。仅保留数值、日期等结构化事实，不包含第三方授权内容、标志和报告原文。公开下载免费，无需 API 密钥。按[自动获取政策](https://www.eia.gov/about/privacy_security_policy.php)控制频率，生产部署应配置可联系的客户端标识。

| 来源 | 读取范围 | 用途 |
| --- | --- | --- |
| [表 1 工作簿](https://ir.eia.gov/wpsr/psw01.2.xlsx) | Contents 及 Data 2 的 A、F 列 | 连续周历史、本期与下期发布日期。校验 `WCRIMUS2`、完整列名及单位 |
| [表 2 CSV](https://ir.eia.gov/wpsr/psw02.2.csv) | 唯一 `Sourcekey=WCRIMUS2` 且 `Frequency=Weekly` 的记录 | 核对调查周、发布日、单位、抑制标记和当期值 |
| [WPSR JSON](https://ir.eia.gov/wpsr/psw00.json) | 周报顶层的修订标记及 `metadata`（含 `time_period`） | 核对整期修订、机构、报告名称、周次和发布时分。库存数值不进入进口预测或揭晓 |
| [逐期归档](https://www.eia.gov/petroleum/supply/weekly/archive/) | 每期表 1 的当期列 | 核验历史、检查漏期。补查结果不能给已滚动的生产题补判 |

按 [EIA-804 调查口径](https://www.eia.gov/petroleum/supply/weekly/pdf/wpsr-methodology.pdf)及[进出口表](https://www.eia.gov/dnav/pet/pet_move_wkly_dc_nus-z00_mbblpd_w.htm)，接受单位为 `thousand barrels per day` 的正整数，包括等价的 `6453.0`。净进口、剔除战略储备的商业进口、四周均值、周变化量、库存、按百万桶舍入的摘要均排除。两个表出自同一机构，只能检出表间不一致，无法排除共同的调查误差。

## 同一期周报的修订范围

库存和进口共用 [`expansion._wpsr_revised`](../src/predictor/nextgen/expansion.py)。两路都检查 `psw00.json` 顶层、`metadata` 和 `metadata.time_period` 的 `revision_flag` 与 `revised`。任一处标明整期修订，即使各自的两张表数值一致，两路也都在保存事实前抛出 `Conflict`，交由复核。其他位置的 `false` 不能抵消修订提示。

库存另查全国 `WCESTUS1` 序列和末条记录。该记录的日期必须与 `time_period.end_date` 一致。这两处的修订只影响库存。进口仍以工作簿和表 2 的 `WCRIMUS2` 为准。仅历史库存点或其他地区带标记时，两项当周全国数值都可继续核验。进口仍须核对历史前缀。研究若比较相邻两周库存，还须核对前周原始双表和两周的修订标记。

## 接入与揭晓

实现位于 [transport.py](../src/predictor/nextgen/transport.py)，测试位于 [test_transport_feed.py](../tests/nextgen/test_transport_feed.py)。模块导入不会注册面板、创建客户端或打开数据库。

| 调用端 | 模块入口与约定 |
| --- | --- |
| 数据与发现 | `transport.IMPORTS`、`PANEL`、`supports(name)`。由 `sources.Feeds.fetch` 转发到 `fetch(feeds, name, *, end=None)`，始终取当前版本 |
| 建题 | `contracts.propose` 转发到 `propose(feed, *, now, ...)`，返回 `Proposal`。默认比较上期值，只接受下一周、整数刻度及数值运算符 |
| 预测 | `contracts.features` 转发到 `features(rule, feed, *, cutoff)`。使用 `supply`、`value`、`horizon_steps=1`、`season_steps=52`、`precision=0`，可直接传给 `engines.predict` |
| 揭晓 | `settlement._reported` 转发到 `reported(rule, feed, doc)`，返回十进制值、调查周结束时刻、WPSR 发布时间及 `None` |
| 历史评估 | `transport.replay(feed, start=..., end=...)` 生成隔离回放记录，交给 `replay.summarize`。不登记生产问题，不写生产标签 |

正常抓取只用 `ir.eia.gov`。表 1 证据保留 `feed.rows`，表 2 保留 `feed.last`。两份事实都以官方、结构化、仅事实的模式存证，引用发布时间来源。HTTP Date 最多允许落后 15 分钟或超前 3 秒，以容纳服务器时钟偏差。实际发布日期、收件时间及预测截止时间没有超前宽限。建题和预测要求截止前 20 分钟内完成核验，建题还需预留两分钟。

生产规则的 `revision_policy=exact`，版本包含建题时完整历史的 SHA-256。揭晓必须重新验证原主体、单位、地区、证据摘要、冻结规则和历史前缀。只认目标仍为当期时取得的相符周报。未到期或已经滚动时保持未决，明确修订、回退、表间冲突或旧记录变化时送复核。无法识别首次抓取前已同步覆盖且未标记的更正，因而不声称捕获了首发瞬间。月报不会覆盖周报答案。

已核验历史之后，每个中间周必须有上次留存的记录或逐期文件支持。缺周或在 2027 年 1 月 6 日发布后用全新账本启动时，可能需要通过 `sources.HOSTS` 允许 `www.eia.gov` 才能读到日期明确的归档。模块不修改白名单，缺少许可或文件时拒绝补齐。共用 `expansion._schedule`，建题要求目标和随后一次周报都有日历覆盖。现有例外表截至调查周 2028-01-14，届时需再核对官方日历。

## 逐期核验与样本外回放

2026-12-27 使用独立临时 SQLite 抽取 156 份当期 CSV，调查周为 2023-12-29 至 2026-12-18。通过归档目录中实际的发布日期定位文件，再检查文件内调查周。以下路径均相对于 `archive/YYYY/YYYY_MM_DD/`，日期取发布日。

| 发布期 | 文件 | 期数 |
| --- | --- | ---: |
| 2024-01-04 至 2026-10-15 | `csv/table1.csv` | 146 |
| 2026-10-21 至 2026-12-02 | `download/table1.csv` | 7 |
| 2026-12-09 至 2026-12-23 | `download/psw01.2.csv` | 3 |

旧表取 `Crude Oil Supply` 中的 `(8) Imports`，只取 `STUB_1,STUB_2` 后首个调查周列。2025-12-29 版使用四位年份。新版按代码、单周频率与单位取值。按周升序将 `[调查周 ISO 日期, 发布日 ISO 日期, 整数千桶/日]` 三元组列表以 `common.dumps` 序列化，再对 UTF-8 字节做 SHA-256。156 期摘要为 `632cbe81e1c9de70ca92ad6734b29c71ba3314e966d3e32a979623ca07e99d7f`，与工作簿重建结果逐项相符。模块同时保留最初两版新格式的前缀摘要。更新摘要前须重新核对逐期文件。

先用 104 周训练，之后每次只用已公布的前缀，以上一周数值为阈值，预测下一周是否严格上升。历史文件只有发布日时，统一推迟至美东次日零点可用，并把每条可用时间传入引擎。例如 [2025-12-19 调查周](https://www.eia.gov/petroleum/supply/weekly/archive/2025/2025_12_29/wpsr_2025_12_29.php)延至 12 月 29 日发布，首次预测截止为 12 月 30 日零点。先生成两组概率，再把目标行交给 `rules.resolve`。历史标签的时间边界同样采用发布次日零点。真实归档获取时间另行记录，所有样本均为 `production_eligible=False`。

| 模型 | 配对样本 | Brier ↓ | 对数损失 ↓ |
| --- | ---: | ---: | ---: |
| 历史周变化基线 | 52 | 0.252096 | 0.697343 |
| 现有 52 周季节变化模型 | 52 | 0.333199 | 0.895270 |
| 固定 50% | 52 | 0.250000 | 0.693147 |

目标周从 2025-12-26 到 2026-12-18，26 次上升，52 次均可判定，无拒答。季节模型 Brier 比基线高 0.081103。样本只覆盖一个年度，周间波动还受船期和申报时间影响，尚无证据表明这个模型有增益。事后另测引擎的 `season_steps=None`，51 对可比样本 Brier 为 0.238227，另有 1 次拒答。该结果用于诊断，未据此更换默认模型，需要新样本验证。

另用 12 月 9、16、23 日的三期官方工作簿、CSV 和 JSON 原件，模拟发布次日收件并走主分发和 `settlement.settle`。两次揭晓依次为 5,500 未超过 6,444、6,453 超过 5,500。模拟时钟仅用于隔离验证。12 月 27 日 09:12 UTC 实时抓取在另一临时库中完成了登记、统计签发、冻结及两份证据回读。账本完整性检查通过，模型调用及费用均为零，12 月 30 日待公布的目标仍为 `pending`。

## 复验

仓库根目录运行[同周修订交叉测试](../tests/nextgen/test_wpsr_crosscheck.py)、原审计中的 WPSR 用例和两路适配器的离线测试。每次使用新的临时目录。

```powershell
$root = (Resolve-Path -LiteralPath .pytest_cache).Path
$env:TEMP = $env:TMP = $env:TMPDIR = $root
$env:PYTHONPATH = (Resolve-Path -LiteralPath src).Path
$env:PYTEST_ADDOPTS = ''
$base = Join-Path $root ("wpsr-" + [guid]::NewGuid().ToString("N"))
if (Test-Path -LiteralPath $base) { throw "existing basetemp" }
& .venv/Scripts/python.exe -X utf8 -B -W error -m pytest -p no:cacheprovider --disable-plugin-autoload --noconftest -o addopts= --basetemp $base -W error -q `
    tests/nextgen/test_wpsr_crosscheck.py tests/nextgen/test_expansion.py tests/nextgen/test_transport_feed.py `
    tests/nextgen/test_truth_crosscheck_final.py::test_wpsr_common_revision_notice_also_governs_stocks
```

一次实时核验可使用下面的 Python 代码。它只访问官方数据，临时目录退出后自动清理。

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from predictor.nextgen import replay, transport
from predictor.nextgen.common import Config
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import Feeds

with TemporaryDirectory() as directory:
    config = Config.model_construct(
        home=Path(directory), database_url=None, model_enabled=False,
        provider="none", search_enabled=False, daily_cny=0, monthly_cny=0,
    )
    db = Ledger(config)
    assert not db.pg and db.home == Path(directory).resolve()
    db.init()
    feed = transport.fetch(Feeds(db, settings=object()), transport.IMPORTS)
    print(feed.last, feed.next_release)
    print(replay.summarize(list(transport.replay(feed))))
```
