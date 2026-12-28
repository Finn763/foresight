# 旧协议审计与隔离归档

`predictor.nextgen.legacy` 只读取已验证的备份。旧预测、揭晓、评分、模型权重、校准对和经验均不进入新协议。所有逐行结果都带 `eligible_v2=false`。即使旧标签与市场结算一致，也无法补齐当时的证据、模型版本、信息截止和市场隔离记录。

## 运行与复核

已导入观察表后，可用 `foresight-lab triage` 选择优先核查事项，`foresight-lab detail legacy-76` 查看单题。查询按观察表中固定的导入批次读取 `legacy/runs/<批次>`，核对摘要、原库标识和分级文件。便捷镜像更新不会改变历史证据。缺少原件时保留跟踪记录，不展示缺乏依据的标签。旧标签、合约结算和原分数分栏显示，最多列五条预测样本，差异优先。复算使用原标签，外部合约的付款不替代标签。

2026-12-27 16:42:29 UTC，逐题核对 792 份旧档和 2,251 条预测，无不可核对的批次。413 条标签中有 303 条由模型判定或兜底。262 个 Polymarket 合约中 24 处出现旧标签与结算不一致。按旧标签复算全部 354 个存量 Brier，发现一条差异。旧题 69 的预测 63 为 0.56，旧标签为否，存量值 0.1936，复算值 0.3136，相差 0.12。原始记录未被改写。

在项目根目录执行。无需配置密钥或读取 `.env`。只有 `--fetch-pm` 会联网。

```powershell
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.legacy --fetch-pm
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.legacy --verify
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.legacy
.venv/Scripts/python.exe -X utf8 -m pytest --basetemp="data/nextgen/test-audit-$([guid]::NewGuid())" tests/nextgen/test_legacy.py
.venv/Scripts/ruff.exe check src/predictor/nextgen/legacy.py tests/nextgen/test_legacy.py
```

- 第一次不加参数可完全离线导出。没有官方快照时市场对照为未核实。已有报告时默认重用已发布快照和审计时点，便于复现。使用 `--as-of` 指定含时区的审计时点，不能早于所用官方快照或晚于现在。它只影响审计检查与候选队列，不构造历史预测。
- `--fetch-pm` 对所有有效 Polymarket ID 做一次新快照。每次最多三次尝试，超时或无法完整取得数据会留下失败记录。已有市场快照时，不完整刷新不会替换原报告。退出码非零表示校验/采集异常，需要看错误或 `polymarket.failed_requests`。
- `--verify` 不发布任何文件。它重验备份、原表清单、Parquet、官方响应，以原审计时点重算每行分级、成绩和摘要，并校验发布批次及根目录镜像。根目录镜像中途写入失败时，正常重跑可从已固定批次重建。已损坏的不可变批次、原表和官方证据会拒绝覆盖。
- `--snapshot <SHA-256> --as-of <UTC时点>` 可重放旧快照。每一批报告写入 `runs/<run_id>/`，根目录先逐文件替换镜像，最后原子切换 `summary.json`。并发读者应先读摘要，再按 `run_id` 选同批文件。一次只启动一个发布者。中断留下的 `.capture-*` 等临时目录没有被清单引用，永不作为完整证据读取。

复现本次实测批次的命令如下。

```powershell
.venv/Scripts/python.exe -X utf8 -m predictor.nextgen.legacy --snapshot ae85c22b9722788dafea64a7bc10db42e9acd1d93463beda01295e5cfff108d0 --as-of 2026-12-27T06:59:40.011826Z
```

## 产物与 API

输入固定为 `data/nextgen/preflight/foresight.db` 与同级 `manifest.json`。报告默认位于 `data/nextgen/legacy/`，应保留在私有存储中。程序从不调用旧 `Storage.create_schema`、`resolve_question` 或模型接口。

| 文件 | 用途 |
| --- | --- |
| `summary.json` | 聚合统计、分级计数、原表与市场证据清单摘要、批次与派生文件 SHA-256。没有题面、证据 URL 或个人记录 |
| `raw/manifest.json`、`raw/<表>.parquet` | 每张表的列名及类型、行数、缺漏、多余、保护行数、SHA-256 和压缩数据。包含空表 |
| `questions.jsonl` | 每题的原始编号、题面、时间、可见性、揭晓途径、日志编号与引用数、规则与来源摘要、等级和风险标签 |
| `predictions.jsonl` | 每次预测的旧概率、校准前字段、建档时间、历史分数、证据 ID 和逐引用问题。只供隔离审阅 |
| `evidence.jsonl` | 每份文档的时间、来源、内容及 URL 摘要、引用次数和质量。正文及原始地址留在私有原表 |
| `pm_comparison.jsonl`、`official/<快照>/` | 市场原标签与外部结算并列。逐批保留官方响应字节、请求 URL、服务器日期、接收时间、尝试次数和哈希 |
| `logic.jsonl` | 可对齐的一对题、检查规则、是否双边有标签、是否矛盾 |
| `legacy_scores.json` | 仅旧协议成绩。与摘要的 `legacy_scores` 完全同口径 |
| `follow_up.jsonl` | 待重新核题的候选。包含旧题 ID、题面、可见性、时点、市场 ID 和风险，不含概率、得分、旧答案或先验 |

```python
from predictor.nextgen.legacy import audit, open_archive, read_summary

summary = read_summary()  # 仅供内部 API，读取上限 64 KiB，校验协议及自身内容摘要
print(summary["counts"], summary["polymarket"], summary["legacy_scores"]["public"])
audit(verify=True)  # 离线全量验证，失败时抛出异常
with open_archive() as db:
    print(db.execute("SELECT count(*) FROM predictions").fetchone())
```

不要把 `legacy/` 当静态资源目录暴露。摘要的内部及外部分组均含历史汇总。队列消费者须保留 `is_public`，在真正研究前按当前 UTC 再检查截止时间、市场状态、判据与来源，另建新协议问题和证据快照。`review_by` 取旧截止和本次市场结束时间的较早值，作用是安排复核。候选本身不代表已提交预测。

## 数据完整性和恢复

1. 先核对唯一的备份清单项、字节长度、SHA-256，并拒绝伴随 WAL 的快照。源连接使用 `duckdb.connect(..., read_only=True)`。新审计字段按旧版 `timeutil.py` 的北京墙钟约定将无时区 TIMESTAMP 转为 UTC。原表保留原类型和原值。外部时间若缺少时区，不从主机时区推断。
2. 枚举全部用户表，首次导出后读回 Parquet，核对列名及类型，再对解密后的完整行做双向 `EXCEPT ALL` 和实际计数。重复行也必须完全一致。不能用统计估算行数代替全量对账。结束前二次校验源文件摘要。
3. 旧 URL、标题和日志含疑似访问令牌等字段。对模式命中的整格文本用 Windows 用户级 DPAPI 保护，保留原列类型。原表中以 `legacy-protected:` 为前缀的值由 `open_archive` 还原，普通字段仍可直接读取。这是敏感字段保护，整份归档仍需私有访问控制。未知形式的密钥可能无法被模式覆盖。新机器或其他账号不能依赖旧 DPAPI 密文解密，应保留经验证的原始备份，必要时在另一个隔离目录按原布局从备份重新生成。非 Windows 环境遇到需保护的字段会停止，禁止明文降级。
4. 独立保存可信清单摘要。若只有原表文件，在同一 Windows 账户中可按下例恢复内存分析表。此路径验证清单及文件哈希、解密和行数，不需要原库。Parquet 用于分析，原 DuckDB 备份保留索引、序列、约束等数据库对象。恢复出的内存表与原库没有写入通道。未签名的摘要可以发现误改，无法证明拥有文件写权限的第三方没有同时篡改所有副本。

```python
from predictor.nextgen.legacy import open_archive

pin = "6d8fbb825318d466bccf1901a1ff9ddbd1a7d1a94a415cae745ff3b26e60f1ac"
with open_archive(manifest_sha256=pin) as db:
    print(db.execute("SELECT count(*) FROM questions").fetchone())
```

## 2026-12-27 备份与核验结果

审计截止 `2026-12-27T06:59:40.011826Z`。备份 SHA-256 为 `0f1f8168fabdb54e8a21a653d76e90ea0be2d14aba331ccca03ba3b558cb4714`。9 张表共 41,570 行，双向差集均为 0。`questions` 792 行，`predictions` 2,251 行，`source_documents` 13,682 行，`evolution_log` 24,842 行，`model_stats` 3 行。`attributions`、`curated_documents`、`lessons` 和 `lever_registry` 为空。24 行含受保护字段。另用 Parquet 独立恢复并通过 SQL 复算计数、历史成绩、悬空引用和候选排除条件。

### 题目及证据

| 分级 | 题数 | 含义 |
| --- | ---: | --- |
| `conflict` | 30 | 市场不一致、提前贴标且市场仍未决、跨题逻辑冲突、评分或记录矛盾 |
| `quarantine` | 278 | 时间窗或结构失效，或只有 LLM 作为判定依据。即使结算同向也隔离 |
| `unverified_legacy` | 101 | 旧行情或人工等结果缺少冻结的独立判定证据 |
| `corroborated_legacy` | 5 | 非 LLM 旧标签与市场结算同向，保留作历史线索 |
| `externally_resolved` | 86 | 旧库未决，本次获得了可核对的市场结果。原标签仍为空 |
| `overdue` | 62 | 仍未决且已过期，不能补造历史预测 |
| `follow_up` | 230 | 旧库 235 道未到期未决题排除 5 道已结算市场后，待重新核题 |

413 道已揭晓题中，178 道为一般 LLM 揭晓，125 道为 LLM 兜底，97 道为行情源，13 道为人工或其他。125 道兜底题未见可关联的揭晓引用日志。其余有引用也不能据此证明答案。162 题无预测。11 题的相对天数与存储时窗相差超过一天，19 道阈值题有盘中触及与日收盘混用风险。

13,078 条 `llm_websearch` 证据缺正文及发布时间，另有 197 条 GDELT 记录缺正文。407 条有正文和时间的抓取记录也无法证明首次可得时间与模型实际读取内容。21 条预测共 47 处悬空引用，75 条预测引用了可识别的市场域名。检查还覆盖跨题引用、重复引用、发布时间晚于抓取或预测、预测前未建题、越过旧截止和市场结束等风险。各标签允许重叠。

预测主等级按冲突、时点风险、证据不完整、仅供旧协议归档的优先级分配，对应 47、75、2,106、23 条。5 条达到或越过旧截止，76 条达到或越过官方结算记录时间，74 条达到或越过市场关闭时间。时间戳不能证明结果首次公开时间，以上均为风险标志。所有 2,251 条都无法证明冻结时点、完整模型版本及市场盲测隔离。

### Polymarket 结算复核

实际取证窗口为 06:59:26 至 06:59:40 UTC。11 次 Gamma 按市场 ID 查询，14 次 Data API 按合约 ID 查询，每批最多 20 个合约，另有 9 次 CLOB 对照。34 个请求均成功。按 ID 匹配，响应顺序不参与判定。两个独立采集时点的结果相同。多个端点来自同一平台，市场结算只能证明该合约的结果。

| 旧来源 | 同向 | 反向 | 仍未核实 | 旧库未决但市场已结算 |
| --- | ---: | ---: | ---: | ---: |
| LLM 兜底 | 102 | 21 | 2 | 0 |
| 人工或其他 | 5 | 3 | 0 | 0 |
| 旧库未决 | 0 | 0 | 43 | 86 |
| 合计 | 107 | 24 | 45 | 86 |

262 个市场中，217 个有一致的最终结果。旧库有标签且可对照的分母为 131，冲突 24。LLM 兜底可对照分母为 123，冲突 21。另两道 LLM 已判题的市场仍未结算。49 题当前市场结束时间与旧截止不同，6 题当前规则前 2,000 字符与旧规则不同，2 题 slug 变动。旧源可能截断过规则或使用译文，市场对照差异不自动证明现实事件判错。

- 旧代码版本 `1f2e56d` 的 `scripts/pm_resolve.py` 对 `outcomePrices` 直接逐元素转浮点，字符串会先读到左方括号而失败。旧测试模拟价格列表，遗漏了 JSON 字符串形态。隔离重放该函数，捕获到的 217 个已结算、45 个未结算市场均返回 `None`。这能复现解析缺陷，无法重建历史上每次调度实际收到的响应。
- 现实现同时解析字符串和数组，要求明确 Yes/No 次序、精确二元支付、关闭状态、停止接单、有效时点、交易或区块证据。按 `conditionId` 查 `status=resolved`。旧 UMA 格式核对问题 ID 或负风险请求 ID 与 `price`，新格式核对 `payouts`。无 Gamma 问题 ID 时额外核验 CLOB 获胜代币。字段缺失、非二元支付、端点不一致或未决均保留未核实。当前观察到的编码记录在实际响应中，未来格式变化需要重新验证。
- 交叉规则检查了 57 对可对齐问题。互斥组、同指标同时间的上下界和嵌套价格窗口分别检查。三对旧标签存在矛盾，分别是 `159/269`、`730/770`、`770/787`。例如后两对涉及同一首周末票房的 `≥4 亿`、`≥5.05 亿`、`<4 亿`。逻辑检查只提示复核，不改变任一答案。分组基于可识别的结构化条件和受限模式，无法穷举自然语言蕴含。

### 旧成绩的分母

仅聚合原始 `brier_score` 非空、有限且在 [0,1] 的行。这里每个计分题恰有一行。公开和内部组还要求旧题有结果。其余风险组相互重叠，不能相加。没有用市场更正标签重算分数，也没有把漏答补成预测。

| 口径 | 行数 | 旧 Brier 均值 |
| --- | ---: | ---: |
| 全部旧计分行 | 354 | 0.130642 |
| 旧公开题 | 79 | 0.229210 |
| 旧内部题 | 275 | 0.102325 |
| 旧 LLM 标签 | 275 | 0.106353 |
| 旧 Polymarket 计分题 | 111 | 0.127056 |
| 市场反向且已存分 | 19 | 0.397610 |
| 有时点风险的计分行 | 36 | 0.082687 |

`#69` 的旧概率 0.56、当前旧标签 False 与已存 0.1936 不相容，按该标签的算术检查值是 0.3136。仅标记不一致。按旧 `calibration_pairs` 口径，已揭晓且有任意臂预测的题取最后一条，共 356 对，其中 275 对依赖 LLM 标签。这些是可能被旧训练路径读取的记录，不能证明每次旧模型实际训练使用了哪些行。新协议计分与训练样本均为 0。

## 依据

- [Polymarket 市场列表](https://docs.polymarket.com/api-reference/markets/list-markets)、[官方结算状态](https://docs.polymarket.com/api-reference/markets/get-resolution-state)、[负风险互斥机制](https://docs.polymarket.com/concepts/negative-risk) 与 [UMA 适配器](https://github.com/Polymarket/uma-ctf-adapter/blob/main/src/libraries/PayoutHelperLib.sol)。
- [DuckDB 集合运算](https://duckdb.org/docs/stable/sql/query_syntax/setops) 与 [Windows CryptProtectData](https://learn.microsoft.com/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata)。
- [ForecastBench](https://arxiv.org/abs/2409.19839) 说明真实前瞻评测与历史信息污染问题。本审计不把事后核验转作当时可见信息。
