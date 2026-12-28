"""Read the same disposable ledger before and after append-only changes."""

from datetime import timedelta

import pytest
import test_associations as series
import test_reporting_continuity_review as examples
from test_reporting_continuity_review import DAY, HOUR, MINUTE, START

from predictor.nextgen import (
    briefing,
    calendars,
    events,
    forecasting,
    interaction,
    jobs,
    operations,
    polls,
    rules,
    settlement,
    views,
)
from predictor.nextgen.common import dumps, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore, Source, replay

db = examples.db  # Simulated clock, SQLite only, no settings, external requests or models.
TICK = timedelta(microseconds=1)


def _snapshot(db, qid, when):
    reader = Ledger(db.config, clock=lambda: when)
    with reader.tx() as t:
        world = views.world(t, reader.now())
        report = briefing.render(t, when)
    return world, views.detail(reader, qid), report


def test_scenarios_follow_the_eligible_seal_visible_on_the_read_clock(db):
    feeds, qid, _ = examples._enroll(db)
    request = interaction.Request(action="scenario", question_id=qid, days=8)
    db.clock = lambda: START + MINUTE
    first = forecasting.issue(db, qid, token="earliest", feeds=feeds)
    db.clock = lambda: START + DAY
    latest = forecasting.issue(db, qid, token="later", feeds=feeds)
    db.clock = lambda: START + DAY + MINUTE
    operations.quarantine(db, first["freeze_id"], "晚于两次签发的复核")
    prior = db.integrity()
    with pytest.raises(ValueError, match="正式预测"):
        interaction.ask(Ledger(db.config, clock=lambda: START), request)
    old = interaction.ask(Ledger(db.config, clock=lambda: START + MINUTE), request)
    new = interaction.ask(db, request)
    assert old["freeze_id"] == first["freeze_id"]
    assert new["freeze_id"] == latest["freeze_id"]
    assert old["issued_at"] == first["issued_at"] and old["cutoff"] == first["cutoff"]
    assert old["saved"] is new["saved"] is False
    assert prior == db.integrity()


def test_replay_cannot_read_a_freeze_which_is_not_yet_visible(db):
    feeds, qid, _ = examples._enroll(db)
    issued = forecasting.issue(db, qid, feeds=feeds)
    with pytest.raises(KeyError):
        replay(Ledger(db.config, clock=lambda: START - TICK), issued["freeze_id"])


def test_live_retry_and_job_recovery_cannot_publish_an_excluded_seal(db):
    feeds, qid, _ = examples._enroll(db)
    issued = forecasting.issue(db, qid, token="original", feeds=feeds)
    before = _snapshot(db, qid, START)
    db.clock = lambda: START + TICK
    operations.quarantine(db, issued["freeze_id"], "待重查")
    original = db.integrity()
    with db.tx() as t:
        receipt = forecasting._committed(t, "original", qid)
        assert receipt["skipped"] and receipt["freeze_id"] == issued["freeze_id"]
        assert (
            receipt["probability"] is None and receipt["arms"] == {} and "隔离" in receipt["reason"]
        )
    assert views.detail(db, qid)["study_excluded"]
    assert views.notifications(db)["count"] == 1
    assert _snapshot(db, qid, START) == before
    # A clock rollback allows historical reads only, never publication of the old answer.
    db.clock = lambda: START
    assert views.notifications(db)["latest"] is None
    with pytest.raises(ValueError, match="隔离"):
        forecasting.issue(db, qid, token="original", feeds=feeds)
    assert db.integrity() == original


def test_future_study_early_observation_and_review_leave_previous_reads_unchanged(db):
    feeds, qid, end = examples._enroll(db)
    with db.tx() as t:
        assert not views.world(t, iso(START - TICK))
    with pytest.raises(KeyError):
        views.detail(Ledger(db.config, clock=lambda: START - TICK), qid)
    registered = _snapshot(db, qid, START)
    db.clock = lambda: START + MINUTE
    forecasting.issue(db, qid, token="first", feeds=feeds)
    opened = _snapshot(db, qid, db.clock())
    feeds.hit = START + 2 * DAY
    db.clock = lambda: START + 2 * DAY + HOUR
    assert forecasting.issue(db, qid, feeds=feeds)["skipped"]
    with pytest.raises(ValueError, match="暂停"):
        forecasting.issue(db, qid, token="first", feeds=feeds)
    observed = _snapshot(db, qid, db.clock())
    assert observed[1]["status"] == "pending" and observed[1]["resolution"]["evidence_ids"]
    feeds.hit = None
    db.clock = lambda: end + 3 * DAY
    assert settlement.settle(db, qid, feeds=feeds)["status"] == "review"
    assert _snapshot(db, qid, START) == registered
    assert _snapshot(db, qid, START + MINUTE) == opened
    assert _snapshot(db, qid, START + 2 * DAY + HOUR) == observed


def test_dependent_blind_revocation_only_changes_strict_eligibility_from_its_own_clock(db):
    db.clock = lambda: series.NOW
    first = series._study(db, series._macro(db, "PAYEMS"))
    first.hypotheses.append(dict(title="就业上升", falsifier="就业下降", scenario={}))
    root = series._freeze(db, first)
    with db.tx() as t:
        hid = t.scalar("SELECT id FROM hypotheses WHERE research_id=?", [first.id])
    db.clock = lambda: series.NOW + MINUTE
    study = series._study(db, series._macro(db, "PAYEMS"))
    study.plan.append(dict(action="memory", independent_hypotheses=[hid]))
    updated = series._freeze(db, study)
    qid = updated["question_id"]
    before = _snapshot(db, qid, db.clock())
    assert before[1]["strict_blind"] and before[1]["forecasts"][0]["strict_blind"]
    db.clock = lambda: series.NOW + MINUTE + TICK
    series._artifact(db, "blind_exclusion", db.clock(), freeze_id=root["freeze_id"], reason="复核")
    world, detail, _ = _snapshot(db, qid, db.clock())
    retry = forecasting.issue(db, qid, token=study.id)
    for value in (world[0]["questions"][0], detail, detail["forecasts"][0], retry):
        assert not value["strict_blind"] and value["probability"] == updated["probability"]
    assert detail["previous"] == root["probability"] and not detail["study_excluded"]
    assert _snapshot(db, qid, series.NOW + MINUTE) == before


def test_quote_and_display_correction_do_not_backdate_the_original_receipt(db):
    db.clock = lambda: series.NOW
    study = series._study(db, series._macro(db, "UNRATE"))
    signed = series._freeze(db, study)
    qid, fid = signed["question_id"], signed["freeze_id"]
    db.clock = lambda: series.NOW + MINUTE
    original = _snapshot(db, qid, db.clock())
    doc = EvidenceStore(db).collect(
        Source(
            "https://example.org/quote",
            "报价",
            "合成双边价",
            "fixture",
            db.clock(),
            trust="market",
            retention="facts",
            content=dumps(dict(bid=0.3, ask=0.4)),
        ),
        quote=True,
    )
    fetched = db.now()
    db.clock = lambda: series.NOW + MINUTE + TICK
    with db.tx(write=True) as t:
        t.insert(
            "quotes",
            id="quote",
            freeze_id=fid,
            provider="fixture",
            contract="sample",
            bid=0.3,
            ask=0.4,
            observed_at=fetched,
            fetched_at=fetched,
            evidence_id=doc["id"],
        )
        forecasting.record_forecast(
            t,
            freeze_id=fid,
            qid=qid,
            arm="market",
            data=dict(method="mid", version=1, probability=0.35, rationale="中点", parameters={}),
            stamp=db.now(),
            cutoff=signed["cutoff"],
            blind=False,
        )
        t.insert(
            "artifacts",
            id="unit_note_" + fid,
            kind="display_correction",
            detail=dumps(dict(freeze_id=fid, text="单位修正", reason="显示错误")),
            created_at=db.now(),
        )
    updated = views.detail(db, qid)
    assert updated["rationale"] == updated["forecasts"][0]["reason"] == "单位修正"
    assert updated["forecasts"][0]["market"]["evidence_id"] == doc["id"]
    assert forecasting.issue(db, qid, token=study.id) == signed
    assert _snapshot(db, qid, series.NOW + MINUTE) == original
    earlier = replay(Ledger(db.config, clock=lambda: series.NOW + MINUTE), fid)
    assert "market" not in {r["arm"] for r in earlier["forecasts"]}
    assert "market" in {r["arm"] for r in replay(db, fid)["forecasts"]}


def test_calendar_restoration_does_not_erase_the_pause_or_create_a_verdict(db):
    db.clock = lambda: series.NOW
    study = series._study(db, series._macro(db, "UNRATE"))
    signed = series._freeze(db, study)
    qid = signed["question_id"]
    _, rule, _ = events.question(db, qid)
    initial = _snapshot(db, qid, db.clock())

    def record(when, release):
        db.clock = lambda: when
        entries = {rule.period: iso(release)}
        url = calendars.EMPLOYMENT
        eid = examples._notice(db, url, entries, parser=calendars._PARSER)
        state = dict(url=url, entries=entries, evidence_id=eid)
        calendars._record(db, url, state, db.now())
        return eid

    eid = record(series.NOW + MINUTE, rule.window_end + DAY)
    paused = _snapshot(db, qid, db.clock())
    for item in (paused[0][0]["questions"][0], paused[1]):
        assert item["status"] == "pending" and "暂停" in item["reason"]
        assert (
            item["probability"] == signed["probability"]
            and item["issued_at"] == signed["issued_at"]
        )
        assert item["judge"] is item["judged_at"] is item["outcome"] is None
    assert paused[1]["resolution"]["evidence_ids"] == [eid]
    assert "暂停" in "\n".join(paused[2][0]).split("## 揭晓与复核")[0]
    with pytest.raises(ValueError, match="暂停签发"):
        forecasting.issue(db, qid, token=study.id)
    record(series.NOW + 2 * MINUTE, rule.window_end)
    assert views.detail(db, qid)["status"] == "open"
    assert _snapshot(db, qid, series.NOW + MINUTE) == paused
    assert _snapshot(db, qid, series.NOW) == initial
    assert not db.integrity()["adjudications"]


@pytest.mark.parametrize("withdrawn", ["previous", "latest"])
def test_digest_alert_cannot_republish_either_side_of_a_withdrawn_change(db, withdrawn):
    feeds = examples.Filings(db)
    feeds.ages = examples.MIXED_INTERVALS
    _, qid, _ = examples._enroll(db, feeds=feeds)
    first = forecasting.issue(db, qid, feeds=feeds)
    db.clock = lambda: START + 8 * DAY
    update = forecasting.issue(db, qid, feeds=feeds)
    change = f"{first['probability']:.1%} → {update['probability']:.1%}"
    with db.tx() as t:
        original = briefing.render(t, db.clock())
    assert change in "\n".join(original[0])
    db.clock = lambda: START + 8 * DAY + TICK
    operations.quarantine(db, (first if withdrawn == "previous" else update)["freeze_id"], "核查")
    with db.tx() as t:
        lines, stats = briefing.render(t, db.clock())
        assert briefing.render(t, START + 8 * DAY) == original
    assert stats["alerts"] == 2 and change not in "\n".join(lines)


def test_future_dispute_does_not_hide_earlier_verification_and_scores(db):
    feeds, qid, end = examples._enroll(db)
    forecasting.issue(db, qid, feeds=feeds)
    verified_at = end + 3 * DAY
    db.clock = lambda: verified_at
    assert settlement.settle(db, qid, feeds=feeds)["outcome"] == 0
    verified = _snapshot(db, qid, verified_at)
    assert verified[1]["forecasts"][0]["brier"] is not None
    db.clock = lambda: verified_at + TICK
    with db.tx(write=True) as t:
        rid = t.scalar("SELECT id FROM resolutions WHERE question_id=?", [qid])
        t.insert(
            "exclusions", id="dispute", resolution_id=rid, reason="证据冲突", created_at=db.now()
        )
    current = views.detail(db, qid)
    assert current["status"] == "review" and current["outcome"] is None
    assert current["forecasts"][0]["brier"] is current["forecasts"][0]["log_loss"] is None
    assert _snapshot(db, qid, verified_at) == verified


def test_digest_counts_real_checks_once_and_does_not_anticipate_recovery(db):
    feeds, qid, end = examples._enroll(db)
    for hour, dated in [(1, True), (26, False), (27, True), (28, True)]:
        db.clock = lambda hour=hour: end + hour * HOUR
        feeds.dated = dated
        result = settlement.settle(db, qid, feeds=feeds)
        if hour == 26:
            outage = _snapshot(db, qid, db.clock())
    lines, stats = _snapshot(db, qid, db.clock())[2]
    assert stats["reviews"] == 3 and stats["review_questions"] == 1
    assert result["reason"] in "\n".join(lines) and "此前 2 次" in "\n".join(lines)
    assert _snapshot(db, qid, end + 26 * HOUR) == outage
    assert db.integrity()["adjudications"] == 2


def test_later_poll_preserves_an_original_check_without_a_receipt(db):
    _, qid, end = examples._enroll(db)
    question, _, _ = events.question(db, qid)
    pending = rules.Resolution(status="pending", reason="待完整目录")
    db.clock = lambda: end
    with db.tx(write=True) as t:
        result = settlement._record(t, question, db.now(), pending, [], None, [])
    db.clock = lambda: end + HOUR
    with db.tx(write=True) as t:
        polls.record(t, question, db.now(), result, None, waiting=True)
    with db.tx() as t:
        _, stats = briefing.render(t, db.clock())
    assert stats["reviews"] == 2 and stats["review_questions"] == 1
    assert views.detail(db, qid)["judged_at"] == db.now()


def test_job_compensation_cannot_rewrite_a_previous_digest(db):
    db.clock = lambda: START
    with db.tx(write=True) as t:
        jid = jobs.enqueue(t, kind="digest", payload={}, token="test", now=db.now(), max_attempts=1)
    task = jobs.claim(db, jid=jid)
    db.clock = lambda: START + MINUTE
    assert jobs.finish(db, task, error="临时故障") == "failed"
    with db.tx() as t:
        original = briefing.render(t, db.clock())
    db.clock = lambda: START + HOUR
    jobs.compensate(db, jid)
    task = jobs.claim(db, jid=jid)
    assert jobs.finish(db, task, result={"ok": True}) == "done"
    with db.tx() as t:
        assert briefing.render(t, START + MINUTE) == original
        lines, stats = briefing.render(t, db.clock())
    assert "已补偿完成" in "\n".join(lines) and stats["failures"] == 1
