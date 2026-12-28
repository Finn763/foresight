"""The owner console can annotate a hold. No frontend or research tool can pick a result."""

import io
import sys

import pytest
import test_owner_review as fixtures
from test_owner_review import DAY, START, _enroll, _hold, _legacy

from predictor.nextgen import cli, views
from predictor.nextgen.common import dumps
from predictor.nextgen.interaction import Request

owner_db = fixtures.db


def run(db, *args):
    return cli.execute(cli.parser().parse_args(args), db)


def test_cli_can_recheck_all_without_using_the_note_as_evidence(owner_db, monkeypatch):
    db = owner_db
    qid = _enroll(db, issue=True)
    rid, target, prior = _legacy(db, qid)
    note = "私有批注，仅核对两份原始表单"
    (case,) = run(db, "reviews")
    assert case["question_id"] == qid and case["review_id"] == rid
    for repeated in (False, True):
        monkeypatch.setattr(sys, "stdin", io.StringIO(note + "\r\n"))
        response = run(
            db, "review-note", qid, rid, "--handoff", "--evidence", target, "--evidence", prior
        )
        assert response["reused"] is repeated
        assert note not in dumps(response)
    page = views.overview(db)
    assert note not in dumps(page)
    assert note not in dumps(views.detail(db, qid))
    assert page["reviews"][0]["handed_off"] and page["reviews"][0]["note_count"] == 1
    assert run(db, "review", qid, rid)["history"][0]["note"] == note
    assert not db.integrity()["scores"]
    result = run(db, "recheck-reviews")
    assert result["verified"] == 1 and result["held"] == 0
    assert run(db, "reviews") == [] and run(db, "recheck-reviews")["verified"] == 0
    assert run(db, "review", qid, rid)["status"] == "verified"


def test_cli_respects_unresolved_outcomes_and_does_not_accept_truth_input(owner_db, monkeypatch):
    db = owner_db
    qid = _enroll(db)
    db.clock = lambda: START + 14 * DAY
    rid = _hold(db, qid, [], "缺少原件")
    for message in ("", "两行\n第二行", "a" * 1001):
        monkeypatch.setattr(sys, "stdin", io.StringIO(message))
        with pytest.raises(ValueError):
            run(db, "review-note", qid, rid)
    monkeypatch.setattr(sys, "stdin", io.StringIO("需要核对"))
    with pytest.raises(SystemExit):
        run(db, "review-note", qid, rid, "--outcome", "1")
    with pytest.raises(SystemExit):
        run(db, "recheck-reviews", qid)
    with pytest.raises(ValueError):
        Request.model_validate(dict(action="review-note", question_id=qid))
    assert run(db, "recheck-reviews")["held"] == 1 and not db.integrity()["resolutions"]
    assert run(db, "reviews")[0]["note_count"] == 0
