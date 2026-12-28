<p align="center">
  <h1 align="center">Foresight</h1>
</p>

<p align="center"><a href="README.md">English</a> · <strong>简体中文</strong></p>

Foresight 是一个私有预测 Agent，面向能够在之后独立核验的事件。系统自主发现候选问题，读取获准资料，记录竞争假设，冻结概率预测，再由独立的官方证据核验器判定结果。

预测是一项带有信息时点的承诺。账本会把判断规则、证据回执、模型调用、预测、修订、拒答、核验和分数放在同一条可追溯链路中。历史回放、旧档审查和策略实验都与前瞻评测分开。

<p align="center">
  <a href="docs/diagrams/runtime-architecture.html">
    <img src="docs/diagrams/runtime-architecture.svg" alt="Foresight 私有运行架构图" />
  </a>
</p>

<p align="center"><a href="docs/diagrams/runtime-architecture.html">打开运行架构图</a> · <a href="docs/diagrams/forecasting-loop.html">打开预测闭环图</a></p>

[![Release](https://img.shields.io/github/v/release/Finn763/foresight?display_name=tag&style=flat-square)](https://github.com/Finn763/foresight/releases) [![许可证](https://img.shields.io/badge/license-MIT-22c55e?style=flat-square)](LICENSE) [![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)](pyproject.toml)

## 选择运行方式

### 已配置的工作区 · 使用 DeepSeek 驱动交互

在项目根打开 PowerShell。

```powershell
uv sync --frozen
Copy-Item .env.example .env
notepad .env
.\foresight.ps1
```

在私有 `.env` 中填写 `DEEPSEEK_API_KEY`。示例配置已经选择 `deepseek` 和 `deepseek-flash`，启用受控搜索路径，日预算和月预算默认分别为 2 元和 20 元。项目包装器会创建临时 pi 配置，并通过进程环境传递密钥。密钥只保留在本机。

需要看板时，在另一个终端启动。

```powershell
.\open_dashboard.bat
```

试着发起只读问题。

```powershell
.\foresight.ps1 -p '最近有什么值得关注的事件？' --json
.\foresight.ps1 -p '美国失业率的判断依据是什么？'
.\foresight.ps1 -p '和同期市场相比有优势吗？'
```

在交互终端中输入 `/quit` 退出。只读查询和情景试算不会改写账本。写入需要终端确认，或通过 `--allow predict`、`--allow discover`、`--allow research` 进行单次授权。

### 模型提供商可替换

Foresight 把账本、研究流程、独立核验和评分与模型厂商分开。当前工作区通过 provider 适配层使用 DeepSeek Flash。接入其他模型时，只需要在这个边界提供对应的端点、模型身份、凭据、结构化输出行为、工具行为、用量记录和测试。

仓库附带的本地运行时只是离线工作和隔离安装的可选参考提供商。它是安装选项，不是预测架构的要求。项目包装器在选定的提供商失败时会报告故障，不会静默切换。

```powershell
python -I -X utf8 scripts/setup_pi.py --install 'D:\Apps\Foresight' --download-model
python -I -X utf8 scripts/setup_pi.py --check 'D:\Apps\Foresight'
& 'D:\Apps\Foresight\foresight.ps1'
```

安装器会创建独立工作区和空 SQLite 账本，不会导入在线库，也不会自动启动服务。模型和 CPU 运行时文件约占 2.8 GB，还需要为数据库和日志预留空间。

### Windows 常驻宿主

需要长期运行的私有宿主时，在安装命令中加入 `--with-host`，按照[安装手册](docs/pi-install-v2.md)完成专用 PostgreSQL 初始化，再启动常驻进程。[操作手册](docs/operations-guide.md)记录定时循环、预算检查、告警、备份和恢复流程。

## 自主运行是怎样完成的

Foresight 可以在没有人工逐题选择的情况下运行下面的闭环。

<p align="center">
  <a href="docs/diagrams/forecasting-loop.html">
    <img src="docs/diagrams/forecasting-loop.svg" alt="Foresight 自主预测闭环" />
  </a>
</p>

1. 常驻宿主领取一项有租约的任务，查找候选事件。
2. 发现模块检查主体、核验规则、时间、来源和预算。条件不足时记录原因并跳过。
3. 研究 Agent 读取获准材料，使用配置的 DeepSeek 模型或本地配置，检查反例并记录竞争假设。
4. 数据库事务在适用的市场报价读取之前，冻结登记规则、预测、输入清单和模型回执。
5. 独立核验器读取符合条件的官方观测，按冻结规则计算结果。
6. 具备资格的已决问题进入评分、比较和日报。证据缺失或冲突时保持未决，并进入等待或告警状态。

自主性有明确边界。Agent 可以在登记的适配器、预算、时间规则和工具权限内发现、研究、预测、核验和报告。它没有 shell、改真值、改分数或无限制外部操作权限。

## 模型和数据边界

| 边界 | 作用 | 不可用时的行为 |
|---|---|---|
| DeepSeek `deepseek-flash` | 通过项目包装器驱动配置好的交互和研究调用 | 请求安全失败，记录故障并遵守预算锁 |
| 配置的模型提供商 | 通过项目适配层提供选定模型，并记录模型身份和用量 | Foresight 报告提供商故障，不静默切换供应商 |
| 官方来源 | 提供日历、API、申报文件和核验资料 | 相关题目等待，健康状态可能变为 `degraded` |
| PostgreSQL 账本 | 保存租约、规则、证据、冻结、核验、分数、告警和费用 | 受影响的写入路径停止，不向空库继续签发 |
| DuckDB / Parquet 快照 | 把长时间分析和导出与在线写入分开 | 分析功能暂停，在线账本保持独立 |

看板监听配置好的私有回环地址。项目面向单一私有所有者运行，没有跨机房灾备或多租户隔离承诺。

## 查询、验证和恢复命令

```powershell
$lab = '.\.venv\Scripts\foresight-lab.exe'
& $lab health
& $lab check
& $lab audit
& $lab research-check
& $lab checkpoints --horizon 7d
& $lab feasibility
& $lab delivery
& $lab connections
& $lab triage
& $lab maintenance
& $lab challengers
& $lab reviews
& $lab backup
& $lab export
```

健康检查降级时返回非零退出码，并指出受影响的来源或服务。恢复演练会把经过校验的备份恢复到独立目标，并检查费用锁。

```powershell
.venv/Scripts/python.exe -I -X utf8 scripts/verify_recovery.py
```

不要提交 `.env`、私有运行时目录、备份、在线账本、模型文件或生产日志。

## 工程和评测文档

- [交付报告](docs/delivery-v2.md)记录当前部署、验收和仍需时间验证的边界。
- [系统架构](docs/architecture-v2.md)说明账本、证据和权限边界。
- [Windows 运行时](docs/runtime-v2.md)、[私有 Linux 宿主](docs/linux-v2.md)和[恢复](docs/recovery-v2.md)说明部署运维。
- [模型](docs/models-v2.md)、[事件发现](docs/radar-v2.md)、[假设](docs/hypotheses-v2.md)和[核验](docs/resolution-v2.md)说明研究链路。
- [评测协议](docs/science-v2.md)、[可行性](docs/feasibility-v2.md)、[独立审查](docs/science-review.md)和[旧档审计](docs/legacy-v2.md)定义哪些证据可以计入评测。
- [滚动回放](docs/replay-v2.md)、[补充回放](docs/additional-replay-v2.md)和 [ForecastBench](docs/forecastbench-v2.md)在满足前瞻条件前只用于描述或诊断。
- [运行架构源文件](docs/diagrams/runtime-architecture.architecture.json)和[预测闭环源文件](docs/diagrams/forecasting-loop.workflow.json)是经过 Archify 校验的输入。生成的独立 HTML 和 SVG 与源文件放在同一目录。

## 开发验证

```powershell
.venv/Scripts/python.exe -X utf8 -m pytest -o addopts="" -q -ra
.venv/Scripts/ruff.exe check src scripts tests
node shell/pi/node_modules/typescript/bin/tsc -p .foresight/extensions/tsconfig.json --pretty false
node scripts/test_xss_helpers.js
```

测试覆盖软件契约和模拟场景。集成测试需要已经构建的本地 pi fork。历史回放和条件示例在登记的样本量与时间条件满足前，不能证明前瞻预测优势。

项目使用 MIT 许可证。pi 的上游声明保留于 [shell/pi/LICENSE](shell/pi/LICENSE)。模型、第三方二进制和来源数据遵循各自的许可。
