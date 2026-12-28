"""Project identity for joins only. A sealed source URL must remain byte-for-byte intact."""

import re

_NAME = re.compile(r"[a-zA-Z0-9](?:[a-zA-Z0-9_.-]*[a-zA-Z0-9])?")
_URL = re.compile(r"https://pypi\.org/pypi/([a-zA-Z0-9._-]+)/json")


def project_key(value: str) -> str | None:
    """PyPA normalization retains one separator, unlike lexical keyword matching."""
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        return None
    return re.sub("[-_.]+", "-", value.lower())


def adapter_key(adapter: str) -> str | None:
    return project_key(adapter[5:]) if adapter.startswith("tech:") else None


def project_at(url: str) -> str | None:
    match = _URL.fullmatch(url)
    return project_key(match[1]) if match else None
