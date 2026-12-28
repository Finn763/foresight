"""Shared fail-closed guard for historical tools. Standard library only."""

from __future__ import annotations

import json
import os
from pathlib import Path


def markers(root: Path | None = None):
    directory = (root or Path.cwd()).resolve()
    yield directory / "data" / "nextgen" / "active-protocol"
    if os.environ.get("FORESIGHT_HOME"):
        yield Path(os.environ["FORESIGHT_HOME"]).resolve() / "active-protocol"


def _present(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def protected(root: Path | None = None) -> bool:
    """A paused, damaged or unreadable deployment must never unretire a paid job."""
    return any(_present(m) for m in markers(root))


def valid(marker: Path) -> bool:
    try:
        value = marker.read_text(encoding="utf-8-sig").strip()
        if value == "prospective-1":
            return True
        data = json.loads(value)
        return isinstance(data, dict) and data.get("protocol") == "prospective-1"
    except (OSError, ValueError):
        return False


def require_scratch(db_path: str | Path, *, root: Path | None = None) -> None:
    if str(db_path) == ":memory:":
        return
    path = Path(db_path).resolve()
    if any(
        p.name.lower() == "preflight" and p.parent.name.lower() == "nextgen" for p in path.parents
    ):
        raise PermissionError("迁移前的核验副本仅供只读访问")
    anchors = set(markers(root))
    anchors.add(path.parent / "nextgen" / "active-protocol")
    data_roots = [m.parent.parent for m in anchors if _present(m)]
    forbidden = {base / "foresight.db" for base in data_roots}
    if data_roots and os.environ.get("DB_PATH"):
        forbidden.add(Path(os.environ["DB_PATH"]).resolve())
    for original in forbidden:
        if path == original or (path.exists() and original.exists() and path.samefile(original)):
            raise PermissionError(
                "旧协议已归档。请在独立副本上复核，正式预测使用 foresight-lab 或 pi。"
            )
