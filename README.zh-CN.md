# Foresight

[English](README.md) · 中文

Foresight 在本机或私有服务器持续追踪可核验的事件。pi 负责自然语言交互，研究 Agent 选题、读资料、查反例和提出假设。领域模型计算概率。独立核验模块只接受符合冻结规则的官方证据。每次预测都可以追溯到实际输入。

**先看证据和样本量。** 前瞻评测从实际签发开始。历史回放、旧协议和演练各自隔离。未达到检验条件时，系统不会宣布领先，也不会把失败总结直接变成正式策略。

## 在已配置的 Windows 工作区使用

在项目根打开 PowerShell，或双击 `open_foresight.bat` 和 `open_dashboard.bat`。看板只监听本机，启动器会查找已经确认的端口。

```powershell
.\foresight.ps1
.\foresight.ps1 -p '最近有什么值得关注的事件？' --json
.\foresight.ps1 -p '美国失业率的判断依据是什么？'
.\foresight.ps1 -p '如果美国失业率这道题的关键假设有八成概率成立，会怎样？'
.\foresight.ps1 -p '和同期市场相比有优势吗？'
.\open_dashboard.bat
```

输入 `/quit` 退出。查询和情景试算不改历史。终端只允许通过 Foresight 工具读数据或发起明确授权的业务动作。实际建题和复查在交互时逐次确认。单次写入使用 `--allow predict`、`--allow discover` 或 `--allow research`。旧版全局 npm 入口不负责加载本机隔离配置。

常在线主机和个人电脑可以分开使用。通过已有的 SSH 私有隧道，核对主机账本标识后，用 `--reader PORT/ID` [从个人电脑只读查询](docs/pi-install-v2.md#从个人电脑读取常在线主机)。对话模型留在个人电脑，外部账本会话禁止写入。断线不会静默切换到本地空库。

## 从完整源码安装

个人终端需要 64 位 Python 3.12 或 3.13、uv、Node.js 22.19 以上和 npm。在全新目录构建项目内的 pi，并选择已下载的模型包或按需下载。终端对话只连接经认证的本机模型。没有本机模型时，Python 引擎仍可做统计分析。

```powershell
python -I -X utf8 scripts/setup_pi.py --install 'D:\应用\Foresight' --download-model
python -I -X utf8 scripts/setup_pi.py --check 'D:\应用\Foresight'
& 'D:\应用\Foresight\foresight.ps1'
```

上例会下载约 2.8 GB 的本地推理文件。独立终端安装使用空 SQLite 账本。安装 Windows 常驻宿主时，在安装命令中加 `--with-host`，安装后先初始化专用 PostgreSQL 再启动业务。完全离线安装、双实例隔离与首次启动见[终端安装](docs/pi-install-v2.md)和[部署手册](docs/operations-guide.md)。新安装不会自动接管已有在线库。

### 仅运行引擎

```powershell
uv sync --frozen
$lab = '.\.venv\Scripts\foresight-lab.exe'
& $lab --home 'data/example' init
& $lab --home 'data/example' check
& $lab --home 'data/example' report --cohort benchmark --horizon 7d
& $lab demo
```

`--home` 选择独立目录，忽略外部注入的 PostgreSQL 地址。使用现有 PostgreSQL 配置时省略该参数。新库没有成绩，`demo` 只演练实验决策，不往账本写任何样本。真实采集需要联网及相应的官方数据访问条件。FRED/ALFRED 需要已有的 `FRED_API_KEY`。

## 查询、验证与恢复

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
& $lab report --cohort benchmark --horizon first
& $lab report --cohort benchmark --horizon 7d --reference market
& $lab backup
& $lab export
.venv/Scripts/python.exe -I -X utf8 scripts/verify_recovery.py
```

健康检查在降级时返回非零码并提供原因。数据库和证据校验使用 `check`。备份包在本地重建校验后才发布。恢复必须写入独立空目录，所有恢复目标在费用对账前暂停付费请求。历史回放只对当前能验证的公开资料作描述性比较。

用 `checkpoints` 查看未决题是否已按时签发，`connections` 查看关联依据，`triage` 查看最需要人工核对的问题。未决题没有成绩。已过的提前量不补发。

用 `feasibility` 查看真实的七天配对数、提前观测风险和不同改善幅度所需的事件数。用 `legacy-review` 查看旧档核查进度。用 `maintenance` 查询本月自报的人工时间，未填报时显示未知。详见[所有者操作](docs/operations-guide.md#旧档核查进度和每月人工时间)。

| 想了解什么 | 文档 |
|---|---|
| 当前部署、验收和已知限制 | [交付报告](docs/delivery-v2.md) |
| 事件、证据和代码边界 | [系统架构](docs/architecture-v2.md) |
| 值守、费用、故障与回退 | [操作手册](docs/operations-guide.md) · [恢复](docs/recovery-v2.md) · [计费](docs/metering-v2.md) |
| 模型、题源与时间口径 | [方法](docs/models-v2.md) · [发现](docs/radar-v2.md) · [核验](docs/resolution-v2.md) · [假设](docs/hypotheses-v2.md) |
| 供应与交期 | [铁路货运时效](docs/rail-v2.md) · [原油到货](docs/transport-v2.md) · [天然气区域假设](docs/energy-conditions-v2.md) |
| 统计检验和策略进化 | [评测协议](docs/science-v2.md) · [七天样本与时钟](docs/feasibility-v2.md) · [独立审查](docs/science-review.md) |
| 可核查的提前量 | [未来周软件交付观察](docs/delivery-model-v2.md) · [计分时钟](docs/metric-clocks-v2.md) |
| 历史资料和前瞻数据的区别 | [旧库审计](docs/legacy-v2.md) · [沿用跟踪](docs/carry-v2.md) · [主回放](docs/replay-v2.md) · [补充回放](docs/additional-replay-v2.md) · [ForecastBench](docs/forecastbench-v2.md) |
| 平台和安装 | [Windows](docs/runtime-v2.md) · [Linux 私有部署](docs/linux-v2.md) · [pi 交互](docs/pi-v2.md) |

## 开发验证

```powershell
.venv/Scripts/python.exe -X utf8 -m pytest -o addopts="" -q -ra
.venv/Scripts/ruff.exe check src scripts tests
node shell/pi/node_modules/typescript/bin/tsc -p .foresight/extensions/tsconfig.json --pretty false
node scripts/test_xss_helpers.js
```

测试数据和模型伪响应只验证软件行为。集成测试需要已构建的 pi。不要将真实账本、备份、用户名、密钥或私有网络地址提交到仓库。源代码使用 MIT 许可证，pi 的上游声明保留于 [shell/pi/LICENSE](shell/pi/LICENSE)。官方档案、模型和第三方程序遵守各自的许可。
