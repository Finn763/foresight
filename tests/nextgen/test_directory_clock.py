"""The RSS body may only be read after local time catches up with a small HTTP skew."""

from datetime import timedelta
from email.utils import format_datetime

import httpx
import pytest
from test_science_review import _review_ledger

from predictor.nextgen import news
from predictor.nextgen.common import instant, iso
from predictor.nextgen.sources import DataError

ORIGIN = instant("2026-12-28T02:54:36Z")


@pytest.mark.parametrize("delay", [0, 0.290737, 1, 2, 2.000001, 30])
@pytest.mark.parametrize("advance", [True, False])
def test_clock_guard_waits_only_before_reading_the_body(tmp_path, monkeypatch, delay, advance):
    db = _review_ledger(tmp_path)
    initial = ORIGIN - timedelta(seconds=delay)
    current = initial
    db.clock = lambda: current
    waits = []
    reads = []

    def wait(seconds):
        nonlocal current
        waits.append(seconds)
        if advance:
            current += timedelta(seconds=seconds)

    monkeypatch.setattr(news, "utcnow", db.clock)
    monkeypatch.setattr(news, "_sleep", wait)

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            reads.append(current)
            value = format_datetime(ORIGIN, usegmt=True)
            yield (
                "<rss><channel><item>"
                f"<pubDate>{value}</pubDate><title>New public window</title>"
                "<link>https://example.org/item</link></item></channel></rss>"
            ).encode()

    def source(req):
        assert req.url.host == "news.google.com"
        return httpx.Response(
            200, stream=Body(), headers={"date": format_datetime(ORIGIN, usegmt=True)}
        )

    def query():
        return news.search(db, "release", transport=httpx.MockTransport(source))

    if delay > 2 or (not advance and delay):
        with pytest.raises(DataError):
            query()
        assert reads == [] and db.integrity()["checks"] == 0
    else:
        (item,) = query()
        assert item["published_at"] == item["fetched_at"] == iso(ORIGIN)
        assert item["retention"] == "metadata" and item["isolation"] == "screened"
        assert reads == [ORIGIN]
        with db.tx() as t:
            assert t.one("SELECT source_date,checked_at FROM checks") == {
                "source_date": iso(ORIGIN),
                "checked_at": iso(ORIGIN),
            }
    assert waits == ([delay] if 0 < delay <= 2 else [])
