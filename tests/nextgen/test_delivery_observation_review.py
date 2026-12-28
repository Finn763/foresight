"""Cross-round and crash tests for the diagnostic delivery week, entirely offline."""

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from hashlib import sha256

import httpx
import pytest

from predictor.config import Settings
from predictor.nextgen import contracts, jobs, local, models, science, settlement, sources
from predictor.nextgen import delivery_cohort as cohort
from predictor.nextgen import delivery_weeks as study
from predictor.nextgen.common import Config, dumps, instant, iso
from predictor.nextgen.db import InvalidLedger, Ledger
from predictor.nextgen.evidence import EvidenceStore

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
SECOND = timedelta(seconds=1)
US = timedelta(microseconds=1)


class Week:
    def __init__(self, home):
        self.now = datetime(2026, 12, 27, 19, tzinfo=UTC)
        config = Config.model_construct(
            home=home,
            database_url=None,
            provider="local",
            model_enabled=True,
            search_enabled=False,
            daily_cny=0,
            monthly_cny=0,
        )
        self.connect(config)
        assert not self.db.pg and self.db.init()
        self.plan = cohort.register(self.db)["plan"]
        self.slots = cohort.slots(self.plan["registered_at"])
        self.slot = self.slots[0]
        self.now = self.slot.opens + HOUR
        # 64 complete historical windows. The oldest 26 hit, the most recent 26
        # all have an inactive lookback and no hit. An upload at O would flip it.
        self.history = [self.slot.opens - 491 * DAY] + [
            self.slot.opens - lag * DAY for lag in range(454, 278, -7)
        ]
        self.extra = []
        self.requests = []
        self.prompts = []
        self.probability = 0.2

    def connect(self, config):
        self.db = Ledger(config, clock=lambda: self.now)
        self.feeds = sources.Feeds(
            self.db, settings=object(), transport=httpx.MockTransport(self.index)
        )
        self.client = models.ResearchClient(
            self.db, settings=object(), transport=httpx.MockTransport(self.respond)
        )

    def publish(self, version, at, *, wheel=False, yanked=False):
        self.extra.append((version, at, wheel, yanked))

    def index(self, request):
        assert request.method == "GET" and request.url.host == "pypi.org"
        assert "authorization" not in request.headers
        project = request.url.path.split("/")[-2]
        self.requests.append(project)
        files = [(f"1.0.{i}", at, False, False) for i, at in enumerate(self.history)]
        releases = {}
        for version, at, wheel, yanked in [*files, *self.extra]:
            assert at <= self.now
            filename = f"{project}-{version}" + ("-py3-none-any.whl" if wheel else ".tar.gz")
            releases.setdefault(version, []).append(
                dict(
                    packagetype="bdist_wheel" if wheel else "sdist",
                    filename=filename,
                    url="https://files.pythonhosted.org/packages/" + filename,
                    digests={"sha256": sha256(filename.encode()).hexdigest()},
                    size=1234,
                    yanked=yanked,
                    upload_time_iso_8601=iso(at),
                )
            )
        return httpx.Response(
            200,
            headers={"Date": format_datetime(self.now, usegmt=True)},
            json={"info": {"name": project}, "releases": releases},
        )

    def respond(self, request):
        assert request.method == "POST" and request.url.host == "127.0.0.1"
        self.prompts.append(json.loads(request.content))
        answer = dumps(dict(probability=self.probability, reason="独立估计"))
        return httpx.Response(
            200,
            json=dict(
                model=local.MODEL,
                id=f"reply-{len(self.prompts)}",
                usage=dict(prompt_tokens=80, completion_tokens=12, total_tokens=92),
                choices=[
                    dict(finish_reason="stop", message=dict(role="assistant", content=answer))
                ],
            ),
        )

    def run(self, kind=cohort.ISSUE, slot=None, *, lease=lambda t: None):
        return study.execute(
            self.db, kind, (slot or self.slot).id, lease=lease, feeds=self.feeds, client=self.client
        )

    def inspect(self, slot=None):
        return study.report(self.db, slot_id=(slot or self.slot).id)

    def fetch(self):
        return self.feeds.fetch("tech:" + self.slot.project)

    def overview(self):
        with self.db.tx() as tx:
            return study.overview(tx, self.db.now())

    def schedule(self, kind):
        with self.db.tx(write=True) as tx:
            cohort.schedule(tx, self.db.now(), new=kind == cohort.ISSUE)
            return tx.scalar(
                "SELECT id FROM jobs WHERE kind=? AND payload=? ORDER BY created_at DESC LIMIT 1",
                [kind, dumps({"slot": self.slot.id})],
            )


@pytest.fixture
def week(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected settings, service or network access")

    monkeypatch.setattr(Config, "__init__", forbidden)
    monkeypatch.setattr(Settings, "__init__", forbidden)
    monkeypatch.setattr(Config, "dsn", lambda self: None)
    monkeypatch.setattr(local, "headers", lambda config: {})
    monkeypatch.setattr(local, "ensure", forbidden)
    monkeypatch.setattr(models.ResearchClient, "_post", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    return Week(tmp_path / "synthetic")


def test_same_day_arms_use_only_preopen_history_and_their_own_contract(week):
    first, second = week.slots[:2]
    week.run(slot=first)
    week.now += SECOND
    week.publish("2.0.0", second.opens)
    week.publish("2.0.1", second.opens + SECOND)
    week.probability = 0.8
    week.run(slot=second)
    a, b = week.inspect(first), week.inspect(second)
    assert a["evidence"]["source"]["digest"] != b["evidence"]["source"]["digest"]
    for case, prompt, p in zip((a, b), week.prompts, (0.2, 0.8), strict=True):
        row, signed, receipt = case["row"], case["issue"], case["evidence"]
        assert signed["slot"] == receipt["slot"] == row["id"]
        assert signed["input_sha256"] == sha256(dumps(receipt).encode()).hexdigest()
        assert signed["cutoff"] == receipt["at"] == receipt["source"]["checked_at"]
        assert row["candidate"] == pytest.approx(1391 / 5070)
        assert row["baseline"] == pytest.approx(26.5 / 65)
        assert row["zero_shot"] == p
        system, user = prompt["messages"]
        assert system == {"role": "system", "content": week.plan["zero_shot"]["system"]}
        assert json.loads(user["content"]) == {"contract": case["rule"], "as_of": receipt["at"]}
        assert case["rule"]["subject"] == row["project"]
        assert signed["zero_shot"]["request_sha256"] == sha256(dumps(prompt).encode()).hexdigest()
    assert a["issue"]["zero_shot"]["call_id"] != b["issue"]["zero_shot"]["call_id"]
    assert week.db.integrity()["expenses"] == 0


def test_legacy_positive_does_not_mean_delivery_in_the_later_week(week):
    slot = week.slot
    proposal = contracts.live_proposal(week.db, week.fetch(), days=14)
    qid = proposal.enroll(week.db)
    week.now += SECOND
    week.run()
    signed = week.inspect()["issue"]
    week.publish("2.0.0", slot.start - US)
    week.publish("2.0.0", slot.start, wheel=True)  # not the first upload of this version
    week.publish("2.0.1rc1", slot.start + SECOND)
    week.publish("2.0.2", slot.start + DAY, yanked=True)
    week.now = proposal.rule.window_end + HOUR
    legacy = settlement.settle(week.db, qid, feeds=week.feeds)
    assert legacy["status"] == "verified" and legacy["outcome"] == 1
    assert week.inspect()["row"]["outcome"] is None
    week.publish("2.0.3", slot.end)
    week.now = slot.verify_after
    before = science.report(week.db)
    assert before["plan"]["question_ids"] == [qid]
    assert week.run(cohort.VERIFY)["status"] == "verified"
    case = week.inspect()
    assert case["issue"] == signed
    assert case["row"]["outcome"] == 0 and case["verification"]["first_release"] is None
    assert case["verification"]["known_at"] == iso(slot.end)
    assert science.report(week.db) == before
    assert settlement.settle(week.db, qid, feeds=week.feeds)["outcome"] == 1
    counts = week.db.integrity()
    assert counts["questions"] == counts["resolutions"] == 1
    assert counts["scores"] == counts["forecasts"] == counts["expenses"] == 0


@pytest.mark.parametrize("at_start", [True, False], ids=["first-microsecond", "last-microsecond"])
def test_first_qualifying_upload_in_half_open_week_wins_despite_earlier_releases(week, at_start):
    slot = week.slot
    week.run()
    week.publish("2.0.0", slot.start - US)
    week.publish("2.0.1", slot.start - SECOND, yanked=True)
    hit = slot.start if at_start else slot.end - US
    week.publish("2.0.1", hit, wheel=True)
    week.publish("2.0.2", slot.end)
    week.now = slot.verify_after - US
    assert week.run(cohort.VERIFY)["skipped"] and len(week.requests) == 1
    week.now += US
    assert week.run(cohort.VERIFY)["status"] == "verified"
    case = week.inspect()
    assert case["row"]["outcome"] == 1
    assert case["verification"]["first_release"]["version"] == "2.0.1"
    assert case["verification"]["known_at"] == iso(hit)
    assert case["row"]["verified_at"] == iso(slot.verify_after)
    scores = study.report(week.db)["report"]
    assert scores["service"]["zero_shot"]["brier"] == pytest.approx(0.64)
    assert all(pair["n"] == 1 for pair in scores["comparisons"].values())
    assert not scores["can_claim"] and not scores["can_promote"] and not scores["official"]


def assert_held(week):
    row = week.inspect()["row"]
    scores = study.report(week.db)["report"]
    service_counts = {arm: result["n"] for arm, result in scores["service"].items()}
    assert (row["review"], row["outcome"], row["verified_at"]) == (True, None, None), service_counts
    assert scores["counts"]["review"] == 1
    assert all(arm["n"] == 0 for arm in scores["service"].values())
    assert all(pair["n"] == 0 for pair in scores["comparisons"].values())


@pytest.mark.parametrize("replacement", [False, True], ids=["missing-version", "first-file-moved"])
def test_next_round_observed_an_upload_that_disappears_by_verification(week, replacement):
    slot = week.slot
    following = next(s for s in week.slots if s.project == slot.project and s.opens > slot.opens)
    week.run()
    first = week.inspect()["issue"]
    hit = slot.start + HOUR
    week.publish("2.0.0", hit)
    week.now = following.opens + HOUR
    assert slot.start < week.now < slot.end
    week.run(slot=following)
    receipt = week.inspect(following)["evidence"]["source"]
    retained = EvidenceStore(week.db).read(receipt["evidence_id"], as_of=week.now, strict=True)
    assert json.loads(retained["content"])[-1]["at"] == iso(hit)

    # The later index silently omits the original file, with no withdrawal record.
    week.extra.clear()
    if replacement:
        week.publish("2.0.0", slot.end, wheel=True)
    week.now = slot.verify_after
    week.run(cohort.VERIFY)
    assert week.inspect()["issue"] == first
    assert_held(week)


def test_later_same_week_conflict_suspends_scoring_without_replacing_the_issue(week):
    slot = week.slot
    week.run()
    week.now = slot.verify_after
    week.run(cohort.VERIFY)
    original = week.inspect()
    assert original["row"]["outcome"] == 0
    assert study.report(week.db)["report"]["service"]["candidate"]["n"] == 1
    assert week.run(cohort.ASSESS)["scored"] and week.overview()["verified"] == 1

    # A different consumer later obtains a complete index with a delayed in-week entry.
    week.now += HOUR
    week.publish("2.0.0", slot.end - HOUR)
    later = week.fetch()
    assert later.last["at"] == iso(slot.end - HOUR)
    assert later.ids[0] != original["verification"]["source"]["evidence_id"]
    week.run(cohort.VERIFY)
    assert week.inspect()["issue"] == original["issue"]
    assert_held(week)
    assert week.overview()["verified"] == 0


def test_conflict_already_archived_before_verdict_commit_cannot_be_ignored(week):
    week.run()
    week.now = week.slot.verify_after

    class InterleavedIndex(sources.Feeds):
        def fetch(self, name, *, end=None):
            first = super().fetch(name, end=end)
            week.now += SECOND
            week.publish("2.0.0", week.slot.end - HOUR)
            second = week.fetch()
            assert first.ids != second.ids and first.fetched_at < second.fetched_at
            return first

    feeds = InterleavedIndex(week.db, settings=object(), transport=httpx.MockTransport(week.index))
    study.execute(week.db, cohort.VERIFY, week.slot.id, lease=lambda t: None, feeds=feeds)
    assert_held(week)


def test_unrelated_catalog_changes_do_not_reopen_a_verified_week(week):
    slot = week.slot
    week.run()
    week.now = slot.verify_after
    week.run(cohort.VERIFY)
    week.run(cohort.ASSESS)
    original = week.inspect()
    assert original["row"]["outcome"] == 0
    week.now += HOUR
    week.publish("2.0.0", slot.end + SECOND)
    assert week.fetch().ids[0] != original["verification"]["source"]["evidence_id"]
    week.publish("2.0.1", slot.start)
    week.feeds.fetch("tech:" + week.slots[1].project)
    assert week.inspect()["row"] == original["row"]
    assert week.overview()["pairs"] == {"baseline": 1, "zero_shot": 1}


@pytest.mark.parametrize("conflict", [True, False], ids=["vanished", "unrelated-new-version"])
def test_lost_lease_preserves_first_complete_check_and_holds_disagreements(week, conflict):
    week.now = week.slot.verify_after
    week.publish("2.0.0", week.slot.start)
    jid = week.schedule(cohort.VERIFY)
    task = jobs.claim(week.db, jid=jid)
    check = jobs.guard(week.db, task)

    def expire_after_fetch(tx):
        if week.requests:
            week.now = instant(task["lease_until"])
        check(tx)

    with pytest.raises(jobs.LostLease):
        week.run(cohort.VERIFY, lease=expire_after_fetch)
    assert week.db.integrity()["checks"] == 1
    with week.db.tx() as tx:
        original = tx.one("SELECT evidence_id, checked_at FROM checks")
    assert week.inspect()["verification"] is None
    week.connect(week.db.config)
    retry = jobs.claim(week.db, jid=jid)
    assert retry["attempts"] == 2
    if conflict:
        week.extra.clear()
    else:
        week.publish("2.0.1", week.now - SECOND)  # after the observation week
    result = week.run(cohort.VERIFY, lease=jobs.guard(week.db, retry))
    assert jobs.finish(week.db, retry, result=result) == "done"
    if not conflict:
        verified = week.inspect()["verification"]
        assert verified["outcome"] == 1 and verified["at"] == iso(week.now)
        assert verified["source"]["checked_at"] == original["checked_at"]
        assert verified["source"]["evidence_id"] == original["evidence_id"]
        return
    assert_held(week)
    week.now += HOUR
    assert week.run(cohort.VERIFY)["reused"]
    assert week.db.integrity()["alerts"] == 1 and len(week.requests) == 2


def test_downtime_does_not_backfill_a_missed_issue_or_lose_its_service_denominator(week):
    slot = week.slot
    jid = week.schedule(cohort.ISSUE)
    abandoned = jobs.claim(week.db, jid=jid)
    week.now = slot.cutoff
    week.connect(week.db.config)
    resumed = jobs.claim(week.db, jid=jid)
    assert resumed["lease"] != abandoned["lease"]
    result = week.run(lease=jobs.guard(week.db, resumed))
    assert jobs.finish(week.db, resumed, result=result) == "skipped"
    assert not week.requests and not week.prompts

    week.now = slot.verify_after - US
    assert week.schedule(cohort.VERIFY) is None
    week.now = slot.expires - US
    verification = jobs.claim(week.db, jid=week.schedule(cohort.VERIFY))
    result = week.run(cohort.VERIFY, lease=jobs.guard(week.db, verification))
    assert jobs.finish(week.db, verification, result=result) == "done"
    row = week.inspect()["row"]
    assert row["issued_at"] is None and row["verified_at"] == iso(slot.expires - US)
    assert row["outcome"] == 0
    scores = study.report(week.db)["report"]
    for arm in ("candidate", "baseline", "zero_shot"):
        assert scores["service"][arm]["n"] == scores["coverage"][arm]["substituted"] == 1
        assert scores["service"][arm]["brier"] == 0.25
        assert scores["answered"][arm]["n"] == 0
    assert all(pair["n"] == 0 for pair in scores["comparisons"].values())


def test_source_finishing_at_expiry_cannot_be_backdated_or_recovered_as_a_negative(week):
    slot = week.slot
    week.now = slot.expires - SECOND

    def slow_index(request):
        week.now += SECOND
        return week.index(request)

    week.feeds.transport = httpx.MockTransport(slow_index)
    assert week.run(cohort.VERIFY)["skipped"]
    assert week.now == slot.expires
    week.now += US
    week.connect(week.db.config)
    assert week.run(cohort.VERIFY)["skipped"]
    assert week.schedule(cohort.VERIFY) is None
    assert week.inspect()["verification"] is None and len(week.requests) == 1
    scores = study.report(week.db)["report"]
    assert scores["counts"]["overdue"] == 2
    assert all(arm["n"] == 0 for arm in scores["service"].values())


def test_overview_and_full_report_agree_at_the_first_forbidden_verification_instant(week):
    week.now = week.slot.expires
    assert week.run(cohort.VERIFY)["skipped"]
    assert week.schedule(cohort.VERIFY) is None
    overview = week.overview()
    counts = study.report(week.db)["report"]["counts"]
    assert overview["verified"] == counts["verified"] == 0
    assert overview["overdue"] == counts["overdue"]


@pytest.mark.parametrize("margin", [US, timedelta(0)], ids=["just-in-time", "at-cutoff"])
def test_signing_uses_reply_time_even_if_the_input_is_only_one_second_old(week, margin):
    week.now = week.slot.cutoff - SECOND

    def reply(request):
        week.now = week.slot.cutoff - margin
        return week.respond(request)

    week.client.transport = httpx.MockTransport(reply)
    week.run()
    at_reply = week.inspect()
    assert at_reply["evidence"]["at"] == iso(week.slot.cutoff - SECOND)
    if margin:
        assert at_reply["row"]["issued_at"] == iso(week.slot.cutoff - US)
        assert at_reply["row"]["zero_shot"] == 0.2
    else:
        assert at_reply["issue"] is None
        assert all(at_reply["row"][arm] is None for arm in ("candidate", "baseline", "zero_shot"))
    week.now += SECOND
    week.connect(week.db.config)
    week.run()
    assert week.inspect()["issue"] == at_reply["issue"]
    assert week.db.integrity()["local_calls"] == len(week.requests) == 1


def test_local_timeout_does_not_erase_the_pair_or_permit_a_second_draw(week):
    def timeout(request):
        raise httpx.ReadTimeout("no reply", request=request)

    week.client.transport = httpx.MockTransport(timeout)
    week.run()
    week.now += SECOND
    week.connect(week.db.config)
    assert week.run()["reused"]
    assert week.db.integrity()["local_calls"] == 1
    row = week.inspect()["row"]
    assert row["issued_at"] and not row["refused"] and row["zero_shot"] is None
    week.now = week.slot.verify_after
    week.run(cohort.VERIFY)
    week.run(cohort.ASSESS)
    view = week.overview()
    assert view["pairs"] == {"baseline": 1, "zero_shot": 0}
    assert view["service_brier"]["zero_shot"] == 0.25
    assert view["service_brier"]["candidate"] == pytest.approx((1391 / 5070) ** 2)


@pytest.mark.parametrize("duplicate", [False, True], ids=["resume", "second-answer"])
def test_retry_binds_the_original_batch_and_never_selects_between_two_answers(week, duplicate):
    jid = week.schedule(cohort.ISSUE)
    task = jobs.claim(week.db, jid=jid)
    check = jobs.guard(week.db, task)

    def expire_after_answer(tx):
        if week.prompts:
            week.now = instant(task["lease_until"])
        check(tx)

    with pytest.raises(jobs.LostLease):
        week.run(lease=expire_after_answer)
    interrupted = week.inspect()
    assert interrupted["issue"] is None and interrupted["evidence"] is not None
    assert week.db.integrity()["local_calls"] == 1
    week.connect(week.db.config)
    week.probability = 0.95
    week.publish("2.0.0", week.now - SECOND)
    retry = jobs.claim(week.db, jid=jid)
    lease = jobs.guard(week.db, retry)
    if duplicate:
        # A second, individually well-formed receipt cannot replace the first.
        week.client.ask(
            week.slot.id,
            cohort.ZERO_SYSTEM,
            json.loads(week.prompts[0]["messages"][1]["content"]),
            schema=cohort.ZERO_SCHEMA,
            max_tokens=180,
            model=local.MODEL,
        )
        assert week.db.integrity()["local_calls"] == 2
        with pytest.raises(InvalidLedger):
            week.run(lease=lease)
        assert week.inspect()["issue"] is None
    else:
        result = week.run(lease=lease)
        assert jobs.finish(week.db, retry, result=result) == "done"
        signed = week.inspect()
        assert signed["issue"]["cutoff"] == interrupted["evidence"]["at"]
        assert signed["row"]["issued_at"] == iso(week.now) > signed["issue"]["cutoff"]
        assert signed["row"]["zero_shot"] == 0.2 and len(week.prompts) == 1
        assert signed["row"]["baseline"] == pytest.approx(26.5 / 65)
        assert signed["row"]["candidate"] == pytest.approx(1391 / 5070)
    assert week.inspect()["evidence"] == interrupted["evidence"] and len(week.requests) == 1


def test_valid_local_receipt_for_the_other_project_cannot_fill_a_crashed_call(week):
    def power_loss(request):
        raise SystemExit("interrupted before local reply")

    week.client.transport = httpx.MockTransport(power_loss)
    with pytest.raises(SystemExit):
        week.run()
    frozen = week.inspect()["evidence"]
    assert frozen and week.db.integrity()["local_calls"] == 0
    week.now += SECOND
    week.connect(week.db.config)
    other = week.inspect(week.slots[1])["rule"]
    week.client.ask(
        week.slot.id,
        cohort.ZERO_SYSTEM,
        {"contract": other, "as_of": frozen["at"]},
        schema=cohort.ZERO_SCHEMA,
        max_tokens=180,
        model=local.MODEL,
    )
    with pytest.raises(InvalidLedger):
        week.run()
    assert week.inspect()["issue"] is None
    assert week.db.integrity()["local_calls"] == 1


@pytest.mark.parametrize("compensate", [False, True], ids=["scheduled-only", "with-compensation"])
def test_compensated_job_cannot_finalize_while_the_live_zero_shot_is_in_flight(week, compensate):
    # Exhaust one hourly task, let the scheduler replace it, then compensate
    # the old failed task. Both job ids are obtained via the actual queue.
    old = week.schedule(cohort.ISSUE)
    for expected in ("retry", "retry", "failed"):
        attempt = jobs.claim(week.db, jid=old)
        assert jobs.finish(week.db, attempt, error="source unavailable") == expected
        week.now += HOUR
    new = week.schedule(cohort.ISSUE)
    assert new != old
    if compensate:
        jobs.compensate(week.db, old)
    live = jobs.claim(week.db, jid=new)
    assert live

    def interleaved_reply(request):
        # Deterministic worker interleaving at the transport boundary. No sleep
        # or clock rollback, and the first lease is valid throughout.
        competing = jobs.claim(week.db, jid=old)
        if competing:
            result = week.run(lease=jobs.guard(week.db, competing))
            jobs.finish(week.db, competing, result=result)
        week.now += SECOND
        return week.respond(request)

    week.client.transport = httpx.MockTransport(interleaved_reply)
    result = week.run(lease=jobs.guard(week.db, live))
    assert jobs.finish(week.db, live, result=result) == "done"
    assert len(week.requests) == len(week.prompts) == week.db.integrity()["local_calls"] == 1
    row = week.inspect()["row"]
    week.now = week.slot.verify_after
    week.run(cohort.VERIFY)
    assert week.run(cohort.ASSESS)["scored"]
    summary = week.overview()
    assert row["zero_shot"] == 0.2, (summary["pairs"], summary["service_brier"])
    assert summary["pairs"]["zero_shot"] == 1
    assert summary["service_brier"]["zero_shot"] == pytest.approx(0.04)
