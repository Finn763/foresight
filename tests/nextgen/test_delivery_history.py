"""Synthetic guards for the separate, retrospective delivery report."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from predictor.nextgen import delivery_history as history
from predictor.nextgen.db import InvalidLedger
from predictor.nextgen.delivery_cohort import Slot

SLOT = Slot("example", datetime(2025, 2, 3, tzinfo=UTC))
US = timedelta.resolution
PAST = [SLOT.opens - timedelta(days=d) for d in range(530, 0, -15)]


@pytest.mark.parametrize(
    "at,outcome",
    [
        (SLOT.opens, 0),
        (SLOT.start - US, 0),
        (SLOT.start, 1),
        (SLOT.end - US, 1),
        (SLOT.end, 0),
    ],
)
def test_reconstruction_calls_estimator_only_on_the_pre_origin_rows(monkeypatch, at, outcome):
    original = history.delivery_model.predict
    expected = original(PAST, SLOT.opens)
    calls = []

    def recorded(times, when):
        calls.append((times, when))
        return original(times, when)

    monkeypatch.setattr(history.delivery_model, "predict", recorded)
    result = history._historical(SLOT, [*PAST, at])
    assert calls == [(PAST, SLOT.opens)]
    assert result["history_n"] == len(PAST) and result["outcome"] == outcome
    assert result["status"] == "answered"
    assert all(result[key] == value for key, value in expected.items())


def test_independent_arithmetic_rejects_different_estimate(monkeypatch):
    answer = history.delivery_model.predict(PAST, SLOT.opens)
    answer["candidate"] += 0.00001
    monkeypatch.setattr(history.delivery_model, "predict", lambda *args: answer)
    with pytest.raises(InvalidLedger, match="有理数"):
        history._historical(SLOT, PAST)


def test_missing_upload_history_does_not_become_a_negative_label_or_a_real_pair():
    new = history._historical(SLOT, [SLOT.start])
    declined = history._historical(SLOT, [SLOT.opens - US, SLOT.start])
    assert new["status"] == "uncovered" and new["outcome"] is None
    assert declined["status"] == "refused" and declined["outcome"] == 1
    summary = history._summary([new, declined])
    assert summary["targets"] == 2 and summary["uncovered"] == 1
    assert summary["covered"] == summary["refused"] == 1 and not summary["paired"]
    for arm in ("baseline", "candidate"):
        assert summary[arm]["service"]["brier"] == 0.25
        assert summary[arm]["answered"]["brier"] is None


def test_archive_pin_is_required_before_any_model_call(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unauthenticated snapshot reached the model")

    monkeypatch.setattr(history.delivery_model, "predict", forbidden)
    bad = tmp_path / "wrong-archive.zip"
    bad.write_bytes(b"not an official snapshot")
    with pytest.raises(InvalidLedger):
        history.reconstruct(bad)


def test_output_never_overwrites_previous_reports_or_accepts_a_changed_replay(
    tmp_path, monkeypatch
):
    report = dict(
        samples_sha256="0" * 64,
        summary=history._summary([history._historical(SLOT, PAST)]),
        official=False,
    )
    monkeypatch.setattr(history, "reconstruct", lambda path: report)
    output = tmp_path / "report.json"
    history.main(["fixture", "--output", str(output)])
    original = output.read_bytes()
    history.main(["fixture", "--verify", str(output)])
    with pytest.raises(FileExistsError):
        history.main(["fixture", "--output", str(output)])
    assert original == output.read_bytes() and json.loads(original) == report
    report["official"] = True
    with pytest.raises(InvalidLedger, match="重放不一致"):
        history.main(["fixture", "--verify", str(output)])
    assert original == output.read_bytes()


@pytest.mark.parametrize("first", [406, 407, 620, 1014])
def test_standalone_day_counter_matches_the_microsecond_cutoff(first):
    from scripts import verify_offline_scores as offline

    epochs = [-first, -62, -35, -34, -33, -29, -28, -27, -15, -14, -8, -7, -6, -1]
    dates = [SLOT.opens + timedelta(days=n) for n in epochs]
    dates += [SLOT.opens - US]
    actual = history._historical(SLOT, dates)
    reference = offline._week_prices({(t - SLOT.opens).days for t in dates})
    if reference is None:
        assert actual["status"] == "refused"
    else:
        assert actual["status"] == "answered"
        assert all(actual[k] == v for k, v in reference.items())


def test_standalone_verifier_rejects_future_inputs_and_an_unpinned_directory(tmp_path):
    from scripts import verify_offline_scores as offline

    with pytest.raises(ValueError, match="截点"):
        offline._week_prices({-1000, 0})
    wrong = tmp_path / "other.zip"
    wrong.write_bytes(b"other export")
    with pytest.raises(ValueError, match="发行目录"):
        offline._delivery_dates(wrong, {"archive_sha256": offline._DELIVERY_ARCHIVE})
