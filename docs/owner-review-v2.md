# 独立核验的所有者复核

所有者可以查看原件和收据，在本地转交、追加意见，或要求系统对**完整队列**重新核验。人工文字只进私有账本。复核没有提交真值、选择候选答案、作废、排除、解锁、补预测或按题重试的接口。

## 本机所有者命令

| 命令 | 动作 |
| --- | --- |
| `lab reviews` | 列出独立核验待办和已隔离结果，找到同一条记录的 `question_id` 与 `review_id`。 |
| `lab review <question_id> <review_id>` | 查看该条待办的原始原因、证据、收据与私有操作历史。保留这两个编号，处理后仍可回查。 |
| `lab review-note <question_id> <review_id> [--handoff] [--evidence <id>]` | 从标准输入读取一行注记。`--handoff` 将本次动作记为本地转交。`--evidence` 可重复，每次引用一份本案原件。 |
| `lab recheck-reviews` | 对完整待办队列执行离线复核，返回各案处理结果、恢复和继续隔离的数量。不接受题号、证据选择或人工结论。 |

PowerShell 示例中，`$lab` 指向本机的 lab 命令，`$qid` 和 `$rid` 来自同一条待办，`$e1`、`$e2` 是详情中已核实可引用的证据编号。

```powershell
& $lab reviews
& $lab review $qid $rid
'核对内容' | & $lab review-note $qid $rid
'请核对两份申报表单的接收时刻' | & $lab review-note $qid $rid --handoff --evidence $e1 --evidence $e2
& $lab recheck-reviews
& $lab review $qid $rid
```

注记正文只从标准输入读取，不接受命令行文字参数。示例文字只用于演示。实际涉及私有内容时，可用 `Read-Host | & $lab review-note $qid $rid`，避免在 PowerShell 历史中留下正文。转交不会发送消息，也不影响下一批的核验范围。

## Python 和看板接入

入口位于 `predictor.nextgen.review`。调用者使用已经打开的私有 `Ledger`，沿用现有身份与文件访问控制。模块不读取配置、不初始化数据库、不联系外部服务。只有列表适合接到私有看板，详情及写操作留给本机所有者 CLI。不要把它们注册为模型、Pi、远程写接口或后台任务。

| 调用 | 用途和返回 |
| --- | --- |
| `list_reviews(t: Tx) -> list[dict]` | 在看板自己的只读事务中调用。按原记录时间、编号排序，返回尚无终态的复核和已被排除的结果。 |
| `review_detail(db, qid, review_id) -> dict` | 逐个检查证据原件和收据，给出当前状态、原始原因、私有历史。处理后仍可用原编号查阅。 |
| `add_note(db, qid, review_id, *, note, evidence_ids=(), action="note") -> dict` | 只接受 `note` 和 `handoff`。转交仅留下本地回执，不发送消息。返回 `id, review_id, created_at, reused`。 |
| `recheck_reviews(db) -> dict` | 无筛选参数，一次处理全部在案待办。返回 `verified`、`held` 两个数量及 `items`。 |

```python
from predictor.nextgen import review

with db.tx() as t:
    queue = review.list_reviews(t)

# qid 和 review_id 由所有者在同一条待办上选取。
case = review.review_detail(db, qid, review_id)
receipt = review.add_note(
    db, qid, review_id,
    action="handoff",
    note="请核对原始表单类型与首次接收时刻。",
    evidence_ids=[e["id"] for e in case["evidence"] if e["intact"]],
)

# 独立命令。无论是否注记、转交过，核验范围都一致。
batch = review.recheck_reviews(db)
```

- 列表沿用 `question_id, title, reason, created_at, status`，另有 `review_id, kind, adapter, rule_hash, evidence_ids, resolution_id, category, diagnosis, note_count, handed_off, last_action_at`。按 `review_id` 展示，同题多条待办不要相互覆盖。列表不含意见正文、预测或新判定。旧协议 `carry.list_reviews` 继续单独处理。
- `kind=adjudication` 时编号来自原 `adjudications.id`，`kind=exclusion` 时来自 `exclusions.id`。普通未决题、未受争议的已结题和历史回放不能凭题号新建待办。单独的日历提醒仍走原日历入口，相关题进入复核后这里也会检查改期历史。
- 详情在原记录上增加 `status, evidence, history`。状态以有效终态或持续隔离为准。证据的 `fetched_at` 是该版本首次保存时刻，`checked_at` 是截至待办时最近一次请求的收据时刻，`source_date` 来自来源时钟。`intact` 表示能核对官方结构化原件、摘要和收据。覆盖范围、时序或核验结果需要另外检查。缺件仍能查看并写无引用意见。
- 注记须为 1 至 1000 字的可打印单行文字，不写凭据。引用可省略，只能选本条待办绑定的证据编号。按普通文本转义显示，禁止拼进模型上下文、日志、日报或时间线。意见保存在私有账本及其备份中。
- 相同动作、原待办、规则、文字和证据集合复用回执。新意见另写一条。历史按 `created_at,id` 排序，`action=recheck` 为机器复核。批次各项给出 `question_id, review_id, status, reason, scored`，有回执时另含 `id, created_at, reused`。安全恢复时另给 `resolution_id, evidence`。时钟早于待办时维持隔离，不倒签回执。
- 题号或待办不对应时抛 `KeyError`，错误动作、文字、跨案引用等抛 `ValueError`，不接收的参数由 Python 拒绝。摘要或时钟异常可抛 `InvalidLedger`。写入故障回滚整个事务，不把异常当作成功。

## 何时允许恢复

唯一支持的技术误报是[可靠性复核 R07](reliability-review.md)所记录的 SEC 同一目录不同表单混比。例如，10-Q 在窗口内到达，目标 8-K Item 2.02 没有到达。旧版本只按目录地址查历史，错把 10-Q 当成消失的目标申报。接口不会把“技术误报”这样的人工描述当作证明。

1. 从账本重新查找唯一的旧复核、其告警和时间线。核对题号、原判据摘要、登记协议、建题依据和原截止。旧记录须保留目标证据编号，且能从原异常中精确定位另一份证据。多个判定、已经有真值或作废记录、已被排除、改期后又恢复等均不会取得恢复资格。
2. 离线校验同一 CIK 目录的版本链、留存字节、来源、结构化解析标记、收据摘要、申报编号、表单、项目和接收时刻。目标和对方在窗口结束至原复核之间必须各有唯一可用收据，来源时钟覆盖窗口，顺序足以复现原误报。后续抓取无法补齐当时缺失的收据。
3. 证明两份原件的表单确实不同，旧比较确实会得出不一致。对同一目标检查所有保留的窗口记录，包括原复核之后的版本。逐一比对申报编号，窗口开始前已接收的申报不能改写日期后充当新事件。真实撤回、重新出现、首次时刻变化、相同标签下的原件冲突均继续隔离。证据缺失、格式未知或时序含糊也继续隔离。
4. 仅用原目标的官方证据和原请求时刻运行 `settlement._proof` 与 `rules.resolve`，检查首次可知时刻、跨题约束及关联隔离。另一表单只作为误报排查依据。无完整覆盖和收录等待期的未发生结论不能通过。不会因复核而新增、取消或绕开其他题的排除记录。
5. 只有独立规则返回 `verified` 才追加新判定和唯一结果，核验时刻取本次复核时间。原待办、警报、判据和既往答案完整保留。继续使用正式核验的计分和关联信号逻辑，只计原先已签发且符合资格的预测。漏答、失去资格的预测、已过检验日等仍由原评测协议处理。

所有动作使用现有只追加的 `artifacts` 表，`kind=owner_review`。不改协议、迁移或注册面板。普通 `settle` 即使遇到更晚的未决记录也不越过旧复核。批次在同一写事务中核查、落账和追加回执，不接受调用方传入的 HTTP 客户端、观测、时钟或样本清单。重复执行时，已核验项退出待办，相同隔离结论复用回执。

## 隔离验证

专项用例用临时 SQLite 账本、模拟 SEC HTTP 响应和合成时钟构造新旧记录。覆盖两种方向的误报、原件损坏、真实冲突、关联隔离、日程回退、并发、事务中断、重复提交、签发缺失、旧版元数据以及不可变触发器。

```powershell
$env:TMP=$env:TEMP=$env:TMPDIR=(Resolve-Path .pytest_cache).Path
.venv/Scripts/python.exe -X utf8 -m pytest -W error --basetemp="data/nextgen/test-$([guid]::NewGuid())" tests/nextgen/test_owner_review.py
.venv/Scripts/ruff.exe check src/predictor/nextgen/review.py src/predictor/nextgen/settlement.py tests/nextgen/test_owner_review.py
```
