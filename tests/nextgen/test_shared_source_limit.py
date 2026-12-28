"""A source's embargo follows the host, even across roles, endpoints and UTC days."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from predictor.nextgen.common import Config, iso
from predictor.nextgen.db import Ledger
from predictor.nextgen.sources import Feeds, RateLimited

START = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)


@pytest.mark.parametrize(
    "host,status",
    [("data.sec.gov", 429), ("ir.eia.gov", 503), ("api.stlouisfed.org", 429), ("pypi.org", 429)],
)
def test_limit_overrides_an_independent_request_but_not_another_host(tmp_path, host, status):
    cfg = Config.model_construct(home=tmp_path, database_url=None, provider="none")
    db = Ledger(cfg, clock=lambda: START)
    assert not db.pg and db.init()
    calls = []

    def serve(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            return httpx.Response(status, headers={"Retry-After": "700"})
        return httpx.Response(200, json={"ok": 1})

    transport = httpx.MockTransport(serve)
    with pytest.raises(RateLimited) as stop:
        Feeds(db, transport=transport, settings=object()).request("https://" + host + "/a")
    reset = START + timedelta(seconds=701)
    assert stop.value.retry_at == iso(reset)
    other = Ledger(cfg, clock=lambda: reset - timedelta(microseconds=1))
    client = Feeds(other, transport=transport, settings=object())
    with pytest.raises(RateLimited):
        client.request("https://" + host + "/unrelated")
    client.request("https://api.fda.gov/test")
    assert calls == [host, "api.fda.gov"]
    other.clock = lambda: reset
    assert client.request("https://" + host + "/unrelated").json() == {"ok": 1}
    assert calls == [host, "api.fda.gov", host]
    assert db.integrity()["artifacts"] == 1


def test_last_successful_allowance_is_available_exactly_once(tmp_path):
    db = Ledger(Config.model_construct(home=tmp_path, database_url=None), clock=lambda: START)
    db.init()
    calls = []

    def serve(req):
        calls.append(req.url.host)
        return httpx.Response(
            200,
            headers={
                "x-ratelimit-remaining": "0",
                "x-ratelimit-reset": str(int((START + timedelta(minutes=10)).timestamp())),
            },
            json={"ok": True},
        )

    client = Feeds(db, transport=httpx.MockTransport(serve), settings=object())
    assert client.request("https://api.github.com/first").json() == {"ok": True}
    with pytest.raises(RateLimited, match="api.github.com"):
        client.request("https://api.github.com/second")
    assert len(calls) == 1
