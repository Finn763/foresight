"""Offline delivery-week checks with a synthetic calendar and a real SQLite ledger."""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from hashlib import sha256
from types import SimpleNamespace

import httpx
import pytest

from predictor.nextgen import delivery_cohort as cohort
from predictor.nextgen import delivery_proof as proof
from predictor.nextgen import delivery_weeks as study
from predictor.nextgen import sources
from predictor.nextgen.common import iso
from predictor.nextgen.db import Ledger

DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)
OPEN = datetime(2030, 1, 7, tzinfo=UTC)
FIRST = cohort.Slot("samplepkg", OPEN)
NEXT = cohort.Slot(FIRST.project, OPEN + 14 * DAY)


def release(version, at, suffix=".tar.gz"):
    name = f"{FIRST.project}-{version}{suffix}"
    return [
        dict(
            packagetype="sdist",
            filename=name,
            url=f"https://files.pythonhosted.org/packages/{name}",
            digests={"sha256": sha256(version.encode()).hexdigest()},
            size=1234,
            yanked=False,
            upload_time_iso_8601=iso(at),
        )
    ]


class WeekRun:
    def __init__(self, home):
        self.config = SimpleNamespace(
            home=home, dsn=lambda: None, offline=False, sec_user_agent="test", http_timeout=1
        )
        self.now = OPEN + SECOND
        self.server = None
        self.history = {"1.0.0": release("1.0.0", OPEN - 500 * DAY)}
        self.releases = self.history.copy()
        self.restart()
        assert not self.db.pg and self.db.init()

    def restart(self):
        self.db = Ledger(self.config, clock=lambda: self.now)
        self.feeds = sources.Feeds(
            self.db, settings=object(), transport=httpx.MockTransport(self.respond)
        )

    def respond(self, request):
        assert request.method == "GET" and str(request.url) == FIRST.rule.source
        headers = {"Date": format_datetime(self.server or self.now, usegmt=True)}
        if self.releases is None:
            return httpx.Response(200, headers=headers, content=b"")
        return httpx.Response(
            200, headers=headers, json={"info": {"name": FIRST.project}, "releases": self.releases}
        )

    def run(self, kind, slot=FIRST):
        return study.execute(
            self.db,
            kind,
            slot.id,
            lease=lambda t: None,
            feeds=self.feeds,
            client=SimpleNamespace(local=False, enabled=False),
        )

    def inspect(self):
        return study.report(self.db, slot_id=FIRST.id)

    def overview(self):
        with self.db.tx() as t:
            return study.overview(t, self.db.now())


@pytest.fixture
def signed(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected settings or external request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(sources.Settings, "__init__", forbidden)
    # Supply a test plan directly. No registration, task queue or model invocation.
    plan = dict(
        registered_at=iso(OPEN - DAY),
        starts_at=iso(OPEN),
        test_at=iso(OPEN + 365 * DAY),
        targets=2,
    )
    monkeypatch.setattr(study, "read", lambda t, stamp: plan)
    monkeypatch.setattr(study, "slots", lambda registered_at: (FIRST, NEXT))
    answers = SimpleNamespace(
        predict=lambda times, origin: dict(baseline=0.5, candidate=0.25, parameters={})
    )
    monkeypatch.setattr(study, "delivery_model", answers)
    week = WeekRun(tmp_path / "week")
    week.run(cohort.ISSUE)
    assert week.inspect()["row"]["issued_at"] == iso(week.now)
    return week


@pytest.mark.parametrize("empty", [None, {"2.0.0": []}], ids=["empty-body", "no-files"])
def test_restart_can_finish_from_the_first_complete_receipt_when_retry_is_empty(signed, empty):
    signed.now = FIRST.verify_after
    signed.releases["2.0.0"] = release("2.0.0", FIRST.start)
    # Stop between durable source capture and committing the independent verdict.
    _, original, _ = proof.collect(signed.db, FIRST, signed.feeds, verifying=True)
    assert signed.inspect()["verification"] is None

    signed.restart()
    signed.now = FIRST.expires - SECOND
    signed.releases = empty
    with signed.db.tx() as t:
        rows = proof.archive(signed.db, t, FIRST, original, signed.db.now())
    assert rows[-1]["at"] == iso(FIRST.start)
    signed.run(cohort.VERIFY)
    label = signed.inspect()["verification"]
    assert label["source"] == original
    assert (label["outcome"], label["at"]) == (1, iso(signed.now))


def test_first_receipt_must_cover_the_week_before_it_can_prove_absence(signed):
    signed.now = FIRST.verify_after
    # This response only covers the instant after the week, with no earlier files.
    signed.releases = {"2.0.0": release("2.0.0", FIRST.end + SECOND)}
    partial = signed.feeds.fetch("tech:" + FIRST.project)
    assert partial.coverage_start > FIRST.end

    signed.restart()
    signed.now += SECOND
    signed.releases.update(signed.history)
    signed.run(cohort.VERIFY)
    label = signed.inspect()["verification"]
    assert label["outcome"] == 0 and label["source"]["checked_at"] == iso(signed.now)


def test_restart_preserves_first_usable_check_when_three_checks_share_one_body(signed):
    signed.now = FIRST.verify_after
    signed.server = signed.now + 2 * SECOND
    ahead = signed.feeds.fetch("tech:" + FIRST.project)

    signed.now += SECOND
    signed.server = None
    _, usable, _ = proof.collect(signed.db, FIRST, signed.feeds, verifying=True)
    assert usable["evidence_id"] == ahead.ids[0]
    # This check was already usable while the earlier HTTP Date was still in the future.
    signed.restart()
    signed.now += 2 * SECOND
    signed.run(cohort.VERIFY)
    assert signed.inspect()["verification"]["source"] == usable


def test_future_http_date_cannot_trigger_review_in_an_earlier_view(signed):
    signed.now = FIRST.verify_after
    signed.server = signed.now + 2 * SECOND
    signed.releases["2.0.0"] = release("2.0.0", FIRST.start)
    signed.feeds.fetch("tech:" + FIRST.project)

    signed.now += SECOND
    signed.server = None
    signed.releases = signed.history
    signed.run(cohort.VERIFY)
    early = signed.inspect()
    signed.now += SECOND
    later = signed.inspect()
    assert (early["row"]["review"], later["row"]["review"]) == (False, True)


def test_check_that_only_becomes_visible_at_expiry_cannot_reopen_a_score(signed):
    signed.now = FIRST.verify_after
    signed.run(cohort.VERIFY)
    signed.run(cohort.ASSESS)
    scored = signed.inspect()["row"]
    assert scored["outcome"] == 0

    signed.now = FIRST.expires - SECOND
    signed.server = FIRST.expires
    signed.releases["2.0.0"] = release("2.0.0", FIRST.start)
    signed.feeds.fetch("tech:" + FIRST.project)
    assert signed.inspect()["row"] == scored
    signed.now = FIRST.expires
    assert (signed.inspect()["row"]["outcome"], signed.overview()["verified"]) == (0, 1)


def test_next_issue_without_a_release_exposes_a_six_day_backfill(signed):
    signed.now = NEXT.opens + SECOND
    signed.run(cohort.ISSUE, NEXT)
    previous = study.report(signed.db, slot_id=NEXT.id)["issue"]
    assert previous["at"] == iso(signed.now) < iso(FIRST.end)

    signed.restart()
    signed.now = FIRST.verify_after
    signed.releases["2.0.0"] = release("2.0.0", FIRST.start)
    signed.run(cohort.VERIFY)
    signed.run(cohort.ASSESS)
    row = signed.inspect()["row"]
    assert (row["review"], row["outcome"], signed.overview()["verified"]) == (True, None, 0)


def test_next_issue_and_previous_verification_must_compare_first_file_identity(signed):
    signed.now = NEXT.opens + SECOND
    signed.releases["2.0.0"] = release("2.0.0", FIRST.start)
    signed.run(cohort.ISSUE, NEXT)
    earlier = study.report(signed.db, slot_id=NEXT.id)["evidence"]["source"]

    # Same compressed bytes and upload instant, different official filename and URL.
    signed.restart()
    signed.now = FIRST.verify_after
    signed.releases["2.0.0"] = release("2.0.0", FIRST.start, ".tgz")
    signed.run(cohort.VERIFY)
    result = signed.inspect()
    latest = result["verification"]["source"]
    assert earlier["evidence_id"] != latest["evidence_id"]
    assert (result["row"]["review"], result["row"]["outcome"]) == (True, None)


def test_delayed_assessment_cannot_change_the_overview_at_the_annual_cutoff(signed):
    signed.now = FIRST.verify_after
    signed.run(cohort.VERIFY)
    signed.now = OPEN + 365 * DAY
    frozen = signed.overview()
    assert (frozen["missed"], frozen["awaiting_assessment"], frozen["verified"]) == (1, 1, 0)

    signed.restart()
    signed.now += timedelta(microseconds=1)
    signed.run(cohort.ASSESS)
    # The raw report and overview both cap their effective clock at test_at.
    cutoff = study.report(signed.db)["as_of"]
    assert cutoff == frozen["test_at"] < signed.db.now()
    with signed.db.tx() as t:
        assert study.overview(t, cutoff) == frozen
    latest = signed.overview()
    assert (latest["awaiting_assessment"], latest["verified"]) == (1, 0)
