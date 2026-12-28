"""Offline reconstruction for a public, versioned PyPI snapshot. No issuance or model calls."""

from __future__ import annotations

import argparse
import json
from bisect import bisect_left
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from . import backup, delivery_cohort, delivery_model, delivery_proof, metrics
from .common import Config, dumps, instant, iso, sha
from .db import InvalidLedger, Ledger
from .engines import Abstain

ARCHIVE_SHA256 = "cec284030b0a77d6cfb3ae70a620020014b1633870da637560838bcd5be5bffd"
START = datetime(2025, 12, 29, tzinfo=UTC)


def _historical(slot, records):
    # Never send post-origin releases to the statistical estimator. Test
    # membership in the later week only after both predictions have returned.
    stop = bisect_left(records, slot.opens)
    sample = dict(
        project=slot.project,
        logical_origin=iso(slot.opens),
        start=iso(slot.start),
        end=iso(slot.end),
        history_n=stop,
    )
    if not stop:
        return dict(**sample, status="uncovered", outcome=None)
    try:
        answer = delivery_model.predict(records[:stop], slot.opens)
    except Abstain as exc:
        answer = dict(status="refused", reason=str(exc), baseline=None, candidate=None)
    else:
        answer["status"] = "answered"
        info = answer["parameters"]
        n, y = info["windows"], info["hits"]
        m, z = info["matched_windows"], info["matched_hits"]
        base = Fraction(2 * y + 1, 2 * (n + 1))
        check = base + Fraction(
            n * z - y * m, (n + 1) * (m + delivery_model.DESIGN["penalty_weeks"])
        )
        if answer["candidate"] != float(check) or answer["baseline"] != float(base):
            raise InvalidLedger("历史再估计的有理数复算不一致")
    releases = bisect_left(records, slot.end) - bisect_left(records, slot.start)
    return dict(**sample, **answer, outcome=int(releases > 0))


def _summary(rows):
    eligible = [r for r in rows if r["outcome"] is not None]
    paired = [r for r in eligible if r["status"] == "answered"]
    out = dict(
        targets=len(rows),
        covered=len(eligible),
        paired=len(paired),
        refused=len(eligible) - len(paired),
        uncovered=len(rows) - len(eligible),
    )
    for arm in ("candidate", "baseline"):
        out[arm] = dict(
            service=metrics.score(
                (r[arm] if r[arm] is not None else 0.5, r["outcome"]) for r in eligible
            ),
            answered=metrics.score((r[arm], r["outcome"]) for r in paired),
        )
    out["clusters"] = {}
    for field in ("project", "start"):
        result = metrics.clustered_test(
            (
                (
                    r[field],
                    (r["baseline"] - r["outcome"]) ** 2 - (r["candidate"] - r["outcome"]) ** 2,
                )
                for r in paired
            ),
            min_gain=0,
        )
        out["clusters"][field] = {k: result[k] for k in ("gain", "events", "ci")}
    return out


def reconstruct(archive: Path):
    # A pinned archive excludes credentials, current production and any later edits.
    with TemporaryDirectory(prefix="week-history-") as tmp:
        db = Ledger(
            Config.model_construct(
                home=Path(tmp) / "history",
                database_url=None,
                provider="none",
                model_enabled=False,
                search_enabled=False,
                offline=True,
                daily_cny=0,
                monthly_cny=0,
            )
        )
        receipt = backup.restore(archive, db, expected_sha256=ARCHIVE_SHA256)
        if receipt["sha256"] != ARCHIVE_SHA256 or db.pg or db.integrity()["questions"]:
            raise InvalidLedger("只允许指定的无预测公开资料快照")
        registration = iso(START - timedelta(days=1))
        plan = delivery_cohort.design(registration)
        slots = delivery_cohort.slots(registration)
        sources = {}
        history = {}
        with db.tx() as t:
            for s in slots[: len(plan["projects"])]:
                entries = t.all(
                    """SELECT e.id AS evidence_id,e.digest,e.version,c.checked_at,c.source_date
                    FROM evidence e JOIN checks c ON c.evidence_id=e.id
                    WHERE e.url=? AND e.title=?""",
                    [s.rule.source, f"PyPI · {s.project} 正式发行"],
                )
                if len(entries) != 1:
                    raise InvalidLedger("快照中的版本不唯一")
                ref = entries[0]
                through = max(ref["checked_at"], ref["source_date"])
                rows = delivery_proof.archive(db, t, s, ref, through)
                history[s.project] = [instant(r["at"]) for r in rows]
                sources[s.project] = {**ref, "releases": len(rows)}
        if min(instant(r["checked_at"]) for r in sources.values()) < slots[-1].end + timedelta(
            days=2
        ):
            raise InvalidLedger("回放观察期尚未结束")
        samples = [_historical(s, history[s.project]) for s in slots]
        return dict(
            replay=True,
            official=False,
            production_eligible=False,
            can_claim=False,
            archive_sha256=ARCHIVE_SHA256,
            model_sha256=plan["model_sha256"],
            version=plan["method"],
            sources=sources,
            logical_start=iso(START),
            calendar_sha256=plan["calendar_sha256"],
            samples=samples,
            samples_sha256=sha(dumps(samples).encode()),
            summary=_summary(samples),
            by_project={
                p: _summary([r for r in samples if r["project"] == p]) for p in plan["projects"]
            },
            note="事后公开目录的滚动再估计。未还原各周当时的撤回、删除、补录和可见时钟。没有当时的语言模型或市场预测。",
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("archive", type=Path)
    choose = parser.add_mutually_exclusive_group(required=True)
    choose.add_argument("--output", type=Path)
    choose.add_argument("--verify", type=Path)
    args = parser.parse_args(argv)
    report = reconstruct(args.archive)
    if args.verify:
        if dumps(json.loads(args.verify.read_bytes())) != dumps(report):
            raise InvalidLedger("报告与原件重放不一致")
    else:
        with args.output.open("x", encoding="utf-8", newline="\n") as dest:
            dest.write(dumps(report) + "\n")
    summary = report["summary"]
    print(
        dumps(
            dict(
                replay=True,
                official=False,
                targets=summary["targets"],
                paired=summary["paired"],
                samples_sha256=report["samples_sha256"],
                refused=summary["refused"],
            )
        )
    )


if __name__ == "__main__":
    main()
