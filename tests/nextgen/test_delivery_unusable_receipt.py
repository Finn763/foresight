"""Pre-existing facts-v1 checks must survive a change to the PyPI collector."""

from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from test_delivery_observation_review import DAY, HOUR, SECOND, US
from test_delivery_observation_review import week as week

from predictor.nextgen import delivery_cohort as cohort
from predictor.nextgen import delivery_proof as proof
from predictor.nextgen import polls, sources
from predictor.nextgen.common import dumps, instant, iso
from predictor.nextgen.db import InvalidLedger
from predictor.nextgen.evidence import EvidenceStore, Source, object_path


def _legacy_check(week, *, offset=SECOND, mismatched_digest=False):
    """Save a facts-v1 directory and its check without calling the current parser."""
    slot = week.slot
    week.now = slot.verify_after
    server = week.now - 10 * SECOND
    week.history = [slot.opens - DAY]
    week.publish("2.0.0", slot.start + HOUR)
    week.publish("2.0.1", server + offset)  # outside the target week
    releases = week.index(httpx.Request("GET", slot.rule.source)).json()["releases"]
    files, rows = {}, []
    for version, (asset,) in releases.items():
        at = asset["upload_time_iso_8601"]
        digest = asset["digests"]["sha256"]
        rows.append(dict(at=at, version=version, sha256=digest))
        files[version] = dict(
            at=at,
            sha256=digest,
            kind=asset["packagetype"],
            filename=asset["filename"],
            url=asset["url"],
            size=asset["size"],
        )
    if mismatched_digest:
        files["2.0.1"]["sha256"] = "0" * 64
    source = Source(
        url=slot.rule.source,
        title=f"PyPI · {slot.project} 正式发行",
        summary=f"共 3 次三段式正式发行，最近为 2.0.1，上传于 {rows[-1]['at']}。",
        source="pypi.org",
        fetched_at=week.now,
        source_date=server,
        published_at=instant(rows[-1]["at"]),
        trust="official",
        retention="facts",
        content=dumps(rows),
        metadata=dict(
            parser="facts-v1", verification=dict(project=slot.project, first_files=files)
        ),
    )
    doc = EvidenceStore(week.db).collect(source, structured=True)
    with week.db.tx() as t:
        saved, check = polls.source_receipt(t, doc["id"], week.db.now())
    assert saved == doc and check["source_date"] == iso(server)
    return source, doc, check


@pytest.mark.parametrize("offset", [SECOND - US, SECOND], ids=["same-second", "next-second"])
def test_first_usable_check_is_chosen_per_receipt_even_for_identical_content(week, offset):
    source, original, check = _legacy_check(week, offset=offset)
    week.now += SECOND
    corrected = replace(source, source_date=week.now, fetched_at=week.now)
    assert EvidenceStore(week.db).collect(corrected, structured=True) == original
    week.connect(week.db.config)
    week.now += HOUR
    week.publish("2.0.2", week.now - SECOND)
    assert week.run(cohort.VERIFY)["status"] == "verified"
    label = week.inspect()["verification"]
    expected = source if offset < SECOND else corrected
    assert label["outcome"] == 1 and label["source"]["evidence_id"] == original["id"]
    assert label["source"]["checked_at"] == iso(expected.fetched_at)
    assert label["source"]["source_date"] == iso(expected.source_date)
    with week.db.tx() as t:
        assert polls.source_receipt(t, original["id"], check["checked_at"]) == (original, check)


def test_empty_retry_after_restart_recovers_the_first_usable_changed_directory(week):
    _, original, _ = _legacy_check(week)
    week.now += HOUR
    week.publish("2.0.2", week.now - SECOND)
    _, usable, _ = proof.collect(week.db, week.slot, week.feeds, verifying=True)
    assert usable["evidence_id"] != original["id"]
    week.connect(week.db.config)
    week.now += HOUR
    week.feeds.transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b""))
    assert week.run(cohort.VERIFY)["status"] == "verified"
    label = week.inspect()["verification"]
    assert label["source"] == usable and label["known_at"] == iso(week.slot.start + HOUR)


def test_unusable_check_alone_never_supplies_a_label_or_a_replay_input(week):
    _, doc, check = _legacy_check(week)
    ref = dict(
        evidence_id=doc["id"],
        digest=doc["digest"],
        version=doc["version"],
        source_date=check["source_date"],
        checked_at=check["checked_at"],
    )
    with week.db.tx() as t, pytest.raises(InvalidLedger):
        proof.archive(week.db, t, week.slot, ref, week.db.now())
    week.now += HOUR
    week.feeds.transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b""))
    with pytest.raises(sources.DataError):
        week.run(cohort.VERIFY)
    assert week.inspect()["verification"] is None
    assert week.overview()["verified"] == 0


def test_unusable_check_still_exposes_a_disappearing_in_week_release(week):
    _, original, _ = _legacy_check(week)
    week.now += HOUR
    week.extra = [entry for entry in week.extra if entry[0] != "2.0.0"]
    assert week.run(cohort.VERIFY)["status"] == "review"
    label = week.inspect()["verification"]
    assert label["conflict"]["evidence_id"] == original["id"]
    assert label["outcome"] is None and not week.run(cohort.ASSESS)["scored"]


@pytest.mark.parametrize("defect", ["first-file-digest", "damaged-object"])
def test_clock_anomaly_never_masks_integrity_failure(week, monkeypatch, defect):
    _, original, _ = _legacy_check(week, mismatched_digest=defect == "first-file-digest")
    week.now += HOUR
    week.publish("2.0.2", week.now - SECOND)  # a separate, valid object
    if defect == "damaged-object":
        path = object_path(week.db.home, original["digest"])
        read = Path.read_bytes

        def damaged(self):
            return b"[]" if self == path else read(self)

        monkeypatch.setattr(Path, "read_bytes", damaged)
    with pytest.raises(InvalidLedger):
        week.run(cohort.VERIFY)
    assert week.inspect()["verification"] is None
