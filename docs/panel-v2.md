# 固定面板扩展与只读回放

`predictor.nextgen.expansion` 提供 8 条候选系列。导入模块不会注册问题、读配置或改动已有面板。启用范围由主程序的 `discovery.PANEL` 决定。所有时间窗均含开始、不含结束。

## 样例与覆盖范围

2026 年 12 月 27 日无凭据抓取的结构化事实如下。最后一列为 `sha256(dumps(feed.rows).encode())` 的前 14 位。官方目录会更新，复核具体事件可用版本、发布 ID 或登记编号。

| 适配器 | 固定跨度 | 归档规模 | 可复核样例 | 事实摘要指纹 |
| --- | --- | --- | --- | --- |
| `tech:github:duckdb/duckdb` | 30 天 | 60 个发布时点 | v2.0.1 · 451318543 · 2026-11-20 13:34:16 UTC | `7e8c64f0ab146d` |
| `tech:github:rust-lang/rust` | 21 天 | 76 个时点 | 1.101.0 · 496190792 · 2026-12-24 | `99233da04386c8` |
| `tech:github:microsoft/onnxruntime` | 30 天 | 80 个时点 | v1.32.0 · 443959689 · 2026-11-13 | `158f67d25d7a8a` |
| `tech:github:grafana/loki` | 14 天 | 132 个时点 | v3.6.24 · 491423054 · 2026-12-21 | `009a810fa64ca1` |
| `tech:github:scikit-learn/scikit-learn` | 45 天 | 45 个时点 | 1.10.0 · 476292015 · 2026-12-10 | `9dc4272de3291c` |
| `corporate:fda:pma` | 14 个美东日 | 448 项，428 日 | 2026-12-02 批准 P260014、P260024 | `6d77b2d61c45ae` |
| `corporate:fdic:mergers` | 14 个美东日 | 328 笔，253 日 | 2026035301 · 12 家网点 · 2026-12-04 生效，12-18 处理 | `cb7b366e40ae26` |
| `supply:eia:crude` | 下一调查周 | 314 周 | 2026-12-18 当周 423,309 千桶，12-23 发布 | `8318cbd42f5ed6` |

### 软件交付

[GitHub Releases](https://docs.github.com/en/rest/releases/releases) 使用公开发布记录的 `published_at`。仓库、ID、标签页和源码归档地址必须一致。仅接受可选小写 v 前缀及三段纯数字版本，剔除草稿、预发布和其他包的子标签。以秒级发布时间为事件时点，保留同刻全部 ID。同标签不同时间须复核。Rust 早期有集中导入，历史从 2021 年开始。只保留结构化字段，不读取发布说明或作者资料作为研究证据。

每页 100 条，抓到不足一页才视作完整。多页时复查首页的发布身份和状态。重复记录、翻页发生变化或连续 4 页仍满均停止，不能据此判无。未发现窗口内发行时还需等待 1 小时并核验本次目录时间。历史快照可能缺少后来删除的发布。

`delivery_timing(rule, feed)` 供到期后的跟踪使用。返回 `on_time`、`late` 或 `not_yet_observed`，附上观测时间、证据 ID、版本与发布 ID。恰在截止时发布归入迟到，延迟为零秒。尚未看到下一版时延迟为空。这个量描述相对于冻结窗口的等待时间，不代表厂商曾承诺日期，也不保证二进制包在所有平台可用。后续交付不能改写原窗口结果。

### 实质决定与交割

- [openFDA PMA](https://open.fda.gov/apis/device/pma/) 自 2010 年起查询 `APPR`，仅计 P 加六位数字、补充编号及类型均为空的原始申请。按 `decision_date` 聚合，保留编号。同日多项保留数量，面板询问窗口内是否至少一项。
- [FDIC BankFind History](https://api.fdic.gov/banks/docs/) 自 2015 年起查询 `CHANGECODE=223`、`ACQ_BRANCHES>=10`。用交易号去重，核对退出、收购和存续银行证书。按生效日 `EFFDATE` 判定，另留处理日 `PROCDATE`。10 家网点是本面板选择的规模门槛。覆盖范围限于这种美国银行合并。
- 两库都要求查询总量与实际行数相符。索引日分别取 `meta.last_updated`、`meta.index.createTimestamp` 的美东日期。事件日仅有日级精度，以当地零时作为保守的计分边界。抓取时间独立记录。
- 命中可在窗口结束后验证。未命中时，索引日须至少超过窗口结束日 45 天（FDA）或 60 天（FDIC）。这是预设的等待期，仍可能遗漏更晚的补录。以首份满足条件的完整快照为准。未成熟的空目录不能反驳后来补录的正例，已见正例消失或最早发生日变化须复核。

**不能把登记滞后算作无事件存活时间。** 训练样本从冻结窗口起点向前按同等美东日数切分，排除末端尚未成熟的窗口。同一窗口只取首个命中日，以当日中点编码等待时长。空窗在末端右删失。引擎收到 `age_steps=0`、原始完整跨度及逐窗 `statuses`。中途重查时，无记录不缩短预测跨度，窗口内已见命中则停止更新。研究反例使用同一批窗口。2026-12-28 起的 14 日题对应 FDA 437 个成熟训练窗、FDIC 307 个。

### 可量化能源指标

[EIA 周报日历](https://www.eia.gov/petroleum/supply/weekly/schedule.php) 和 `ir.eia.gov/wpsr/psw00.json`、`psw00.csv` 共同定义调查周与发布批次。指标为全美商业原油期末库存 `WCESTUS1`，排除战略储备，单位为千桶。两种格式来自同一机构，逐周校验数值、全国口径、单位、缺失标志和周五连续性。

面板默认预测下一周是否高于本期。美东发布时间通常为周三 10:30，节假日按官方表顺延至周四 12:00。预测于发布日当地零时截止。日历覆盖至 2028-01-14 调查周，需在此之前复核后续日程。仅接受目标周仍为当期时首次核验到的同步快照。版本固定为 `value / exact / wpsr_current_week`。周报没有提供完整的修订链，因此不能声称取得未修订初值。提前发布或明确标记修订须复核，已滚动的周报保持未决。

## 接入接口

| 调用点 | 处理 |
| --- | --- |
| `Feeds.fetch` | 当 `expansion.supports(name)` 成立时调用 `expansion.fetch(self, name, end=end)`。仅通过 `Feeds.request` 访问 HTTPS。白名单为 `api.github.com`、`api.fda.gov`、`api.fdic.gov`、`ir.eia.gov`。 |
| `contracts.propose` | 在按照领域选择 PyPI、SEC、天然气模板前调用同签名的 `expansion.propose`。候选参数见 `expansion.PANEL`。 |
| `contracts.features` | 对 `expansion.FDA`、`expansion.FDIC` 调用 `expansion.registry_features(rule, feed, cutoff=cutoff)`。GitHub 沿用事件间隔，原油沿用每周供应特征。 |
| `research` | 两个登记库调用 `expansion.registry_examples(feed, rule, x)`。实体不是 SEC 的 CIK，不生成其 10-Q、10-K，也不应套用财报日程的驱动因素。 |
| `settlement` | 保留现有留存证据、摘要指纹和 HTTP 回执检查。通用事件分支前调用 `expansion.reported(rule, feed, doc)`。在逐份比较到期后目录时，若 `expansion.comparable_snapshot(rule, prior)` 为假则跳过该份。 |

## 离线测试和公开数据复核

下列 pytest 用例仅用模拟 HTTP 边界、隔离的 SQLite 和关闭模型的研究客户端。

```powershell
.venv/Scripts/python.exe -X utf8 -B -m pytest -p no:cacheprovider tests/nextgen/test_expansion.py tests/nextgen/test_science_review.py::test_registry_delay_cannot_be_counted_as_confirmed_event_free_survival
```

以下 PowerShell 示例只在临时目录保存本次证据，退出后由临时目录上下文释放。联网部分用已登记的官方地址。回放函数不联网、不登记问题、不写成绩。

```powershell
@'
from pathlib import Path
from tempfile import TemporaryDirectory
from predictor.nextgen import expansion, replay
from predictor.nextgen.common import Config
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import Feeds

with TemporaryDirectory(prefix="panel-check-") as tmp:
    db = Ledger(Config.model_construct(home=Path(tmp), database_url=None, provider="none"))
    assert not db.pg
    db.init()
    feeds = Feeds(db, settings=object())
    for adapter in expansion.PANEL:
        feed = expansion.fetch(feeds, adapter)
        samples = list(expansion.replay(feed))
        report = replay.summarize(samples)
        print(adapter, len(feed.rows), feed.last, feed.evidence[0]["digest"])
        print(report["scheduled"], report["paired"], report["refused"], report["status"])
'@ | .venv/Scripts/python.exe -B -X utf8 -
```

## 回放解释

`expansion.replay(feed, start=..., end=...)` 使用 UTC 逻辑截面，返回能交给 `replay.summarize` 的逐窗样本。事件窗口按固定日历滚动，最早从 2017 年开始。FDA 以决定后 31 天近似可见，FDIC 以最早处理日后 7 天近似可见，并另行排除未成熟的训练窗口。原油先积累 104 个调查周，再比较下一期归档值与上期值。未覆盖的历史发布时间按常规周历近似。

样本外分界沿用 `replay.HOLDOUT`。分界日前开始的样本，若窗口或登记等待期延伸至分界日，则归入 `boundary`。GitHub 的历史归档按回放器统一留出两天再判定。回放与实盘都经由 `contracts.features` 和 `engines.predict`。回放只对归档事实判定。

| 来源 | 窗口数 | 成对预测 | 已有标签但拒答 | 待收录 |
| --- | ---: | ---: | ---: | ---: |
| DuckDB | 80 | 71 | 9 | 0 |
| Rust | 101 | 93 | 8 | 0 |
| ONNX Runtime | 97 | 87 | 10 | 0 |
| Grafana Loki | 196 | 171 | 25 | 0 |
| scikit-learn | 80 | 61 | 19 | 0 |
| FDA | 260 | 256 | 0 | 4 |
| FDIC | 260 | 256 | 0 | 4 |
| EIA | 210 | 210 | 0 | 0 |

2026-12-27 快照共 1,284 个窗口，1,276 个可按归档判定，1,205 个同时有统计基线和专业引擎输出，71 个拒答，8 个监管窗口尚未成熟。不同窗口可能属于同一等待周期。样本均标为 `cohort=replay`、`production_eligible=false`，并分开保存真实归档时间与逻辑预测时间。存活偏差、迟录和事后修订无法由当前快照彻底还原，这些数字用于检查覆盖率，不能解释为真实前瞻战绩。
