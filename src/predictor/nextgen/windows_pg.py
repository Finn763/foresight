"""Windows PG paths may be returned in the process code page, even for a UTF-8 database."""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

# PostgreSQL 18 initdb uses the absolute path to sql_features.txt in a COPY statement.
_BOOTSTRAP = (
    "postgres.bki",
    "pg_hba.conf.sample",
    "pg_ident.conf.sample",
    "postgresql.conf.sample",
    "snowball_create.sql",
    "information_schema.sql",
    "sql_features.txt",
    "system_constraints.sql",
    "system_functions.sql",
    "system_views.sql",
)


def is_cluster(connection, expected: Path, *, encoding=None) -> bool:
    """Read a single raw cell and compare against the expected existing directory."""
    result = connection.execute("SHOW data_directory").pgresult
    if not result or result.ntuples != 1 or result.nfields != 1:
        return False
    raw = result.get_value(0, 0)
    if not raw or b"\0" in raw or expected.is_symlink() or expected.is_junction():
        return False
    # Reject ambiguous mixed encodings instead of accepting a different valid UTF-8 path.
    try:
        reported = raw.decode("utf-8")
    except UnicodeDecodeError:
        reported = raw.decode(encoding or ("mbcs" if os.name == "nt" else "utf-8"), errors="strict")
    path = Path(reported)
    return (
        path.is_absolute()
        and ".." not in path.parts
        and path.is_dir()
        and not path.is_symlink()
        and not path.is_junction()
        and expected.resolve(strict=True) == path.resolve(strict=True)
    )


@contextmanager
def init_args(share: Path):
    """Stage only the proven non-sensitive template inputs. Leave PGDATA and the user's locale alone."""
    if str(share).isascii():
        yield []
        return
    # Use an OS-protected directory, never a predictable shared location or a system setting.
    with TemporaryDirectory(prefix="fs-init-") as folder:
        base = Path(folder).resolve(strict=True)
        if not str(base).isascii():
            raise ValueError("请将当前进程的 TEMP 和 TMP 指向可写的纯 ASCII 目录后再初始化专库")
        for name in _BOOTSTRAP:
            source = share / name
            if (
                not source.is_file()
                or source.is_symlink()
                or source.resolve().parent != share.resolve()
                or not 0 < source.stat().st_size < 32 * 1024**2
            ):
                raise ValueError("PostgreSQL 初始化模板缺失或路径无效")
            body = source.read_bytes()
            target = base / name
            with target.open("xb") as out:
                out.write(body)
            if target.read_bytes() != body:
                raise ValueError("PostgreSQL 初始化资料复制失败")
        yield ["-L", str(base)]
