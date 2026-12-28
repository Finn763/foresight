"""Joint first releases, using only synthetic responses and the isolated BLS ledger."""

from decimal import Decimal

import pytest
import test_bls_changes as fixtures
import test_monthly_quotes as routes

from predictor.nextgen import bls_changes as bc
from predictor.nextgen import settlement
from predictor.nextgen.common import dumps, sha
from predictor.nextgen.sources import Conflict, DataError

db = fixtures.db
route_db = routes.db
OCT = "2026-10-01"
NOV = "2026-11-01"
DEC = "2026-12-01"


@pytest.fixture(params=[bc.PAYROLLS, bc.CPI])
def monthly(db, request):
    mock = fixtures.Replies(db, request.param)
    mock.initial.clear()
    mock.matrix.clear()
    mock.dates.clear()
    return mock


@pytest.fixture
def joint(monthly):
    # November and December first appear in one column. October is unavailable.
    monthly.add(NOV, monthly.at.date().isoformat(), "300.0" if monthly.cpi else "159000", ".")
    return monthly, monthly.publish()


@pytest.mark.parametrize("missing", ["row", "column", "dot"])
@pytest.mark.parametrize("direction", ["lower", "higher"])
def test_joint_base_disagreement_survives_an_earlier_gap(joint, missing, direction):
    mock, column = joint
    if missing == "row":
        mock.matrix.pop(OCT)
    elif missing == "column":
        mock.matrix[OCT].pop(column)
    if direction == "lower":
        mock.initial[NOV]["value"] = "299.999" if mock.cpi else "158999"
    else:
        mock.initial[NOV]["value"] = "300.001" if mock.cpi else "159001"
    with pytest.raises(Conflict):
        mock.feeds.fetch(mock.name)
    assert mock.db.integrity()["evidence"] == 0


@pytest.mark.parametrize("adapter", [bc.PAYROLLS, bc.CPI])
def test_joint_conflict_goes_to_review_without_a_label_or_score(route_db, adapter):
    mock, _, qid = routes.create(route_db, adapter)
    # Inject two incompatible reports after the synthetic question was frozen.
    mock.matrix[NOV] = {"date": NOV}
    mock.add(NOV, mock.at.date().isoformat(), "299.000" if mock.cpi else "158900", ".")
    mock.publish()
    result = settlement.settle(route_db, qid, feeds=mock.feeds)
    assert (result["status"], result["outcome"], result["scored"]) == ("review", None, 0)
    counts = route_db.integrity()
    assert counts["resolutions"] == counts["scores"] == 0


@pytest.mark.parametrize("declared_cell", ["present", "absent"])
def test_earlier_print_cannot_hide_behind_incomplete_pair(joint, declared_cell):
    mock, column = joint
    mock.matrix[NOV][mock.series + "_20261204"] = mock.initial[NOV]["value"]
    if declared_cell == "absent":
        mock.matrix[NOV].pop(column)
    with pytest.raises(Conflict):
        mock.fetch()


def test_missing_base_cannot_hide_the_target_initial_conflict(joint):
    mock, column = joint
    mock.matrix[NOV][column] = "."
    mock.initial[DEC]["value"] = "300.601" if mock.cpi else "159101"
    with pytest.raises(Conflict):
        mock.fetch()


def test_a_joint_initial_cannot_fill_a_missing_matrix_cell(joint):
    mock, column = joint
    mock.matrix[NOV][column] = "."
    with pytest.raises(DataError) as exc:
        mock.fetch()
    assert not isinstance(exc.value, Conflict)
    assert mock.db.integrity()["evidence"] == 0


@pytest.mark.parametrize("joint_release", [True, False])
def test_agreement_or_later_revision_uses_only_decembers_pair(joint, joint_release):
    mock, column = joint
    if not joint_release:
        mock.add(NOV, "2026-12-04", "310.000" if mock.cpi else "160000", ".")
        mock.publish()
    feed = mock.feeds.fetch(mock.name)
    assert [r["period"] for r in feed.rows] == [DEC]
    assert feed.last["column"] == column and feed.last["previous_period"] == NOV
    assert feed.last["previous"] == ("300.000" if mock.cpi else "159000")
    rule = bc._rule(feed, DEC, mock.at)
    saved = mock.feeds.store.read(feed.ids[0], as_of=mock.db.clock(), strict=True)
    assert bc.reported(rule, feed, saved)[0] == (Decimal("0.2") if mock.cpi else 100000)


@pytest.mark.parametrize("operand", ["current", "previous"])
def test_each_bls_operand_must_support_the_same_column(joint, operand):
    mock, _ = joint
    mock.actual[0 if operand == "current" else 1]["value"] = "300.001" if mock.cpi else "159001"
    feed = mock.fetch()
    assert "bls" not in feed.last
    with pytest.raises(DataError) as exc:
        bc.reported(bc._rule(feed, DEC, mock.at), feed, feed.evidence[0])
    assert not isinstance(exc.value, Conflict)


@pytest.mark.parametrize("case", ["joint_conflict", "joint_agreement", "later_revision"])
def test_prior_receipt_constrains_only_the_same_vintage(monthly, case):
    mock = monthly
    mock.db.clock = lambda: mock.at
    stamp = "2026-12-04" if case == "later_revision" else mock.at.date().isoformat()
    base = "300.000" if mock.cpi else "159000"
    older = base if case == "joint_agreement" else ("299.900" if mock.cpi else "158900")
    mock.add(NOV, stamp, older, older)
    assert mock.fetch().last["current"] == older
    mock.matrix.pop(OCT)
    if case != "later_revision":
        mock.initial[NOV]["value"] = base
    mock.publish()
    if case == "joint_conflict":
        with pytest.raises(Conflict):
            mock.fetch()
        assert mock.db.integrity()["evidence"] == 1
    else:
        assert mock.fetch().last["bls"]["previous"] == base


def test_rehashed_joint_rows_cannot_disagree_about_a_shared_level(joint):
    mock, column = joint
    mock.matrix[OCT][column] = mock.initial[NOV]["value"]
    feed = mock.fetch()
    assert feed.rows[0]["period"] == NOV and Decimal(feed.rows[0]["value"]) == 0
    # November's own zero change still recomputes, but its level contradicts December.
    different = "299.900" if mock.cpi else "158900"
    feed.rows[0].update(initial=different, current=different, previous=different)
    feed.evidence[0]["digest"] = sha(dumps(feed.rows).encode())
    with pytest.raises(Conflict):
        list(bc.replay(feed))
