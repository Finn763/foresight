"""PyPI witnesses for the future-week experiment. Never read a forecast or a model."""

from __future__ import annotations

import json
import time
from datetime import timedelta

from . import peer_release, polls, settlement
from .common import dumps, instant, iso, key, safe_error, sha, utcnow
from .db import InvalidLedger
from .delivery_cohort import VERIFY, Slot, put, record, validate
from .evidence import EvidenceStore
from .rules import Observation, resolve
from .sources import Conflict, DataError, Feeds, _distribution

HOLD = "delivery_hold"


class _UploadAfterSourceDate(InvalidLedger):
    """An authenticated directory contains an upload beyond the HTTP Date second."""


def _require(ok):
    if not ok:
        raise InvalidLedger("未来周实验的来源、收据、时间或身份不匹配")


def archive(db, t, slot: Slot, ref: dict, stamp: str):
    """Reopen exactly the version and HTTP receipt selected at the time."""
    checked = ref["checked_at"]
    doc, check = polls.source_receipt(t, ref["evidence_id"], checked)
    source = check["source_date"]
    _require(
        doc["url"] == slot.rule.source
        and doc["title"] == f"PyPI · {slot.project} 正式发行"
        and doc["digest"] == ref["digest"]
        and doc["version"] == ref["version"]
        and doc["available_at"] == doc["fetched_at"]
        and check["snapshot"] == peer_release._signature(doc)
        and checked == check["checked_at"] <= stamp
        and source
        and source == ref["source_date"] <= stamp
        and -timedelta(seconds=2) <= instant(checked) - instant(source) <= timedelta(minutes=15)
    )
    rows = peer_release._stable(json.loads(EvidenceStore(db).body(doc)), doc)
    binding = json.loads(doc["metadata"]).get("verification", {})
    files = binding.get("first_files", {})
    _require(binding.get("project") == slot.project and len(files) == len(rows))
    for row in rows:
        version = row["version"]
        file = files.get(version)
        _require(file and (file["at"], file["sha256"]) == (row["at"], row["sha256"]))
        item = dict(
            yanked=False,
            packagetype=file["kind"],
            filename=file["filename"],
            url=file["url"],
            digests={"sha256": file["sha256"]},
            size=file["size"],
            upload_time_iso_8601=file["at"],
        )
        _require(_distribution(slot.project, version, item, instant(doc["fetched_at"])) == file)
    # Classify a clock anomaly only after authenticating the body and every first file.
    if instant(doc["published_at"]) >= instant(source) + timedelta(seconds=1):
        raise _UploadAfterSourceDate("发行目录的最后上传时间超出 HTTP 日期所在秒")
    return rows


def collect(db, slot: Slot, feeds: Feeds, *, verifying=False):
    """Allow a small positive HTTP clock skew only by waiting for actual local time."""
    since = db.now()
    feed = feeds.fetch("tech:" + slot.project)
    _require(
        feed.entity.namespace == "pypi"
        and feed.entity.name == slot.project
        and feed.adapter == "tech:" + slot.project
        and feed.metric == slot.rule.metric
        and feed.domain == "tech"
        and feed.source == slot.rule.source
        and len(feed.ids) == 1
    )
    doc = feed.evidence[0]
    checked = iso(feed.fetched_at)
    with db.tx() as t:
        saved, check = polls.source_receipt(t, feed.ids[0], checked)
    _require(saved == doc and since <= checked == check["checked_at"] <= db.now())
    source = check["source_date"]
    minimum = slot.end if verifying else slot.opens - timedelta(minutes=15)
    if (
        not source
        or instant(source) < minimum
        or not -timedelta(seconds=2) <= feed.fetched_at - instant(source) <= timedelta(minutes=15)
    ):
        raise DataError("发行目录的 HTTP 时间不足以证明本次可见范围")
    delay = (instant(source) - db.clock()).total_seconds()
    if 0 < delay <= 2 and db.clock is utcnow:
        time.sleep(delay)
    at = db.now()
    if at < source:
        raise DataError("等待本机时钟达到来源响应时间")
    ref = dict(
        evidence_id=doc["id"],
        digest=doc["digest"],
        version=doc["version"],
        source_date=source,
        checked_at=checked,
    )
    with db.tx() as t:
        rows = archive(db, t, slot, ref, at)
    _require(rows == feed.rows and feed.coverage_start == instant(rows[0]["at"]))
    return feed, ref, at


def read_label(db, t, slot: Slot, item: dict):
    at = item["at"]
    _require(iso(slot.verify_after) <= at < iso(slot.expires))
    if item["status"] == "review":
        _require(item["outcome"] is None and item["reason"])
        return None
    _require(item["status"] == "verified" and type(item["outcome"]) is int)
    ref = item["source"]
    _require(iso(slot.verify_after) <= ref["checked_at"] and iso(slot.end) <= ref["source_date"])
    rows = archive(db, t, slot, ref, at)
    hits = [r for r in rows if iso(slot.start) <= r["at"] < iso(slot.end)]
    _require(
        instant(rows[0]["at"]) <= slot.start
        and item["hits"] == hits
        and item["outcome"] == int(bool(hits))
        and item["first_release"] == (hits[0] if hits else None)
        and item["known_at"] == (hits[0]["at"] if hits else iso(slot.end))
    )
    return item["outcome"]


def _scope(rows, slot):
    start, end = iso(slot.start), iso(slot.end)
    return [r for r in rows if start <= r["at"] < end]


def _witnesses(t, stamp, windows):
    """Read narrow receipt rows, with the exact same bounds for bulk and single checks."""
    # Keep each statement under SQLite's older limit of 999 parameters. A
    # coarse URL match reduces transfer; only the canonical identity can pass.
    for offset in range(0, len(windows), 160):
        chunk = windows[offset : offset + 160]
        markers = ",".join("(?,?,?,?,?)" for _ in chunk)
        params = []
        by_id = {}
        for slot, since, unchanged in chunk:
            by_id[slot.id] = slot
            url = "https://pypi.org/pypi/" + slot.project.replace("-", "%") + "/json"
            params.extend((slot.id, since, iso(slot.expires), unchanged, url))
        rows = t.all(
            f"""WITH bounds(sid, since, until_at, unchanged, url_pattern) AS (VALUES {markers})
                SELECT b.sid,e.id AS evidence_id,e.url,e.title,e.version,e.digest,c.checked_at,c.source_date
                FROM checks c JOIN evidence e ON e.id=c.evidence_id
                JOIN bounds b ON c.checked_at>=b.since AND c.checked_at<b.until_at
                  AND c.source_date<b.until_at
                  AND (b.unchanged='' OR e.id<>b.unchanged) AND lower(e.url) LIKE b.url_pattern
                WHERE c.checked_at<=? AND e.source='pypi.org' AND (e.title LIKE ? OR e.title LIKE ?)
                AND e.trust='official' AND e.retention='facts' AND e.isolation='structured'
                ORDER BY CASE WHEN c.checked_at<c.source_date THEN c.source_date ELSE c.checked_at END,
                         c.checked_at,e.id""",
            [*params, stamp, "PyPI · % 正式发行", peer_release._archive_title("%")],
        )
        for ref in rows:
            slot = by_id[ref.pop("sid")]
            if not settlement._same_project(ref, slot.project):
                continue
            checked, source = ref["checked_at"], ref["source_date"]
            if (
                not source
                or source > stamp
                or not -timedelta(seconds=2)
                <= instant(checked) - instant(source)
                <= timedelta(minutes=15)
            ):
                continue
            yield slot, ref


def _directory(t, slot, ref):
    doc, check = polls.source_receipt(t, ref["evidence_id"], ref["checked_at"])
    _require(
        check["snapshot"] == peer_release._signature(doc)
        and check["source_date"] == ref["source_date"]
        and check["checked_at"] == ref["checked_at"]
        and doc["digest"] == ref["digest"]
        and doc["version"] == ref["version"]
    )
    if _peer(doc):
        # A different workflow can reveal a conflict. Reopen its entire
        # directory and compare only real first files, never its hypothesis.
        data = json.loads(t.evidence_body(doc))
        first = peer_release.archived_files(doc, check, data, ref["checked_at"])
        _require(first and settlement._same_project(doc, slot.project))
        files = {
            version: dict(
                at=file["at"],
                filename=file["filename"],
                kind=file["packagetype"],
                sha256=file["sha256"],
                size=file["size"],
                url=file["url"],
            )
            for version, file in first.items()
        }
        return files, [dict(at=v["at"], version=k, sha256=v["sha256"]) for k, v in files.items()]
    binding = json.loads(doc["metadata"]).get("verification", {})
    _require(binding.get("project") == slot.project)
    versions = [
        dict(at=item["at"], version=version, sha256=item["sha256"])
        for version, item in binding["first_files"].items()
    ]
    versions.sort(key=lambda r: r["at"])
    _require(versions and sha(dumps(versions).encode()) == ref["digest"])
    return binding["first_files"], versions


def _peer(doc):
    return doc["title"].endswith(" 同类项目正式发行核验")


def _matches(t, slot, ref, verdict):
    """A facts digest excludes file names, URLs, lengths and distribution types."""
    files, versions = _directory(t, slot, ref)
    hits = verdict["hits"]
    scoped = _scope(versions, slot)
    if any(row not in hits for row in scoped):
        return False
    if not hits:
        return True
    expected, _ = _directory(t, slot, verdict["source"])
    # A fresh, complete earlier catalog only attests the elapsed part of the
    # week. An upload after its server clock may simply have arrived later.
    for row in hits:
        if row["version"] in files and files[row["version"]] != expected[row["version"]]:
            return False
        if (
            versions[0]["at"] <= iso(slot.start)
            and row["at"] < min(ref["source_date"], ref["checked_at"])
            and row not in scoped
        ):
            return False
    return True


def _published_before_week(db, t, slot, hits):
    """An already published version cannot acquire a new first upload in this week."""
    if not hits:
        return None
    versions = {row["version"] for row in hits}
    store = EvidenceStore(db)
    for old in t.all(
        """SELECT id AS evidence_id,url,title,digest,fetched_at FROM evidence
           WHERE fetched_at<? AND source='pypi.org' AND lower(url) LIKE ? AND (title LIKE ? OR title LIKE ?)
             AND trust='official' AND isolation='structured' AND retention='facts'
           ORDER BY fetched_at,id""",
        [
            iso(slot.start),
            "https://pypi.org/pypi/" + slot.project.replace("-", "%") + "/json",
            "PyPI · % 正式发行",
            peer_release._archive_title("%"),
        ],
    ):
        if not settlement._same_project(old, slot.project):
            continue
        # Older projections can predate file metadata. Use their authenticated
        # contents only to veto a duplicate version, never to assert absence.
        doc, check = polls.source_receipt(t, old["evidence_id"], old["fetched_at"])
        _require(check["snapshot"] == peer_release._signature(doc))
        rows = json.loads(store.body(doc))
        if _peer(doc):
            rows = peer_release.archived_rows(doc, check, rows, old["fetched_at"])
        if any(row["version"] in versions for row in rows):
            return old
    return None


def _first(db, t, slot, stamp):
    """Reopen the first usable complete check, even if the original worker crashed."""
    seen = list(_witnesses(t, stamp, [(slot, iso(slot.start), "")]))
    for _, item in seen:
        if (
            item["checked_at"] < iso(slot.verify_after)
            or item["source_date"] < iso(slot.end)
            or item["url"] != slot.rule.source
            or _peer(item)
        ):
            continue
        ref = {k: v for k, v in item.items() if k not in ("url", "title")}
        try:
            rows = archive(db, t, slot, ref, stamp)
        except _UploadAfterSourceDate:
            # Keep the check in seen for conflicts. A later check of the same
            # object can have a valid clock of its own.
            continue
        if rows[0]["at"] > iso(slot.start):
            continue
        hits = _scope(rows, slot)
        data = dict(source=ref, hits=hits)
        if previous := _published_before_week(db, t, slot, hits):
            return dict(
                status="review",
                outcome=None,
                source=ref,
                conflict=previous,
                reason="同版本在观察周前已有正式发行记录，需核查首文件时间",
            )
        for _, other in seen:
            if other["evidence_id"] != ref["evidence_id"] and not _matches(t, slot, other, data):
                return dict(
                    status="review",
                    outcome=None,
                    source=ref,
                    conflict=other,
                    reason="观察周内已见的发行或首文件身份与其他完整目录不符",
                )
        rule = slot.rule
        known = instant(hits[0]["at"]) if hits else slot.end
        visible = instant(max(ref["checked_at"], ref["source_date"]))
        target = rule.model_dump(
            include=set(Observation.model_fields).intersection(type(rule).model_fields)
            - {"version"}
        )
        witness = Observation(
            **target,
            evidence_id=ref["evidence_id"],
            version=rule.expected_version,
            observed_at=known,
            published_at=known,
            available_at=visible,
            retrieved_at=visible,
            value=bool(hits),
            complete=True,
            exceptions_checked=True,
        )
        verdict = resolve(rule, [witness], now=instant(stamp))
        _require(verdict.status == "verified" and verdict.outcome == int(bool(hits)))
        return dict(
            **data,
            status="verified",
            outcome=verdict.outcome,
            first_release=hits[0] if hits else None,
            known_at=iso(known),
            reason=verdict.reason,
        )
    return None


def _recheck(slot, verdict):
    # A concurrent response may carry a valid HTTP time just ahead of local
    # receipt. Reconsider those two seconds after the clock has caught up.
    since = iso(instant(verdict["at"]) - timedelta(seconds=2))
    return slot, since, verdict["source"]["evidence_id"]


def disputed(t, verdicts, stamp):
    """Recheck the displayed outcomes, including changes since the last worker run."""
    if not verdicts:
        return set()
    holds = {
        row["id"]: row
        for row in t.all("SELECT * FROM artifacts WHERE kind=? AND created_at<=?", [HOLD, stamp])
    }
    flagged = set()
    windows = []
    for slot, verdict in verdicts.items():
        hold = holds.get(key(HOLD, slot.id))
        if hold:
            _require(validate(slot, HOLD, hold).get("source"))
            flagged.add(slot)
        else:
            windows.append(_recheck(slot, verdict))
    for slot, ref in _witnesses(t, stamp, windows):
        if slot not in flagged and not _matches(t, slot, ref, verdicts[slot]):
            flagged.add(slot)
    return flagged


def conflict(t, slot, verdict, stamp):
    if not verdict or verdict["status"] != "verified":
        return None
    hold = record(t, slot, HOLD)
    if hold and hold["at"] <= stamp:
        return hold["source"]
    for _, ref in _witnesses(t, stamp, [_recheck(slot, verdict)]):
        if not _matches(t, slot, ref, verdict):
            return ref
    return None


def hold(t, slot, verdict, stamp):
    if prior := conflict(t, slot, verdict, stamp):
        if not record(t, slot, HOLD):
            put(t, slot, HOLD, stamp, dict(at=stamp, source=prior))
            t.insert(
                "alerts",
                id=key("weekly_hold", slot.id),
                level="review",
                created_at=stamp,
                title=f"{slot.project} 已核验的未来周资料出现冲突",
                detail=f"诊断题 {slot.id} 已停止计分，保留首份核验和后续不同的收据。",
            )
        return True
    return False


def verify(db, slot: Slot, feeds: Feeds, lease):
    """No call to the issuer. A missed or refused question still gets checked."""
    error = None
    data = None
    if not slot.verify_after <= db.clock() < slot.expires:
        return {"skipped": True, "reason": "不在未来周独立核对时间内"}
    try:
        collect(db, slot, feeds, verifying=True)
    except Conflict as exc:
        data = dict(status="review", outcome=None, source=None, reason=safe_error(exc))
    except (DataError, ConnectionError, OSError, json.JSONDecodeError) as exc:
        # An empty or unavailable retry cannot erase a retained valid receipt.
        # Without one, preserve the upstream retry and rate-limit behavior.
        error = exc
    with db.tx(write=True) as t:
        lease(t)
        at = db.now()
        if old := record(t, slot, VERIFY):
            return dict(slot=slot.id, status=old["status"], reused=True)
        if instant(at) >= slot.expires:
            return {"skipped": True, "reason": "核验窗口已结束，保留未决"}
        if data is None:
            data = _first(db, t, slot, at)
        if not data:
            raise error or DataError("没有完整覆盖观察周的有效官方目录")
        data["at"] = at
        read_label(db, t, slot, data)
        # Archive reads and lease checks can themselves cross a time boundary.
        lease(t)
        ready = db.now()
        _require(ready >= at)
        if instant(ready) >= slot.expires:
            return {"skipped": True, "reason": "核验期间已过截止时间，保留未决"}
        if ready > at and (other := conflict(t, slot, data, ready)):
            data = dict(
                status="review",
                outcome=None,
                source=data["source"],
                conflict=other,
                reason="核验期间出现不同的官方发行目录，暂停计分",
            )
        lease(t)
        at = db.now()
        _require(at >= ready)
        if instant(at) >= slot.expires:
            return {"skipped": True, "reason": "核验期间已过截止时间，保留未决"}
        data["at"] = at
        put(t, slot, VERIFY, at, data)
        if data["status"] == "review":
            t.insert(
                "alerts",
                id=key("weekly_hold", slot.id),
                level="review",
                title=f"{slot.project} 的未来周研究资料存在冲突",
                detail=f"诊断题 {slot.id}。{data['reason']}",
                created_at=at,
            )
    return dict(slot=slot.id, status=data["status"])
