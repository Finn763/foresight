"""补充面板的描述性历史回放。首次采集公开事实，之后优先复用冻结输入。"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from . import (
    compute,
    contracts,
    engines,
    expansion,
    metrics,
    replay,
    rules,
    series,
    sources,
    transport,
)
from .common import atomic, dumps, instant, iso, key, sha, write_json
from .db import Ledger
from .evidence import clean_url
from .replay import _digest, _local
from .sources import DataError, Feed, RateLimited

ROOT = Path("data/nextgen/supplemental-replay")
VERSION = "supplemental-v1"
ADAPTERS = (*expansion.PANEL, *compute.PANEL, *transport.PANEL)
GITHUB_LIMIT = 20
_GITHUB = "api.github.com"
# WPSR archive, survey Friday -> actual issue date. During the inventory replay
# these issues were still unavailable at the following Friday's 00:00 ET cutoff.
_LATE_ISSUES = {
    "2023-11-03": "2023-11-15",
    "2024-12-20": "2024-12-27",
    "2025-12-19": "2025-12-29",
}
_LIMITS = {
    expansion.FDA: "以决定日后 31 天近似可见，等待 45 天的索引成熟期，仍可能迟录。",
    expansion.FDIC: "以同日最早处理后 7 天近似可见，等待 60 天的索引成熟期，仍可能补登。",
    expansion.CRUDE: "WPSR 归档库存可能含修订，历史发布时间部分按常规周历近似。",
    compute.TOP500: "只含上榜系统的 HPL 总和，半年度样本少，当前图表可能含事后更正。",
    transport.IMPORTS: "逐期核对 WPSR，按美东发布次日可用。留出窗短，周度数据可能相关。",
}


def _design() -> dict:
    return dict(
        start=iso(replay.START),
        holdout_start=iso(replay.HOLDOUT),
        end=iso(replay.END),
        panel={**expansion.PANEL, **compute.PANEL, **transport.PANEL},
    )


def _ledger() -> Ledger:
    return replay._scratch_ledger(ROOT)


class _PublicHTTP(httpx.HTTPTransport):
    """Reserve before the actual HTTP send, including retries, rechecks and redirects."""

    def __init__(self, db: Ledger):
        super().__init__()
        self.db = db

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != _GITHUB:
            return super().handle_request(request)
        with self.db.tx(write=True) as t:
            # Feeds checks once per logical request. Recheck inside the budget
            # transaction in case a redirect or retry follows the last allowance.
            paused = t.scalar(
                "SELECT detail FROM artifacts WHERE kind='source_pause' AND id LIKE ? "
                "ORDER BY id DESC LIMIT 1",
                [key("throttle", _GITHUB) + ".%"],
            )
            if paused and (until := instant(json.loads(paused)["until"])) > self.db.clock():
                raise RateLimited(_GITHUB, until)
            used = t.scalar("SELECT count(*) FROM artifacts WHERE kind='github_attempt'")
            if used >= GITHUB_LIMIT:
                raise DataError("本次补充回放的 GitHub 公共请求预算已用完")
            t.insert(
                "artifacts",
                id=key("github_attempt", used),
                kind="github_attempt",
                detail=dumps({"url": clean_url(str(request.url))}),
                created_at=self.db.now(),
            )
        try:
            response = super().handle_request(request)
        except httpx.HTTPError:
            # Do not spend several public requests on an unresponsive endpoint.
            raise ConnectionError("GitHub 公共请求未完成") from None
        limited = response.status_code in (403, 429)
        if limited or response.headers.get("x-ratelimit-remaining") == "0":
            # Also respect a standalone reset header and a successful last request.
            headers = response.headers.copy()
            if "x-ratelimit-reset" in headers or "retry-after" not in headers:
                headers["x-ratelimit-remaining"] = "0"
            until = sources.retry_after(headers, 429, self.db.clock())
            with self.db.tx(write=True) as t:
                t.insert(
                    "artifacts",
                    id=key("throttle", _GITHUB) + "." + iso(until),
                    kind="source_pause",
                    detail=dumps({"host": _GITHUB, "until": iso(until)}),
                    created_at=self.db.now(),
                    ignore=True,
                )
            if limited:
                response.close()
                raise RateLimited(_GITHUB, until)
        return response


class _Capture(replay._Capture):
    def __init__(self, db: Ledger):
        super().__init__(db, transport=_PublicHTTP(db), settings=object())


def _check_receipts(feed: Feed, receipts: list[dict]) -> None:
    """Recheck the acquisition sequence, including requests without their own facts object."""
    name = feed.adapter
    urls = [r["url"] for r in receipts]
    skew = timedelta(minutes=3)
    published = None
    expected = [feed.source]
    if name == transport.IMPORTS:
        transport._validate(feed)
        skew = timedelta(seconds=3)
        published = instant(feed.evidence[0]["published_at"])
        expected = [transport.TABLE, transport.CLOCK, transport.WORKBOOK]
        expected.extend(transport._archive_url(r) for r in feed.rows[transport._AUDITED : -1])
        if not receipts or feed.fetched_at - instant(receipts[0]["fetched_at"]) > transport._FRESH:
            raise DataError("WPSR 缺少及时的同批次回执")
    elif name == compute.TOP500:
        compute._validate(feed)
        expected = [compute.LISTS, compute.CHART]
    elif name == expansion.CRUDE:
        expected = [doc["url"] for doc in reversed(feed.evidence)]
    elif name.startswith(expansion.GITHUB):
        if len(urls) not in (1, 3, 4, 5):
            raise DataError("GitHub 分页或首页复查回执不完整")
        # The last page must be short. Filtering drafts and grouping releases
        # can only reduce the retained count relative to the source catalogue.
        pages = 1 if len(urls) == 1 else len(urls) - 1
        if sum(len(row["ids"]) for row in feed.rows) >= pages * 100:
            raise DataError("GitHub 已留存发行数量与完整分页不符")
        if len(urls) > 1:
            base = feed.source.removesuffix("page=1")
            expected.extend(f"{base}page={page}" for page in range(2, len(urls)))
            expected.append(feed.source)
    if urls != expected:
        raise DataError("官方回执缺失、乱序或来源不符")
    if name == compute.TOP500 and any(
        instant(doc["checked_at"]) != instant(receipt["fetched_at"])
        or instant(doc["server_at"]) != instant(receipt["server_at"])
        for doc, receipt in zip(reversed(feed.evidence), receipts, strict=True)
    ):
        raise DataError("TOP500 目录或图表回执与证据时钟不一致")
    replay._check_requests(
        feed,
        receipts,
        max_age=timedelta(minutes=15),
        skew=skew,
        published=published,
        finalized_after_requests=name == transport.IMPORTS,
    )


def _load_feed(name: str, dataset: dict) -> Feed:
    try:
        feed = replay._restore_feed(dataset)
        count = 2 if name in (compute.TOP500, transport.IMPORTS, expansion.CRUDE) else 1
        if feed.adapter != name or feed.domain != name.split(":")[0] or len(feed.evidence) != count:
            raise DataError("归档系列与面板不符")
        if name in expansion.PANEL:
            expansion._archive_dates(feed)
        receipts = dataset["receipts"]
        _check_receipts(feed, receipts)
        checked = {r["url"]: instant(r["fetched_at"]) for r in receipts}
        for doc in feed.evidence:
            replay._read_fact(ROOT, doc, doc["url"], checked[doc["url"]])
    except DataError:
        raise
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        raise DataError("归档请求回执格式或时钟无效") from None
    if _digest(feed.rows) != feed.evidence[0]["digest"]:
        raise DataError("归档历史与官方事实不一致")
    return feed


def _collect() -> dict:
    db = _ledger()
    feeds = _Capture(db)
    datasets, errors = {}, {}
    for name in ADAPTERS:
        # Commit each complete snapshot independently. An interruption or missing
        # source must not trigger another traversal of the other repositories.
        cache_id = key("snapshot", VERSION, name)
        with db.tx() as t:
            saved = t.scalar("SELECT detail FROM artifacts WHERE id=?", [cache_id])
        if saved:
            dataset = json.loads(saved)
        else:
            feeds.receipts.clear()
            try:
                feed = feeds.fetch(name)
            except RateLimited as exc:
                errors[name] = f"官方来源限流，暂停至 {exc.retry_at}"
                continue
            except Exception as exc:
                # Never forward response text, request headers or external error messages.
                errors[name] = f"官方数据获取或校验失败（{type(exc).__name__}）"
                continue
            dataset = dict(feed=asdict(feed), receipts=list(feeds.receipts))
            _load_feed(name, dataset)
            with db.tx(write=True) as t:
                t.insert(
                    "artifacts",
                    id=cache_id,
                    kind="snapshot",
                    detail=dumps(dataset),
                    created_at=db.now(),
                )
        datasets[name] = dataset
    with db.tx() as t:
        attempts = t.scalar("SELECT count(*) FROM artifacts WHERE kind='github_attempt'")
    return dict(
        version=VERSION,
        design=_design(),
        datasets=datasets,
        errors=errors,
        github_attempts=attempts,
    )


def _label_ready(name: str, rule: rules.Rule) -> datetime:
    ready = rule.window_end
    if name in (expansion.FDA, expansion.FDIC):
        day = ready.astimezone(sources.NY).date() + expansion._LAG[name] * replay.DAY
        ready = sources._day(day.isoformat())
    elif name.startswith(expansion.GITHUB):
        ready += 2 * replay.DAY
    return ready


def _check_prediction(row: dict, cutoff: datetime, available: list[datetime] | None) -> None:
    """Reproduce the complete pair or the abstention from the documented inputs."""
    try:
        arms = engines.predict(**row["features"], cutoff_at=cutoff, available_at=available)
        refusal = None
    except engines.Abstain as exc:
        arms, refusal = {}, str(exc)
    if dumps(arms) != dumps(row["arms"]) or row["refusal"] != refusal:
        raise DataError("回放两臂或拒答与生产引擎复算不符")


def _visible_at(feed: Feed, dates: list[datetime]) -> list[datetime]:
    """Recheck release lags against the archived records, independently of the adapter view."""
    if feed.adapter not in (expansion.FDA, expansion.FDIC):
        return dates
    index = sources._day(feed.last["index_date"])
    if not dates[-1] <= index <= feed.fetched_at:
        raise DataError("监管目录索引日与事件或归档时间矛盾")
    if feed.adapter == expansion.FDA:
        return [at + 31 * replay.DAY for at in dates]
    visible = []
    for row, at in zip(feed.rows, dates, strict=True):
        processed = [sources._day(deal["processed"]) for deal in row["deals"]]
        if not processed or min(processed) < at or max(processed) > index:
            raise DataError("FDIC 生效日、入库日与索引日矛盾")
        visible.append(min(processed) + 7 * replay.DAY)
    return visible


def _samples(feed: Feed) -> list[dict]:
    """Keep the production forecasts and expose the exact inputs behind their hashes."""
    name = feed.adapter
    module = series.specialist(name)
    if module not in (compute, transport, expansion) or name not in module.PANEL:
        raise DataError("补充回放与生产序列分派不一致")
    end = min(replay.END, feed.fetched_at)
    rows = list(module.replay(feed, start=replay.START, end=end))
    dates = [instant(item["at"]) for item in feed.rows]
    event = name in expansion.PANEL and name != expansion.CRUDE
    if event:
        # FDIC backfills can leave holes. Reuse the actual as-of projections,
        # never guess a prefix from the row count or copy today's index metadata.
        visible = _visible_at(feed, dates)
        views = expansion._event_samples(feed, dates, replay.START, end)
        for row, (cutoff, prefix, rule, stop) in zip(rows, views, strict=True):
            if iso(cutoff) != row["cutoff_at"] or rule.model_dump(mode="json") != row["rule"]:
                raise DataError("事件起报时刻或规则错位")
            known = [
                dict(at=record["at"])
                for record, at in zip(feed.rows, visible, strict=True)
                if at <= cutoff
            ]
            if known and name in (expansion.FDA, expansion.FDIC):
                known[-1]["index_date"] = cutoff.astimezone(sources.NY).date().isoformat()
            if not known or prefix.rows != known:
                raise DataError("事件建模历史与截止前可见记录不一致")
            if row["resolution"] != expansion._archive_result(feed, dates, stop, cutoff, rule):
                raise DataError("事件回放判定与归档证据不一致")
            row["history"] = prefix.rows
            row["features"] = contracts.features(rule, prefix, cutoff=cutoff)
    previous = None
    for row in rows:
        cutoff = instant(row["cutoff_at"])
        rule = rules.Rule.model_validate(row["rule"])
        ready = _label_ready(name, rule)
        if (
            row["cohort"] != "replay"
            or "archive_resolution" in row
            or row["production_eligible"] is not False
            or row["adapter"] != name
            or row["series"] != name
            or row["domain"] != feed.domain
            or row["sample_id"] != key("sample", name, iso(cutoff), rule.period)
            or row["event_id"] != key("cluster", name, rule.event_id)
            or instant(row["archive_fetched_at"]) != feed.fetched_at
            or not replay.START <= cutoff < rule.window_end <= end
            or (previous is not None and cutoff <= previous)
            or instant(row["last_input_at"]) > cutoff
            or row["stage"] != replay._stage(cutoff, ready)
        ):
            raise DataError("回放标记、时间顺序或留出边界不符")
        previous = cutoff
        available = None
        concurrent = name == expansion.CRUDE and expansion._concurrent_issue(rule)
        if event:
            history = row["history"]
        else:
            begin, stop = row.setdefault("history_slice", [0, row["history_count"]])
            history = feed.rows[begin:stop]
            if (
                not 0 <= begin < stop < len(feed.rows)
                or (name != compute.TOP500 and begin != 0)
                or (name == compute.TOP500 and stop - begin != compute._HISTORY)
                or instant(history[-1]["at"]) > cutoff
                or feed.rows[stop]["period"] != rule.period
            ):
                raise DataError("数值序列历史越过截止时刻或目标不相邻")
            if name == compute.TOP500:
                if rule != compute._rule(feed.rows[:stop], replay=True):
                    raise DataError("TOP500 规则与预测历史不符")
                row["features"] = compute._inputs(rule, feed.rows[:stop], cutoff)
                expected = compute._resolve_target(feed, rule, stop)
            elif name == transport.IMPORTS:
                if rule != transport._rule(history, archive=True):
                    raise DataError("进口量规则与预测历史不符")
                row["features"] = transport._inputs(rule, history)
                available = [transport._after_issue(item["release_date"]) for item in history]
                if available[-1] != cutoff or cutoff >= sources._day(
                    feed.rows[stop]["release_date"]
                ):
                    raise DataError("进口量预测缺少目标公布前的可用历史")
                row["available_at"] = [iso(t) for t in available]
                expected = transport._result(feed, stop, rule)
            else:
                prefix = replace(
                    feed,
                    rows=history,
                    evidence=[],
                    fetched_at=cutoff,
                    next_release=None,
                    revised=False,
                )
                row["features"] = contracts.features(rule, prefix, cutoff=cutoff)
                if concurrent:
                    if row["resolution"]["status"] != "excluded" or row["arms"]:
                        raise DataError("同批发布的原油库存不能形成前瞻预测")
                else:
                    expected = expansion._archive_result(feed, dates, stop, cutoff, rule)
                issue = _LATE_ISSUES.get(history[-1]["period"])
                if (
                    row["resolution"]["status"] != "excluded"
                    and issue
                    and transport._after_issue(issue) > cutoff
                ):
                    # Preserve the raw label and arms, but keep the leak out of
                    # both paired and service denominators, even on re-summarization.
                    row["archive_resolution"] = row["resolution"]
                    row["resolution"] = dict(
                        status="excluded",
                        reason="起报时上一期 WPSR 尚未公开",
                        input_issue=issue,
                        source=transport.ARCHIVE,
                    )
            if not concurrent and row.get("archive_resolution", row["resolution"]) != expected:
                raise DataError("目标切片或判定与归档证据不符")
        if (
            len(history) != row["history_count"]
            or instant(row["last_input_at"])
            != (available[-1] if available else instant(history[-1]["at"]))
            or _digest(history) != row["history_sha256"]
            or _digest(row["features"]) != row["features_sha256"]
            or _digest(row["rule"]) != row["rule_sha256"]
        ):
            raise DataError("回放输入、特征或规则与冻结指纹不一致")
        if row["arms"]:
            if set(row["arms"]) != set(replay.ARMS) or row["refusal"] is not None:
                raise DataError("比较必须是同题两臂")
            for arm in row["arms"].values():
                metrics.check_number(arm["probability"])
                if instant(arm["parameters"]["cutoff_at"]) != cutoff:
                    raise DataError("预测方法截止时间不一致")
        elif not row["refusal"]:
            raise DataError("缺少拒答原因")
        if not concurrent:
            _check_prediction(row, cutoff, available)
        if ready > end and row["resolution"]["status"] == "verified":
            row["archive_resolution"] = row["resolution"]
            row["resolution"] = dict(status="pending", reason="研究终点尚未覆盖完整判定等待期")
    return rows


def _analysis(feed: Feed, rows: list[dict]) -> dict:
    return dict(
        domain=feed.domain,
        source=feed.source,
        limitation=_LIMITS.get(feed.adapter, "仅当前可查的 GitHub Releases，无法恢复删除或撤回。"),
        methods={
            arm: sorted({r["arms"][arm]["method"] for r in rows if r["arms"]})
            for arm in replay.ARMS
        },
        adapter_paired=sum(
            bool(r["arms"]) and r.get("archive_resolution", r["resolution"])["status"] == "verified"
            for r in rows
        ),
        **replay._splits(rows),
        unscored=dict(
            Counter(
                r["resolution"]["reason"] for r in rows if r["resolution"]["status"] != "verified"
            )
        ),
    )


def _build(archive: dict) -> tuple[dict, bytes]:
    replay._check_manifest(archive, VERSION, ADAPTERS)
    datasets, errors = archive["datasets"], archive["errors"]
    if (
        dumps(archive["design"]) != dumps(_design())
        or type(archive["github_attempts"]) is not int
        or not 0 <= archive["github_attempts"] <= GITHUB_LIMIT
    ):
        raise ValueError("补充归档版本、时段、来源或请求计数不符")
    series, used = {}, {}
    samples = []
    for name in ADAPTERS:
        if name in errors:
            continue
        feed = _load_feed(name, datasets[name])
        rows = _samples(feed)
        series[name] = _analysis(feed, rows)
        used[name] = dict(
            rows=len(feed.rows),
            first=feed.rows[0]["at"],
            last=feed.last["at"],
            fetched_at=iso(feed.fetched_at),
            evidence_ids=feed.ids,
            receipts=len(datasets[name]["receipts"]),
        )
        samples.extend(rows)
    if (
        sum(info["receipts"] for name, info in used.items() if name.startswith(expansion.GITHUB))
        > archive["github_attempts"]
    ):
        raise ValueError("GitHub 请求计数少于已归档的回执")
    samples.sort(key=lambda r: (r["cutoff_at"], r["series"]))
    body = b"".join((dumps(row) + "\n").encode() for row in samples)
    complete = not errors and all(s["full"]["paired"] for s in series.values())
    totals = replay._totals(series)
    paired = totals["full"]["paired"]
    report = dict(
        status="ok" if complete else "partial" if paired else "no_sample",
        cohort="replay",
        descriptive_only=True,
        can_claim=False,
        production_eligible=False,
        notice="按系列比较同题基线与专业方法。仅作历史描述，禁止并入前瞻成绩、训练或晋升。",
        protocol=VERSION,
        engine_version=engines.VERSION,
        python=sys.version.split()[0],
        code_sha256=replay._code_sha256(__file__),
        **archive["design"],
        late_inventory_issues=_LATE_ISSUES,
        bootstrap=dict(
            block="calendar_quarter_by_first_paired_cycle", repetitions=5000, seed=0, min_blocks=8
        ),
        github_attempts=archive["github_attempts"],
        samples=len(samples),
        paired=paired,
        adapter_paired=sum(s["adapter_paired"] for s in series.values()),
        totals=totals,
        boundary=sum(s["boundary"] for s in series.values()),
        resolutions=dict(Counter(r["resolution"]["status"] for r in samples)),
        archive_sha256=_digest(archive),
        samples_sha256=sha(body),
        sources=used,
        errors=errors,
        series=series,
    )
    return report, body


def _path(kind: str, digest: str) -> Path:
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("归档摘要格式无效")
    suffix = {"archive": "json", "samples": "jsonl"}[kind]
    return _local(ROOT / f"{kind}-{digest}.{suffix}")


def read_summary() -> dict:
    return json.loads(_local(ROOT / "summary.json").read_bytes())


def run(*, archive_sha256: str | None = None, verify: bool = False) -> dict:
    """Only collection may open SQLite or HTTP. Verify never repairs or publishes."""
    summary = _local(ROOT / "summary.json")
    before = replay._code_sha256(__file__)
    if verify:
        if archive_sha256 is not None:
            raise ValueError("验证与指定归档不能同时使用")
        previous = read_summary()
        archive_sha256 = previous["archive_sha256"]
        if not isinstance(archive_sha256, str):
            raise ValueError("缺少归档指纹")
        replay._check_code(previous.get("code_sha256"), before)
    if archive_sha256 is None:
        archive = _collect()
        archive_sha256 = _digest(archive)
        path = _path("archive", archive_sha256)
        if not path.exists():
            write_json(path, archive)
    archive = replay._read_archive(_path("archive", archive_sha256), archive_sha256)
    report, body = _build(archive)
    replay._check_code(before, report["code_sha256"], during_run=True)
    target = _path("samples", report["samples_sha256"])
    if verify:
        if summary.read_bytes() != (dumps(report) + "\n").encode() or target.read_bytes() != body:
            raise ValueError("离线复算不一致，请检查代码版本、摘要与逐样本记录")
    else:
        atomic(target, body)
        if report["status"] != "ok" and summary.is_file() and read_summary()["status"] == "ok":
            return {**report, "previous_preserved": True}
        write_json(summary, report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--verify", action="store_true", help="只读离线核验当前回放")
    options.add_argument(
        "--archive", dest="archive_sha256", help="指定归档 SHA-256，离线复算并发布"
    )
    try:
        report = run(**vars(parser.parse_args(argv)))
    except replay._CodeChanged as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"补充回放失败，请核对归档和代码版本（{type(exc).__name__}）", file=sys.stderr)
        return 1
    print(
        dumps(
            {
                k: report[k]
                for k in (
                    "status",
                    "samples",
                    "paired",
                    "archive_sha256",
                    "samples_sha256",
                    "github_attempts",
                    "errors",
                )
            }
            | {
                "report": None if report.get("previous_preserved") else str(ROOT / "summary.json"),
                "previous_preserved": report.get("previous_preserved", False),
            }
        )
    )
    return {"ok": 0, "partial": 1, "no_sample": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
