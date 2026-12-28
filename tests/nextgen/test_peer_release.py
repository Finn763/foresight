"""Offline issuer, sealed readings, and real SQLite receipts for the PyPI peer driver."""

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from itertools import product
from types import SimpleNamespace

import pytest
from test_driver_contracts import prepare, seal
from test_hypothesis_review import DAY, HOUR, START, Official, TemporaryConfig, register, status

from predictor.nextgen import contracts, driver_contracts, hypothesis_review, peer_release, research
from predictor.nextgen.common import dumps, iso, key, sha
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore


@pytest.fixture
def db(tmp_path):
    ledger = Ledger(
        TemporaryConfig.model_construct(home=tmp_path, offline=True, provider="none"),
        clock=lambda: START,
    )
    assert ledger.init() and not ledger.pg
    return ledger


def url(pkg):
    return f"https://pypi.org/pypi/{pkg}/json"


def asset(pkg, version, at, key, *, wheel=False, yanked=False):
    suffix = "-py3-none-any.whl" if wheel else ".tar.gz"
    filename = f"{pkg}-{version}{suffix}"
    return dict(
        filename=filename,
        url="https://files.pythonhosted.org/packages/ab/cd/" + filename,
        digests=dict(sha256=sha(key.encode())),
        size=457,
        packagetype="bdist_wheel" if wheel else "sdist",
        yanked=yanked,
        upload_time_iso_8601=iso(at),
    )


def listing(pkg, n=2):
    releases = {}
    for i in range(1, n + 1):
        version = f"1.0.{i}"
        releases[version] = [asset(pkg, version, START - (n + 1 - i) * DAY, pkg + version)]
    return dict(info=dict(name=pkg), releases=releases)


def study_for(db, peers=("vllm",), *, count=2):
    feeds = Official(db)
    for pkg in ("transformers", *peers):
        feeds.responses[url(pkg)] = listing(pkg, count)
    main = feeds.fetch("tech:transformers")
    others = [feeds.fetch("tech:" + pkg) for pkg in peers]
    study = prepare(db, feeds, main, others, days=10)
    feeds.calls.clear()
    return study, feeds


def issue(db, *, peers=("vllm",), defect=None, count=2):
    study, feeds = study_for(db, peers, count=count)
    choices = research.drivers(study)
    assert choices["peer_release"] == peer_release.option(study)
    assert "dependency" not in choices
    yes, no = seal(db, study, "peer_release", defect=defect)
    return study, feeds, yes, no


def test_choice_is_sealed_before_observation_and_independent_of_row_order(db, monkeypatch):
    study, feeds = study_for(db, ("vllm", "torch"))
    study.plan.append(dict(next="document:previews", rationale="do not copy this"))
    before = deepcopy(study)
    monkeypatch.setattr(db, "tx", lambda *a, **kw: pytest.fail("selection accessed storage"))
    title = peer_release.option(study)
    assert "torch" in title and "依赖" not in title and "vllm" not in title
    spec = driver_contracts.build_spec(study, "peer_release")
    assert study == before and not feeds.calls
    assert spec["complete"] and spec["condition_title"] == title
    assert spec["adapter"] == "tech:torch" and spec["source"] == url("torch")
    assert spec["baseline"]["evidence_ids"] == [study.ids[-1]]
    assert spec["earliest_verification_at"] == iso(study.rule.window_start + 5 * DAY)
    assert "do not copy" not in dumps(spec)
    study.plan.reverse()
    study.readings = dict(reversed(study.readings.items()))
    assert driver_contracts.build_spec(study, "peer_release") == spec
    inverse = driver_contracts.build_spec(study, "peer_release", inverse=True)
    assert inverse["inverse"] is True and inverse["spec_sha256"] != spec["spec_sha256"]
    study.plan.append(dict(action="unavailable", source="tech:torch"))
    assert "vllm" in peer_release.option(study)


@pytest.mark.parametrize(
    "problem",
    [
        "unread",
        "unselected",
        "unavailable",
        "wrong_title",
        "future",
        "ambiguous",
        "preview",
        "wrong_target",
        "foreign_domain",
        "wrong_rule",
        "old_window",
    ],
)
def test_no_option_for_unsupported_or_unidentified_readings(db, problem):
    study, _ = study_for(db)
    key = study.ids[-1], "agent"
    peer = study.readings[key]
    if problem == "unread":
        del study.readings[key]
    elif problem == "unselected":
        study.plan.clear()
    elif problem == "unavailable":
        study.plan.append(dict(action="unavailable", source="tech:vllm"))
    elif problem == "wrong_title":
        peer["name"] = "torch 正式发行"
    elif problem == "future":
        peer["rows"][-1]["at"] = iso(START + HOUR)
    elif problem == "ambiguous":
        study.readings["extra", "agent"] = deepcopy(peer)
    elif problem == "preview":
        peer["name"] = "PyPI · vllm 预发行"
    elif problem == "wrong_target":
        study.plan = [dict(next="tech:transformers")]
    elif problem == "foreign_domain":
        study.question["adapter"] = "supply:bis"
    elif problem == "wrong_rule":
        study.rule = study.rule.model_copy(update={"source": url("vllm")})
    else:
        study.cutoff = study.rule.window_end
    assert peer_release.option(study) is None
    assert not driver_contracts.build_spec(study, "peer_release")["complete"]


def test_official_hit_and_opposite_replay_without_target_or_second_peer(db):
    study, feeds, yes, no = issue(db, peers=("vllm", "torch"), count=10)
    start = study.rule.window_start
    middle = start + 5 * DAY
    db.clock = lambda: middle - timedelta(microseconds=1)
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    waiting = status(db, yes)
    assert waiting["retry_at"] == iso(middle) and not feeds.calls
    data = feeds.responses[url("torch")]
    data["info"]["name"] = "Torch"
    data["releases"]["2.0.0"] = [
        asset("torch", "2.0.0", start + HOUR, "sdist"),
        asset("torch", "2.0.0", start, "wheel", wheel=True),
    ]
    db.clock = lambda: middle
    outcome = hypothesis_review.review(db, feeds=feeds, limit=1)
    assert outcome["supported"] + outcome["refuted"] == 1
    assert hypothesis_review.review(db, feeds=feeds)["written"] == 1
    assert feeds.calls == [(url("torch"), None)]
    assert status(db, yes, middle - timedelta(microseconds=1)) == waiting
    result = status(db, yes)
    opposite = status(db, no)
    assert (result["status"], opposite["status"]) == ("supported", "refuted")
    assert result["attribution"] == dict(scope="driver_only", condition_met=True)
    assert result["evidence"] == opposite["evidence"]
    assert set(result["evidence_ids"]) >= {study.ids[0], study.ids[-1]}
    assert study.ids[1] not in result["evidence_ids"]
    event = result["observations"]["event"]
    assert event["version"] == "2.0.0" and event["at"] == iso(start)
    assert event["sha256"] == sha(b"wheel") and event["yanked"] is False
    doc = EvidenceStore(db).read(result["evidence_ids"][0], as_of=db.clock(), strict=True)
    assert doc["url"] == url("torch") and "torch-2.0.0" in doc["content"]
    assert hypothesis_review.review(db, feeds=feeds)["checked"] == 0
    assert db.integrity()["scores"] == 0


def complete(data):
    latest = list(data["releases"])[-1]
    data["info"].update(version=latest, yanked=False)
    data.update(last_serial=100, urls=deepcopy(data["releases"][latest]))


@pytest.mark.parametrize("case", ["unchanged", "middle", "old_wheel", "preview", "post_window"])
def test_negative_requires_a_mature_cross_checked_index(db, case):
    study, feeds, yes, no = issue(db)
    middle = study.rule.window_start + 5 * DAY
    data = feeds.responses[url("vllm")]
    if case in ("middle", "post_window"):
        at = middle if case == "middle" else middle + timedelta(minutes=5)
        data["releases"]["2.0.0"] = [asset("vllm", "2.0.0", at, case)]
    else:
        if case == "old_wheel":
            data["releases"]["1.0.2"].append(
                asset("vllm", "1.0.2", middle - HOUR, case, wheel=True)
            )
        if case == "preview":
            data["releases"]["2.0.0rc1"] = [asset("vllm", "2.0.0rc1", middle - HOUR, case)]
        complete(data)
    db.clock = lambda: middle + HOUR - timedelta(microseconds=1)
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["retry_at"] == iso(middle + HOUR)
    db.clock = lambda: middle + HOUR
    assert hypothesis_review.review(db, feeds=feeds)["refuted"] == 1
    result = status(db, yes)
    assert result["status"] == "refuted" and status(db, no)["status"] == "supported"
    assert result["observations"]["event"] is None
    assert result["observations"]["coverage_end"] == iso(middle + HOUR)
    assert result["attribution"]["condition_met"] is False
    assert feeds.calls == [(url("vllm"), None)] * 2


@pytest.mark.parametrize(
    "defect",
    [
        "name",
        "size",
        "negative_size",
        "sha",
        "old_digest",
        "target_digest",
        "alias_version",
        "filename",
        "version",
        "url",
        "type",
        "http",
        "query",
        "credentials",
        "yanked",
        "reason",
        "no_flag",
        "yanked_first",
        "future",
        "naive",
        "alternate_time",
        "duplicate_filename",
        "duplicate_hash",
        "duplicate_key",
        "changed_baseline",
        "missing_prefix",
        "backfill",
        "missing_files",
        "empty_version",
        "partial",
        "urls",
        "serial",
        "no_right_boundary",
        "broken_archive",
    ],
)
def test_incomplete_or_conflicting_directory_never_proves_either_direction(db, defect):
    study, feeds, yes, no = issue(db, count=10)
    start = study.rule.window_start
    db.clock = lambda: start + 6 * DAY
    data = feeds.responses[url("vllm")]
    releases = data["releases"]
    hit = asset("vllm", "2.0.0", start + HOUR, "event")
    releases["2.0.0"] = [hit]
    if defect == "name":
        data["info"]["name"] = "transformers"
    elif defect == "size":
        hit["size"] = True
    elif defect == "negative_size":
        hit["size"] = -1
    elif defect == "sha":
        hit["digests"]["sha256"] = "x" * 64
    elif defect == "old_digest":
        hit["digests"] = releases["1.0.1"][0]["digests"]
    elif defect == "target_digest":
        hit["digests"] = feeds.responses[url("transformers")]["releases"]["1.0.1"][0]["digests"]
    elif defect == "alias_version":
        releases["01.0.1"] = [asset("vllm", "01.0.1", start, "alias")]
    elif defect == "filename":
        hit.update(asset("other", "2.0.0", start + HOUR, "other"))
    elif defect == "version":
        hit.update(asset("vllm", "2.0.1", start + HOUR, "other"))
    elif defect == "url":
        hit["url"] = hit["url"].replace("files.pythonhosted.org", "files.invalid")
    elif defect == "type":
        hit["packagetype"] = "bdist_wheel"
    elif defect == "http":
        hit["url"] = hit["url"].replace("https:", "http:")
    elif defect == "query":
        hit["url"] += "?a=b"
    elif defect == "credentials":
        hit["url"] = hit["url"].replace("https://", "https://user@")
    elif defect == "yanked":
        hit["yanked"] = True
    elif defect == "reason":
        hit["yanked_reason"] = "withdrawn"
    elif defect == "no_flag":
        del hit["yanked"]
    elif defect == "yanked_first":
        releases["2.0.0"].append(
            asset("vllm", "2.0.0", start, "withdrawn", wheel=True, yanked=True)
        )
    elif defect == "future":
        hit["upload_time_iso_8601"] = iso(db.clock() + HOUR)
    elif defect == "naive":
        hit["upload_time_iso_8601"] = "2026-12-18T11:00:00"
    elif defect == "alternate_time":
        hit["upload_time"] = "2025-12-18T11:00:00"
    elif defect == "duplicate_filename":
        releases["2.0.0"].append(asset("vllm", "2.0.0", start, "other"))
    elif defect == "duplicate_hash":
        releases["2.0.0"].append(asset("vllm", "2.0.0", start, "event", wheel=True))
    elif defect == "duplicate_key":
        feeds.responses[url("vllm")] = (
            dumps(data).replace('"releases":', '"releases":{},"releases":').encode()
        )
    elif defect == "changed_baseline":
        releases["1.0.1"][0]["digests"]["sha256"] = "a" * 64
    elif defect == "missing_prefix":
        del releases["1.0.1"]
    elif defect == "backfill":
        releases["0.2.0"] = [asset("vllm", "0.2.0", START - 11 * DAY, "old")]
    elif defect == "missing_files":
        data["releases"] = {}
    elif defect == "empty_version":
        releases["2.0.1"] = []
    elif defect == "partial":
        data["truncated"] = True
    elif defect == "urls":
        complete(data)
        data["urls"][0]["size"] += 1
    elif defect == "serial":
        data["last_serial"] = False
    elif defect == "no_right_boundary":
        del releases["2.0.0"]
    elif defect == "broken_archive":
        original = feeds.facts

        def disagree(*args, **kwargs):
            kwargs["payload"] = {}
            return original(*args, **kwargs)

        feeds.facts = disagree
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    for hid in (yes, no):
        result = status(db, hid)
        assert result["status"] == "uncertain" and result["attribution"]["condition_met"] is None
        assert result["evidence_ids"] == []


@pytest.mark.parametrize(
    "defect", ["hash", "forged", "inverse", "stripped", "reads_sha256", "null"]
)
def test_bad_seal_cannot_downgrade_to_a_legacy_rule(db, defect):
    _, feeds, yes, no = issue(db, defect=defect)
    db.clock = lambda: START + 8 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    assert not feeds.calls and status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


@pytest.mark.parametrize("defect", ["primary", "peer", "count", "object", "alias", "wrong_url"])
def test_both_archives_must_match_the_frozen_projection_before_request(db, defect):
    study, feeds = study_for(db, count=10)
    main, peer = study.ids
    if defect == "object":
        from predictor.nextgen.evidence import object_path

        with db.tx() as t:
            digest = t.scalar("SELECT digest FROM evidence WHERE id=?", [peer])
        object_path(db.home, digest).write_bytes(b"[]")
    elif defect == "count":
        study.readings[peer, "agent"]["n"] = 9
    elif defect in ("primary", "peer"):
        doc = main if defect == "primary" else peer
        study.readings[doc, "agent"]["rows"][0]["version"] = "1.0.0"
    elif defect == "wrong_url":
        study.plan.append(dict(next="tech:torch"))
        study.readings[peer, "agent"]["name"] = "torch 正式发行"
    elif defect == "alias":
        study.plan.append(dict(next="tech:vllm"))
        study.readings[main, "agent"]["name"] = "vllm 正式发行"
        assert peer_release.option(study) is None
        return
    yes, no = seal(db, study, "peer_release")
    db.clock = lambda: START + 8 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    assert not feeds.calls and status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


@pytest.mark.parametrize("defect", ["stale", "future", "no_date", "early", "url", "fetched_future"])
def test_response_clock_and_endpoint_bind_the_measurement(db, defect):
    study, feeds, yes, no = issue(db)
    start = study.rule.window_start
    db.clock = lambda: start + 5 * DAY
    feeds.responses[url("vllm")]["releases"]["2.0.0"] = [asset("vllm", "2.0.0", start, "new")]
    response = feeds.request(url("vllm"))
    if defect == "stale":
        db.clock = lambda: start + 6 * DAY
        response = replace(response, fetched_at=db.clock())
    elif defect == "future":
        response = replace(response, server_at=db.clock() + timedelta(seconds=1))
    elif defect == "no_date":
        response = replace(response, server_at=None)
    elif defect == "early":
        response = replace(response, server_at=db.clock() - timedelta(seconds=1))
    elif defect == "url":
        response = replace(response, url=url("transformers"))
    elif defect == "fetched_future":
        response = replace(response, fetched_at=db.clock() + timedelta(seconds=1))
    feeds.request = lambda *a, **k: response
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["evidence_ids"] == status(db, no)["evidence_ids"] == []


@pytest.mark.parametrize("case", ["gone", "revision", "pre_freeze", "late_insertion"])
def test_first_release_cannot_be_replaced_or_selected_after_the_fact(db, case):
    study, feeds = study_for(db)
    start = study.rule.window_start
    if case == "pre_freeze":
        db.clock = lambda: start + timedelta(minutes=1)
    yes, no = seal(db, study, "peer_release")
    releases = feeds.responses[url("vllm")]["releases"]
    if case == "late_insertion":
        db.clock = lambda: start + 5 * DAY + HOUR
        feeds.fetch("tech:vllm")
    releases["2.0.0"] = [asset("vllm", "2.0.0", start, "early")]
    if case in ("gone", "revision"):
        db.clock = lambda: start + HOUR
        feeds.fetch("tech:vllm")
        if case == "gone":
            del releases["2.0.0"]
        else:
            releases["2.0.0"] = [asset("vllm", "2.0.0", start + HOUR, "other")]
    releases["2.1.0"] = [asset("vllm", "2.1.0", start + DAY, "later")]
    db.clock = lambda: start + 6 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


@pytest.mark.parametrize("driver", ["dependency", "peer_release"])
def test_legacy_never_borrows_the_new_rule(db, driver):
    feeds = Official(db)
    for pkg in ("transformers", "vllm"):
        feeds.responses[url(pkg)] = listing(pkg)
    primary = feeds.fetch("tech:transformers")
    other = feeds.fetch("tech:vllm")
    title = (
        "在观察期前半段，另一款已查阅的依赖包发布正式版"
        if driver == "dependency"
        else peer_release.title("vllm")
    )
    yes, no = register(
        db, contracts.propose(primary, now=START), driver, prior=[other], title=title
    )
    feeds.calls.clear()
    db.clock = lambda: START + 10 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"
    assert not feeds.calls


def test_dependency_spec_still_has_the_original_unresolvable_fields(db):
    study, _ = study_for(db)
    legacy = dict(
        spec_version="driver-v1",
        driver_id="dependency",
        inverse=False,
        question_id=study.question["id"],
        rule_hash=study.question["rule_hash"],
        target_adapter="tech:transformers",
        cutoff=iso(START),
        missing=["dependency_evidence", "dependency_identity"],
        earliest_verification_at=None,
        primary_evidence_ids=[study.ids[0]],
        complete=False,
    )
    legacy["spec_sha256"] = sha(dumps(legacy).encode())
    assert driver_contracts.build_spec(study, "dependency") == legacy


@pytest.mark.parametrize("edit", ["file", "clock", "digest", "wrong_archive", "question"])
def test_as_of_reader_rechecks_receipts_and_observation_commitment(db, edit):
    study, feeds, yes, _ = issue(db)
    start = study.rule.window_start
    db.clock = lambda: start + 6 * DAY
    feeds.responses[url("vllm")]["releases"]["2.0.0"] = [asset("vllm", "2.0.0", start, "new")]
    assert hypothesis_review.review(db, feeds=feeds)["supported"] == 1
    valid = status(db, yes)
    forged = deepcopy(valid)
    if edit == "file":
        forged["observations"]["event"]["size"] += 1
    elif edit == "clock":
        forged["evidence"][-1]["checked_at"] = iso(START - HOUR)
    elif edit == "digest":
        forged["evidence"][-1]["digest"] = "0" * 64
    elif edit == "wrong_archive":
        forged["evidence_ids"][0] = forged["evidence"][0]["id"] = "src_missing"
    else:
        forged["question_id"] = "different"
    db.clock = lambda: start + 7 * DAY
    with db.tx(write=True) as t:
        t.insert(
            "artifacts",
            id=key("hv", yes) + "." + db.now(),
            kind=hypothesis_review.KIND,
            created_at=db.now(),
            detail=dumps(forged),
        )
    assert status(db, yes) is None
    assert status(db, yes, start + 6 * DAY) == valid


def test_withdrawal_cannot_disappear_on_automatic_retry(db):
    study, feeds, yes, no = issue(db)
    start = study.rule.window_start
    files = [asset("vllm", "2.0.0", start + HOUR, "withdrawn", yanked=True)]
    feeds.responses[url("vllm")]["releases"]["2.0.0"] = files
    db.clock = lambda: start + 6 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    files[0]["yanked"] = False
    db.clock = lambda: start + 7 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["checked"] == 0
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


def test_transient_clock_gap_can_be_rechecked(db):
    study, feeds, yes, no = issue(db)
    start = study.rule.window_start
    files = [asset("vllm", "2.0.0", start + HOUR, "new")]
    feeds.responses[url("vllm")]["releases"]["2.0.0"] = files
    db.clock = lambda: start + 5 * DAY
    original = feeds.request
    feeds.request = lambda u: replace(original(u), server_at=db.clock() - timedelta(seconds=1))
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    feeds.request = original
    db.clock = lambda: start + 6 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["supported"] == 1
    assert status(db, yes)["status"] == "supported" and status(db, no)["status"] == "refuted"


def test_actual_research_to_freeze_to_review_with_offline_model_and_http(db):
    from predictor.nextgen import events, forecasting

    feeds = Official(db)
    main = listing("transformers", 40)
    for i, files in enumerate(main["releases"].values()):
        files[0]["upload_time_iso_8601"] = iso(START - (39 - i) * 7 * DAY - DAY)
    feeds.responses[url("transformers")] = main
    feeds.responses[url("vllm")] = listing("vllm", 12)
    primary = feeds.fetch("tech:transformers")
    proposal = contracts.propose(primary, now=START, days=10)
    question, rule, _ = events.question(db, proposal.enroll(db))
    study = research.Study(question, rule, START, "离线研究测试")

    def ask(purpose, prompt, request, **options):
        if purpose == "zero_shot":
            return dict(probability=0.45, reason="未来发行日期不确定")
        if purpose == "plan":
            action = "tech:vllm" if request["round"] == 1 else "finish"
            assert action in request["options"]
            return dict(
                next=action, question="同类发行频率", unknown="发行时机", rationale="对比近期发行"
            )
        assert purpose == "synthesis"
        assert request["evidence"]["B"]["name"] == "vllm 正式发行"
        assert request["candidate_drivers"]["peer_release"] == peer_release.title("vllm")
        assert "dependency" not in request["candidate_drivers"]
        return dict(
            driver="peer_release",
            h=0.4,
            yes_if_h=0.6,
            yes_other=0.5,
            unknown="不同项目发行节奏",
            support_id="B",
            support="vllm 最近版本为 1.0.12",
            against_id="A",
            against="transformers 最近版本为 1.0.40",
            prior_check="uncertain",
            check_id="A",
            check_reason="首轮",
            data_quality="usable",
            reason="时间间隔只用于条件推演",
        )

    client = SimpleNamespace(enabled=True, model="offline-fixture", calls=[], ask=ask)
    research.investigate(db, study, primary, client=client, feeds=feeds)
    assert study.decision == "forecast" and len(study.hypotheses) == 2
    assert all(h["scenario"]["driver_spec"]["complete"] for h in study.hypotheses)
    frozen = forecasting.freeze(db, study, "peer-fixture")
    assert frozen["strict_blind"] and frozen["decision"] == "forecast"
    with db.tx() as t:
        yes = t.scalar("SELECT id FROM hypotheses WHERE title=?", [peer_release.title("vllm")])
    feeds.calls.clear()
    start = rule.window_start
    feeds.responses[url("vllm")]["releases"]["2.0.0"] = [asset("vllm", "2.0.0", start, "new")]
    db.clock = lambda: start + 6 * DAY
    before = db.integrity()
    assert hypothesis_review.review(db, feeds=feeds)["supported"] == 1
    assert status(db, yes)["status"] == "supported"
    assert feeds.calls == [(url("vllm"), None)]
    after = db.integrity()
    for table in set(before) - {"artifacts", "evidence", "checks", "citations"}:
        assert after[table] == before[table]


def test_conflict_is_shared_across_separate_batches(db):
    study, feeds, yes, no = issue(db)
    start = study.rule.window_start
    files = [asset("vllm", "2.0.0", start, "conflict", yanked=True)]
    feeds.responses[url("vllm")]["releases"]["2.0.0"] = files
    db.clock = lambda: start + 5 * DAY
    assert hypothesis_review.review(db, feeds=feeds, limit=1)["uncertain"] == 1
    files[0]["yanked"] = False
    db.clock = lambda: start + 6 * DAY
    assert hypothesis_review.review(db, feeds=feeds, limit=1)["uncertain"] == 1
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"
    assert len(feeds.calls) == 1


_FIVE_DAYS_US = 5 * 24 * 3600 * 1_000_000
_EDGES = [-1, 0, 1, _FIVE_DAYS_US - 1, _FIVE_DAYS_US, _FIVE_DAYS_US + 1]


@pytest.mark.parametrize("sdist_us,wheel_us", list(product(_EDGES, repeat=2)))
def test_independent_integer_boundary_oracle(db, sdist_us, wheel_us):
    # Assign the expected label directly from the wire fixture in integer microseconds.
    # This oracle never consults the driver spec or its classification/selection helpers.
    first_us = min(sdist_us, wheel_us)
    expected = 0 <= first_us < _FIVE_DAYS_US
    start = START + timedelta(minutes=1)
    _, feeds, yes, no = issue(db)
    data = feeds.responses[url("vllm")]
    data["releases"]["2.0.0"] = [
        asset("vllm", "2.0.0", start + timedelta(microseconds=wheel_us), "wheel", wheel=True),
        asset("vllm", "2.0.0", start + timedelta(microseconds=sdist_us), "source"),
    ]
    complete(data)
    db.clock = lambda: start + 6 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 0
    result = status(db, yes)
    assert result["attribution"]["condition_met"] is expected
    assert result["status"] == ("supported" if expected else "refuted")
    assert status(db, no)["status"] == ("refuted" if expected else "supported")
    if expected:
        assert result["observations"]["event"]["at"] == iso(
            start + timedelta(microseconds=first_us)
        )


def test_normalized_name_cannot_make_target_its_own_peer(db):
    feeds = Official(db)
    for pkg in ("same_pkg", "same.pkg"):
        feeds.responses[url(pkg)] = listing(pkg)
    study = prepare(db, feeds, feeds.fetch("tech:same_pkg"), [feeds.fetch("tech:same.pkg")])
    assert peer_release.option(study) is None
    assert set(research.drivers(study)) == {"preview"}
    assert not driver_contracts.build_spec(study, peer_release.DRIVER)["complete"]


def test_unreadable_metadata_is_not_an_independent_completeness_witness(db):
    study, feeds, yes, no = issue(db)
    data = feeds.responses[url("vllm")]
    data["releases"]["2.0.0rc1"] = [dict(yanked=False)]
    complete(data)
    db.clock = lambda: study.rule.window_start + 6 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["uncertain"] == 2
    assert status(db, yes)["status"] == status(db, no)["status"] == "uncertain"


def test_current_file_crosscheck_uses_structured_facts_only(db):
    study, feeds, yes, _ = issue(db)
    data = feeds.responses[url("vllm")]
    complete(data)
    data["urls"][0]["comment_text"] = "untrusted extra text"
    db.clock = lambda: study.rule.window_start + 6 * DAY
    assert hypothesis_review.review(db, feeds=feeds)["refuted"] == 1
    result = status(db, yes)
    assert result["status"] == "refuted" and "untrusted" not in dumps(result)
