"""服务器专用。显式初始化、备份与隔离恢复；ready 只核对绑定，不执行迁移。"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

STATE = Path("/var/lib/foresight")
CONFIG = Path("/etc/foresight/foresight.conf")
DATABASE = r"foresight(?:_[a-z0-9_]{1,40})?"
SOCKET = "?host=/run/postgresql&user=foresight&port=5432&requirepeer=postgres"
POLICY = {
    "FORESIGHT_HOME": "/var/lib/foresight/nextgen",
    "FORESIGHT_BACKUP_DIR": "/var/lib/foresight/backups",
    "FORESIGHT_PROVIDER": "none",
    "FORESIGHT_MODEL_ENABLED": "false",
    "FORESIGHT_SEARCH_ENABLED": "false",
    "FORESIGHT_MAX_NEW_PER_DAY": "0",
    "FORESIGHT_DAILY_CNY": "0",
    "FORESIGHT_MONTHLY_CNY": "0",
    "FORESIGHT_JOB_TIMEOUT": "720",
}


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def parse_config(text):
    values = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(sep and key not in values, "配置行缺少等号或存在重复键")
        values[key] = value
    for key, value in POLICY.items():
        require(values.get(key) == value, f"固定隔离或费用设置不匹配 {key}")
    require(
        values.keys()
        == POLICY.keys()
        | {"FORESIGHT_DATABASE_URL", "FORESIGHT_OFFLINE", "FORESIGHT_RETAIN_BACKUPS"},
        "配置键缺失或未获支持",
    )
    require(values["FORESIGHT_OFFLINE"] in ("true", "false"), "离线开关无效")
    keep = values["FORESIGHT_RETAIN_BACKUPS"]
    require(re.fullmatch(r"[0-9]{1,3}", keep) and 2 <= int(keep) <= 365, "保留份数无效")
    match = re.fullmatch(
        rf"postgresql:///({DATABASE})" + re.escape(SOCKET), values["FORESIGHT_DATABASE_URL"]
    )
    require(match, "必须使用指定的 PostgreSQL 专库和本机 peer 套接字")
    return values, match[1]


def identify(dsn, database, fresh):
    import psycopg

    with psycopg.connect(dsn, connect_timeout=6) as conn:
        row = conn.execute("""
            SELECT d.oid, current_database(), current_user,
                   d.datdba=r.oid AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole
                       OR r.rolreplication OR r.rolbypassrls) AND inet_server_addr() IS NULL,
                   to_regclass('foresight_v1.meta') IS NOT NULL,
                   EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
                       AND c.relkind IN ('r','p','m','v','S','f')
                       AND n.nspname<>'foresight_v1')
            FROM pg_database d JOIN pg_roles r ON r.rolname=current_user
            WHERE d.datname=current_database()
        """).fetchone()
        require(row and row[1:4] == (database, "foresight", True), "专库名称、所有者或角色权限不符")
        require(not row[5], "拒绝包含其他业务关系的数据库")
        if fresh:
            require(
                not conn.execute("SELECT to_regnamespace('foresight_v1')").fetchone()[0],
                "需要全新空库，发现已有协议 schema",
            )
        else:
            require(row[4], "缺少协议表，禁止自动重建")
        return row[0]


def run(args):
    from predictor.nextgen import PROTOCOL
    from predictor.nextgen.common import Config, write_json
    from predictor.nextgen.db import Ledger

    values, database = parse_config(CONFIG.read_text(encoding="utf-8"))
    if args.action == "ready":
        actual = {k: v for k, v in os.environ.items() if k.upper().startswith("FORESIGHT_")}
        require(actual == values, "服务环境与部署配置不一致")
    else:
        os.environ.clear()
        os.environ.update(values)
    if args.action == "restore":
        require(
            re.fullmatch(DATABASE, args.database) and args.database != database, "恢复必须另选专库"
        )
        require(re.fullmatch("[a-f0-9]{64}", args.sha256), "必须给出独立保存的 SHA-256")
        database = args.database
        os.environ.update(
            FORESIGHT_HOME=str(STATE / ("restore-" + database)),
            FORESIGHT_DATABASE_URL=f"postgresql:///{database}{SOCKET}",
            FORESIGHT_OFFLINE="true",
        )
    config = Config(_env_file=None)
    require(config.database_url is not None, "缺少专库配置")
    db = Ledger(config)
    require(db.pg and db.home == config.home, "拒绝目录链接或非 PostgreSQL 账本")
    fresh = args.action in ("init", "restore")
    oid = identify(config.dsn(), database, fresh)
    marker = db.home / "active-protocol"
    binding = {"protocol": PROTOCOL, "database": database, "oid": oid}
    if not fresh:
        require(
            json.loads(marker.read_bytes()) == binding, "数据库和数据目录不匹配，禁止重建或切换"
        )
    if args.action == "ready":
        # Three units can enter here at once on boot. Keep version validation
        # identical to a read transaction without importing the forecast stack.
        with db.tx():
            return {"ready": True}

    if args.action == "reader-id":
        from predictor.nextgen.reader import identity

        return {"identity": identity(db), "protocol": PROTOCOL}

    from predictor.nextgen import backup, cli
    from predictor.nextgen.models import budget

    if fresh:
        require(not db.home.exists() or not any(db.home.iterdir()), "需要独立空目录")
        if args.action == "restore":
            report = backup.restore(args.archive, db, expected_sha256=args.sha256)
            require(budget(db)["recovery_blocked"], "恢复后未锁定费用，禁止切换")
            lock = json.loads((db.home / "recovery.json").read_bytes())
            require(
                report.get("target_engine") == "postgresql"
                and report.get("restored") is True
                and lock.get("paid_calls_blocked") is True
                and lock.get("source_sha256") == report.get("sha256") == args.sha256
                and not (db.home / "objects/.foresight-restore").exists(),
                "恢复凭据、引擎或费用标记不一致，禁止切换",
            )
        else:
            report = cli.execute(args, db)
        (db.home / "alerts").mkdir(mode=0o700, exist_ok=True)
        write_json(marker, binding)
        return report
    if args.action == "migrate":
        return cli.execute(argparse.Namespace(command="init"), db)
    if args.action == "backup":
        return backup.backup(db)
    result = cli.execute(args, db)
    result.update(database=database, budget=budget(db))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("init", "ready", "check", "migrate", "backup", "reader-id"):
        commands.add_parser(name)
    restore = commands.add_parser("restore")
    restore.add_argument("archive", type=Path)
    restore.add_argument("sha256")
    restore.add_argument("database")
    args = parser.parse_args()
    args.command = args.action
    require(sys.platform == "linux" and os.geteuid() != 0, "仅供服务器的 foresight 用户执行")
    os.umask(0o077)
    try:
        print(json.dumps(run(args), ensure_ascii=False, allow_nan=False))
    except Exception as exc:
        raise SystemExit(
            f"{args.action} 失败，检查服务权限、专库和迁移版本 ({type(exc).__name__})"
        ) from None


if __name__ == "__main__":
    main()
