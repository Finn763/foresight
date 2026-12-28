"""A project directory must agree with its own list of current downloads."""

import json
from copy import deepcopy
from datetime import timedelta

import httpx
import pytest
from test_delivery_observation_review import HOUR, SECOND, US
from test_delivery_observation_review import week as week

from predictor.nextgen import sources
from predictor.nextgen.common import dumps
from predictor.nextgen.evidence import same_observation

VERSION = "2.1.0"


def _serve(week, change, *, clock=None):
    week.publish(VERSION, week.now - HOUR)
    week.publish(VERSION, week.now - SECOND, wheel=True)

    def response(request):
        page = week.index(request)
        data = page.json()
        data["info"]["version"] = VERSION
        data["urls"] = deepcopy(data["releases"][VERSION][::-1])
        content = change(data)
        if content is None:
            content = dumps(data)
        return httpx.Response(
            200, content=content.encode(), headers={"date": clock or page.headers["date"]}
        )

    week.feeds.transport = httpx.MockTransport(response)


def test_matching_downloads_in_different_order_bind_the_earliest_file(week):
    _serve(week, lambda page: page["urls"][0].update(comment_text="ignored"))
    feed = week.fetch()
    assert feed.last["version"] == VERSION
    assert sources.instant(feed.last["at"]) == week.now - HOUR


@pytest.mark.parametrize(
    "fields",
    [
        {"truncated": True},
        {"has_more": True},
        {"complete": False},
        {"partial": 1},
        {"next": "remaining"},
        {"last_serial": 0},
        {"last_serial": True},
        {"last_serial": "10"},
        {"last_serial": -2},
    ],
)
def test_known_partial_page_or_unusable_serial_cannot_prove_absence(week, fields):
    _serve(week, lambda data: data.update(fields))
    with pytest.raises(sources.DataError):
        week.fetch()


def test_current_release_withdrawal_flag_must_agree_with_file_records(week):
    _serve(week, lambda data: data["info"].update(yanked=True))
    with pytest.raises(sources.Conflict):
        week.fetch()


def test_current_version_without_download_projection_must_have_its_own_history(week):
    def inconsistent(data):
        del data["urls"]
        data["info"]["version"] = "4.3.2"

    _serve(week, inconsistent)
    with pytest.raises(sources.Conflict):
        week.fetch()


def test_metadata_with_version_but_no_second_projection_is_not_double_checked(week):
    def old(data):
        del data["urls"]

    _serve(week, old)
    release = week.fetch()
    assert release.last["version"] == VERSION
    assert "catalog" not in json.loads(release.evidence[0]["metadata"])["verification"]


def test_modern_serial_with_partial_current_information_is_held(week):
    def partial(data):
        del data["urls"]
        data["last_serial"] = 100

    _serve(week, partial)
    with pytest.raises(sources.DataError):
        week.fetch()


def test_receipt_preserves_coverage_without_making_a_new_forecast_signal(week):
    serial = 400
    _serve(week, lambda data: data.update(last_serial=serial))
    first = week.fetch().evidence[0]
    serial = 402
    week.now += SECOND
    second = week.fetch().evidence[0]
    assert first["id"] != second["id"] and first["digest"] == second["digest"]
    assert same_observation([first], second)
    receipts = [json.loads(r["metadata"])["verification"]["catalog"] for r in (first, second)]
    assert [r["last_serial"] for r in receipts] == [400, 402]
    assert all(
        r["current_count"] == 2 and r["file_count"] == len(week.history) + 2 for r in receipts
    )
    assert len(receipts[0]["current_sha256"]) == 64
    assert receipts[1]["current_sha256"] == receipts[0]["current_sha256"]
    legacy = json.loads(first["metadata"])
    del legacy["verification"]["catalog"]
    old = {**first, "metadata": dumps(legacy)}
    assert same_observation([old], second)
    assert not same_observation([second], old)


@pytest.mark.parametrize(
    "defect",
    [
        "missing-version",
        "empty-map",
        "absent-map",
        "bad-map",
        "empty-urls",
        "malformed-urls",
        "withdrawal",
        "size",
        "digest",
        "upload",
        "different-version",
        "missing-file",
        "extra",
        "duplicate",
        "same-duplicate",
        "duplicate-key",
    ],
)
def test_disagreement_or_truncation_cannot_supply_an_official_snapshot(week, defect):
    def change(data):
        item = data["urls"][0]
        if defect == "missing-version":
            del data["info"]["version"]
        elif defect == "empty-map":
            data["releases"] = {}
        elif defect == "absent-map":
            del data["releases"]
        elif defect == "bad-map":
            data["releases"] = [data["releases"]]
        elif defect == "empty-urls":
            data["urls"] = []
        elif defect == "malformed-urls":
            data["urls"] = {}
        elif defect == "withdrawal":
            item["yanked"] = True
        elif defect == "size":
            item["size"] += 1
        elif defect == "digest":
            item["digests"]["sha256"] = "a" * 64
        elif defect == "upload":
            item["upload_time_iso_8601"] = sources.iso(week.now - HOUR)
        elif defect == "different-version":
            data["info"]["version"] = "1.0.1"
        elif defect == "missing-file":
            data["urls"].pop()
        elif defect == "extra":
            data["releases"][VERSION].pop()
        elif defect in ("duplicate", "same-duplicate"):
            data["urls"].append(item)
            if defect == "same-duplicate":
                data["releases"][VERSION].append(item)
        else:
            return '{"releases":{},' + dumps(data)[1:]

    _serve(week, change)
    before = week.db.integrity()
    with pytest.raises(sources.DataError):
        week.fetch()
    after = week.db.integrity()
    assert before["checks"] == after["checks"]
    assert before["evidence"] == after["evidence"]


@pytest.mark.parametrize("shift", [timedelta(), US, SECOND - US, SECOND, 10 * SECOND])
def test_files_must_exist_at_http_time_at_whole_second_precision(week, shift):
    from email.utils import format_datetime

    at = week.now - 10 * SECOND
    week.publish("1.9.0", at + shift)
    _serve(week, lambda _: None, clock=format_datetime(at, usegmt=True))
    # The final wheel is newer than the dated response even if the first
    # file for its version was much earlier. Give both copies a valid time.
    week.extra[-1] = (VERSION, at - 2 * SECOND, True, False)
    if shift >= SECOND:
        with pytest.raises(sources.DataError):
            week.fetch()
    else:
        assert sources.instant(week.fetch().last["at"]) == at + shift
