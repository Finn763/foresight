# 正式实验授权、撤销与逐窗监测复核

2026-12-27 · [原审计](science-audit-v2.md) · [原始反例](../tests/nextgen/test_science_final_audit.py) · [补充回归](../tests/nextgen/test_governance_final.py)

## 结论与边界

这次只修正正式实验的证据读取和授权路径。修复前独立运行原审计中的 10 项相关检查，8 项失败，恰满七天和年度登记分母两项对照通过。修复后这 10 项全部通过。结果只来自合成时钟、内存 SQLite 和新建的临时测试账本，不证明任何真实预测优势。

保留已登记计划、候选变换、检验编号、检验期、事件数和增益门槛、错误预算、监测边界、服务替代概率及正式计分公式。没有回填或改写原始归因、决策、冻结组和真值。没有访问生产账本或真实模型，也没有验证 PostgreSQL、在线调度、部署和真实市场收据。

最终用 `-W error` 运行下方清单，**259 项全部通过**，耗时 221.41 秒。包括原审计全部 18 项、新增的 26 项治理回归、旧版撤销边界、归因幂等、部署审查及同题对照。另用全新临时目录单跑 `test_grounding.py::test_receipt_audit_uses_actual_request_before_treating_a_study_as_reproducible`，6 项全部通过，确认非面板零样本收据仍按 `panel_only=False` 核验。两个独立批次合计 265 项。三个改动的 Python 文件通过 Ruff 检查和格式检查。

## 修正内容

| 路径 | 核验方式 | 离线反例 |
| --- | --- | --- |
| 签发时钟 | 先按登记日历、版本和盲测流锁定冻结组，再检查实际签发严格早于结果，且签发加登记提前量不晚于本题截止、本题首次可知和跨队列事件首次可知三者的最早值。保留原有提前揭晓否决，不回找旧答案。 | 恰满七天保留，少一微秒否决。只剩两个合格支持事件时不登记。 |
| 归因 | 短期检查保留真实 `freeze_id`，标为 `insufficient_lead`，损失为空且不得训练。没有七天截面时只保留实际签发凭据。重读以原组复核。 | 已签发、早揭晓、再次演化后仍只有同一份归因。旧 `data_missing` 只在看板解释，不改原行。 |
| 正式对照 | 冻结与读回都核对四臂、题号、签发、信息截止、盲测、版本和当时的授权链。验证要求前任复算值、封存的前任概率、同组正式概率完全一致。存在校准臂时再核对其方法和概率。 | 原始臂 0.2、正式臂 0.8、候选 0.44 的错误对照不得写入或晋升。相邻浮点值也不能通过验证。 |
| 撤销及依赖 | 按领域和队列沿真实前任链复核原始支持组、核验、正式配对和历史证据摘要。读取授权立即失效，看板暂停显示相关增益和经验，演化只追加一次终止或回退。 | 上游撤销后两项策略一起回退。仅后继证据损坏时保留前任及其持续监测记录。 |
| 年度报告 | 同一事务内按各自的 `min(查询时刻, 检验日)` 重建题单、核验、排除和收据。年度成绩取历史快照，当前服务仍反映撤销。声明需要检验日和当前均通过。 | 另一队列次日才核验的旧信息不会把已闭窗的 2 个样本外事件、Brier 0.41 改为 1 个、0.01。 |
| 监测补跑 | 每个已关闭的左开右闭窗口按该窗口右端重放，再按当前时点复查。统计中的 `checked_at` 是窗口时钟，新增决定的 `at` 是实际执行时间。 | 首窗结束后一微秒撤销标签、整组、盲测资格或核验更早公开，分别在第 92 天与第 180 天补跑，回退原因、题号、已用窗口及证据与逐窗运行一致。 |

### 两种事件时钟

`science._load` 在原有 `prior_events: dict[str, datetime]` 之外，同步生成 `verified_events`。前者保留截至窗口已核验过的暴露，包括后来撤销的关联题。后者只取当时仍有效的首次公开时刻。两者均隔离回放，均不把其他队列的题加入分母。调用并行版 `metrics.evaluate` 时传入两张表，`timing_sensitivity` 使用当期有效的事件首公开时刻。

已撤销的关联题不能单独改变实际回答的服务计分。若签发时信息已公开，历史暴露仍使该簇退出样本外。对于策略授权，保留对历史暴露的安全否决。即使撤销后的描述性统计有 300 个事件，也不能借此恢复不满足提前量的授权。已登记的实验在核验时间、排除时点和签发时点分别接受检查。

### 晋升后的影子对照

已晋升策略持续监测登记时冻结的两种变换。后继接管后，同组正式概率由当时的真实现役解释，不能强制等于早期实验的原前任。只有无校准臂、尚无后继接管的旧监测组，兼容原对照直接签发或十进制记录与复算值相邻一个浮点值的情况。该兼容处理不能用于任何晋升检验，也不改动冻结概率和统计公式。

## 复现

在仓库根目录运行下列 PowerShell。各轮使用从未存在过的基目录，保留已有缓存和所有原断言。清单包含并行修改后的评测、影子和消融实现，结果反映共同工作区的组合状态。

```powershell
$root = (Resolve-Path -LiteralPath '.pytest_cache').Path
$env:TEMP = $root
$env:TMP = $root
$env:TMPDIR = $root
$env:PYTHONPATH = (Resolve-Path -LiteralPath 'src').Path
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$env:PYTEST_ADDOPTS = ''
$env:PYTHONWARNINGS = 'error'
$base = Join-Path $root ('governance-final-' + [Guid]::NewGuid().ToString('N'))
if (Test-Path -LiteralPath $base) { throw 'basetemp already exists' }
$cases = @(
    'tests/nextgen/test_science.py'
    'tests/nextgen/test_science_safety.py'
    'tests/nextgen/test_evolution.py'
    'tests/nextgen/test_release_gate.py'
    'tests/nextgen/test_science_review.py::test_cutoff_cannot_silently_adopt_a_strategy_promoted_after_research'
    'tests/nextgen/test_science_review.py::test_revoked_monitoring_labels_cannot_keep_contributing_to_cumulative_gain'
    'tests/nextgen/test_science_review.py::test_experiment_rechecks_event_overlap_after_registration'
    'tests/nextgen/test_reliability_review.py::test_verified_attribution_is_bound_to_the_frozen_forecast_and_idempotent'
    'tests/nextgen/test_attribution_horizon.py'
    'tests/nextgen/test_governance_final.py'
    'tests/nextgen/test_science_final_audit.py'
    'tests/nextgen/test_metrics.py'
    'tests/nextgen/test_metric_clocks_final.py'
    'tests/nextgen/test_science_review.py::test_retroactive_withdrawal_cannot_replace_the_last_blind_answer_with_an_older_one'
    'tests/nextgen/test_science_review.py::test_zero_shot_receipt_checks_system_message_and_the_contract'
    'tests/nextgen/test_science_review.py::test_market_target_is_not_counted_as_two_annual_replicates_during_rollover'
    'tests/nextgen/test_science_review.py::test_withdrawn_blind_origin_cannot_leave_a_dependent_hypothesis_in_the_test_set'
    'tests/nextgen/test_science_review.py::test_realized_event_time_cannot_select_the_winning_update_for_a_formal_claim'
    'tests/nextgen/test_science_review.py::test_market_pair_excludes_reverse_order_and_late_quotes_even_with_same_group'
    'tests/nextgen/test_science_review.py::test_shared_shock_diagnostic_counts_one_revelation_day_for_300_synchronous_contracts'
)
& ./.venv/Scripts/python.exe -X utf8 -B -W error -m pytest --noconftest -p no:cacheprovider `
    -o addopts= --basetemp $base -W error -q -r fE --tb=short @cases
if ($LASTEXITCODE) { throw 'governance tests failed' }
$base = Join-Path $root ('governance-final-' + [Guid]::NewGuid().ToString('N'))
if (Test-Path -LiteralPath $base) { throw 'basetemp already exists' }
& ./.venv/Scripts/python.exe -X utf8 -B -W error -m pytest --noconftest -p no:cacheprovider `
    -o addopts= --basetemp $base -W error -q -r fE --tb=short `
    tests/nextgen/test_grounding.py::test_receipt_audit_uses_actual_request_before_treating_a_study_as_reproducible
```

原审计文件 SHA-256 前 12 位为 `2EF373720C98`，原安全测试为 `595CB39A8165`，修改前后相同。

### 简单来说

要看真正签发的概率和时刻。迟到材料可以让今天的授权失效，不能把过去一个窗口的成绩重算成另一组数据。

## 2026 年 12 月 27 日跨年生命周期复核

单次晋升通过后还要检查下一轮为何能开始。独立复审首先重现四个错误。修复后 16 项跨年断言与 109 项相关回归通过，两组有重叠。

1. 某种校准策略在运作时预测，揭晓发生在该策略撤销以后。保留原归因，不能把失误归给恢复后的策略。新候选须核对签发当时的策略收据和真实启用边界。
2. 同一方法重新登记时，曾经公开又撤销的事件仍须保留为已接触事件。该事件不再支持候选，也不能作为未来样本外观测。
3. 验证窗口开始以前已经从验证中剔除的训练事件若不属于候选支持事件，其后续争议不能撤销无关的留出验证。支持事件或范围内观测引发的争议仍然有否决权。
4. 新策略失去授权到下一次演化任务写回退记录之间，前任策略的有效监测配对须按实际授权时点重建。立即处理与延迟处理得到相同配对。

独立 PostgreSQL 演练在隔离库中先达到 300 个合成留出事件，再撤销依据、自动回退并重登，保留 306 个已知事件的排除范围。生产账本不包含这次演练，没有因此产生正式策略变更。

## 2026 年 12 月 28 日年度窗口复核

独立复审先复现三种跨期错误。以合成账本为例，次年收到迟到结果后，合并视图中的平均改善从 +0.1514 变为 −0.1220。第一年度的原始封存没有变化。另两例分别是旧年度的活动市场辅助题过早消失，以及相同已揭晓事件再次进入新一年的独立题单。

修正后，每道题按自身检验日截断可见的真值，迟到结果保留在实际结果记录里，不能补充该年度的统计或训练样本。对原有结果的有效撤销仍然生效。独立市场检验按自己的登记和结束时间运行，在首批窗口结束后仍有明确归属。先前已公开的事件即使后来撤销，也不能重新取得新入组的盲测资格。登记后才得知的曝光按原资格规则处理，保留分母。

在合成例中，原配对数保持为 1，改善仍为 +0.1514。三个初测反例、16 个新增边界与相关回归共 49 项通过。三个原反例均已在独立 PostgreSQL 空库重复验证。数字只用于复现跨期错误。真实首年尚未结束。

按题成本另见[费用口径](metering-v2.md)。未决预留仍占预算，不能给出确定的按题人民币金额或单位成本增益。
