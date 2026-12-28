"""Only bind transient loopback ports. Never start a desktop application."""

import http.client
import socket
from types import SimpleNamespace

import pytest

from predictor.nextgen import cli
from predictor.nextgen.common import Config, dashboard_instance
from predictor.nextgen.db import Ledger
from predictor.web import server


@pytest.fixture
def probe(tmp_path, monkeypatch):
    db = Ledger(Config.model_construct(home=tmp_path, database_url=None, offline=True))
    assert not db.pg
    seen = []
    launched = []

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1"
            seen.append(port)

        def request(self, *args):
            raise TimeoutError("listener unavailable")

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(server, "create_app", lambda: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setattr(server, "serve_private", lambda app, port: launched.append(port))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        yield db, listener, port, seen, launched, Connection


def test_unused_port_does_not_depend_on_fast_connection_refusal(probe):
    db, listener, port, seen, launched, _ = probe
    listener.close()
    result = cli.execute(cli.parser().parse_args(["dashboard", "--port", str(port)]), db)
    assert result == {"status": "stopped"} and not seen and launched == [port]


def test_occupied_silent_port_does_not_launch_or_claim_success(probe):
    db, listener, port, seen, launched, _ = probe
    listener.listen()
    with pytest.raises(ValueError, match="端口"):
        cli.execute(cli.parser().parse_args(["dashboard", "--port", str(port)]), db)
    assert seen == [port] and not launched


@pytest.mark.parametrize("same_home", [True, False])
def test_only_the_same_private_dashboard_can_be_reused(probe, same_home):
    db, listener, port, seen, launched, connection = probe
    listener.listen()
    signature = dashboard_instance(db.home if same_home else db.home / "different")
    headers = {"X-Foresight": "private-v2", "X-Foresight-Instance": signature}
    connection.request = lambda *_: None
    connection.getresponse = lambda _: SimpleNamespace(status=200, getheader=headers.get)
    args = cli.parser().parse_args(["dashboard", "--port", str(port)])
    if same_home:
        assert cli.execute(args, db) == {"status": "running", "url": f"http://127.0.0.1:{port}/"}
    else:
        with pytest.raises(ValueError, match="端口"):
            cli.execute(args, db)
    assert seen == [port] and not launched
