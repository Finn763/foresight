# Windows x64 个人运行时

在项目根目录打开 PowerShell，使用 64 位 Python 3.12 或 3.13。安装器只依赖标准库，默认只读、离线。它只管理所选的程序和模型，不加载 `.env`，不访问 `private`，不注册系统服务，不初始化数据库，也不启动推理进程。

## 先检查已有文件

```powershell
$py = '.\.venv\Scripts\python.exe'
$installer = '.\scripts\install_runtime.py'
& $py $installer --check
& $py $installer --check-downloads
```

- `--check` 检查安装后的程序目录及 GGUF。省略操作时执行同一检查，无需保留 ZIP。
- `--check-downloads` 检查 ZIP 和 GGUF 的字节数与 SHA256，并直接从 ZIP 流式复算待安装文件的目录摘要，不写出文件。
- 两种检查都默认覆盖全部四项。只装了部分组件时，请指定对应选项，例如 `& $py $installer --check --postgres --llama-cpu --model`。退出码 `0` 表示全部选中项通过，`1` 表示检查或安装失败，`2` 表示参数有误。

默认数据目录为项目下的 `data/nextgen`。可用 `--home D:\ForesightData` 指定其他数据目录，脚本会在其下使用 `runtime`。请传入数据目录本身。若应用单独配置了 `local_home`，模型和 llama.cpp 的 `--home` 应指向该目录，PostgreSQL 仍使用应用的 `home`。

## 按需安装

只有同时给出 `--install`、组件选项和 `--download` 才允许联网。按需求选一行执行。全套首次下载约 3.19 GB，含保留的 ZIP 和展开文件约占 3.49 GB，另需为数据库、日志和备份预留空间。

| 需求 | PowerShell 命令 |
| --- | --- |
| 仅个人 PostgreSQL | `& $py $installer --install --postgres --download` |
| CPU 推理与模型 | `& $py $installer --install --llama-cpu --model --download` |
| Vulkan 推理、独立 CPU 回退与模型 | `& $py $installer --install --llama-vulkan --llama-cpu --model --download` |
| 只取模型 | `& $py $installer --install --model --download` |
| 全套 | `& $py $installer --install --all --download` |

已安装且摘要正确的目标会复用。缺少目标时，脚本先找本地包，只有文件缺失且允许下载时才请求固定的 HTTPS 地址。损坏的旧文件会导致操作停止，脚本不会覆盖它。下载的 ZIP 保存在 `runtime`，GGUF 直接作为模型使用。

### 离线搬运

把下表中需要的原始 ZIP 和 GGUF 放在同一个本地目录。保持原文件名，PostgreSQL 也兼容旧名 `postgres-18.7.zip`，两者同时存在时优先使用官方文件名。以下示例假设已准备好全套文件。

```powershell
$bundle = 'D:\ForesightBundle'
& $py $installer --check-downloads --source-dir $bundle --all
if ($LASTEXITCODE -ne 0) { throw '离线包校验失败' }
& $py $installer --install --source-dir $bundle --all
if ($LASTEXITCODE -ne 0) { throw '安装失败，请保留现有数据并检查错误' }
& $py $installer --check --all
```

`--source-dir` 与 `--download` 互斥。外部 ZIP 保留在源目录，模型复制后会再次校验。若文件已放在 `<home>/runtime`，可省略 `--source-dir`。安装只检查当前需要使用的包，完整验包请单独运行 `--check-downloads`。

## 固定版本、来源和许可

| 组件 | 文件名 | SHA256 |
| --- | --- | --- |
| PostgreSQL 18.7，EDB 构建 4 | `postgresql-18.7-4-windows-x64-binaries.zip` | `c9bf7cec5fc3943bd89a3212db22d23394b1b14fa021432395bd1cbd05e77347` |
| llama.cpp b13729 CPU | `llama-b13729-bin-win-cpu-x64.zip` | `3b6294cce190079e62d8d331557991d0ce88108451f1d34b4b187679eb6e1f4a` |
| llama.cpp b13729 Vulkan | `llama-b13729-bin-win-vulkan-x64.zip` | `7d44fb73f38344cdcf69d92e1617586d34074e32ac7ec53c9c27d924f772edb2` |
| Qwen3.5-4B，Unsloth Q4_K_M | `Qwen3.5-4B-Q4_K_M.gguf` | `00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4` |

- [PostgreSQL 18.7 发布记录](https://www.postgresql.org/docs/release/18.7/)及 [PostgreSQL License](https://www.postgresql.org/about/licence/)。Windows 二进制由 [EDB](https://www.enterprisedb.com/download-postgresql-binaries) 提供，可核对[该构建的校验文件](https://get.enterprisedb.com/postgresql/postgresql-18.7-4-windows-x64-binaries.zip.sha256)。
- [llama.cpp b13729 发布页](https://github.com/ggml-org/llama.cpp/releases/tag/b13729)、[各平台文件及 SHA256](https://github.com/ggml-org/llama.cpp/releases/expanded_assets/b13729)和[该版本的 MIT 许可](https://github.com/ggml-org/llama.cpp/blob/b13729/LICENSE)。
- [Qwen 官方原模型](https://huggingface.co/Qwen/Qwen3.5-4B)与 [Unsloth 的 GGUF 文件页](https://huggingface.co/unsloth/Qwen3.5-4B-GGUF/blob/e87f176479d0855a907a41277aca2f8ee7a09523/Qwen3.5-4B-Q4_K_M.gguf)均标注 Apache-2.0。下载固定到 Unsloth 提交 `e87f176479d0855a907a41277aca2f8ee7a09523`，核对文件页的 SHA256，勿误用 Xet hash。

这些是主项目的许可。请保留原始包内的版权与第三方许可声明，包括 EDB 的 `pgsql/server_license.txt` 和 llama.cpp 包内的 `LICENSE-LLVM-OpenMP`。项目仅提供下载脚本，未把二进制或模型嵌入代码。

## 目录与完整性

以下路径均相对 `<home>/runtime`。

| 选项 | 入口和依赖 |
| --- | --- |
| `--postgres` | `pgsql/bin/pg_ctl.exe`、`initdb.exe`、`postgres.exe` 及 `pgsql/{bin,lib,share}` 的全部 1,593 个文件。跳过 pgAdmin 等无关目录。 |
| `--llama-vulkan` | `llama/llama-server.exe` 及同目录 DLL 等，共 53 个文件。 |
| `--llama-cpu` | `llama-cpu/llama-server.exe` 及同目录文件，共 52 个。若主目录 `llama` 缺失，同一份 CPU 包还会生成一份完整的主目录。 |
| `--model` | `Qwen3.5-4B-Q4_K_M.gguf`，共 2,740,937,888 字节，与 `local.py` 的 `MODEL_SHA` 一致。 |

`local.py` 在选择 CPU 回退前会先检查主入口。已有正确的 Vulkan 主目录时，追加 CPU 版会保留 Vulkan。若从仅 CPU 改用 Vulkan，旧的 CPU 主目录会阻止覆盖。可在新的独立目录中安装两个构建与模型，并把应用的 `local_home` 指向该目录，原数据库位置保持不变。

安装目录的摘要由上表校验通过的 ZIP 独立计算。按相对路径排序，逐项拼接 UTF-8 路径（分隔符用 `/`）、一个零字节、文件 SHA256 的 32 字节原值，再对整体计算 SHA256。预期值固定在脚本的 `PACKAGES` 中。修改文件、遗漏 DLL 或混入额外文件都会导致检查失败。

## 失败与恢复

1. 安装器在 `runtime/.install-runtime.tmp` 独占暂存，校验包后才解压，并重新核对落盘内容。所有选中项准备完成后才发布。校验失败、下载中断或磁盘不足时，不会用半成品替换现有程序。
2. 同卷重命名保证每个文件或目录单独原子可见。多个目标依次发布，期间请勿并行启动服务。若后续重命名失败，脚本逆序撤回本次新增且身份与内容仍一致的目标。被占用、替换或改写的目标会保留并报告回滚不完整。
3. 突然断电或强制结束进程可能留下暂存目录和部分已发布的完整目标。先确认没有安装器运行，保留现场，将残留暂存目录移到独立备份位置，再运行只读检查。确认已有目标无误后，用同一组选项补齐缺项。遇到不匹配的目标，请先保留原件，改用空目录验证，切勿清空整个数据目录。

## 安装之后可选的初始化

以下操作会写入私有数据并启动进程，需另行决定是否执行。示例使用默认目录及已安装项目依赖的虚拟环境。已有数据库时使用 `status` 或 `start`。仅在首次创建独立集群时执行 `init`，该命令会限制私有目录权限并创建凭据，默认监听 `127.0.0.1:58765`。

```powershell
& $py .\scripts\private_postgres.py init
& $py .\scripts\private_postgres.py status
```

本地模型初始化会复核 GGUF、按需生成访问密钥并启动 `127.0.0.1:58766`。以下示例用 CPU。已安装 Vulkan 且驱动可用时可去掉 `cpu=True`，交由应用根据可用内存选择。

```powershell
@'
from pathlib import Path
from predictor.nextgen.common import Config
from predictor.nextgen.local import ensure

config = Config.model_construct(home=Path("data/nextgen"), local_home=None)
ensure(config, init=True, cpu=True)
'@ | & $py -
```

## 实测边界

2026-12-27 在 Windows x64、Python 3.13.14 上对现有三个 ZIP、三个程序目录和 GGUF 做了只读校验，全部匹配。安装、离线导入、网络异常、损坏包、重复安装、目标冲突和回滚使用临时目录及合成小文件验证。本次未联网下载大文件，未改动真实运行时或私有数据，未初始化或启动服务。文件检查结果不能证明驱动兼容性、端口可用性或模型推理性能。

Windows 安装器在一轮全量测试中遇到过临时目录改名被拒绝。针对系统错误码 5、32、33，最多执行六次原子改名，等待从 25 毫秒起依次加倍。每次重试前重新核对目录、原文件身份、内容与目标是否为空。出现其他目标、内容被改动或持续占用时停止，保留已存在文件，按原有归属规则回滚。12 个对应的模拟用例覆盖锁释放、持续占用、目标被抢占和源文件被改动。

## 模型文件与可提交内存

安装和冷启动都校验 GGUF 文件的完整 SHA-256。热请求复用与文件标识、大小和修改时间绑定的核对记录。文件发生变化时先重新核验，不能只依赖模型服务返回的名称。回环认证仍要求使用专用密钥。以上措施用于识别错装和意外改动，无法防范掌握主机管理权限并同时替换本地程序和资料的人。

Windows 启动时查看系统可提交内存。小于 1,750 MiB 则暂缓并报告 `local_low_memory`。低于 8,192 MiB 使用 CPU，低于 6,144 MiB 的 CPU 启动还会关闭权重重排并使用内存映射。继续使用同一份模型、12,288 个上下文位置、相同精度的缓存与认证。不会自动切换到收费服务。不应据此保证同一条自然语言回答的字面内容完全相同。

在独立安装目录、不同回环端口使用相同短请求，分别选择两种 CPU 参数进行实测。内存映射模式完成时进程私有内存为 773,398,528 字节，普通模式为 2,138,148,864 字节。启动分别用时 17.415 秒与 9.317 秒。两次均返回要求的 `READY`。本次人为选择参数以便对照，机器可提交余量当时均大于 7,000 MiB。一次观测不能推断吞吐、稳定性或预测能力。记录在 `data/nextgen/verify/lowmem-1836/out.json`。
