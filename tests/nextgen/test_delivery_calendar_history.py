"""UTC calendar, service denominators and retained PyPI receipts, all synthetic."""

from contextlib import suppress
from datetime import UTC, datetime
from email.utils import format_datetime

import httpx
import pytest
from test_delivery_observation_review import DAY, HOUR, SECOND, US
from test_delivery_observation_review import week as week

from predictor.nextgen import delivery_cohort as cohort
from predictor.nextgen import delivery_history as history
from predictor.nextgen import delivery_weeks as study
from predictor.nextgen import sources
from predictor.nextgen.common import iso


def test_prior_year_uploads_change_eligibility_on_the_second_january_target():
    slots = cohort.slots(iso(history.START - DAY))
    first, other, second = slots[0], slots[1], slots[28]
    assert first.opens == datetime(2025, 12, 29, tzinfo=UTC)
    assert first.project == second.project and second.opens == datetime(2026, 1, 12, tzinfo=UTC)
    # The Dec 31 release precedes both targets. Jan 12 is in the first target
    # but is exactly at the next origin, so cannot enter either estimate.
    dates = [
        datetime(2024, 11, 24, tzinfo=UTC),
        datetime(2025, 11, 24, tzinfo=UTC),
        datetime(2025, 12, 31, tzinfo=UTC),
        datetime(2026, 1, 12, tzinfo=UTC),
        datetime(2026, 1, 27, tzinfo=UTC),
    ]
    early, later = [history._historical(slot, dates) for slot in (first, second)]
    new = history._historical(other, [other.opens, other.start])
    assert (early["history_n"], early["status"], early["outcome"]) == (2, "refused", 1)
    assert (later["history_n"], later["status"], later["outcome"]) == (3, "answered", 0)
    assert (new["status"], new["outcome"]) == ("uncovered", None)
    # 51 complete weeks become 53. Nov 24 makes the last four anchors
    # active, and only the last of their labels includes Dec 31.
    assert later["parameters"] == dict(
        windows=53, hits=2, active_28d=True, matched_windows=4, matched_hits=1
    )
    summary = history._summary([early, new, later])
    assert (summary["targets"], summary["covered"], summary["paired"]) == (3, 2, 1)
    for arm, p in (("baseline", 5 / 108), ("candidate", 185 / 3024)):
        assert later[arm] == p
        assert summary[arm]["answered"]["brier"] == pytest.approx(p**2)
        assert summary[arm]["service"]["brier"] == pytest.approx((0.25 + p**2) / 2)


def test_one_missed_issue_and_one_answer_for_the_same_package_at_annual_review(week):
    week.db.config.model_enabled = False
    first, second = week.slots[0], week.slots[28]
    assert first.project == second.project
    week.history = [second.opens - 407 * DAY, second.opens - 49 * DAY]
    # The first issue was missed. Its early release gets a wheel in the
    # target week. A distinct release appears just after the next origin.
    week.now = first.start - SECOND
    week.publish("2.0.0", first.start - HOUR)
    week.fetch()
    week.now = second.opens + HOUR
    week.publish("2.0.0", first.start, wheel=True)
    week.publish("2.0.1", second.opens + SECOND)
    assert not week.run(cohort.ISSUE, second)["refused"]
    week.now = first.verify_after
    week.run(cohort.VERIFY, first)
    assert week.run(cohort.ASSESS, first)["scored"]
    prior = week.inspect(first)
    assert prior["issue"] is None and prior["row"]["outcome"] == 1
    assert prior["verification"]["known_at"] == iso(second.opens + SECOND)

    # Another early version with a later wheel, this time with no new release.
    week.now = second.verify_after
    week.publish("2.0.2", second.start - US)
    week.publish("2.0.2", second.start, wheel=True)
    week.run(cohort.VERIFY, second)
    assert week.run(cohort.ASSESS, second)["scored"]
    assert week.inspect(second)["row"]["outcome"] == 0
    week.now = first.opens + 365 * DAY
    report = study.report(week.db)["report"]
    overview = week.overview()
    assert report["counts"]["missed"] == overview["missed"] == 671
    assert report["counts"]["overdue"] == overview["overdue"] == 670
    assert report["counts"]["verified"] == overview["verified"] == 2
    assert overview["pairs"] == {"baseline": 1, "zero_shot": 0}
    for arm, p in (("baseline", 5 / 106), ("candidate", 184 / 2968)):
        assert report["coverage"][arm]["missing"] == report["answered"][arm]["n"] == 1
        assert report["service"][arm]["n"] == 2
        assert report["service"][arm]["brier"] == pytest.approx((0.25 + p**2) / 2)
        assert overview["service_brier"][arm] == report["service"][arm]["brier"]
    assert report["coverage"]["zero_shot"]["substituted"] == 2
    assert not week.prompts


def test_late_original_source_archive_predating_the_week_invalidates_a_wheel_hit(week):
    slot = week.slot
    week.now = slot.verify_after
    week.publish("2.0.0", slot.start + SECOND, wheel=True)
    week.run(cohort.VERIFY)
    assert week.run(cohort.ASSESS)["scored"]
    original = week.inspect()["verification"]
    assert original["outcome"] == 1
    week.now += HOUR
    week.publish("2.0.0", slot.start - US)
    corrected = week.fetch()
    result = week.inspect()
    assert result["verification"] == original
    assert result["dispute"]["evidence_id"] == corrected.ids[0]
    assert result["row"]["review"] and result["row"]["outcome"] is None
    assert week.overview()["verified"] == 0


def _incomplete_index(week, *, omit_releases=False):
    def respond(request):
        data = week.index(request).json()
        data["info"]["version"] = "2.0.0"
        data["urls"] = data["releases"].pop("2.0.0")
        if omit_releases:
            del data["releases"]
        return httpx.Response(
            200, headers={"Date": format_datetime(week.now, usegmt=True)}, json=data
        )

    week.feeds.transport = httpx.MockTransport(respond)


def test_current_file_missing_from_release_map_cannot_prove_a_negative(week):
    week.now = week.slot.verify_after
    week.publish("2.0.0", week.slot.start + HOUR)
    # The current-version file list itself contradicts the apparent absence
    # in the release map, even though the map goes back several years.
    _incomplete_index(week)
    with suppress(sources.DataError):
        week.run(cohort.VERIFY)
    assert week.inspect()["row"]["outcome"] is None
    assert study.report(week.db)["report"]["service"]["candidate"]["n"] == 0


def test_retry_with_only_current_version_cannot_erase_a_complete_receipt(week):
    week.now = week.slot.verify_after
    week.publish("2.0.0", week.slot.start + HOUR)
    original = week.fetch()
    week.connect(week.db.config)
    week.now += HOUR
    _incomplete_index(week, omit_releases=True)
    assert week.run(cohort.VERIFY)["status"] == "verified"
    label = week.inspect()["verification"]
    assert label["outcome"] == 1 and label["source"]["evidence_id"] == original.ids[0]
    assert label["source"]["checked_at"] == iso(original.fetched_at)


def test_bad_http_clock_on_an_earlier_check_cannot_block_the_first_usable_receipt(week):
    week.now = week.slot.verify_after
    week.publish("2.0.0", week.slot.start + HOUR)
    week.publish("2.0.1", week.now - 5 * SECOND)

    def stale(request):
        response = week.index(request)
        response.headers["Date"] = format_datetime(week.now - 10 * SECOND, usegmt=True)
        return response

    # A separate reader sees a post-week file newer than its own HTTP Date.
    # The next check of the same body has a consistent server clock.
    week.feeds.transport = httpx.MockTransport(stale)
    with suppress(sources.DataError):
        week.fetch()
    week.connect(week.db.config)
    week.now += SECOND
    usable = week.fetch()
    week.now += HOUR
    week.publish("2.0.2", week.now - SECOND)
    assert week.run(cohort.VERIFY)["status"] == "verified"
    label = week.inspect()["verification"]
    assert label["outcome"] == 1 and label["source"]["evidence_id"] == usable.ids[0]
    assert label["source"]["checked_at"] == iso(usable.fetched_at)
