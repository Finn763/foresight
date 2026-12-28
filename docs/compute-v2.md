# TOP500 上榜样本的算力规模

`tech:top500:hpl` 预测下一期 TOP500 上榜 500 台系统的 **HPL Rmax 总和**。用 EFlop/s 表示榜内可观察的双精度 LINPACK 吞吐量。默认问题比较新榜总和与上期的 1.15 倍，同一期换阈值仍归入同一事件。

榜单成员会变化。新提交、系统升级、重测、退出及入榜门槛变化都能改变总和。不能据此推算全球装机、净新增设备、空闲 GPU、可租容量、训练吞吐或单个厂商的交付量。官方也说明，少数系统缺直接结果时可用其他测量、插值或缩放。本系列只承诺复核榜方披露的合计值，无法独立审计每台机器。

## 来源与使用边界

* [TOP500 Performance Development](https://www.top500.org/statistics/perfdevel/) 提供 Google Charts 数据表。只解析固定列和行语法，不执行 JavaScript。取 Sum 数值列，保留原始 GFlop/s 的两位小数，除以 10⁹ 换算为 EFlop/s，保留 11 位。提示文字只有一位小数，用于检查日期、单位和量级。另核对首尾名次与总和的取值范围。
* [官方历届榜单目录](https://www.top500.org/lists/top500/) 给出届次、名义榜月、链接和公布日。按届次逐行对应性能图，从 1993 年 6 月起每年 6 月和 11 月各一期。1995 年 11 月榜的目录实际链接和公布日落在 12 月，已单独核对。两页来自同一发布者，只有性能图提供总量。
* [榜单字段说明](https://www.top500.org/project/top500_description/) 和 [LINPACK 说明](https://www.top500.org/project/linpack/) 区分 Rmax、理论峰值 Rpeak 及基准适用范围。混合精度 HPL-MxP、HPCG 和厂商宣传均不进入指标。
* [项目说明](https://www.top500.org/project/introduction/) 明示榜单免费可得，支持自行制作子表和统计。[站点版权说明](https://www.top500.org/imprint/) 与页面页脚仍保留版权。未找到整库开放再许可或不限用途商业再分发授权。本实现用于本地统计研究，匿名读取两张公开小页面。只保留日期、合计值和来源凭据，不存网页、整份机器清单、图像或脚本。不使用登录、付费 API 或大文件。

## 时间、口径和拒判

| 目标榜 | 停止预测 UTC | 可能公开窗口起点 UTC | 最早核验 UTC |
| --- | --- | --- | --- |
| 6 月 | 4 月 1 日 00:00 | 5 月 1 日 00:00 | 7 月 3 日 00:00 |
| 11 月 | 9 月 1 日 00:00 | 10 月 1 日 00:00 | 12 月 3 日 00:00 |

这些时点是预先约定的保护边界。官方目录只写日期，新闻可能更早。例如 [2022 年 6 月榜](https://www.top500.org/news/ornls-frontier-first-to-break-the-exaflop-ceiling/) 的新闻在 5 月 30 日就已公开。不能用榜月第一天推定首发时间。

* `period` 是名义榜月的第一天。`published` 取目录日期。`at` 为目录日期零点 UTC 加两天，留出跨时区整日缓冲，只作资格判断和观测时间。真实证据可得时间取实际抓取时间。
* 只预测紧接当前榜的下一期。建题至少留两分钟，建题和预测均要求 20 分钟内抓取的双页快照。HTTP Date 最多落后 15 分钟或超前 3 分钟。过期、未来或已经包含目标的输入停用。`end` 不会把今天的归档截成过去的快照。
* `value` 加 `exact` 冻结历史 12 期摘要。默认比较符为严格大于，阈值为上期合计值乘 1.15，十进制四舍五入至小数点后 11 位。也可直接指定同单位的正阈值和比较符。不支持任意天数、跨榜跳期或首发值口径。
* 揭晓必须在核验时点后重新取得两页，两个页面的本地和 HTTP 时钟均须到期。目录仅留存 `period / published / at`，性能图证据另含 `value`。相同内容复用证据 ID，另记本次核验时钟。计分以可能公开窗口起点作保守的最早可知边界，实际预测更早就已截止。
* 目标未出现或榜单已滚动时不拿其他期代替。漏期、格式或单位改变、时间异常都不产生标签。既有数据回退、修订、绑定冲突需复核。两个页面无法证明历史首版或排除首次抓取前的修订。

## 实测与离线回放

2026 年 12 月 27 日匿名读取 68 期，首期为 1993 年 6 月。两张页面合计约 152 KB。2026 年 6 月为 18.73274216177 EFlop/s，11 月为 19.71057681387 EFlop/s，增加 0.97783465210 EFlop/s，约 5.22%。[11 月官方摘要](https://www.top500.org/lists/top500/2026/11/highs/) 披露 19.71 与 18.73。摘要用于手工交叉核验，程序以图表数值列为准。

例题为「2027 年 6 月榜的 TOP500 上榜系统 HPL Rmax 总和会高于 22.66716333595 EFlop/s 吗？」。2027 年 4 月 1 日 UTC 截止。当前基线为 20.83%，季节模型为 75.00%。两者分歧大，且六年窗口仅有 11 次榜间变化，不能当作校准过的真实概率。

`compute.replay(feed)` 无网络、无账本读写。每次在停止预测前一天取历史前缀，最近 12 期参与计算，步长为一榜，一年两榜。基线重放绝对变化，季节模型以上年同期变化和滚动误差构成分布。规则、特征与两臂冻结后，才将下一行交给 `rules.resolve`。历史样本固定为 `retrieved_snapshot`、`cohort=replay`、`production_eligible=False`，只作描述，不进入生产评分。

| 期段 | 已核验配对 | 大于阈值 | 基线 Brier | 季节模型 Brier |
| --- | ---: | ---: | ---: | ---: |
| 2017–2026 年 | 20 | 9 | 0.33785 | 0.43850 |
| 其中 2024–2026 年 | 6 | 4 | 0.45544 | 0.32250 |

Brier 越低越好。全段两臂都差于每次预测 50% 的 0.25。总量快速增长会削弱绝对增量的可比性，尾段只有六个样本。不能据此声称系统已经获得预测优势。

## 复现

在项目根目录用已有虚拟环境运行。以下 PowerShell 命令只测试这个适配器，禁用字节码和 pytest 缓存。独立临时目录由上下文退出时清理。

```powershell
@'
import os
import tempfile
from pathlib import Path

root = Path.cwd() / ".pytest_cache"
root.mkdir(exist_ok=True)
assert root.resolve() == root
os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
with tempfile.TemporaryDirectory(prefix="compute-pytest-", dir=root) as temp:
    tempfile.tempdir = temp
    os.environ["TMP"] = os.environ["TEMP"] = temp
    import pytest
    raise SystemExit(pytest.main([
        "-p", "no:cacheprovider", "--confcutdir=tests/nextgen", "--basetemp",
        str(Path(temp) / "work"), "-o", "addopts=", "-q", "--tb=short",
        "tests/nextgen/test_compute.py",
    ]))
'@ | .\.venv\Scripts\python.exe -B -X utf8 -
```

测试数据只包含各榜的公布日、总和与两端名次的汇总数值，用小型页面重建解析边界。测试对照真实抓取的两份结构化事实摘要，经过 JSON 往返后断网回放，并单独改变目标值确认先前的规则、特征和预测不变。另用隔离账本完成登记、冻结、待定、揭晓和计分。

下例联网取一次当前归档，再离线回放。可在同一 PowerShell 包装中替换 Python 正文。若正处于停止预测期，历史仍可回放，建题会明确拒绝。

```python
import tempfile
from pathlib import Path
from predictor.nextgen import compute, contracts, engines, replay
from predictor.nextgen.common import Config
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import Feeds

root = Path.cwd() / ".pytest_cache"
root.mkdir(exist_ok=True)
assert root.resolve() == root
with tempfile.TemporaryDirectory(dir=root, prefix="compute-live-") as temp:
    config = Config.model_construct(home=Path(temp), database_url=None, provider="none",
                                    model_enabled=False, search_enabled=False)
    db = Ledger(config)
    assert not db.pg and db.home == Path(temp).resolve()
    db.init()
    feed = Feeds(db, settings=object()).fetch(compute.TOP500)
    print(feed.last, [doc["digest"] for doc in feed.evidence])
    report = replay.summarize(list(compute.replay(feed)))
    print(report["paired"], report["baseline"]["brier"], report["specialist"]["brier"])
    p = contracts.propose(feed, now=db.clock())
    x = contracts.features(p.rule, feed, cutoff=db.clock())
    arms = engines.predict(**x, cutoff_at=db.clock(), available_at=[feed.fetched_at] * len(x["history"]))
    print(p.rule.claim, p.deadline, {k: v["probability"] for k, v in arms.items()})
    print(compute.examples(feed, p.rule, x))
```

## 主流程接入点

* `sources.HOSTS` 放行 `www.top500.org`，`Feeds.fetch` 按 `compute.supports(name)` 转发 `compute.fetch`。
* `contracts.propose` 和 `contracts.features` 在通用科技事件逻辑之前分发。Feed 属于 `tech`，仅引擎输入使用 `supply` 数值模型，`season_steps=2`，无需改动引擎。
* `research.Study.read` 分别验证首份图表事实和第二份去除 `value` 的目录记录。`research.counterexamples` 转发 `compute.examples(feed, rule, x)`。
* `settlement._reported` 转发 `compute.reported(rule, feed, doc)`。由现有证据库、独立解析器和计分流程认证。
* 候选池使用 `compute.TOP500` 和空参数。若要加入固定面板，按主流程的预登记规则处理，每年最多两个独立榜期。批量回放可单独消费 `compute.replay` 的样本并调用 `replay.summarize`。不能将该系列送入软件发版的事件回放路径。
