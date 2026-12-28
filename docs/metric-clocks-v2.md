# 前瞻评测的七天资格与同题配对

适用范围为 [metrics.py](../src/predictor/nextgen/metrics.py) 的内存评测。依据[原登记口径](science-v2.md#分母样本外和费用)和[独立审计反例](science-audit-v2.md)复核。题单、比较方向、替代概率、检验号、统计界和部署门槛保持原值。以下数字均来自离线合成样本。

## 先锁定签发，再核对公开时钟

1. 在 `min(as_of, test_at)` 截断。按原题单、队列和登记日历取题。只有原定截止晚于检验日、登记到原定截止不足相应提前量的题分别计入 `due_after_test`、`too_short`。未核验题保留在 `eligible` 并计入 `pending`。
2. 令 **K** 为同一事件截至本窗仍有效的核验所对应的最早公开时刻。线上各队列共享，回放单列。核验时刻决定记录何时能用于复算，公开时刻决定提前量。缺少公开时刻时沿用核验时刻。没有核验时刻的记录不参与取最小值。另记 **E** 为曾经核验的最早暴露时刻，含后来撤销的关联题。撤销的记录只证明历史暴露，不能单独缩短有效答案的提前量。
3. 按原日历固定截面 `T = closes_at − 7 天`，按既有版本、盲测和冻结组顺序选定签发。保留本题提前揭晓规则。若本题结果早于 T，服务用替代值。恰在 T 公开只描述此前已发且满足提前量的答案。两种情况都阻止该批声明。
4. 对已选的每一臂分别检查 `issued_at + 7 天 ≤ min(原截止, 本题首次可知, K)`。恰满七天合格，少一微秒即否决。信息截止和登记时刻不能代替实际签发。K 不移动 T，不能按 K 回选旧组。其余截面沿用各自的提前量，首次和最终截面只作描述。

原日历合格且真值可评分的题始终进入 `service`。无有效答案时用登记的 `fallback`。不合格答案不进 `answered` 或 `oos`。若 E 早于或等于登记或所选任一侧签发时刻，该截面的整个事件退出样本外统计，包含领域和滚动分层。其他截面独立选取。E 不能让已见信息恢复为样本外，K 仍对两侧各自执行完整七天检查。

## 同题、同组、同信息截止

- 普通臂须同时签发。没有可选概率且仅有拒答和非终态尝试时，首次截面绑定首次拒答，其他截面绑定末次拒答。失败或延期不改变已选拒答的完成时刻、冻结组或对照，成本依旧按原截面归集。
- 实际配对 `paired` 要求两侧都有合格概率。服务配对 `service_paired` 允许登记替代与真实对照比较。完全缺失被测臂时，保留原有的非市场对照路径。对照缺失或不合格时不补造概率。
- 显式双时钟的报价须在独立冻结后 300 秒以内签发，报价自身仍须满足提前量。报价晚到只取消配对，已合格的独立预测照计。旧内存接口的对齐标记不证明真实报价读取顺序。

## 复算接口与审计字段

`evaluate` 允许直接传完整题表。跨队列账本应按检验窗口提供两张 `dict[str, datetime]`，先过滤核验和撤销时刻，再分别取事件最早公开时间。所有时间均为 UTC。

- `prior_events` 提供 E，含历史暴露。`verified_events` 提供 K，排除本窗已撤销的核验。两者分别与输入题表中的对应时钟合并。已撤销的首次公开之后若还有另一条有效核验，仍须检查它的七天提前量。
- 仅提供 `prior_events` 的旧调用保留单时钟语义，所传事件按合并后的最早时刻同时检查提前量和历史暴露。一张表无法还原撤销状态。显式传空的 `verified_events={}` 表示外部没有仍有效的核验，输入题表里的有效核验仍然生效。

`Question.on_time(issued, lead, event_known_at=None)` 可接收 K。`timing_sensitivity(..., prior_events=None)` 可接收同一窗口的事件时钟。统计时先在事件内平均配对增益，再按事件首公开的 UTC 日聚类。计划截止日仍按同事件最晚原定截止日聚类。原部署审查只行使否决权。

| `primary_rows` 字段 | 含义 |
| --- | --- |
| `issued_at`、`reference_issued_at` | 保留原含义，只列实际计分的两侧签发 |
| `selected_issued_at`、`selected_reference_issued_at` | 时间否决前选中的被测臂终态和对照时刻，含明确拒答，缺失为 `null` |
| `event_known_at` | 本窗合并后的 K |
| `event_exposed_at` | 本窗合并后的 E，检查同事件样本外资格 |
| `timing_vetoes` | 选中后未通过时间检查的臂名。版本、盲测或不同组等其他原因不在此列 |

## 可复核的离线反例

| 条件 | 预期观测 |
| --- | --- |
| 300 题中一题距同事件首次公开差一秒 | 服务分母 300，实际回答和样本外各 299，服务 Brier 为 0.0407，禁止声明 |
| 独立签发恰满七天，同组报价晚一秒 | 独立回答 1，市场配对 0 |
| 两题中一题明确拒答后再延期 | 前后服务配对数均为 2，增益均为 −0.07875 |
| 300 个事件共享 50 个首公开日 | 计划截止日 300 组，公开日 50 组，公开日区间下界约 −0.12826，触发原否决项 |
| 下一窗才核验的跨题记录 | 已闭年度的样本外样本数仍为 2，Brier 仍为 0.41。依赖账本层按期提供时钟 |

两条原始安全用例区分撤销后仍可证明的历史暴露与当前有效的提前量依据。

- [test_science_safety.py 第 200 行](../tests/nextgen/test_science_safety.py#L200) 的 `user-delay2-1` 在签发后一微秒公开，后来撤销。签发时未暴露，仍有效的核验满足提前量，服务和样本外各 1。若关联信息早一微秒或同时公开，样本外为 0。
- [同文件第 357 行](../tests/nextgen/test_science_safety.py#L357) 的关联题在第 97 天公开，核验于第 99 天撤销，第 100 天才签发本题。本题有效核验仍满足七天，服务分母及回答各 4。已见过关联信息，样本外为 3。

在仓库根目录运行以下命令可复核本模块与审计中六个相关用例。每次执行使用新的临时目录。

```powershell
$root = (Resolve-Path -LiteralPath .pytest_cache).Path
$env:TEMP = $root
$env:TMP = $root
$env:TMPDIR = $root
$env:PYTHONPATH = (Resolve-Path -LiteralPath src).Path
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
$env:PYTEST_ADDOPTS = ''
$base = Join-Path $root ('metric-clocks-' + [Guid]::NewGuid().ToString('N'))
if (Test-Path -LiteralPath $base) { throw 'basetemp already exists' }
& ./.venv/Scripts/python.exe -X utf8 -B -W error -m pytest --noconftest -p no:cacheprovider `
    -o addopts= --basetemp $base -q -W error --tb=short `
    tests/nextgen/test_metrics.py tests/nextgen/test_metric_clocks_final.py `
    tests/nextgen/test_science_final_audit.py `
    -k 'test_metrics or test_metric_clocks_final or one_second_changes or quote_arrives or deferral_after_refusal or public_day_veto or annual_oos or calendar_and_registration'
```

### 简单来说

七天按每一臂的实际签发时间计算。少一秒也要保留原题和替代分，延期不能更换拒答时的对照，已关闭的年度只使用当时能核验的公开记录。
