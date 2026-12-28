"""共享 fixtures。环境变量在 import 前注入，避免真实 key 泄漏。
注意：此处不 import predictor.config（Task 2 才创建），配置 fixture 留空，
后续任务需要时再补。"""

import os
import sys
import tempfile
from pathlib import Path

import pytest


def pytest_configure(config):
    """When Windows TEMP is inaccessible, avoid an unrelated pytest tree in the checkout."""
    if Path(tempfile.gettempdir()).resolve() == Path.cwd().resolve():
        temp = config.rootpath / ".pytest_cache" / "temp"
        temp.mkdir(exist_ok=True, parents=True)
        tempfile.tempdir = str(temp)


def pytest_collection_finish(session):
    """Legacy standalone modules prepend the same source directories during import.

    Preserve first-match resolution. Each duplicate otherwise repeats every optional
    dependency lookup in DuckDB's Python parameter binder on Windows.
    """
    sys.path[:] = list(dict.fromkeys(sys.path))


@pytest.fixture(autouse=True)
def _restore_module_search_path():
    """Running a CLI or a legacy fixture must not change the next test's import path."""
    original = sys.path.copy()
    try:
        yield
    finally:
        sys.path[:] = original


@pytest.fixture(scope="session")
def _env():
    os.environ.setdefault("DEEPSEEK_API_KEY", "test-key")
    return os.environ
