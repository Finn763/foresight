"""Use the same proof of a new fact at watch time and at the next signed update."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest
import test_material_updates as cases

from predictor.nextgen import forecasting, sources, views
from predictor.nextgen.common import instant

db, index, qid = cases.db, cases.index, cases.qid


def _reissue(db, feed, *, proof="unchanged", clock=False, cite=False):
    old = feed.evidence[0]
    binding = json.loads(old["metadata"]).get("verification")
    if proof == "legacy":
        binding = None
    elif proof == "changed":
        first = next(iter(binding["first_files"].values()))
        first["url"] = first["url"].replace("/packages/", "/packages/alternative/")
    doc = sources.Feeds(db).facts(
        sources.Response(feed.source, b"", db.clock(), db.clock()),
        title=old["title"],
        summary=old["summary"],
        published_at=instant(old["published_at"]) + timedelta(seconds=int(clock)),
        payload=feed.rows,
        verification=binding,
        cites=(feed.source + "/metadata",) if cite else (),
    )
    assert doc["digest"] == old["digest"]
    return replace(feed, evidence=[doc], fetched_at=db.clock())


@pytest.mark.parametrize(
    "initial,change,material",
    [
        ("unchanged", {"proof": "changed"}, True),
        ("unchanged", {"clock": True}, True),
        ("unchanged", {"cite": True}, False),
        ("legacy", {}, False),
    ],
)
def test_materiality_agrees_across_watch_and_signed_change(
    db, qid, index, monkeypatch, initial, change, material
):
    base = sources.Feeds(db).fetch("tech:reviewlib")
    first = _reissue(db, base, proof=initial)
    assert forecasting.issue(db, qid, feed=first)["decision"] == "forecast"
    db.clock = lambda: cases.START + timedelta(hours=1)
    next_feed = _reissue(db, base, **change)
    assert next_feed.ids != first.ids
    watch = cases._watch(db, qid, next_feed, monkeypatch)
    assert bool(watch["affected"]) == material
    assert forecasting.issue(db, qid, feed=next_feed)["decision"] == "forecast"
    latest = views.detail(db, qid)["forecasts"][0]
    assert latest["added_ids"] == watch["changed_evidence"]
    assert latest["evidence_ids"] == next_feed.ids
    assert ("没有新证据" in "".join(latest["changes"])) != material


def test_old_receipt_without_file_metadata_cannot_mask_a_later_identity_change(db, qid, index):
    base = sources.Feeds(db).fetch("tech:reviewlib")
    earlier = _reissue(db, base, proof="legacy")
    forecasting.issue(db, qid, feed=earlier)
    db.clock = lambda: cases.START + timedelta(hours=1)
    checked = _reissue(db, base)
    forecasting.issue(db, qid, feed=checked)
    db.clock = lambda: cases.START + timedelta(hours=2)
    different = _reissue(db, base, proof="changed")
    forecasting.issue(db, qid, feed=different)
    latest, middle, first = views.detail(db, qid)["forecasts"]
    assert first["added_ids"] == earlier.ids
    assert not middle["added_ids"]
    assert latest["added_ids"] == different.ids
