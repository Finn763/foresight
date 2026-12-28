"""Private watchdog files and an in-process API, entirely under tmp_path."""

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from predictor.nextgen.common import Config
from predictor.web import server
from scripts import watchdog

START = datetime(2026, 12, 27, 10, 37, tzinfo=UTC)


@pytest.fixture
def active(tmp_path, monkeypatch):
    home = tmp_path / "nextgen"
    home.mkdir()
    (home / "active-protocol").write_text("test")
    monkeypatch.setattr(server, "Settings", lambda: SimpleNamespace(db_path=tmp_path / "unused.db"))
    app = server.create_app()
    app.state.next_config = Config.model_construct(home=home, database_url=None)
    with TestClient(app) as c:
        yield c, home / "alerts"


def _write(directory, now, **counts):
    payload = dict(
        status="degraded",
        updated_at=now.isoformat(),
        last_success_at=now.isoformat(),
        failed_jobs=0,
        details=counts,
    )
    issues = watchdog.assess_heartbeat(
        json.dumps(payload).encode(), now=now, max_age_seconds=60, max_success_age_seconds=300
    )
    watchdog._write_alert(directory, now, issues)


def _post(client):
    form = re.search(r'<form method="post" action="([^"]+)"', client.get("/").text)
    assert form
    return form[1]


def test_refreshed_alert_outranks_an_older_outage_despite_same_day_coalescing(active):
    client, alerts = active
    _write(alerts, START, calendar_errors=2)
    old = client.get("/api/ops/alerts").json()["latest"]
    watchdog._write_alert(
        alerts,
        START + timedelta(hours=7),
        [{"code": "verifier_unhealthy", "message": "核验器暂不可用"}],
    )
    at = START + timedelta(hours=11)
    _write(alerts, at, calendar_errors=2)
    current = client.get("/api/ops/alerts").json()["latest"]
    assert current["detected"] == at.isoformat()
    assert current["file"] == old["file"]
    assert len(list(alerts.glob("alert-*.md"))) == 2
    assert "日历" in client.get("/").text and "核验器暂不可用" not in client.get("/").text


def test_new_failure_category_survives_recurring_calendar_warning(active):
    client, alerts = active
    _write(alerts, START, calendar_errors=1)
    _write(alerts, START + timedelta(seconds=1), calendar_errors=2)
    assert len(list(alerts.glob("alert-*.md"))) == 1
    _write(alerts, START + timedelta(minutes=3), calendar_errors=2, missing_exports=1)
    _write(alerts, START + timedelta(minutes=6), calendar_errors=2)
    reports = list(alerts.glob("alert-*.md"))
    assert len(reports) == 2
    assert sum("备份" in p.read_text(encoding="utf-8") for p in reports) == 1
    assert "备份" not in str(client.get("/api/ops/alerts").json()["latest"]["items"])


def test_click_confirms_only_the_displayed_incident(active):
    client, alerts = active
    _write(alerts, START, calendar_errors=2)
    action = _post(client)
    watchdog._write_alert(
        alerts,
        START + timedelta(hours=1),
        [{"code": "verifier_unhealthy", "message": "核验器暂不可用"}],
    )
    before = {p.name: p.read_bytes() for p in alerts.iterdir()}
    result = client.post(action, follow_redirects=False)
    assert result.status_code == 409 and not list(alerts.glob("*.ack.md"))
    assert before == {p.name: p.read_bytes() for p in alerts.iterdir()}
    new = _post(client)
    assert action != new and str(alerts) not in new
    assert client.post(new, follow_redirects=False).status_code == 303
    assert len(list(alerts.glob("*.ack.md"))) == 1
    assert client.post(new, follow_redirects=False).status_code == 409
    assert "日历" in client.get("/").text


def test_same_second_recurrence_keeps_both_confirmations_and_no_untargeted_ack(active):
    client, alerts = active
    for _ in range(2):
        _write(alerts, START, stale_exports=1)
        assert client.post("/api/ops/alerts/ack", follow_redirects=False).status_code == 409
        assert client.post(_post(client), follow_redirects=False).status_code == 303
    assert len(list(alerts.glob("*.ack.md"))) == 2
    assert client.get("/api/ops/alerts").json() == {"latest": None}


def test_receipt_is_stable_for_repeated_readings_but_changes_when_the_count_changes(active):
    client, alerts = active
    _write(alerts, START, calendar_errors=1)
    message = client.get("/api/ops/alerts")
    assert "no-store" in message.headers["cache-control"]
    receipt = message.json()["latest"]["receipt"]
    assert _post(client).endswith("?seen=" + receipt)
    _write(alerts, START + timedelta(minutes=2), calendar_errors=1)
    assert client.get("/api/ops/alerts").json()["latest"]["receipt"] == receipt
    _write(alerts, START + timedelta(minutes=4), calendar_errors=2)
    assert client.get("/api/ops/alerts").json()["latest"]["receipt"] != receipt
    response = client.post("/api/ops/alerts/ack", params={"seen": receipt}, follow_redirects=False)
    assert response.status_code == 409
    assert not list(alerts.glob("*.ack.md"))
