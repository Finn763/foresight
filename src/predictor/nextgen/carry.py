"""旧协议只读清单的独立追踪队列。永不注册、揭晓、评分或触发新协议研究。"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import events, legacy, news
from .common import dumps, instant, iso, key, sha
from .db import Ledger, Tx
from .evidence import EvidenceStore, Source

_ORIGIN = "legacy"
_REASONS = {
    "invalid_window": "原时间窗无效，须先核对起止时间",
    "missing_criteria": "判定条件缺失",
    "missing_or_invalid_spec": "缺少可读规则",
    "touch_vs_daily_close": "须区分盘中触及与日收盘",
    "title_horizon_drift": "题面期限与存储窗口不符",
    "pm_mismatch": "旧标签与市场结算相反",
    "logic_conflict": "与关联题存在逻辑冲突",
    "inconsistent_resolution": "旧揭晓记录不一致",
    "stored_score_issue": "旧得分与记录不符",
    "labeled_while_market_pending": "市场未决时已有旧标签",
    "labeled_before_settlement": "旧标签早于市场结算",
    "pm_criteria_changed": "市场判据有变",
    "pm_end_changed": "市场结束时间有变",
    "pm_slug_changed": "市场路径有变",
    "possibly_truncated_criteria": "旧判据可能被截断",
    "llm_label": "旧模型标签缺少独立核验",
    "no_prediction": "未留存预测，不能补报",
}
_DRIFT = {"pm_criteria_changed", "pm_slug_changed", "pm_end_changed", "possibly_truncated_criteria"}
_INVALID = {"invalid_window", "invalid_question", "after_audit_time", "invalid_market_id"}


def _candidates(title: str) -> list[str]:
    """仅作人工核题索引。这里只匹配可能有线索的来源，绝不据此构造判据或发请求。"""
    names = []
    if re.search("美联储|FOMC", title, re.I) and re.search("加息|降息|利率|目标区间", title):
        names.append("macro:DFEDTARU")
    if "非农" in title and re.search("美国|BLS", title):
        names.append("macro:PAYEMS")
    if "比特币" in title and "美元" in title:
        names.append("price:BTC-USD:3600")
    if re.search(r"美国商务部|\bBIS\b", title) and re.search(
        "出口管制|出口限制|Entity List", title
    ):
        names.append("supply:bis")
    if re.search("Nvidia|英伟达", title, re.I) and re.search("10-Q|10-K", title):
        names.extend(["corporate:0001045810:10-Q", "corporate:0001045810:10-K"])
    if re.search("Tesla|特斯拉", title, re.I):
        if "合并" in title:
            names.append("corporate:0001318605:1.01")
        if "财报" in title:
            names.append("corporate:0001318605:2.02")
    if "Micron" in title:
        if "财报" in title:
            names.append("corporate:0000723125:2.02")
        if "10-Q" in title:
            names.append("corporate:0000723125:10-Q")
    if "交割" in title or "完成" in title and "收购" in title:
        for name, cik in (
            ("Paramount|PSKY", "0002041610"),
            ("Kimberly-Clark", "0000055785"),
            ("CrowdStrike", "0001535527"),
            ("Palo Alto Networks", "0001327567"),
            ("Tempus", "0001717115"),
        ):
            if re.search(name, title, re.I):
                names.append(f"corporate:{cik}:2.01")
    return names


def _read(root: Path, name: str, cap: int) -> bytes:
    file = root / name
    if file.is_symlink() or not file.is_file() or file.stat().st_size > cap:
        raise ValueError(f"旧协议 {name} 缺失、为链接或超过大小上限")
    return file.read_bytes()


def _stamp(value: str) -> str:
    try:
        return iso(value)
    except (ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise ValueError("旧协议时间无效或缺少时区") from exc


def _index(root: Path, name: str, report: dict, count: int) -> dict[int, dict]:
    data = _read(root, name, 32 * 1024**2)
    if sha(data) != report["files"].get(name):
        raise ValueError(f"旧协议 {name} 与已发布批次哈希不符")
    rows = {}
    for line in data.splitlines():
        row = json.loads(line)
        i = row["question_id"]
        if type(i) is not int or i <= 0 or i in rows or row.get("eligible_v2") is not False:
            raise ValueError(f"旧协议 {name} 含无效、重复或未隔离的题号")
        rows[i] = row
    if len(rows) != count:
        raise ValueError(f"旧协议 {name} 行数与清单不符")
    return rows


def _summary(root: Path, now: str) -> dict:
    # read_summary 约定根目录固定名为 legacy。也支持调用方传入独立的只读导出批次目录。
    if root.name == "legacy" and not (root / "summary.json").is_symlink():
        report = legacy.read_summary(root.parent)
    else:
        report = json.loads(_read(root, "summary.json", 64 * 1024))
        run_id = report.pop("run_id", None)
        if run_id != sha(legacy._json(report)):
            raise ValueError("历史归档摘要哈希不符")
        report["run_id"] = run_id
    if (
        report["protocol"] != legacy.PROTOCOL
        or report["eligible_v2"] is not False
        or report["v2_scored"] != 0
        or report["v2_training_rows"] != 0
        or _stamp(report["as_of"]) > now
    ):
        raise ValueError("旧协议隔离标志或审计时点无效")
    return report


def _classify(q: dict, pm: dict, deadline: str, now: str) -> tuple[str, str | None, str]:
    flags = set(q["flags"])
    market = q["origin"] == "polymarket"
    conflict = q["grade"] == "conflict" or pm.get("comparison") == "mismatch"
    status, monitor = ("conflict" if conflict else "review"), None
    if market and not legacy._market_id({"source": "polymarket", "market_id": q["market_id"]}):
        note = "旧市场编号无效，禁止联网核对"
    elif flags & _INVALID:
        note = "旧题定义异常，请人工复核"
    elif market and pm["status"] == "corroborated" and type(pm.get("market_outcome")) is bool:
        if not conflict and not flags & _DRIFT:
            status = "archived"
        note = "市场已核对，仅作旧协议对照"
    elif market or q["basis"] == "pending":
        monitor = "pm" if market else "rss"
        if deadline > now and q["grade"] == "follow_up" and not conflict and not flags & _DRIFT:
            status = "watching"
        note = "已逾期" if deadline <= now else "待复核原规则和时窗"
        note += "，等待官方市场终局" if market else "，需补充独立证据"
    else:
        note = "旧揭晓无冻结证据，待人工核验"
    reasons = [msg for flag, msg in _REASONS.items() if flag in flags]
    return status, monitor, "；".join([note, *reasons])


def _entry(q: dict, pm: dict, task: dict, report: dict, now: str) -> dict:
    i = q["question_id"]
    if (
        q["origin"] not in ("autopick", "other", "polymarket")
        or type(q["is_public"]) is not bool
        or not isinstance(q["title"], str)
        or not isinstance(q["flags"], list)
        or not all(isinstance(x, str) for x in q["flags"])
    ):
        raise ValueError(f"旧题 {i} 字段无效")
    if pm and (
        pm["market_id"] != q["market_id"]
        or pm["comparison"] != q["pm_comparison"]
        or pm["legacy_outcome"] is not q["legacy_outcome"]
    ):
        raise ValueError(f"旧题 {i} 市场清单错配")
    if pm.get("condition_id") is not None and not legacy._HEX.fullmatch(str(pm["condition_id"])):
        raise ValueError(f"旧题 {i} 合约编号无效")
    end = _stamp(pm["end_at"]) if pm.get("end_at") else None
    close = _stamp(q["closes_at"])
    deadline = min(close, end or close)
    if task and (
        _stamp(task["review_by"]) != deadline
        or task["market_end_at"] != pm.get("end_at")
        or task["action"] != "review_and_refreeze"
        or any(
            task[k] != q[k]
            for k in ("title", "origin", "market_id", "closes_at", "flags", "is_public")
        )
    ):
        raise ValueError(f"旧题 {i} 复核清单错配")
    status, monitor, reason = _classify(q, pm, deadline, now)
    meta = {
        k: q[k]
        for k in (
            "origin",
            "is_public",
            "grade",
            "basis",
            "resolution_class",
            "resolution_spec_sha256",
            "market_id",
            "flags",
            "eligible_v2",
        )
    }
    meta.update(
        run_id=report["run_id"],
        source_sha256=report["source_sha256"],
        as_of=_stamp(report["as_of"]),
        opens_at=_stamp(q["opens_at"]),
        closes_at=close,
        created_at=_stamp(q["created_at"]),
        status=status,
        monitor=monitor,
        reason=reason,
    )
    if pm:
        meta.update(
            condition_id=pm.get("condition_id"),
            market_end_at=end,
            pm_snapshot=report.get("pm_snapshot"),
            pm_status=pm["status"],
            comparison=pm["comparison"],
            gamma_sha256=pm.get("gamma_sha256"),
            data_sha256=pm.get("data_sha256"),
        )
    if monitor == "rss":
        meta["candidate_adapters"] = _candidates(q["title"])
    return dict(
        id=f"legacy-{i}",
        original_id=str(i),
        origin=_ORIGIN,
        eligibility="legacy_only",
        title=q["title"],
        deadline=deadline,
        metadata=dumps(meta),
        created_at=now,
    )


def import_watchlist(db: Ledger, root: Path | None = None) -> dict:
    """验证一批旧导出并原子登记。没有历史归档的新安装可以直接启动。"""
    folder = Path(root) if root is not None else db.home / "legacy"
    if (
        folder.is_symlink()
        or folder.is_junction()
        or "private" in (s.casefold() for s in folder.resolve().parts)
    ):
        raise ValueError("旧协议导出根目录无效")
    if not folder.exists() and root is None:
        return dict(available=False, imported=0, total=0, follow_up=0, pm_pending=0, tracking=0)
    now = db.now()
    try:
        report = _summary(folder, now)
        questions = _index(folder, "questions.jsonl", report, report["counts"]["questions"])
        tasks = _index(folder, "follow_up.jsonl", report, report["counts"]["follow_up"])
        markets = _index(folder, "pm_comparison.jsonl", report, report["polymarket"]["total"])
        if tasks.keys() != {
            i for i, q in questions.items() if q["grade"] == "follow_up"
        } or markets.keys() != {i for i, q in questions.items() if q["origin"] == "polymarket"}:
            raise ValueError("旧题与复核清单或市场清单的题号不一致")
        entries = [
            _entry(q, markets.get(i, {}), tasks.get(i, {}), report, now)
            for i, q in questions.items()
        ]
    except (
        KeyError,
        TypeError,
        AttributeError,
        UnicodeError,
        json.JSONDecodeError,
        OverflowError,
        RecursionError,
    ) as exc:
        raise ValueError("旧协议清单无效或字段不完整") from exc
    imported = 0
    with db.tx(write=True) as t:
        existing = {
            row["id"]: json.loads(row["metadata"])
            for row in t.all("SELECT id,metadata FROM watchlist WHERE origin=?", [_ORIGIN])
        }
        if any(m["source_sha256"] != report["source_sha256"] for m in existing.values()):
            raise ValueError("旧协议数据来源已变化，禁止复用原题号")
        for entry in entries:
            if entry["id"] not in existing:
                t.insert("watchlist", **entry)
                existing[entry["id"]] = json.loads(entry["metadata"])
                imported += 1
    stats = Counter(m["monitor"] for m in existing.values())
    return dict(
        available=True,
        run_id=report["run_id"],
        imported=imported,
        total=len(entries),
        follow_up=len(tasks),
        pm_pending=stats["pm"],
        tracking=stats["pm"] + stats["rss"],
    )


def _watches(t: Tx) -> list[dict]:
    rows = t.all(
        """WITH recent AS (
            SELECT c.*, row_number() OVER (PARTITION BY watch_id ORDER BY checked_at DESC,id DESC) AS n,
                   max(CASE WHEN status='lead' THEN 1 ELSE 0 END) OVER (PARTITION BY watch_id) AS had_lead
            FROM watch_checks c)
        SELECT w.*,r.id AS previous,r.checked_at,r.status,r.reason,r.had_lead
        FROM watchlist w LEFT JOIN recent r ON r.watch_id=w.id AND r.n=1
        WHERE w.origin=? AND w.eligibility='legacy_only'""",
        [_ORIGIN],
    )
    for r in rows:
        m = r["metadata"] = json.loads(r["metadata"])
        r["status"] = r["status"] or m["status"]
        r["reason"] = r["reason"] or m["reason"]
    return rows


def list_reviews(t: Tx, limit: int = 100) -> list[dict]:
    """内部 API。可含非公开题面，禁止用作研究请求或公开摘要。"""
    rank = {"conflict": 0, "settled_review": 1, "changed": 2, "lead": 3, "retry": 4}
    rows = [r for r in _watches(t) if r["status"] != "archived"]
    rows.sort(
        key=lambda r: (
            rank.get(r["status"], 5 if r["metadata"]["monitor"] else 6),
            r["deadline"],
            int(r["original_id"]),
        )
    )
    return [
        dict(
            question_id=r["id"],
            title=r["title"],
            reason=r["reason"],
            created_at=r["metadata"]["created_at"],
            deadline=r["deadline"],
            status=r["status"],
            origin=r["metadata"]["origin"],
        )
        for r in rows[: max(0, limit)]
    ]


def _due(r: dict, now: datetime) -> datetime:
    if not r["checked_at"]:
        return instant(r["created_at"])
    last = instant(r["checked_at"])
    end = instant(r["deadline"])
    if r["status"] == "retry":
        hours = 1
    elif r["status"] == "changed":
        hours = 2
    elif abs(end - now) <= timedelta(days=2):
        hours = 4 if r["metadata"]["monitor"] == "pm" else 12
    elif end < now:
        hours = 24 if r["metadata"]["monitor"] == "pm" else 72
    else:
        hours = 24 if end - now <= timedelta(days=10) else 72
    due = last + timedelta(hours=hours)
    return min(end, due) if last < end else due


def _priority(r: dict, now: datetime) -> tuple:
    """过期市场优先。长时间排不到的题逐步提前，避免旧积压占满每一轮。"""
    end = instant(r["deadline"])
    due = _due(r, now)
    delay = max(0, (now - due).total_seconds() / 3600)
    pm = r["metadata"]["monitor"] == "pm"
    if not r["checked_at"] and now - timedelta(days=1) <= end <= now:
        rank = 0
    elif r["checked_at"] and instant(r["checked_at"]) < end <= now:
        rank = 0
    elif pm and end <= now:
        rank = 1
    elif r.get("lead") or r["status"] in ("changed", "conflict"):
        rank = 2
    elif abs(now - end) <= timedelta(days=2):
        rank = 3
    elif end <= now or pm and r["status"] == "review":
        rank = 4
    else:
        rank = 5
    return (0 if rank == 0 else max(1, rank - delay / 12)), due, end, int(r["original_id"])


def _public(client: httpx.Client, url: str, db: Ledger) -> tuple[dict, str, str]:
    """调用方限定端点和标识符。单合约请求必须恰好返回一条记录。"""
    with client.stream("GET", url, follow_redirects=False) as response:
        response.raise_for_status()
        body = bytearray()
        for block in response.iter_bytes(65536):
            if len(body) + len(block) > 2 * 1024**2:
                raise ValueError("市场响应过大")
            body.extend(block)
    payload = json.loads(body, parse_float=str)
    if url.startswith(legacy.RESOLUTIONS + "?"):
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError("市场结算记录缺失或重复")
        payload = rows[0]
    if not isinstance(payload, dict):
        raise ValueError("市场接口返回格式异常")
    return payload, sha(bytes(body)), db.now()


def _project(row: dict, fields: str) -> dict:
    return {field: row[field] for field in fields.split() if field in row}


def _market(db: Ledger, client: httpx.Client, r: dict) -> tuple[str, str, str]:
    """只对照平台合约，保留可复算的终局字段和实际采集时钟。"""
    meta = r["metadata"]
    mid = meta["market_id"]
    if not isinstance(mid, str) or not legacy._MARKET.fullmatch(mid):
        raise ValueError("市场编号无效")
    gamma_url = f"{legacy.GAMMA}/{mid}"
    market, gsha, gtime = _public(client, gamma_url, db)
    cid = str(market.get("conditionId", "")).lower()
    if (
        str(market.get("id")) != mid
        or not legacy._HEX.fullmatch(cid)
        or (meta["condition_id"] and cid != meta["condition_id"].lower())
    ):
        raise ValueError("合约身份已变化")
    data_url = str(httpx.URL(legacy.RESOLUTIONS, params={"condition": cid, "limit": 100}))
    data, dsha, dtime = _public(client, data_url, db)
    if str(data.get("condition_id")).lower() != cid:
        raise ValueError("结算合约错配")
    gamma = _project(
        market,
        "id conditionId questionID negRisk negRiskRequestID closed "
        "acceptingOrders closedTime endDate umaResolutionStatus outcomes "
        "invalid cancelled canceled disputed",
    )
    # 不采集未结算市场的赔率。嵌套数组也按原始十进制串解码，不能舍入到端点。
    if market.get("closed") is True:
        prices = market.get("outcomePrices")
        gamma["outcomePrices"] = (
            json.loads(prices, parse_float=str) if isinstance(prices, str) else prices
        )
    state = _project(
        data,
        "condition_id question_id status extended_review resolved_at "
        "last_update_timestamp transaction_hash resolved_block",
    )
    if state.get("status") == "resolved":
        state.update(_project(data, "price payouts"))
    proofs = {
        legacy.GAMMA: {mid: (gamma, gsha, gtime)},
        legacy.RESOLUTIONS: {cid: (state, dsha, dtime)},
        legacy.CLOB: {},
    }
    links = [data_url]
    snapshot = {"gamma": gamma, "data": state}
    if (
        not gamma.get("questionID")
        and gamma.get("closed") is True
        and state.get("status") == "resolved"
    ):
        links.append(legacy.CLOB + cid)
        clob, csha, ctime = _public(client, links[-1], db)
        if str(clob.get("condition_id")).lower() != cid:
            raise ValueError("CLOB 合约错配")
        check = _project(clob, "condition_id closed")
        check["tokens"] = [_project(token, "outcome winner") for token in clob.get("tokens", [])]
        proofs[legacy.CLOB][cid] = (check, csha, ctime)
        snapshot["clob"] = check
    target = dict(
        id=int(r["original_id"]),
        spec={"source": "polymarket", "market_id": mid},
        closes_at=instant(meta["closes_at"]),
        outcome=None,
    )
    comparison = legacy._compare(target, proofs)
    code = comparison["status"]
    if (
        any(gamma.get(k) for k in ("invalid", "cancelled", "canceled", "disputed"))
        or gamma.get("umaResolutionStatus") in ("disputed", "invalid", "canceled", "cancelled")
        or (state.get("extended_review") is not None and state["extended_review"] is not False)
        or type(gamma.get("closed")) is not bool
        or any(
            value and not legacy._HEX.fullmatch(str(value))
            for value in (
                gamma.get("questionID"),
                gamma.get("negRiskRequestID"),
                state.get("question_id"),
            )
        )
    ):
        code = "review"
    rule_hash = sha(dumps(_project(market, "slug description question")).encode())
    with db.tx() as t:
        first = t.scalar(
            """SELECT e.metadata FROM watch_checks c JOIN evidence e ON c.evidence_id=e.id
                       WHERE c.watch_id=? AND e.isolation='quote' ORDER BY c.checked_at LIMIT 1""",
            [r["id"]],
        )
    changed = bool(first and json.loads(first)["rule_hash"] != rule_hash)
    end = iso(gamma["endDate"]) if gamma.get("endDate") else None
    drift = changed or end != meta["market_end_at"]
    if code == "corroborated":
        manual = (
            drift
            or not end
            or not meta["condition_id"]
            or meta["grade"] not in ("follow_up", "overdue")
            or bool(set(meta["flags"]) & _DRIFT)
        )
        status = "settled_review" if manual else "archived"
        note = "官方支付与市场终局一致，仅归档合约对照"
        if manual:
            note += "，旧题仍须人工核对"
    elif code != "pending" or drift or state.get("status") not in ("posed", "open"):
        status = "changed"
        note = "合约规则或时点变化" if drift else "官方状态变化、证据不足或终局不一致"
        note += "，保留待复核"
    else:
        status = (
            "conflict"
            if meta["status"] == "conflict"
            else (
                "review" if meta["status"] == "review" or db.now() >= r["deadline"] else "watching"
            )
        )
        note = "官方市场尚未结算"
    snapshot["audit"] = _project(
        comparison,
        "gamma_sha256 gamma_received_at data_sha256 data_received_at "
        "clob_sha256 clob_received_at data_resolved_at",
    )
    snapshot["audit"].update(status=code, eligible_v2=False)
    doc = EvidenceStore(db).collect(
        Source(
            url=gamma_url,
            title=f"Polymarket {mid} 终局核对",
            source="Polymarket",
            summary=note,
            fetched_at=instant(db.clock()),
            trust="market",
            retention="facts",
            content=dumps(snapshot),
            cites=tuple(links),
            metadata={"scope": "legacy", "rule_hash": rule_hash, "status": code},
        ),
        quote=True,
    )
    return status, note, doc["id"]


# 对所有待查题读取相同的公开订阅，不向搜索引擎发送题面、关键词、题号或旧判断。
_ALIASES = {
    "美联储": "fomc",
    "联邦基金": "fomc",
    "federal reserve": "fomc",
    "英伟达": "nvidia",
    "特斯拉": "tesla",
    "比特币": "bitcoin",
    "苹果": "apple",
    "非农": "payrolls",
    "标普": "sp500",
    "s&p 500": "sp500",
    "道琼斯": "dow",
    "布伦特": "brent",
    "日本央行": "boj",
    "欧洲央行": "ecb",
    "中国人民银行": "pboc",
    "美国最高法院": "scotus",
    "supreme court": "scotus",
    "央行": "centralbank",
    "人民币": "yuan",
    "芯片": "chips",
    "美国商务部": "bis",
    "chip": "chips",
    "联邦公报": "register",
    "韩国银行": "korea",
    "冰岛": "iceland",
    "胡塞": "houthis",
    "埃及": "egypt",
    "伊朗": "iran",
    "巴西": "brazil",
    "白宫": "whitehouse",
    "white house": "whitehouse",
    "特朗普": "trump",
    "习近平": "jinping",
    "中美": "china",
    "中国": "china",
    "欧盟": "eu",
    "european union": "eu",
    "俄罗斯": "russia",
    "原油": "crude",
    "国会": "congress",
    "民主党": "democrats",
    "共和党": "republicans",
    "参议院": "senate",
    "众议院": "house",
    "西班牙": "spain",
    "新能源车": "electric",
    "新能源汽车": "electric",
    "国庆档": "china",
    "春节档": "china",
    "医保": "healthcare",
    "对外投资": "investment",
    "中金公司": "cicc",
    "财政部": "treasury",
    "寒武纪": "cambricon",
    "政治局": "politburo",
    "国债": "bonds",
    "财政": "fiscal",
    "股权": "equity",
    "股份": "shares",
}
_COMMON = set(
    "utc will from with this that have including after their before under more about "
    "would year first chief secretary bank state federal reserve united official "
    "international global technology public party court central world "
    "south north cyber inflation government american president".split()
)
# 单个实体重合很常见。优先要求第二个实体或同一动作，尤其是同公司多个独立问题。
_ACTIONS = (
    r"加息|降息|利率|货币政策|准备金率|纪要|\brates?\b|monetary|fomc (statement|minutes)",
    r"合并|收购|交割|并购|merg|acqui|takeover|buyout|deal\b",
    r"上市|招股|注册声明|s-1|\bipo\b|going public|go public|flotation",
    r"调查|指控|指责|赔偿|罚款|诉讼|和解|上诉|量刑|investigat|probe|alleg|fine[sd]?|lawsuit|settle|appeal|sentenc",
    r"发布|推出|发售|发射|升空|预览|launch|release|unveil|roll[ -]?out|liftoff|preview",
    r"选举|大选|议席|席位|多数党|当选|投票|支持票|公投|组阁|election|vote|ballot|seats|majority|referendum|coalition",
    r"辞任|辞去|免职|任命|resign|oust|appoint|step[s]? down",
    r"出口|限制|管制|制裁|export|restrict|sanction|\bban\b|entity list",
    r"贸易|关税|trade|tariff",
    r"票房|电影|film|box office",
    r"业绩|财报|营收|产能|earnings|revenue|profits|capacity",
    r"合作|协议|联合声明|会谈|会晤|谈判|partnership|collaborat|teams? up|agreement|joint statement|talks|summit",
    r"突破|跌破|升破|站上|创新高|高于|上调|下降|涨|跌|\bprice|\brecord|\bhigh\b|\bcross|\brises?|\bfalls?|\bhits?|inflation|increase",
    r"人事变动|裁员|layoffs?|cuts? jobs|reshuffle",
    r"产量|库存|output|inventor(y|ies)|stockpile|production",
    r"通过|决议|签署|施行|法案|立法|bill\b|signs?|legislation|passes|enacts?",
    r"调整|检测|认证|approval|test[s]? positive|detect|regulation",
    r"拨款|停摆|funding|spending|appropriations",
    r"军事行动|冲突|停火|军事热线|military|airstrike|ceasefire",
)


def _terms(title: str) -> tuple[set[str], set[int]]:
    lower = title.casefold()
    tokens = {
        x
        for x in events._tokens(lower)
        if re.fullmatch(r"[a-z][a-z0-9]{3,}|fed|ecb|boj|bls|cpi|bis|rba|rbi|fda|pmi|eia|vox|eu", x)
    }
    names = (tokens - _COMMON) | {v for k, v in _ALIASES.items() if k in lower}
    return names, {i for i, pattern in enumerate(_ACTIONS) if re.search(pattern, lower)}


def _related(question, headline) -> bool:
    names, actions = question
    common = names & headline[0]
    same_action = bool(actions & headline[1])
    if common <= {"china", "house", "eu", "korea", "trump", "congress"}:
        # 题面若还指定了其他主体，仅凭国家或机构名称不能关联。
        return bool(common) and common == names and same_action
    return len(common) >= 2 or same_action


def _headlines(db: Ledger, rows: list[dict]) -> tuple[int, int]:
    docs = {}
    failures = 0
    for url in news.SYNDICATION:
        if urlsplit(url).hostname not in {
            "feeds.bbci.co.uk",
            "www.federalreserve.gov",
            "www.sec.gov",
        }:
            continue
        try:
            for doc in news.search(db, "public", url=url, limit=25, days=14):
                if (
                    doc["retention"] == "metadata"
                    and doc["isolation"] == "screened"
                    and doc["published_at"]
                    and doc["published_at"] <= doc["fetched_at"] <= db.now()
                ):
                    docs[doc["id"]] = doc
        except (httpx.HTTPError, ValueError, ConnectionError, TimeoutError):
            failures += 1
    titles = [(_terms(d["title"]), d) for d in docs.values()]
    for r in rows:
        terms = _terms(r["title"])
        # 只提升打开窗口后发布且上次核查尚未见到的最新线索。
        r["lead"] = max(
            (
                d
                for keywords, d in titles
                if _related(terms, keywords)
                and d["published_at"] >= r["metadata"]["opens_at"]
                and (not r["checked_at"] or d["fetched_at"] > r["checked_at"])
            ),
            key=lambda d: d["published_at"],
            default=None,
        )
    return len(docs), failures


def _record(db: Ledger, r: dict, result: tuple[str, str, str | None]) -> bool:
    status, reason, doc_id = result
    # 保留本次检查前的版本号。网络等待期间若另一轮先写入，则不覆盖更近的检查。
    with db.tx(write=True) as t:
        last = t.scalar(
            """SELECT id FROM watch_checks WHERE watch_id=?
                    ORDER BY checked_at DESC,id DESC LIMIT 1""",
            [r["id"]],
        )
        if last != r["previous"]:
            return False
        now = db.now()
        if r["checked_at"] and now <= r["checked_at"]:
            return False
        return t.insert(
            "watch_checks",
            id=key("carry", r["id"], last),
            watch_id=r["id"],
            checked_at=now,
            status=status,
            evidence_id=doc_id,
            reason=reason,
        )


def follow(db: Ledger, limit: int = 12) -> dict:
    """按需检查一个批次。返回值不含题面、旧答案、市场方向或请求正文。"""
    result = dict(
        checked=0,
        failed=0,
        pm_checked=0,
        leads=0,
        settled=0,
        feed_errors=0,
        offline=db.config.offline,
        eligible_v2=False,
    )
    if limit <= 0 or db.config.offline:
        return result | {"skipped": True, "reason": "离线模式或检查上限为零"}
    now = instant(db.clock())
    with db.tx() as t:
        rows = [
            r
            for r in _watches(t)
            if r["metadata"]["monitor"] and r["status"] not in ("archived", "settled_review")
        ]
    rss = [r for r in rows if r["metadata"]["monitor"] == "rss" and db.config.search_enabled]
    if any(_due(r, now) <= now for r in rss):
        doc_count, result["feed_errors"] = _headlines(db, rss)
    else:
        doc_count = 0
    ready = [
        r
        for r in rows
        if (r["metadata"]["monitor"] == "pm" or db.config.search_enabled)
        and (_due(r, now) <= now or r.get("lead"))
    ]
    if not ready:
        return result | {"skipped": True, "reason": "没有到期且已启用的历史检查"}
    with httpx.Client(timeout=min(6, db.config.http_timeout), trust_env=False) as client:
        for r in sorted(ready, key=lambda row: _priority(row, now))[:limit]:
            market = r["metadata"]["monitor"] == "pm"
            if market:
                try:
                    check = _market(db, client, r)
                except (
                    httpx.HTTPError,
                    ValueError,
                    TypeError,
                    KeyError,
                    OverflowError,
                    RecursionError,
                ) as error:
                    check = (
                        "retry",
                        f"官方市场读取或校验失败（{type(error).__name__}），等待重试",
                        None,
                    )
            elif r.get("lead"):
                check = (
                    "lead",
                    "发现新标题线索，请核对原始来源和判据，不能据此判定",
                    r["lead"]["id"],
                )
            elif not doc_count:
                check = ("retry", "公开订阅不可用或无有效条目，等待重试", None)
            elif r["had_lead"]:
                check = ("review", "未见新增匹配，已有标题线索仍须人工核对", None)
            else:
                check = (
                    "review" if r["deadline"] <= iso(now) else "watching",
                    "公开订阅未见新匹配，仍需人工复核原始证据",
                    None,
                )
            status, note, doc_id = check
            if status != "archived":
                base = r["metadata"]["reason"]
                if status == "settled_review":
                    base = "；".join(_REASONS[k] for k in r["metadata"]["flags"] if k in _REASONS)
                if base:
                    note += "；" + base
            if _record(db, r, (status, note, doc_id)):
                result["checked"] += 1
                result["failed"] += status == "retry"
                result["pm_checked"] += market
                result["leads"] += status == "lead"
                result["settled"] += status in ("settled_review", "archived")
    if not result["checked"]:
        return result | {"skipped": True, "reason": "本批次已由并发轮次处理"}
    result["ok"] = result["checked"] > result["failed"]
    result["reason"] = (
        f"旧协议核查 {result['checked']} 题，待重试 {result['failed']} 题，市场终局对照 {result['settled']} 题"
    )
    return result
