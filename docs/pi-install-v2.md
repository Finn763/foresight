# 安装 Foresight 个人终端或 Windows 私有宿主

在 Windows x64 上，从完整的 Foresight 源码目录运行下面的命令。准备好 64 位 Python 3.12 或 3.13、uv、Node.js 22.19 以上和 npm。安装目录必须位于源码树外，且尚未创建。支持中文和空格。

| 需要什么 | 安装参数 | 安装结束时的账本 |
| --- | --- | --- |
| 个人终端 | `--install DIR` | 已建空 SQLite |
| 终端、常驻队列、独立巡检和看板 | `--install DIR --with-host` | 未建账，留给你选择 PostgreSQL 或 SQLite |

两种方式都不会启动服务、监听端口、注册计划任务、添加开机项或发起付费请求。安装器不会从源码树带入旧数据、`.env`、私有配置、模型权重或现有发布目录。只有显式指定 `--runtime-dir` 或 `--download-model` 才安装本机模型并生成新的认证密钥。无模型时可用 Python 引擎，pi 对话不可用。

## Windows 私有宿主

### 1. 在源码目录安装并检查

下面是离线示例，需备好 uv 和 npm 缓存，以及与当前 fork 匹配的目录 JSON。允许联网获取构建依赖及目录时去掉 `--offline --catalog 'D:\离线包\models.all.json'`。本机模型可选，在安装命令末尾加 `--runtime-dir 'D:\离线包'` 即可，文件名见下方个人终端步骤。`--with-host` 只能配合 `--install`。

```powershell
$app = 'D:\应用\Foresight 私有宿主'
python -I -X utf8 .\scripts\setup_pi.py --install $app --with-host `
  --offline --catalog 'D:\离线包\models.all.json'
if ($LASTEXITCODE) { throw '安装失败，请保留现场并另选新目录' }
python -I -X utf8 .\scripts\setup_pi.py --check $app
if ($LASTEXITCODE) { throw '安装检查失败' }
```

**只验收安装就停在这里。** 此时不应有 `data\nextgen\ledger.sqlite3`、数据库连接文件或启用标记。宿主使用原项目的 `foresight.ps1`、`open_foresight.bat` 和 `open_dashboard.bat`，运行时会继承调用环境。常驻、巡检、看板、专库、恢复和版本切换工具按文件名复制，默认使用项目虚拟环境。中英文 README 及[运行手册](operations-guide.md)随附，开发、研究及其他平台资料请查完整源码。

### 2. 手动选择一个数据库

以下命令仅用于全新安装。先切到**安装目录**，检查当前 PowerShell 会话是否继承了其他实例的配置。下列设置只影响当前会话及其子进程，禁用研究模型和新增付费额度。

```powershell
Set-Location -LiteralPath $app -ErrorAction Stop
if ($env:FORESIGHT_HOME -or $env:FORESIGHT_LOCAL_HOME -or $env:FORESIGHT_DATABASE_URL -or
    $env:FORESIGHT_BACKUP_DIR -or $env:DB_PATH) { throw '请使用未继承其他部署配置的会话' }
$py = '.\.venv\Scripts\python.exe'
$lab = '.\.venv\Scripts\foresight-lab.exe'
$env:FORESIGHT_PROVIDER = 'none'
$env:FORESIGHT_DAILY_CNY = $env:FORESIGHT_MONTHLY_CNY = '0'
```

**选择私有 PostgreSQL** 时，先按[运行时说明](runtime-v2.md)准备 PostgreSQL ZIP。`--runtime-dir` 只处理模型和 CPU 推理包。下面的 `private_postgres.py init` 会创建凭据并启动专库，默认监听 `127.0.0.1:58765`。请先确认端口可用。若已创建 SQLite，该工具会拒绝初始化，需另选全新目录。

```powershell
& $py -I -X utf8 .\scripts\install_runtime.py --install --postgres --source-dir 'D:\离线包'
if ($LASTEXITCODE) { throw 'PostgreSQL 程序安装失败' }
& $py -I -X utf8 .\scripts\private_postgres.py init
if ($LASTEXITCODE -or !(Test-Path -LiteralPath '.\data\nextgen\private\database.url' -PathType Leaf)) {
    throw '专库未就绪，停止建账'
}
& $lab --home .\data\nextgen init
if ($LASTEXITCODE) { throw '建账失败' }
```

确认输出的 `result.engine` 为 `postgresql`。`--home` 忽略外部数据库地址，仍读取该目录内的 `private/database.url`。

**选择 SQLite** 时跳过上面整段，只在未配置专库的新目录运行 `& $lab --home .\data\nextgen init`，确认 `result.engine` 为 `sqlite`。两种方式都要运行 `& $lab check`，通过后再继续。

### 3. 需要常驻时再启用

首次运行 `& $lab cycle --existing --limit 10 --seconds 180`，会写入心跳，可能访问数据源。确认首轮成功、账本正确并允许持续采集后，才运行 `& $py -I -X utf8 .\scripts\resident.py enable`。它会启动工作进程、核验、巡检和本机看板。用 `resident.py status` 查看状态，`resident.py stop` 暂停派发。冷启动和重启后的操作见[宿主恢复](host-recovery-v2.md)和[运行手册](operations-guide.md)，把手册中的示例根目录换成 `$app`。

要使用已安装的本机模型，在启动对应进程前把当前会话的 `FORESIGHT_PROVIDER` 改成 `local`，保留零预算。`--offline` 只约束安装阶段。请勿在未核对环境的情况下从其他会话启动宿主。

## 个人终端首次安装

在 PowerShell 中选一种方式。两种方式都在新目录构建 pi，创建项目虚拟环境、空 SQLite 账本和独立的本机认证。安装阶段不启动推理服务。

**已有本地模型文件**时，把原始的 `llama-b13729-bin-win-cpu-x64.zip` 和 `Qwen3.5-4B-Q4_K_M.gguf` 放在同一目录，无需提前解压。

```powershell
$app = 'D:\应用\Foresight 预测终端'
python -I -X utf8 .\scripts\setup_pi.py --install $app --runtime-dir 'D:\离线包'
if ($LASTEXITCODE) { throw '安装失败，保留原目录供检查' }
```

**需要下载本机模型**时，显式允许下载约 2.8 GB 的 CPU 运行时和模型。下载源、版本和 SHA256 与 [Windows 运行时](runtime-v2.md) 一致，由 `scripts/install_runtime.py` 校验。

```powershell
$app = 'D:\应用\Foresight 预测终端'
python -I -X utf8 .\scripts\setup_pi.py --install $app --download-model
if ($LASTEXITCODE) { throw '安装失败，保留原目录供检查' }
```

只给 `--install $app` 会安装终端和空账本，适用于构建验证。此时没有对话模型。要在该目录继续配置模型，请按运行时文档在安装目录内安装并初始化本机模型。缺少模型或认证时，对话会报错退出。

## 验证和使用

以下命令可从源码目录执行。终端也附带安装器及使用说明。始终指明本次安装的启动文件，避免 PATH 中旧的同名命令。

```powershell
python -I -X utf8 .\scripts\setup_pi.py --check $app
& "$app\foresight.ps1" --help
& "$app\foresight.ps1" -p '最近有哪些事件？' --json
& "$app\foresight.ps1"
```

- `--check DIR` 只读检查 Python 入口、应用导入、SQL 迁移、引擎 CLI 帮助和看板资源。Node 使用项目内加载器核对 v2 只注册 `foresight`，并用 `@earendil-works/pi-tui` 渲染一条示例结果。识别到宿主时还检查文件清单和监管脚本语法。检查不连接账本或模型，也不代表运行中的服务健康。无参数执行安装器会检查当前源码目录。成功退出码为 0，安装或检查失败为 1，参数错误为 2。
- 单次提问加 `--json` 会输出一行 UTF-8 JSON。核对 `ok=true`、`archive=false`、实际 `actions` 和 `results`。只要中文回答可去掉 `--json`。
- 查事件时，`results[i].result.count=0` 仅表示此次查询没有匹配项。空账本测试中，模型曾将空列表解释为没有正式预测。自动化应读取 `count` 和 `items`，不要根据自然语言回复推断原因或预测状态。
- 不带参数进入 TUI。核对本机 Qwen 模型和“写入前确认”状态，输入问题，使用 `/quit` 退出。若提示项目未受信任，无需为此开放整个项目或启用内置工具。
- 仅 `--archive` 显式选择旧协议只读工具，新安装不携带旧数据。TUI 写入逐次确认。非交互写入只用 `--allow predict`、`--allow discover` 或 `--allow research` 授权一次。授权操作可能访问数据源或写账本。日常查询无需授权，`--ops`、`--yolo` 和任意 pi 参数均不接受。
- 本机服务使用 `127.0.0.1:58766`。若已被另一份安装占用，新安装的凭据无法认证。先核对端口归属，勿复制其他用户的密钥或盲目结束进程。当前应用没有切换端口的命令行参数。

个人终端生成的启动文件在进程内选中 `FORESIGHT_PROVIDER=local`，将 `FORESIGHT_HOME` 和 `FORESIGHT_LOCAL_HOME` 指向本安装的 `data/nextgen`，移除继承的 `FORESIGHT_DATABASE_URL`。PowerShell 退出时恢复调用者环境。需要自定义数据目录的已有部署，可继续使用项目虚拟环境直接运行 `scripts/pi_agent.py`。在类 Unix 系统上，生成的启动文件为 `./foresight`，这里的自动模型安装仅支持 Windows x64。

## 从个人电脑读取常在线主机

适用于个人电脑已有本机对话模型、另一台受信任主机在运行私有看板的情形。两端都要有支持 `reader-id` 的版本。以下端口是示例，先确认本机 28765 空闲，并在主机核对实际看板端口。不要把模型或 PostgreSQL 端口转发给终端。

1. 在主机上用原来的运维账号核对专库，再取得 `identity`。Windows 在原安装目录执行 `.\.venv\Scripts\foresight-lab.exe reader-id`，使用该服务实际的环境与数据目录。Linux 从 `/opt/foresight/current` 执行下方第一行。记录返回的 32 位小写十六进制标识。看板 HTTP 响应中的 24 位实例标识不能代替它。
2. 在个人电脑使用已经验证主机密钥的 SSH 账号。第二行示例连接 Linux 的回环看板，先替换账号和主机。若宿主在 Windows，末端的 8765 应替换成实际看板端口。只允许回环转发，保持该会话打开。

```bash
sudo -u foresight env -i PATH=/usr/bin:/bin .venv/bin/python -I -B -X utf8 deploy/linux/admin.py reader-id
ssh -N -T -o StrictHostKeyChecking=yes -o ExitOnForwardFailure=yes -L 127.0.0.1:28765:127.0.0.1:8765 ops@server.example.invalid
```

3. 在个人电脑的另一个 PowerShell 窗口，从终端安装目录运行以下命令。第一条查询输出可核对的 JSON，第二条进入交互界面。

```powershell
$id = Read-Host '输入已在主机核对的 32 位账本标识'
$target = "28765/$id"
.\foresight.ps1 --reader $target --json -p '最近有什么值得关注的事件？'
.\foresight.ps1 --reader $target
```

确认 JSON 的 `reader` 与 `read_only=true`，或在 TUI 状态栏确认外部只读账本。只接受总览、事件、问题、成绩、实验、健康和情景试算。不能与 `--archive`、`--allow` 或第二个目标同时使用。工具不会复制专库、模型认证或服务配置。结构化的查询和返回内容会经过该通道，显示的内容仍属于私有资料。

标识用于发现连错账本，由现有 SSH 身份验证和两台机器的账号权限控制实际访问。端口上的服务可以向本机用户返回标识，因此不要信任陌生的转发服务，也不要在多人可任意访问回环端口的主机开放看板。一次工具调用在同一条连接上先核对标识，再发送查询。每次调用独立取得一份只读快照。断线、主机身份变化或回执异常会中止查询。更换专库、安装目录或恢复后先重新核对标识，切勿遇到错误就接受新值。退出 pi 后可结束 SSH 会话，主机仍独立运行。

## 断网重装和更新

普通安装按 `uv.lock` 和 `shell/pi/package-lock.json` 补齐依赖，并从 pi.dev 取得 `shell/pi/nix/model-catalog.json` 固定的构建元数据，按 SHA256 校验。这份 JSON 和推理模型权重分开存放。安装只使用构建所需的十个工作区，执行 `npm ci --ignore-scripts`、固定目录数据导入及 `npm run build:offline`。全程不需要模型供应商账号。

同平台、相同依赖及解释器的 uv/npm 缓存已备好时，可以在断网环境复用上一次安装的目录数据。目录数据版本不匹配或缓存不全会直接失败。

```powershell
$next = 'D:\应用\Foresight 新版'
python -I -X utf8 .\scripts\setup_pi.py --install $next --offline `
  --catalog "$app\shell\pi\models.all.json" --runtime-dir 'D:\离线包'
```

安装器按清单复制构建输入，跳过已有 `node_modules`、`dist`、模型目录缓存、个人配置、私有数据及数据库。不会清理已有目录、运行 `npm link`、修改全局命令或自动发布。失败后保留部分文件供检查，修正问题后指定另一个新目录。宿主重装同样要加 `--with-host`。数据迁移需另行处理。

## 给调用方和打包维护者

| 入口 | 用途 |
| --- | --- |
| 安装目录中的 `foresight.ps1` 或 `./foresight` | 本机预测终端，转交本目录的 `scripts/pi_agent.py` |
| `shell/pi/packages/coding-agent` 的 npm bin | fork 的底层 `dist/bundle/cli.js`，直接调用会绕开产品启动器 |
| `packaging/npm/foresight-agent` | 旧引擎的平台二进制分发，当前源码中命令为 `foresight-engine` |
| `foresight-lab` | 新协议引擎命令，供程序调用 |

README、快捷方式和启动脚本应指向上述安装命令及本地启动文件。不要依赖全局 `foresight`、`pi`、npm 上的同名发行物或假定存在的安装 ZIP。自动化调用用参数数组传入 `-p` 和 `--json`，检查退出码，再解析单行结果。旧 `--mode json` 事件流调用方需要适配。

交付源码时需一并包含 `pyproject.toml`、`uv.lock`、`src/predictor`（含 nextgen SQL 迁移）、`scripts/{setup_pi,install_runtime,pi_agent,agent_common}.py`、`shell/pi` 源码及锁文件、`docs/pi-install-v2.md`、`docs/runtime-v2.md`、许可证与第三方声明。请保留隐藏目录内的 `.foresight/SYSTEM.md`、`.foresight/APPEND_SYSTEM.md`、`.foresight/extensions/foresight-tools.ts` 和 `.foresight/extensions/lib/protocol.ts`。旧文档中关于自动切换外部供应商的说明已不适用于此入口。

## 个人终端验证记录

2026-12-27 在 Windows x64、Python 3.13.14、Node.js 26.12.1、npm 12.0.2 上使用中文和空格路径验证。新目录通过锁文件安装、离线构建、扩展加载和空账本初始化。实测 CPU 版 Qwen3.5-4B 的 `-p --json` 与 Windows 伪终端中文对话均调用了 `events` 并正常退出。普通 `--print` 也通过了应用按需拉起 llama.cpp 和返回中文答复的检查。

测试时默认端口已有服务。验证使用独立测试凭据，测试进程把模型端点及启动端口改到空闲回环端口，未验证默认端口上的首次启动。未装模型时验证了拒绝远端回退。模型文件取自本地校验包，未实测大文件联网下载。可在开发环境中复查安装边界及现有入口契约。

```powershell
$env:TMP = $env:TEMP = $env:TMPDIR = (Get-Item -LiteralPath .pytest_cache).FullName
.venv/Scripts/python.exe -X utf8 -m pytest -W error -ra tests/nextgen/test_pi_install.py `
  tests/nextgen/test_host_install.py tests/nextgen/test_pi_agent.py tests/nextgen/test_pi_cli.py `
  tests/test_foresight_tools_contract.py --basetemp="data/nextgen/test-$([guid]::NewGuid())"
```

`test_host_install.py` 在临时副本中模拟构建和模型安装。它和 `test_pi_cli.py` 中的真实加载检查需要已构建的项目 fork，否则相关用例会跳过。

## Windows 宿主安装实测

2026-12-27 另行执行了真实的 `--with-host` 安装。使用隔离源码、uv/npm 缓存及已核验的目录资料。第一次验证了本机 CPU 模型安装、独立专库、同时打开的两套看板和数据库停机自恢复。第二次从新的中文和空格路径验证了自动初始化、首次任务与双端恢复。实测目录均未继承生产账本。运行情况见[宿主恢复](host-recovery-v2.md)。

部分中文 Windows 系统中，PostgreSQL 初始化时使用的 SQL 模板路径会触发编码错误。安装工具在当前进程的临时目录中核验并暂存所需模板，数据仍保留在所选目录。系统临时路径包含非 ASCII 字符且工具明确报错时，可在当前 PowerShell 会话将 `TEMP`、`TMP`、`TMPDIR` 指向所有者专用的可写纯英文临时目录。不要修改全局系统代码页。
