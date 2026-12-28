"""Disambiguate registered indicators and price observations on read-only requests."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

from .package_identity import adapter_key, project_key

_ISO_MONTH = re.compile(r"(?<!\d)(20\d\d)\s*[-/]\s*(0?[1-9]|1[0-2])(?!\d|[-/]\d)")
_MONTH = re.compile(
    r"(?<![\d一二三四五六七八九十])(?:(20\d\d)\s*年\s*)?"
    r"(0?[1-9]|1[0-2]|十[一二]|[一二三四五六七八九十])\s*月(?!\s*\d+\s*日)"
)
_CONDITION = re.compile(
    r"(不低于|不少于|至少|不高于|不超过|至多|高于|超过|大于|低于|小于|少于|>=|<=|≥|≤|>|<)"
    r"\s*([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|[一二两三四五六七八九十]+)"
    r"\s*(万|千)?\s*(人|%|个百分点|美元|usd|元/千克|元/公斤|元)?"
)
_OPERATORS = {
    **dict.fromkeys(("高于", "超过", "大于", ">"), "gt"),
    **dict.fromkeys(("不低于", "不少于", "至少", ">=", "≥"), "ge"),
    **dict.fromkeys(("小于", "低于", "少于", "<"), "lt"),
    **dict.fromkeys(("不高于", "不超过", "至多", "<=", "≤"), "le"),
}


def named_entity(text: str, entity: str, adapter: str) -> bool:
    """Recognize whole project or issuer names in a sentence, never an arbitrary substring."""
    query = unicodedata.normalize("NFKC", text).casefold()
    if re.search(r"排除|不要|不看|并非|不是|除外|\b(?:not|exclude|except)\b", query):
        return False
    if adapter.startswith("tech:github:"):
        repo = adapter.split(":", 2)[2].casefold()
        names = (repo, repo.rsplit("/", 1)[-1])
    elif adapter.startswith("tech:") and adapter.count(":") == 1:
        names = (adapter.split(":")[1].casefold(),)
    elif re.match(r"corporate:\d{10}:", adapter):
        name = unicodedata.normalize("NFKC", entity).casefold()
        short = re.sub(
            r"[, .]+(?:inc|corp|co|incorporated|company|corporation|plc|ltd)\.?(?:/[a-z]{2})?$",
            "",
            name,
        )
        names = (short, short.removesuffix(" com"))
    else:
        return False
    for name in names:
        if len(name) < 2 or name.isdecimal():
            continue
        pieces = [re.escape(part) for part in re.split(r"[._\s-]+", name) if part]
        if not pieces:
            continue
        pattern = r"[._\s-]+".join(pieces)
        if re.search(
            r"(?<![a-z0-9_/-])(?<![a-z0-9]\.)" + pattern + r"(?![a-z0-9_/-]|\.[a-z0-9])",
            query,
        ):
            return True
    return False


def project_scope(text: str, adapter: str) -> bool | None:
    """Resolve a named project before keyword folding can join different names."""
    project = adapter_key(adapter)
    if not project or not text:
        return None
    raw = unicodedata.normalize("NFKC", text).strip()
    if named_entity(raw, project, adapter):
        return True
    token = project_key(raw.removeprefix("tech:"))
    if token and token not in ("pypi", "tech", "python"):
        return token == project
    # A sentence mentioning "myapp" must not turn into the catalog entry
    # "my-app" because punctuation was discarded by the general search.
    flat = re.sub(r"[^a-z0-9]", "", raw.lower())
    if project.replace("-", "") in flat:
        return False
    return None


def _number(value: str) -> Decimal | None:
    if value[0] in "+-0123456789":
        return Decimal(value.replace(",", ""))
    digits = "零一二三四五六七八九"
    value = value.replace("两", "二")
    if len(value) == 1 and value in digits:
        return Decimal(digits.index(value))
    tens, separator, ones = value.partition("十")
    if separator and all(not s or len(s) == 1 and s in digits for s in (tens, ones)):
        return Decimal(10 * digits.index(tens or "一") + digits.index(ones or "零"))
    return None


@dataclass(frozen=True)
class MacroScope:
    adapters: frozenset[str]
    months: frozenset[str]
    conditions: tuple[tuple[str, Decimal | None, str], ...]

    def matches(self, question: dict) -> bool:
        if question["adapter"] not in self.adapters:
            return False
        target = question.get("target", {})
        period = (target.get("period") or "")[:7]
        if self.months and not any(period.endswith(m) for m in self.months):
            return False
        for operator, value, unit in self.conditions:
            if (
                operator != target.get("operator")
                or value is None
                or target.get("threshold") is None
            ):
                return False
            limit = Decimal(str(target["threshold"]))
            scale = target.get("unit")
            if unit == "人" and scale == "千人":
                limit *= 1000
            elif unit and unit != scale:
                return False
            if limit != value:
                return False
        return True


def _conditions(raw: str, *, payroll=False):
    conditions = []
    for direction, number, multiplier, unit in _CONDITION.findall(raw):
        value = _number(number)
        if multiplier and value is not None:
            value *= 10000 if multiplier == "万" else 1000
            if payroll and not unit:
                unit = "人"
        unit = {"美元": "USD", "usd": "USD", "元/公斤": "元/千克"}.get(unit, unit)
        conditions.append((_OPERATORS[direction], value, unit))
    return tuple(conditions)


def macro_scope(text: str) -> MacroScope | None:
    """Return None for generic topic search. Never default a monthly change to a level."""
    raw = unicodedata.normalize("NFKC", text).casefold()
    query = re.sub(r"[\s_-]+", "", raw)
    payroll = any(k in query for k in ("非农", "payroll", "payems"))
    cpi = any(k in query for k in ("cpi", "消费价格指数", "消费者物价", "通胀"))
    if payroll == cpi or re.search(r"失业率|联邦基金|利率决议", query):
        return None
    if re.search(r"排除|不要|不看|并非|不是|除外|\b(?:not|exclude|except)\b", raw):
        return MacroScope(frozenset(), frozenset(), ())
    if re.search(
        r"未季调|非季调|非美国|英国|欧元区|中国|日本|加拿大|澳大利亚|德国|法国|\b(?:uk|eu|china|japan|canada)\b",
        raw,
    ):
        return MacroScope(frozenset(), frozenset(), ())
    if payroll:
        change = r"新增|增减|净增|增量|月增|月减|就业变化|环比|payemschange|change|added"
        level = r"总量|总人数|就业水平|人数水平|payrolls?level"
        options = ("macro:PAYEMS", "macro:PAYEMS_CHANGE")
    else:
        change = r"环比|月增|月度涨幅|月变化|monthovermonth|mom"
        level = r"指数水平|指数点|指数初值|cpiaucsl|cpiu?指数(?!环比|月)|通胀指数(?!环比|月)"
        options = ("macro:CPIAUCSL", "macro:CPI_MOM")
    levels, changes = bool(re.search(level, query)), bool(re.search(change, query))
    adapters = set(options) if levels == changes else {options[int(changes)]}
    if (cpi and re.search(r"核心|corecpi|同比|yearoveryear|yoy", query)) or (
        payroll and "同比" in query
    ):
        adapters.clear()
    months = frozenset(
        f"{year}-{int(_number(month)):02}"
        for year, month in [*_MONTH.findall(raw), *_ISO_MONTH.findall(raw)]
    )
    return MacroScope(frozenset(adapters), months, _conditions(raw, payroll=payroll))


_BAR = re.compile(
    r"(?<![\da-z])(\d+|[一二两三四五六七八九十]+)\s*(秒|分钟|小时|h)\s*"
    r"(?=线|k|bar|candle|收盘|触及|close|touch|$)"
)
_SIDE = {
    "touch": r"盘中|触及|触碰|触达|日高|日低|最高价|最低价|\b(?:touch|intraday)\b",
    "close": r"收盘|收市|\b(?:close|closing)\b",
    "settlement": r"结算|\bsettlement\b",
}


@dataclass(frozen=True)
class PriceScope:
    markets: tuple[str, ...]
    measurements: frozenset[str]
    seconds: frozenset[int]
    conditions: tuple[tuple[str | None, Decimal | None, str], ...]

    def matches(self, question: dict) -> bool:
        adapter = question["adapter"]
        if not adapter.startswith(self.markets):
            return False
        target = question.get("target", {})
        if self.measurements and target.get("measurement") not in self.measurements:
            return False
        if self.seconds:
            suffix = adapter.rsplit(":", 1)[-1]
            step = 86400 if suffix == "settlement" else int(suffix) if suffix.isdecimal() else None
            if step not in self.seconds:
                return False
        for direction, amount, unit in self.conditions:
            if direction and direction != target.get("operator"):
                return False
            if (
                amount is None
                or target.get("threshold") is None
                or Decimal(str(target["threshold"])) != amount
            ):
                return False
            if unit and unit != target.get("unit"):
                return False
        return True


def price_scope(text: str) -> PriceScope | None:
    raw = unicodedata.normalize("NFKC", text).casefold()
    symbols = []
    for name, pattern in (
        ("ETH", r"以太(?:坊|币)|(?<![a-z0-9])eth(?:ereum)?(?![a-z0-9])"),
        ("BTC", r"比特币|(?<![a-z0-9])(?:btc|bitcoin)(?![a-z0-9])"),
    ):
        if re.search(pattern, raw):
            symbols.append(f"price:{name}-USD:")
    silver = re.findall(r"(?<![a-z0-9])ag(\d{4})(?![a-z0-9])", raw)
    if silver:
        symbols.extend(f"price:shfe:ag{number}:" for number in silver)
    elif re.search(r"白银|银价|\bsilver\b", raw):
        symbols.append("price:shfe:ag")
    if not symbols:
        return None
    if re.search(r"排除|不要|不看|并非|不是|除外|\b(?:not|exclude|except)\b", raw):
        symbols.clear()
    if "现货" in raw or re.search(r"\bspot\b", raw):
        symbols = [m for m in symbols if not m.startswith("price:shfe:")]
    if re.search(r"期货|永续|perpetual|futures", raw):
        symbols = [m for m in symbols if m.startswith("price:shfe:")]
    measures = frozenset(k for k, v in _SIDE.items() if re.search(v, raw))
    periods = set()
    if re.search(r"日\s*[k线]|每日|\bdaily\b|\b1d\b", raw):
        periods.add(86400)
    if re.search(r"\bhourly\b", raw):
        periods.add(3600)
    for n, unit in _BAR.findall(raw):
        count = _number(n)
        periods.add(int(count or 0) * {"秒": 1, "分钟": 60, "小时": 3600, "h": 3600}[unit])
    conditions = list(_conditions(raw))
    if not conditions:
        for amount, den in re.findall(
            r"(?:触及|触碰|触达|收盘价|结算价)\s*(\d[\d,]*(?:\.\d+)?)\s*(美元|usd|元/千克|元)?", raw
        ):
            conditions.append((None, _number(amount), "USD" if den in ("美元", "usd") else den))
    return PriceScope(tuple(symbols), measures, frozenset(periods), tuple(conditions))
