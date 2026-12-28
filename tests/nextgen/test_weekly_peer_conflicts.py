"""Weekly study labels must respect contradictory authenticated peer catalogs."""

import pytest
from test_delivery_observation_review import HOUR, SECOND
from test_delivery_observation_review import week as week

from predictor.nextgen import delivery_cohort as cohort
from predictor.nextgen import peer_release
from predictor.nextgen.common import iso


def _peer(week, package=None):
    name = package or week.slot.project
    response = week.feeds.request(peer_release._url(name))
    directory = peer_release._directory(response, name)
    return week.feeds.facts(
        response,
        title=peer_release._archive_title(name),
        summary=peer_release._summary({"package": name, "checked_at": iso(week.now)}),
        payload=directory,
        published_at=week.now,
    )["id"]


def _scored(week):
    week.now = week.slot.verify_after
    assert week.run(cohort.VERIFY)["status"] == "verified"
    assert week.run(cohort.ASSESS)["scored"]
    assert week.overview()["verified"] == 1
    return week.inspect()["verification"]


@pytest.mark.parametrize("positive", [True, False])
def test_an_opposite_peer_index_removes_the_score_without_rewriting_the_label(week, positive):
    onset = week.slot.start + HOUR
    if positive:
        week.publish("3.0.0", onset)
    official = _scored(week)
    assert official["outcome"] == int(positive)
    week.now += HOUR
    if positive:
        week.extra.clear()
    else:
        week.publish("3.0.0", onset)
    eid = _peer(week)
    current = week.inspect()
    assert current["verification"] == official
    assert current["dispute"]["evidence_id"] == eid
    assert current["row"]["review"] and current["row"]["outcome"] is None
    assert week.overview()["verified"] == 0


def test_peer_confirmation_then_removal_cannot_be_scored_negative(week):
    week.now = week.slot.end + SECOND
    week.publish("3.0.0", week.slot.start + HOUR)
    _peer(week)
    week.now = week.slot.verify_after
    week.extra.clear()
    assert week.run(cohort.VERIFY)["status"] == "review"
    assert week.inspect()["row"]["outcome"] is None


def test_peer_files_before_the_week_do_not_acquire_a_new_version_clock(week):
    week.now = week.slot.start - HOUR
    week.publish("3.0.0", week.now - HOUR)
    _peer(week)
    week.now = week.slot.verify_after
    week.extra.clear()
    week.publish("3.0.0", week.slot.start + HOUR, wheel=True)
    assert week.run(cohort.VERIFY)["status"] == "review"
    assert week.inspect()["row"]["outcome"] is None


def test_agreement_or_unrelated_peer_update_does_not_hold_a_valid_answer(week):
    week.publish("3.0.0", week.slot.start + HOUR)
    official = _scored(week)
    week.now += HOUR
    week.publish("3.0.0", week.slot.start + 2 * HOUR, wheel=True)
    _peer(week)
    week.extra.clear()
    _peer(week, package="differentproject")
    current = week.inspect()
    assert current["verification"] == official
    assert current["dispute"] is None and current["row"]["outcome"] == 1
    assert week.overview()["verified"] == 1


@pytest.mark.parametrize("late", [True, False])
def test_peer_lookup_alone_never_replaces_the_study_check(week, late):
    week.now = week.slot.expires if late else week.slot.verify_after
    week.publish("3.0.0", week.slot.start + HOUR)
    _peer(week)
    assert week.inspect()["verification"] is None
    assert week.overview()["verified"] == 0
