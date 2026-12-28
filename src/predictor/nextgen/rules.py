"""独立揭晓。只处理上游完成认证的官方观测，不读取预测、赔率、模型输出或系统时钟。"""

import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from operator import eq, ge, gt, le, lt
from typing import Annotated, Literal, Self
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

Operator = Literal["ge", "gt", "le", "lt", "eq", "occurs"]
Measurement = Literal["first_release", "close", "touch", "settlement", "event", "value"]
Status = Literal["pending", "review", "verified", "void"]
Outcome = Literal[0, 1]
_COMPARE = {"ge": ge, "gt": gt, "le": le, "lt": lt, "eq": eq}


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise ValueError("时间必须带 UTC 时区，请先转换成 UTC")
    return value.astimezone(UTC)


def _timestamp(value: object) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return _utc(value)


def _text(value: str) -> str:
    if not value or value != value.strip() or not value.isprintable():
        raise ValueError("字段不能为空、带首尾空格或含控制字符")
    return value


def _source(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname
    if (
        not host
        or not url.startswith("https://")
        or parsed.netloc.lower() != host
        or "#" in url
        or "\\" in url
        or any(c.isspace() for c in url)
        or not host.isascii()
        or "." not in host
        or not host.rsplit(".", 1)[1].isalpha()
        or any(
            key.lower().replace("-", "_")
            in {
                "api_key",
                "apikey",
                "token",
                "access_token",
                "key",
                "secret",
                "password",
                "authorization",
                "signature",
                "x_amz_signature",
            }
            for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
        )
        or any(
            not label
            or not label.strip("-")
            or label != label.strip("-")
            or not label.replace("-", "").isalnum()
            or len(label) > 63
            for label in host.split(".")
        )
    ):
        raise ValueError("必须是官方 HTTPS 地址，不能带凭据、端口或片段")
    # 此处只做不可接受来源的早期拒绝。官方身份和原件由接入层独立认证。
    for name in (
        "polymarket.com",
        "kalshi.com",
        "manifold.markets",
        "metaculus.com",
        "local",
        "localhost",
    ):
        if host == name or host.endswith("." + name):
            raise ValueError("市场报价、预测平台及本地地址不能作为官方真值来源")
    return url


def _number(value: Decimal) -> Decimal:
    if value and not -100 <= value.adjusted() <= 100:
        raise ValueError("数值超出支持范围")
    return value


def _on_grid(value: Decimal, precision: int) -> bool:
    # 按原始十进制位数判断，不受当前 Decimal 上下文精度和舍入方式影响。
    _, digits, exp = value.as_tuple()
    excess = -exp - precision
    return excess <= 0 or not any(digits[-excess:])


Text = Annotated[str, AfterValidator(_text)]
Source = Annotated[Text, AfterValidator(_source)]
Instant = Annotated[datetime, BeforeValidator(_timestamp)]
Number = Annotated[Decimal, Field(allow_inf_nan=False), AfterValidator(_number)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", revalidate_instances="always")


class _Target(_Frozen):
    subject: Text
    metric: Text
    unit: Text
    measurement: Measurement
    window_start: Instant
    window_end: Instant
    source: Source
    region: Text = "global"
    period: Text | None = None
    event_id: Text | None = None

    @model_validator(mode="after")
    def _window(self) -> Self:
        if self.window_start >= self.window_end:
            raise ValueError("观察窗口必须有正长度，起点早于终点")
        return self


class Rule(_Target):
    """建题时冻结。时间统一 UTC，timezone 记录解释日历边界时采用的原始时区。"""

    claim: Text
    operator: Operator
    threshold: Number | None = None
    timezone: Text = "UTC"
    exceptions: tuple[Text, ...] = ()
    delay_policy: Literal["wait", "review", "void"] = "wait"
    cancel_policy: Literal["void", "review"] = "void"
    revision_policy: Literal["first_release", "final", "exact"] = "first_release"
    version: Text | None = None
    precision: int | None = Field(default=None, ge=0, le=12, strict=True)
    exclusive_group: Text | None = None
    implies: tuple[Text, ...] = ()

    @field_validator("timezone")
    @classmethod
    def _zone(cls, name: str) -> str:
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("未知或本机不支持的 IANA 时区") from exc
        return name

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if (self.measurement == "event") != (self.operator == "occurs"):
            raise ValueError("事件必须使用 occurs，数值观测必须使用比较运算符")
        if (self.threshold is None) != (self.operator == "occurs"):
            raise ValueError("数值比较必须有阈值，事件不能设置阈值")
        if self.measurement == "touch" and self.operator == "eq":
            raise ValueError("仅凭区间高低点无法证明恰好以某价格成交")
        if self.precision is not None and (
            self.threshold is None or not _on_grid(self.threshold, self.precision)
        ):
            raise ValueError("精度仅适用于数值题，阈值必须符合指定的小数位数")
        if self.measurement == "first_release" and self.revision_policy != "first_release":
            raise ValueError("首次公布必须使用 first_release 版本")
        if self.revision_policy == "exact":
            if not self.version:
                raise ValueError("精确版本策略要求填写 version")
        elif self.version is not None and self.version != self.revision_policy:
            raise ValueError("数据版本与修订策略不一致")
        if (self.exclusive_group or self.implies) and not self.event_id:
            raise ValueError("声明互斥或包含关系时必须给出唯一的 event_id")
        if self.event_id in self.implies:
            raise ValueError("事件不能声明包含自身")
        return self

    @property
    def expected_version(self) -> str:
        return self.version or self.revision_policy

    def meets_threshold(self, value: Decimal) -> bool:
        """The same strict or inclusive boundary applies to alerts and adjudication."""
        if self.threshold is None or self.operator == "occurs":
            raise ValueError("事件题没有数值阈值")
        return _COMPARE[self.operator](value, self.threshold)

    def touches(self, bar: dict) -> bool:
        """Test the traded extreme of one complete candle, without creating a result."""
        if self.measurement != "touch":
            raise ValueError("只有盘中触及题可以比较区间高低点")
        field = "high" if self.operator in ("gt", "ge") else "low"
        return self.meets_threshold(Decimal(str(bar[field])))


class Observation(_Target):
    """单项已认证事实。证据 ID 必须可在上游查回原件、来源、版本及提取记录。"""

    evidence_id: Text
    published_at: Instant
    available_at: Instant
    retrieved_at: Instant
    version: Text
    value: StrictBool | Number | None = None
    kind: Literal["value", "cancelled", "delayed", "exception"] = "value"
    observed_at: Instant | None = None
    statistic: Literal["high", "low"] | None = None
    complete: StrictBool = False
    exceptions_checked: StrictBool = False

    @model_validator(mode="after")
    def _valid(self) -> Self:
        if not self.published_at <= self.available_at <= self.retrieved_at:
            raise ValueError("时间顺序应为发布、首次可得、获取")
        if self.observed_at is not None and self.observed_at > self.published_at:
            raise ValueError("观测不能晚于证据发布时间")
        if self.kind != "value":
            if self.value is not None or self.statistic is not None:
                raise ValueError("延期、取消和例外通知不能同时携带结果")
            return self
        if self.value is None or (self.measurement == "event") != isinstance(self.value, bool):
            raise ValueError("事件结果必须为布尔值，其他结果必须为有限数值")
        if (self.statistic is not None) != (self.measurement == "touch"):
            raise ValueError("盘中触及必须注明 high 或 low，其他口径不能使用极值")
        return self


class Resolution(_Frozen):
    status: Status
    outcome: Outcome | None = None
    reason: Text
    evidence_ids: tuple[Text, ...] = ()

    @field_validator("outcome", mode="before")
    @classmethod
    def _outcome(cls, value: object) -> object:
        if value is not None and type(value) is not int:
            raise ValueError("标签必须是整数 0 或 1")
        return value

    @model_validator(mode="after")
    def _valid(self) -> Self:
        if (self.status == "verified") != (self.outcome is not None):
            raise ValueError("只有核验通过才能给出二元结果")
        if self.status in {"verified", "void"} and not self.evidence_ids:
            raise ValueError("核验或作废需要可追溯证据")
        return self


def _series(target: _Target) -> tuple:
    return (
        target.subject,
        target.metric,
        target.unit,
        target.region,
        target.measurement,
        target.period,
    )


def _relevant(rule: Rule, obs: Observation) -> bool:
    if (
        _series(rule) != _series(obs)
        or rule.event_id != obs.event_id
        or (rule.window_start, rule.window_end) != (obs.window_start, obs.window_end)
        or obs.version != rule.expected_version
    ):
        return False
    if rule.measurement == "touch" and obs.kind == "value":
        return obs.statistic == ("high" if rule.operator in {"gt", "ge"} else "low")
    return True


def _coinbase_candle(target: _Target) -> bool:
    return (
        target.measurement in {"touch", "close"}
        and target.source == f"https://api.exchange.coinbase.com/products/{target.subject}/candles"
    )


def _candle_step(target: _Target) -> timedelta | None:
    """只识别 Feeds.coinbase 的完整成交桶。其他指标不能靠去掉后缀变成同一行情。"""
    if not _coinbase_candle(target) or target.unit != "USD":
        return None
    match = re.fullmatch(r"([A-Z0-9]{2,10}-USD) (60|300|900|3600|21600|86400)s", target.metric)
    if not match or match[1] != target.subject:
        return None
    step = timedelta(seconds=int(match[2]))
    span = target.window_end - target.window_start
    if (target.window_start - datetime(1970, 1, 1, tzinfo=UTC)) % step or span % step:
        return None
    if target.measurement == "close" and span != step:
        return None
    return step


def _sufficient(rule: Rule, obs: Observation) -> bool:
    if rule.exceptions and not obs.exceptions_checked:
        return False
    if rule.measurement == "event" and obs.value is True:
        return (
            obs.observed_at is not None and rule.window_start <= obs.observed_at < rule.window_end
        )
    # 未覆盖到期末的公告、价格快照和不完整的检索不能证明整个窗口未发生。
    if obs.published_at < rule.window_end:
        return False
    if rule.measurement in {"event", "touch"} and not obs.complete:
        return False
    if _coinbase_candle(rule) and (
        not obs.complete or obs.value <= 0 or _candle_step(rule) is None
    ):
        return False
    if rule.precision is not None and not _on_grid(obs.value, rule.precision):
        return False
    if rule.measurement in {"event", "close", "settlement"} and obs.observed_at is not None:
        return obs.observed_at == rule.window_end
    if obs.observed_at is not None and not rule.window_start <= obs.observed_at <= rule.window_end:
        return False
    return True


def resolve(rule: Rule, observations: Iterable[Observation], *, now: datetime) -> Resolution:
    """按冻结目标及当时可取得的证据判定。无 IO，重复、乱序输入不改变结果。"""
    now = _utc(now)
    if not isinstance(rule, Rule):
        raise TypeError("请传入已冻结的 Rule")
    rule = Rule.model_validate(rule)
    if now < rule.window_end:
        return Resolution(status="pending", reason="观察窗口尚未结束")
    relevant: list[Observation] = []
    for item in observations:
        if not isinstance(item, Observation):
            raise TypeError("只接受上游认证并校验过的 Observation")
        obs = Observation.model_validate(item)
        if obs.retrieved_at <= now and _relevant(rule, obs):
            relevant.append(obs)

    def result(status: Status, reason: str, outcome: Outcome | None = None) -> Resolution:
        return Resolution(
            status=status,
            reason=reason,
            outcome=outcome,
            evidence_ids=tuple(sorted({o.evidence_id for o in relevant})),
        )

    if not relevant:
        return result("pending", "尚无匹配主体、指标、窗口、地区、口径和版本的可用观测")
    if any(o.source != rule.source for o in relevant):
        return result("review", "证据来源与冻结的官方地址不符")
    if any(o.kind == "exception" for o in relevant):
        return result("review", "存在例外情形，需核对原始规则和证据")
    values = [o for o in relevant if o.kind == "value"]
    if any(o.kind == "cancelled" for o in relevant):
        if values:
            return result("review", "取消通知与实际观测冲突")
        return result(rule.cancel_policy, "官方确认取消，按冻结的取消策略处理")
    delays = [o for o in relevant if o.kind == "delayed"]
    if delays:
        if values and max(o.published_at for o in delays) >= min(o.published_at for o in values):
            return result("review", "延期通知与数据发布顺序冲突")
        if rule.delay_policy != "wait":
            return result(rule.delay_policy, "官方确认延期，按冻结的延期策略处理")
        if not values:
            return result("pending", "官方已延期，等待原观察期的正式数据")
    if len({o.value for o in values}) > 1:
        return result("review", "同一目标和版本存在不同观测值，需复核原件")
    if not values or not all(_sufficient(rule, o) for o in values):
        return result("pending", "证据不能确认发生时刻、完整覆盖、例外排除或期末结果")
    value = min((o.value for o in values), key=str)
    if rule.operator == "occurs":
        return result("verified", "官方事件证据符合冻结窗口和口径", int(value))
    passed = rule.meets_threshold(value)
    return result(
        "verified",
        f"官方观测 {value} {rule.unit}，条件 {rule.operator} {rule.threshold} 判定为{int(passed)}",
        int(passed),
    )


def _possible(left: Rule, right: Rule) -> set[tuple[bool, bool]]:
    """按两个阈值分割数轴。相邻刻度之间的开区间没有可取值。"""
    if left.measurement == "event":
        return {(False, False), (True, True)}
    signs = {(-1, -1), (1, 1)}
    interior = True
    if left.precision is not None:
        # 十进制转整数刻度，用整数运算避免 Decimal 有效位数造成大阈值误差。
        def ticks(value: Decimal) -> int:
            numerator, denominator = value.as_integer_ratio()
            return (numerator * 10**left.precision) // denominator

        interior = abs(ticks(left.threshold) - ticks(right.threshold)) > 1
    if left.threshold == right.threshold:
        signs.add((0, 0))
    elif left.threshold < right.threshold:
        signs.update({(0, -1), (1, 0)})
        if interior:
            signs.add((1, -1))
    else:
        signs.update({(-1, 0), (0, 1)})
        if interior:
            signs.add((-1, 1))
    return {(_COMPARE[left.operator](a, 0), _COMPARE[right.operator](b, 0)) for a, b in signs}


def _identity(target: _Target) -> tuple:
    return target.subject, target.source, target.unit, target.region, target.period


def same_observation_scope(left: Rule, right: Rule) -> bool:
    # Compare registered questions only. _identity and the authoritative
    # observation check must still bind the exact endpoint of each question.
    if (
        left.metric == right.metric == "stable_release"
        and left.measurement == right.measurement == "event"
        and all(r.source == f"https://pypi.org/pypi/{r.subject}/json" for r in (left, right))
    ):
        from .package_identity import project_key

        project = project_key(left.subject)
        if not project or project != project_key(right.subject):
            return False
        right = right.model_copy(update={"source": left.source, "subject": left.subject})
    return (
        _identity(left) == _identity(right)
        and left.timezone == right.timezone
        and left.expected_version == right.expected_version
        and left.precision == right.precision
        and set(left.exceptions) == set(right.exceptions)
    )


def _traded_overlap(left: _Target, right: _Target) -> bool:
    """已核验的每根桶都有正成交量。交集必须覆盖至少一根完整桶。"""
    start = max(left.window_start, right.window_start)
    end = min(left.window_end, right.window_end)
    if start >= end:
        return False
    a, b = _candle_step(left), _candle_step(right)
    # 支持的周期逐级整除，两个窗口的边界都落在较细的 UTC 网格上。
    return a is not None and b is not None and end - start >= min(a, b)


def _contains(outer: _Target, inner: _Target) -> bool:
    return outer.window_start <= inner.window_start and inner.window_end <= outer.window_end


def price_observation_conflict(left: Observation, right: Observation) -> str | None:
    """核对已认证的行情原值。调用方须先核对冻结规则中的例外、时区和精度。"""
    if _identity(left) != _identity(right) or left.version != right.version:
        return None
    if not _traded_overlap(left, right):
        return None
    for obs in (left, right):
        if (
            obs.kind != "value"
            or not obs.complete
            or not obs.exceptions_checked
            or obs.observed_at != obs.window_end
            or obs.value <= 0
        ):
            return None
    if left.measurement == right.measurement == "close":
        if left.window_end == right.window_end and left.value != right.value:
            return "同一市场同一时刻结束的成交桶收盘价不同"
        return None
    for bound, other in ((left, right), (right, left)):
        if bound.measurement != "touch":
            continue
        # 反向极值共同约束交集。比较两个高点或两个低点则需要整个子窗口。
        if bound.statistic == other.statistic and not _contains(bound, other):
            continue
        if other.measurement == "close" and other.window_end > bound.window_end:
            continue
        if (bound.statistic == "high" and other.value > bound.value) or (
            bound.statistic == "low" and other.value < bound.value
        ):
            return "同一市场的成交超出覆盖窗口的最高价或最低价"
    return None


def check_pair(
    left: Rule,
    left_outcome: Outcome | None,
    right: Rule,
    right_outcome: Outcome | None,
) -> str | None:
    """返回需要复核的矛盾原因。未决或不可比不报错，不从另一道题推填结果。"""
    if left_outcome is None or right_outcome is None:
        return None
    if any(type(x) is not int or x not in (0, 1) for x in (left_outcome, right_outcome)):
        raise ValueError("仅检查已核验的整数 0/1 标签")
    if (
        left.exclusive_group
        and left.exclusive_group == right.exclusive_group
        and left.event_id != right.event_id
        and left_outcome
        and right_outcome
    ):
        return "互斥事件同时成立"
    if (
        left_outcome
        and not right_outcome
        and right.event_id in left.implies
        or right_outcome
        and not left_outcome
        and left.event_id in right.implies
    ):
        return "显式包含关系矛盾，前件为真而后件为假"
    if not same_observation_scope(left, right):
        return None
    shared = _traded_overlap(left, right)
    if not shared and (
        left.metric != right.metric or _coinbase_candle(left) or _coinbase_candle(right)
    ):
        return None
    if {left.measurement, right.measurement} == {"close", "touch"}:
        close, hit, c, h = (
            (left, right, left_outcome, right_outcome)
            if left.measurement == "close"
            else (right, left, right_outcome, left_outcome)
        )
        # 若触及窗口只覆盖收盘桶末段，末段本身必须能证明有成交。
        if (
            not h
            and (_contains(hit, close) or (shared and close.window_end <= hit.window_end))
            and (bool(c), False) not in _possible(close, hit)
        ):
            return "同一市场的收盘成交意味着该窗口已触及阈值"
        return None
    if left.measurement != right.measurement:
        return None
    if left.measurement == "event" and left.event_id != right.event_id:
        return None
    same_window = (left.window_start, left.window_end) == (right.window_start, right.window_end)
    if same_window and (left.operator, left.threshold) == (right.operator, right.threshold):
        return "同一事件的重复题结果相反" if left_outcome != right_outcome else None
    possible = _possible(left, right)
    if left.measurement not in {"event", "touch"}:
        same_close = shared and left.window_end == right.window_end
        if (same_window or same_close) and (left_outcome, right_outcome) not in possible:
            return "同一观测的阈值条件与结果互相矛盾"
        return None
    # 事件和触及题为窗口内的存在量词。高点和低点可以发生在不同时刻。
    if (
        _contains(right, left)
        and left_outcome
        and not right_outcome
        and (True, False) not in possible
        or _contains(left, right)
        and right_outcome
        and not left_outcome
        and (False, True) not in possible
    ):
        return "窗口或阈值包含关系矛盾，较窄条件成立而较宽条件不成立"
    if (
        (same_window or shared)
        and not left_outcome
        and not right_outcome
        and (False, False) not in possible
    ):
        return "共同成交无法同时满足两个窗口的未触及条件"
    return None
