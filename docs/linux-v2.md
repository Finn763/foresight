# Linux 常在线私有部署与核验

适用于本仓库的源环境。交付物在 [deploy/linux](../deploy/linux/README.md)。以下主机命令仅供管理员在选定的 Linux 服务器上手工执行。代码包不会开通云资源、购买服务、修改防火墙或在个人电脑注册任务。

## 1. 先确定写入边界

| 位置 | 责任与边界 |
| --- | --- |
| 个人电脑 | 保留开发环境和历史归档。无需生产 DSN、模型密钥或实时数据库副本。仅用于源码打包、离线测试和 SSH 隧道。 |
| 一台 Linux 主机 | 唯一生产调度者。主循环每 300 秒调度一次，紧急循环每 60 秒只核对到期真值和冻结后报价。两者属于同一个生产实例，使用同一专库和数据目录。 |
| 服务器 PostgreSQL | 专库 `foresight`，专用非超级用户 `foresight`，Unix 套接字 `/run/postgresql`，端口号 5432，peer 认证。不需要对外提供数据库 TCP 端口。 |
| 内部看板 | `predictor.nextgen.cli dashboard` 使用内部模式，固定 `127.0.0.1:8765`。没有登录认证，服务器及隧道客户端都应只允许可信用户使用。 |
| 独立巡检 | 单独的系统 Python 和 timer 检查依赖、主心跳、看板及紧急队列。本机断电时须由另一台已有设备发现。 |

**交接前暂停原实例。** 在原机核对并停用会写入生产的 Windows 计划任务、常驻程序、旧版轮次、Pi 写工具和手工 `cycle`，等待在途作业结束。确认没有另一台服务器、容器、cron 或用户级 systemd 在调度。记录停写时间、最后一次成功、备份摘要和未结费用。先交接，再允许新实例接单。回切前执行相同的反向检查。`cycle.lock`、`urgent.lock` 仅限同一文件系统，PostgreSQL 的事务锁也不能选举跨主机唯一调度者。

不要同步整个工作区、`.env`、`private/`、`data/`、个人密钥、旧虚拟环境、任务 XML、数据库目录或 Windows 运行时。开发和生产不共享数据盘、配置、备份写目录或账单。严禁用双向文件同步、复制活库文件或并跑两套计划来做故障转移。

## 2. 打包与前置检查

有三种依赖准备方式。已有完整 uv 缓存时使用默认离线安装。允许目标机主动下载时，安装或更新命令可显式加 `--fetch`。断网且没有预热缓存时，在准备机执行 `deploy/linux/release.py wheels`，带上匹配目标系统 Python 的完整目录，安装或更新时加 `--wheelhouse`。详见[离线依赖准备](../deploy/linux/README.md)。当前覆盖 Linux x86-64、CPython 3.12 和 3.13 的二进制包选择。Ubuntu 系统依赖和 uv 自身不包含在这个目录中。

开发机只需运行 [打包命令](../deploy/linux/README.md)。`pack` 逐项收录 `pyproject.toml`、`uv.lock`、两个 Python 脚本、应用 Python/SQL、看板静态资源及本部署包，含工作区中尚未提交的源码。应先审查源码，打包时暂停编辑。通过既有安全通道传包，把 SHA-256 单独保存在可信位置。摘要检查只能验证与可信副本一致。

服务器需具备 systemd 系统实例、`/usr/bin/python3` 3.12 或 3.13、`/usr/bin` 或 `/usr/local/bin` 下可用的 uv、iproute2 的 `ss`、PostgreSQL 客户端和已管理的本机 PostgreSQL。核对 UTC 校时、空间、主机访问控制及现有 SSH 主机指纹。仅使用授权的私有服务器。不要为看板或 PostgreSQL 新建公网入口。

```bash
/usr/bin/python3 --version
uv --version
systemd-analyze --version
timedatectl status
ss -ltn
sha256sum foresight-src.tar.gz
```

先人工比对摘要。确认归档可信后在新的空目录解压，勿覆盖运行目录。以独立服务账号运行，下面以 Debian 系可用的命令为例。创建账号和库只做一次，重装或有同名对象时先核实归属。

```bash
mkdir foresight-src-r1
tar --no-same-owner -xzf foresight-src.tar.gz -C foresight-src-r1
cd foresight-src-r1
sudo useradd --system --user-group --no-create-home --home-dir /var/lib/foresight --shell /usr/sbin/nologin foresight
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -d postgres <<'SQL'
CREATE ROLE foresight LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE DATABASE foresight OWNER foresight TEMPLATE template0 ENCODING 'UTF8';
REVOKE ALL ON DATABASE foresight FROM PUBLIC;
SQL
sudo -u foresight psql -X -h /run/postgresql -p 5432 -U foresight -d foresight -c 'SELECT current_database(), current_user, inet_server_addr() IS NULL AS local_socket'
```

核对输出为 `foresight`、`foresight`、`t`。确认本机认证规则允许 `local foresight foresight peer`，数据库服务端的系统账号是 `postgres`，角色无额外特权或组继承。若用专用集群，可配置仅 Unix 套接字。共享集群不要擅自改变其他业务的监听或认证。该账号需要在自己的空库创建 `foresight_v1` schema、表、函数及不可变触发器。未提供远程、口令或 SQLite 回退。

## 3. 首装与离线验收

版本名示例为 `r1`。首装和更新默认从 `/var/cache/foresight-uv` 的预置缓存构建环境。缓存需匹配服务器系统、架构、Python、锁文件和构建依赖。无缓存且管理员明确允许获取依赖时，在 **install 或 update 命令末尾** 加 `--fetch`。这只改变本次 uv 的联网选项。失败时保留现场，修复原因后选用新的版本名。请仅安装经过审查的源码与依赖，构建过程具有管理员权限。

```bash
sudo /usr/bin/python3 -I -S -B deploy/linux/release.py install r1
cd /opt/foresight/current
sudo systemd-analyze verify /etc/systemd/system/foresight*.service /etc/systemd/system/foresight-watchdog.timer
sudo -u foresight env -i PATH=/usr/bin:/bin .venv/bin/python -I -B -X utf8 deploy/linux/admin.py init
sudo -u foresight env -i PATH=/usr/bin:/bin .venv/bin/python -I -B -X utf8 deploy/linux/admin.py check
```

**首次从已有备份迁入时跳过 `init`**，按第 7 节恢复到新的专库和目录。`init` 只接受空目录及空专库。`check` 核对账本、证据对象、预算和费用锁。安装、切换和回滚只准备代码和单元并重载 systemd 定义，不自动启用、启动或迁移账本。首次安装中断后先核对已生成的账号、目录、配置、受管文件和 `current`，切勿清空数据后盲目重装。

| 位置 | 用途 |
| --- | --- |
| `/opt/foresight/releases/r1` 和 `/opt/foresight/current` | root 管理的版本和当前链接。每版独立 `.venv`，在最终目录执行 `uv sync --frozen --no-dev`，不下载 Python。 |
| `/etc/foresight/foresight.conf` | `root:foresight`，0640，逐行 `KEY=value`。不支持 shell、引号或扩展键。环境指定 `FORESIGHT_HOME` 和 `FORESIGHT_DATABASE_URL`，无口令。更新保留原配置。 |
| `/var/lib/foresight/nextgen` | 0700，含证据、心跳、紧急核验、报告、告警、恢复标记。`active-protocol` 在初始化或恢复成功后绑定数据库名、OID 和协议。 |
| `/var/lib/foresight/backups` | 0700，默认保留 14 份该来源的托管归档。应用状态和备份独立于版本目录。 |
| `/opt/foresight/monitor` | 独立的 `scripts/watchdog.py` 和 `verify.py` 副本，业务链接或虚拟环境损坏时仍能报告。 |

默认 `FORESIGHT_OFFLINE=true`、`FORESIGHT_PROVIDER=none`，模型与搜索关闭，`FORESIGHT_DAILY_CNY=0`、`FORESIGHT_MONTHLY_CNY=0`，每日自主建题上限为 0。主循环带 `--existing`，两个工作进程均限制为 Unix 套接字，并使用独立网络命名空间。看板固定回环且单元额外限制 IP。启动前会拒绝非零上限和付费后端。`--existing` 只抑制新增面板和发现调度，已有队列仍会被消费。含待联网任务的恢复实例应保持停机，直至完成核查。

### 可选的免费数据出站

默认离线只能验收安装和账本，无新鲜数据时会持续 `degraded`。确需常在线采集免费数据时，经管理员确认，在停机期间将配置文件中的 `FORESIGHT_OFFLINE` 改为 `false`，只为两个工作单元安装下列 drop-in。该选择允许工作进程的 IP 出站，取消主循环 `--existing`，可能请求外部数据源。它本身不限制目标域名，按需另设服务器出站白名单。看板和巡检不变，模型、付费、搜索和自主建题依然关闭。数据源可用性、授权和配额需另核实。

```bash
sudoedit /etc/foresight/foresight.conf
sudo install -D -m 0644 deploy/linux/free-feeds.conf /etc/systemd/system/foresight.service.d/free-feeds.conf
sudo install -D -m 0644 deploy/linux/free-feeds.conf /etc/systemd/system/foresight-urgent.service.d/free-feeds.conf
sudo systemctl daemon-reload
sudo systemctl cat foresight.service foresight-urgent.service
```

退回离线时停机，将上述两个 `free-feeds.conf` 分别改名为 `free-feeds.conf.disabled`，恢复 `FORESIGHT_OFFLINE=true`，重载单元并复核有效配置。更新或回滚不会清理 drop-in。

## 4. 单写者启用与验收

以下是**服务器管理员的显式上线动作**。启用前完成专库核验、交接和费用核对。先启动验收，通过后再启用开机运行。

```bash
sudo systemctl start foresight.service foresight-urgent.service foresight-dashboard.service
sudo systemctl start foresight-watchdog.timer
systemctl is-active foresight.service foresight-urgent.service foresight-dashboard.service foresight-watchdog.timer
systemctl list-timers --all foresight-watchdog.timer
ss -H -ltn 'sport = :8765'
sudo -u foresight /usr/bin/python3 -I -S -B -X utf8 /opt/foresight/monitor/verify.py
sudo systemctl start foresight-watchdog.service
sudo journalctl -u foresight-watchdog.service -n 20 --no-pager
```

- 仅应见到 `127.0.0.1:8765` 一条监听。若有通配地址、其他地址或重复监听，立即停看板、核对占用者和覆盖配置。不要开放反向代理或做公网映射。
- 等待主循环和紧急循环至少各完成一次。`verify.py` 返回 0 和 `ok=true` 才表示本轮全部通过。它直连回环，不跟随代理或重定向，检查 `/api/health` 的 `X-Foresight: private-v2`、业务状态、`/api/v2/health` 的 PostgreSQL、心跳小于 1200 秒、零日月预算及费用锁，再检查 `verifier-cycle.json` 的 UTC 完成时间不超过 300 秒且无异常任务。
- 仅进程存活、HTTP 200 或 `verifier-cycle.json` 更新都不代表主循环健康。`--serve` 会捕获单轮异常并继续睡眠。`--seconds` 限制领取作业的时间，不能中断已开始的作业。紧急队列仅领取 `resolve` 和 `quote`，不会刷新 `heartbeat.json`。
- 空库、无近期成功、证据过旧、失败、任务积压或恢复后尚未对账均可能返回非零。保留故障信号，先查 journal 和 `admin.py check`，不要改时间戳或写假心跳。若业务要求长期完全离线，不能将此配置视作通过在线数据验收。

确认满足上线要求后，由管理员选择开机启用。

```bash
sudo systemctl enable foresight.service foresight-urgent.service foresight-dashboard.service foresight-watchdog.timer
```

个人电脑用现有 SSH 账号打开隧道。将 `ops@server.example.invalid` 换成已核实的服务器地址，不使用服务账号登录。

```bash
ssh -N -T -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:127.0.0.1:8765 ops@server.example.invalid
```

只在个人电脑打开 `http://127.0.0.1:18765/`。SSH 会话结束隧道即关闭，不影响服务器运行。不要加 `-g`，不要把本地转发绑定到所有网卡。

### 用个人电脑的 pi 读取主机

在 `/opt/foresight/current` 使用与 `check` 相同的环境执行 `sudo -u foresight env -i PATH=/usr/bin:/bin .venv/bin/python -I -B -X utf8 deploy/linux/admin.py reader-id`。命令先核对生产专库、所有者、目录和协议，再给出 32 位标识。通过已验证的 SSH 会话在个人电脑上使用 `--reader`。如上面的隧道已绑定 18765，使用这个本地端口。若它已用于本机的其他看板，另选空闲端口。详见[只读连接步骤](pi-install-v2.md#从个人电脑读取常在线主机)。

## 5. 独立监测、日志和备份

巡检由 `foresight-watchdog.timer` 在开机约 2 分钟后触发，之后每 5 分钟触发。独立系统解释器用 `-I -S` 执行 `scripts/watchdog.py`，另起子进程检查业务环境，读取主心跳，检查距最近成功不超过 10800 秒。该脚本退出 1 表示故障，2 表示参数或告警写入故障。首次检查失败时 oneshot 已失败，第二个 `verify.py` 不执行，可单独手工运行。第一步告警写入 `nextgen/alerts`，第二步故障码记录在 journal。`COST_REVIEW_REQUIRED` 表示费用锁、异常或缺字段，不能据此自行解锁。

独立进程仍可能与主服务一起断电。另一台已有可信设备可单独复制 `scripts/watchdog.py`，使用另一解释器、独立触发源和本地告警目录，通过受控只读文件通道只取得原始 `heartbeat.json`。例如在监测设备执行下列一次检查。不得公开共享生产目录。文件复制失败要保留原时间戳并告警。不要把两种 HTTP 健康摘要当作完整心跳。没有第二台设备时需明确记录整机盲区。程序不向外部发送通知。

```bash
python3 -I -S -B -X utf8 watchdog.py --heartbeat /mnt/readonly/heartbeat.json --skip-deps --alert-dir ./alerts --max-age-seconds 1200 --max-success-age-seconds 10800 --json
```

主循环每 UTC 日安排 `backup` 及 `analytics`，无需额外生产调度器。核查任务成功、归档生成时间、磁盘余量和异机副本。`analytics` 是审计快照，不能用作恢复包。升级前另做一次受控备份。

```bash
cd /opt/foresight/current
sudo -u foresight env -i PATH=/usr/bin:/bin .venv/bin/python -I -B -X utf8 deploy/linux/admin.py backup
sudo journalctl --disk-usage
umask 077
mkdir -p "$HOME/foresight-logs"
cd "$HOME/foresight-logs"
sudo journalctl -u foresight.service -u foresight-urgent.service -u foresight-dashboard.service -u foresight-watchdog.service --since '24 hours ago' --utc --no-pager > "foresight-$(date -u +%Y%m%dT%H%M%SZ).log"
```

日志导出应在管理员可写的独立受限目录执行，勿写入代码树。按现有主机策略设置 journal 持久化、空间和保留期。把日志、告警、报告和 ZIP 归档存入有保留期的独立加密存储，分开保存可信 SHA-256、版本、时间、对象数、表计数和配置变更记录。日志可能含题目、异常或任务标识，导出前审查脱敏，禁止对外公开。ZIP 本身未加密。定期用空专库演练恢复并抽查证据回放。详见 [备份与恢复](recovery-v2.md) 和 [巡检约定](ops-v2.md)。

## 6. 停机、更新和代码回滚

先暂停其他触发源并确认在途作业已结束。维护期间禁用开机启用项，避免意外重启后提前接管。先停 timer 再停服务，留意中断作业的租约和费用。

```bash
sudo systemctl disable --now foresight-watchdog.timer
sudo systemctl stop foresight-watchdog.service
sudo systemctl disable --now foresight.service foresight-urgent.service foresight-dashboard.service
cd /opt/foresight/current
sudo -u foresight env -i PATH=/usr/bin:/bin .venv/bin/python -I -B -X utf8 deploy/linux/admin.py backup
```

保存可信备份后，进入另一个已验签或核对摘要的新源码目录，按下列顺序操作。每次切换后重新 `cd`，原 shell 工作目录仍可能指向旧版。

```bash
sudo /usr/bin/python3 -I -S -B deploy/linux/release.py update r2
cd /opt/foresight/current
sudo -u foresight env -i PATH=/usr/bin:/bin .venv/bin/python -I -B -X utf8 deploy/linux/admin.py check
```

若确实新增了经审查的兼容迁移，先在隔离副本演练。确认备份后手工运行 `admin.py migrate`，再 `check`。不得以 `init` 或忽略错误绕过迁移摘要不一致。受管单元直接改动会阻断更新，保留本地设置请用 drop-in。发布脚本在检查到活动单元时拒绝切换，更新或回滚校验失败时尝试恢复原版本和受管单元。遇到掉电或磁盘故障仍须核对 `readlink -f /opt/foresight/current` 和 `systemctl cat`。

切回旧版本需保持全部单元停机。此命令不下载依赖，不回滚配置、账本、证据或费用。

```bash
sudo /usr/bin/python3 -I -S -B /opt/foresight/current/deploy/linux/release.py rollback r1
cd /opt/foresight/current
sudo -u foresight env -i PATH=/usr/bin:/bin .venv/bin/python -I -B -X utf8 deploy/linux/admin.py check
```

只有旧版仍识别现有迁移且检查通过时才能按第 4 节恢复。否则保持停机，回到匹配版本，或按下一节在新专库恢复兼容快照。切换后已有新增写入时先核清增量，不能用旧快照覆盖生产。

## 7. 恢复与费用保护

1. 保持所有写者停机，退回离线配置。使用与归档协议和迁移摘要匹配的版本。保留原库和证据目录。参考第 2 节另外创建空库 `foresight_r3`，所有者仍为 `foresight`，同样撤销 PUBLIC 权限并检查 peer 认证。不要预先在目标上 `init`。归档需由服务账号可读，置于目标目录之外。
2. 将 `ARCHIVE` 和 `SHA256` 设为受控归档绝对路径及备份时独立保存的 64 位小写摘要。用下列命令恢复。`admin.py` 显式构造新的 PostgreSQL 目标，调用 `backup.restore`，核查费用锁后才绑定目录。恢复回执应为 `target_engine=postgresql`，检查 `counts`、`objects`、`requeued`，另抽查实际冻结记录。失败或中断时保留现场，重新选空目标，不要删中断标记。
3. 核验通过后，停机状态下将原 `nextgen` 改名留档，把 `/var/lib/foresight/restore-foresight_r3` 同卷改名为 `/var/lib/foresight/nextgen`，再用 `sudoedit` 将配置 URL 中的库名换为 `foresight_r3`，保留其他参数。确认没有同名目标、目录不是链接、归属权限正确，重新执行 `admin.py check`。失败时保持停机，成对恢复原目录和原库名。
4. 核对 `recovery.json` 中的来源、恢复时间和布尔值 `paid_calls_blocked=true`。`objects/.foresight-restore` 仍在时视为中断。两种标记都不能手动删除以绕开保护。恢复把旧运行租约转为待重试，不补造过期预测。备份之后发生的扣费不会自动回到账本。
5. 按 UTC 日、月逐笔核对供应商账单、在途预留、未知回执、超额和冲突，尤其核查 `pending`、`uncertain`、`overrun`、`billing_conflicts`、`recovery_blocked` 和 `blocked`。不确定时保持锁定。即使其他环境经授权恢复付费，也只能按原日/月限额扣除快照外支出后的剩余额度执行，不能重置全额或跨机器重复消费。人工对账与解除恢复锁遵循 [费用手册](metering-v2.md)，本包不提供自动解锁或提额，日、月上限始终为零。

```bash
cd /opt/foresight/current
sudo -u foresight env -i PATH=/usr/bin:/bin .venv/bin/python -I -B -X utf8 deploy/linux/admin.py restore "$ARCHIVE" "$SHA256" foresight_r3
```

## 8. 接口差异与隔离测试

- `scripts/service.py` 在 Linux 上不负责拉起 PostgreSQL 或看板。`--urgent` 不初始化专库，需要先成功初始化或恢复。两条循环各自持锁，紧急核验写 `verifier-cycle.json`。
- Windows 监管程序另写 `watchdog.json` 供看板折叠已恢复告警。独立 `scripts/watchdog.py` 只输出结果并写告警文件。Linux 上以巡检记录和本轮退出码判断恢复，核实后手动确认历史横幅。
- `foresight-lab --home` 会清掉环境中的数据库 URL，普通 CLI 的 `restore --target` 也不会直接沿用 PostgreSQL DSN。这里由配置传递 `FORESIGHT_HOME`，并显式创建恢复目标。`active-protocol` 同时影响主循环的缺库保护和看板的心跳、告警路径。
- 业务配置默认支持读取工作目录的 `.env`，发布白名单不包含它，禁止手工补入。Windows 专用安装脚本、打包程序和常驻任务均不用于 Linux。
- 隔离测试以 `tests/nextgen/test_linux_deployment.py` 为准。它检查源码接口、配置与 libpq 参数解析、实际 watchdog 对合成心跳的判定、模拟发布和回滚、模拟 HTTP 与监听输出。运行时将测试临时目录指定到独立空路径。此测试不启动业务进程，也不能代替目标机的 systemd、实际 PostgreSQL、SSH 和恢复演练。

```powershell
& .venv/Scripts/python.exe -I -B -X utf8 -m pytest --noconftest -p no:cacheprovider -q tests/nextgen/test_linux_deployment.py
```

## 9. 断网虚拟机安装与回滚记录

2026 年 12 月 27 日在 Windows 主机的独立 QEMU 测试盘上启动 Ubuntu 24.04.5 LTS。来宾只有回环网卡，使用 Linux 6.8.0-155、Python 3.12.3、systemd 255、PostgreSQL 16 和 uv 0.12.10。测试机只挂载离线安装材料，不导入 Windows 生产库、真实问题、推理文件或账户配置。

首次成功安装后，三项服务同时进行预检，在单核软件模拟中均超过了原 60 秒启动限制。随后把启动预检收窄到配置、数据库身份、目录绑定和迁移校验，在发布导入时预先生成可用的字节码缓存。没有改变服务超时或成功条件。后续从空白盘重新演练，调整了虚拟 CPU 计时参数，无法把启动耗时差异单独归因于程序改动。

| 验收 | 来宾机实际结果 |
|---|---|
| 安装 | 从已核对的系统包、24 个运行依赖和 6 个构建依赖完成断网安装。两个专库均为空，按服务账号初始化，未自动启用 |
| 启动 | 真实 systemd 同时启动主循环、独立核验和看板。回环接口返回 PostgreSQL、零日月额度、零个可评分样本 |
| 首个周期 | 演化、备份、分析快照和日报完成。没有旧题，沿用任务跳过 |
| 巡检 | 空库无来源检查，告警落盘。巡检返回 1，独立读回得到 `DASHBOARD_DEGRADED` 和 `HEALTH_DEGRADED` |
| 恢复 | 停机后备份，按外部摘要恢复到另一个 PostgreSQL 库，46 张表的计数一致，恢复后费用锁生效 |
| 切换 | 从 `probe1` 更新至 `probe2`，切回 `probe1` 并再次核对专库。来宾记录全部阶段通过后正常关机 |

本机简化回执为 `data/nextgen/verify/linux-1651/proof-i.log`。本次测试源码包 SHA-256 为 `a6c65eec7b0dc7bf78b13ca924634b2bb1f5c4311b30046553e2f999f5cc5160`，后续源码包须按各自摘要验证。虚拟机使用同一台物理电脑。未验证异机网络、远程 SSH、跨机凭据迁移或 Linux 长期在线服务。

### 2026 年 12 月 28 日断网复验

本次使用本机 `deploy/linux/dist/foresight-src-20261228-022849.tar.gz`，SHA-256 为 `91e76d3fc3eb679fd84ae6453c8fbd5e5b310a6c35d14800afc0120376c0d465`，发布清单 166 项、离线依赖 30 项。此次复验加入未来周诊断协议。客机在断网条件下只登记自身的空白日历，未携带生产账本。

* 主服务、紧急核验和私有看板均启动。演练首轮完成进化检查、备份、分析导出和日报，空库的跟踪项跳过。独立巡检因缺数据报告两项降级，退出码 1。
* 备份在新 PostgreSQL 专库中恢复了 46 张表，源快照和目标一致。客机内执行版本升级和回退。独立日历的 672 个目标在登记后、恢复后和版本回退后均可重算，摘要一致，目标均未签发、未计分。
* 04:07 UTC 客机自行关机，演练进程返回 0。本机简化回执为 `data/nextgen/verify/linux-1651/proof-k.log`。本次软件包在个人电脑远端只读入口之前打包，未据此验收 SSH 和后续代码。
