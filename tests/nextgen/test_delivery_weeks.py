"""No production config, network access, payment or retroactive clocks in this fixture."""

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from predictor.nextgen import (
    backup,
    cli,
    jobs,
    local,
    models,
    operations,
    sources,
)
from predictor.nextgen import (
    delivery_cohort as protocol,
)
from predictor.nextgen import (
    delivery_weeks as study,
)
from predictor.nextgen.common import Config, dumps, iso, key
from predictor.nextgen.db import InvalidLedger, Ledger

BASE = datetime(2026, 11, 22, 23, 57, tzinfo=UTC)
SECOND = timedelta(seconds=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


class Case:
    def __init__(self, path):
        self.now = BASE
        self.db = Ledger(
            Config.model_construct(
                home=path,
                database_url=None,
                provider="none",
                model_enabled=False,
                search_enabled=False,
                daily_cny=0,
                monthly_cny=0,
            ),
            clock=lambda: self.now,
        )
        assert not self.db.pg and self.db.init()
        self.project = None
        self.server = None
        self.history = [BASE - DAY * n for n in range(510, 0, -11)]
        self.extra = []
        self.calls = []
        self.llm = []
        self.feeds = sources.Feeds(
            self.db, transport=httpx.MockTransport(self.source), settings=object()
        )
        self.client = None
        self.plan = protocol.register(self.db)["plan"]
        self.slots = protocol.slots(self.plan["registered_at"])
        self.slot = self.slots[0]
        self.now = self.slot.opens + HOUR

    def source(self, req):
        project = req.url.path.split("/")[-2]
        assert req.url.host == "pypi.org"
        assert req.method == "GET" and not req.content
        assert "authorization" not in req.headers
        self.calls.append(project)
        entries = {}
        for i, at in enumerate([*self.history, *self.extra]):
            version = f"1.0.{i}"
            name = f"{project}-{version}.tar.gz"
            entries[version] = [
                dict(
                    packagetype="sdist",
                    filename=name,
                    url="https://files.pythonhosted.org/packages/" + name,
                    digests={"sha256": f"{i:064x}"},
                    size=100,
                    yanked=False,
                    upload_time_iso_8601=iso(at),
                )
            ]
        return httpx.Response(
            200,
            headers={"date": format_datetime(self.server or self.now)},
            json={"info": {"name": self.project or project}, "releases": entries},
        )

    def model(self, *, probability=0.47, extra=None):
        self.db.config.model_enabled = True
        self.db.config.provider = "local"
        local.key_path(self.db.config).parent.mkdir()
        local.key_path(self.db.config).write_text("offline-fixture-key-" * 2, encoding="ascii")

        def response(req):
            assert req.url.host == "127.0.0.1"
            self.llm.append(json.loads(req.content))
            answer = dict(probability=probability, reason="独立测试响应")
            if extra:
                answer.update(extra)
            return httpx.Response(
                200,
                json=dict(
                    model=local.MODEL,
                    id="fixture",
                    usage=dict(prompt_tokens=12, completion_tokens=8, total_tokens=20),
                    choices=[
                        dict(
                            finish_reason="stop",
                            message=dict(role="assistant", content=dumps(answer)),
                        )
                    ],
                ),
            )

        self.client = models.ResearchClient(self.db, transport=httpx.MockTransport(response))

    def execute(self, kind=protocol.ISSUE, slot=None, lease=lambda t: None):
        return study.execute(
            self.db, kind, (slot or self.slot).id, lease=lease, feeds=self.feeds, client=self.client
        )

    def inspect(self):
        return study.report(self.db, slot_id=self.slot.id)

    def count(self, kind):
        with self.db.tx() as t:
            return t.scalar("SELECT COUNT(*) FROM artifacts WHERE kind=?", [kind])


@pytest.fixture
def case(tmp_path, monkeypatch):
    def block(*a, **kw):
        pytest.fail("unexpected external access or settings")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", block)
    monkeypatch.setattr(models.ResearchClient, "_post", block)
    monkeypatch.setattr(Config, "__init__", block)
    return Case(tmp_path / "fixture")


def test_exact_forward_schedule_is_frozen_before_new_data(case):
    db = case.db
    assert protocol.register(db) == dict(registered=False, plan=case.plan)
    rows = study.report(db)
    assert len(rows["rows"]) == case.plan["targets"] == 672
    assert case.count("delivery_protocol") == 1
    assert len(set(s.id for s in case.slots)) == 672
    assert case.slot.opens == BASE.replace(hour=0, minute=0) + DAY
    assert case.slot.cutoff == case.slot.start - 7 * DAY
    for n, slot in enumerate(case.slots):
        assert slot.project == sorted(case.plan["projects"])[n % 28]
        assert slot.opens == case.slot.opens + DAY * (n // 2)
        assert slot.opens + DAY == slot.cutoff and slot.end == slot.start + 7 * DAY
        if n >= 28:
            assert case.slots[n - 28].end + 7 * DAY == slot.start
    assert not rows["can_claim"] and not rows["official"]
    assert rows["report"]["counts"]["awaiting_issue"] == 2
    assert rows["report"]["counts"]["future"] == 670
    assert not case.calls and db.integrity()["questions"] == 0


@pytest.mark.parametrize(
    ("kind", "bound"),
    [(study.INPUT, "cutoff"), (protocol.ISSUE, "cutoff"), (protocol.VERIFY, "expires")],
)
def test_interrupted_records_at_the_exclusive_boundary_fail_on_read(case, kind, bound):
    """A partial or restored record must be rejected even before assessment."""
    when = iso(getattr(case.slot, bound))
    with case.db.tx(write=True) as t:
        protocol.put(t, case.slot, kind, when, dict(at=when))
    with case.db.tx() as t:
        with pytest.raises(InvalidLedger):
            protocol.record(t, case.slot, kind)
        with pytest.raises(InvalidLedger):
            study.overview(t, when)


def test_overview_reads_many_verified_weeks_as_one_batch(case):
    # Deliberate service omissions. Neither a missing answer nor an earlier
    # verification permits skipping the check for a later conflicting receipt.
    for slot in case.slots[:6]:
        case.now = slot.verify_after
        assert case.execute(protocol.VERIFY, slot)["status"] == "verified"
        assert case.execute(protocol.ASSESS, slot)["scored"]
    case.now += HOUR
    case.extra = [slot.start]
    case.feeds.fetch("tech:" + slot.project)
    with case.db.tx() as t:
        calls = []
        t.connection.set_trace_callback(calls.append)
        result = study.overview(t, case.db.now())
    assert result["review"] == 1 and result["verified"] == 5
    assert result["service_brier"]["candidate"] == 0.25
    assert result["pairs"] == {"baseline": 0, "zero_shot": 0}
    assert len([s for s in calls if "FROM checks" in s]) <= 2
    assert len([s for s in calls if "FROM artifacts" in s]) <= 3


def test_issue_then_early_publication_then_later_week_restart(case):
    case.model()
    initial = case.execute()
    assert not initial["refused"] and initial["zero_shot"] == "answered"
    first = case.inspect()
    assert first["row"]["zero_shot"] == 0.47
    assert first["issue"]["cutoff"] == first["evidence"]["at"]
    assert len(case.llm) == len(case.calls) == 1
    question = json.loads(case.llm[0]["messages"][1]["content"])
    assert set(question) == {"contract", "as_of"}
    assert question["contract"] == first["rule"]
    assert first["rule"]["window_start"].startswith(case.slot.start.date().isoformat())
    assert case.execute()["reused"] and len(case.llm) == len(case.calls) == 1
    # The in-week file must already appear in the first catalog a day later.
    # The old late-insertion chronology is tested separately below as a conflict.
    case.extra = [case.slot.opens + 2 * DAY, case.slot.start]
    case.now = case.slot.start + DAY
    seen = case.feeds.fetch("tech:" + case.slot.project)
    assert seen.rows[-1]["at"] == iso(case.slot.start)
    assert case.execute(protocol.VERIFY)["skipped"] and case.count(protocol.VERIFY) == 0
    assert case.inspect()["row"]["outcome"] is None
    case.now = case.slot.verify_after
    assert case.execute(protocol.VERIFY)["status"] == "verified"
    assert case.execute(protocol.VERIFY)["reused"]
    result = case.inspect()
    assert result["issue"] == first["issue"]
    assert result["row"]["outcome"] == 1
    assert result["verification"]["known_at"] == iso(case.slot.start)
    counts = case.db.integrity()
    assert all(
        not counts[k]
        for k in (
            "questions",
            "expenses",
            "forecasts",
            "scores",
            "resolutions",
            "decisions",
            "lessons",
        )
    )
    assert counts["local_calls"] == 1
    before = study.report(case.db)
    assert before["report"]["comparisons"]["zero_shot"]["n"] == 1
    receipt = backup.backup(case.db)
    new = Ledger(
        Config.model_construct(
            home=case.db.home.parent / "restored", database_url=None, provider="none"
        ),
        clock=case.db.clock,
    )
    backup.restore(receipt["archive"], new, expected_sha256=receipt["sha256"])
    assert models.budget(new)["recovery_blocked"]
    assert study.report(new) == before


def test_issue_then_retroactive_upload_after_a_complete_index_requires_review(case):
    case.model()
    issued = case.execute()
    assert not issued["refused"] and issued["zero_shot"] == "answered"
    first = case.inspect()
    assert case.execute()["reused"] and len(case.llm) == len(case.calls) == 1
    case.extra = [case.slot.opens + 2 * DAY]
    case.now = case.slot.start + DAY
    seen = case.feeds.fetch("tech:" + case.slot.project)
    assert case.execute(protocol.VERIFY)["skipped"] and case.count(protocol.VERIFY) == 0
    assert case.inspect()["row"]["outcome"] is None
    case.extra.append(case.slot.start)
    case.now = case.slot.verify_after
    assert case.execute(protocol.VERIFY)["status"] == "review"
    assert case.execute(protocol.VERIFY)["reused"]
    result = case.inspect()
    assert result["issue"] == first["issue"]
    assert result["verification"]["conflict"]["evidence_id"] == seen.ids[0]
    assert result["row"]["review"] and result["row"]["outcome"] is None
    assert case.execute(protocol.ASSESS)["scored"] is False
    assert not study.report(case.db)["report"]["comparisons"]["zero_shot"]["n"]
    assert case.db.integrity()["alerts"] == 1


@pytest.mark.parametrize("offset,answer", [(7, 0), (8, 1), (14, 1), (15, 0)])
def test_no_issued_forecast_still_has_service_denominator_and_verification(case, offset, answer):
    case.now = case.slot.verify_after
    case.extra = [case.slot.opens + offset * DAY]
    assert case.execute()["skipped"]
    assert case.execute(protocol.VERIFY)["status"] == "verified"
    assert case.inspect()["row"]["outcome"] == answer
    report = study.report(case.db)["report"]
    assert report["service"]["candidate"]["brier"] == 0.25
    assert report["answered"]["candidate"]["n"] == 0
    assert not report["comparisons"]["baseline"]["n"]
    assert report["coverage"]["candidate"]["missing"] == 1
    assert not case.llm


def test_insufficient_history_is_a_refusal_and_keeps_a_real_zero_shot(case):
    case.history = case.history[-2:]
    case.model()
    result = case.execute()
    assert result["refused"] and result["zero_shot"] == "answered"
    row = case.inspect()["row"]
    assert row["candidate"] is row["baseline"] is None
    assert row["issued_at"] and row["zero_shot"] == 0.47
    case.now = case.slot.verify_after
    case.execute(protocol.VERIFY)
    report = study.report(case.db)["report"]
    assert report["coverage"]["candidate"]["refused"] == 1
    assert report["coverage"]["zero_shot"]["answered"] == 1
    assert not report["comparisons"]["zero_shot"]["n"]


def test_index_conflict_requires_review_and_never_publishes_a_false_label(case):
    case.execute()
    case.now = case.slot.verify_after
    case.extra = [case.slot.start]
    case.feeds.fetch("tech:" + case.slot.project)
    case.extra = []
    case.now += HOUR
    assert case.execute(protocol.VERIFY)["status"] == "review"
    assert case.inspect()["row"]["review"]
    assert case.inspect()["row"]["outcome"] is None
    assert case.db.integrity()["alerts"] == 1
    assert not study.report(case.db)["report"]["service"]["candidate"]["n"]


@pytest.mark.parametrize("delta", [timedelta(0), -DAY, DAY])
def test_closed_or_not_open_slot_never_fetches_an_input(case, delta):
    case.now = case.slot.cutoff + delta
    if delta == -DAY:
        case.now -= SECOND
    assert case.execute()["skipped"]
    case.now = case.slot.expires
    assert case.execute(protocol.VERIFY)["skipped"]
    assert not case.calls


@pytest.mark.parametrize("extra", [{"reason": ""}, {"extra": "unrequested"}, {"probability": 2}])
def test_no_resampling_a_bad_model_outcome(case, extra):
    case.model(extra=extra)
    out = case.execute()
    assert out["zero_shot"] == "invalid"
    assert case.execute()["reused"] and len(case.llm) == 1
    assert case.inspect()["row"]["zero_shot"] is None


def test_interruption_after_call_reopens_only_the_bound_inputs(case):
    case.model()

    def stop(t):
        if case.llm:
            raise jobs.LostLease("interrupted")

    with pytest.raises(jobs.LostLease):
        case.execute(lease=stop)
    assert case.count(study.INPUT) == 1 and case.count(protocol.ISSUE) == 0
    case.now += SECOND
    assert case.execute()["zero_shot"] == "answered"
    assert len(case.llm) == len(case.calls) == 1


def test_slow_reply_is_not_backdated_even_after_restart(case, monkeypatch):
    case.model()
    call = case.client.ask

    def slow(*args, **kwargs):
        case.now += timedelta(minutes=21)
        return call(*args, **kwargs)

    monkeypatch.setattr(case.client, "ask", slow)
    assert case.execute()["skipped"] and case.execute()["skipped"]
    assert len(case.llm) == 1 and not case.count(protocol.ISSUE)
    assert case.inspect()["row"]["issued_at"] is None


@pytest.mark.parametrize("bad", ["identity", "stale", "future"])
def test_misrouted_and_bad_clocks_stop_before_sealing(case, bad):
    if bad == "identity":
        case.project = "other"
    else:
        case.server = case.now + (timedelta(minutes=17) if bad == "future" else -timedelta(hours=1))
    with pytest.raises((sources.DataError, InvalidLedger)):
        case.execute()
    assert case.count(study.INPUT) == case.count(protocol.ISSUE) == 0


def test_scheduling_is_durable_and_does_not_displace_an_urgent_task(case, monkeypatch):
    db = case.db
    monkeypatch.setattr(study, "Feeds", lambda *_a, **_k: case.feeds)
    for _ in range(2):
        with db.tx(write=True) as t:
            protocol.schedule(t, db.now(), new=True)
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM jobs WHERE kind=?", [protocol.ISSUE]) == 2
    for _ in range(2):
        claimed = jobs.claim(db, kinds=(protocol.ISSUE,))
        assert jobs.worker(db, claimed["id"], claimed["lease"]) == 0
    assert case.count(protocol.ISSUE) == 2
    assert not jobs.claim(db, kinds=(protocol.ISSUE,))
    case.now = case.slot.verify_after
    operations.schedule(db, new=False)
    task = jobs.claim(db, kinds=(protocol.VERIFY,))
    assert task and jobs.worker(db, task["id"], task["lease"]) == 0
    with db.tx() as t:
        assert t.scalar("SELECT count(*) FROM jobs WHERE kind=?", [protocol.ISSUE]) == 2
    assert case.count(protocol.VERIFY) == 1
    slot = json.loads(task["payload"])["slot"]
    args = cli.parser().parse_args(["delivery", "--slot", slot])
    assert cli.execute(args, db)["row"]["outcome"] == 0
    assert not db.integrity()["scores"]


def test_unregistered_and_modified_protocol_fail_closed(case, monkeypatch):
    db = Ledger(Config.model_construct(home=case.db.home.parent / "blank", database_url=None))
    db.init()
    assert not study.report(db)["registered"]
    with db.tx(write=True) as t:
        protocol.schedule(t, db.now(), new=True)
    assert not db.integrity()["jobs"]
    with pytest.raises(ValueError):
        study.report(case.db, slot_id=key("week", "not-registered"))
    monkeypatch.setattr(protocol, "ZERO_SYSTEM", "new instructions")
    with pytest.raises(InvalidLedger):
        study.report(case.db)
    with pytest.raises(InvalidLedger):
        case.execute()


@pytest.mark.parametrize("missing", [False, True])
def test_assess_is_independent_idempotent_and_recovers_offline(case, missing):
    from predictor.nextgen import science
    from predictor.nextgen.interaction import Request, ask
    from predictor.nextgen.presentation import grounded_answer

    if not missing:
        case.model()
        case.execute()
    case.now = case.slot.verify_after
    case.execute(protocol.VERIFY)
    db = case.db
    before = study.report(db)
    with db.tx() as t:
        unscored = study.overview(t, db.now())
    assert unscored["awaiting_assessment"] == 1 and unscored["verified"] == 0
    calls = len(case.calls)
    db.config.offline = True
    for _ in range(2):
        operations.schedule(db, new=False)
    task = jobs.claim(db, kinds=(protocol.ASSESS,))
    assert task and jobs.worker(db, task["id"], task["lease"]) == 0
    assert not jobs.claim(db, kinds=(protocol.ASSESS,))
    assert case.execute(protocol.ASSESS)["reused"] and len(case.calls) == calls
    assert study.report(db) == before
    assert case.count(protocol.ASSESS) == 1
    dash = science.dashboard(db, "benchmark", "7d")
    assert dash["metrics"]["n"] == 0 and not dash["metrics"]["can_claim"]
    d = dash["delivery"]
    assert not d["can_claim"] and d["verified"] == 1 and d["awaiting_assessment"] == 0
    assert d["pairs"]["zero_shot"] == int(not missing)
    assert d["service_brier"]["candidate"] == before["report"]["service"]["candidate"]["brier"]
    result = ask(db, Request(action="experiments"))
    assert result["delivery"] == d
    assert "仅用于诊断" in grounded_answer(["experiments"], [dict(result=result)], "")
    assert not any(db.integrity()[k] for k in ("resolutions", "forecasts", "scores", "lessons"))


def test_disabled_model_never_reaches_paid_service_even_when_configured(case):
    case.db.config.model_enabled = True
    case.db.config.provider = "deepseek"
    assert case.execute()["zero_shot"] == "unavailable"
    assert not case.db.integrity()["expenses"] and not case.db.integrity()["model_calls"]


def test_timing_cutoff_and_verification_do_not_look_into_the_future(case):
    case.execute()
    case.now = case.slot.verify_after
    case.extra = [case.slot.end - SECOND]
    case.execute(protocol.VERIFY)
    case.execute(protocol.ASSESS)
    assert case.inspect()["row"]["outcome"] == 1
    case.now = case.slot.verify_after - SECOND
    assert case.inspect()["row"]["outcome"] is None
    with case.db.tx() as t:
        assert study.overview(t, case.db.now())["verified"] == 0
    case.now = case.slot.opens
    assert case.inspect()["row"]["issued_at"] is None
