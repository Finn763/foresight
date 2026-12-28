"""提前一周交付观察的离线合成样例。所有日期均由测试给定。"""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from predictor.nextgen.delivery_scores import summarize

OPEN = datetime(2026, 12, 28, tzinfo=UTC)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
US = timedelta(microseconds=1)
LATER = OPEN + 400 * DAY


def row(project="numpy", day=0, **changes):
    opened = OPEN + day * DAY
    return (
        dict(
            id=f"{project}-{day}",
            project=project,
            opens_at=opened.isoformat(),
            cutoff=(opened + DAY).isoformat(),
            start=(opened + 8 * DAY).isoformat(),
            end=(opened + 15 * DAY).isoformat(),
            issued_at=(opened + US).isoformat(),
            verified_at=(opened + 15 * DAY + HOUR).isoformat(),
            outcome=1,
            candidate=1.0,
            baseline=0.0,
            zero_shot=None,
            refused=False,
            review=False,
        )
        | changes
    )


def test_empty_diagnostics_have_no_fabricated_scores_or_authority():
    report = summarize([], as_of=OPEN + US)
    assert report["as_of"] == "2026-12-28T00:00:00.000001Z"
    assert report["diagnostic_only"] is True
    assert report["official"] is report["can_promote"] is report["can_claim"] is False
    assert report["counts"]["total"] == report["counts"]["verified"] == 0
    for arm in ("candidate", "baseline", "zero_shot"):
        assert report["service"][arm]["n"] == report["answered"][arm]["n"] == 0
        assert report["service"][arm]["brier"] is None
        assert report["coverage"][arm]["rate"] is None
        assert report["coverage"][arm]["refusal_rate"] is None
    for control in ("baseline", "zero_shot"):
        comparison = report["comparisons"][control]
        assert comparison["n"] == 0
        assert comparison["coverage"] is comparison["brier_skill"] is None
        assert comparison["intervals"]["event"] == {"groups": 0, "gain": None, "ci": None}
    json.dumps(report, allow_nan=False)


def test_service_keeps_every_verified_target_but_pairs_require_two_real_answers():
    absent = dict(candidate=None, baseline=None)
    rows = [
        row(zero_shot=0.25),
        row("ruff", candidate=0.0, baseline=0.5, outcome=0),
        row("pandas", 1, **absent, zero_shot=0.0),
        row("uv", 1, **absent, refused=True),
        row("jax", 2, **absent, issued_at=None, outcome=0),
        row("scipy", 2, **absent, refused=True, zero_shot=0.5, outcome=0),
    ]
    untouched = deepcopy(rows)
    report = summarize(rows, as_of=LATER)
    assert rows == untouched
    assert summarize(rows[::-1], as_of=LATER) == report
    counts = report["counts"]
    assert counts["total"] == counts["verified"] == 6
    assert counts["issued"] == 5 and counts["missed"] == 1
    assert counts["refused"] == counts["missing"] == 2
    assert counts["zero_shot_missing"] == 3
    for arm, total in (("candidate", 1.0), ("baseline", 2.25), ("zero_shot", 2.5625)):
        assert report["service"][arm]["n"] == 6
        assert report["service"][arm]["brier"] == pytest.approx(total / 6)
    assert report["answered"]["candidate"]["brier"] == 0
    assert report["answered"]["baseline"]["brier"] == 0.625
    assert report["answered"]["zero_shot"]["brier"] == pytest.approx(1.8125 / 3)
    for arm in ("candidate", "baseline"):
        assert report["coverage"][arm] == dict(
            answered=2, refused=2, missing=2, substituted=4, rate=1 / 3, refusal_rate=1 / 3
        )
    assert report["coverage"]["zero_shot"] == dict(
        answered=3, refused=0, missing=3, substituted=3, rate=0.5, refusal_rate=0.0
    )
    baseline = report["comparisons"]["baseline"]
    assert baseline["n"] == 2 and baseline["coverage"] == 1 / 3
    assert baseline["intervals"]["event"]["gain"] == 0.625
    assert baseline["brier_skill"] == 1.0
    zero = report["comparisons"]["zero_shot"]
    assert zero["n"] == 1 and zero["coverage"] == 1 / 6
    assert zero["candidate"]["n"] == zero["reference"]["n"] == 1
    assert zero["candidate"]["brier"] == 0
    assert zero["reference"]["brier"] == zero["intervals"]["event"]["gain"] == 0.5625


@pytest.mark.parametrize("baseline", [0.0, 1e-160])
def test_zero_or_tiny_control_loss_cannot_produce_nonfinite_skill(baseline):
    report = summarize([row(outcome=0, baseline=baseline)], as_of=LATER)
    comparison = report["comparisons"]["baseline"]
    assert comparison["n"] == 1 and comparison["brier_skill"] is None
    assert comparison["intervals"]["event"]["gain"] == -1
    json.dumps(report, allow_nan=False)


def test_future_freeze_and_result_are_invisible_until_their_actual_microsecond():
    issued = OPEN + DAY - US
    verified = OPEN + 15 * DAY + HOUR + US
    complete = row(issued_at=issued.isoformat(), verified_at=verified.isoformat(), zero_shot=0.7)
    pending = complete | dict(verified_at=None, outcome=None)
    unsigned = pending | dict(candidate=None, baseline=None, zero_shot=None, issued_at=None)
    for at in (OPEN - US, OPEN, issued - US):
        assert summarize([complete], as_of=at) == summarize([unsigned], as_of=at)
    for at in (issued, OPEN + 8 * DAY, verified - US):
        assert summarize([complete], as_of=at) == summarize([pending], as_of=at)
    assert summarize([complete], as_of=issued)["counts"]["issued"] == 1
    assert summarize([complete], as_of=verified - US)["service"]["candidate"]["n"] == 0
    assert summarize([complete], as_of=verified)["service"]["candidate"]["n"] == 1
    refusal = unsigned | dict(refused=True, issued_at=issued.isoformat())
    assert summarize([refusal], as_of=issued - US) == summarize([unsigned], as_of=issued - US)
    signed = summarize([refusal], as_of=issued)
    assert signed["counts"]["refused"] == signed["counts"]["issued"] == 1
    assert signed["coverage"]["candidate"]["refused"] == 0


def test_frozen_answer_counts_do_not_require_truth_or_count_unsigned_slots():
    pending = dict(outcome=None, verified_at=None)
    absent = dict(candidate=None, baseline=None)
    rows = [
        row("numpy", **pending, candidate=0.5),
        row("ruff", **pending, **absent, zero_shot=0.0),
        row("scipy", 1, **pending, **absent, refused=True),
        row("jax", 1, **pending, zero_shot=0.5),
        row("uv", 2, **pending, **absent, issued_at=None),
        row("pandas", 2, **pending, zero_shot=0.9),
    ]
    report = summarize(rows, as_of=OPEN + 2 * DAY)
    counts = report["counts"]
    assert counts["awaiting_issue"] == 2 and counts["issued"] == 4
    assert counts["statistical_answered"] == counts["zero_shot_answered"] == 2
    assert counts["missing"] == counts["refused"] == 1
    assert counts["zero_shot_missing"] == 2 and counts["missed"] == 0
    assert counts["verified"] == report["answered"]["candidate"]["n"] == 0
    assert report["comparisons"]["zero_shot"]["n"] == 0


@pytest.mark.parametrize(
    ("at", "phase", "missed", "overdue"),
    [
        (OPEN - US, "future", 0, 0),
        (OPEN, "awaiting_issue", 0, 0),
        (OPEN + DAY - US, "awaiting_issue", 0, 0),
        (OPEN + DAY, "awaiting_observation", 1, 0),
        (OPEN + 8 * DAY - US, "awaiting_observation", 1, 0),
        (OPEN + 8 * DAY, "observing", 1, 0),
        (OPEN + 15 * DAY - US, "observing", 1, 0),
        (OPEN + 15 * DAY, "awaiting_verification", 1, 0),
        (OPEN + 17 * DAY, "awaiting_verification", 1, 0),
        (OPEN + 17 * DAY + US, "awaiting_verification", 1, 1),
    ],
)
def test_unanswered_calendar_targets_are_not_early_misses_or_negative_outcomes(
    at, phase, missed, overdue
):
    empty = row(candidate=None, baseline=None, issued_at=None, outcome=None, verified_at=None)
    report = summarize([empty], as_of=at)
    counts = report["counts"]
    assert counts["total"] == counts[phase] == 1
    assert counts["missed"] == counts["missing"] == counts["zero_shot_missing"] == missed
    assert counts["overdue"] == overdue
    assert counts["issued"] == counts["verified"] == 0
    assert report["service"]["candidate"]["n"] == 0


def test_retracted_verification_excludes_all_arms_and_does_not_erase_issuance():
    revoked = row(outcome=None, verified_at=None, review=True, zero_shot=0.2)
    report = summarize([revoked], as_of=LATER)
    counts = report["counts"]
    assert counts["review"] == counts["issued"] == 1
    assert counts["verified"] == counts["awaiting_verification"] == counts["overdue"] == 0
    assert all(score["n"] == 0 for score in report["service"].values())
    assert all(pair["n"] == 0 for pair in report["comparisons"].values())


def test_shared_calendar_weeks_and_projects_get_equal_weight_per_group():
    # Target starts Jan 5, Jan 5, Jan 6, Jan 11 and Feb 2. Gains are 1, 0, -1, 1, 1.
    rows = [
        row(),
        row("ruff", baseline=1.0),
        row("uv", 1, outcome=0),
        row("pandas", 6),
        row("numpy", 28),
    ]
    intervals = summarize(rows, as_of=LATER)["comparisons"]["baseline"]["intervals"]
    for dimension, groups, gain in (
        ("event", 5, 0.4),
        ("day", 4, 0.375),
        ("week", 3, 2 / 3),
        ("weekday", 3, 2 / 9),
        ("month", 2, 0.625),
        ("project", 4, 0.25),
        ("project_month", 5, 0.4),
    ):
        interval = intervals[dimension]
        assert interval["groups"] == groups
        assert interval["gain"] == pytest.approx(gain)
        assert interval["ci"] == [-1, 1]
        assert "p_value" not in interval


def test_iso_weeks_span_new_year_and_repeat_week_numbers_stay_distinct():
    # Starts on 2026-12-31 and 2027-01-01 belong to one ISO week.
    # Starts on 2027-01-05 and 2028-01-04 are week one of different years.
    rows = [row("uv", -5), row("ruff", -4), row(), row("numpy", 364)]
    groups = summarize(rows, as_of=LATER)["comparisons"]["baseline"]["intervals"]
    assert groups["week"]["groups"] == 3
    assert groups["day"]["groups"] == 4
    assert groups["month"]["groups"] == 3


def test_full_synthetic_calendar_keeps_future_targets_out_and_never_grants_a_claim():
    rows = [
        row(f"package-{slot:02}", cycle * 14 + slot // 2)
        for cycle in range(24)
        for slot in range(28)
    ]
    snapshot = summarize(rows, as_of=OPEN + 16 * DAY + HOUR)
    counts = snapshot["counts"]
    assert counts["total"] == 672 and counts["future"] == 638
    assert counts["issued"] == 34
    assert counts["verified"] == 4
    assert counts["observing"] == 14 and counts["awaiting_observation"] == 16
    assert snapshot["answered"]["candidate"]["n"] == 4
    complete = summarize(rows, as_of=LATER)
    comparison = complete["comparisons"]["baseline"]
    assert comparison["n"] == 672
    assert comparison["intervals"]["day"]["groups"] == 336
    assert comparison["intervals"]["project"]["groups"] == 28
    assert comparison["intervals"]["event"]["ci"][0] > 0
    assert complete["diagnostic_only"] is True
    assert complete["official"] is complete["can_claim"] is complete["can_promote"] is False
    assert "p_value" not in json.dumps(complete, allow_nan=False)


def test_signing_at_open_and_verifying_at_the_last_microsecond_are_allowed():
    target = row(issued_at="2026-12-28T00:00:00.000000Z", verified_at=(OPEN + 17 * DAY).isoformat())
    assert summarize([target], as_of=OPEN)["counts"]["issued"] == 1
    assert summarize([target], as_of=OPEN + 17 * DAY)["counts"]["verified"] == 1


@pytest.mark.parametrize(
    "at", [None, OPEN.replace(tzinfo=None), datetime.fromisoformat("2027-01-01T02:00:00+02:00")]
)
def test_as_of_must_be_utc_even_when_calendar_is_empty(at):
    with pytest.raises(ValueError):
        summarize([], as_of=at)


@pytest.mark.parametrize(
    "change",
    [
        dict(extra=0),
        dict(id=""),
        dict(project=" numpy"),
        dict(id=1),
        dict(refused=0),
        dict(review=1),
        dict(outcome=True),
        dict(outcome=0.0),
        dict(outcome=2),
        dict(outcome=None),
        dict(verified_at=None),
        dict(review=True),
        dict(candidate=1),
        dict(candidate=True),
        dict(baseline="0.1"),
        dict(baseline=float("inf")),
        dict(zero_shot=float("nan")),
        dict(zero_shot=-0.01),
        dict(candidate=1.0001),
        dict(candidate=None),
        dict(baseline=None),
        dict(refused=True),
        dict(issued_at=None),
        dict(candidate=None, baseline=None),
        dict(candidate=None, baseline=None, refused=True, issued_at=None),
        dict(candidate=None, baseline=None, zero_shot=0.5, issued_at=None),
        dict(opens_at=OPEN),
        dict(opens_at="2026-12-28T00:00:00"),
        dict(start="2027-01-05T01:00:00+01:00"),
        dict(issued_at="2026-12-28T00:00:00.1234567Z"),
        dict(issued_at="2026-12-28T00:00:00+00:00:00.1"),
        dict(issued_at=(OPEN - US).isoformat()),
        dict(issued_at=(OPEN + DAY).isoformat()),
        dict(issued_at=(OPEN + DAY + US).isoformat()),
        dict(cutoff=(OPEN + DAY + US).isoformat()),
        dict(start=(OPEN + 8 * DAY - US).isoformat()),
        dict(end=(OPEN + 15 * DAY + US).isoformat()),
        dict(verified_at=(OPEN + 15 * DAY + HOUR - US).isoformat()),
        dict(verified_at=(OPEN + 17 * DAY + US).isoformat()),
    ],
)
def test_inconsistent_records_fail_closed_including_unscored_rows(change):
    with pytest.raises(ValueError):
        summarize([row(**change)], as_of=OPEN - US)


def test_calendar_requires_a_list_of_complete_dicts_and_midnight_utc():
    partial = row()
    del partial["zero_shot"]
    shifted = row()
    for key in ("opens_at", "cutoff", "start", "end", "issued_at", "verified_at"):
        shifted[key] = (datetime.fromisoformat(shifted[key]) + US).isoformat()
    for rows in ((row(),), [None], [partial], [shifted]):
        with pytest.raises(ValueError):
            summarize(rows, as_of=LATER)


def test_retries_renamed_duplicates_and_overlapping_project_windows_cannot_add_events():
    first = row("llama-index")
    for other in (
        first,
        row("numpy", 10, id=first["id"]),
        row("llama-index", id="different"),
        row("llama-index", 6),
        row("LLAMA_Index", 1),
    ):
        with pytest.raises(ValueError):
            summarize([other, row("uv", 3), first], as_of=OPEN - US)
    adjacent = summarize([row("llama-index", 7), first], as_of=LATER)
    assert adjacent["counts"]["verified"] == 2
    assert adjacent["comparisons"]["baseline"]["intervals"]["project"]["groups"] == 1
