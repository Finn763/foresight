"""An independent prospective study of software availability in a future week.

Calendar membership never depends on model success or later release activity.
No study row is an official question, training example or authorization to deploy.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property, lru_cache
from pathlib import Path

from . import local
from .common import dumps, instant, iso, key, sha
from .db import InvalidLedger, Ledger, Tx
from .rules import Rule

ID = "delivery-week-1"
DAY = timedelta(days=1)
FRESH = timedelta(minutes=20)
ROUNDS = 24
INPUT = "delivery_input"
ISSUE = "delivery_issue"
VERIFY = "delivery_verify"
ASSESS = "delivery_assess"
ZERO_SYSTEM = (
    "独立估计给定软件项目在未来指定一周内至少发行一次的概率。"
    "只读这份规则，不检索。观察周以前是否发行不决定答案。"
    "返回 JSON，probability 为零到一的数值，reason 为一句中文，不引用市场或编造事实。"
)
ZERO_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["probability", "reason"],
    "properties": {"probability": {"type": "number"}, "reason": {"type": "string", "minLength": 1}},
}


@dataclass(frozen=True)
class Slot:
    project: str
    opens: datetime

    @cached_property
    def id(self):
        return key("week", ID, self.project, iso(self.opens))

    @property
    def cutoff(self):
        return self.opens + DAY

    @property
    def start(self):
        return self.opens + 8 * DAY

    @property
    def end(self):
        return self.opens + 15 * DAY

    @property
    def verify_after(self):
        return self.end + timedelta(hours=1)

    @property
    def expires(self):
        return self.end + 2 * DAY

    @property
    def rule(self):
        return Rule(
            subject=self.project,
            metric="stable_release",
            unit="次",
            measurement="event",
            source=f"https://pypi.org/pypi/{self.project}/json",
            window_start=self.start,
            window_end=self.end,
            timezone="UTC",
            event_id=self.id,
            operator="occurs",
            revision_policy="final",
            cancel_policy="review",
            claim=f"{self.project} 在 UTC {self.start.date()} 至 {self.end.date()}（不含）是否发布至少一个 PyPI 三段纯数字正式版本？",
            exceptions=(
                "按首份核验通过的完整目录中未撤回的 wheel 或源码包首次合格上传时间核对，不含预发行。"
                "此前是否发行不改变本周是否命中。缺件、冲突和延迟不判否。",
                "自观察周开始至结束后48小时内的有效目录如出现同周发行消失、首文件更换或回填，保留原始结论并暂停计分。",
            ),
        )

    @cached_property
    def rule_hash(self) -> str:
        return sha(dumps(self.rule.model_dump(mode="json")).encode())

    def calendar(self):
        return dict(
            id=self.id,
            project=self.project,
            opens_at=iso(self.opens),
            cutoff=iso(self.cutoff),
            start=iso(self.start),
            end=iso(self.end),
        )


def projects():
    from .discovery import EXTENSION

    names = tuple(sorted(a[5:] for a in EXTENSION if a.startswith("tech:") and a.count(":") == 1))
    if len(names) != 28 or len(set(names)) != 28:
        raise InvalidLedger("未来周诊断题单异常")
    return names


@lru_cache(maxsize=8)
def _calendar(first: datetime, names: tuple[str, ...]):
    return tuple(
        Slot(project, first + DAY * (r * 14 + n // 2))
        for r in range(ROUNDS)
        for n, project in enumerate(names)
    )


def slots(registered_at: str):
    first = instant(registered_at).replace(hour=0, minute=0, second=0, microsecond=0) + DAY
    return _calendar(first, projects())


@lru_cache(maxsize=8)
def _calendar_hash(items):
    return sha(dumps([{**s.calendar(), "rule_hash": s.rule_hash} for s in items]).encode())


def design(registered_at: str) -> dict:
    from . import delivery_model

    items = slots(registered_at)
    raw = Path(__file__).with_name("delivery_model.py").read_text(encoding="utf-8")
    return dict(
        id=ID,
        registered_at=registered_at,
        starts_at=iso(items[0].opens),
        test_at=iso(items[0].opens + 365 * DAY),
        projects=list(projects()),
        rounds=ROUNDS,
        targets=len(items),
        calendar_sha256=_calendar_hash(items),
        timing="two projects per UTC day in lexical order, repeat every 14 days; issue [O,O+1d), target [O+8d,O+15d)",
        truth="PyPI first qualifying file in the first complete study check [end+1h,end+48h); disagreements held",
        information="a fresh public receipt after O, statistical history strictly before O, zero shot sees only rule and cutoff",
        max_input_age_seconds=int(FRESH.total_seconds()),
        method=delivery_model.VERSION,
        parameters=delivery_model.DESIGN,
        model_sha256=sha(raw.encode()),
        zero_shot=dict(
            model=local.MODEL,
            sha256=local.MODEL_SHA,
            system=ZERO_SYSTEM,
            schema=ZERO_SCHEMA,
            temperature=0,
            max_tokens=180,
            attempts=1,
            paid=False,
        ),
        metric="Brier(reference) - Brier(candidate)",
        reference="baseline",
        other="zero_shot",
        fallback=0.5,
        minimum_lead_hours=168,
        unit="project and non-overlapping delivery week",
        assessment="all independently verified targets; 0.5 for missing service answers, separate actual-pair comparisons",
        sensitivity=["event", "day", "week", "weekday", "month", "project", "project_month"],
        scope="diagnostic only, no alpha allocation, no promotion or official score",
    )


def read(t: Tx, now: str):
    row = t.one("SELECT * FROM artifacts WHERE id=?", [ID])
    if not row:
        return None
    if (
        row["kind"] != "delivery_protocol"
        or row["created_at"] > now
        or row["detail"] != dumps(design(row["created_at"]))
    ):
        raise InvalidLedger("未来周实验的预登记、时钟或方法指纹不符")
    return json.loads(row["detail"])


def register(db: Ledger):
    """An explicit owner operation. Merely installing or reading never creates a cohort."""
    with db.tx(write=True) as t:
        stamp = db.now()
        prior = read(t, stamp)
        if prior:
            return dict(registered=False, plan=prior)
        plan = design(stamp)
        if db.now() >= plan["starts_at"]:
            raise ValueError("登记期间跨越 UTC 日界，请重新登记")
        t.insert("artifacts", id=ID, kind="delivery_protocol", detail=dumps(plan), created_at=stamp)
        return dict(registered=True, plan=plan)


def schedule(t: Tx, stamp: str, *, new: bool, online=True) -> None:
    from .jobs import enqueue

    plan = read(t, stamp)
    if not plan or stamp < plan["starts_at"]:
        return
    now = instant(stamp)
    active = {
        (r["kind"], r["payload"])
        for r in t.all(
            """SELECT kind,payload FROM jobs WHERE kind IN (?,?,?)
               AND (status IN ('queued','running','retry') OR (status='failed' AND due_at>?))""",
            [ISSUE, VERIFY, ASSESS, stamp],
        )
    }
    ready = {
        r["id"]
        for r in t.all(
            "SELECT id FROM artifacts WHERE kind IN (?,?,?) AND created_at<=?",
            [ISSUE, VERIFY, ASSESS, stamp],
        )
    }
    for slot in slots(plan["registered_at"]):
        if slot.opens > now:
            break
        if key(VERIFY, slot.id) in ready:
            from . import delivery_proof

            if now <= slot.expires + DAY:
                delivery_proof.hold(t, slot, record(t, slot, VERIFY), stamp)
            kind = ASSESS
        elif online and new and now < slot.cutoff:
            kind = ISSUE
        elif online and slot.verify_after <= now < slot.expires:
            kind = VERIFY
        else:
            continue
        payload = {"slot": slot.id}
        if (kind, dumps(payload)) in active or key(kind, slot.id) in ready:
            continue
        # A lost wake never changes the forecast deadline. Only retry within
        # the original interval. A committed record always wins on recovery.
        enqueue(t, kind=kind, payload=payload, token=f"{slot.id}:{stamp[:13]}", now=stamp)


def put(t: Tx, slot: Slot, kind: str, stamp: str, data: dict) -> dict:
    detail = dumps({"protocol": ID, "slot": slot.id, "rule_hash": slot.rule_hash, **data})
    t.insert("artifacts", id=key(kind, slot.id), kind=kind, created_at=stamp, detail=detail)
    return json.loads(detail)


def record(t: Tx, slot: Slot, kind: str):
    row = t.one("SELECT * FROM artifacts WHERE id=?", [key(kind, slot.id)])
    if not row:
        return None
    return validate(slot, kind, row)


def validate(slot: Slot, kind: str, row: dict) -> dict:
    data = json.loads(row["detail"])
    # A partial restore can contain a receipt without an assessment. Check the
    # protocol window here as well as when independently replaying the source.
    try:
        when = instant(row["created_at"])
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise InvalidLedger("未来周收据时间无效") from exc
    if (
        row["id"] != key(kind, slot.id)
        or row["kind"] != kind
        or row["created_at"] != iso(when)
        or (kind in (INPUT, ISSUE) and not slot.opens <= when < slot.cutoff)
        or (kind == VERIFY and not slot.verify_after <= when < slot.expires)
        or (kind == ASSESS and when < slot.verify_after)
        or not isinstance(data, dict)
        or data.get("slot") != slot.id
        or data.get("protocol") != ID
        or data.get("rule_hash") != slot.rule_hash
        or data.get("at") != row["created_at"]
    ):
        raise InvalidLedger("未来周实验留存记录与原问题不符")
    return data
