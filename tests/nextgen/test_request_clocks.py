import json
from datetime import timedelta

import pytest
import test_evidence_clock_review as fixtures
from test_evidence_clock_review import NOW, SECOND, _client, _enroll, _packages

from predictor.nextgen import forecasting, grounding, views
from predictor.nextgen.common import iso

db = fixtures.db


def test_dynamic_plan_stamps_every_delivery_and_replay_verifies_it(db, monkeypatch):
    qid = _enroll(db, _packages(db))
    feeds = _packages(db, preview=NOW + 2 * SECOND, delay=SECOND)
    signed = forecasting.issue(db, qid, feeds=feeds, client=_client(db, supplement=True))
    report = grounding.audit(db)
    clocks = report["request_clocks"]
    assert clocks["calls"] == clocks["with_manifest"] == clocks["matched"] == 3
    assert not clocks["issues"]
    record = views.detail(db, qid)["research"][0]["record"]
    assert record["material_version"] == "observations-3"
    with db.tx() as t:
        requests = t.all("SELECT purpose,request_json FROM local_calls WHERE question_id=?", [qid])
    assert [r["purpose"] for r in requests].count("plan") == 2
    for row in requests:
        shape = json.loads(row["request_json"])["response_format"]["json_schema"]["schema"]
        if row["purpose"] == "zero_shot":
            assert shape["properties"]["reason"] == {"type": "string"}
        else:
            assert shape["properties"]["unknown"] == {"type": "string", "minLength": 1}
            assert "unknown" in shape["required"]
    assert [row["as_of"] for row in record["deliveries"]] == [
        iso(NOW + SECOND),
        iso(NOW + 2 * SECOND),
        signed["cutoff"],
    ]
    original = grounding._calls

    def change_stamp(t, ids):
        from predictor.nextgen.common import dumps

        calls = original(t, ids)
        call = calls[record["deliveries"][1]["call_id"]]
        request = json.loads(call["request_json"])
        user = request["messages"][1]
        user["content"] = dumps({**json.loads(user["content"]), "as_of": iso(NOW)})
        call["request_json"] = dumps(request)
        return calls

    monkeypatch.setattr(grounding, "_calls", change_stamp)
    altered = grounding.audit(db)
    assert altered["delivery"]["unconfirmed"] == [signed["freeze_id"]]
    assert altered["request_clocks"]["unconfirmed"] == 1
    assert "无法核实" in str(views.detail(db, qid)["forecasts"][0]["research_warnings"])


@pytest.mark.parametrize(
    "received,available,expected",
    [(2, 0, "ok"), (2, 1, "prompt_early"), (1, 2, "late"), (2, 3, "late")],
)
def test_reconstructed_old_prompts_separate_misdated_as_of_from_actual_late_material(
    received, available, expected
):
    from predictor.nextgen.common import dumps

    def stamp(n):
        return iso(NOW + timedelta(seconds=n))

    study = dict(
        question_id="q", started_at=stamp(0), cutoff=stamp(2), finished_at=stamp(3), record={}
    )
    projection = {"sample": [1, 2, 3]}
    info = dict(model="local", purpose="plan")
    user = dumps(dict(as_of=stamp(0), available={"A": projection}))
    receipt = dict(
        **info,
        question_id="q",
        created_at=stamp(received),
        request_json=dumps({"messages": [{}, dict(content=user)]}),
    )
    assert (
        grounding._request_clock(
            study, info, receipt, {"source": (projection, stamp(available))}, None
        )
        == expected
    )
