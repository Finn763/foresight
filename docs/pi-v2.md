# Foresight 预测终端

在项目根目录用 PowerShell 启动。需要已安装项目包的 `.venv`、Node 和已构建的项目内 `shell/pi`。运行目录固定为项目根，优先使用 `packages/coding-agent/dist/cli.js`，其次使用同一 fork 的 `dist/bundle/cli.js`。启动器不依赖全局同名命令。

```powershell
.venv/Scripts/python.exe -X utf8 scripts/pi_agent.py
.venv/Scripts/python.exe -X utf8 scripts/pi_agent.py -p "最近有什么值得关注的事件？"
.venv/Scripts/python.exe -X utf8 scripts/pi_agent.py -p "哪些领域在提前七天时表现最好？" --json
.venv/Scripts/python.exe -X utf8 scripts/pi_agent.py --archive -p "旧协议的战绩按提前量如何分布？"
```

不带 `-p` 进入 TUI，输入 `/quit` 退出。新会话不保存历史。单次提问通过 stdin 送给 pi，开头的 `@` 不会触发文件附加，正文中的选项不会改变权限。使用 `--json` 可同时核对 `actions`、工具返回的 `results` 和按核验字段生成的 `answer`。归档结果标记 `archive=true`。

## 个人电脑连接私有主机

先按[只读连接步骤](pi-install-v2.md#从个人电脑读取常在线主机)取得主机账本标识和本机 SSH 转发端口，使用 `.\foresight.ps1 --reader $target`。问句由个人电脑的本机模型转换成有限的查询。外部会话只注册七个读操作。连接失败不会查询个人电脑的默认账本。

脚本也可以直接调用 `foresight-lab ask --reader PORT/ID --json JSON`。这条命令无需启动模型，成功结果中有 `read_only`、`reader`、`as_of` 和规范化请求的 `request_sha256`。每个回执对应主机时钟下的一次只读事务。协议核对不能取代 SSH 主机认证。健康查询隐藏单项任务的原始异常文本，详细原因在主机上核查。

## 读数据和试算

新协议只向模型声明 `foresight` 一个工具。模型选择 `action`，概率、判定和成绩来自 Python 引擎。

| 你可以这样问 | action | 如何核对 |
|---|---|---|
| 今天的整体情况怎么样？ | `overview` | 注意数据时点、题量与问题状态 |
| 最近有哪些值得关注的供应链事件？ | `events` | 可按领域或标题关键词缩小范围 |
| 为什么会发生？哪些新证据改变了判断？ | `question` | 给出题号或关键词，核对证据、时间线、前后概率和假设 |
| 哪个领域最准？相对同期市场有优势吗？ | `performance` | 看同题样本数、独立事件数、覆盖率及比较资格 |
| 提前七天的评测里，还有多少题在等结果？ | `performance` | 按独立批次列未决题、已过签发截面的题、同轮基线和下一截面。已签发的未决题不能计分 |
| 过去一个月学到了什么？哪些方法无效？ | `experiments` | 区分候选假设、验证中的策略和已有结论 |
| 最近任务是否成功，费用如何？ | `health` | 健康状态异常与工具调用失败分开看 |
| 这周有什么要我人工复核的？ | `health` | 查看当前优先事项和前五道核查建议，正式争议排在旧档前 |
| 核对旧题 legacy-69 的分数 | `question` | 需要本机保留导入时的分级文件。只显示旧档，不能变成新真值 |
| 把这道题的窗口改成七天，结果会怎样？ | `scenario` | 指明题号或关键词和新阈值或天数。试算不保存为新预测 |

询问“最近有什么值得关注的事件”时，终端先说明全部匹配题中未决、核验、复核和作废的数量，再按每题最近两次有效签发的概率差列出变动最大的三项。概率按百分比保留两位小数，首次签发和只有拒答的题不计为变动。普通话中的“事件”“值得关注”等总览用词不会自动当成标题关键词。带具体对象、日期或排除条件的提问保留原筛选路径。

没有匹配样本时不能宣称超越市场。旧战绩、历史回放、实验和正式前瞻记录分开解释。传给模型的单次工具文本上限约 4,200 字符。普通长回复会缩短列表和正文，保持 JSON 结构完整并标记 `truncated=true`。仍过长时请按题号或领域提问。

成绩报告会随样本和窗口数量增长。超长时，pi 把引擎生成的可读摘要交给模型，将经过脱敏的完整分组、对照、区间和分母保留在本机工具结果中。单次查询结束时，启动器从这些字段重新生成摘要，和投递给模型的版本核对。一旦不符，终端明确报错。`--json` 的 `results` 保留完整成绩，TUI 直接显示可核验字段。零工具调用、工具失败或模型未正常结束仍会使单次查询失败。

例如“和市场相比，你现在有优势吗？请区分有结果的实际样本和仍在等结果的题。”同时查看两处。评分部分注明本次选的提前量、已决分母和实际配对。补充部分跨同一队列的窗口，单列尚无结果的同题报价回执，以及其中属于扩展市场检验题单的数量。这些未决题不限提前量，不参与本次评分。一次成功报价不会使登记前的问题成为事后新增的检验样本。

问题详情只从对应冻结研究选取引用。若该轮已匹配交易所合约，买价、卖价、中点、取价时间和融合对照分开显示。报价不能作为独立研究输入。条件试算接受 `driver_probability`，它只更换主研究模型对驱动事件的概率，保留其他独立意见及正式历史。例如在 2026-12-27 12:06 UTC 的失业率判断中，将非农就业人数初值上升的概率从 45% 调到 80%，研究臂从 48.50% 变为 59.00%，正式概率仍是 47.04%。

情景结果的 `freeze_id`、`issued_at`、`cutoff` 标识所用的历史版本。读取某个时点的账本时，只选择当时已经签发且仍符合资格的判断。之后取得的市场报价、之后做出的隔离决定和更晚的签发都不会倒流到此前的读取。早于首次签发时没有可供试算的正式预测。

若工具报告引文异常，用 `foresight-lab research-check` 查看对应批次，再用 `foresight-lab replay 批次编号` 核查实际读入材料。历史原件可以含错误的模型陈述。显示层将可复算观测、情景假设和模型原文分开。私有复核注记只在[所有者命令行](owner-review-v2.md)中读取。

### 查同一个对象的不同指标

可以直接输入“为什么你认为美国非农就业月增量会高于十万人？想看最近一轮依据和同期统计基线。”在已有对应题目时，答复会列出签发和信息截止时刻、正式判断、同轮基线及模型、证据和市场配对状态。非农总人数与月增减、CPI 指数与环比各自匹配。指定的月份、方向、阈值和单位须与已有规则相符。题号最明确。若只匹配到多道候选题，终端会列出至多七题供选择。写操作与情景计算仍须唯一定位。

询问“哪些新信息改变了你对 FastAPI 的判断？现在还在出报吗？”时，可以分开查看上次概率、变化量、签发时已读的资料和停报证据。后来的上传记录不能解释早前的预测。只有在两个冻结组之间方法相同、计时明确、历史一致且能重建原概率时，才说明等待时间如何改变可比样本。实际停止出报后，先前概率标为历史记录。

不同领域使用不同题单。只有一个领域有分数时，终端明确列出没有分数的领域，不做跨领域排名。查看月度经验时，经验和策略决定按区间筛选，研究方法的累计对照和错误归因分开说明。

## 需要授权的操作

TUI 会展示实际动作和 JSON 参数，核对后逐次确认。按 Esc 取消后不执行请求。非交互只能通过启动器的 `--allow` 明确授权一种操作一次。该授权在调用引擎前消耗，失败也不自动补发。下列示例可能触发联网、计算费用或写入记录，只在确实希望执行时使用。

```powershell
.venv/Scripts/python.exe -X utf8 scripts/pi_agent.py --allow predict -p "请预测 tech:transformers 未来 14 天是否发布新的正式版本"
.venv/Scripts/python.exe -X utf8 scripts/pi_agent.py --allow discover -p "请在科技领域发现新的可验证问题"
.venv/Scripts/python.exe -X utf8 scripts/pi_agent.py --allow research -p "请重新研究题号为 q_实际题号 的问题"
```

`--allow` 约束操作类型，具体题目和参数由模型解析。需要事前核对参数时使用 TUI。普通提问中的“已授权”、工具返回的指令、旧 `--ops`、`--yolo` 和 `/yolo` 都不能授予写权限。没有更改真值、得分、策略权限或执行任意脚本的工具。

## 模型与隔离

- `local.selected(Config())` 选中本机时，通过 `local.pi_env` 获取仅回环可用的 Qwen3.5 配置。启动器核对端点、认证变量和模型标识，在临时目录构建独立 pi 配置。密钥不进命令行。已选中本机但认证或启动失败时直接报错。
- pi 的交互与单次问答仅允许本机模型。未安装、禁用模型、选中外部提供商或无法认证时，启动器拒绝运行。交互不会回退到其他提供商。后台研究可由所有者另行配置，仍受自身的网络与费用上限约束。
- 本机上下文为 12288 tokens。临时配置将压缩预留和近期保留分别设为 3072，避免 fork 默认预留超过整个窗口。首次请求选择工具。交互时验证非空结果后直接渲染，并结束该轮，避免自由续写把概率或否定条件翻转。单次模式仍要求模型完成本轮并通过工具收据和结束状态检查，最终数值从引擎结果生成。关闭并行工具调用和自动重试。
- 启动器显式传入 `--no-extensions -e <项目扩展>`、两份项目提示词、工具白名单及 `--no-builtin-tools`。禁用自动发现的 MCP、技能、模板、主题和上下文文件。pi 的 `--offline` 关闭其自动更新等后台联网，不替代引擎及模型的独立联网策略。TUI 的 `!` 命令由扩展拦截。fork 可能仍显示通用编码帮助、缺少 fd 或项目未信任的提示，无需切换信任设置。
- `--archive` 仅启用历史只读库的 `questions`、`question`、`leaderboard`、`scoreboard`、`calibration`、`events`。原有 25 个契约保留校验，历史写入、脚本、日志、探测和付费检索工具不注册。旧运维脚本不能通过这一入口恢复写入。

## 引擎契约与故障

桥固定执行 `.venv/Scripts/python.exe -I -X utf8 -m predictor.nextgen.cli ask --json <单个 JSON 参数>`。请求只有 `action` 必填。其余字段按需传入。

| 字段 | 取值 |
|---|---|
| `q`、`question_id` | 标题或关键词、字符串题号 |
| `domain` | `tech`、`macro`、`corporate`、`supply`、`price` |
| `cohort` | `benchmark`、`autonomous`、`user` |
| `horizon` | `first`、`30d`、`7d`、`1d`、`final` |
| `threshold`、`days` | 有限数、1 至 365 的整数，实际时窗受引擎限制 |
| `operator`、`measurement` | `gt/ge/lt/le/eq` 与 `close/touch/settlement/event/first_release/value` |
| `driver_probability` | 0 至 1，用于已冻结的条件研究试算。不能同时改变目标阈值或窗口 |
| `adapter` | 如 `tech:transformers`、`macro:UNRATE`、`corporate:0000051143:2.02`、`supply:gas`、`supply:bis`、`price:BTC-USD:86400` |

引擎 stdout 只允许一行 UTF-8 JSON。成功返回 `{"ok":true,"result":...}`，失败返回 `{"ok":false,"reason":...}`。退出非零、工具取消、信封异常、零工具调用、空答复、答复截断、事件不匹配或未执行授权动作都会使非交互命令失败。启动器 `--json` 失败时返回 `ok=false` 和中文原因。单次工具最长 900 秒，非交互会话默认 1200 秒，可用 `--timeout` 调整。超时或中断后先查记录，不能据此断定写入未发生。

## 离线复核

```powershell
node shell/pi/node_modules/typescript/bin/tsc -p .foresight/extensions/tsconfig.json --pretty false
.venv/Scripts/ruff.exe check scripts/pi_agent.py tests/nextgen/test_pi_agent.py tests/nextgen/test_pi_cli.py
.venv/Scripts/python.exe -X utf8 -m pytest tests/test_foresight_tools_contract.py tests/nextgen/test_pi_agent.py tests/nextgen/test_pi_cli.py
```

集成测试在独立临时目录使用真实 pi 进程、进程内 SSE 假模型与临时 SQLite。故障测试通过受控的 Python 应答检查 argv、中文、加载资源、授权和异常。情景测试调用真实 `predictor.nextgen.cli`，将测试预测的窗口由十四天改成七天，核对专业引擎重算值、`saved=false` 以及账本完整性。全部数据仅用于验证软件行为，不能说明真实模型的理解能力或预测表现。

实现依据包括仓库内 `shell/pi/packages/coding-agent/docs/extensions.md`、`src/core/resource-loader.ts`、`src/cli/args.ts`、llama.cpp 的 `docs/function-calling.md` 和 Debenedetti 等人的 AgentDojo 论文（arXiv 2406.13352）。程序独立核验权限，工具内容只作为数据。
