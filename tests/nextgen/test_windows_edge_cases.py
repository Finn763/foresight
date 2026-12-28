"""Exercise startup guards without opening the user's configured database."""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from predictor.nextgen import operations, windows_pg
from predictor.nextgen.common import Config, dashboard_instance
from predictor.nextgen.db import Ledger
from predictor.web.server import create_app


def test_cluster_identity_is_preserved_when_server_reports_the_windows_codepage(tmp_path):
    expected = tmp_path / "本机 版本"
    expected.mkdir()

    def connected(value):
        pgresult = SimpleNamespace(ntuples=1, nfields=1, get_value=lambda *_: value)

        def execute(sql):
            assert sql == "SHOW data_directory"
            return SimpleNamespace(pgresult=pgresult)

        return SimpleNamespace(execute=execute)

    for enc in ("gbk", "utf8"):
        assert windows_pg.is_cluster(connected(str(expected).encode(enc)), expected, encoding="gbk")
        assert not windows_pg.is_cluster(
            connected(str(expected).encode(enc)), tmp_path, encoding="gbk"
        )
    assert not windows_pg.is_cluster(connected(b"../target"), expected)
    assert not windows_pg.is_cluster(connected(b"other\x00dir"), expected)


def test_only_postgres_templates_reach_transient_ascii_directory(tmp_path):
    template = tmp_path / "本地模板"
    template.mkdir()
    for name in windows_pg._BOOTSTRAP:
        (template / name).write_bytes(name.encode())
    (template / "unexpected").write_bytes(b"private")
    with windows_pg.init_args(template) as args:
        flag, folder = args
        assert flag == "-L" and folder.isascii()
        path = Path(folder)
        assert sorted(f.name for f in path.iterdir()) == sorted(windows_pg._BOOTSTRAP)
        assert all(f.read_bytes() == f.name.encode() for f in path.iterdir())
    assert not path.exists()
    (template / "sql_features.txt").write_bytes(b"")
    with pytest.raises(ValueError):
        with windows_pg.init_args(template):
            pytest.fail("Invalid templates cannot reach initdb")


def test_public_health_has_no_instance_and_internal_ids_do_not_cross_homes(tmp_path):
    a, b = (tmp_path / n for n in ("甲", "乙"))
    app = create_app()
    with TestClient(app) as client:
        for root in (a, b):
            app.state.next_config = Config.model_construct(home=root, provider="none")
            response = client.get("/api/health")
            assert response.headers["x-foresight-instance"] == dashboard_instance(root)
            assert response.json()["status"] == "degraded"
            assert str(root) not in str(response.headers)
    assert dashboard_instance(a) != dashboard_instance(b)
    with TestClient(create_app(mode="public")) as client:
        assert "x-foresight-instance" not in client.get("/api/health").headers


def test_clean_offline_service_will_not_populate_a_live_universe(tmp_path):
    db = Ledger(
        Config.model_construct(home=tmp_path, offline=True, model_enabled=False, provider="none")
    )
    db.init()
    operations.schedule(db)
    with db.tx() as t:
        assert not t.scalar(
            "SELECT COUNT(*) FROM jobs WHERE kind IN ('discover','panel','research','quote')"
        )
        assert not t.scalar("SELECT COUNT(*) FROM cohorts")


@pytest.mark.skipif(os.name != "nt", reason="Windows npm script command paths")
def test_install_does_not_reexport_arbitrary_path_growth(monkeypatch):
    from scripts import setup_pi

    original = os.environ["PATH"] + (";C:\\unexpected-directory" * 400)
    monkeypatch.setenv("PATH", original)
    env = setup_pi._env()
    assert len(env["PATH"]) < 4096 and "unexpected-directory" not in env["PATH"]
    assert os.environ["PATH"] == original
