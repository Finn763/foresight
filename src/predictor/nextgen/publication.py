"""Publish an already-written file or directory without changing its permissions."""

import time
from pathlib import Path


def publish_path(source: Path, target: Path, *, mirror=False) -> None:
    """Retry only brief Windows sharing conflicts. Leave existing archives untouched."""
    for n in range(6):
        if not mirror and (target.exists() or target.is_symlink() or target.is_junction()):
            raise FileExistsError(target)
        try:
            if mirror:
                source.replace(target)
            else:
                source.rename(target)
            return
        except PermissionError as err:
            if getattr(err, "winerror", None) not in (5, 32, 33) or n == 5:
                raise
            time.sleep(0.025 * 2**n)
