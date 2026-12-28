"""A prospectively selected PyPI peer's own release. No dependency or causal inference."""

from __future__ import annotations

import json
import re
from datetime import timedelta

from .common import dumps, instant, iso, key, sha
from .package_identity import project_at

DRIVER = "peer_release"
_PACKAGE = re.compile(r"[a-z0-9](?:[a-z0-9_.-]{0,62}[a-z0-9])?")
_STABLE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_DIGEST = re.compile("[0-9a-f]{64}")
_TYPES = ("sdist", "bdist_wheel")
_GRACE = timedelta(hours=1)


def _check(ok):
    if not ok:
        raise ValueError("inconsistent PyPI facts")


def _name(value):
    _check(isinstance(value, str) and value.isascii() and _PACKAGE.fullmatch(value.lower()))
    return re.sub("[-_.]+", "-", value.lower())


def _url(pkg):
    return f"https://pypi.org/pypi/{pkg}/json"


def title(pkg):
    _check(_PACKAGE.fullmatch(pkg))
    return f"观察期前半段，同类项目 {pkg} 在 PyPI 发布新的可下载、未撤回的三段式正式版本"


def _projection(rows, count, cutoff):
    """Only the fields in research.brief which can be reconstructed from a stable index."""
    _check(type(count) is int and count > 0 and len(rows) == min(count, 8))
    last = ""
    versions = set()
    for row in rows:
        at, version = row["at"], row["version"]
        _check(
            set(row) == {"at", "version"}
            and _STABLE.fullmatch(version)
            and version not in versions
            and last < at == iso(at)
            and instant(at) <= cutoff
        )
        last = at
        versions.add(version)
    return dict(
        at=last,
        version=rows[-1]["version"],
        count=count,
        projection_sha256=sha(dumps(rows).encode()),
    )


def _selection(study):
    rule = study.rule
    target = rule.subject
    cutoff = instant(study.cutoff)
    middle = rule.window_start + (rule.window_end - rule.window_start) / 2
    _check(
        study.question.get("domain", "tech") == "tech"
        and study.question["adapter"] == "tech:" + target
        and _PACKAGE.fullmatch(target)
        and rule.source == _url(target)
        and rule.metric == "stable_release"
        and rule.measurement == "event"
        and rule.operator == "occurs"
        and rule.revision_policy == "final"
        and rule.timezone == "UTC"
        and rule.unit == "次"
        and cutoff < middle
    )
    readings = study.readings
    (main,) = [eid for eid, who in readings if who == "specialist" and (eid, "agent") in readings]
    primary = readings[main, "agent"]
    _check(primary["name"] == f"{target} 正式发行")
    source = _projection(primary["rows"], primary["n"], cutoff)
    selected = {
        s["next"][5:]
        for s in study.plan
        if isinstance(s.get("next"), str)
        and s["next"].startswith("tech:")
        and _PACKAGE.fullmatch(s["next"][5:])
    }
    failed = {
        _name(s["source"][5:])
        for s in study.plan
        if s.get("action") == "unavailable"
        and isinstance(s.get("source"), str)
        and s["source"].startswith("tech:")
        and _PACKAGE.fullmatch(s["source"][5:])
    }
    peers = {}
    for pkg in selected:
        name = _name(pkg)
        if name == _name(target) or name in failed:
            continue
        matches = [
            (eid, data)
            for (eid, role), data in readings.items()
            if role == "agent" and data.get("name") == f"{pkg} 正式发行"
        ]
        if not matches:
            continue
        ((eid, data),) = matches
        _check(eid != main and name not in peers and (eid, "specialist") not in readings)
        peers[name] = (pkg, eid, data)
    # The database has no obligation to return JSON elements or reading rows in input order.
    pkg, eid, data = peers[min(peers)]
    baseline = _projection(data["rows"], data["n"], cutoff)
    _check(instant(baseline["at"]) < rule.window_start)
    return pkg, dict(evidence_ids=[eid], **baseline), source, middle


def option(study) -> str | None:
    """Return exactly one issuer-controlled condition using the study's actual reads."""
    try:
        return title(_selection(study)[0])
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError):
        return None


def bind(spec, study):
    spec["spec_version"] = "driver-v2"
    try:
        pkg, baseline, primary, middle = _selection(study)
    except (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError):
        spec["missing"].append("peer_release_binding")
        return
    spec.update(
        adapter="tech:" + pkg,
        entity_id=pkg,
        selection="first_normalized_selected_and_read_project",
        condition_title=title(pkg),
        source=_url(pkg),
        primary_projection=primary,
        baseline=baseline,
        metric="pypi_peer_stable_release",
        operator="exists",
        unit="次",
        window_start=iso(study.rule.window_start),
        window_end=iso(middle),
        bounds="[)",
        timezone="UTC",
        timestamp="upload_time_iso_8601",
        identity="project,version,first_upload,sha256",
        versions=_STABLE.pattern,
        types=list(_TYPES),
        yanked=False,
        require_first_hit_after_freeze=True,
        revision_policy="unchanged_history",
        absence_policy="complete_project_index",
        earliest_verification_at=iso(middle),
        negative_at=iso(middle + _GRACE),
    )


def _unique(pairs):
    result = dict(pairs)
    _check(len(result) == len(pairs))
    return result


def _file(pkg, version, item, through):
    """Validate the public PyPI file record. Never follow its download URL."""
    filename = item["filename"]
    _check(isinstance(filename, str))
    kind = item["packagetype"]
    digest = item["digests"]["sha256"]
    project, sep, suffix = filename.rpartition("-" + version)
    _check(
        kind in _TYPES
        and sep
        and _name(project) == _name(pkg)
        and item.get("version", version) == version
        and _name(item.get("package", pkg)) == _name(pkg)
        and re.fullmatch(r"[A-Za-z0-9._+-]+", filename)
        and (
            suffix in (".tar.gz", ".zip")
            if kind == "sdist"
            else re.fullmatch(r"-(?:[0-9][\w.]*-)?[\w.]+-[\w.]+-[\w.]+\.whl", suffix)
        )
        and re.fullmatch(
            r"https://files\.pythonhosted\.org/packages/(?:[A-Za-z0-9_-]+/)*" + re.escape(filename),
            item["url"],
        )
        and type(item["size"]) is int
        and item["size"] > 0
        and type(item["yanked"]) is bool
        and (item["yanked"] or item.get("yanked_reason") in (None, ""))
        and _DIGEST.fullmatch(digest)
    )
    raw = item["upload_time_iso_8601"]
    _check(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", raw))
    at = instant(raw)
    _check(at <= through)
    if "upload_time" in item:
        _check(item["upload_time"] == at.strftime("%Y-%m-%dT%H:%M:%S"))
    return dict(
        package=pkg,
        version=version,
        at=iso(at),
        filename=filename,
        url=item["url"],
        size=item["size"],
        packagetype=kind,
        sha256=digest,
        yanked=item["yanked"],
    )


def _directory(response, pkg):
    # A duplicate JSON key could hide an earlier upload, a withdrawal or a whole version.
    data = json.loads(response.data.decode("utf-8-sig"), object_pairs_hook=_unique)
    info, releases = data["info"], data["releases"]
    serial = data.get("last_serial")
    _check(
        _name(info["name"]) == _name(pkg)
        and isinstance(releases, dict)
        and releases
        and (serial is None or type(serial) is int and serial > 0)
        and not any(data.get(k) for k in ("next", "partial", "truncated", "has_more"))
        and data.get("complete", True) is True
    )
    files, seen, names, versions = [], set(), set(), set()
    for version, assets in releases.items():
        _check(isinstance(assets, list) and version and version == version.strip())
        if not _STABLE.fullmatch(version):
            # A pre-release cannot be counted as a new stable build by renaming it.
            for item in assets:
                digest = item.get("digests", {}).get("sha256")
                if digest:
                    _check(digest not in seen)
                    seen.add(digest)
            continue
        identity = tuple(part.lstrip("0") or "0" for part in version.split("."))
        _check(assets and identity not in versions)
        versions.add(identity)
        for item in assets:
            file = _file(pkg, version, item, response.server_at)
            _check(file["sha256"] not in seen and file["filename"] not in names)
            seen.add(file["sha256"])
            names.add(file["filename"])
            files.append(file)
    _check(files)
    latest = info.get("version")
    if latest is not None or "urls" in data:
        _check(latest in releases and releases[latest])
        if "urls" in data:
            # Ignore descriptions and download counters. Check both copies independently,
            # including a current preview when it is offered as proof of index coverage.
            def projected(items):
                _check(isinstance(items, list))
                return sorted(dumps(_file(pkg, latest, item, response.server_at)) for item in items)

            _check(projected(data["urls"]) == projected(releases[latest]))
        if "yanked" in info:
            _check(info["yanked"] is all(a["yanked"] is True for a in releases[latest]))
            _check(info["yanked"] or info.get("yanked_reason") in (None, ""))
    return dict(
        package=pkg,
        last_serial=serial,
        current_version=latest,
        current_files_checked="urls" in data,
        files=sorted(files, key=lambda f: (f["at"], f["filename"])),
    )


def _first_files(directory, spec):
    """A later wheel for an existing version cannot start a new release clock."""
    first, usable = {}, {}
    for file in directory["files"]:
        version = file["version"]
        first.setdefault(version, file)
        if file["yanked"]:
            _check(not spec["window_start"] <= file["at"] < spec["window_end"])
            continue
        usable.setdefault(version, file)
    _check(usable and len({f["at"] for f in usable.values()}) == len(usable))
    for version, file in usable.items():
        _check(first[version]["at"] == file["at"])
    return usable


def _stable(rows, doc):
    """Check the entire retained facts-v1 index, including the prefix outside brief()."""
    _check(isinstance(rows, list) and rows and doc["published_at"] == rows[-1]["at"])
    last, versions, seen = "", set(), set()
    for row in rows:
        version, at, digest = row["version"], row["at"], row["sha256"]
        _check(
            set(row) == {"at", "version", "sha256"}
            and _STABLE.fullmatch(version)
            and version not in versions
            and _DIGEST.fullmatch(digest)
            and digest not in seen
            and last < at == iso(at)
            and at <= doc["fetched_at"]
        )
        versions.add(version)
        seen.add(digest)
        last = at
    return rows


def _signature(doc):
    """PyPI facts have no external citations. Bind their identity to the archive digest."""
    attributes = {k: doc[k] for k in ("title", "summary", "url", "source", "published_at")}
    attributes.update(metadata={"parser": "facts-v1"}, cites=[])
    metadata = json.loads(doc["metadata"])
    if "verification" in metadata:
        attributes["metadata"]["verification"] = metadata["verification"]
    signature = sha(dumps([attributes, doc["digest"], "official", "facts", "structured"]).encode())
    _check(
        doc["source"] == "pypi.org"
        and doc["trust"] == "official"
        and doc["retention"] == "facts"
        and doc["isolation"] == "structured"
        and metadata["parser"] == "facts-v1"
        and metadata["signature"] == signature
        and doc["id"] == key("src", doc["url"], doc["version"], signature)
    )
    return signature


def _anchor(db, eid, pkg, projection, cutoff, *, started=None):
    from .hypothesis_review import _document

    doc, rows = _document(db, eid, _url(pkg), instant(cutoff))
    _check(doc["title"] == f"PyPI · {pkg} 正式发行")
    signature = _signature(doc)
    with db.tx() as t:
        receipt = t.one(
            """SELECT checked_at,source_date FROM checks WHERE evidence_id=? AND snapshot=?
               AND checked_at<=? ORDER BY checked_at DESC LIMIT 1""",
            [eid, signature, cutoff],
        )
    _check(
        receipt
        and doc["fetched_at"] <= receipt["checked_at"]
        and (not started or started <= receipt["checked_at"])
        and receipt["source_date"]
        and doc["published_at"] <= receipt["source_date"] <= receipt["checked_at"]
        and instant(receipt["checked_at"]) - instant(receipt["source_date"])
        <= timedelta(minutes=15)
    )
    _stable(rows, doc)
    brief = [dict(at=r["at"], version=r["version"]) for r in rows[-8:]]
    _check(_projection(brief, len(rows), instant(cutoff)) == projection)
    return rows


def _archive_title(pkg):
    return f"PyPI · {pkg} 同类项目正式发行核验"


def archived_files(doc: dict, check: dict, directory: dict, stamp: str) -> dict[str, dict]:
    """Reopen a complete peer snapshot as file facts, without using its hypothesis.

    The caller reads the immutable object via EvidenceStore. A project's own
    contract uses its first eligible file per version, independently of the
    peer driver's different time window and the driver's conclusion.
    """
    try:
        pkg = directory["package"]
        _check(_PACKAGE.fullmatch(pkg))
        through = check["source_date"]
        checked = check["checked_at"]
        _check(
            check["snapshot"] == _signature(doc)
            and check["evidence_id"] == doc["id"]
            and check["id"] == key("check", doc["id"], checked)
            and doc["title"] == _archive_title(pkg)
            and doc["url"] == _url(pkg)
            and doc["digest"] == sha(dumps(directory).encode())
            and through == doc["published_at"] == iso(through)
            and through <= doc["available_at"] == doc["fetched_at"] <= checked <= stamp
            and instant(checked) - instant(through) <= timedelta(minutes=15)
            and set(directory)
            == {"package", "last_serial", "current_version", "current_files_checked", "files"}
        )
        serial, version = directory["last_serial"], directory["current_version"]
        _check(serial is None or type(serial) is int and serial > 0)
        _check(version is None or isinstance(version, str) and version)
        _check(type(directory["current_files_checked"]) is bool)
        _check(not directory["current_files_checked"] or version is not None)
        files = directory["files"]
        _check(isinstance(files, list) and files)
        names, digests, versions, first = set(), set(), {}, {}
        prior = ("", "")
        for file in files:
            v = file["version"]
            _check(_STABLE.fullmatch(v))
            number = tuple(part.lstrip("0") or "0" for part in v.split("."))
            _check(versions.setdefault(number, v) == v)
            item = dict(file, digests={"sha256": file["sha256"]}, upload_time_iso_8601=file["at"])
            _check(_file(pkg, v, item, instant(through)) == file)
            order = (file["at"], file["filename"])
            _check(
                prior < order and file["filename"] not in names and file["sha256"] not in digests
            )
            prior = order
            names.add(file["filename"])
            digests.add(file["sha256"])
            if not file["yanked"]:
                first.setdefault(v, file)
        if version and _STABLE.fullmatch(version):
            _check(version in versions.values())
        _check(len({r["at"] for r in first.values()}) == len(first))
        return first
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise ValueError("无法复验同类项目的完整发行目录与回执") from None


def archived_rows(doc: dict, check: dict, directory: dict, stamp: str) -> list[dict]:
    first = archived_files(doc, check, directory, stamp)
    return [{k: file[k] for k in ("at", "version", "sha256")} for file in first.values()]


def _history(db, spec, response, directory, current, baseline):
    """Reject deletions, relabelling, backfills and disagreement with an earlier complete index."""
    from .evidence import EvidenceStore

    pkg = spec["entity_id"]
    pattern = _url(_name(pkg).replace("-", "%"))
    stamp = iso(response.fetched_at)
    with db.tx() as t:
        previous = t.all(
            """SELECT e.*,MAX(c.source_date) AS through_at FROM evidence e
               JOIN checks c ON c.evidence_id=e.id
               WHERE lower(e.url) LIKE ? AND (e.title LIKE ? OR e.title LIKE ?)
               AND c.checked_at<=? AND e.fetched_at<=c.checked_at
               AND (c.source_date IS NULL OR c.source_date<=?)
               AND e.trust='official' AND e.isolation='structured' AND e.retention='facts'
               GROUP BY e.id""",
            [pattern, "PyPI · % 正式发行", _archive_title("%"), stamp, stamp],
        )
    store = EvidenceStore(db)
    recent = {f["filename"]: f for f in directory["files"]}
    hits = {v for v, f in current.items() if spec["window_start"] <= f["at"] < spec["window_end"]}
    old = {r["version"] for r in baseline}
    _check(old == {v for v, f in current.items() if f["at"] <= spec["cutoff"]})
    for doc in previous:
        if project_at(doc["url"]) != _name(pkg):
            continue
        alias = doc["url"].split("/")[-2]
        stable = doc["title"] == f"PyPI · {alias} 正式发行"
        if not stable and doc["title"] != _archive_title(alias):
            continue
        _signature(doc)
        data = json.loads(store.body(doc))
        if stable:
            rows = _stable(data, doc)
        else:
            _check(data["package"] == alias)
            # Compare files in the requested project's spelling, leaving the
            # immutable URL and bytes used by each earlier study unchanged.
            if alias != pkg:
                data = {
                    **data,
                    "package": pkg,
                    "files": [dict(f, package=pkg) for f in data["files"]],
                }
            _check(all(recent.get(f["filename"]) == f for f in data["files"]))
            if data["last_serial"] is not None:
                _check(directory["last_serial"] >= data["last_serial"])
                if data["last_serial"] == directory["last_serial"]:
                    _check(data == directory)
            rows = list(_first_files(data, spec).values())
        for r in rows:
            actual = current.get(r["version"])
            _check(actual and all(actual[k] == r[k] for k in ("at", "sha256")))
        if doc["through_at"] and doc["through_at"] >= spec["negative_at"]:
            _check(hits <= {r["version"] for r in rows})


def _summary(facts):
    return f"同类项目 {facts['package']} 的正式发行目录，核验记录摘要 {sha(dumps(facts).encode())}"


def verify(db, feeds, row, rule):
    from .hypothesis_review import _document, _require, _Uncertain

    spec = row["spec"]
    pkg = spec["entity_id"]
    frozen = row["created_at"]
    _require(spec["cutoff"] <= frozen < spec["window_end"], "登记时已过同类项目核验窗口")
    (primary,) = spec["primary_evidence_ids"]
    (peer,) = spec["baseline"]["evidence_ids"]
    target = _anchor(db, primary, rule.subject, spec["primary_projection"], spec["cutoff"])
    projection = {k: v for k, v in spec["baseline"].items() if k != "evidence_ids"}
    baseline = _anchor(db, peer, pkg, projection, spec["cutoff"], started=row["started_at"])

    response = feeds.request(spec["source"])
    clock = response.server_at
    _require(response.url == spec["source"], "同类项目官方目录地址不符")
    end = instant(spec["window_end"])
    retry = db.clock() + timedelta(hours=6) if db.clock() < end + timedelta(days=2) else None
    if (
        not clock
        or not end <= clock <= response.fetched_at <= db.clock()
        or (response.fetched_at - clock > timedelta(minutes=15))
    ):
        raise _Uncertain("同类项目官方目录缺少覆盖前半段的可信响应时间", retry)
    try:
        directory = _directory(response, pkg)
        target_hashes = {r["sha256"] for r in target}
        _check(
            target_hashes.isdisjoint(
                f["sha256"] for f in directory["files"] if f["at"] > spec["cutoff"]
            )
        )
        current = _first_files(directory, spec)
        _history(db, spec, response, directory, current, baseline)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        # Never wait for a conflicting file, withdrawal or earlier release to disappear.
        raise _Uncertain("同类项目发行目录不完整，或文件身份、撤回状态与历史记录存在冲突") from None
    event = next(
        (f for f in current.values() if spec["window_start"] <= f["at"] < spec["window_end"]),
        None,
    )
    right = next((f["at"] for f in current.values() if f["at"] >= spec["window_end"]), None)
    if event:
        _require(frozen < event["at"], "同类项目已在冻结前或冻结时发布")
        reason = f"同类项目 {pkg} 的 {event['version']} 首次上传于 {event['at']}"
    else:
        if iso(clock) < spec["negative_at"]:
            raise _Uncertain("等待同类项目目录在前半段结束后完成收录", instant(spec["negative_at"]))
        if right is None and not (directory["last_serial"] and directory["current_files_checked"]):
            raise _Uncertain("未见中点后发行，目录缺少可交叉核对的序列号或当前文件清单", retry)
        reason = f"同类项目 {pkg} 截至 {iso(clock)} 的完整目录未见前半段新正式版"
    facts = dict(
        metric=spec["metric"],
        package=pkg,
        window_start=spec["window_start"],
        window_end=spec["window_end"],
        frozen_at=frozen,
        coverage_start=min(f["at"] for f in current.values()),
        coverage_end=iso(clock),
        first_at_or_after_end=right,
        last_serial=directory["last_serial"],
        current_files_checked=directory["current_files_checked"],
        checked_at=iso(response.fetched_at),
        versions=len(current),
        file_count=len(directory["files"]),
        directory_sha256=sha(dumps(directory).encode()),
        event=event,
    )
    # Keep a separate projection at the same official URL. Never replace the subject's feed.
    doc = feeds.facts(
        response,
        title=_archive_title(pkg),
        summary=_summary(facts),
        payload=directory,
        published_at=clock,
    )
    saved, retained = _document(
        db, doc["id"], spec["source"], response.fetched_at, checked=response.fetched_at
    )
    _signature(saved)
    _check(
        saved["title"] == _archive_title(pkg)
        and saved["summary"] == _summary(facts)
        and saved["digest"] == facts["directory_sha256"]
        and retained == directory
    )
    return event is not None, reason, facts, [saved["id"]]


def observed(spec, facts, met, refs, stamp):
    """Apply the same time, identity and evidence bounds on issue and as-of replay."""
    snapshot, primary, peer = refs
    start, end = spec["window_start"], spec["window_end"]
    _check(
        type(met) is bool
        and facts["metric"] == spec["metric"]
        and facts["package"] == spec["entity_id"]
        and (facts["window_start"], facts["window_end"]) == (start, end)
        and spec["cutoff"] <= facts["frozen_at"] < end
        and facts["coverage_start"] <= spec["baseline"]["at"] < start
        and facts["file_count"] >= facts["versions"] >= spec["baseline"]["count"]
        and snapshot["digest"] == facts["directory_sha256"]
        and snapshot["url"] == peer["url"] == spec["source"]
        and snapshot["id"] not in (primary["id"], peer["id"])
        and snapshot["published_at"] == snapshot["source_date"] == facts["coverage_end"]
        and end <= facts["coverage_end"] <= snapshot["fetched_at"]
        and snapshot["fetched_at"] == snapshot["checked_at"] == facts["checked_at"] <= stamp
        and instant(facts["checked_at"]) - instant(facts["coverage_end"]) <= timedelta(minutes=15)
        and [primary["id"]] == spec["primary_evidence_ids"]
        and primary["url"] == _url(spec["target_adapter"][5:])
        and primary["published_at"] == spec["primary_projection"]["at"]
        and [peer["id"]] == spec["baseline"]["evidence_ids"]
        and peer["published_at"] == spec["baseline"]["at"]
        and all(
            r["published_at"] <= r["source_date"] <= r["checked_at"] <= spec["cutoff"]
            for r in (primary, peer)
        )
    )
    event = facts["event"]
    if event is None:
        _check(not met and spec["negative_at"] <= facts["coverage_end"])
        right = facts["first_at_or_after_end"]
        if right is None:
            _check(
                type(facts["last_serial"]) is int
                and facts["last_serial"] > 0
                and facts["current_files_checked"] is True
            )
        else:
            _check(end <= right <= facts["coverage_end"])
        return
    _check(
        met
        and event["package"] == spec["entity_id"]
        and _STABLE.fullmatch(event["version"])
        and event["yanked"] is False
        and start <= event["at"] < end
        and facts["frozen_at"] < event["at"]
        and facts["versions"] > spec["baseline"]["count"]
    )
    item = dict(event, digests={"sha256": event["sha256"]}, upload_time_iso_8601=event["at"])
    _check(_file(spec["entity_id"], event["version"], item, instant(end)) == event)


def audit(t, hid, data, stamp):
    """The transaction can authenticate the retained digest and its receipt without fetching."""
    from .evidence import readable

    binding = t.one(
        """SELECT h.question_id,h.research_id,b.id AS freeze_id,q.rule_hash,b.frozen_at
           FROM hypotheses h JOIN freezes b ON b.research_id=h.research_id
           JOIN questions q ON q.id=h.question_id WHERE h.id=?""",
        [hid],
    )
    facts = data["observations"]
    _check(
        data["driver"] == DRIVER
        and data["attribution"]["scope"] == "driver_only"
        and binding["frozen_at"] == facts["frozen_at"]
        and all(
            data[k] == binding[k] for k in ("question_id", "research_id", "freeze_id", "rule_hash")
        )
    )
    for i, ref in enumerate(data["evidence"]):
        doc = readable(t, ref["id"], instant(stamp), strict=True)
        _check(
            all(
                doc[k] == ref[k] for k in ("url", "digest", "published_at", "version", "fetched_at")
            )
        )
        _check(
            t.one(
                """SELECT id FROM checks WHERE evidence_id=? AND checked_at=?
               AND source_date=? AND snapshot=?""",
                [doc["id"], ref["checked_at"], ref["source_date"], _signature(doc)],
            )
        )
        if i == 0:
            _check(
                doc["title"] == _archive_title(facts["package"])
                and doc["summary"] == _summary(facts)
            )
