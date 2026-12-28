# 补充面板的历史回放

2026 年 12 月 27 日取回 10 个系列的公开事实。Python 3.13.14、生产引擎 2.4.0 在同一归档上给出 **1,276 对可比预测**，其中 581 对在留出期。留出期有 7 个系列的专业方法比生产基线的 Brier 低，6 个同时优于固定 50% 预测。各系列的方向、跨度和覆盖范围不同，不能据此宣称整体优势。

这是事后确定的滚动历史核查。没有当年逐次抓取和签发的证明，当前快照可能有删除、迟录或修订。所有样本均为 `cohort=replay`、`production_eligible=false`。不注册问题、不改变冻结面板、不计入盲测或前瞻战绩，不用于训练、校准、方法选择或晋升。

## 复算与验收

在仓库根目录运行。已有归档时，以下两条 Python 命令都不联网，也不打开任何数据库。仅核验现成摘要时，单独运行 `--verify`。2026-12-27 已使用 26 项源文件与迁移指纹，从同一归档离线重算并通过字节核验。逐样本 SHA-256 为 `890d9e866646568b0303f2d847180957a34c3bc00b734875ef3f4b2bee1b89c6`。另用 `scripts/verify_offline_scores.py` 独立核查了全部十个系列、四个时期的分数与分母。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m predictor.nextgen.additional_replay --archive 53c8dd96607809b06aee4eed425266a7c4b72f41e0b32c8ca27d7004889b941a
.\.venv\Scripts\python.exe -X utf8 -B -m predictor.nextgen.additional_replay --verify
$report = Get-Content -LiteralPath data/nextgen/supplemental-replay/summary.json -Raw -Encoding utf8 | ConvertFrom-Json
$report.totals
$report.series.'tech:github:rust-lang/rust'.holdout
```

- `--verify` 只读。先核对源码指纹、归档与逐件事实，再用当前代码重算，逐字节比对摘要、样本文件。源码变化时会提示有差异的本地文件，Python 版本变化也会报错，不自动修复。
- `--archive SHA256` 明确指定本地输入，用当前代码离线重算并写入本地样本和摘要。首次采集或中断后续采才用无参数命令 `.\.venv\Scripts\python.exe -B -X utf8 -m predictor.nextgen.additional_replay`。无参数模式优先读取本目录 SQLite 中已成功的整份快照，只为缺源发起官方 GET。需要严格重现实测结果时保留原归档，重新下载可能获得不同历史。
- 每次 GitHub 实际发送前在独立 SQLite 预记额度，重定向、分页、首页复查和重试都计入。累计上限 20 次，重启不清零。只使用公共接口，403、429 或余额归零时持久化暂停时间，遵守 `Retry-After` 和 `X-RateLimit-Reset`，其余来源独立处理。本次共 18 份成功请求回执，其中 GitHub 9 份。未使用认证、模型、搜索或付费渠道。
- 退出码 0 表示全部系列都有有效配对，1 表示部分缺失或执行失败，2 表示没有配对或参数错误。退化结果不覆盖已有完整摘要。缺源见 `errors`，缺失的观测不补零，样本内未决与剔除见 `resolutions` 和各系列的 `unscored`。

默认文件均位于 `data/nextgen/supplemental-replay/`。该目录由仓库忽略，异机离线核验要一并复制摘要、对应归档和样本文件，以及 `scratch/objects/`。源码和文档本身不包含这批事实。

| 文件 | 内容 |
| --- | --- |
| `archive-<archive_sha256>.json` | 面板、时段、逐源结构化历史、证据、真实接收与服务器时钟、去凭据 URL、原响应字节数与指纹。文件名取 `common.dumps` 规范 JSON 的 UTF-8 SHA-256，不计末尾换行 |
| `samples-<samples_sha256>.jsonl` | 按 UTC 起报时间、系列排序，文件名取完整字节 SHA-256。每行有冻结规则、输入与特征指纹、模型参数、概率、拒答、判定和事件簇 |
| `summary.json` | 当前报告及两个文件指纹、版本、来源、计数、分系列分段统计。旧的内容寻址文件不重复计数 |
| `scratch/objects/` | 实际保存的官方事实，按内容寻址。原始网页、发布说明、请求头和凭据不入档 |
| `scratch/ledger.sqlite3` | 仅采集时使用的独立 SQLite，保存结构化证据、请求检查、快照缓存和限流状态。本次有 13 条证据、13 条检查，问题、预测、判定、分数、模型调用和费用均为 0 行 |

## 同题比较与时序

源码指纹沿用[主回放的依赖清单](replay-v2.md#生产可比性与完整性)，另计补充入口本身。旧摘要缺少新增指纹时，直接核验会报差异。复算前后若检测到源码变化，停止写入样本和摘要。每个系列先由生产 `series.specialist` 分派，再核对所属面板。以下比较限于原始统计两臂，不复现研究模型、校准或最终签发。

沿用 [主回放](replay-v2.md) 的时间边界。2017-01-01 00:00 UTC 起向前滚动，逻辑终点为 2026-12-27 00:00 UTC。按起报时间从 2024-01-01 00:00 UTC 开始留出。留出期每个截面可以使用当时已可见的早期留出观测。跨界窗口按生产返回的 `boundary` 单列，包含跨界的监管等待期。它们只进全期，不进入早期或留出期。另列 `holdout_new_events`，去掉与早期或跨界窗口共享事件簇的 7 个留出窗口。新事件簇仍可能存在序列相关性。

补充层从窗口终点独立复核分段，GitHub 加两天，FDA、FDIC 按美东日历分别加 45、60 天。起报早于分界而等待期到达或超过分界时，不能归入早期。研究终点尚未满足等待期时，即使后取快照可判定，也把原判定保留在 `archive_resolution` 中，计分状态为 `pending`。窗口数满足 `full.scheduled = early.scheduled + boundary + holdout.scheduled`。`holdout_new_events` 是留出段子集，不再加总。

| 来源与实际入口 | 冻结口径和可得性限制 |
| --- | --- |
| [GitHub Releases](panel-v2.md) · `expansion.replay` | DuckDB、Rust、ONNX Runtime、Loki、scikit-learn 依次用 30、21、30、14、45 天的非重叠窗口。按正式三段数字标签的公开时间计，左闭右开，Rust 从 2021 年起。分页须完整，多页复查首页。事后目录不能恢复撤回，离窗口终点不足两天的归档不能证明未发生 |
| [FDA PMA、FDIC 合并](panel-v2.md) · `expansion.replay` | 14 个美东日。FDA 原始批准按决定后 31 天近似可见，FDIC 无援助且涉及至少 10 家网点的合并按同日最早处理后 7 天近似可见。训练和判定分别遵守 45、60 天索引等待期，末端未成熟各 4 窗 |
| [EIA 商业原油库存](panel-v2.md) · `expansion.replay` | JSON 与 CSV 核对 WCESTUS1，排除战略储备。先积累 104 周，比较下一周是否严格高于前周。历史为本次归档水平，可能有修订。早年部分周报发布时间按常规日历近似 |
| [TOP500](compute-v2.md) · `compute.replay` | 目录核对榜期与发布日期，性能图取上榜系统 HPL Rmax 总和。最近 12 榜预测下一榜是否超过上榜的 115%，一年两榜。只描述上榜样本 |
| [EIA 原油进口](transport-v2.md) · `transport.replay` | 对照工作簿、表 2 和 WPSR 发布时钟，核验 WCRIMUS2，含战略储备进口。先积累 104 周，预测下一期日均进口量能否超过上期。历史逐期发布日期的次日美东零点起可用。仅 52 对，覆盖约一年 |

库存和进口来自同一份 WPSR。进口量回执要求表 2、时钟、工作簿依次收件且同属本次核验，服务器时钟最多超前 3 秒、滞后 15 分钟。服务器时间与收件时间均不得早于公布。历史周报查阅 [EIA 官方归档](https://www.eia.gov/petroleum/supply/weekly/archive/)。以下三期额外核对库存上一期的公开时间，时间检查独立于预测结果。

| 目标调查周 | 输入调查周 | 输入实际发布日 | 处理（美东） |
| --- | --- | --- | --- |
| 2023-11-10 | 2023-11-03 | [2023-11-15](https://www.eia.gov/petroleum/supply/weekly/archive/2023/2023_11_03_data/wpsr_2023_11_03_data.php) | 两周同日发布，没有提前量，整窗排除 |
| 2024-12-27 | 2024-12-20 | [2024-12-27](https://www.eia.gov/petroleum/supply/weekly/archive/2024/2024_12_27/wpsr_2024_12_27.php) | 起报推迟到 12 月 28 日零点，计分 |
| 2025-12-26 | 2025-12-19 | [2025-12-29](https://www.eia.gov/petroleum/supply/weekly/archive/2025/2025_12_29/wpsr_2025_12_29.php) | 起报推迟到 12 月 30 日零点，计分 |

正常路径中，`expansion.replay` 对 2023-11-10 直接返回 `excluded`。补充层原样保留调查周、起报时刻、规则、特征摘要和原因，`arms` 为空，不再包裹判定。即便 `refusal` 字段有说明，排除窗口也不算拒答，且不进入配对或服务分数。

补充层还用独立的迟发日期表复核输入。若生产入口漏检，沿用旧周五零点起报并生成了预测，会保留原判定 `archive_resolution` 和两臂输出，把计分用的 `resolution.status` 设为 `excluded`。回归测试用 `monkeypatch` 关闭 `expansion._concurrent_issue` 并恢复旧截面，分别验证三次错误起报都被剔除。另有测试验证正常同发排除及两次圣诞假期推迟起报后的有效配对。

每个来源都经生产 `Feeds.fetch` 解析。复算根据 `archive.datasets[adapter].feed` 恢复身份、历史和时钟，核对每份证据编号、版本、摘要及请求顺序。TOP500 目录和图表各自的复查时间与服务器时间必须和对应回执一致。GitHub 检查分页容量、首页复查以及请求计数是否足以覆盖全部已存回执。

事件样本保存生产输入投影 `history`，再从原始记录独立检查截止前可见的日期集合。FDIC 使用同日最早处理时间，不能按记录数截取简单前缀。数值样本从 `history_slice` 左闭右开取值，目标必须紧接最后一个输入。逐条核对实际输入时间、样本和事件标识、`history_sha256`、`features_sha256`、`rule_sha256` 与归档判定。除同批发布直接排除的窗口外，以保存的 `features` 和 `cutoff_at` 再调 `engines.predict`，进口量另传 `available_at`，两臂完整记录或拒答必须一致。实际获取时间在 `archive_fetched_at`。指纹可以发现文件损坏，无法证明当年曾经取得这些快照，也不能防止所有副本同时被替换。

## 2026 年 12 月 27 日归档结果

1,356 个候选窗口中，1,347 个可判定。两臂配对 1,276 个，另有 71 次拒答，其中 47 次缺少可比间隔或历史事件，24 次风险集不足。余下 8 个监管窗口待收录、1 个库存窗口时间排除。早期 752 个窗口中有 680 对，跨界 15 个窗口有 15 对，留出期 589 个窗口中有 581 对。以上总数只用于核账。

同一窗口的两臂通过 `replay.summarize` 比较。事件题用恒定风险率基线与 Kaplan–Meier 专业方法，数值题用历史绝对变化分布与季节变化方法，TOP500 周期为 2，库存和进口量周期为 52。Brier 越低越好，增益为基线减专业，先用未舍入值计算。固定 50% 预测每题 Brier 为 0.25。`gain_vs_half` 是专业方法相对这个对照的增益。只有服务分数才对已判定的拒答用 0.5 代算。`pending` 和 `excluded` 不参与任一分数。

### 全期

| 系列 | 归档行 | 配对 / 窗口 | 拒答 | 跨界 | 基线 Brier | 专业 Brier | 增益 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| DuckDB | 60 | 71 / 80 | 9 | 1 | 0.25335 | 0.24964 | +0.00371 |
| Rust | 76 | 93 / 101 | 8 | 1 | 0.25655 | 0.17505 | +0.08150 |
| ONNX Runtime | 80 | 87 / 97 | 10 | 1 | 0.25357 | 0.24056 | +0.01301 |
| Grafana Loki | 132 | 171 / 196 | 25 | 1 | 0.22523 | 0.25359 | −0.02836 |
| scikit-learn | 45 | 61 / 80 | 19 | 1 | 0.25678 | 0.24044 | +0.01634 |
| FDA PMA | 428 | 256 / 260 | 0 | 4 | 0.23066 | 0.22941 | +0.00124 |
| FDIC 合并 | 253 | 256 / 260 | 0 | 5 | 0.24929 | 0.25431 | −0.00501 |
| 原油库存 | 314 | 209 / 210 | 0 | 1 | 0.25407 | 0.27876 | −0.02469 |
| TOP500 | 68 | 20 / 20 | 0 | 0 | 0.33785 | 0.43850 | −0.10065 |
| 原油进口 | 156 | 52 / 52 | 0 | 0 | 0.25210 | 0.33320 | −0.08110 |

### 留出期

| 系列 | 配对 / 窗口 | 事件簇 | 基线 Brier | 专业 Brier | 增益 | 季度分块 95% 区间 | 仅新簇配对 / 增益 |
| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: |
| DuckDB | 35 / 35 | 25 | 0.25314 | 0.22896 | +0.02418 | [−0.01121, +0.06319] | 34 / +0.01935 |
| Rust | 51 / 51 | 33 | 0.24955 | 0.16971 | +0.07983 | [+0.02324, +0.12677] | 51 / +0.07983 |
| ONNX Runtime | 35 / 35 | 26 | 0.24925 | 0.24159 | +0.00766 | [−0.01567, +0.02880] | 34 / +0.00206 |
| Grafana Loki | 77 / 77 | 44 | 0.26855 | 0.31386 | −0.04532 | [−0.06565, −0.02660] | 75 / −0.04445 |
| scikit-learn | 24 / 24 | 13 | 0.26623 | 0.23286 | +0.03337 | [+0.00315, +0.06602] | 23 / +0.03184 |
| FDA PMA | 73 / 77 | 52 | 0.20614 | 0.20250 | +0.00364 | [+0.00214, +0.00528] | 72 / +0.00361 |
| FDIC 合并 | 73 / 77 | 38 | 0.24723 | 0.24687 | +0.00036 | [−0.00482, +0.00538] | 72 / +0.00082 |
| 原油库存 | 155 / 155 | 155 | 0.25245 | 0.27671 | −0.02427 | [−0.06214, +0.01536] | 155 / −0.02427 |
| TOP500 | 6 / 6 | 6 | 0.45544 | 0.32250 | +0.13294 | 仅 6 个季度 | 6 / +0.13294 |
| 原油进口 | 52 / 52 | 52 | 0.25210 | 0.33320 | −0.08110 | 仅 5 个季度 | 52 / −0.08110 |

Rust 在 51 对上有较大的正增益，Loki 在 77 对上方向相反。TOP500 的留出增益虽高，两臂仍差于 0.25，且全期方向相反。FDIC 的差距很小。只看新事件簇时还剩 574 对，各系列方向未改变。

同一等待周期可有多个窗口。按每个事件簇首次配对所在的自然季度分块，固定种子 0 重采样 5,000 次，不足 8 个季度时不出区间。区间用于描述波动，未校正多重比较。各系列 `early`、`full`、`holdout`、`holdout_new_events` 均附覆盖率、对数损失、校准、服务分数、事件簇等权增益和按年结果。未将不同指标、同源周报或长短差异显著的窗口混算成一个分数。

## 离线测试

```powershell
$env:TEMP = $env:TMP = $env:TMPDIR = (Resolve-Path -LiteralPath .pytest_cache).Path
$base = Join-Path $env:TEMP ("offline-replay-" + [Guid]::NewGuid().ToString("N"))
if (Test-Path -LiteralPath $base) { throw "临时目录已存在" }
.\.venv\Scripts\python.exe -X utf8 -B -m pytest --disable-plugin-autoload -p no:cacheprovider --confcutdir=tests/nextgen --basetemp $base -q tests/nextgen/test_replay.py tests/nextgen/test_additional_replay.py tests/nextgen/test_engines_replay.py
```

测试用临时 SQLite 和内存 HTTP 响应，覆盖两套回放、迟录与拒答、发布日错位、请求预算和限流、断点复用、源码漂移、归档篡改以及只读复算。不会改动生产面板或本地真实归档。另可交叉检查 `test_science_review.py` 中的 `test_supplemental_imports_replay_requires_a_coherent_publication_receipt` 和 `test_crude_inventory_replay_and_supplement_agree_on_pre_release_inputs`。
