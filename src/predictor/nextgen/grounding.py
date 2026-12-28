"""Keep model commentary separate from observations, including for earlier signed studies."""

from __future__ import annotations

import json
import math
import re
import statistics
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from itertools import batched
from operator import ge, gt, le, lt

from .common import dumps, iso, sha
from .db import InvalidLedger, Ledger, Tx

_LEGACY_VERSION = "source-facts-1"
VERSION = "source-facts-2"
ISSUES = {
    "numeric_order": "模型描述的数值大小关系与引用的观测不符。",
    "version_not_in_reading": "模型提及的版本未在引用的发行记录中出现。",
    "no_projection": "未找到该引文对应的原始读取记录，不能把模型描述当作事实。",
    "repeated_fact": "两条引文指向同一项观测，不能重复作为正反证据。",
    "history_subset": "早期研究示例只覆盖最近连续时段，数量少于统计基线。不得按示例频率解释整段历史。",
    "history_count_mismatch": "历史对照数量与封存输入中的样本口径不一致，请核对。",
}
_VERSION = re.compile(r"(?<![.\d])v?(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?)(?![.\d])", re.I)
_ORDER = {"高于": gt, "大于": gt, "低于": lt, "小于": lt, "不低于": ge, "不高于": le}
_NUMBER = r"(-?\d+(?:\.\d+)?)"
_COMPARISON = re.compile(
    r"(?<![\d.\-])" + _NUMBER + r"\s*(不?[高低]于|[大小]于)\s*"
    r"(?:\d{4}-\d\d(?:-\d\d)?\s*)?(?:的|前周|上月|上期|同期)?\s*" + _NUMBER + r"(?![\d.\-])"
)


def _numeric(value):
    try:
        n = Decimal(str(value))
    except InvalidOperation:
        return None
    return n if n.is_finite() else None


def same_claim(left: str, right: str) -> bool:
    def normalized(value):
        # Preserve the decimal point, the sign and mathematical operators.
        return (
            re.sub(r"[\s。！？，、,!?]+", "", unicodedata.normalize("NFKC", value))
            .casefold()
            .rstrip(".")
        )

    return normalized(left) == normalized(right)


def diagnostics(result, primary):
    """Flag explicit contradictions without inventing a different numerical opinion."""
    reason = result["reason"]
    difference = result["yes_if_h"] - result["yes_other"]
    if (difference < 0 and re.search(r"(?:提高|提升|增加|上调|boost|increase)", reason, re.I)) or (
        difference > 0 and re.search(r"(?:降低|下调|减少|减小|decrease|reduce)", reason, re.I)
    ):
        yield "模型文字方向与条件概率差可能不一致，以留存数值为准。"
    reference = primary["reference_class"]
    stated = re.search(r"(?:基准率|基率|base.rate)\s*(?:为|是|=|:|：|is)?\s*(0\.\d+)", reason, re.I)
    if stated and abs(float(stated[1]) - reference["base_rate"]) > 0.005:
        yield "模型引用的基准率与实际输入不符，不能据此解释研究概率。"
    counts = primary["contrasts"]
    total = counts["hit_count"] + counts["miss_count"]
    for side in ("support", "against"):
        cited = re.search(r"(\d+)\s*(?:例|次)中\s*(\d+)\s*(?:例|次)(未)?命中", result[side])
        if (
            result[side + "_id"] == "A"
            and cited
            and (
                int(cited[1]) != total
                or int(cited[2]) != counts["miss_count" if cited[3] else "hit_count"]
            )
        ):
            yield "模型引用的历史命中数与读取案例不符，展示按冻结输入复核的次数。"
            break


def _check(text, rows):
    """Narrow flags, never proof that the rest of a model's prose is valid."""
    versions = {
        match.group(1) for row in rows if (match := _VERSION.fullmatch(str(row.get("version", ""))))
    }
    if versions and set(_VERSION.findall(text)) - versions:
        yield "version_not_in_reading"
    values = {_numeric(row["value"]) for row in rows if "value" in row}
    for match in _COMPARISON.finditer(text):
        a, op, b = match.groups()
        if re.match(r"\s*(?:为假|不成立|错误)", text[match.end() :]):
            continue
        x, y = _numeric(a), _numeric(b)
        if x in values and y in values and x is not None and y is not None and not _ORDER[op](x, y):
            yield "numeric_order"


def _when(row):
    return str(row.get("period") or row.get("end") or row.get("at") or "")[:10]


def _observation(src, rows):
    """Use rows in the exact projection order. Never infer frequency or causal impact."""
    name = src.get("name") or "已读资料"
    if not rows:
        return None
    last = rows[-1]
    recent = f"{name}（{_when(last)}）"
    if "version" in last:
        return f"{recent}，读取记录的末条版本为 {last['version']}。"
    if "leader" in last and "entry" in last:
        return f"{recent}，首位 Rmax 为 {last['leader']}，第 500 位为 {last['entry']}。"
    if "low_bp" in last and "high_bp" in last:
        return f"{recent}，指引区间为 {last['low_bp']} 至 {last['high_bp']} 个基点。"
    if _numeric(last.get("value")) is not None:
        previous = rows[-2] if len(rows) > 1 else {}
        x, y = _numeric(last["value"]), _numeric(previous.get("value"))
        from .sources import SERIES

        units = {title: unit for title, unit, _, _ in SERIES.values()}
        units.update(
            {
                "美国地下天然气库存": "Bcf",
                "美国原油日均进口量（含战略储备进口）": "千桶/日",
                "TOP500 上榜系统 HPL Rmax 总和": "EFlop/s",
            }
        )
        unit = last.get("unit") or src.get("reference_class", {}).get("unit") or units.get(name)
        suffix = " " + unit if unit else ""
        if y is not None:
            comparison = "高于" if x > y else "低于" if x < y else "等于"
            return f"{recent}为 {x}{suffix}，{comparison}前一条记录（{_when(previous)}）的 {y}{suffix}。"
        return f"{recent}为 {x}{suffix}。"
    return f"{name}的末条记录日期为 {_when(last)}。" if _when(last) else None


def _monthly_cases(source):
    # This text is the machine-generated comparison rule in existing sealed
    # BLS readings. It identifies counts of releases rather than changes of changes.
    return (
        source.get("name") in ("美国季调非农就业月增减", "美国季调 CPI-U 环比")
        and source.get("contrasts", {}).get("rule")
        == "逐月用同版首发增减与冻结阈值直接比较，缺失月份不计入分母"
    )


def _cases(source, stance, *, monthly=False):
    contrast = source.get("contrasts") or {}
    hit = contrast.get("hit_count")
    miss = contrast.get("miss_count")
    if not all(type(n) is int and n >= 0 for n in (hit, miss)):
        return None
    positive = stance == "support"
    n, word = (hit, "命中") if positive else (miss, "未命中")
    result = f"本轮提供的历史对照共 {hit + miss} 例，其中 {n} 例{word}。"
    if monthly:
        result = f"逐月核对 {hit + miss} 个首发值，其中 {n} 个月{word}。"
        transitions = source.get("reference_class", {}).get("valid_transitions")
        if type(transitions) is int and transitions > 0:
            result += f"统计基线另用 {transitions} 对相邻月份重放变化。"
    examples = contrast.get("hit_examples" if positive else "miss_examples") or []
    if examples:
        case = examples[-1]
        if "interval_days" in case:
            result += f"例如截至 {case['date']} 的间隔约为 {case['interval_days']:.4f} 天。"
        elif "rebased" in case:
            date = str(case.get("end_utc") or case.get("period") or "")[:10]
            result += f"例如将 {date} 的历史变动应用于当前水平，得到 {case['rebased']}。"
        elif "actual_bp" in case:
            result += f"例如 {case['period']} 的实际值为 {case['actual_bp']} 个基点。"
        elif "start" in case and "end" in case:
            result += f"例如 {case['start']} 至 {case['end']}（不含）的窗口。"
    return result


def project(notes: list[dict], materials: dict[str, dict], *, version=VERSION) -> dict:
    """Use only the model's choice of sources and sides, never adopt its numbers or prose."""
    if version not in (_LEGACY_VERSION, VERSION):
        raise InvalidLedger("未知的引文复核版本")
    issues, claims = set(), []
    for note in notes:
        eid, stance = note["evidence_id"], note["stance"]
        source = materials.get(eid)
        if not source:
            issues.add("no_projection")
            continue
        rows = source.get("rows") or []
        issues.update(_check(note["statement"], rows))
        prior = source.get("reference_class", {})
        examples = source.get("contrasts", {})
        monthly = version != _LEGACY_VERSION and _monthly_cases(source)
        if (
            prior.get("method") == "historical_change_replay"
            and prior.get("valid_transitions")
            and examples
        ):
            expected = prior.get("sample") if monthly else prior["valid_transitions"]
            total = examples.get("hit_count", 0) + examples.get("miss_count", 0)
            if expected != total:
                if version == _LEGACY_VERSION or (type(expected) is int and total < expected):
                    issues.add("history_subset")
                else:
                    issues.add("history_count_mismatch")
        description = _cases(source, stance, monthly=monthly)
        kind = "historical_cases" if description else "observations"
        description = description or _observation(source, rows)
        if not description:
            issues.add("no_projection")
            continue
        if any(same_claim(c["statement"], description) for c in claims):
            issues.add("repeated_fact")
            continue
        claims.append(dict(evidence_id=eid, stance=stance, statement=description, kind=kind))
    return dict(version=version, claims=claims, issues=sorted(issues))


def price_note(text, method, probability, parameters) -> dict | None:
    """Correct only a known legacy wording and an exactly reproducible study."""
    if (
        not text
        or not text.startswith("按逐期方差损失选择波动衰减，分块抽取同一根行情的标准化收益与极值。")
        or method not in ("filtered_block_bootstrap@2.4.0", "filtered_block_bootstrap@2.3.1")
    ):
        return None
    from .engines import price_rationale

    try:
        params = json.loads(parameters)
        ending = f"共 {params['draws']} 个样本，命中 {params['hits']} 个，两端各加半个样本作平滑。"
        _, matched, suffix = text.partition(ending)
        if not matched:
            return None
        explanation = price_rationale(params, probability)
    except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
        return None
    return dict(
        text=explanation + suffix,
        reason="按同轮封存参数区分模拟路径和历史收益的平滑权重。保留原始说明与概率。",
    )


def _duration_counts(group):
    from .engines import duration_ticks

    model, official = group["specialist"], group["official"]
    p = json.loads(model["parameters"])
    size = p["at_risk"]
    if (
        json.loads(official["parameters"])["strategy"] != "identity"
        or not model["method"].startswith("kaplan_meier@")
        or p["time_unit"] != "days"
        or not re.fullmatch("[0-9a-f]{64}", p["history_sha256"])
        or p["censored"] != 0
        or p["competing"] != 0
        or type(size) is not int
        or not (3 <= size <= p["events"] == p["n_obs"])
        or p["boundary_mass_each"] != 0.5
    ):
        return None
    hits = round(size * p["incidence"])
    probability = (hits + 0.5) / (size + 1)
    if (
        not 0 <= hits <= size
        or not math.isclose(hits / size, p["incidence"], abs_tol=1e-12, rel_tol=0)
        or not math.isclose(probability, model["probability"], abs_tol=1e-12, rel_tol=0)
        or model["probability"] != official["probability"]
    ):
        return None
    age = duration_ticks(p["age_steps"])
    end = age + duration_ticks(p["horizon_steps"])
    identity = (model["method"], p["history_sha256"], p["n_obs"], end)
    return identity, age, hits, size


def duration_change(previous: dict, current: dict) -> str | None:
    """Explain waiting alone only when both published probabilities can be reconstructed."""
    try:
        left, right = _duration_counts(previous), _duration_counts(current)
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
        return None
    if not left or not right:
        return None
    first, start, yes, n = left
    second, now, yes_now, remaining = right
    if (
        first != second
        or not 0 <= start < now < first[-1]
        or n <= remaining
        or n - remaining != yes - yes_now
    ):
        return None
    return (
        f"历史间隔和窗口终点未变。等待时间从 {start / 3600000000:.2f} 小时增至 "
        f"{now / 3600000000:.2f} 小时，{n - remaining} 个较短间隔不再可比。"
        f"在剩余时间内命中的比例从 {yes}/{n} 变为 {yes_now}/{remaining}，再按原规则平滑。"
    )


def explanation(parameters: dict, probability: float, driver: str) -> str:
    scenario = parameters.get("scenarios") or {}
    if not driver or not all(k in scenario for k in ("h", "yes_if_h", "yes_other")):
        return "模型解释缺少可核对的情景参数，仅保留研究概率。"
    others = len(parameters.get("opinions", [])) - 1
    review = f"另含 {others} 份独立复核，按等权平均。" if others > 0 else ""
    return (
        f"研究臂 {probability:.2%}。模型假设「{driver}」成立的概率为 {scenario['h']:.2%}。"
        f"若成立，目标概率为 {scenario['yes_if_h']:.2%}，否则为 {scenario['yes_other']:.2%}。"
        + review
        + "这是条件推演，因果关系未经证实。"
    )


def _verified_materials(t: Tx, ids):
    grouped = defaultdict(dict)
    for chunk in batched(ids, 400):
        placeholders = ",".join("?" for _ in chunk)
        for row in t.all(
            f"""SELECT i.research_id,i.evidence_id,i.payload,i.consumer
             FROM readings i JOIN evidence e ON e.id=i.evidence_id
             JOIN research r ON r.id=i.research_id
             WHERE i.consumer IN ('agent','driver') AND e.isolation IN ('structured','screened')
             AND (r.strict_blind=0 OR e.isolation='structured')
             AND e.retention<>'metadata' AND e.available_at<=r.cutoff AND e.fetched_at<=r.cutoff
             AND i.research_id IN ({placeholders}) ORDER BY i.consumer""",
            chunk,
        ):
            grouped[row["research_id"]].setdefault(row["evidence_id"], json.loads(row["payload"]))
    return grouped


def projections(t: Tx, studies: list[dict], *, verify=False) -> dict:
    notes = {}
    for study in studies:
        record = study["record"]
        selected = record.get("model_notes", {}).get("citations") or [
            c for c in record.get("claims", []) if c["stance"] in ("support", "against")
        ]
        if selected:
            notes[study["id"]] = selected
    readings = _verified_materials(t, notes)
    results = {sid: project(items, readings[sid]) for sid, items in notes.items()}
    if verify:
        for study in studies:
            sid = study["id"]
            original = study["record"].get("grounding")
            if not original:
                continue
            if not isinstance(original, dict) or sid not in results:
                raise InvalidLedger("留存观测投影缺少对应读取记录")
            version = original.get("version")
            sealed = (
                results[sid]
                if version == VERSION
                else project(notes[sid], readings[sid], version=version)
            )
            if dumps(original) != dumps(sealed):
                raise InvalidLedger("留存观测投影无法从同轮读取记录复算")
    return results


def _calls(t: Tx, ids):
    """Read only the receipts explicitly referenced by a study, within the same snapshot."""
    calls = {}
    for chunk in batched(sorted(ids), 350):
        labels = ",".join("?" for _ in chunk)
        for row in t.all(
            f"""SELECT id,purpose,question_id,model,request_json,response_json,created_at
            FROM local_calls WHERE id IN ({labels}) UNION ALL
            SELECT c.id,c.purpose,c.question_id,c.model,c.request_json,c.response_json,c.created_at
            FROM model_calls c JOIN receipts r ON c.expense_id=r.expense_id
            WHERE c.id IN ({labels}) AND r.status='metered'""",
            (*chunk, *chunk),
        ):
            if row["id"] in calls:
                raise InvalidLedger("两份模型收据使用同一调用编号")
            calls[row["id"]] = row
    return calls


def _delivered(study, calls, readings):
    """Verify synthesis and any per-call delivery manifests without re-querying the model."""
    from .models import _market

    record = study["record"]
    observed = {
        c["id"]: c
        for c in record.get("calls", [])
        if c.get("id")
        and c["purpose"] in ("plan", "synthesis", "independent_review", "counterexample")
    }
    deliveries = record.get("deliveries", [])
    declared = {d["call_id"]: d for d in deliveries}
    current = record.get("material_version") == "observations-3"
    if "deliveries" in record and (
        len(declared) != len(deliveries)
        or set(declared)
        != {k for k, c in observed.items() if current or c["purpose"] != "counterexample"}
    ):
        return None
    params = json.loads(study["parameters"])
    primary = []
    opinions = {}
    for cid, info in observed.items():
        receipt = calls.get(cid)
        if (
            not receipt
            or receipt["question_id"] != study["question_id"]
            or receipt["model"] != info["model"]
            or receipt["purpose"] != info["purpose"]
            or not study["started_at"] <= receipt["created_at"] <= study["finished_at"]
        ):
            return None
        request = json.loads(receipt["request_json"])
        response = json.loads(receipt["response_json"])
        system, message = request["messages"]
        payload = json.loads(message["content"])
        if (
            system["role"] != "system"
            or message["role"] != "user"
            or request["model"] != receipt["model"]
            or not isinstance(response, dict)
            or "error" in response
            or _market(message["content"])
        ):
            return None
        if cid in declared:
            actual = payload.get("evidence", payload.get("available", payload.get("data", {})))
            labels = declared[cid]["materials"]
            if current and (
                declared[cid]["as_of"] != payload["as_of"]
                or not study["started_at"]
                <= payload["as_of"]
                <= min(study["cutoff"], receipt["created_at"])
            ):
                return None
            if declared[cid]["purpose"] != receipt["purpose"] or labels.keys() != actual.keys():
                return None
            for label, value in labels.items():
                projection = actual[label]
                if (
                    not value["ids"]
                    or value["sha256"] != sha(dumps(projection).encode())
                    or any(
                        eid not in readings
                        or not all(readings[eid].get(k) == v for k, v in projection.items())
                        for eid in value["ids"]
                    )
                ):
                    return None
        if receipt["purpose"] in ("synthesis", "independent_review"):
            if payload["as_of"] != study["cutoff"] or receipt["created_at"] < study["cutoff"]:
                return None
            if receipt["purpose"] == "synthesis":
                primary.append(payload)
            h, yes, other = (response[k] for k in ("h", "yes_if_h", "yes_other"))
            if any(type(p) not in (int, float) or not 0 <= p <= 1 for p in (h, yes, other)):
                return None
            opinions[receipt["model"]] = h * yes + (1 - h) * other
    if len(primary) != 1 or primary[0]["evidence"].keys() != params["labels"].keys():
        return None
    for label, eid in params["labels"].items():
        supplied = primary[0]["evidence"][label]
        if eid not in readings or not all(readings[eid].get(k) == v for k, v in supplied.items()):
            return None
    if (
        not opinions
        or len(opinions) != len(params["models"])
        or [opinions[k] for k in params["models"]] != params["opinions"]
        or not math.isclose(
            statistics.mean(opinions.values()), study["probability"], rel_tol=0, abs_tol=1e-12
        )
    ):
        return None
    return len(observed)


CLOCK_NOTES = {
    "prompt_early": "该次请求标注的时间早于部分材料的获取时间。材料在调用完成及最终截止前已取得。",
    "late": "材料与模型回执或最终信息截止的先后顺序不符，需复核。",
    "unconfirmed": "无法核实该次请求的材料时钟。",
}


def _request_clock(study, info, receipt, sources, declared):
    if (
        receipt["question_id"] != study["question_id"]
        or receipt["purpose"] != info["purpose"]
        or receipt["model"] != info["model"]
        or not study["started_at"] <= receipt["created_at"] <= study["finished_at"]
    ):
        raise ValueError("unmatched receipt")
    req = json.loads(receipt["request_json"])
    payload = json.loads(req["messages"][1]["content"])
    materials = payload.get("available") or payload.get("evidence") or payload.get("data")
    if not materials:
        raise ValueError("missing materials")
    current = study["record"].get("material_version") == "observations-3"
    clock = iso(payload["as_of"])
    if current and (not declared or declared["as_of"] != clock):
        raise ValueError("missing or altered request clock")
    if declared and (
        declared["materials"].keys() != materials.keys() or declared["purpose"] != info["purpose"]
    ):
        raise ValueError("unmatched delivery")
    used = set()
    for label, doc in materials.items():
        if not isinstance(doc, dict) or not doc:
            raise ValueError("empty projection")
        matches = {
            eid
            for eid, (body, _) in sources.items()
            if all(k in body and body[k] == value for k, value in doc.items())
        }
        if declared:
            entry = declared["materials"][label]
            if set(entry["ids"]) != matches or entry["sha256"] != sha(dumps(doc).encode()):
                raise ValueError("unmatched evidence")
        if not matches:
            raise ValueError("untraceable material")
        used.update(matches)
    latest = max(sources[eid][1] for eid in used)
    end = min(receipt["created_at"], study["cutoff"])
    if max(clock, latest) > end or clock < study["started_at"]:
        return "late"
    return "prompt_early" if latest > clock else "ok"


def request_clocks(t: Tx, qid: str | None = None) -> dict:
    """Check each successful planning and synthesis call, including frozen refusals.

    Legacy prompts have no sealed per-call map. Reconstruct matching projections
    and distinguish their declared time from the receipt and the final cutoff.
    """
    scope = " WHERE b.question_id=?" if qid else ""
    studies = t.all(
        """SELECT s.id,s.question_id,s.record,s.started_at,s.cutoff,s.finished_at,b.id AS freeze_id
           FROM research s JOIN freezes b ON b.research_id=s.id"""
        + scope
        + " ORDER BY b.frozen_at,b.id",
        [qid] if qid else [],
    )
    counts = Counter()
    issues = []
    for batch in batched(studies, 100):
        indexed = {}
        for study in batch:
            study["record"] = json.loads(study["record"])
            indexed[study["id"]] = [
                c
                for c in study["record"].get("calls", [])
                if c.get("purpose") in ("plan", "synthesis", "independent_review", "counterexample")
            ]
        calls = _calls(t, {c["id"] for entries in indexed.values() for c in entries if c.get("id")})
        sources = defaultdict(dict)
        for row in t.all(
            f"""SELECT i.research_id,i.evidence_id,i.payload,e.fetched_at,e.available_at
                FROM readings i JOIN evidence e ON e.id=i.evidence_id
                WHERE i.consumer IN ('agent','driver') AND i.research_id IN ({",".join("?" for _ in batch)})
                ORDER BY i.consumer""",
            list(indexed),
        ):
            sources[row["research_id"]].setdefault(
                row["evidence_id"],
                (json.loads(row["payload"]), max(row["fetched_at"], row["available_at"])),
            )
        for study in batch:
            deliveries = {
                d["call_id"]: d for d in study["record"].get("deliveries", []) if d.get("call_id")
            }
            for info in indexed[study["id"]]:
                cid = info.get("id")
                pinned = cid in deliveries
                counts["manifest" if pinned else "legacy"] += 1
                try:
                    status = _request_clock(
                        study, info, calls[cid], sources[study["id"]], deliveries.get(cid)
                    )
                except (KeyError, ValueError, TypeError, IndexError, AttributeError):
                    status = "unconfirmed"
                counts[status] += 1
                if status != "ok":
                    issues.append(
                        dict(
                            freeze_id=study["freeze_id"],
                            call_id=cid,
                            purpose=info["purpose"],
                            issue=status,
                        )
                    )
    return dict(
        calls=counts["manifest"] + counts["legacy"],
        with_manifest=counts["manifest"],
        matched=counts["ok"],
        prompt_early=counts["prompt_early"],
        late=counts["late"],
        unconfirmed=counts["unconfirmed"],
        issues=issues,
        definitions=CLOCK_NOTES,
    )


def _trace(t, studies):

    material = _verified_materials(t, (s["id"] for s in studies))
    used = Counter(c["id"] for s in studies for c in s["record"]["calls"] if c.get("id"))
    calls = _calls(t, used)
    gaps, checked = [], 0
    for s in studies:
        try:
            verified = _delivered(s, calls, material[s["id"]])
        except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
            verified = None
        if not verified or any(used[c.get("id")] > 1 for c in s["record"]["calls"]):
            gaps.append(s["freeze_id"])
        else:
            checked += verified
    return dict(
        studies_checked=len(studies) - len(gaps),
        calls_checked=checked,
        unconfirmed=gaps,
        with_per_call_manifest=sum(bool(s["record"].get("deliveries")) for s in studies),
    )


def audit(db: Ledger) -> dict:
    """Read-only historical check. A flag does not alter eligibility or any probability."""
    from . import science

    with db.tx() as t:
        studies = t.all(
            """SELECT r.id,r.question_id,r.record,r.started_at,r.cutoff,r.finished_at,
                      b.id AS freeze_id,b.manifest,b.digest,f.probability,f.parameters
               FROM research r JOIN freezes b ON b.research_id=r.id
               JOIN forecasts f ON f.freeze_id=b.id AND f.arm='agent'
               ORDER BY r.finished_at,r.id"""
        )
        for study in studies:
            data = study["record"]
            manifest = study.pop("manifest")
            if (
                sha(manifest.encode()) != study.pop("digest")
                or sha(data.encode()) != json.loads(manifest)["record_sha256"]
            ):
                raise InvalidLedger("研究记录与封存摘要不一致")
            study["record"] = json.loads(data)
        results = projections(t, studies, verify=True)
        trace = _trace(t, studies)
        clocks = request_clocks(t)
        view = science._load(t, db.clock())
        all_zero = {
            f.group_id for f in view.forecasts if f.arm == "zero_shot" and f.probability is not None
        }
        zero_checked = science._zero_receipts(t, view, panel_only=False)
        zero = dict(
            signed=len(all_zero),
            receipts=len(zero_checked),
            panel_receipts=len(view.zero_receipts),
            unconfirmed=sorted(all_zero - zero_checked.keys()),
        )
    flagged, counts, corrections = [], Counter(), []
    for study in studies:
        result = results.get(study["id"], {"issues": ["no_projection"]})
        original = study["record"].get("grounding")
        if original and any(original[k] != result[k] for k in ("issues", "claims")):
            corrections.append(
                dict(
                    freeze_id=study["freeze_id"],
                    source_version=original["version"],
                    original_issues=original["issues"],
                    issues=result["issues"],
                )
            )
        if result["issues"]:
            counts.update(result["issues"])
            flagged.append(
                dict(
                    question_id=study["question_id"],
                    freeze_id=study["freeze_id"],
                    issues=result["issues"],
                )
            )
    return dict(
        version=VERSION,
        studies=len(studies),
        delivery=trace,
        request_clocks=clocks,
        zero_shot=zero,
        flagged=len(flagged),
        issue_counts=dict(counts),
        entries=flagged,
        display_corrections=corrections,
        definitions=ISSUES,
        note="分别核查研究输入、零样本收据和引文。未标记不代表模型全部属实。收据齐全不等于有年度检验资格。原件与成绩保持不变。",
    )
