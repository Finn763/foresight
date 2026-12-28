"""Offline export checks with real SQLite leases, ZIP archives and DuckDB files."""

import json
import socket
import zipfile
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import mkdtemp

import duckdb
import pytest

from predictor.config import Settings
from predictor.nextgen import backup as exports
from predictor.nextgen import jobs
from predictor.nextgen.common import Config, dumps, instant, sha
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.evidence import EvidenceStore, Source

START = datetime(2026, 12, 1, 12, tzinfo=UTC)
TITLE = "AI pricing per token: a comparison of public rates"
EXPORTS = (exports.backup, exports.analytics)


@pytest.fixture
def db(tmp_path, monkeypatch):
    def forbid(*args, **kwargs):
        pytest.fail("No settings, network or provider access in export tests")

    def sqlite_only(config):
        assert config.home.resolve().is_relative_to(tmp_path) and config.database_url is None
        return None

    def scratch(*, dir=None, prefix=None):
        parent = Path(dir or tmp_path)
        assert parent.resolve().is_relative_to(tmp_path)
        return nullcontext(mkdtemp(dir=parent, prefix=prefix))

    def no_chmod(path, mode):
        assert path.resolve().is_relative_to(tmp_path) and mode == 0o600

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Config, "__init__", forbid)
    monkeypatch.setattr(Settings, "__init__", forbid)
    monkeypatch.setattr(Config, "dsn", sqlite_only)
    monkeypatch.setattr(socket.socket, "connect", forbid)
    monkeypatch.setattr(socket, "getaddrinfo", forbid)
    monkeypatch.setattr(exports, "TemporaryDirectory", scratch)
    monkeypatch.setattr(Path, "chmod", no_chmod)
    config = Config.model_construct(
        home=tmp_path / "ledger",
        database_url=None,
        offline=True,
        provider="none",
        model_enabled=False,
        retain_backups=2,
        job_timeout=5,
    )
    ledger = Ledger(config, clock=lambda: START)
    assert not ledger.pg and ledger.init()
    return ledger


def _collect(db, *, title=TITLE, retention="metadata", content="", metadata=None):
    return EvidenceStore(db).collect(
        Source(
            "https://example.invalid/rates",
            title,
            title,
            "Synthetic News",
            db.clock(),
            retention=retention,
            content=content,
            metadata=metadata or {},
        )
    )


def test_public_prose_survives_rows_objects_and_both_readbacks(db):
    docs = [
        _collect(db, metadata={"model": "demo", "usage": {"input_tokens": 200}}),
        _collect(db, title="Cost per input token: an overview of prices", retention="summary"),
        _collect(db, retention="full", content="Price per output token: the new public rate"),
        _collect(db, retention="facts", content=dumps({"items": [{"headline": TITLE}]})),
    ]
    archive = exports.backup(db)
    assert exports.verify(archive["path"], expected_sha256=archive["sha256"])["objects"] == 4
    with zipfile.ZipFile(archive["path"]) as z:
        for doc in docs:
            digest = doc["digest"]
            assert sha(z.read(f"objects/{digest[:2]}/{digest[2:]}")) == digest
    snapshot = exports.analytics(db)
    with duckdb.connect(
        snapshot["path"], read_only=True, config={"enable_external_access": "false"}
    ) as con:
        assert con.execute(
            "SELECT title,summary,digest FROM audit.evidence ORDER BY version"
        ).fetchall() == [(doc["title"], doc["summary"], doc["digest"]) for doc in docs]


@pytest.mark.parametrize(
    "payload",
    [
        {"metadata": {"nested": [{"token": "a comparison of public rates"}]}},
        {"metadata": {"secret": "x"}},
        {"metadata": {"private_key": "x"}},
        {"metadata": {"api_key": "SYNTHETIC_ONLY"}},
        {"title": TITLE + " token: x"},
        {"title": "News\ntoken: SYNTHETIC_ONLY"},
        {"title": TITLE + " Access-Token: SYNTHETIC_ONLY"},
        {"title": "Authorization: Bearer SYNTHETIC_ONLY"},
        {"content": '{"token":"x"}'},
        {"content": r'{"\u0074oken":"SYNTHETIC_ONLY"}'},
        {"content": r'{"nested":{"private-key": "SYNTHETIC_ONLY"}}'},
        {"content": dumps({"title": "News\nAuthorization: SYNTHETIC_ONLY"})},
        {"content": TITLE + "\nsecret=SYNTHETIC_ONLY"},
        {"content": "https://example.invalid/?token=SYNTHETIC_ONLY"},
        {"content": "https://demo:SYNTHETIC_ONLY@example.invalid/"},
        {"content": "postgresql://demo:SYNTHETIC_ONLY@example.invalid/db"},
        {"content": "token: a comparison of public rates"},
        {"content": "per token=a comparison of public rates"},
        {"content": "per token: 'a comparison of public rates'"},
        {"content": TITLE + " password=x"},
        {"content": "per token: SYNTHETIC_ONLY"},
        {"content": "Bearer SYNTHETIC_ONLY"},
        {"content": "-----BEGIN RSA PRIVATE KEY-----"},
        {"content": "sk-SYNTHETIC_ONLY_123456789"},
    ],
)
def test_explicit_credentials_in_any_payload_block_both_exports(db, tmp_path, payload):
    _collect(
        db,
        **(
            {"title": "Safe", "retention": "full" if "content" in payload else "metadata"} | payload
        ),
    )
    for export, path in zip(EXPORTS, [tmp_path / "bad.zip", tmp_path / "bad.duckdb"], strict=True):
        with pytest.raises(InvalidLedger, match="凭证") as caught:
            export(db, path)
        assert not path.exists()
        assert ("证据对象" if "content" in payload else "表 evidence") in str(caught.value)
        assert "SYNTHETIC_ONLY" not in str(caught.value) and "public rates" not in str(caught.value)


def _claim(db, export):
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind=export.__name__, payload={}, token="synthetic", now=db.now())
    task = jobs.claim(db, jid=jid)
    assert task is not None
    return task


def _prior(db, export):
    first = Path(export(db)["path"])
    db.clock = lambda: START + timedelta(days=1)
    second = Path(export(db)["path"])
    db.clock = lambda: START + timedelta(days=2)
    return first, second


def _visible(directory):
    return {p: sha(p.read_bytes()) for p in directory.iterdir() if p.is_file()}


@pytest.mark.parametrize("export", EXPORTS)
def test_already_lost_lease_fails_before_staging(db, export):
    task = _claim(db, export)
    db.clock = lambda: instant(task["lease_until"])
    with pytest.raises(jobs.LostLease):
        export(db, lease=jobs.guard(db, task))
    assert not (db.home / "analytics").exists() and not (db.home / "backups").exists()


def test_analytics_worker_cannot_publish_after_another_claim(db, monkeypatch):
    task = _claim(db, exports.analytics)
    capture = exports._capture

    def takeover(*args):
        result = capture(*args)
        db.clock = lambda: instant(task["lease_until"])
        other = jobs.claim(db, jid=task["id"])
        assert other and other["lease"] != task["lease"]
        return result

    monkeypatch.setattr(exports, "_capture", takeover)
    assert jobs.worker(db, task["id"], task["lease"]) == 3
    assert not _visible(db.home / "analytics")
    with db.tx() as t:
        assert t.one("SELECT attempts,status,result FROM jobs WHERE id=?", [task["id"]]) == {
            "attempts": 2,
            "status": "running",
            "result": None,
        }


@pytest.mark.parametrize("export", EXPORTS)
def test_takeover_during_validation_cannot_publish_or_rotate(db, export, monkeypatch):
    first, _ = _prior(db, export)
    prior = _visible(first.parent)
    task = _claim(db, export)
    load = exports._load
    successor = []

    def handoff(*args, **kwargs):
        result = load(*args, **kwargs)
        if not successor:
            db.clock = lambda: instant(task["lease_until"])
            successor.append(jobs.claim(db, jid=task["id"]))
        return result

    monkeypatch.setattr(exports, "_load", handoff)
    with pytest.raises(jobs.LostLease):
        export(db, lease=jobs.guard(db, task))
    assert successor[0]["lease"] != task["lease"]
    assert _visible(first.parent) == prior


@pytest.mark.parametrize("export", EXPORTS)
def test_loss_while_hashing_old_export_prevents_pruning(db, export, monkeypatch):
    first, _ = _prior(db, export)
    prior = _visible(first.parent)
    task = _claim(db, export)
    digest = exports._digest

    def expire(path):
        value = digest(path)
        if path == first:
            db.clock = lambda: instant(task["lease_until"])
        return value

    monkeypatch.setattr(exports, "_digest", expire)
    with pytest.raises(jobs.LostLease):
        export(db, lease=jobs.guard(db, task))
    assert _visible(first.parent).items() >= prior.items()
    assert _visible(first.parent) == prior


@pytest.mark.parametrize(
    "export,stop_after",
    [(exports.backup, ".zip"), (exports.analytics, ".duckdb"), (exports.analytics, ".json")],
)
def test_expiry_after_authorized_publish_stops_all_further_effects(
    db, monkeypatch, export, stop_after
):
    first, _ = _prior(db, export)
    prior = _visible(first.parent)
    task = _claim(db, export)
    published = []
    publish = exports._publish

    def expire(staged, path):
        publish(staged, path)
        if path.suffix == stop_after:
            published.append(_visible(path.parent))
            db.clock = lambda: instant(task["lease_until"])

    monkeypatch.setattr(exports, "_publish", expire)
    with pytest.raises(jobs.LostLease):
        export(db, lease=jobs.guard(db, task))
    assert len(published) == 1 and published[0].items() >= prior.items()
    assert _visible(first.parent) == published[0]


def test_loss_between_pair_deletions_preserves_the_receipt(db, monkeypatch):
    first, second = _prior(db, exports.analytics)
    proof = first.with_suffix(".duckdb.json")
    before = proof.read_bytes()
    task = _claim(db, exports.analytics)
    unlink = Path.unlink

    def expire(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == first:
            db.clock = lambda: instant(task["lease_until"])

    monkeypatch.setattr(Path, "unlink", expire)
    with pytest.raises(jobs.LostLease):
        exports.analytics(db, lease=jobs.guard(db, task))
    assert not first.exists() and second.exists() and proof.read_bytes() == before


@pytest.mark.parametrize("export", EXPORTS)
@pytest.mark.parametrize("replace", ["prune", "retain"])
def test_rotation_rechecks_both_planned_and_retained_copies(
    db, tmp_path, monkeypatch, export, replace
):
    first, second = _prior(db, export)
    task = _claim(db, export)
    publish = exports._publish
    changed = first if replace == "prune" else second

    def replace_before_pruning(staged, path):
        publish(staged, path)
        if path.suffix == changed.suffix:
            changed.rename(tmp_path / "original")
            changed.write_bytes(b"another file")

    monkeypatch.setattr(exports, "_publish", replace_before_pruning)
    result = export(db, lease=jobs.guard(db, task))
    assert result["pruned"] == [] and result["rotation_skipped"] == 1
    assert first.exists() and second.exists() and changed.read_bytes() == b"another file"
    if export is exports.analytics:
        assert first.with_suffix(".duckdb.json").exists()


@pytest.mark.parametrize("export", EXPORTS)
def test_each_publication_prune_and_completion_requires_live_write_guard(db, export, monkeypatch):
    first, second = _prior(db, export)
    task = _claim(db, export)
    guard = jobs.guard(db, task)
    publish = exports._publish
    unlink = Path.unlink
    checks = []
    effects = []

    def leased(t):
        assert t.scalar("PRAGMA query_only") == 0
        guard(t)
        checks.append(t.connection)

    def check_effect(path):
        assert checks and checks[-1].in_transaction
        assert not effects or len(checks) > effects[-1][1]
        effects.append((path, len(checks)))

    def publishing(staged, dest):
        check_effect(dest)
        publish(staged, dest)

    def pruning(path, *args, **kwargs):
        if path.parent == first.parent:
            check_effect(path)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(exports, "_publish", publishing)
    monkeypatch.setattr(Path, "unlink", pruning)
    result = export(db, lease=leased)
    latest = Path(result["path"])
    assert result["pruned"] == [first.name] and second.exists() and latest.exists()
    assert not first.exists()
    expected = {first, latest}
    if export is exports.analytics:
        expected.update([first.with_suffix(".duckdb.json"), latest.with_suffix(".duckdb.json")])
        assert (
            json.loads(latest.with_suffix(".duckdb.json").read_bytes())["sha256"]
            == result["sha256"]
        )
    assert {path for path, _ in effects} == expected and len(checks) > effects[-1][1]
