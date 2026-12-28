# ForecastBench 历史回放与核验

2026 年 12 月 27 日在 Windows 本地完成首次五期回放。**4,327 个共同评分目标，1,088 个近似事件簇。** 本次未对外提交，也未使用 Foresight 当年的预测记录。此处验证公开预测的数据管线和可移植的集成步骤。不能据此宣称生产 Agent 已经优于市场或取得官方榜单成绩。

## 在项目根目录运行

```powershell
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.benchmark
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.benchmark --verify
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.benchmark --offline
```

- 默认命令先校验本地缓存，缺失时通过官方 HTTPS GET 获取。无须 API 密钥、数据库或云存储权限。首次获取约 115 MB，受匿名 GitHub 限流和官方镜像可用性影响。默认回放固定 5 个历史期次，不随当前日期滚动。
- `--verify` 只读检查默认报告、原件摘要、逐题明细和重算的评分。`--verify <run_id>` 检查指定运行。`--offline` 从本地原件重新展开、匹配和计算，环境变量 `FORESIGHT_OFFLINE=1` 同样禁网。
- `--repair` 重新获取缺失或校验失败的缓存。`--refresh` 重新获取可变的官方预测包。校验失败不会发布新的默认报告。官方新包可能不再包含旧行，保留原件和整份运行目录才能精确复算旧快照。
- `--round YYYY-MM-DD` 可重复指定，`--as-of YYYY-MM-DD` 是 UTC 评分日，需为已过去的完整日期。默认取 2026-12-26。任一期若缺少三种固定版本或所需训练快照，显式报错，不会换模型、换日期或缩减期数。
- `--sample N` 从全体题面展开的清单中按 `sha256("fb-v2/" + uid)` 排序取前 N 条，再读真值。未决题也在分母里。两份旧脚本 `scripts/backtest.py` 和 `scripts/compare_backtest.py` 共用新入口，兼容 `--sample`，只接受旧的 `--db :memory:`，均不打开数据库、不调用付费推理、不写旧报告。
- 成功退出码为 0，运行故障为 1，零配对为 2 并输出 `status=no_sample`，参数解析错误也可能由 argparse 返回 2。正常运行的标准输出是 UTF-8 JSON，故障信息写标准错误。样本为空时分数为 `null`，不能把它当作零分。

精确回放已缓存的 2026 年 12 月 26 日预测包，以及验证更早的评分日，可分别运行以下命令。

```powershell
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.benchmark --offline --archive-sha256 e75ded7545df0a702cb1512903f4299afb7c6a62aa60ecf055066b72cf413127
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.benchmark --round 2026-07-05 --as-of 2026-08-30
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.benchmark --offline --sample 50
```

## 读取结果

Python 函数为 `predictor.nextgen.benchmark.run_benchmark(...)`，返回与标准输出相同的字典。只读核验入口为 `verify_report(root=Path("data/benchmark_v2"), run_id=None)`。集成时读取 `data/benchmark_v2/summary.json`，检查 `schema_version == 2`、`status == "ok"`、`n > 0`、`cohort == "replay"` 和 `as_of`。失败或自定义抽样不覆盖默认结果，调用方应同时检查本次进程退出码。运行结果和原件都在被 Git 忽略的本地数据目录。

| 字段 | 含义 |
|---|---|
| `roster` / `eligible` / `n` | 展开后的目标总数 / 有明确官方二元标签的目标 / 三个模型都实际作答的共同目标 |
| `resolution_rate` / `coverage` | `eligible / roster` 和 `n / eligible`，空分母为 null |
| `n_events` | 共同目标对应的近似事件簇数，不能按 4,327 个独立事件推断 |
| `arms[name]` | 公共交集上的 Brier、自然对数 Log Loss、十分箱校准曲线、可靠性、分辨率、不确定性和分箱残差 |
| `comparisons[name]` | 以 `classic_replay` 为被测臂，与指定对照在同一目标上配对。比较市场和官方 Naive 时各取适用子集 |
| `official_comparisons[model][reference]` | 在共同样本内直接比较官方模型与基线、市场，避免从不同分母相减 |
| `answered_and_service[name]` | 在该臂适用的全部已决目标上报告实际作答成绩、覆盖率和缺答按 0.5 替代后的 `service` 成绩 |
| `by_round` / `by_source` / `by_horizon` | 按预测日、题源、目标期限分组，显示各自的分母和同题 Brier |
| `exclusions` / `limitations` | 分类计数及解读限制。一条记录可在多个模型上分别被排除，勿跨臂相加 |
| `manifest` / `rows` / `report` | 相对 `data/benchmark_v2/` 的运行清单、JSONL 明细和报告路径 |
| `can_claim` / `strict_blind` / `production` | 均为 false。历史模型成本和主动拒答率未知，用 null 表示，本次付费调用为 0 |

完整默认运行才发布顶层报告。每次运行都在 `runs/<run_id>/` 保留独立快照。清单含当期及评分 Git 提交、训练审计、源 URL、获取时间、文件大小和 SHA-256。预测包另记所选 20 个成员摘要，采用精确路径读取，不解包到文件系统。原件位于 `raw/<sha256>`，下载引用位于 `raw/refs/`。跨机器迁移需复制整个 `data/benchmark_v2/` 或保留 `raw/` 与所需 `runs/` 和顶层报告。不改动 `data/fb_seed`、旧版 n=0 报告、生产库或调度。重新联网获取时获取时间可能改变，因此跨环境对比优先检查 `rows_sha256`、协议和原件摘要。

同来源、同题号的市场若在所选目标中出现相互矛盾的跨期真值或结算日期，将中止发布并提示复核。数据题即使题号相同，随基准日与目标日变化，结果也可不同。

## 数据和时间边界

1. 旧逻辑只读最新题集，其中通常没有逐题答案。历史说明中“逐题答案不公开”的判断现已失效。[官方数据页](https://www.forecastbench.org/datasets/) 列出 Git 版本化的题面、真值和可单独下载的处理后预测包。GitHub raw 有时只返回 latest 符号链接的文件名，Contents 解引用还可能截断。读取最新题面时只允许跟随同仓库的固定日期文件名。历史评分从不使用 latest 或本地旧 seed 兜底。
2. 通过 [GitHub 提交记录](https://docs.github.com/en/rest/commits/commits) 的 `until` 锁定每个预测日 UTC 结束前的最后一次提交，复核提交时间，再按完整 SHA 从 [官方仓库](https://github.com/forecastingresearch/forecastbench-datasets) 获取 `datasets/question_sets/<日期>-llm.json` 和训练用真值。raw 与 [Contents API](https://docs.github.com/en/rest/repos/contents) 只在同一版本间切换。题面冻结时间、预测日和实际揭晓日是不同字段。
3. 清单由当期题集预先生成。数据题只纳入题面列出的第 7、30、90 个日历日，市场题每期每来源每题一个结算目标，结算日不参与预测特征。排除组合题、重复键、错误时间、缺少题干、异常计划和当期截止前已关闭的市场。
4. 统计基线每期分别取此前 112、140 天的两期，在**本次预测截止日的 Git 版本**读取旧题与旧真值。只取结算日严格早于本次预测日的二元标签，剔除与本期重叠的近似事件。按题源及预先约定期限分组，市场不以事后揭晓日分组。簇内先平均，再按各簇等权做 Beta(1,1) 平滑。无历史时返回 0.5 并记录 `base_rate_events=0`。短训练窗、类别组成变化和选择性揭晓都可能削弱这条简单基线。
5. 本期真值来自评分日对应的 `datasets/resolution_sets/<日期>_resolution_set.json`。按题集、预测日、来源、原始题号、目标日匹配。官方 `resolved` 必须是布尔 true，`resolved_to` 必须是数值 0 或 1，结算日必须严格晚于预测日且不晚于评分版本日期。缺失、未决、重复、非二元、跨期或冲突记录均不会被当成否定答案。市场题另校验实际结算日，未决报价即使为 0 或 1 也不算真值。
6. 从 [官方 processed 预测包](https://www.forecastbench.org/assets/data/processed-forecast-sets/processed_forecast_sets.tar.gz) 读取三种固定版本的历史预测及官方 Naive。复核组织、模型、变体、期次、日期、题源、题号及标签。包中的标签仅用于否决冲突，禁止补入缺失的独立真值。只接受 `imputed=false` 且概率有限、位于 [0,1] 的预测。市场前一日对照读取各文件中的 `market_value_on_due_date_minus_one`，遇到不一致则排除。题面冻结报价来自 `freeze_datetime_value`。
7. `median` 直接调用项目经典 `ensemble`，含原有 [0.01,0.99] 限制。`classic_replay` 再调用与经典生产管线相同的 `extremize(alpha=0.2)`。输入换成官方三种公开模型，未运行本地研究、搜索、专业引擎或校准器，也没有当年模型的独立隔离证明。没有为历史题补造生成时间、新闻证据或提交记录。
8. 原始 Brier 按目标等权。Log Loss 对真实类别概率使用 1e-9 下限。配对增益为对照 Brier 减被测 Brier，正值有利于被测臂。Brier Skill 为 1 减被测与对照 Brier 之比，对照为零则为 null。聚类结果 `clustered.gain` 先对同簇增益求平均，再给各簇相同权重，可能与逐题增益方向不同。共享 `nextgen.metrics.clustered_test` 计算探索性 95% 区间和单侧零增益检验，方法参考 [Choe 与 Ramdas](https://arxiv.org/abs/2110.00115)。v2.1 按稳定合约编号、标的、地区、人物、合约系列及去数字题面的传递关联聚类。跨期别名仅用于聚类统计，不提供给此前的训练或预测。聚类属于近似方法，相关市场可能被分开，不同命题也可能误合并。未作多重比较调整，不能把回放检验用作生产晋升依据。

## 本次真实结果

默认五期从 2026-07-05 起连续每两周一期，固定到 2026-08-30，覆盖同一组官方模型和 90 日目标。共 2,500 条题面，展开 4,988 个目标。其中 466 个明确未决、178 个没有匹配标签，剩余 4,344 个可评分。GPT-5 nano 有 17 条官方插补，三模型交集为 4,327 条，覆盖可评分目标的 99.6087%。公开归档没有可靠的主动拒答原因。

| 项目 | 同题 Brier | 同题 Log Loss |
|---|---:|---:|
| 固定 0.5 | 0.250000 | 0.693147 |
| 滚动基准率 | 0.213773 | 0.615161 |
| 官方 gpt-5-mini-2025-08-07 | 0.161851 | 0.476901 |
| 官方 gpt-5-nano-2025-08-07 | 0.188848 | 0.603064 |
| 官方 gpt-5.4-2026-03-05 | 0.163845 | 0.480777 |
| 三模型中位数 | 0.160410 | 0.469418 |
| 经典集成加外推 | 0.162164 | 0.486399 |

经典回放对统计基线的逐目标 Brier Skill 为 0.241417，簇等权增益 0.055827，探索性区间 [0.028020, 0.083634]。与 GPT-5 mini、GPT-5.4 或单纯中位数相比，簇等权增益区间都跨零。把缺答按 0.5 计入全部 4,344 个可评分目标后，经典回放 Brier 为 0.162508。

| 目标子集 | 共同目标 | 经典回放 Brier | 对照 Brier |
|---|---:|---:|---:|
| 数据题 7 天 | 1,210 | 0.169014 | 滚动基准率 0.202158 |
| 数据题 30 天 | 1,217 | 0.180514 | 滚动基准率 0.209869 |
| 数据题 90 天 | 1,219 | 0.148026 | 滚动基准率 0.218486 |
| 数据题合计 | 3,646 | 0.165835 | 官方 Naive 0.272803 |
| 市场题 | 681 | 0.142511 | 冻结报价 0.122808，前一日报价 0.112699 |

**市场子集的点估计落后于两种市场对照。** 对前一日市场的簇等权增益区间为 [-0.077013, 0.015863]。前一日与冻结日报价都不能证明逐秒同步，官方模型变体 `zero-shot-with-freeze-values` 可见冻结值。官方 Naive 在这 681 条市场记录上全部标为插补，故只比较其数据题。各组只包含当时已决且现在仍有可核验归档的目标，存在选择偏差。官方市场结算和修订后的数据标签不能替代生产协议独立核验的首次公布真值。

### 核验锚点

2026-12-27 离线重新展开 4,988 行，其中 644 行暂无可用标签，4,344 行可计分，17 行缺少完整配对。两次独立进程分别执行 `--offline` 和 `--verify`，输出字节相同。另用 `scripts/verify_offline_scores.py` 独立核算了 9 项同题比较。冻结日报价的 681 个配对目标来自 425 个近似事件簇，簇等权增益为 −0.020593，区间 [−0.064438, 0.023251]。这项比较和前一日市场比较使用不同的时点。

- 评分版本为 [2d0276eae618d0cbe480b21c4750cf8762e9e928](https://github.com/forecastingresearch/forecastbench-datasets/tree/2d0276eae618d0cbe480b21c4750cf8762e9e928)，提交时间 2026-12-26T08:53:27Z。公开预测包 Last-Modified 为 2026-12-26T08:48:07Z，95,189,761 字节。
- 运行 `eb215334b60859c037921b08`。逐题文件 SHA-256 为 `14c56b78716bc0628e6515a0cfb44d70b0d98e885e06c9de17a2815425e745cd`。独立从 37 项来源重建交集，并以标准库重新计算公开模型、集成、Naive 和市场的同题 Brier，逐项一致。
- 将 2026-07-05 一期的评分日提前到 2026-08-30，可评分 561、配对 557、90 日目标配对 0。到默认评分日同一期配对 854。处理后模型包是后下载的归档，旧评分日只约束真值版本，不能证明模型文件在该日已公开。
- 本地破坏独立副本的一份 2026-07-05 真值原件，离线校验拒绝，联网修复后逐题摘要完全一致。两份兼容脚本分别抽取 50 条，配对均为 45，默认报告未被改写。

来源为 Forecasting Research Institute 的 [ForecastBench 数据集](https://github.com/forecastingresearch/forecastbench-datasets)，数据许可 [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/)。上述筛选、匹配、派生基准率和统计由本项目完成，派生数据沿用该许可。研究背景见 [Karger 等，ICLR 2025](https://arxiv.org/abs/2409.19839)。本地结果使用原始二元评分，不复刻官方难度调整排名。
