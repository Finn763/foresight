"""真实三版 SQLite 表约束，隔离可控 UTC 时钟，不读取系统配置或生产账本。"""

import json
from datetime import UTC, datetime, timedelta

import pytest

from predictor.nextgen import PROTOCOL, science
from predictor.nextgen.common import Config, dumps, iso, key
from predictor.nextgen.db import Ledger
from predictor.nextgen.events import PLAN


def at(day):
    return datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=day)


@pytest.fixture
def db(tmp_path):
    # model_construct 不进入 BaseSettings 的环境和 dotenv 加载路径。
    ledger = Ledger(Config.model_construct(home=tmp_path, database_url=None), clock=lambda: at(90))
    assert not ledger.pg
    assert ledger.init()
    return ledger


def enroll(
    t,
    qid,
    *,
    day=1,
    close=None,
    cohort="autonomous",
    domain="tech",
    event=None,
    start=0,
    adapter="test",
):
    event = event or "event-" + qid
    now = iso(at(day))
    t.insert(
        "entities",
        id="ent",
        namespace="test",
        external_id="x",
        name="一",
        created_at=now,
        ignore=True,
    )
    t.insert(
        "events",
        id=event,
        entity_id="ent",
        domain=domain,
        subject_key=event,
        title="事件",
        summary="摘要",
        topics="[]",
        created_at=now,
        ignore=True,
    )
    t.insert(
        "questions",
        id=qid,
        event_id=event,
        cohort=cohort,
        title="问题",
        deadline=iso(at(close or day + 20)),
        rule_json="{}",
        rule_hash="rule-" + qid,
        adapter=adapter,
        params="{}",
        created_at=now,
    )
    cid = key("cohort", cohort, iso(at(start))[:4])
    t.insert(
        "cohorts",
        id=cid,
        cohort=cohort,
        registered_at=iso(at(start)),
        test_at=iso(at(start + 365)),
        plan=dumps(PLAN),
        ignore=True,
    )
    t.insert(
        "registrations",
        id="reg-" + qid,
        question_id=qid,
        registered_at=now,
        protocol=PROTOCOL,
        plan=dumps({"cohort_id": cid, **PLAN}),
        fallback=0.5,
    )


def freeze(
    t,
    qid,
    *,
    day=3,
    blind=True,
    decision="forecast",
    p=0.1,
    baseline=0.9,
    specialist=0.3,
    extra=None,
    pair=False,
    method="policy-v1",
    omit=(),
    use_reading=True,
):
    fid = f"f-{qid}-{day}"
    rid = "study-" + fid
    cutoff = at(day) - timedelta(minutes=1)
    t.insert(
        "research",
        id=rid,
        question_id=qid,
        started_at=iso(cutoff),
        cutoff=iso(cutoff),
        finished_at=iso(at(day)),
        reason="拒答理由" if decision == "refuse" else "完成",
        decision=decision,
        plan="{}",
        record="{}",
        strict_blind=int(blind),
    )
    if decision != "forecast":
        return
    if use_reading:
        t.insert(
            "evidence",
            id="e-" + rid,
            url="https://example.org/" + rid,
            title="事实",
            source="official",
            summary="资料",
            published_at=None,
            available_at=iso(cutoff),
            fetched_at=iso(cutoff),
            version=1,
            prior_id=None,
            digest="d",
            fingerprint="s",
            retention="facts",
            trust="official",
            isolation="structured" if blind else "screened",
            metadata="{}",
        )
        t.insert(
            "readings",
            id="read-" + rid,
            research_id=rid,
            evidence_id="e-" + rid,
            consumer="model",
            payload="{}",
        )
    t.insert(
        "freezes",
        id=fid,
        question_id=qid,
        research_id=rid,
        frozen_at=iso(at(day)),
        manifest="{}",
        digest="d",
        idempotency=fid,
    )
    values = dict(raw=p, specialist=specialist, official=p, baseline=baseline) | (extra or {})
    for arm, probability in values.items():
        if arm in omit:
            continue
        t.insert(
            "forecasts",
            id=fid + arm,
            freeze_id=fid,
            question_id=qid,
            arm=arm,
            probability=probability,
            method=method if arm == "official" else arm + ";v1",
            parameters="{}",
            created_at=iso(at(day)),
            cutoff=iso(cutoff),
            rationale="依据",
            strict_blind=int(blind),
            cost_micro=200000 if arm == "official" else 0,
        )
    if pair:
        return science.freeze_pairs(t, qid, fid, at(day), cutoff, p, baseline, specialist)


def settle(t, qid, *, outcome=1, day=22, known=None, exclude=False, status="verified"):
    aid = "judge-" + qid
    t.insert(
        "adjudications",
        id=aid,
        question_id=qid,
        rule_hash="rule-" + qid,
        status=status,
        reason="确定",
        evidence_ids="[]",
        observations="[]",
        created_at=iso(at(day)),
    )
    if status in ("verified", "void"):
        t.insert(
            "resolutions",
            id="truth-" + qid,
            question_id=qid,
            adjudication_id=aid,
            outcome=outcome if status == "verified" else None,
            status=status,
            observed_at=iso(at(known if known is not None else day - 1)),
            verified_at=iso(at(day)),
        )
    if exclude:
        revoke(t, qid, day + 1)


def revoke(t, qid, day):
    t.insert(
        "exclusions",
        id="x-" + qid,
        resolution_id="truth-" + qid,
        reason="冲突",
        created_at=iso(at(day)),
    )


def test_empty_report_dashboard_and_evolve_have_no_fabricated_samples(db):
    before = db.integrity()
    r = science.report(db)
    assert r["primary"]["service"]["brier"] is None
    assert not r["can_claim"] and r["reasons"]
    view = science.dashboard(db, "autonomous", "first")
    assert view["metrics"]["n"] == 0 and view["metrics"]["coverage"] is None
    assert view["experiments"] == view["lessons"] == view["errors"] == []
    assert science.evolve(db)["registered"] == 0
    assert db.integrity() == before
    json.dumps(view, allow_nan=False)


def test_report_uses_roster_and_independent_verified_labels_not_stored_scores(db):
    with db.tx(write=True) as t:
        for i in range(10):
            q = str(i)
            enroll(
                t,
                q,
                event="twins" if i in (0, 1) else None,
                cohort="user" if i == 9 else "autonomous",
            )
            if i in (0, 1, 5, 6, 7, 8, 9):
                freeze(t, q, p=0.8, baseline=0.5, extra={"candidate": 1.0})
            if i in (2, 3, 4):
                freeze(t, q, decision={2: "refuse", 3: "failed", 4: "defer"}[i])
            settle(
                t,
                q,
                exclude=i == 5,
                status={6: "review", 7: "void"}.get(i, "verified"),
                day=120 if i == 8 else 22,
            )
        enroll(t, "miss", domain="macro")
        settle(t, "miss")
    r = science.report(db)
    assert r["registered"] == 10
    p = r["primary"]
    assert p["service"]["n"] == 6 and p["answered"]["n"] == 2
    assert p["service"]["brier"] == pytest.approx((2 * 0.04 + 4 * 0.25) / 6)
    assert p["coverage"] == pytest.approx(1 / 3) and p["refusal_rate"] == pytest.approx(1 / 6)
    assert p["paired"]["events"] == 1 and p["paired"]["gain"] == pytest.approx(0.21)
    assert p["paired"]["extra_cost"] == pytest.approx(0.2)
    assert (p["missing"], p["refused"], p["pending"]) == (3, 1, 4)
    assert r["research"]["refuse"] == r["research"]["failed"] == r["research"]["defer"] == 1
    assert r["domains"]["macro"]["service"]["n"] == 1
    assert not r["can_claim"] and r["reasons"]
    assert science.report(db, "user")["registered"] == 1
    assert science.report(db, arm="specialist")["primary"]["answered"]["n"] == 2
    assert db.integrity()["scores"] == 0


def test_dashboard_fields_keep_paired_positive_gain_convention_and_no_doubled_events(db):
    with db.tx(write=True) as t:
        for i in ("x", "y"):
            enroll(t, i, event="common")
            freeze(t, i, p=0.8, baseline=0.5)
            freeze(t, i, day=19, p=0.4, baseline=0.5)
            settle(t, i)
    m = science.dashboard(db, "autonomous", "first")["metrics"]
    assert (m["n"], m["events"]) == (2, 1)
    assert m["brier"] == pytest.approx(0.04) and m["skill"] == pytest.approx(0.84)
    assert m["bins"] == [{"predicted": 0.8, "observed": 1.0, "n": 2}]
    comparison = next(c for c in m["comparisons"] if c["arm"] == "baseline")
    assert comparison["delta"] == pytest.approx(0.21) and comparison["brier"] == 0.25
    assert comparison["n"] == 2 and len(comparison["ci"]) == 2
    assert next(d for d in m["by_domain"] if d["domain"] == "tech")["n"] == 2
    assert next(h for h in m["by_horizon"] if h["horizon"] == "final")["brier"] == pytest.approx(
        0.36
    )
    assert m["log_loss"] > 0 and m["coverage"] == 1 and m["refusal_rate"] == 0


def test_true_freeze_time_strictness_and_research_refusals_before_adjudication(db):
    with db.tx(write=True) as t:
        for i in ("a", "b", "c", "d"):
            enroll(t, i)
        freeze(t, "a", p=0.9, blind=False)
        freeze(t, "b", p=0.9, day=11)
        freeze(t, "c", p=0.9, method="candidate-v1")
        freeze(t, "d", decision="refuse")
        settle(t, "a")
        settle(t, "b", known=10)
        settle(t, "c")
    r = science.report(db)
    assert r["primary"]["answered"]["n"] == 0
    assert r["research"]["refuse"] == 1
    assert science.report(db, strict=False)["primary"]["answered"]["n"] == 1
    with pytest.raises(ValueError):
        science.report(db, cohort="x")
    with pytest.raises(ValueError):
        science.report(db, arm="candidate")


def seed(db, *, domain="tech", cohort="autonomous"):
    with db.tx(write=True) as t:
        for i in range(3):
            qid = f"{domain}-{cohort}-seed{i}"
            enroll(t, qid, domain=domain, cohort=cohort)
            freeze(t, qid)
            settle(t, qid)
    return science.evolve(db)


def test_register_from_verified_repetitions_keep_strategy_inactive_and_retries_idempotent(db):
    with db.tx(write=True) as t:
        for i in range(4):
            qid = f"same{i}"
            enroll(t, qid, event="one")
            freeze(t, qid)
            settle(t, qid)
        for i in ("excluded", "void", "late", "review", "unblind", "replay"):
            enroll(t, i, cohort="replay" if i == "replay" else "autonomous")
            freeze(t, i, blind=i != "unblind")
            settle(
                t,
                i,
                exclude=i == "excluded",
                status=i if i in ("void", "review") else "verified",
                day=120 if i == "late" else 22,
            )
    first = science.evolve(db)
    assert first["registered"] == 0
    r = seed(db)
    assert r["registered"] == 1
    before = db.integrity()
    assert before["experiments"] == 1 and before["decisions"] == 1 and before["lessons"] == 1
    with db.tx() as t:
        assert science.active_strategy(t, "tech", "autonomous") == "identity"
        assert science.active_strategy(t, "tech", "benchmark") == "identity"
        plan = json.loads(t.scalar("SELECT plan FROM experiments"))
        assert plan["trial_index"] == 2 and plan["horizon"] == "7d"
        assert plan["status"] == "registered"
        assert t.scalar("SELECT status FROM lessons") == "candidate"
        assert not t.scalar(
            "SELECT COUNT(*) FROM attributions WHERE question_id IN ('excluded','review','late','void','replay')"
        )
    view = science.dashboard(db, "autonomous", "first")
    assert view["experiments"][0]["status"] == "registered"
    assert view["lessons"][0]["status"] == "candidate"
    assert any(r["cause"] == "base_rate_error" for r in view["errors"])
    assert science.dashboard(db, "user", "first")["experiments"] == []
    again = science.evolve(db)
    assert again["registered"] == again["decisions"] == again["attributions"] == 0
    assert db.integrity() == before


def test_pair_binds_forecasts_time_identity_and_parent_transaction(db):
    seed(db)
    db.clock = lambda: at(100)
    with pytest.raises(RuntimeError, match="rollback"):
        with db.tx(write=True) as t:
            enroll(t, "rollback", day=95)
            assert freeze(t, "rollback", day=96, pair=True) == 1
            raise RuntimeError("rollback")
    assert db.integrity()["experiment_pairs"] == 0
    with db.tx(write=True) as t:
        for q, domain, cohort, expect in [
            ("new", "tech", "autonomous", 1),
            ("other", "tech", "user", 0),
            ("otherdomain", "price", "autonomous", 0),
        ]:
            enroll(t, q, domain=domain, cohort=cohort, day=95)
            assert freeze(t, q, day=96, pair=True) == expect
        args = ("new", "f-new-96", at(96), at(96) - timedelta(minutes=1), 0.1, 0.9, 0.3)
        assert science.freeze_pairs(t, *args) == 0
        for invalid in [
            ("other", *args[1:]),
            (*args[:2], at(97), *args[3:]),
            (*args[:4], 0.4, *args[5:]),
            (*args[:3], at(95), *args[4:]),
        ]:
            with pytest.raises(ValueError):
                science.freeze_pairs(t, *invalid)
    assert db.integrity()["experiment_pairs"] == 1
    assert science.evolve(db)["decisions"] == 1
    with db.tx() as t:
        pair = json.loads(t.scalar("SELECT pair_json FROM experiment_pairs"))
        assert pair["candidate_p"] == pytest.approx(0.42) and "outcome" not in pair
        assert t.scalar("SELECT COUNT(*) FROM decisions WHERE status='testing'") == 1
    db.clock = lambda: at(455)
    assert science.evolve(db)["retired"] == 1
    assert science.evolve(db)["retired"] == 0
    with db.tx() as t:
        assert science.active_strategy(t, "tech", "autonomous") == "identity"
        assert t.scalar("SELECT COUNT(*) FROM lessons WHERE status='retired'") == 1


def test_primary_only_annual_alpha_and_yearly_cohorts_never_merge_for_claims(db):
    with db.tx(write=True) as t:
        for i in range(300):
            q = f"bench-{i}"
            enroll(t, q, cohort="benchmark")
            freeze(t, q, p=0.95, baseline=0.05)
            settle(t, q)
    assert not science.report(db, "benchmark", "7d")["can_claim"]
    db.clock = lambda: at(365)
    primary = science.report(db, "benchmark", "7d")
    assert primary["can_claim"] and primary["alpha"] == 0.025
    assert primary["primary"]["service_paired"]["events"] == 300
    for alternate in (dict(horizon="first"), dict(reference="specialist"), dict(strict=False)):
        query = {"cohort": "benchmark", "horizon": "7d"} | alternate
        report = science.report(db, **query)
        assert not report["can_claim"] and report["exploratory"]
    db.clock = lambda: at(400)
    with db.tx(write=True) as t:
        enroll(t, "next", day=370, cohort="benchmark", start=366)
        freeze(t, "next", day=372, p=0.95, baseline=0.05)
        settle(t, "next", day=391)
    r = science.report(db, "benchmark", "7d")
    assert not r["can_claim"] and r["primary"]["service"]["n"] == 301
    assert [a["plan"]["trial_index"] for a in r["annual"]] == [1, 3]
    assert [a["can_claim"] for a in r["annual"]] == [True, False]


def promote(db):
    seed(db)
    db.clock = lambda: at(150)
    with db.tx(write=True) as t:
        for i in range(300):
            q = f"valid{i}"
            enroll(t, q, day=100)
            assert freeze(t, q, day=102, pair=True) == 1
            settle(t, q, day=121)
    assert science.evolve(db)["testing"] == 1
    assert not science.evolve(db)["decisions"]
    db.clock = lambda: at(455)
    approved = science.evolve(db)
    assert approved["promoted"] == approved["lessons"] == 1
    with db.tx() as t:
        assert science.active_strategy(t, "tech", "autonomous") == "base-v1:tech"
        assert science.active_strategy(t, "macro", "autonomous") == "identity"
        assert science.active_strategy(t, "tech", "user") == "identity"
    return approved


def test_database_promotion_and_real_time_rollback_use_distinct_out_of_sample_events(db):
    promote(db)
    db.clock = lambda: at(500)
    with db.tx(write=True) as t:
        for i in range(300):
            q = f"novel{i}"
            enroll(t, q, day=460, start=366)
            assert freeze(t, q, day=462, pair=True, extra={"official": 0.42}) == 1
            settle(t, q, day=481, outcome=0)
    assert science.evolve(db)["rolled_back"] == 0
    db.clock = lambda: at(545)
    result = science.evolve(db)
    assert result["rolled_back"] == 1 and result["alerts"] >= 1
    with db.tx() as t:
        assert science.active_strategy(t, "tech", "autonomous") == "identity"
        assert t.scalar("SELECT COUNT(*) FROM experiment_pairs") == 600
        assert [r["status"] for r in t.all("SELECT status FROM lessons ORDER BY created_at")] == [
            "candidate",
            "validated",
            "revoked",
        ]
        assert t.scalar("SELECT COUNT(*) FROM decisions WHERE status='promoted'") == 1
    before = db.integrity()
    assert not science.evolve(db)["decisions"]
    assert db.integrity() == before
    view = science.dashboard(db, "autonomous", "7d")
    assert view["experiments"][0]["status"] == "rolled_back"
    assert view["experiments"][0]["n"] == 300 and view["experiments"][0]["delta"] < 0
    assert view["lessons"][0]["status"] == "revoked"
    json.dumps(view, allow_nan=False)


def test_disputed_promotion_label_disables_active_strategy_even_before_next_round(db):
    promote(db)
    db.clock = lambda: at(456)
    with db.tx(write=True) as t:
        revoke(t, "valid1", 456)
        assert science.active_strategy(t, "tech", "autonomous") == "identity"
    result = science.evolve(db)
    assert result["rolled_back"] == 1
    assert not science.evolve(db)["alerts"]
    assert science.report(db)["primary"]["service"]["n"] == 302


def test_refusal_batch_still_has_real_baseline_and_displayed_reason(db):
    with db.tx(write=True) as t:
        enroll(t, "q")
        rid = "reject"
        t.insert(
            "research",
            id=rid,
            question_id="q",
            started_at=iso(at(1)),
            cutoff=iso(at(2)),
            finished_at=iso(at(3)),
            reason="数据源不一致",
            decision="refuse",
            plan="[]",
            record=dumps({"calls": [{"purpose": "plan", "micro": 50000}]}),
            strict_blind=1,
        )
        t.insert(
            "freezes",
            id="refusal",
            question_id="q",
            research_id=rid,
            frozen_at=iso(at(3)),
            manifest="{}",
            digest="hash",
            idempotency="r",
        )
        t.insert(
            "forecasts",
            id="base",
            question_id="q",
            freeze_id="refusal",
            arm="baseline",
            probability=0.2,
            method="constant;v1",
            parameters="{}",
            created_at=iso(at(3)),
            cutoff=iso(at(2)),
            rationale="",
            strict_blind=1,
            cost_micro=0,
        )
        settle(t, "q")
    r = science.report(db)
    assert r["primary"]["refused"] == 1
    assert r["primary"]["paired"]["n"] == 0
    assert r["primary"]["service_paired"]["gain"] == pytest.approx(0.39)
    assert r["primary"]["cost_per_question"] == pytest.approx(0.05)
    assert r["refusals"][0]["reason"] == "数据源不一致"


@pytest.mark.parametrize(
    ("delay", "age", "spread", "value", "eligible"),
    [
        (30, 10, 0.10, 0.5, True),
        (301, 1, 0.10, 0.5, False),
        (30, 91, 0.10, 0.5, False),
        (30, 10, 0.14, 0.5, False),
        (30, 10, 0.10, 0.9, False),
    ],
)
def test_market_uses_common_cutoff_but_separate_validated_quote_clock(
    db, delay, age, spread, value, eligible
):
    with db.tx(write=True) as t:
        enroll(t, "q")
        freeze(t, "q", p=0.8)
        settle(t, "q")
        read = at(3) + timedelta(seconds=delay)
        known = read - timedelta(seconds=age)
        t.insert(
            "evidence",
            id="quote",
            url="https://example.org/quote",
            source="quote",
            title="报价",
            summary="公开买卖价",
            available_at=iso(read),
            fetched_at=iso(read),
            version=1,
            digest="test",
            fingerprint="fp",
            retention="facts",
            trust="market",
            isolation="quote",
            metadata="{}",
        )
        t.insert(
            "quotes",
            id="market",
            freeze_id="f-q-3",
            provider="market",
            contract="test",
            bid=0.5 - spread / 2,
            ask=0.5 + spread / 2,
            observed_at=iso(known),
            fetched_at=iso(read),
            evidence_id="quote",
        )
        t.insert(
            "forecasts",
            id="market-p",
            freeze_id="f-q-3",
            question_id="q",
            arm="market",
            probability=value,
            method="kalshi-mid@1",
            parameters="{}",
            created_at=iso(read),
            cutoff=iso(at(3) - timedelta(minutes=1)),
            rationale="",
            strict_blind=0,
            cost_micro=0,
        )
    report = science.report(db, reference="market")
    assert report["primary"]["paired"]["n"] == int(eligible)
    assert report["primary"]["answered"]["n"] == 1


def test_later_registration_of_same_event_does_not_pollute_prior_fixed_oos_test(db):
    with db.tx(write=True) as t:
        enroll(t, "first", cohort="benchmark", event="same")
        freeze(t, "first")
        settle(t, "first")
    db.clock = lambda: at(365)
    past = science.report(db, "benchmark", "7d")["annual"][0]
    with db.tx(write=True) as t:
        enroll(t, "next", cohort="benchmark", event="same", start=366, day=370)
        freeze(t, "next", day=375)
        settle(t, "next", day=391)
    db.clock = lambda: at(402)
    both = science.report(db, "benchmark", "7d")["annual"]
    assert both[0] == past
    assert both[0]["primary"]["oos"]["n"] == 1
    assert both[1]["primary"]["oos"]["n"] == 0


def test_nonblind_user_answers_display_as_exploratory_not_strict_advantage(db):
    with db.tx(write=True) as t:
        enroll(t, "u", cohort="user")
        freeze(t, "u", blind=False, p=0.9)
        settle(t, "u")
    m = science.dashboard(db, "user", "first")["metrics"]
    assert m["brier"] == pytest.approx(0.01)
    assert not m["can_claim"] and not m["strict_blind"]
    assert science.report(db, "user", strict=True)["primary"]["answered"]["n"] == 0


def test_offline_issuer_settlement_and_report_share_the_actual_frozen_contract(db):
    from predictor.nextgen import events, forecasting, settlement
    from predictor.nextgen.evidence import EvidenceStore, Source
    from predictor.nextgen.research import Study
    from predictor.nextgen.rules import Observation, Rule, resolve

    db.clock = lambda: at(1)
    source = "https://example.org/local-fixture"
    target = dict(
        subject="合成序列",
        metric="index",
        measurement="first_release",
        unit="%",
        window_start=at(1),
        window_end=at(21),
        region="US",
        period="2024-01",
        source=source,
    )
    rule = Rule(
        **target, claim="首发值至少 0.3%", operator="ge", threshold="0.3", exceptions=["撤回"]
    )
    with db.tx(write=True) as t:
        eid = events.event(
            t,
            db.now(),
            entity=events.Identity("test", "fixture", "隔离测试"),
            subject_key="2024-01",
            title="首发",
            domain="macro",
            summary="测试",
            topics=[],
        )
    qid = events.register(
        db, eid, rule, deadline=at(21), adapter="local-fixture", params={}, cohort="benchmark"
    )
    q, stored, _ = events.question(db, qid)
    store = EvidenceStore(db)
    db.clock = lambda: at(2) + timedelta(minutes=2)
    training = store.collect(
        Source(
            source,
            "前期",
            "前期值",
            "test",
            at(2),
            trust="official",
            retention="facts",
            content='{"prior":0.1}',
        ),
        structured=True,
    )
    study = Study(q, stored, at(2), "本地确定性测试", decision="forecast", cutoff=at(2))
    study.readings[training["id"], "engine"] = {"prior": 0.1}
    study.arms = {
        k: dict(method="test", version="1", parameters={}, probability=p, rationale="本地测试")
        for k, p in (("baseline", 0.2), ("specialist", 0.8))
    }
    first = forecasting.freeze(db, study, "local-test")
    assert forecasting.freeze(db, study, "local-test") == first
    assert first["arms"]["official"] == first["arms"]["raw"] == 0.8
    db.clock = lambda: at(22)
    actual = store.collect(
        Source(
            source,
            "本期",
            "本期首发值",
            "test",
            at(22),
            trust="official",
            retention="facts",
            content='{"value":0.4}',
        ),
        structured=True,
    )
    observation = Observation(
        **target,
        evidence_id=actual["id"],
        version="first_release",
        value="0.4",
        published_at=at(21),
        available_at=at(22),
        retrieved_at=at(22),
        exceptions_checked=True,
    )
    result = resolve(stored, [observation], now=at(22))
    assert result.status == "verified"
    settled = settlement._post(db, q, stored, result, [observation], at(21), [actual["id"]])
    assert settled["scored"] == 5
    r = science.report(db, "benchmark", "7d")
    assert r["primary_rows"][0]["group_id"] == first["freeze_id"]
    assert r["primary"]["service"]["brier"] == pytest.approx(0.04)
    assert r["primary"]["service_paired"]["gain"] == pytest.approx(0.60)
    assert not r["can_claim"]
    assert science.evolve(db)["attributions"] == 1
    assert db.integrity()["scores"] == 5


def test_expected_nonblind_research_is_not_a_source_failure_or_strategy_evidence(db):
    with db.tx(write=True) as t:
        for i in range(3):
            qid = f"user-{i}"
            enroll(t, qid, cohort="user")
            freeze(t, qid, blind=False)
            settle(t, qid)
    stats = science.evolve(db)
    assert stats["alerts"] == 0 and stats["registered"] == 0
    with db.tx() as t:
        decisions = t.all("SELECT cause,detail FROM attributions")
        assert len(decisions) == 3
        assert all(
            d["cause"] == "base_rate_error" and not json.loads(d["detail"])["eligible"]
            for d in decisions
        )


def test_incomplete_raw_inputs_cannot_create_a_shadow_pair(db):
    seed(db)
    with pytest.raises(ValueError, match="缺少"):
        with db.tx(write=True) as t:
            enroll(t, "bad", day=95)
            freeze(t, "bad", day=96, omit=("specialist",), pair=True)
    assert db.integrity()["experiment_pairs"] == 0
