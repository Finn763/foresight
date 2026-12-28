import json

import test_science as records

from predictor.nextgen import science
from predictor.nextgen.common import dumps, iso

db = records.db


def test_short_operational_checks_never_count_as_data_outages_or_trainable_mistakes(db):
    with db.tx(write=True) as t:
        for qid, end in (("old", 3), ("new", 4), ("missing", 15)):
            records.enroll(t, qid, close=end)
            if qid != "missing":
                records.freeze(t, qid, day=2)
            records.settle(t, qid, day=end + 1)
        t.insert(
            "attributions",
            id="previous",
            question_id="old",
            cause="data_missing",
            detail=dumps(dict(eligible=False, cause="data_missing")),
            created_at=iso(records.at(4)),
        )
    before = science.report(db, horizon="first")
    assert science.evolve(db)["attributions"] == 2
    result = science.dashboard(db, horizon="first")
    assert result["attribution"] == dict(horizon="7d", insufficient_lead=2, legacy_missing_labels=1)
    assert result["errors"] == [dict(cause="data_missing", n=1)]
    with db.tx() as t:
        assert t.scalar("SELECT cause FROM attributions WHERE id='previous'") == "data_missing"
        item = json.loads(t.scalar("SELECT detail FROM attributions WHERE question_id='new'"))
        assert (
            item["cause"] == "insufficient_lead" and not item["eligible"] and item["loss"] is None
        )
    assert before == science.report(db, horizon="first")
    assert not science.evolve(db)["registered"]
