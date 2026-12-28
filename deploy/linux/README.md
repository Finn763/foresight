# Foresight Linux 私有部署包

供一台由你管理、已有 systemd 和 PostgreSQL 的 Linux 主机使用。个人电脑可通过可信 SSH 回环转发查看看板或运行 pi 只读查询，本地模型和主机账本分开。完整步骤和异常处理见 [Linux 值守手册](../../docs/linux-v2.md)。

默认禁止调度进程出网，关闭模型、搜索和自主建题，日、月上限均为 0 元。看板固定监听 `127.0.0.1:8765`。不包含云资源、证书申请、付费账户、Windows 任务或自动启用操作。

| 入口 | 用途 |
| --- | --- |
| `release.py pack FILE.tar.gz` | 在项目根用 Python 3.12 或 3.13 按白名单打包源码，输出 SHA-256，拒绝覆盖 |
| `release.py wheels DIRECTORY --python 3.12` | 仅在联网准备机显式运行。准备 CPython 3.12 或 3.13 的 Linux x86-64 依赖，逐个核验摘要 |
| `release.py install VERSION` | 管理员在指定 Linux 主机首次安装。需要预先创建同名 `foresight` 用户、组和专库 |
| `release.py update VERSION` | 停机后用新源码创建全新的版本目录和虚拟环境，保留旧版本 |
| `release.py rollback VERSION` | 停机后切回本机已有版本及配套单元，不回退数据库 |
| `admin.py init / check / backup / migrate / restore` | 服务账号下显式操作专库，参数见手册。`ready` 供 systemd 启动前校验 |
| `verify.py` | 只读核验监听范围、两类 HTTP 健康、零预算、恢复锁和紧急队列 |
| `systemd/` | 主调度、紧急核验、内部看板、独立巡检和巡检定时器 |
| `foresight.conf.example`、`free-feeds.conf` | 首装配置与可选的免费数据出站配置，后者不会自动安装 |

在开发机的项目根，仅生成源码包即可。下面示例使用 Windows 项目解释器。生成的 `dist/` 不进入版本控制。重新打包请换用新文件名。

```powershell
New-Item -ItemType Directory -Force -Path deploy/linux/dist | Out-Null
& .venv/Scripts/python.exe -I -S -B -X utf8 deploy/linux/release.py pack deploy/linux/dist/foresight-src.tar.gz
```

服务器先比对单独保存的源码包摘要。安装与更新默认运行 `uv sync --frozen --no-dev` 并附加 `--offline`，缓存缺失时停止。只有管理员显式加 `--fetch` 才允许 uv 获取依赖。

空缓存的 x86-64 主机可以另带离线依赖目录。在联网准备机运行下列命令，按目标主机的系统 Python 选择 3.12 或 3.13。只从锁文件列出的官方软件包存储下载。此命令不收集本机模型、配置、缓存或数据。

```powershell
& .venv/Scripts/python.exe -I -S -B -X utf8 deploy/linux/release.py wheels deploy/linux/dist/wheels-312 --python 3.12
```

通过已有可信通道把该目录和源码包交给目标机。系统的 PostgreSQL、uv 和 Python 需另备。以 `/mnt/foresight/wheels-312` 为例，在已验证并解压的源码根目录执行下列安装命令。

```bash
sudo /usr/bin/python3 -I -S -B -X utf8 deploy/linux/release.py install r1 --wheelhouse /mnt/foresight/wheels-312
```

更新时也可使用 `--wheelhouse`。安装器先核对运行与构建依赖的文件名、来源和 SHA-256，再检查实际参与安装的临时副本。运行依赖按 `uv.lock` 导出的带摘要清单安装，项目从同一份源码构建。全程关闭索引、外部下载和解释器下载。与 `--fetch` 互斥。目录中不能混入其他版本、临时文件或额外软件包。

**安装完成仍是停机状态。** 先核验专库和来源，确认其他机器已停止生产调度，再由管理员明确启用。离线空库没有新鲜证据，业务健康会降级，请保留告警。
