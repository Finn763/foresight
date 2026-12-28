"""A retained official peer directory is useful even to another active window."""

import json
from copy import deepcopy

import pytest
import test_retained_truth_conflicts as retained
from test_driver_contracts import prepare, seal
from test_early_observation import _observed
from test_hypothesis_review import DAY, HOUR, status

from predictor.nextgen import hypothesis_review, operations, peer_release, polls
from predictor.nextgen.common import iso
from predictor.nextgen.evidence import EvidenceStore

db = retained.db
feeds = retained.feeds


@pytest.fixture
def shared(db, feeds):
    _, main = retained._package(feeds, "transformers")
    data, seed = retained._package(feeds, "vllm")
    study = prepare(db, feeds, main, [seed], days=10)
    yes, _ = seal(db, study, "peer_release")
    qid, rule = retained._issue(db, feeds, seed, 8)
    hit = rule.window_start + DAY
    first = retained.peer.asset("vllm", "2.0.0", hit, "stable", wheel=True)
    extra = retained.peer.asset("vllm", "2.0.0", hit + HOUR, "late")
    data["releases"]["2.0.0"] = [extra, first]
    retained.peer.complete(data)
    db.clock = lambda: rule.window_start + 5 * DAY + HOUR
    assert hypothesis_review.review(db, feeds=feeds)["supported"] == 1
    ref = status(db, yes)["evidence_ids"][0]
    with db.tx() as t:
        doc, check = polls.source_receipt(t, ref, db.now())
    assert not _observed(db, qid)
    return qid, hit, doc, check, json.loads(EvidenceStore(db).body(doc))


def test_primary_stops_from_peer_directory_without_waiting_for_target_watch(db, shared):
    qid, hit, doc, check, data = shared
    before = db.integrity()
    operations.schedule(db, new=False)
    marker = _observed(db, qid)
    assert marker and marker["evidence_id"] == doc["id"]
    rows = peer_release.archived_rows(doc, check, data, db.now())
    assert rows[-1]["version"] == "2.0.0" and rows[-1]["at"] == iso(hit)
    assert sum(r["version"] == "2.0.0" for r in rows) == 1
    after = db.integrity()
    for name in ("resolutions", "scores", "forecasts", "readings", "research", "checks"):
        assert after[name] == before[name]


@pytest.mark.parametrize(
    "defect",
    ["date", "receipt", "clock", "digest", "package", "url", "title", "identity", "file", "order"],
)
def test_reopening_requires_the_bound_directory_and_receipt(db, shared, defect):
    _, hit, doc, check, data = deepcopy(shared)
    at = db.now()
    if defect == "date":
        check["source_date"] = iso(hit)
    elif defect == "receipt":
        check["snapshot"] = "8" * 64
    elif defect == "clock":
        at = iso(hit)
    elif defect == "digest":
        doc["digest"] = "f" * 64
    elif defect == "package":
        data["package"] = "other"
    elif defect == "url":
        doc["url"] = "https://pypi.org/pypi/other/json"
    elif defect == "title":
        doc["title"] = "PyPI · other 同类项目正式发行核验"
    elif defect == "identity":
        check["evidence_id"] = "src_other"
    elif defect == "file":
        data["files"][-1]["size"] = -1
    else:
        data["files"].reverse()
    with pytest.raises(ValueError):
        peer_release.archived_rows(doc, check, data, at)
