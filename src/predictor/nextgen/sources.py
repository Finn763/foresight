"""First-party source adapters. No prediction-market client is imported here.

Only validated fields leave the parsers. The schema sent to independent research is smaller
than the HTTP response: for example, we discard release notes, page HTML and advertisements.
"""

from __future__ import annotations

import csv
import json
import math
import re
import time
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import unquote, urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx

from predictor.config import Settings

from .common import dumps, instant, iso, key, sha
from .db import Ledger
from .events import Identity
from .evidence import EvidenceStore, Source, clean_url
from .package_identity import project_key

NY = ZoneInfo("America/New_York")
FRED = "https://api.stlouisfed.org/fred/series/observations"
GAS = "https://ir.eia.gov/ngs/"
FR = "https://www.federalregister.gov/api/v1/documents.json"
SERIES = {
    "UNRATE": ("美国季调失业率 U-3", "%", "LNS14000000", 1),
    "PAYEMS": ("美国季调非农就业人数", "千人", "CES0000000001", 0),
    "CPIAUCSL": ("美国季调 CPI-U 指数", "1982–84=100", "CUSR0000SA0", 3),
    "DFEDTARU": ("联邦基金利率目标区间上限", "%", None, 2),
}
HOSTS = {
    "api.stlouisfed.org",
    "api.bls.gov",
    "www.bls.gov",
    "www.federalreserve.gov",
    "data.sec.gov",
    "pypi.org",
    "api.exchange.coinbase.com",
    "ir.eia.gov",
    "www.eia.gov",
    "www.federalregister.gov",
    "api.github.com",
    "api.fda.gov",
    "api.fdic.gov",
    "www.top500.org",
    "www.shfe.com.cn",
    "opendata.stb.gov",
}


class DataError(ValueError):
    """Missing, stale or incompatible observations are never translated to a negative label."""


class IndexPending(DataError):
    """A covered, otherwise valid index is still inside its predetermined grace period."""


class Conflict(DataError):
    """Cross-source discrepancy requiring review."""


class UnlistedVersion(Conflict):
    """The project header names a version absent from its own release map."""


class RateLimited(ConnectionError):
    """An upstream deadline, not a suggestion to keep retrying during the same cycle."""

    def __init__(self, host: str, until: datetime):
        self.retry_at = iso(until)
        super().__init__(f"{host} 限流，等待至 {self.retry_at}")


def retry_after(headers, status: int, now: datetime) -> datetime | None:
    if status not in (403, 429, 503):
        return None
    raw = headers.get("retry-after")
    times = []
    if raw:
        try:
            times.append(
                now + timedelta(seconds=int(raw))
                if raw.isdecimal()
                else instant(parsedate_to_datetime(raw))
            )
        except (ValueError, TypeError, OverflowError):
            pass
    if headers.get("x-ratelimit-remaining") == "0":
        try:
            times.append(datetime.fromtimestamp(int(headers["x-ratelimit-reset"]), UTC))
        except (ValueError, KeyError, OSError, OverflowError):
            times.append(now + timedelta(hours=1))
    if not times and status != 429:
        return None
    # Bounds for corrupt response clocks are conservative, including one second of skew.
    until = max([now + timedelta(minutes=1), *times])
    if until > now + timedelta(days=7):
        raise DataError("来源限流截止时间异常，暂停请求并检查时钟")
    return until + timedelta(seconds=1)


@dataclass(frozen=True)
class Response:
    url: str
    data: bytes
    fetched_at: datetime
    server_at: datetime | None

    def json(self):
        return json.loads(self.data.decode("utf-8-sig"), parse_float=str)


@dataclass(frozen=True)
class Feed:
    adapter: str
    domain: str
    entity: Identity
    title: str
    metric: str
    unit: str
    source: str
    rows: list[dict]
    evidence: list[dict]
    fetched_at: datetime
    precision: int = 0
    next_release: datetime | None = None
    revised: bool = False
    granularity: int = 0
    coverage_start: datetime | None = None

    @property
    def last(self) -> dict:
        if not self.rows:
            raise DataError("目录覆盖有效，但没有可供建题或建模的历史命中")
        return self.rows[-1]

    @property
    def ids(self):
        return [x["id"] for x in self.evidence]


def _finite(value, *, positive: bool = False) -> float:
    if isinstance(value, bool) or value is None:
        raise DataError("non-numeric observation")
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise DataError("non-numeric observation") from exc
    if not math.isfinite(n) or (positive and n <= 0):
        raise DataError("bad numeric observation")
    return n


def _day(day: str, hour=0, minute=0) -> datetime:
    d = date.fromisoformat(day)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=NY).astimezone(UTC)


def gas_release(period: date) -> datetime:
    """WNGSR Friday survey week -> release, in Eastern time. EIA /ngs/schedule.html."""
    exceptions = {
        "2025-01-02": ("2025-01-03", 10, 30),
        "2025-01-09": ("2025-01-08", 12, 0),
        "2025-06-19": ("2025-06-18", 12, 0),
        "2025-11-13": ("2025-11-14", 10, 30),
        "2025-11-27": ("2025-11-26", 12, 0),
        "2025-12-25": ("2025-12-29", 12, 0),
        "2026-01-01": ("2025-12-31", 12, 0),
        "2026-11-12": ("2026-11-13", 10, 30),
        "2026-11-26": ("2026-11-25", 12, 0),
        "2026-12-24": ("2026-12-23", 12, 0),
        "2027-11-11": ("2027-11-10", 12, 0),
        "2027-11-25": ("2027-11-24", 12, 0),
    }
    standard = (period + timedelta(days=6)).isoformat()
    return _day(*exceptions.get(standard, (standard, 10, 30)))


def _ordered(items: list[dict]) -> list[dict]:
    if not items:
        raise DataError("no usable records")
    rows = sorted(items, key=lambda item: item["at"])
    if len({x["at"] for x in rows}) != len(rows):
        raise DataError("duplicate periods in source")
    return rows


def project_name(name: str) -> str:
    result = project_key(name)
    if result is None:
        raise DataError("无效的 PyPI 项目标识")
    return result


def _unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise DataError("官方发行目录出现重复字段")
    return data


def _current_files(items: list) -> dict[str, str]:
    """Compare the two projections without trusting download order or free text."""
    files = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("filename"), str):
            raise DataError("当前发行文件列表不完整")
        name = item["filename"]
        if not name or name in files:
            raise DataError("当前发行文件名缺失或重复")
        files[name] = dumps(
            [
                item.get(field)
                for field in (
                    "packagetype",
                    "url",
                    "size",
                    "digests",
                    "upload_time_iso_8601",
                    "upload_time",
                    "yanked",
                    "yanked_reason",
                )
            ]
        )
    return files


def _release_map(pkg: str, response: Response) -> tuple[dict, dict | None]:
    # A release-specific or truncated response is not a project history. Never
    # infer a negative from the current downloads alone or silently change APIs.
    try:
        data = json.loads(
            response.data.decode("utf-8-sig"), parse_float=str, object_pairs_hook=_unique_fields
        )
    except (ValueError, RecursionError) as exc:
        raise DataError("无法还原唯一的 PyPI 发行目录") from exc
    if not isinstance(data, dict) or not isinstance(data.get("info"), dict):
        raise DataError("PyPI 项目信息缺失")
    info = data["info"]
    if project_name(info.get("name")) != project_name(pkg):
        raise Conflict("project identity mismatch")
    if data.get("complete", True) is not True or any(
        data.get(field) for field in ("partial", "truncated", "next", "has_more")
    ):
        raise DataError("项目发行目录声明未覆盖全部文件")
    serial = data.get("last_serial")
    if "last_serial" in data and (type(serial) is not int or serial < 1):
        raise DataError("项目发行目录序列号无效")
    releases = data.get("releases")
    if not isinstance(releases, dict) or not releases:
        raise DataError("需要项目级完整发行目录，不能仅使用当前版本")
    if any(not name or not isinstance(items, list) for name, items in releases.items()):
        raise DataError("发行文件目录不完整")
    catalog = None
    if "urls" in data or "version" in info or serial is not None:
        version = info.get("version")
        if not isinstance(version, str) or not version:
            raise DataError("当前发行文件缺少版本或清单")
        if version not in releases:
            raise UnlistedVersion("当前版本未列入发行目录")
        if "urls" not in data and serial is None:
            # A history-only projection may carry the version for dependency
            # matching. It supplies no claim of a second file list or serial.
            return releases, None
        if not isinstance(data.get("urls"), list):
            raise DataError("当前发行文件缺少完整清单")
        current = _current_files(data["urls"])
        if current != _current_files(releases[version]):
            raise Conflict("当前版本的下载文件与发行目录冲突")
        if "yanked" in info and (
            info["yanked"] is not all(item.get("yanked") is True for item in data["urls"])
            or (not info["yanked"] and info.get("yanked_reason") not in (None, ""))
        ):
            raise Conflict("当前版本与文件的撤回状态冲突")
        catalog = dict(
            last_serial=serial,
            versions=len(releases),
            file_count=sum(map(len, releases.values())),
            current_count=len(current),
            current_sha256=sha(dumps([version, current]).encode()),
        )
    return releases, catalog


def _distribution(pkg, version, item, fetched):
    """Bind the project, release and file identity without following a download URL."""
    if not isinstance(item, dict) or type(item.get("yanked")) is not bool:
        raise DataError("发行撤回状态不明")
    kind = item.get("packagetype")
    if item["yanked"] or kind in (
        "bdist_egg",
        "bdist_wininst",
        "bdist_msi",
        "bdist_dmg",
        "bdist_rpm",
    ):
        return None
    if kind not in ("bdist_wheel", "sdist") or item.get("yanked_reason") not in (None, ""):
        raise DataError("发行文件类型或撤回状态不明")
    try:
        filename = item["filename"]
        package, sep, suffix = filename.rpartition("-" + version)
        address = urlsplit(item["url"])
        path = unquote(address.path, errors="strict")
        digest = item["digests"]["sha256"]
        at = instant(item["upload_time_iso_8601"])
        valid = (
            sep
            and project_name(package) == project_name(pkg)
            and project_name(item.get("package", pkg)) == project_name(pkg)
            and item.get("version", version) == version
            and re.fullmatch(r"[a-zA-Z0-9._+-]+", filename)
            and address.scheme == "https"
            and address.netloc == "files.pythonhosted.org"
            and not address.query
            and not address.fragment
            and re.fullmatch(r"/packages/(?:[a-zA-Z0-9_-]+/)*" + re.escape(filename), path)
            and type(item["size"]) is int
            and item["size"] > 0
            and re.fullmatch(r"[0-9a-f]{64}", digest)
            and at <= fetched
            and (
                "upload_time" not in item or item["upload_time"] == at.strftime("%Y-%m-%dT%H:%M:%S")
            )
        )
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError) as exc:
        raise DataError("发行文件身份或上传时间不完整") from exc
    if not valid:
        raise Conflict("发行文件、项目名、版本或下载地址不一致")
    if kind == "sdist":
        # Some older indexes file a post-release archive under a three-part key.
        # The file itself is not a new, strictly three-part distribution.
        if re.fullmatch(r"\.post[0-9]+\.(?:tar\.gz|zip|tar\.bz2|tar\.xz)", suffix):
            return None
        if suffix not in (".tar.gz", ".tar.bz2", ".zip", ".tar.xz", ".tgz"):
            raise Conflict("源码包文件名与三段式版本不一致")
    elif not re.fullmatch(
        r"-(?:[0-9][a-zA-Z0-9._]*-)?[a-zA-Z0-9._]+\+?-[a-zA-Z0-9._]+-[a-zA-Z0-9._]+\.whl",
        suffix,
    ):
        raise Conflict("wheel 文件名与声明版本或平台标识不符")
    return dict(
        at=iso(at), sha256=digest, filename=filename, url=item["url"], kind=kind, size=item["size"]
    )


class Feeds:
    def __init__(self, db: Ledger, *, transport=None, settings=None):
        self.db = db
        self.store = EvidenceStore(db)
        self.transport = transport
        self.settings = settings or Settings()

    def request(self, url: str, params: dict | None = None) -> Response:
        if self.db.config.offline:
            raise ConnectionError("offline mode")
        target = httpx.URL(url, params=params) if params else httpx.URL(url)
        if target.host not in HOSTS or target.scheme != "https" or target.userinfo or target.port:
            raise DataError("source is outside adapter allowlist")
        public = clean_url(str(target))
        prefix = key("throttle", target.host) + "."
        headers = {"User-Agent": self.db.config.sec_user_agent}
        with httpx.Client(
            transport=self.transport, headers=headers, timeout=self.db.config.http_timeout
        ) as c:
            for attempt in range(3):
                try:
                    uri = target
                    for _ in range(4):
                        # Every role uses the same durable host deadline. A retry,
                        # redirect or a different endpoint is still a new request.
                        with self.db.tx() as t:
                            last = t.scalar(
                                """SELECT detail FROM artifacts WHERE kind='source_pause'
                                   AND id>? AND id<=? ORDER BY id DESC LIMIT 1""",
                                [prefix + self.db.now(), prefix + "9999-12-31T23:59:59.999999Z"],
                            )
                        if last:
                            pause = json.loads(last)
                            if pause["host"] != target.host:
                                raise DataError("来源限流回执与主机不匹配")
                            raise RateLimited(target.host, instant(pause["until"]))
                        with c.stream("GET", uri) as response:
                            if response.is_redirect:
                                uri = httpx.URL(urljoin(str(uri), response.headers["location"]))
                                if (
                                    uri.scheme != "https"
                                    or uri.host != target.host
                                    or uri.userinfo
                                    or uri.port
                                ):
                                    raise DataError("cross-origin redirect")
                                continue
                            last_allowance = (
                                response.status_code == 200
                                and response.headers.get("x-ratelimit-remaining") == "0"
                            )
                            until = retry_after(
                                response.headers,
                                429 if last_allowance else response.status_code,
                                self.db.clock(),
                            )
                            if until:
                                with self.db.tx(write=True) as t:
                                    t.insert(
                                        "artifacts",
                                        id=prefix + iso(until),
                                        kind="source_pause",
                                        ignore=True,
                                        detail=dumps({"until": iso(until), "host": target.host}),
                                        created_at=self.db.now(),
                                    )
                                if not last_allowance:
                                    raise RateLimited(target.host, until)
                            if response.status_code in (408, 500, 502, 503, 504) and attempt < 2:
                                break
                            if response.status_code != 200:
                                raise DataError(f"{target.host} HTTP {response.status_code}")
                            body = bytearray()
                            for part in response.iter_bytes(65536):
                                if len(body) + len(part) > 12 * 1024**2:
                                    raise DataError("response exceeds adapter limit")
                                body.extend(part)
                            if not body:
                                raise DataError(f"{target.host} returned an empty response")
                            stamp = response.headers.get("date")
                            server = instant(parsedate_to_datetime(stamp)) if stamp else None
                            fetched = self.db.clock()
                            if server and server > fetched + timedelta(minutes=3):
                                raise DataError("system clock lags source")
                            return Response(public, bytes(body), fetched, server)
                    else:
                        raise DataError("too many redirects")
                except httpx.HTTPError as e:
                    if attempt == 2:
                        raise ConnectionError(f"{target.host}: {type(e).__name__}") from None
                if self.transport is None:
                    time.sleep(2**attempt)
        raise DataError("unavailable upstream")

    def facts(
        self,
        r: Response,
        *,
        title: str,
        summary: str,
        payload: object,
        url: str | None = None,
        published_at=None,
        cites=(),
        verification=None,
    ) -> dict:
        return self.store.collect(
            Source(
                url=url or r.url,
                title=title,
                summary=summary,
                source=urlsplit(r.url).hostname,
                fetched_at=r.fetched_at,
                published_at=published_at,
                source_date=r.server_at,
                trust="official",
                retention="facts",
                content=dumps(payload),
                metadata={
                    "parser": "facts-v1",
                    **({"verification": verification} if verification else {}),
                },
                cites=tuple(cites),
            ),
            structured=True,
        )

    def fetch(self, name: str, *, end: datetime | None = None) -> Feed:
        from .series import specialist

        module = specialist(name)
        if module:
            return module.fetch(self, name, end=end)
        parts = name.split(":")
        match parts:
            case ["tech", pkg] if re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", pkg):
                return self.pypi(pkg)
            case ["corporate", cik, item] if re.fullmatch(r"\d{10}", cik) and item in (
                "1.01",
                "2.01",
                "2.02",
                "10-Q",
                "10-K",
            ):
                return self.sec(cik, item)
            case ["macro", series] if series in SERIES:
                return self.macro(series)
            case ["supply", "gas"]:
                return self.gas()
            case ["supply", "bis"]:
                return self.bis()
            case ["price", pair, step] if re.fullmatch(r"[A-Z0-9]{2,10}-USD", pair) and step in {
                "60",
                "300",
                "900",
                "3600",
                "21600",
                "86400",
            }:
                return self.coinbase(pair, int(step), end=end)
            case _:
                raise DataError("unsupported adapter or instrument")

    def pypi(self, pkg: str) -> Feed:
        url = f"https://pypi.org/pypi/{pkg}/json"
        r = self.request(url)
        releases, catalog = _release_map(pkg, r)
        rows = []
        first_files = {}
        # HTTP Date denotes a whole second. A response cannot establish the
        # state of even an older release if it already includes later uploads.
        upper = iso(r.server_at + timedelta(seconds=1)) if r.server_at else None
        for version, assets in releases.items():
            if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
                continue
            choices = [
                asset
                for item in assets
                if (asset := _distribution(pkg, version, item, r.fetched_at))
            ]
            if not choices:
                continue
            if upper and any(asset["at"] >= upper for asset in choices):
                raise DataError("发行目录含晚于 HTTP 响应时钟的上传文件")
            first = min(choices, key=lambda a: (a["at"], a["filename"]))
            first_files[version] = first
            rows.append({"at": first["at"], "version": version, "sha256": first["sha256"]})
        rows = _ordered(rows)
        last = rows[-1]
        title = f"{pkg} 正式发行"
        doc = self.facts(
            r,
            title=f"PyPI · {title}",
            summary=f"共 {len(rows)} 次三段式正式发行，最近为 {last['version']}，上传于 {last['at']}。",
            payload=rows,
            published_at=instant(last["at"]),
            verification=dict(
                project=project_name(pkg),
                first_files=first_files,
                **({"catalog": catalog} if catalog is not None else {}),
            ),
        )
        return Feed(
            f"tech:{pkg}",
            "tech",
            Identity("pypi", pkg, pkg),
            title,
            "stable_release",
            "次",
            url,
            rows,
            [doc],
            r.fetched_at,
            coverage_start=instant(rows[0]["at"]),
        )

    def sec(self, cik: str, item: str) -> Feed:
        url = f"https://data.sec.gov/submissions/CIK{cik}.json"
        r = self.request(url)
        data = r.json()
        if str(data["cik"]).zfill(10) != cik:
            raise Conflict("CIK mismatch")
        org = data["name"]
        g = data["filings"]["recent"]
        rows = []
        coverage = None
        filings = {}
        columns = [g.get(k) for k in ("form", "items", "acceptanceDateTime", "accessionNumber")]
        if (
            not all(isinstance(col, list) and col for col in columns)
            or len({len(col) for col in columns}) != 1
        ):
            raise DataError("SEC 近期申报目录缺失或列数不符")
        for form, items, at, accession in zip(*columns, strict=True):
            try:
                stamp = instant(at)
            except (ValueError, AttributeError, TypeError) as exc:
                raise DataError("SEC 接收时钟无效") from exc
            coverage = stamp if coverage is None else min(stamp, coverage)
            if stamp > r.fetched_at:
                raise DataError("future SEC timestamp")
            if (
                not isinstance(accession, str)
                or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)
                or not isinstance(form, str)
                or not form.strip()
                or form != form.strip()
            ):
                raise DataError("malformed SEC accession or form")
            if accession in filings:
                raise Conflict("同一次 SEC 快照出现重复申报编号")
            listed = []
            if form == "8-K" and not item.startswith("10-"):
                if not isinstance(items, str):
                    raise DataError("原始 8-K 缺少条目")
                listed = [part.strip() for part in items.split(",")]
                if not all(re.fullmatch(r"[0-9]+\.[0-9]{2}", value) for value in listed):
                    raise DataError("原始 8-K 条目空缺或无法辨认，不能据此判否")
            filings[accession] = [form, iso(stamp), listed]
            if form == item or item in listed:
                rows.append({"at": iso(stamp), "accession": accession, "form": form, "item": item})
        if rows:
            rows = _ordered(rows)
        name = item if item.startswith("10-") else f"8-K Item {item}"
        title = f"{org} · {name}"
        summary = f"CIK {cik} 近期申报中含 {len(rows)} 次匹配"
        relevant = item if item.startswith("10-") else "8-K"
        # Preserve the item list for the form being checked. An unrelated
        # quarterly filing must not revise the 8-K projection of the same URL.
        projected = {k: row for k, row in filings.items() if row[0] == relevant}
        doc = self.facts(
            r,
            title=f"SEC EDGAR · {title}",
            summary=summary
            + (f"，最近接收于 {rows[-1]['at']}。" if rows else f"，覆盖起点为 {iso(coverage)}。"),
            payload=rows,
            published_at=instant(rows[-1]["at"]) if rows else None,
            verification=dict(cik=cik, coverage_start=iso(coverage), filings=projected),
        )
        return Feed(
            f"corporate:{cik}:{item}",
            "corporate",
            Identity("sec-cik", cik, org, tuple(data.get("tickers", ()))),
            title,
            "SEC " + name,
            "次",
            url,
            rows,
            [doc],
            r.fetched_at,
            coverage_start=coverage,
        )

    def bis(self, *, inspections: bool = False) -> Feed:
        query = {
            "conditions[agencies][]": "industry-and-security-bureau",
            "conditions[type][]": "RULE",
            "per_page": 100,
            "order": "newest",
        }
        r = self.request(FR, query)
        data = r.json()
        days = {}
        inspected = {}
        for row in data["results"]:
            if row["type"] != "Rule" or not any(
                a.get("slug") == "industry-and-security-bureau" for a in row["agencies"]
            ):
                raise Conflict("unexpected Federal Register agency or document type")
            num = row["document_number"]
            if re.fullmatch(r"C\d+-\d{4}-\d+", num):
                continue  # A correction notice is not a new rule.
            if not re.fullmatch(r"\d{4}-\d+", num):
                raise DataError("bad register number")
            at = iso(_day(row["publication_date"]))
            if instant(at) <= r.fetched_at:
                days.setdefault(at, []).append(num)
                filing = (row.get("public_inspection_document") or {}).get("filed_at")
                if filing:
                    inspected[num] = iso(filing)
        references = []
        if inspections:
            numbers = {n: at for at, nums in days.items() for n in nums}
            refs = self.inspections(numbers)
            inspected.update({n: at for n, (at, _) in refs.items()})
            references = list({rec["id"]: rec for _, rec in refs.values()}.values())
        rows = _ordered([{"at": at, "numbers": sorted(nums)} for at, nums in days.items()])
        for batch in rows:
            if all(n in inspected for n in batch["numbers"]):
                batch["first_public"] = min(inspected[n] for n in batch["numbers"])
        title = "美国工业与安全局规则发布"
        if inspections:
            from dataclasses import replace

            r = replace(r, fetched_at=self.db.clock())
        doc = self.facts(
            r,
            title="Federal Register · BIS" + (" · 已核对预公开" if inspections else ""),
            summary=f"最近 {len(rows)} 个规则公布日，最新一期为 {rows[-1]['at'][:10]}。",
            payload=rows,
            cites=[x["url"] for x in references],
        )
        return Feed(
            "supply:bis",
            "supply",
            Identity("agency", "BIS", "美国工业与安全局"),
            title,
            "Federal Register BIS Rule",
            "次",
            r.url,
            rows,
            [doc, *references],
            r.fetched_at,
            coverage_start=instant(rows[0]["at"]),
        )

    def inspections(self, numbers: dict[str, str]) -> dict[str, tuple[str, dict]]:
        """OFR publication vs. earlier public-inspection filing. Save dated facts for each ID."""
        if any(not re.fullmatch(r"\d{4}-\d+", n) for n in numbers):
            raise DataError("无效的公报编号")
        result = {}
        sequence = sorted(numbers)
        for offset in range(0, len(sequence), 10):
            part = sequence[offset : offset + 10]
            url = (
                "https://www.federalregister.gov/api/v1/public-inspection-documents/"
                + ",".join(part)
                + ".json"
            )
            r = self.request(url)
            body = r.json()
            records = body.get("results", [body])
            facts = []
            for item in records:
                n = item["document_number"]
                if (
                    n not in part
                    or item.get("type") != "Rule"
                    or not any(
                        a.get("slug") == "industry-and-security-bureau"
                        for a in item.get("agencies", [])
                    )
                    or iso(_day(item["publication_date"])) != numbers[n]
                    or item.get("withdrawn_at")
                ):
                    raise Conflict("预公开文号、机构、类型或刊登日不匹配")
                if not item.get("filed_at"):
                    raise DataError("缺少联邦公报公开查阅时刻")
                stamp = instant(item["filed_at"])
                if (
                    stamp > r.fetched_at
                    or stamp.astimezone(NY).date().isoformat() > item["publication_date"]
                ):
                    raise Conflict("公报预公开时刻异常")
                facts.append(
                    dict(
                        document_number=n,
                        filed_at=iso(stamp),
                        publication_date=item["publication_date"],
                    )
                )
            if sorted(x["document_number"] for x in facts) != part:
                raise DataError("预公开查阅目录不完整")
            doc = self.facts(
                r,
                title="Federal Register · 公开查阅",
                summary=f"已核对 {len(part)} 份 BIS 文件的首次公开查阅时间及刊登日期。",
                payload=facts,
            )
            for fact in facts:
                result[fact["document_number"]] = (fact["filed_at"], doc)
        return result

    def coinbase(self, pair: str, step: int, *, end: datetime | None = None) -> Feed:
        url = f"https://api.exchange.coinbase.com/products/{pair}/candles"
        params = {"granularity": step}
        if end is not None:
            params.update(start=iso(end - timedelta(seconds=step * 295)), end=iso(end))
        r = self.request(url, params)
        rows = []
        cutoff = min(r.fetched_at, r.server_at or r.fetched_at, end or r.fetched_at)
        for bar in r.json():
            ts, low, high, opened, close, volume = bar
            if type(ts) is not int or ts % step:
                raise DataError("misaligned exchange candle")
            at = datetime.fromtimestamp(ts + step, UTC)
            if at > cutoff:
                continue
            vals = [_finite(x, positive=True) for x in (low, high, opened, close, volume)]
            if not vals[0] <= min(vals[2], vals[3]) <= max(vals[2], vals[3]) <= vals[1]:
                raise DataError("impossible OHLC bar")
            rows.append(
                dict(
                    at=iso(at),
                    low=str(low),
                    high=str(high),
                    open=str(opened),
                    value=str(close),
                    volume=str(volume),
                )
            )
        rows = _ordered(rows)
        # Never bridge a no-trade interval. The model sees only the continuous suffix.
        # The verifier separately requires full coverage of the requested interval.
        gaps = [
            i
            for i, (a, b) in enumerate(zip(rows, rows[1:]))
            if (instant(b["at"]) - instant(a["at"])).total_seconds() != step
        ]
        if gaps:
            rows = rows[gaps[-1] + 1 :]
        if (cutoff - instant(rows[-1]["at"])).total_seconds() >= step + 60:
            raise DataError("stale candle response")
        if end is None and (r.fetched_at - cutoff).total_seconds() > 120:
            raise DataError("stale exchange cache")
        title = f"Coinbase · {pair}"
        doc = self.facts(
            r,
            title=f"{title} · {step} 秒 K 线",
            summary=f"{len(rows)} 根完整 K 线，{rows[-1]['at']} 收盘 {rows[-1]['value']} 美元。",
            payload=rows,
            published_at=instant(rows[-1]["at"]),
        )
        return Feed(
            f"price:{pair}:{step}",
            "price",
            Identity("coinbase", pair, pair),
            title,
            f"{pair} {step}s",
            "USD",
            url,
            rows,
            [doc],
            r.fetched_at,
            precision=2,
            granularity=step,
            coverage_start=instant(rows[0]["at"]) - timedelta(seconds=step),
        )

    def macro(self, series: str) -> Feed:
        if not self.settings.fred_api_key:
            raise DataError("FRED_API_KEY required for initial releases")
        name, unit, _, precision = SERIES[series]
        daily = series == "DFEDTARU"
        start = (
            (self.db.clock().date() - timedelta(days=4 * 365)).isoformat()
            if daily
            else "2008-01-01"
        )
        url = f"{FRED}?series_id={series}&output_type=4"
        r = self.request(
            FRED,
            dict(
                series_id=series,
                api_key=self.settings.fred_api_key,
                file_type="json",
                output_type=4,
                realtime_start=start,
                observation_start=start,
                sort_order="desc",
                limit=1500 if daily else 180,
            ),
        )
        body = r.json()
        if body["output_type"] != 4 or body["units"] != "lin":
            raise Conflict("not an initial release")
        rows = []
        for item in body["observations"]:
            if item["value"] in ("", ".", None):
                continue
            vintage = date.fromisoformat(item["realtime_start"])
            period = date.fromisoformat(item["date"])
            # An announced target can carry a later effective date. A future effective
            # value is never a historical feature, even if it is already public.
            today = r.fetched_at.astimezone(NY).date()
            if daily and period > today:
                continue
            if vintage > today or (vintage < period and not daily):
                raise DataError("unexpected FRED vintage")
            value = _finite(item["value"])
            if series == "UNRATE" and not 0 <= value <= 100:
                raise DataError("invalid rate")
            rows.append(
                dict(
                    at=iso(_day(item["date"])),
                    period=item["date"],
                    vintage=item["realtime_start"],
                    value=item["value"],
                )
            )
        rows = _ordered(rows)
        if (r.fetched_at.date() - date.fromisoformat(rows[-1]["vintage"])).days > (
            7 if daily else 62
        ):
            raise DataError("stale macro series")
        doc = self.facts(
            r,
            url=url,
            title=f"ALFRED · {name}初值",
            summary=f"{len(rows)} 期初值，最新观察期 {rows[-1]['period']}，初次收录 {rows[-1]['vintage']}，{rows[-1]['value']} {unit}。",
            payload=rows,
        )
        return Feed(
            f"macro:{series}",
            "macro",
            Identity("fred", series, name),
            name,
            series,
            unit,
            url,
            rows,
            [doc],
            r.fetched_at,
            precision=precision,
        )

    def gas(self) -> Feed:
        import xlrd

        r = self.request(GAS + "wngsr.json")
        data = r.json()
        (item,) = [s for s in data["series"] if s["series_id"] == "png.nw2_epg0_swo_r48_bcf.w"]
        if item["unitsshort"] != "bcf" or item["data"][0][0] != data["current_week"]:
            raise Conflict("EIA focus week or units mismatch")
        current, amount = item["data"][0]
        csv_response = self.request(GAS + "wngsr.csv")
        text = csv_response.data.decode("utf-8-sig")
        next_day = re.search(r"Next Release:\s*([A-Za-z]+ \d+, \d{4})", text)
        released = re.search(
            r"Released:\s*([A-Za-z]+ \d+, \d{4}) at (\d+:\d+) ([ap])\.m\..*Week Ending ([A-Za-z]+ \d+, \d{4})",
            text,
        )
        (total,) = [row for row in csv.reader(text.splitlines()) if row and row[0] == "Total"]
        if (
            not released
            or not next_day
            or int(total[1].replace(",", "")) != amount
            or datetime.strptime(released[4], "%B %d, %Y").date().isoformat() != current
        ):
            raise Conflict("EIA CSV and JSON metadata disagree")
        published = (
            datetime.strptime(f"{released[1]} {released[2]} {released[3]}m", "%B %d, %Y %I:%M %p")
            .replace(tzinfo=NY)
            .astimezone(UTC)
        )
        scheduled = gas_release(date.fromisoformat(current) + timedelta(days=7))
        next_release = datetime.strptime(next_day[1], "%B %d, %Y").date()
        if scheduled.astimezone(NY).date() != next_release:
            raise Conflict("EIA 下期日期与公布日历不符，先核查假期安排")
        next_release = scheduled
        if published > r.fetched_at or published >= next_release:
            raise Conflict("invalid EIA calendar")
        hist = self.request(GAS + "ngshistory.xls")
        book = xlrd.open_workbook(file_contents=hist.data)
        sheet = book.sheet_by_name("html_report_history")
        rows = []
        for i in range(sheet.nrows):
            if sheet.cell_value(i, 1) != "EIA-912":
                continue
            day = xlrd.xldate_as_datetime(sheet.cell_value(i, 0), book.datemode).date()
            value = _finite(sheet.cell_value(i, 9), positive=True)
            if day.weekday() != 4 or not value.is_integer():
                raise Conflict("EIA history schema changed")
            rows.append(
                dict(at=iso(_day(day.isoformat())), period=day.isoformat(), value=int(value))
            )
        rows = _ordered(rows)
        if (
            rows[-1]["period"] != current
            or amount != rows[-1]["value"]
            or any(
                instant(b["at"]).astimezone(NY).date() - instant(a["at"]).astimezone(NY).date()
                != timedelta(days=7)
                for a, b in zip(rows, rows[1:])
            )
        ):
            raise Conflict("EIA history and current release disagree or history has gaps")
        revised = item["revision_flag"][0] != "false"
        # This projection contains the timestamp printed only in the CSV.
        # Retain the JSON server clock but date the joined fact at the later fetch.
        joined = replace(r, fetched_at=max(r.fetched_at, csv_response.fetched_at))
        if hist.fetched_at < joined.fetched_at or csv_response.fetched_at < published:
            raise Conflict("EIA 核对材料的获取时间不一致")
        docs = [
            self.facts(
                joined,
                title="EIA · 美国本土 48 州天然气周报",
                summary=f"截至 {current}，地下工作气量 {amount} Bcf，修订标记 {revised}。",
                payload=dict(
                    period=current, value=amount, revised=revised, released_at=iso(published)
                ),
                published_at=published,
                cites=(csv_response.url,),
            ),
            self.facts(
                csv_response,
                title="EIA · 天然气周报交叉核对与日历",
                summary=f"下期公布日 {next_release.astimezone(NY).date()}，本期核对值 {amount} Bcf。",
                payload=dict(period=current, value=amount, next_release_date=next_day[1]),
                published_at=published,
            ),
            self.facts(
                hist,
                title="EIA · 天然气库存周度历史",
                summary=f"共 {len(rows)} 个 EIA-912 调查周，历史值可能包含修订。",
                payload=rows,
            ),
        ]
        return Feed(
            "supply:gas",
            "supply",
            Identity("eia", item["series_id"], "美国本土 48 州天然气库存"),
            "美国地下天然气库存",
            "working_gas_lower48",
            "Bcf",
            r.url,
            rows,
            docs,
            hist.fetched_at,
            next_release=next_release,
            revised=revised,
        )
