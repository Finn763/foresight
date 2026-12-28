"""Exercise the frozen delivery rule when two clocks or two file identities disagree."""

from datetime import timedelta

import pytest
import test_week_window_review as sample

from predictor.nextgen import delivery_cohort as cohort
from predictor.nextgen import delivery_proof as proof
from predictor.nextgen import sources
from predictor.nextgen.db import InvalidLedger

signed = sample.signed
slot, release, second = sample.FIRST, sample.release, sample.SECOND


def test_republishing_an_earlier_known_version_cannot_become_a_new_first_file(signed):
    old = signed.inspect()["evidence"]["source"]
    signed.now = slot.verify_after
    signed.releases = {
        "0.9.0": release("0.9.0", slot.opens - 530 * sample.DAY),
        "1.0.0": release("1.0.0", slot.start + second),
    }
    assert signed.run(cohort.VERIFY)["status"] == "review"
    item = signed.inspect()
    assert item["verification"]["conflict"]["evidence_id"] == old["evidence_id"]
    assert item["row"]["outcome"] is None


@pytest.mark.parametrize("name", ["size", "url", "filename"])
def test_changed_file_after_assessment_with_the_same_projected_fact_suspends_score(signed, name):
    signed.now = slot.verify_after
    signed.releases["3.1.0"] = release("3.1.0", slot.end - second)
    assert signed.run(cohort.VERIFY)["status"] == "verified"
    assert signed.run(cohort.ASSESS)["scored"]
    signed.now += second
    assert signed.overview()["verified"] == 1
    old = signed.inspect()["verification"]["source"]
    modified = signed.releases["3.1.0"][0]
    if name == "size":
        modified[name] += 1
    elif name == "url":
        modified[name] = modified[name].replace("/packages/", "/packages/new/")
    else:
        signed.releases["3.1.0"] = release("3.1.0", slot.end - second, ".tgz")
    fresh = signed.feeds.fetch("tech:" + slot.project)
    assert fresh.evidence[0]["digest"] == old["digest"]
    assert fresh.ids[0] != old["evidence_id"]
    assert signed.inspect()["row"]["review"] is True
    assert signed.overview()["verified"] == 0
    assert signed.run(cohort.VERIFY)["status"] == "review"
    assert signed.db.integrity()["alerts"] == 1


def test_a_release_after_an_earlier_directory_is_allowed_during_the_same_week(signed):
    signed.now = slot.start + second
    signed.feeds.fetch("tech:" + slot.project)
    signed.releases["2.0.0"] = release("2.0.0", signed.now + second)
    signed.now = slot.verify_after
    assert signed.run(cohort.VERIFY)["status"] == "verified"
    assert signed.inspect()["row"]["outcome"] == 1


@pytest.mark.parametrize("empty", [None, {"2.0.0": []}])
def test_unavailable_response_without_any_complete_check_keeps_the_week_pending(signed, empty):
    signed.now = slot.verify_after
    signed.releases = empty
    with pytest.raises(sources.DataError):
        signed.run(cohort.VERIFY)
    assert signed.inspect()["verification"] is None
    assert not signed.overview()["verified"]


@pytest.mark.parametrize("rollback", [False, True])
def test_receipt_replay_cannot_sign_after_expiry_or_local_clock_rollback(
    signed, monkeypatch, rollback
):
    signed.now = slot.expires - second
    original = proof.read_label

    def slow_replay(*args, **kwargs):
        verdict = original(*args, **kwargs)
        signed.now += -second if rollback else second
        return verdict

    with monkeypatch.context() as patch:
        patch.setattr(proof, "read_label", slow_replay)
        if rollback:
            with pytest.raises(InvalidLedger):
                signed.run(cohort.VERIFY)
        else:
            assert signed.run(cohort.VERIFY)["skipped"]
    signed.now = slot.expires + second
    assert signed.inspect()["verification"] is None
    assert not signed.overview()["verified"]


def test_a_preexisting_directory_does_not_allow_grace_period_backdating(signed):
    signed.now = slot.verify_after - timedelta(microseconds=1)
    signed.server = slot.verify_after
    signed.feeds.fetch("tech:" + slot.project)
    signed.now = slot.verify_after + second
    signed.server = None
    signed.releases = None
    with pytest.raises(sources.DataError):
        signed.run(cohort.VERIFY)
    assert signed.inspect()["verification"] is None
