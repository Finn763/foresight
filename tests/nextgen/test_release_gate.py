"""Full isolated policy exercise through the production hooks, with the extra veto enabled."""

import json

import pytest
from test_science import at, enroll, freeze, seed, settle

from predictor.nextgen import governance, science
from predictor.nextgen.common import Config
from predictor.nextgen.db import Ledger


@pytest.mark.parametrize("case", ["common_publication", "distributed", "single_source"])
def test_active_policy_obeys_registered_publication_safeguards(tmp_path, case):
    db = Ledger(
        Config.model_construct(home=tmp_path, provider="none", offline=True, model_enabled=False),
        clock=lambda: at(90),
    )
    assert db.init() and not db.pg
    with db.tx(write=True) as t:
        governance.register(t, db.now())
    assert seed(db)["registered"] == 1
    with db.tx() as t:
        state = json.loads(t.scalar("SELECT plan FROM experiments"))
        assert (
            state["min_events"] == 300 and state["min_gain"] == 0.015 and state["horizon"] == "7d"
        )
    with db.tx(write=True) as t:
        for n in range(330):
            start = 96 + (0 if case == "common_publication" else n)
            start += int(start >= 365)
            cohort = 0 if start < 366 else 366
            adapter = "source-x" if case == "single_source" else f"source-{n % 5}"
            qid = f"holdout-{n}"
            enroll(t, qid, day=start, start=cohort, adapter=adapter)
            assert freeze(t, qid, day=start + 1, pair=True) == 1
            settle(t, qid, day=start + 21)
    db.clock = lambda: at(453)
    assert science.evolve(db)["testing"] == 1
    with db.tx() as t:
        assert science.active_strategy(t, "tech", "autonomous") == "identity"
    db.clock = lambda: at(455)
    decision = science.evolve(db)
    if case != "distributed":
        assert decision["retired"] == 1 and not decision["promoted"]
        with db.tx() as t:
            assert "部署审查未通过" in t.scalar(
                "SELECT reason FROM decisions WHERE status='retired'"
            )
            assert science.active_strategy(t, "tech", "autonomous") == "identity"
        return
    assert decision["promoted"] == 1
    with db.tx(write=True) as t:
        assert science.active_strategy(t, "tech", "autonomous") == "base-v1:tech"
        assert science.active_strategy(t, "tech", "benchmark") == "identity"
        for n in range(300):
            start = 456 + n // 5
            qid = f"later-{n}"
            enroll(t, qid, day=start, start=366, adapter=f"source-{n % 5}")
            assert freeze(t, qid, day=start + 1, pair=True, extra={"official": 0.42}) == 1
            settle(t, qid, day=start + 21, outcome=0)
    db.clock = lambda: at(544)
    assert not science.evolve(db)["rolled_back"]
    db.clock = lambda: at(545)
    assert science.evolve(db)["rolled_back"] == 1
    with db.tx() as t:
        assert science.active_strategy(t, "tech", "autonomous") == "identity"
        assert t.scalar("SELECT count(*) FROM experiment_pairs") == 630
        assert [
            row["status"] for row in t.all("SELECT status FROM lessons ORDER BY created_at")
        ] == [
            "candidate",
            "validated",
            "revoked",
        ]
