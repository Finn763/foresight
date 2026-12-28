# Windows 私有宿主的发布、校验与回滚

在 Foresight 工作区根目录使用 PowerShell。构建、验证和切换是三个独立操作。默认构建成功后仍沿用原版本。切换只影响后续派发，已经运行的进程不会被重启，账本、数据库和协议也不会随程序回滚。

**首次从旧包升级前，请先准备一个可用的回退目标。** 只有 `release.json` 的旧包仍可由 `selected()` 定位。切走后，不能用版本号或 `rollback` 把它重新选入。可提前验证源码环境，或在可信的旧源码上另建一个支持看板实例校验的新包。不要给已发布目录补写清单。

## 1. 构建和检查

由发布负责人在可信工作区运行构建。构建使用项目原有的 uv、锁定依赖和 PyInstaller。切换工具自身只用 Python 标准库，支持 `-I -S` 隔离运行。

```powershell
.\scripts\build-runtime.ps1
```

版本号采用 UTC 的 `YYYYMMDD-HHMMSS`。脚本先写入 `data/nextgen/build/<版本>/dist`，自动调用 `--prepare`。工具在打包程序的 `doctor` 前后分别计算全包摘要，确认一致后以独占创建方式写入两份 JSON。全部通过后，脚本在同一卷内将整个暂存目录移到 `data/nextgen/releases/<版本>`。同名构建目录、已存在的发布目录或发布时发生的同名竞争都会阻止覆盖。失败的暂存目录留在原处供排查，重建应使用新版本号。

| 文件 | 用途 |
| --- | --- |
| `release.json` | 保持宿主读取的原有两个字段 `version` 与 `sha256`，后者是 `ForesightLab/ForesightLab.exe` 的 SHA-256。 |
| `release.files.json` | 仅含 `schema`、`version` 和 `files`。格式标识为 `foresight-runtime-files-v1`，`files` 将按名称排序的相对路径映射到原始文件字节的 SHA-256。路径以 `ForesightLab/` 开头，分隔符为 `/`。 |

清单覆盖整个 `ForesightLab` 文件树，包括 exe、`_internal` 内的 Python 扩展、DLL、所有静态资源以及两个候选模块的随包源码。四个必需的看板文件是 `next.html`、`next.js`、`next.css`、`next-mark.svg`。它们和 `event_challenger.py`、`numeric_challenger.py`、exe 均须非空，且必须有非空的 `.pyd` 扩展。换行符变化也会改变摘要。普通空目录不计入清单。

清单不记录文件内容、绝对路径、账户、环境变量或自检输出。打包目录不得夹带私有配置。工具会拒绝链接、联接点、特殊文件以及名为 `private`、`.env` 或以 `.env.` 开头的条目。

## 2. 只读校验

把构建成功时输出的版本号输入下列命令。只读检查不会启动 exe，也不会改变版本标记。

```powershell
$python = '.\.venv\Scripts\python.exe'
$version = Read-Host '输入刚刚构建的 UTC 版本号'
& $python -X utf8 -I -S -B scripts/switch_runtime.py --verify $version
if ($LASTEXITCODE -ne 0) { throw '完整性检查失败，停止切换' }
```

校验从本地目录枚举文件，逐项比对路径和摘要。缺失、新增、改名、内容变化、清单损坏或版本号不匹配都会失败。旧包缺少旁车也会失败。仅凭 `--verify` 成功不能确认程序能够运行。

两份清单都保存在发布目录中。它们能发现文件与构建记录不一致，无法认证发布者。若整个包连同清单都被替换，应使用独立保管的可信副本核对。构建和选择期间应避免其他程序改写发布树。现有宿主仍按原来的两字段描述读取程序，完整性检查不会自动覆盖每次派发。

## 3. 选择和回退

确认目标程序与现有数据结构及协议兼容后，再单独执行选择。

```powershell
& $python -X utf8 -I -S -B scripts/switch_runtime.py $version
if ($LASTEXITCODE -ne 0) { throw '选择失败，请核对版本标记' }
```

显式选择和回滚到打包版本，都会先完整校验，随后运行该版本的 `doctor`，最后再次核对文件和清单。自检须在 55 秒内以退出码 0 返回 JSON，`ok` 和 `packaged` 必须均为布尔值 `true`，`dashboard_identity` 必须为 `home-sha256-24`。旧看板无法声明支持 `X-Foresight-Instance` 时会被拒绝。这里检查的是程序声明的能力，不会连接正在运行的看板。

构建选项 `-Activate` 会在新包发布后自动执行上述选择。若选择失败，新包仍保留，原选择继续生效。重复选择当前版本仍会校验，但不会覆盖回滚历史。

需要回退到上一次选择时执行以下命令。成功后再执行一次会切回刚才的版本。

```powershell
& $python -X utf8 -I -S -B scripts/switch_runtime.py rollback
```

当旧包无法重新选入，且已确认项目源码和依赖可用时，可明确选择源码运行。

```powershell
& $python -X utf8 -I -S -B scripts/switch_runtime.py source
```

选择 `source` 只检查项目的 `.venv/Scripts/python.exe` 是否存在，不验证第三方依赖。回滚目标为 `source` 时采用相同条件。

## 4. 异常处理

- 版本状态保存在 `data/nextgen/runtime.version` 和 `previous.version`。前者缺失时默认为 `source`。后者缺失时不能执行 `rollback`。
- `selected()` 只在旁车缺失时允许按旧格式校验当前 exe。存在但损坏的旁车会使查询失败。若新版旁车丢失，仅凭旧描述无法区分新旧包，应执行 `--verify` 核实并从可信来源重新构建。
- 写入时使用系统文件锁 `runtime.switch.lock`。进程关闭文件后自动释放锁，锁文件存在不代表有人正在写入。发现其他切换已改动标记时，本次操作会退出。核对最新状态后再决定是否重试。
- 工具先原子替换历史标记，最后原子替换当前标记。最后一步发生常规写入错误时会尝试恢复原历史。两个文件不构成跨文件事务。若出现断电、进程被强行终止或恢复写入失败，先分别核对两个标记，再显式选择已验证的版本，避免盲目连续回滚。
- 涉及数据库或协议变更时，须另行验证数据兼容与恢复方案。程序回退不会撤销数据迁移。
