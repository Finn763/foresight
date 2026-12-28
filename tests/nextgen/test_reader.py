"""Read-only personal terminal checks on isolated ledgers and loopback HTTP."""

import asyncio
import base64
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
import test_reporting_continuity_review as filings

from predictor.config import Settings
from predictor.nextgen import cli, interaction, reader
from predictor.nextgen.common import dumps, iso, sha, utcnow
from predictor.nextgen.db import Ledger
from predictor.web import server

PATH = "/api/v2/reader"
TOKEN = "a" * 32
META = {"x-foresight-reader": "1", "x-foresight-nonce": TOKEN}
DOC = {"action": "events", "q": "测试标的"}
SECRET = "fixture-secret-123456"


def _encoded(data):
    return base64.urlsafe_b64encode(data.encode()).decode()


def _packet(db, req):
    return {
        **META,
        "x-foresight-ledger": reader.identity(db),
        "x-foresight-query": _encoded(dumps(req)),
    }


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(
        server, "Settings", lambda: Settings.model_construct(db_path=str(tmp_path / "unused"))
    )
    monkeypatch.setattr(server, "Storage", lambda *a, **kw: pytest.fail("legacy database accessed"))
    cfg = filings.Local.model_construct(
        home=tmp_path / "server", offline=True, model_enabled=False, provider="none"
    )
    ledger = Ledger(cfg, clock=lambda: filings.START)
    assert not ledger.pg and ledger.init()
    return ledger


def _get(db, headers, *, public=False, host="127.0.0.1", method="GET", path=PATH, body=b""):
    app = server.create_app("public" if public else "internal")
    app.state.next_config = db.config

    async def run():
        transport = httpx.ASGITransport(app=app, client=(host, 12001))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return await client.request(method, path, headers=headers, content=body)

    return asyncio.run(run())


@pytest.mark.parametrize(
    "value",
    [
        "",
        "tcp://127.0.0.1:9000/" + TOKEN,
        "10.0.0.1:9000/" + TOKEN,
        "09999/" + TOKEN,
        "1023/" + TOKEN,
        "65536/" + TOKEN,
        "7000/" + TOKEN[:31],
        "9000/" + TOKEN.upper(),
        "２８７６５/" + TOKEN,
        "9000/" + TOKEN + "?k",
        "9000/" + TOKEN + "\n",
        "9000/../" + TOKEN,
    ],
)
def test_invalid_target_rejected_before_dial(value):
    with pytest.raises(ValueError):
        reader.parse_target(value)


def test_owner_discovers_a_distinct_pin_that_survives_process_restart(db, tmp_path):
    other = Ledger(db.config.model_copy(update={"home": tmp_path / "other"}), clock=db.clock)
    assert other.init()
    pinned = reader.identity(db)
    assert reader.parse_target("1024/" + pinned) == (1024, pinned)
    assert reader.parse_target("65535/" + pinned) == (65535, pinned)
    assert reader.identity(other) != pinned == reader.identity(Ledger(db.config))
    handshake = _get(db, META)
    assert handshake.status_code == 200 and handshake.json()["identity"] == pinned
    assert "result" not in handshake.json() and str(tmp_path) not in handshake.text
    assert handshake.headers["cache-control"] == "private, no-store"
    assert _get(db, META, public=True).status_code == 404
    assert _get(db, META, method="POST").status_code == 405
    assert _get(db, META, host="192.0.2.7").status_code == 403
    assert _get(db, META, path=PATH + "?topic=" + SECRET).status_code == 400
    assert _get(db, META, body=b"not empty").status_code == 400


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"x-foresight-reader": "1"},
        {**META, "origin": "https://example.org"},
        {**META, "referer": "http://127.0.0.1/"},
        {**META, "sec-fetch-site": "cross-site"},
        {**META, "authorization": "Bearer " + SECRET},
        {**META, "cookie": "private=" + SECRET},
        {**META, "x-foresight-reader": "2"},
    ],
)
def test_no_ambient_authority_or_browser_inputs(db, headers):
    response = _get(db, headers)
    assert response.status_code in (400, 403)
    assert SECRET not in response.text


@pytest.mark.parametrize(
    "bad",
    [
        '{"action":"events","action":"health"}',
        '{"action":"unknown"}',
        '{"action":"events","extra":1}',
        '{"action":"question","q":"x\\u0000"}',
        '{"action":"predict","adapter":"tech:torch"}',
        '{"action":"research","q":"q"}',
        '{"action":"discover","domain":"macro"}',
        '{"action":"scenario","threshold":NaN}',
    ],
)
def test_server_disallows_mutations_and_ambiguous_inputs_before_dispatch(db, bad, monkeypatch):
    monkeypatch.setattr(interaction, "ask", lambda *a: pytest.fail("unexpected request"))
    headers = {**_packet(db, DOC), "x-foresight-query": _encoded(bad)}
    before = db.integrity()
    response = _get(db, headers)
    assert response.status_code == 400 and "result" not in response.json()
    assert db.integrity() == before


def test_error_and_header_limits_never_forward_private_arguments(db, monkeypatch):
    good = _packet(db, DOC)
    for name, v in [
        ("x-foresight-nonce", "a"),
        ("x-foresight-query", "?" * 200),
        ("x-foresight-query", "a" * 6100),
    ]:
        result = _get(db, {**good, name: v})
        assert result.status_code in (400, 413)
    assert _get(db, {**good, "x-foresight-ledger": TOKEN}).status_code == 409
    duplicate = list(good.items()) + [("x-foresight-query", good["x-foresight-query"])]
    assert _get(db, duplicate).status_code == 400

    def broken(ledger, request):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(interaction, "ask", broken)
    result = _get(db, good)
    assert result.status_code == 503 and SECRET not in result.text


def test_read_receipt_uses_one_readonly_transaction(db, monkeypatch):
    def fn(ledger, request):
        assert request.action == "events"
        with ledger.tx() as a, ledger.tx() as b:
            assert a is b and a.scalar("PRAGMA query_only") == 1
        with pytest.raises(PermissionError):
            with ledger.tx(write=True):
                pytest.fail("writes were allowed")
        return {"clock": ledger.now(), "items": []}

    monkeypatch.setattr(interaction, "ask", fn)
    result = _get(db, _packet(db, DOC)).json()
    assert result["as_of"] == result["result"]["clock"]
    assert result["request_sha256"] == sha(dumps(DOC).encode())


@pytest.mark.parametrize("action", ["overview", "events", "performance", "experiments", "health"])
def test_private_read_matches_the_local_ledger_without_writes(db, action):
    before = db.integrity()
    response = _get(db, _packet(db, {"action": action}))
    assert response.status_code == 200
    current = response.json()
    assert current["identity"] == reader.identity(db) and current["nonce"] == TOKEN
    assert isinstance(current["result"], dict)
    assert db.integrity() == before


@contextmanager
def _local(db, change=None):
    received = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return

        def do_GET(self):
            received.append((self.path, self.client_address, dict(self.headers.items())))
            response = _get(
                db, {k: v for k, v in self.headers.items() if k.lower().startswith("x-foresight-")}
            )
            body = response.json()
            if change:
                change(body, len(received))
            raw = dumps(body).encode()
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        run = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02})
        run.start()
        try:
            yield str(srv.server_port) + "/" + reader.identity(db), received
        finally:
            srv.shutdown()
            run.join(timeout=5)
            assert not run.is_alive()


def test_only_matching_instance_receives_the_query_on_the_same_socket(db, monkeypatch, capsys):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    with _local(db) as (target, log):
        with pytest.raises(reader.ReaderError):
            reader.fetch(target.split("/")[0] + "/" + TOKEN, dumps(DOC))
        assert len(log) == 1 and _encoded(dumps(DOC)) not in str(log)
        log.clear()
        monkeypatch.setattr(cli, "Config", lambda **kw: pytest.fail("opened local settings"))
        assert cli.main(["ask", "--reader", target, "--json", dumps(DOC)]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["ok"] and result["result"]["count"] == 0
        assert [r[0] for r in log] == [PATH, PATH] and log[0][1] == log[1][1]
        assert _encoded(dumps(DOC)) not in str(log[0]) and _encoded(dumps(DOC)) in str(log[1])
        for action in ("research", "predict", "discover"):
            assert cli.main(["ask", "--reader", target, "--json", dumps(dict(action=action))]) == 1
        assert len(log) == 2


@pytest.mark.parametrize("field", ["identity", "nonce", "protocol", "request_sha256", "as_of"])
def test_unbound_reply_is_not_a_valid_answer(db, field):
    def change(data, seq):
        if seq == 2:
            data[field] = SECRET

    with _local(db, change) as (target, log):
        with pytest.raises(reader.ReaderError) as exc:
            reader.fetch(target, dumps(DOC))
        assert len(log) == 2 and SECRET not in str(exc.value)


@pytest.mark.parametrize(
    "extra",
    [
        {"forwarded": "for=127.0.0.1"},
        {"x-forwarded-for": "127.0.0.1"},
        {"x-forwarded-proto": "https"},
        {"via": "1.1 local"},
        {"x-real-ip": "127.0.0.1"},
        {"sec-fetch-mode": "navigate"},
    ],
)
def test_non_direct_requests_cannot_read_ledger(db, extra, monkeypatch):
    monkeypatch.setattr(interaction, "ask", lambda *a: pytest.fail("unexpected dispatch"))
    assert _get(db, {**_packet(db, DOC), **extra}).status_code == 403


@pytest.mark.parametrize("field", ["--reader", "--json"])
def test_ambiguous_cli_switches_are_rejected_before_dial(db, field, capsys):
    with _local(db) as (target, log):
        extra = [field, target if field == "--reader" else dumps(dict(action="health"))]
        assert cli.main(["ask", "--reader", target, "--json", dumps(DOC), *extra]) == 1
        assert not log and not json.loads(capsys.readouterr().out)["ok"]


@pytest.mark.parametrize("bad", [42, {}, None, [], "not-a-time"])
def test_bad_snapshot_clock_is_a_reader_error(db, bad):
    def change(data, seq):
        if seq == 2:
            data["as_of"] = bad

    with _local(db, change) as (target, _), pytest.raises(reader.ReaderError):
        reader.fetch(target, dumps(DOC))


@pytest.mark.parametrize("unexpected", ["debug", "session", "error"])
def test_unknown_reply_fields_cannot_be_passed_through(db, unexpected):
    def change(data, seq):
        if seq == 2:
            data[unexpected] = SECRET

    with _local(db, change) as (target, _), pytest.raises(reader.ReaderError) as exc:
        reader.fetch(target, dumps(DOC))
    assert SECRET not in str(exc.value)


@pytest.mark.parametrize("char", ["\u202e", "\x85", "\u200b"])
def test_unprintable_query_is_refused_by_client_and_server(db, char):
    raw = dumps({**DOC, "q": "ABC" + char})
    headers = {**_packet(db, DOC), "x-foresight-query": _encoded(raw)}
    assert _get(db, headers).status_code == 400
    with _local(db) as (target, log):
        with pytest.raises(reader.ReaderError):
            reader.fetch(target, raw)
        assert not log


def test_cli_identifies_the_remote_source_and_snapshot(db, capsys):
    with _local(db) as (target, _):
        # The HTTP app opens its own Ledger with the host's wall clock. The
        # fixture clock is for initialization only and is never sent to it.
        started = iso(utcnow())
        assert cli.main(["ask", "--reader", target, "--json", dumps(DOC)]) == 0
        finished = iso(utcnow())
        packet = json.loads(capsys.readouterr().out)
        assert packet["reader"] == target and packet["read_only"] is True
        assert started <= packet["as_of"] == packet["result"]["as_of"] <= finished
        assert packet["request_sha256"] == sha(dumps(DOC).encode())
