"""Shared value types. A forecast timestamp is always an instant, never a wall-clock date."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Clock = Callable[[], datetime]
DOMAINS = ("tech", "macro", "corporate", "supply", "price")
COHORTS = ("benchmark", "autonomous", "user", "replay")


class Config(BaseSettings):
    """No secret or private history is included in defaults, repr or reports."""

    model_config = SettingsConfigDict(
        env_prefix="FORESIGHT_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )
    home: Path = Path("data/nextgen")
    database_url: SecretStr | None = None
    daily_cny: float = Field(default=2.0, ge=0, le=10000, allow_inf_nan=False)
    monthly_cny: float = Field(default=20.0, ge=0, le=100000, allow_inf_nan=False)
    # Keep budget for follow-up forecasts. Official observations & settlement use free data.
    reserve_fraction: float = Field(default=0.25, ge=0, le=1)
    offline: bool = False
    model_enabled: bool = True
    provider: Literal["auto", "local", "deepseek", "none"] = "auto"
    local_home: Path | None = None
    search_enabled: bool = True
    independent_model: str | None = None
    http_timeout: float = Field(default=22, ge=1, le=90)
    job_timeout: int = Field(default=720, ge=5, le=2400)
    max_new_per_day: int = Field(default=8, ge=0, le=100)
    sec_user_agent: str = "Foresight local research (private non-commercial data client)"
    backup_dir: Path | None = None
    retain_backups: int = Field(default=14, ge=2, le=365)
    keepalive_minutes: int = Field(default=30, ge=1, le=1440)

    def dsn(self) -> str | None:
        if self.database_url is not None:
            dsn = self.database_url.get_secret_value()
        else:
            path = self.home / "private" / "database.url"
            if not path.is_file():
                return None
            dsn = path.read_text(encoding="utf-8-sig").strip()
        if not dsn.startswith(("postgresql://", "postgres://")):
            raise ValueError("FORESIGHT_DATABASE_URL must specify a dedicated PostgreSQL database")
        return dsn


def utcnow() -> datetime:
    return datetime.now(UTC)


def instant(value: datetime | str) -> datetime:
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("timezone required")
    return dt.astimezone(UTC)


def iso(value: datetime | str) -> str:
    return instant(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def dumps(obj: object) -> str:
    def serializer(x):
        if isinstance(x, datetime):
            return iso(x)
        raise TypeError(f"unsupported JSON type {type(x).__name__}")

    return json.dumps(
        obj,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
        default=serializer,
    )


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dashboard_instance(home: Path) -> str:
    """An opaque path discriminator for collocated private dashboards. Not authentication."""
    value = home.resolve().as_posix()
    return sha((value.lower() if os.name == "nt" else value).encode("utf-8"))[:24]


def key(kind: str, *fields) -> str:
    """Deterministic keys for idempotency. Use random ids only for separate attempts."""
    return kind + "_" + sha(dumps(fields).encode())[:24]


def uid(kind: str) -> str:
    return kind + "_" + uuid4().hex


def atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.part")
    try:
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path: Path, obj: object) -> None:
    atomic(path, (dumps(obj) + "\n").encode())


def safe_error(exc: Exception) -> str:
    """Never forward request URLs with keys, credentials, or HTTP response bodies to Pi/logs."""
    text = re.sub(r"(?i)(https?|postgres(?:ql)?)://\S+", "[endpoint]", str(exc))
    text = re.sub(
        r"(?i)(bearer\s+|sk-|(?:api_?key|password|token)\s*[=:]\s*)\S+", "[redacted]", text
    )
    return f"{type(exc).__name__}: {text[:320]}"
