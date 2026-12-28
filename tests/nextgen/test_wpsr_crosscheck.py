"""Serve one synthetic WPSR issue to both adapters, including the same psw00.json."""

import pytest
from test_expansion import client, oil
from test_transport_feed import NOW, VOLUMES, _fetch, _files
from test_transport_feed import db as db

from predictor.nextgen import contracts, expansion, settlement, transport
from predictor.nextgen.common import instant
from predictor.nextgen.sources import Conflict


def _issue(db, edit):
    stocks = oil(mutate=edit)
    imports = _files()

    def serve(request):
        url = str(request.url)
        if url in (transport.TABLE, transport.WORKBOOK):
            return imports[url]
        assert url in (transport.CLOCK, "https://ir.eia.gov/wpsr/psw00.csv")
        return stocks(request)

    return client(db, serve)


@pytest.mark.parametrize("key", ["revision_flag", "revised"])
@pytest.mark.parametrize("scope", ["document", "metadata", "time_period"])
def test_issue_revision_blocks_both_before_retaining_facts(db, scope, key):
    def mark(doc):
        meta = doc["metadata"]
        header = {"document": doc, "metadata": meta, "time_period": meta["time_period"]}
        for record in header.values():
            record.update(revision_flag=False, revised="false")
        header[scope][key] = True

    feeds = _issue(db, mark)
    for adapter in (transport.IMPORTS, expansion.CRUDE):
        with pytest.raises(Conflict):
            feeds.fetch(adapter)
    with db.tx() as tx:
        assert tx.scalar("SELECT COUNT(*) FROM evidence") == 0


@pytest.mark.parametrize("key", ["revision_flag", "revised"])
@pytest.mark.parametrize("scope", ["series", "current"])
def test_stock_revision_only_blocks_stocks(db, scope, key):
    def mark(doc):
        series = doc["data"]["U.S."]
        record = series if scope == "series" else series["time_series"][-1]
        record[key] = "true"

    feeds = _issue(db, mark)
    with pytest.raises(Conflict):
        feeds.fetch(expansion.CRUDE)
    assert feeds.fetch(transport.IMPORTS).last["value"] == 6453


@pytest.mark.parametrize("clear", [None, False, "false", ""])
def test_earlier_or_regional_flags_do_not_revise_the_current_national_values(db, clear):
    def mark(doc):
        series = doc["data"]["U.S."]
        doc["revised"] = doc["metadata"]["time_period"]["revision_flag"] = clear
        series["revision_flag"] = series["time_series"][-1]["revised"] = clear
        series["time_series"][-2]["revision_flag"] = True
        doc["data"]["PADD 1"] = {"revised": True}

    feeds = _issue(db, mark)
    stocks, imports = feeds.fetch(expansion.CRUDE), feeds.fetch(transport.IMPORTS)
    assert stocks.last["period"] == imports.last["period"] == "2026-12-18"
    assert (stocks.last["value"], imports.last["value"]) == (423309, 6453)


@pytest.mark.parametrize(
    "scope,stock_outcome,import_outcome",
    [("issue", None, None), ("current", None, 1), ("previous", 1, 1)],
)
def test_revision_scope_at_settlement(db, scope, stock_outcome, import_outcome):
    start = instant("2026-12-17T16:00:00Z")
    imports = _fetch(db, _files(VOLUMES[:-1]), at=start)
    stocks = client(db, oil("2026-12-11", "2026-12-16", value=423308)).fetch(expansion.CRUDE)
    questions = [contracts.propose(feed, now=start).enroll(db) for feed in (stocks, imports)]

    def mark(doc):
        points = doc["data"]["U.S."]["time_series"]
        records = {"issue": doc, "current": points[-1], "previous": points[-2]}
        records[scope]["revised"] = True

    db.clock = lambda: NOW
    feeds = _issue(db, mark)
    outcomes = (stock_outcome, import_outcome)
    for qid, outcome in zip(questions, outcomes, strict=True):
        result = settlement.settle(db, qid, feeds=feeds)
        assert result["status"] == ("review" if outcome is None else "verified")
        assert result["outcome"] == outcome
    expected_resolutions = sum(outcome is not None for outcome in outcomes)
    with db.tx() as tx:
        assert tx.scalar("SELECT COUNT(*) FROM resolutions") == expected_resolutions
