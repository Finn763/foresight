"""Exercise UTC rollover with fresh SQLite ledgers, recorded wire shapes and no services."""

import json
import socket
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
import test_commitments as sec
import test_compute as hpl
from test_science_review import Index
from test_settlement_price import _Reports

from predictor.config import Settings
from predictor.nextgen import discovery, forecasting, jobs, models, operations, series
from predictor.nextgen.commitments import MARGIN
from predictor.nextgen.common import Config, dumps, instant, iso, key
from predictor.nextgen.compute import TOP500
from predictor.nextgen.db import Ledger
from predictor.nextgen.settlement_price import AG2706
from predictor.nextgen.sources import DataError, Feeds

DAY = timedelta(days=1)
TICK = timedelta(microseconds=1)
ORIGINAL_START = instant("2026-12-27T07:18:06Z")
EXTENSION_START = instant("2026-12-27T08:40:33Z")
MIDNIGHT = instant("2026-12-28T00:00:00Z")
NEW_YEAR = instant("2027-01-01T00:00:00Z")
GUIDANCE_CUTOFF = instant("2027-01-03T00:00:00Z")
PANEL = {"adapter": "tech:transformers"}


def _forbid(*args, **kwargs):
    pytest.fail("Unexpected settings, network, model or subprocess access")


class OfflineFeeds:
    """Keep the adapters, evidence store and rule construction on the real path."""

    def __init__(self, db):
        self.db = db

    def fetch(self, name):
        if name == MARGIN:
            return sec.client(self.db, sec.pages()).fetch(name)
        if name == TOP500:
            return hpl.client(self.db, hpl.pages()).fetch(name)
        if name.startswith("tech:") and name.count(":") == 1:
            index = Index(self.db, name.split(":")[1])
            index.server_at = self.db.clock()
            return index.fetch(name)
        pytest.fail(f"Unexpected source {name}")


@pytest.fixture
def agent(monkeypatch):
    state = SimpleNamespace(choice="1", targets=[], during_choice=None)

    class Selector:
        enabled = True

        def __init__(self, db):
            self.calls = []

        def ask(self, purpose, prompt, payload, **kwargs):
            assert purpose == "discover"
            state.targets.append(payload["open_targets"])
            self.calls.append({"purpose": purpose, "micro": 0})
            if state.during_choice:
                callback, state.during_choice = state.during_choice, None
                callback()
            return dict(choice=state.choice, value="跟踪交付", risk="延期", research="复核原始资料")

    monkeypatch.setattr(discovery, "ResearchClient", Selector)
    return state


@pytest.fixture
def isolated(tmp_path, monkeypatch, agent):
    monkeypatch.chdir(tmp_path)
    for cls in (Config, Settings, models.ResearchClient):
        monkeypatch.setattr(cls, "__init__", _forbid)
    monkeypatch.setattr(Config, "dsn", _forbid)
    monkeypatch.setattr(socket.socket, "connect", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid)
    monkeypatch.setattr(jobs, "run_one", _forbid)
    monkeypatch.setattr(discovery, "Feeds", OfflineFeeds)
    monkeypatch.setattr(forecasting, "Feeds", OfflineFeeds)
    monkeypatch.setattr(
        forecasting, "ResearchClient", lambda db: SimpleNamespace(enabled=False, calls=[])
    )


@pytest.fixture
def db(tmp_path, isolated):
    # This helper uses model_construct and overrides dsn() to always return None.
    db = sec.ledger(tmp_path, ORIGINAL_START)
    _at(db, MIDNIGHT - timedelta(minutes=3))
    db.config.daily_cny = db.config.monthly_cny = 0
    db.config.provider = "local"
    db.config.model_enabled = True
    db.config.max_new_per_day = 1
    return db


def _at(db, when):
    db.clock = lambda: when


def _rows(db, sql, *args):
    with db.tx() as t:
        return t.all(sql, args)


def _intake(source):
    return {"domain": source.split(":")[0], "new_source": source}


def _tasks(db, kind, payload):
    return _rows(
        db,
        "SELECT * FROM jobs WHERE kind=? AND payload=? ORDER BY created_at,id",
        kind,
        dumps(payload),
    )


def _claim(db, task):
    claimed = jobs.claim(db, jid=task["id"])
    assert claimed is not None, task["id"]
    return claimed


def _run(db, task):
    claimed = _claim(db, task)
    code = jobs.worker(db, claimed["id"], claimed["lease"])
    [row] = _rows(db, "SELECT status,result,error FROM jobs WHERE id=?", claimed["id"])
    assert code == 0, row
    return json.loads(row["result"])


def _run_ready(db, kind, payload):
    """A sibling may be suppressed at scheduling, claim or dispatch."""
    for item in _tasks(db, kind, payload):
        if item["status"] in ("queued", "retry") and (task := jobs.claim(db, jid=item["id"])):
            assert jobs.worker(db, task["id"], task["lease"]) == 0


def _defer_margin(db):
    operations.schedule(db)
    [compute] = _tasks(db, "discover", _intake(TOP500))
    [margin] = _tasks(db, "discover", _intake(MARGIN))
    assert _run(db, compute)["question_id"]
    assert _run(db, margin)["deferred"] == "capacity"
    operations.schedule(db)
    [deferred] = _tasks(db, "discover", _intake(MARGIN))
    assert deferred["status"] == "skipped"


@pytest.mark.parametrize("boundary", [MIDNIGHT, NEW_YEAR], ids=["day", "year"])
def test_capacity_resets_at_utc_midnight_and_a_model_skip_is_final(db, agent, boundary):
    _at(db, boundary - TICK)
    _defer_margin(db)
    assert len(agent.targets) == 1

    db = Ledger(db.config, clock=lambda: boundary)
    operations.schedule(db)
    operations.schedule(db)
    prior, resumed = _tasks(db, "discover", _intake(MARGIN))
    assert prior["status"] == "skipped" and resumed["created_at"] == iso(boundary)
    agent.choice = "skip"
    assert _run(db, resumed)["decision"] == "skip"
    _at(db, boundary + DAY)
    operations.schedule(db)
    assert len(_tasks(db, "discover", _intake(MARGIN))) == 2
    assert len(agent.targets) == 2
    assert _rows(db, "SELECT decision,created_at FROM discoveries ORDER BY created_at") == [
        {"decision": "select", "created_at": iso(boundary - TICK)},
        {"decision": "skip", "created_at": iso(boundary)},
    ]


def test_inflight_selection_rechecks_the_new_days_quota_before_enrollment(db, agent):
    _at(db, NEW_YEAR - timedelta(seconds=1))
    operations.schedule(db)
    [margin] = _tasks(db, "discover", _intake(MARGIN))
    [compute] = _tasks(db, "discover", _intake(TOP500))

    def other_worker_wins():
        _at(db, NEW_YEAR)
        assert _run(db, compute)["question_id"]

    agent.during_choice = other_worker_wins
    assert _run(db, margin)["deferred"] == "capacity"
    assert _rows(db, "SELECT adapter,created_at,cohort FROM questions") == [
        {"adapter": TOP500, "created_at": iso(NEW_YEAR), "cohort": "autonomous"}
    ]
    assert len(_rows(db, "SELECT id FROM jobs WHERE kind='research'")) == 1
    _at(db, NEW_YEAR + DAY)
    operations.schedule(db)
    _, resumed = _tasks(db, "discover", _intake(MARGIN))
    assert _run(db, resumed)["question_id"]
    assert _rows(db, "SELECT adapter FROM questions ORDER BY created_at") == [
        {"adapter": TOP500},
        {"adapter": MARGIN},
    ]


def test_bounded_drain_resumes_the_remaining_intake_with_the_new_utc_allowance(db, monkeypatch):
    # Isolate the tail of a batch. Both tasks were enqueued yesterday, only one ran.
    _at(db, NEW_YEAR - TICK)
    with db.tx(write=True) as tx:
        pending = {
            jobs.enqueue(
                tx,
                kind="discover",
                payload=_intake(name),
                token=key("new_source", name),
                now=db.now(),
            )
            for name in (MARGIN, TOP500)
        }

    def in_process(db, task):
        assert jobs.worker(db, task["id"], task["lease"]) == 0
        return task["id"]

    monkeypatch.setattr(jobs, "run_one", in_process)
    [first] = jobs.drain(db, kinds=("discover",), limit=1)
    db = Ledger(db.config, clock=lambda: NEW_YEAR)
    operations.schedule(db)
    [second] = jobs.drain(db, kinds=("discover",), limit=1)
    assert {first, second} == pending
    questions = _rows(db, "SELECT adapter,created_at FROM questions ORDER BY created_at")
    assert {q["adapter"] for q in questions} == {MARGIN, TOP500}
    assert [q["created_at"] for q in questions] == [iso(NEW_YEAR - TICK), iso(NEW_YEAR)]
    assert len(_rows(db, "SELECT id FROM jobs WHERE kind='research'")) == 2


@pytest.mark.parametrize("waiting", ["queued", "retry"])
def test_late_capacity_retry_does_not_ask_twice_for_a_declined_source(db, agent, waiting):
    _at(db, NEW_YEAR - 2 * DAY)
    _defer_margin(db)
    _at(db, NEW_YEAR - timedelta(seconds=1))
    operations.schedule(db)
    _, pending = _tasks(db, "discover", _intake(MARGIN))
    if waiting == "retry":
        assert jobs.finish(db, _claim(db, pending), error="temporary outage") == "retry"
    db = Ledger(db.config, clock=lambda: NEW_YEAR)
    operations.schedule(db)
    agent.choice = "skip"  # A live question would hide an erroneous second selection.
    _run_ready(db, "discover", _intake(MARGIN))
    _at(db, NEW_YEAR + timedelta(minutes=1))
    _run_ready(db, "discover", _intake(MARGIN))
    decisions = _rows(db, "SELECT decision FROM discoveries WHERE topic='corporate'")
    assert (decisions, len(agent.targets)) == ([{"decision": "skip"}], 2)


def test_inflight_retry_cannot_race_the_next_days_intake(db, agent):
    _at(db, NEW_YEAR - 2 * DAY)
    _defer_margin(db)
    _at(db, NEW_YEAR - timedelta(seconds=2))
    operations.schedule(db)
    _, pending = _tasks(db, "discover", _intake(MARGIN))

    def next_wake():
        _at(db, NEW_YEAR)
        operations.schedule(db)
        _run_ready(db, "discover", _intake(MARGIN))

    agent.choice = "skip"
    agent.during_choice = next_wake
    _run(db, pending)
    assert _rows(db, "SELECT decision FROM discoveries WHERE topic='corporate'") == [
        {"decision": "skip"}
    ]
    assert len(agent.targets) == 2


def test_lease_expiring_during_selection_fences_the_late_response_before_commit(db, agent):
    operations.schedule(db)
    [source] = _tasks(db, "discover", _intake(MARGIN))
    first = _claim(db, source)
    expiry = instant(first["lease_until"])
    assert db.clock() < MIDNIGHT < expiry
    agent.during_choice = lambda: _at(db, expiry)
    assert jobs.worker(db, first["id"], first["lease"]) == 3
    assert not _rows(db, "SELECT id FROM questions")
    assert not _rows(db, "SELECT id FROM discoveries")
    assert not _rows(db, "SELECT id FROM jobs WHERE kind='research'")
    result = _run(db, source)
    assert _rows(db, "SELECT id,created_at FROM questions") == [
        {"id": result["question_id"], "created_at": iso(expiry)}
    ]
    assert len(_rows(db, "SELECT id FROM discoveries")) == 1


@pytest.mark.parametrize(
    "kind,payload", [("panel", PANEL), ("discover", _intake(MARGIN))], ids=["panel", "intake"]
)
def test_recovered_first_attempt_reports_its_own_success_not_a_new_skip(db, kind, payload):
    operations.schedule(db)
    [job] = _tasks(db, kind, payload)
    first = _claim(db, job)
    committed = operations.dispatch(db, first)
    db = Ledger(db.config, clock=lambda: instant(first["lease_until"]))
    retry = jobs.claim(db, jid=first["id"])
    if retry:
        assert jobs.worker(db, retry["id"], retry["lease"]) == 0
    assert jobs.worker(db, first["id"], first["lease"]) == 3
    assert _rows(db, "SELECT id FROM questions") == [{"id": committed["question_id"]}]
    assert len(_rows(db, "SELECT id FROM jobs WHERE kind='research'")) == 1
    [ack] = _tasks(db, kind, payload)
    assert ack["status"] == "done", ack["result"]
    assert json.loads(ack["result"])["question_id"] == committed["question_id"]


@pytest.mark.parametrize("choice", ["1", "skip"])
def test_last_attempt_recovers_an_intake_commit_after_midnight(db, agent, choice):
    agent.choice = choice
    operations.schedule(db)
    [task] = _tasks(db, "discover", _intake(MARGIN))
    for _ in range(task["max_attempts"] - 1):
        assert jobs.finish(db, _claim(db, task), error="temporary outage") == "retry"
        [task] = _tasks(db, "discover", _intake(MARGIN))
        _at(db, instant(task["due_at"]))
    last = _claim(db, task)
    committed = operations.dispatch(db, last)  # Crash between business commit and finish.
    assert bool(committed["question_id"]) == (choice == "1")
    assert db.clock() < MIDNIGHT < instant(last["lease_until"])
    db = Ledger(db.config, clock=lambda: instant(last["lease_until"]))
    assert jobs.claim(db, jid=last["id"]) is None
    assert len(_rows(db, "SELECT id FROM discoveries")) == len(agent.targets) == 1
    assert len(_rows(db, "SELECT id FROM questions")) == int(choice == "1")
    [recovered] = _tasks(db, "discover", _intake(MARGIN))
    alerts = _rows(db, "SELECT level FROM alerts WHERE level='error'")
    assert (recovered["status"], alerts) == ("done", [])
    assert json.loads(recovered["result"])["question_id"] == committed["question_id"]


@pytest.mark.parametrize("own", [True, False], ids=["own-commit", "unrelated-commit"])
def test_final_panel_attempt_needs_a_receipt_bound_to_this_job(db, own):
    with db.tx(write=True) as tx:
        jid = jobs.enqueue(
            tx, kind="panel", payload=PANEL, token="lost", now=db.now(), max_attempts=1
        )
    lost = _claim(db, {"id": jid})
    if own:
        committed = operations.dispatch(db, lost)
        assert committed["question_id"]
    else:
        assert discovery.panel_one(db, PANEL["adapter"])["question_id"]
    _at(db, instant(lost["lease_until"]))
    assert jobs.claim(db, jid=jid) is None
    if own:
        [recovered] = _tasks(db, "panel", PANEL)
        assert recovered["status"] == "done"
        assert json.loads(recovered["result"])["question_id"] == committed["question_id"]
        assert not _rows(db, "SELECT id FROM alerts WHERE level='error'")
        return
    assert _rows(db, "SELECT status,result FROM jobs WHERE id=?", jid) == [
        {"status": "failed", "result": None}
    ]


def test_staggered_extension_keeps_its_original_clock_across_the_first_midnight(db):
    # docs/delivery-v2.md, section 7. The last two launches fall just after midnight.
    start = EXTENSION_START
    _at(db, start)
    operations.schedule(db)
    [protocol] = _rows(db, "SELECT * FROM artifacts WHERE kind='panel_protocol'")
    assert protocol["created_at"] == iso(start)
    launches = json.loads(protocol["detail"])["launch_order"]
    assert len(launches) == 48
    for when, released in (
        (MIDNIGHT - TICK, 46),
        (MIDNIGHT, 46),
        (MIDNIGHT + timedelta(seconds=33) - TICK, 46),
        (MIDNIGHT + timedelta(seconds=33), 47),
        (MIDNIGHT + timedelta(minutes=20, seconds=33) - TICK, 47),
        (MIDNIGHT + timedelta(minutes=20, seconds=33), 48),
        (NEW_YEAR, 48),
    ):
        _at(db, when)
        operations.schedule(db)
        operations.schedule(db)
        rows = _rows(db, "SELECT payload FROM jobs WHERE kind='panel' AND created_at<=?", db.now())
        names = [json.loads(row["payload"])["adapter"] for row in rows]
        assert set(names) == set(discovery.ORIGINAL_PANEL) | set(launches[:released])
        assert not set(names).intersection(series.INTAKE)
    assert _rows(db, "SELECT * FROM artifacts WHERE kind='panel_protocol'") == [protocol]
    assert _rows(db, "SELECT registered_at,test_at FROM cohorts WHERE cohort='benchmark'") == [
        {"registered_at": iso(start), "test_at": "2027-12-27T08:40:33.000000Z"}
    ]
    assert not _rows(
        db,
        """SELECT payload FROM jobs WHERE kind='panel'
           GROUP BY substr(created_at,1,10),payload HAVING COUNT(*) > 1""",
    )


def test_active_panel_series_keep_separate_annual_windows_and_one_first_study(db):
    _at(db, ORIGINAL_START)
    original = discovery.panel_one(db, PANEL["adapter"])
    _at(db, EXTENSION_START)
    operations.schedule(db)
    _at(db, MIDNIGHT - TICK)
    operations.schedule(db)
    extension = {"adapter": "tech:langchain"}
    [launch] = _tasks(db, "panel", extension)
    added = _run(db, launch)
    for when in (MIDNIGHT, NEW_YEAR):
        _at(db, when)
        operations.schedule(db)
        _run_ready(db, "panel", PANEL)
        _run_ready(db, "panel", extension)
    rows = _rows(
        db,
        """SELECT r.question_id,c.registered_at,c.test_at FROM registrations r
           JOIN cohorts c ON c.id=json_extract(r.plan,'$.cohort_id')
           WHERE c.cohort='benchmark' ORDER BY c.registered_at""",
    )
    assert rows == [
        dict(
            question_id=original["question_id"],
            registered_at="2026-12-27T07:18:06.000000Z",
            test_at="2027-12-27T07:18:06.000000Z",
        ),
        dict(
            question_id=added["question_id"],
            registered_at="2026-12-27T08:40:33.000000Z",
            test_at="2027-12-27T08:40:33.000000Z",
        ),
    ]
    studies = _rows(db, "SELECT payload FROM jobs WHERE kind='research'")
    assert sorted(json.loads(s["payload"])["qid"] for s in studies) == sorted(
        [original["question_id"], added["question_id"]]
    )


def test_one_panel_job_cannot_enroll_two_windows_after_a_lost_ack(db):
    _at(db, MIDNIGHT - timedelta(seconds=10))
    operations.schedule(db)
    [old] = _tasks(db, "panel", PANEL)
    task = _claim(db, old)
    first = operations.dispatch(db, task)
    [question] = _rows(db, "SELECT id,deadline FROM questions")
    assert first["question_id"] == question["id"]
    assert question["deadline"] == "2027-01-11T00:00:00.000000Z"

    # No finish() before shutdown. The old series is no longer live at restart.
    db = Ledger(db.config, clock=lambda: instant(question["deadline"]))
    retry = jobs.claim(db, jid=old["id"])
    if retry:
        assert jobs.worker(db, retry["id"], retry["lease"]) == 0
    assert _rows(db, "SELECT id,deadline FROM questions ORDER BY deadline") == [question]
    [recovered] = _tasks(db, "panel", PANEL)
    assert recovered["status"] == "done"
    assert json.loads(recovered["result"])["question_id"] == question["id"]
    operations.schedule(db)
    _, current = _tasks(db, "panel", PANEL)
    assert _run(db, current)["question_id"] != question["id"]
    assert len(_rows(db, "SELECT id FROM jobs WHERE kind='research'")) == 2


def test_overdue_and_current_domain_jobs_do_not_repeat_the_same_slate(db, agent):
    agent.choice = "skip"
    operations.schedule(db)
    _at(db, MIDNIGHT)
    operations.schedule(db)
    _run_ready(db, "discover", {"domain": "tech"})
    decisions = _rows(db, "SELECT decision,created_at FROM discoveries WHERE topic='tech'")
    assert len({dumps(slate) for slate in agent.targets}) == 1
    assert decisions == [{"decision": "skip", "created_at": iso(MIDNIGHT)}], agent.targets
    assert len(agent.targets) == 1
    _at(db, MIDNIGHT + DAY)
    operations.schedule(db)
    [next_day] = [t for t in _tasks(db, "discover", {"domain": "tech"}) if t["status"] == "queued"]
    assert _run(db, next_day)["decision"] == "skip"
    assert len(agent.targets) == 2


@pytest.mark.parametrize("offset", [-TICK, timedelta(), TICK], ids=["before", "at", "after"])
def test_guidance_selection_finishes_on_the_correct_side_of_the_cutoff(db, agent, offset):
    _at(db, GUIDANCE_CUTOFF - timedelta(minutes=3))
    operations.schedule(db)
    [task] = _tasks(db, "discover", _intake(MARGIN))
    agent.during_choice = lambda: _at(db, GUIDANCE_CUTOFF + offset)
    result = _run(db, task)
    assert len(agent.targets) == 1
    assert agent.targets[0]["1"]["forecast_before"] == iso(GUIDANCE_CUTOFF)
    if offset < timedelta():
        assert result["question_id"]
        assert _rows(db, "SELECT created_at,deadline FROM questions") == [
            {"created_at": "2027-01-02T23:59:59.999999Z", "deadline": iso(GUIDANCE_CUTOFF)}
        ]
    else:
        assert result["skipped"]
        assert not _rows(db, "SELECT id FROM questions")
    assert len(_rows(db, "SELECT id FROM jobs WHERE kind='research'")) == int(offset < timedelta())
    assert not _rows(db, "SELECT id FROM freezes")


def test_known_closed_intake_is_terminal_without_retries_or_a_false_outage(db, agent):
    _at(db, GUIDANCE_CUTOFF - timedelta(minutes=3))
    operations.schedule(db)
    [task] = _tasks(db, "discover", _intake(MARGIN))
    _at(db, GUIDANCE_CUTOFF)
    claimed = _claim(db, task)
    code = jobs.worker(db, claimed["id"], claimed["lease"])
    assert not agent.targets
    assert not _rows(db, "SELECT id FROM questions")
    assert not _rows(db, "SELECT id FROM jobs WHERE kind='research'")
    [finished] = _tasks(db, "discover", _intake(MARGIN))
    latest = finished
    while latest["status"] == "retry" and latest["attempts"] < latest["max_attempts"]:
        _at(db, instant(latest["due_at"]))
        claimed = _claim(db, latest)
        jobs.worker(db, claimed["id"], claimed["lease"])
        [latest] = _tasks(db, "discover", _intake(MARGIN))
    assert latest["status"] == "skipped", (latest["attempts"], latest["error"])
    assert (code, finished["status"]) == (0, "skipped"), finished["error"]
    assert not _rows(db, "SELECT id FROM alerts WHERE level='error'")


def test_incomplete_source_retries_across_midnight_under_the_same_lease_rules(db, monkeypatch):
    _at(db, MIDNIGHT - timedelta(seconds=10))
    operations.schedule(db)
    [task] = _tasks(db, "discover", _intake(MARGIN))
    first = _claim(db, task)

    def incomplete(self, name):
        assert name == MARGIN
        raise DataError("incomplete submission index")

    with monkeypatch.context() as patch:
        patch.setattr(OfflineFeeds, "fetch", incomplete)
        assert jobs.worker(db, first["id"], first["lease"]) == 1
    [pending] = _tasks(db, "discover", _intake(MARGIN))
    assert pending["status"] == "retry" and pending["due_at"] > iso(MIDNIGHT)
    _at(db, MIDNIGHT)
    operations.schedule(db)
    assert len(_tasks(db, "discover", _intake(MARGIN))) == 1
    _at(db, instant(pending["due_at"]) - TICK)
    assert jobs.claim(db, jid=first["id"]) is None
    _at(db, instant(pending["due_at"]))
    result = _run(db, pending)
    assert jobs.worker(db, first["id"], first["lease"]) == 3
    assert _rows(db, "SELECT id,created_at FROM questions") == [
        {"id": result["question_id"], "created_at": pending["due_at"]}
    ]
    assert len(_rows(db, "SELECT id FROM discoveries")) == 1


@pytest.mark.parametrize(
    "kind,payload", [("panel", PANEL), ("discover", _intake(MARGIN))], ids=["panel", "intake"]
)
def test_next_utc_job_cannot_bypass_the_sources_retry_after(db, monkeypatch, kind, payload):
    if kind == "discover":
        _at(db, NEW_YEAR - 2 * DAY)
        _defer_margin(db)
    before = NEW_YEAR - timedelta(seconds=5)
    _at(db, before)
    operations.schedule(db)
    pending = _tasks(db, kind, payload)[-1]
    requests = []

    def throttle(request):
        requests.append((request.url.host, db.now()))
        return httpx.Response(429, headers={"Retry-After": "600"})

    with monkeypatch.context() as patch:
        feeds = Feeds(db, settings=object(), transport=httpx.MockTransport(throttle))
        patch.setattr(discovery, "Feeds", lambda db: feeds)
        first = _claim(db, pending)
        assert jobs.worker(db, first["id"], first["lease"]) == 1
        [retry] = _rows(db, "SELECT status,due_at FROM jobs WHERE id=?", first["id"])
        assert retry == {"status": "retry", "due_at": "2027-01-01T00:09:56.000000Z"}
        _at(db, NEW_YEAR)
        operations.schedule(db)
        for job in _tasks(db, kind, payload):
            if claimed := jobs.claim(db, jid=job["id"]):
                jobs.worker(db, claimed["id"], claimed["lease"])
    host = "pypi.org" if kind == "panel" else "data.sec.gov"
    assert requests == [(host, iso(before))]
    _at(db, instant(retry["due_at"]))
    assert _run(db, pending)["question_id"]


@pytest.mark.parametrize("committed", [True, False], ids=["frozen", "never-issued"])
def test_research_lost_at_the_cutoff_can_only_recover_its_own_frozen_batch(db, committed):
    _at(db, NEW_YEAR)
    operations.schedule(db)
    [source] = _tasks(db, "discover", _intake(MARGIN))
    qid = _run(db, source)["question_id"]
    [research] = _rows(db, "SELECT * FROM jobs WHERE kind='research'")
    _at(db, GUIDANCE_CUTOFF - TICK)
    first = _claim(db, research)
    if committed:
        result = operations.dispatch(db, first)
        assert result["decision"] == "forecast" and result["issued_at"] == db.now()
    _at(db, GUIDANCE_CUTOFF)
    assert operations.schedule(db, new=False, urgent=True)["slots"] == 0
    db = Ledger(db.config, clock=lambda: instant(first["lease_until"]))
    recovered = _run(db, research)
    assert jobs.worker(db, first["id"], first["lease"]) == 3
    if committed:
        assert recovered == result
    else:
        assert recovered["skipped"]
    assert len(_rows(db, "SELECT id FROM freezes")) == int(committed)
    assert len(_rows(db, "SELECT id FROM forecasts WHERE arm='official'")) == int(committed)
    assert not _rows(db, "SELECT id FROM forecasts WHERE created_at>=?", iso(GUIDANCE_CUTOFF))

    # The earnings observation closes weeks after the issue cutoff.
    observation = instant("2027-02-01T08:00:00Z")
    _at(db, observation - TICK)
    assert operations.schedule(db, new=False, urgent=True)["slots"] == 0
    _at(db, observation)
    assert operations.schedule(db, new=False, urgent=True)["slots"] == 1
    operations.schedule(db, new=False)
    assert len(_tasks(db, "resolve", {"qid": qid})) == 1


def test_first_shfe_intake_waits_for_the_full_settlement_grace(tmp_path, isolated, monkeypatch):
    reports = _Reports(tmp_path)
    db = reports.db
    db.config.model_enabled = True
    db.config.provider = "local"
    monkeypatch.setattr(discovery, "Feeds", lambda db: reports.feeds)
    reports.now = MIDNIGHT - timedelta(seconds=5)
    operations.schedule(db)
    reports.now = MIDNIGHT
    operations.schedule(db)
    [source] = _tasks(db, "discover", _intake(AG2706))
    qid = _run(db, source)["question_id"]
    [question] = _rows(db, "SELECT deadline,created_at FROM questions")
    assert question == {
        "deadline": "2026-12-28T06:55:00.000000Z",
        "created_at": iso(MIDNIGHT),
    }
    reports.now = instant(question["deadline"])
    [late] = _rows(db, "SELECT id FROM jobs WHERE kind='research'")
    assert _run(db, late)["skipped"]
    assert not _rows(db, "SELECT id FROM freezes")
    due = instant("2026-12-29T07:02:00Z")
    for when in (reports.now, due - timedelta(minutes=2), due - TICK):
        reports.now = when
        assert operations.schedule(db, new=False, urgent=True)["slots"] == 0
    reports.now = due
    assert operations.schedule(db, new=False, urgent=True)["slots"] == 1
    operations.schedule(db, new=False)
    [verify] = _tasks(db, "resolve", {"qid": qid})
    assert verify["due_at"] == iso(due)


def _enqueue_existing(db, kind, payload, token):
    """An older scheduler may already have queued a second day before the upgrade."""
    with db.tx(write=True) as tx:
        return jobs.enqueue(tx, kind=kind, payload=payload, token=token, now=db.now())


@pytest.mark.parametrize(
    "kind,payload", [("panel", PANEL), ("discover", _intake(MARGIN))], ids=["panel", "intake"]
)
def test_existing_sibling_respects_a_running_lease_and_future_retry(db, kind, payload):
    before = _enqueue_existing(db, kind, payload, "before")
    running = _claim(db, {"id": before})
    _at(db, MIDNIGHT)
    after = _enqueue_existing(db, kind, payload, "after")
    assert jobs.claim(db, jid=after) is None
    until = MIDNIGHT + timedelta(minutes=10)
    assert jobs.finish(db, running, error="upstream busy", retry_at=iso(until)) == "retry"
    _at(db, until - TICK)
    assert jobs.claim(db, kinds=(kind,)) is None
    assert _rows(db, "SELECT attempts FROM jobs WHERE id=?", after) == [{"attempts": 0}]
    _at(db, until)
    assert _run(db, {"id": before})["question_id"]


@pytest.mark.parametrize(
    "kind,payload", [("panel", PANEL), ("discover", _intake(MARGIN))], ids=["panel", "intake"]
)
def test_replayed_dispatch_returns_the_exact_receipt_without_fetching(
    db, monkeypatch, kind, payload
):
    operations.schedule(db)
    [job] = _tasks(db, kind, payload)
    task = _claim(db, job)
    original = operations.dispatch(db, task)
    assert original["question_id"]
    monkeypatch.setattr(OfflineFeeds, "fetch", _forbid)
    _at(db, MIDNIGHT)
    recovered = operations.dispatch(db, task)
    assert recovered == original
    assert jobs.finish(db, task, result=recovered) == "done"
    assert len(_rows(db, "SELECT id FROM registrations")) == 1


@pytest.mark.parametrize("source", [None, MARGIN], ids=["daily-domain", "one-time-intake"])
def test_old_queued_duplicates_share_a_decision_but_not_an_unrelated_later_day(db, agent, source):
    payload = _intake(source) if source else {"domain": "tech"}
    _enqueue_existing(db, "discover", payload, "before")
    _at(db, MIDNIGHT)
    _enqueue_existing(db, "discover", payload, "after")
    agent.choice = "skip"
    _run_ready(db, "discover", payload)
    operations.schedule(db)
    _run_ready(db, "discover", payload)
    assert len(_rows(db, "SELECT id FROM discoveries")) == len(agent.targets) == 1
    _at(db, MIDNIGHT + DAY)
    operations.schedule(db)
    _run_ready(db, "discover", payload)
    assert (
        len(_rows(db, "SELECT id FROM discoveries")) == len(agent.targets) == (1 if source else 2)
    )


def test_competing_source_decisions_are_serialized_at_the_actual_commit(db, agent):
    agent.choice = "skip"

    def independent_selection():
        return discovery.discover(db, "corporate", new_source=MARGIN, token="another-attempt")

    agent.during_choice = independent_selection
    discovery.discover(db, "corporate", new_source=MARGIN, token="original-attempt")
    assert _rows(db, "SELECT id,decision FROM discoveries") == [
        {"id": "another-attempt", "decision": "skip"}
    ]
    assert len(agent.targets) == 2  # Both had started before either could commit.
    assert discovery.discover(db, "corporate", new_source=MARGIN, token="later")["skipped"]
    assert len(agent.targets) == 2


def test_capacity_skip_acknowledged_after_midnight_does_not_cost_an_extra_day(db, agent):
    _at(db, NEW_YEAR - timedelta(seconds=2))
    operations.schedule(db)
    [compute] = _tasks(db, "discover", _intake(TOP500))
    [margin] = _tasks(db, "discover", _intake(MARGIN))
    assert _run(db, compute)["question_id"]
    task = _claim(db, margin)
    deferred = operations.dispatch(db, task)
    assert deferred["deferred"] == "capacity"
    _at(db, NEW_YEAR)
    assert jobs.finish(db, task, result=deferred) == "skipped"
    operations.schedule(db)
    _run_ready(db, "discover", _intake(MARGIN))
    assert len(agent.targets) == 2
    assert _rows(db, "SELECT created_at FROM questions WHERE adapter=?", MARGIN) == [
        {"created_at": iso(NEW_YEAR)}
    ]


@pytest.mark.parametrize("kind", ["discover", "panel"])
def test_expired_bad_payload_does_not_block_other_claims(db, kind):
    with db.tx(write=True) as tx:
        bad = jobs.enqueue(tx, kind=kind, payload={}, token="broken", now=db.now(), max_attempts=1)
    lost = _claim(db, {"id": bad})
    _at(db, instant(lost["lease_until"]))
    good = _enqueue_existing(db, "panel", PANEL, "valid")
    assert _run(db, {"id": good})["question_id"]
    assert _rows(db, "SELECT status FROM jobs WHERE id=?", bad) == [{"status": "failed"}]


def test_panel_receipt_failure_rolls_back_both_registration_and_first_study(db, monkeypatch):
    from predictor.nextgen.db import Tx

    operations.schedule(db)
    [panel] = _tasks(db, "panel", PANEL)
    task = _claim(db, panel)
    insert = Tx.insert

    def interrupted(tx, table, **fields):
        if table == "requests" and fields.get("kind") == "panel_enrollment":
            raise InterruptedError("receipt unavailable")
        return insert(tx, table, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(Tx, "insert", interrupted)
        with pytest.raises(InterruptedError, match="receipt unavailable"):
            operations.dispatch(db, task)
    assert not _rows(db, "SELECT id FROM questions")
    assert not _rows(db, "SELECT id FROM registrations")
    assert not _rows(db, "SELECT id FROM jobs WHERE kind='research'")
    _at(db, instant(task["lease_until"]))
    assert _run(db, panel)["question_id"]
    assert len(_rows(db, "SELECT id FROM registrations")) == 1
    assert len(_rows(db, "SELECT id FROM jobs WHERE kind='research'")) == 1


def test_pre_upgrade_discovery_recovers_without_new_receipt_fields(db, agent):
    operations.schedule(db)
    [source] = _tasks(db, "discover", _intake(MARGIN))
    task = _claim(db, source)
    with db.tx(write=True) as tx:
        tx.insert(
            "discoveries",
            id=task["id"],
            created_at=db.now(),
            topic="corporate",
            decision="skip",
            rationale="不确定性有限",
            candidates=dumps(
                dict(
                    new_source=MARGIN,
                    selection={"choice": "skip"},
                    headlines=[],
                    open_candidates={},
                    errors=[],
                    calls=[],
                    time_review=[],
                )
            ),
        )
    _at(db, instant(task["lease_until"]))
    retry = jobs.claim(db, jid=task["id"])
    if retry:
        assert jobs.worker(db, retry["id"], retry["lease"]) == 0
    [ack] = _tasks(db, "discover", _intake(MARGIN))
    assert ack["status"] == "done"
    result = json.loads(ack["result"])
    assert result["decision"] == "skip" and result["question_id"] is None
    assert not agent.targets


def test_a_proposal_validation_failure_must_not_be_swallowed_as_a_closed_window(db, monkeypatch):
    from predictor.nextgen.sources import Conflict

    def conflict(*args, **kwargs):
        raise Conflict("原指引已截止或已有实绩，等待核验新指引")

    operations.schedule(db)
    [source] = _tasks(db, "discover", _intake(MARGIN))
    monkeypatch.setattr(discovery, "live_proposal", conflict)
    task = _claim(db, source)
    assert jobs.worker(db, task["id"], task["lease"]) == 1
    [pending] = _tasks(db, "discover", _intake(MARGIN))
    assert pending["status"] == "retry"
    assert not _rows(db, "SELECT id FROM discoveries")


def test_orphaned_selection_is_not_acknowledged_and_does_not_wedge_the_queue(db):
    operations.schedule(db)
    [source] = _tasks(db, "discover", _intake(MARGIN))
    [panel] = _tasks(db, "panel", PANEL)
    task = _claim(db, source)
    # Model a legacy decision without any question bearing the task's discovered_by.
    with db.tx(write=True) as tx:
        tx.insert(
            "discoveries",
            id=task["id"],
            created_at=db.now(),
            topic="corporate",
            decision="select",
            rationale="历史记录不完整",
            candidates=dumps(
                dict(
                    new_source=MARGIN,
                    selection={"choice": "1"},
                    items={"1": {"adapter": MARGIN}},
                    headlines=[],
                    open_candidates={},
                    errors=[],
                )
            ),
        )
    _at(db, instant(task["lease_until"]))
    assert _run(db, panel)["question_id"]
    [bad] = _tasks(db, "discover", _intake(MARGIN))
    assert bad["status"] == "failed" and bad["result"] is None
    assert len(_rows(db, "SELECT id FROM alerts WHERE level='error'")) == 1
    assert not _rows(db, "SELECT id FROM questions WHERE cohort='autonomous'")


def test_daily_domain_decision_is_independent_of_intake_and_explicit_research(db, agent):
    agent.choice = "skip"
    assert discovery.discover(db, "tech", token="explicit")["decision"] == "skip"
    operations.schedule(db)
    _run_ready(db, "discover", _intake(TOP500))
    _run_ready(db, "discover", {"domain": "tech"})
    assert len(agent.targets) == len(_rows(db, "SELECT id FROM discoveries")) == 3
    _at(db, MIDNIGHT)
    operations.schedule(db)
    _run_ready(db, "discover", _intake(TOP500))
    _run_ready(db, "discover", {"domain": "tech"})
    assert len(agent.targets) == len(_rows(db, "SELECT id FROM discoveries")) == 4


def test_pre_upgrade_capacity_ack_still_uses_its_utc_date(db):
    operations.schedule(db)
    [source] = _tasks(db, "discover", _intake(MARGIN))
    prior = {"skipped": True, "deferred": "capacity"}
    assert jobs.finish(db, _claim(db, source), result=prior) == "skipped"
    operations.schedule(db)
    assert len(_tasks(db, "discover", _intake(MARGIN))) == 1
    _at(db, MIDNIGHT)
    operations.schedule(db)
    _, resumed = _tasks(db, "discover", _intake(MARGIN))
    assert _run(db, resumed)["question_id"]


def test_exhausted_panel_retry_still_honors_the_upstream_clock(db):
    with db.tx(write=True) as tx:
        old = jobs.enqueue(
            tx, kind="panel", payload=PANEL, token="earlier", now=db.now(), max_attempts=1
        )
    task = _claim(db, {"id": old})
    until = MIDNIGHT + timedelta(minutes=5)
    assert jobs.finish(db, task, error="busy", retry_at=iso(until)) == "failed"
    _at(db, MIDNIGHT)
    operations.schedule(db)
    assert len(_tasks(db, "panel", PANEL)) == 1
    _at(db, until)
    operations.schedule(db)
    _, ready = _tasks(db, "panel", PANEL)
    assert _run(db, ready)["question_id"]


def test_live_panel_series_gets_one_audited_skip_without_a_worker_each_utc_day(db):
    existing = discovery.panel_one(db, PANEL["adapter"])
    initial = _rows(db, "SELECT id FROM checks ORDER BY id")
    for when in (MIDNIGHT - TICK, MIDNIGHT, MIDNIGHT + TICK, NEW_YEAR):
        _at(db, when)
        operations.schedule(db)
        operations.schedule(db)
        [today] = [r for r in _tasks(db, "panel", PANEL) if r["created_at"][:10] == db.now()[:10]]
        assert today["id"] == key("job", "panel", PANEL["adapter"] + ":" + db.now()[:10])
        assert (today["status"], today["attempts"]) == ("skipped", 0)
        assert json.loads(today["result"]) == dict(
            skipped=True, question_id=existing["question_id"], reason="同一系列已在跟踪"
        )
        assert jobs.claim(db, jid=today["id"]) is None
        history = _rows(db, "SELECT status FROM job_log WHERE job_id=?", today["id"])
        assert sorted(row["status"] for row in history) == ["queued", "skipped"]
    assert len(_tasks(db, "panel", PANEL)) == 3
    assert _rows(db, "SELECT id FROM checks ORDER BY id") == initial
    assert len(_rows(db, "SELECT id FROM jobs WHERE kind='research'")) == 1
    [old] = _rows(db, "SELECT deadline FROM questions")
    _at(db, instant(old["deadline"]))
    operations.schedule(db)
    fresh = _tasks(db, "panel", PANEL)[-1]
    assert fresh["status"] == "queued"
    assert _run(db, fresh)["question_id"] != existing["question_id"]


@pytest.mark.parametrize("state", ["running", "retry", "failed", "skipped", "done"])
def test_daily_live_shortcut_does_not_ack_a_previous_job_or_consume_its_retry(db, state):
    with db.tx(write=True) as tx:
        jid = jobs.enqueue(
            tx,
            kind="panel",
            payload=PANEL,
            token=PANEL["adapter"] + ":" + db.now()[:10],
            now=db.now(),
            max_attempts=1 if state == "failed" else 3,
        )
    task = _claim(db, {"id": jid})
    if state in ("failed", "retry"):
        assert jobs.finish(db, task, error="outage") == state
        _at(db, db.clock() + timedelta(seconds=26))
    elif state in ("skipped", "done"):
        assert jobs.finish(db, task, result={"skipped": state == "skipped"}) == state
    assert discovery.panel_one(db, PANEL["adapter"])["question_id"]
    [snapshot] = _tasks(db, "panel", PANEL)
    assert snapshot["status"] == state
    operations.schedule(db)
    assert _tasks(db, "panel", PANEL) == [snapshot]


def test_live_panel_series_still_rejects_a_conflicting_dispatch_token(db):
    assert discovery.panel_one(db, PANEL["adapter"])["question_id"]
    with db.tx(write=True) as tx:
        jobs.enqueue(
            tx,
            kind="panel",
            payload={"adapter": "tech:torch"},
            token=PANEL["adapter"] + ":" + db.now()[:10],
            now=db.now(),
        )
    with pytest.raises(ValueError, match="token"):
        operations.schedule(db)


@pytest.mark.parametrize("closed", [False, True], ids=["still-at-capacity", "closed"])
def test_only_a_capacity_deferral_can_reopen_the_next_intake_day(db, closed):
    second_day = GUIDANCE_CUTOFF if closed else MIDNIGHT
    _at(db, second_day - timedelta(minutes=5))
    _defer_margin(db)
    _at(db, second_day)
    operations.schedule(db)
    _, second = _tasks(db, "discover", _intake(MARGIN))
    if not closed:
        _run_ready(db, "discover", {"domain": "tech"})
    result = _run(db, second)
    assert result["skipped"]
    assert (result.get("deferred") == "capacity") is (not closed)
    _at(db, second_day + DAY)
    operations.schedule(db)
    tasks = _tasks(db, "discover", _intake(MARGIN))
    if closed:
        assert len(tasks) == 2
    else:
        assert len(tasks) == 3
        assert _run(db, tasks[-1])["question_id"]
