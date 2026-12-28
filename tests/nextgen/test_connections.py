"""Temporal research links remain separate from official outcomes and immutable freezes."""

from datetime import timedelta

import pytest
import test_associations as stats
import test_calendars as calendar
import test_peer_release as peer
from test_science_review import ScriptedStudy

from predictor.nextgen import connections, contracts, events, forecasting, jobs, operations, views
from predictor.nextgen.common import iso


class ChoosesPeer(ScriptedStudy):
    def ask(self, purpose, prompt, payload, **kwargs):
        answer = super().ask(purpose, prompt, payload, **kwargs)
        if purpose == "plan" and payload["round"] == 1:
            answer["next"] = "tech:vllm"
        elif purpose == "synthesis":
            answer.update(driver="peer_release", against_id="B")
        return answer


def studies(tmp_path, *, manual=False, short=False):
    db = peer.Ledger(
        peer.TemporaryConfig.model_construct(home=tmp_path, offline=True, provider="none"),
        clock=lambda: peer.START,
    )
    db.init()
    feeds = peer.Official(db)
    for name in ("transformers", "vllm"):
        versions = {}
        for n in range(11):
            v = f"1.0.{n}"
            versions[v] = [peer.asset(name, v, peer.START - (7 * n + 1) * peer.DAY, name + v)]
        feeds.responses[peer.url(name)] = {"info": {"name": name}, "releases": versions}
    source = contracts.propose(feeds.fetch("tech:vllm"), now=db.clock(), days=1 if short else 14)
    a = source.enroll(db, "benchmark")
    main = feeds.fetch("tech:transformers")
    b = contracts.propose(main, now=db.clock(), days=10).enroll(db, "benchmark")
    other = contracts.propose(main, now=db.clock(), days=12).enroll(db, "user")
    signed = forecasting.issue(
        db, b, token="first", feeds=feeds, client=ChoosesPeer(), manual=manual
    )
    return db, feeds, a, b, other, signed


def test_scope_preserves_the_sealed_choice_and_only_routes_to_the_selected_contract(tmp_path):
    db, feeds, a, b, other, signed = studies(tmp_path)
    archive = db.integrity()
    before = views.detail(db, b)["forecasts"]
    result = connections.refresh(db)
    assert result["inserted"] == {"hypothesis": 1}
    assert connections.refresh(db)["inserted"] == {}
    assert before == views.detail(db, b)["forecasts"]
    for table in (
        "forecasts",
        "readings",
        "freezes",
        "hypotheses",
        "scores",
        "resolutions",
        "adjudications",
        "signals",
    ):
        assert db.integrity()[table] == archive[table]
    (edge,) = views.detail(db, b)["relationships"]
    assert edge["direction"] == "upstream" and edge["scope"]["question_ids"] == [a, b]
    assert edge["scope"]["freeze_ids"] == [signed["freeze_id"]]
    assert "未证明" in edge["basis"] and "因果" in edge["basis"]
    assert set(edge["evidence_ids"]) <= set(signed["evidence_ids"])
    assert set(edge["evidence_ids"]) <= {x["id"] for x in views.detail(db, a)["evidence"]}
    assert not views.detail(db, other)["relationships"]
    begin = events.question(db, b)[1].window_start
    end = begin + 5 * peer.DAY
    with db.tx(write=True) as t:

        def route(when, unique):
            return events.signal(
                t,
                iso(when),
                edge["target"],
                "同类项目更新",
                edge["evidence_id"],
                unique=unique,
                include_source=False,
            )

        assert not route(begin - timedelta(microseconds=1), "before")
        assert route(begin, "first") == [b]
        assert not route(begin, "first")
        assert not route(end, "after")
    db.clock = lambda: end
    assert not connections.report(db)["relationships"]
    assert not views.detail(db, b)["relationships"]
    with db.tx() as t:
        assert t.scalar("SELECT COUNT(*) FROM relationships") == 1


@pytest.mark.parametrize("case", ["manual", "short", "withdrawn", "superseded"])
def test_an_outdated_or_mismatched_comparison_is_not_active(tmp_path, case):
    db, feeds, a, b, other, signed = studies(
        tmp_path, manual=case == "manual", short=case == "short"
    )
    counts = connections.refresh(db)
    if case in ("manual", "short"):
        assert not counts["inserted"]
    else:
        assert counts["inserted"] == {"hypothesis": 1}
        db.clock = lambda: peer.START + peer.HOUR
        if case == "withdrawn":
            operations.quarantine(db, signed["freeze_id"], "核查")
        else:
            forecasting.issue(db, b, token="replacement", feeds=feeds, client=ScriptedStudy())
    assert not connections.report(db)["relationships"]
    assert not connections.refresh(db)["inserted"]


def test_lease_loss_rolls_back_new_relationship_and_sidecar(tmp_path):
    db, *_ = studies(tmp_path)
    before = db.integrity()
    state = []

    def lease(t):
        state.append(1)
        if len(state) == 2:
            raise jobs.LostLease("reclaimed")

    with pytest.raises(jobs.LostLease):
        connections.refresh(db, lease=lease)
    assert db.integrity() == before


def test_appointment_is_a_schedule_fact_and_is_withdrawn_on_date_change(tmp_path):
    db = peer.Ledger(
        calendar.TemporaryConfig.model_construct(
            home=tmp_path, provider="none", model_enabled=False
        ),
        clock=lambda: calendar.NOW,
    )
    db.init()
    pages = calendar.PublicPages(db)
    assert pages.refresh()["errors"] == 0
    a, b = (calendar.enroll(db, metric=m) for m in ("PAYEMS", "UNRATE"))
    assert connections.refresh(db)["inserted"] == {"fact": 1}
    (fact,) = views.detail(db, a)["relationships"]
    assert fact["scope"]["manual"] is False and fact["scope"]["question_ids"] == [a, b]
    assert "计划" in fact["basis"] and "实际公布时间仍待核实" in fact["basis"]
    pages.pages[calendar.cal.EMPLOYMENT] = calendar.bls(first="Jan. 07, 2027")
    pages.refresh(calendar.NOW + calendar.MINUTE)
    assert not views.detail(db, b)["relationships"]
    assert not connections.refresh(db)["inserted"]
    assert not db.integrity()["resolutions"]


def test_correlation_does_not_assign_driver_direction_or_generate_an_update(tmp_path):
    db = peer.Ledger(
        stats._Offline.model_construct(home=tmp_path, offline=True, provider="none"),
        clock=lambda: stats.NOW,
    )
    db.init()
    a, b = (stats._issue(db, stats._price(db, pair)) for pair in ("BTC", "ETH"))
    assert connections.refresh(db)["inserted"] == {"correlation": 1}
    (edge,) = views.detail(db, b["question_id"])["relationships"]
    assert edge["scope"]["n"] == 24 and edge["scope"]["r"] == pytest.approx(0.5)
    assert edge["scope"]["valid_until"] > db.now() > edge["scope"]["ends_at"]
    with db.tx(write=True) as t:
        assert not events.signal(
            t,
            db.now(),
            edge["target"],
            "变化",
            edge["evidence_id"],
            unique="new",
            include_source=False,
        )
    operations.quarantine(db, a["freeze_id"], "核查")
    assert not connections.report(db)["relationships"]
    assert not db.integrity()["scores"]
