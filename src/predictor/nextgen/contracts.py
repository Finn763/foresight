"""Translate authorized time series into executable contracts, never from title text alone."""

from __future__ import annotations

import math
import statistics
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from .common import instant, iso, key
from .db import Ledger
from .events import event, register, timeline
from .rules import Rule
from .sources import NY, DataError, Feed, _day

# Official calendar snapshots. Do not assume a generic "first Friday" on holidays.
# https://www.bls.gov/schedule/news_release/{empsit,cpi}.htm
# https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
EMPLOYMENT_2027 = (8, 5, 5, 2, 7, 4, 2, 6, 3, 8, 5, 3)
CPI_2027 = (13, 11, 10, 13, 12, 10, 14, 11, 14, 14, 10, 10)
# The October meeting concerns monetary-policy strategy, not a scheduled rate decision.
FED_2027 = ("01-27", "03-17", "04-28", "06-09", "07-28", "09-15", "11-17")
LABELS = {"gt": "高于", "ge": "不低于", "lt": "低于", "le": "不高于", "eq": "等于"}
TOPICS = {
    "tech": ["人工智能", "软件交付"],
    "corporate": ["企业披露", "监管"],
    "supply": ["供应链"],
    "macro": ["美国经济"],
    "price": ["价格", "数字资产"],
}


def _calendar_metric(feed: Feed, now: datetime) -> tuple[str, datetime, str]:
    if feed.metric == "DFEDTARU":
        for m in FED_2027:
            meeting = date.fromisoformat(f"2027-{m}")
            decision = _day(meeting.isoformat(), 14)
            if decision > now:
                return (
                    (meeting + timedelta(days=1)).isoformat(),
                    decision,
                    "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
                )
        raise DataError("official Fed calendar needs refreshing")
    prior = date.fromisoformat(feed.last["period"])
    target = (prior.replace(day=28) + timedelta(days=4)).replace(day=1)
    release = (target.replace(day=28) + timedelta(days=4)).replace(day=1)
    if release.year != 2027:
        raise DataError("official BLS calendar needs refreshing")
    cpi = feed.metric == "CPIAUCSL"
    release = release.replace(day=(CPI_2027 if cpi else EMPLOYMENT_2027)[release.month - 1])
    return (
        target.isoformat(),
        _day(release.isoformat(), 8, 30),
        ("https://www.bls.gov/schedule/news_release/" + ("cpi" if cpi else "empsit") + ".htm"),
    )


def _fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M UTC")


@dataclass(frozen=True)
class Proposal:
    feed: Feed
    rule: Rule
    deadline: datetime
    cluster: str
    topics: list[str]
    params: dict

    def enroll(self, db: Ledger, cohort="autonomous", *, tx=None) -> str:
        with nullcontext(tx) if tx is not None else db.tx(write=True) as t:
            stamp = db.now()
            calendar_record = None
            if self.feed.domain == "macro":
                from . import calendars

                url = calendars.SOURCES[self.feed.metric]
                snapshot = calendars._head(t, url, stamp)
                if snapshot:
                    (_, scheduled, _), calendar_record, manual = calendars.for_enrollment(
                        t, self.feed.metric, self.rule.period, instant(stamp)
                    )
                    expected = (
                        self.rule.window_start
                        if self.feed.metric == "DFEDTARU"
                        else self.rule.window_end
                    )
                    limit = (
                        _day(scheduled.astimezone(NY).date().isoformat())
                        if manual
                        else scheduled - timedelta(minutes=1)
                    )
                    if scheduled != expected or self.deadline != limit:
                        raise DataError("建题时间已不匹配官方日历，需重新取数")
            eid = event(
                t,
                stamp,
                entity=self.feed.entity,
                subject_key=self.cluster,
                title=self.feed.title,
                domain=self.feed.domain,
                summary=self.feed.evidence[0]["summary"],
                topics=self.topics,
            )
            for doc in self.feed.evidence:
                timeline(t, eid, stamp, "evidence", doc["summary"], doc["id"])
            if calendar_record:
                timeline(t, eid, stamp, "calendar", "签发前已核对官方日程", calendar_record)
            return register(
                db,
                eid,
                self.rule,
                deadline=self.deadline,
                adapter=self.feed.adapter,
                params=self.params,
                cohort=cohort,
                tx=t,
            )


def live_proposal(db: Ledger, feed: Feed, **kwargs) -> Proposal:
    """Use a validated live calendar when present. Enrollment checks its clock again."""
    calendar = None
    manual = False
    if feed.domain == "macro":
        from . import calendars

        with db.tx() as t:
            if calendars._head(t, calendars.SOURCES[feed.metric], db.now()):
                last = date.fromisoformat(feed.last["period"])
                target = (
                    None
                    if feed.metric == "DFEDTARU"
                    else (last.replace(day=28) + timedelta(days=4)).replace(day=1)
                )
                calendar, _, manual = calendars.for_enrollment(t, feed.metric, target, db.clock())
    item = propose(feed, now=db.clock(), _calendar=calendar, **kwargs)
    if manual:
        from dataclasses import replace

        limit = _day(calendar[1].astimezone(NY).date().isoformat())
        if limit <= db.clock() + timedelta(minutes=2):
            raise DataError("too late for manual schedule")
        item = replace(
            item,
            deadline=limit,
            params={**item.params, "calendar_basis": "BLS + OMB 2027, date guard"},
        )
    return item


def propose(
    feed: Feed,
    *,
    now: datetime,
    days: int | None = None,
    steps: int | None = None,
    operator: str | None = None,
    threshold: float | str | None = None,
    measurement: str | None = None,
    until: datetime | None = None,
    _calendar: tuple | None = None,
) -> Proposal:
    """Default thresholds are ex ante rules computed from public data only."""
    from .series import bls_changes, commitments, specialist

    module = specialist(feed.adapter)
    if operator is None:
        operator = "le" if module is commitments else "gt"
    if module:
        return module.propose(
            feed,
            now=now,
            days=days,
            steps=steps,
            operator=operator,
            threshold=threshold,
            measurement=measurement,
            until=until,
            **({"_calendar": _calendar} if module is bls_changes else {}),
        )
    now = instant(now)
    if now < feed.fetched_at or now - feed.fetched_at > timedelta(minutes=20):
        raise DataError("proposal needs a fresh observation")
    if operator not in LABELS:
        raise ValueError("unsupported comparator")
    if (days is not None and (type(days) is not int or not 1 <= days <= 365)) or (
        steps is not None and (type(steps) is not int or not 1 <= steps <= 250)
    ):
        raise ValueError("invalid horizon")
    if until is not None:
        until = instant(until)
    subject = feed.entity.name
    label = LABELS[operator]
    params = {"instrument": feed.adapter, "parser": "facts-v1"}
    topics = list(TOPICS[feed.domain])
    local = "UTC"
    period = None
    precision = feed.precision
    rev = "first_release"
    if feed.domain in ("tech", "corporate") or feed.adapter == "supply:bis":
        if measurement not in (None, "event") or threshold is not None or steps is not None:
            raise ValueError("event contracts accept only an event window")
        measurement, operator, precision, rev = "event", "occurs", None, "final"
        if feed.domain == "tech":
            span = days or 14
            condition = "PyPI 可下载、未撤回且版本号为三段纯数字的新版本"
            exception = "仅按截止后首次完整快照中可下载文件的最早上传时间，剔除预览、撤回及重传"
        elif feed.domain == "corporate":
            span = days or 35
            condition = f"SEC EDGAR 接收的 {feed.metric.removeprefix('SEC ')} 披露"
            exception = "按 EDGAR acceptanceDateTime，剔除修订表单，不推断披露背后的交易是否完成"
        else:
            span = days or 10
            condition = "Federal Register 发布的 BIS 最终规则"
            exception = (
                "仅文档类别 Rule、机构 BIS，按公报刊登日，排除更正通知，发布不代表政策已生效"
            )
            topics.append("出口管制")
            local = "America/New_York"
        start = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        if feed.adapter == "supply:bis":
            start = _day((now.astimezone(NY).date() + timedelta(days=1)).isoformat())
        end = until or start + timedelta(days=span)
        if feed.adapter == "supply:bis" and until is None:
            end = _day((start.astimezone(NY).date() + timedelta(days=span)).isoformat())
        deadline = end
        claim = f"{subject} 在 {_fmt(start)} 至 {_fmt(end)}（不含）之间会有{condition}吗？"
        # Multiple horizons about the next release share one event.
        cluster = key("cycle", feed.metric, feed.last["at"])
    elif feed.domain == "price":
        measurement = measurement or "close"
        if measurement not in ("close", "touch"):
            raise ValueError("spot candles cannot certify a settlement price")
        if days and steps:
            raise ValueError("use steps or days, not both")
        step = feed.granularity
        last = instant(feed.last["at"])
        h = steps or (math.ceil((days or 7) * 86400 / step) + 1 if days or step == 86400 else 8)
        end = until or last + timedelta(seconds=h * step)
        if (
            int(end.timestamp()) % step
            or end.microsecond
            or not 1 <= (end - last).total_seconds() / step <= 250
        ):
            raise ValueError("exchange end must be an aligned, observable candle boundary")
        start = (
            end - timedelta(seconds=step)
            if measurement == "close"
            else last + timedelta(seconds=step)
        )
        if start >= end:
            raise ValueError("need a future complete candle for touch")
        deadline = end
        if threshold is None:
            prev = Decimal(feed.last["value"])
            tick = Decimal(1000 if prev > 10000 else 100 if prev > 1000 else 1)
            threshold = (prev / tick).quantize(Decimal(1), rounding=ROUND_HALF_UP) * tick
        if Decimal(str(threshold)) <= 0:
            raise ValueError("positive price threshold required")
        rev = "final"
        if measurement == "close":
            claim = f"{feed.title} 截至 {_fmt(end)} 的最后一根 {step} 秒 K 线收盘价会{label} {threshold} 美元吗？"
        else:
            claim = f"{feed.title} 在 {_fmt(start)} 至 {_fmt(end)}（不含）之间是否有成交价{label} {threshold} 美元？"
        exception = "仅统计指定交易所成交，缺失或未收盘的观察区间不判定，完整收盘后至少等待两分钟"
        cluster = key("close", feed.entity.external_id, iso(end))
    else:
        if measurement not in (None, "first_release") or any(
            x is not None for x in (steps, days, until)
        ):
            raise ValueError("release questions follow their official calendar")
        measurement = "first_release"
        local = "America/New_York"
        if feed.domain == "macro":
            period, scheduled, calendar = _calendar or _calendar_metric(feed, now)
            params["calendar"] = calendar
            end = scheduled
            if feed.metric == "DFEDTARU":
                end = _day(period)
            deadline = scheduled - timedelta(minutes=1)
            if threshold is None:
                threshold = feed.last["value"]
            suffix = "（议息次日生效值）" if feed.metric == "DFEDTARU" else ""
            title = period if feed.metric == "DFEDTARU" else period[:7]
            claim = (
                f"{title} {feed.title}{suffix}的首次公布值会{label} {threshold} {feed.unit} 吗？"
            )
            exception = "按 ALFRED 初值，观察期和首次版本必须吻合，较新修订不替换首发，提前发布需重新审核可用时间"
            topics.append(
                "货币政策"
                if feed.metric == "DFEDTARU"
                else "物价"
                if feed.metric == "CPIAUCSL"
                else "就业"
            )
        else:
            if not feed.next_release:
                raise DataError("missing release date")
            end = feed.next_release
            # A holiday exception can bring publication forward. Stop forecasting the day before.
            deadline = _day(end.astimezone(NY).date().isoformat())
            period = (date.fromisoformat(feed.last["period"]) + timedelta(days=7)).isoformat()
            if threshold is None:
                y = [row["value"] for row in feed.rows]
                expected = y[-1] + statistics.median(
                    [y[-52 * i] - y[-52 * i - 1] for i in range(1, 6)]
                )
                threshold = round(expected / 50) * 50
            params["calendar"] = "https://ir.eia.gov/ngs/wngsr.csv"
            claim = f"截至 {period} 当周，美国本土 48 州地下天然气工作气量初值会{label} {threshold} Bcf 吗？"
            exception = "仅按对应调查周的 EIA 周报，修订标记或历史表与首报冲突时送复核"
            topics.append("天然气")
        start = scheduled if feed.metric == "DFEDTARU" else _day(period)
        cluster = key("period", feed.metric, period)
    if deadline <= now + timedelta(minutes=2):
        raise DataError("too late for prospective issue")
    rule = Rule(
        subject=subject,
        claim=claim,
        metric=feed.metric,
        operator=operator,
        threshold=threshold,
        unit=feed.unit,
        window_start=start,
        window_end=end,
        timezone=local,
        source=feed.source,
        exceptions=(exception,),
        delay_policy="wait",
        cancel_policy="review",
        revision_policy=rev,
        measurement=measurement,
        period=period,
        event_id=cluster,
        precision=precision,
        region="US" if feed.domain in ("corporate", "macro", "supply") else "global",
    )
    return Proposal(feed, rule, deadline, cluster, topics, params)


def observed_in_window(rule: Rule, feed: Feed) -> bool:
    """Only a positive observation can stop an open event or touch question."""
    if rule.measurement == "event":
        return any(rule.window_start <= instant(row["at"]) < rule.window_end for row in feed.rows)
    if rule.measurement == "touch":
        return any(
            rule.touches(row)
            for row in feed.rows
            if rule.window_start < instant(row["at"]) <= rule.window_end
        )
    return False


def features(rule: Rule, feed: Feed, *, cutoff: datetime) -> dict:
    """Use exactly the metric and window the verifier receives, with no title parsing."""
    cutoff = instant(cutoff)
    if (
        feed.source != rule.source
        or feed.metric != rule.metric
        or feed.entity.name != rule.subject
        or feed.unit != rule.unit
    ):
        raise DataError("adapter and frozen contract disagree")
    if feed.fetched_at > cutoff or cutoff - feed.fetched_at > timedelta(minutes=20):
        raise DataError("missing current as-of snapshot")
    if rule.measurement == "first_release" and feed.revised:
        raise DataError("拒绝将修订值作为初值")
    from .series import expansion, specialist

    module = specialist(feed.adapter)
    if module and module is not expansion:
        return module.features(rule, feed, cutoff=cutoff)
    if feed.adapter in (expansion.FDA, expansion.FDIC):
        return expansion.registry_features(rule, feed, cutoff=cutoff)
    base = dict(
        domain=feed.domain,
        metric=rule.metric,
        operator=rule.operator,
        threshold=str(rule.threshold) if rule.threshold is not None else None,
        measurement=rule.measurement,
        precision=rule.precision,
    )
    if rule.measurement == "event":
        dates = [instant(row["at"]) for row in feed.rows]
        if observed_in_window(rule, feed):
            raise DataError("event already observed; no further forecasts")
        if not dates:
            raise DataError("发行或申报目录没有可供估计的历史记录")
        if max(dates) > cutoff:
            raise DataError("future event in sample")
        history = [(b - a).total_seconds() / 86400 for a, b in zip(dates, dates[1:])]
        origin = max(cutoff, rule.window_start)
        return dict(
            **base,
            history=history,
            time_unit="days",
            age_steps=(origin - max(dates)).total_seconds() / 86400,
            horizon_steps=(rule.window_end - origin).total_seconds() / 86400,
        )
    history = [row["value"] for row in feed.rows]
    if feed.domain == "price":
        interval = feed.granularity
        last = instant(feed.last["at"])
        remaining = (rule.window_end - last).total_seconds() / interval
        if remaining <= 0 or not remaining.is_integer():
            raise DataError("price horizon unavailable")
        if rule.measurement == "touch":
            offset = max(0, (rule.window_start - last).total_seconds() / interval)
            if offset != int(offset):
                raise DataError("unaligned observation window")
            base["start_offset_steps"] = int(offset)
            if feed.coverage_start > rule.window_start:
                raise DataError("touch history incomplete")
            if observed_in_window(rule, feed):
                raise DataError("barrier already reached")
            base.update(highs=[x["high"] for x in feed.rows], lows=[x["low"] for x in feed.rows])
        return dict(**base, history=history, horizon_steps=int(remaining))
    if feed.last["period"] >= rule.period:
        raise DataError("target period has already been released")
    if feed.domain == "supply":
        base["season_steps"] = 52
        if date.fromisoformat(feed.last["period"]) + timedelta(days=7) != date.fromisoformat(
            rule.period
        ):
            raise DataError("incorrect weekly forecast horizon")
    if feed.metric == "DFEDTARU":
        # End-of-month policy observations form a monthly comparison class, not daily duplicates.
        by_month = {row["period"][:7]: row["value"] for row in feed.rows}
        history = list(by_month.values())
    elif feed.domain == "macro":
        expected = date.fromisoformat(rule.period)
        begin = len(feed.rows)
        for row in reversed(feed.rows):
            month = date.fromisoformat(row["period"])
            if (
                month.day != 1
                or (month.replace(day=28) + timedelta(days=4)).replace(day=1) != expected
            ):
                break
            if date.fromisoformat(row["vintage"]) > cutoff.astimezone(NY).date():
                raise DataError("宏观初值尚不可得")
            begin -= 1
            expected = month
        if begin == len(feed.rows):
            raise DataError("官方月度初值与预测期不相邻，禁止跨缺月建模")
        if begin:
            # Earlier continuous stretches contribute valid lag pairs only. No value is
            # imputed at the gap, and the current reference period remains a suffix.
            prior = []
            last = None
            for row in feed.rows[:begin]:
                month = date.fromisoformat(row["period"])
                if (
                    month.day != 1
                    or (last and month <= last)
                    or date.fromisoformat(row["vintage"]) > cutoff.astimezone(NY).date()
                ):
                    raise DataError("月度分段时间不合法")
                if not last or (last.replace(day=28) + timedelta(days=4)).replace(day=1) != month:
                    prior.append([])
                prior[-1].append(row["value"])
                last = month
            if last >= expected:
                raise DataError("月度分段重叠")
            base["prior_segments"] = prior
        history = history[begin:]
    return dict(**base, history=history, horizon_steps=1)
