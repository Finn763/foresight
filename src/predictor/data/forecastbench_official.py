"""ForecastBench 官方只读下载与旧提交接口。历史回测只读公开数据，绝不调用提交路径。

题集、逐题真值在 forecastbench-datasets；模型在官方 processed forecast sets。
旧版草稿生成和 ledger 保持独立，不能作为已获官方接收或有官方成绩的证明。
"""

import json
import os
import re
import shutil
import subprocess
import tarfile
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

from predictor.config import Settings
from predictor.data.benchmarks import (
    GITHUB_API,
    BenchQuestion,
    dataset_urls,
    day,
    latest_set,
    utc_time,
)
from predictor.llm.client import LLMError, require_legacy_network
from predictor.nextgen.common import atomic, dumps, sha, utcnow, write_json

SEED_DIR = Path("data/fb_seed")  # 官方 question_sets 本地落盘（36 期 + latest 指针）
FORECAST_SET_DIR = Path("data/forecast_sets")
GCS_BUCKET_ENV = "FORECASTBENCH_GCS_BUCKET"
PROCESSED_URL = (
    "https://www.forecastbench.org/assets/data/processed-forecast-sets/"
    "processed_forecast_sets.tar.gz"
)

# ---- 本地记账 ----
LEDGER_DEFAULT_PATH = Path("data/forecastbench_ledger.json")
LEDGER_SOURCE_TAG = "forecastbench-official"


def resolve_api_token() -> str:
    """读取 METACULUS_API_TOKEN（计划固定签名/旧版 Metaculus 通道预留；官方通道不用）。"""
    require_legacy_network()
    try:
        tok = getattr(Settings(), "metaculus_api_token", "") or ""
    except Exception:
        tok = ""
    if tok:
        return tok
    load_dotenv()
    return os.environ.get("METACULUS_API_TOKEN", "")


# ---- 拉未解决题 ----
def _latest_seed_file(seed_dir: str | Path) -> Path | None:
    """优先 latest-llm.json（官方最新指针），否则取日期最大的一期。"""
    d = Path(seed_dir)
    if not d.exists():
        return None
    latest = d / "latest-llm.json"
    if latest.exists():
        return latest
    dated = sorted(d.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-llm.json"))
    return dated[-1] if dated else None


def _parse_close_datetime(item: dict, due: Any) -> datetime:
    """沿用旧接口的题面冻结时间。严格评测另用 Target 的目标日和预测期次。"""
    for key in ("freeze_datetime", "market_info_close_datetime"):
        try:
            dt = utc_time(item.get(key))
        except ValueError:
            continue
        if dt.year <= 2100:
            return dt
    return datetime.combine(day(due), datetime.min.time(), UTC)


def _parse_question_set(raw: dict, *, limit: int) -> list[BenchQuestion]:
    """官方 question set 宽松解析；只保留未解决题（resolved=False）。

    规则：id 为数组的 combination question 丢弃；带 resolution 字段（已揭晓）丢弃；
    缺 question 文本丢弃；closes_at 用 freeze_datetime/due date。
    """
    if limit <= 0:
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("questions"), list):
        raise LLMError("ForecastBench 题集结构错误")
    due = raw.get("forecast_due_date")
    out: list[BenchQuestion] = []
    for item in raw.get("questions", []):
        if not isinstance(item, dict) or item.get("resolved", False) is not False:
            continue
        qid = item.get("id")
        if type(qid) not in (str, int) or not str(qid).strip():
            continue  # combination question（旧题集）→ 不参与提交
        if item.get("resolution") not in (None, "", "none"):
            continue  # 已揭晓 → 跳过
        title = item.get("question")
        if not isinstance(title, str) or not title.strip():
            continue
        try:
            closes_at = _parse_close_datetime(item, due)
        except ValueError:
            continue
        out.append(
            BenchQuestion(
                id=str(qid),
                title=title,
                closes_at=closes_at,
                resolved=False,
                outcome=None,
                category=item.get("source") or "forecastbench",
                source=str(item.get("source") or ""),
                url=str(item.get("url") or ""),
            )
        )
        if len(out) >= limit:
            break
    return out


def fetch_open_questions(
    limit: int = 20, *, seed_dir: str | Path = SEED_DIR, timeout: float = 30.0, _transport=None
) -> list[BenchQuestion]:
    """兼容历史调用。显式 seed_dir 可离线读取指定期次，默认只返回还可提交的当期题。"""
    if limit <= 0:
        return []
    local = _latest_seed_file(seed_dir)
    if local is not None:
        try:
            raw = json.loads(local.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            raise LLMError(f"question set 解析失败 {local}: {e}") from e
        if Path(seed_dir) != SEED_DIR:
            return _parse_question_set(raw, limit=limit)
        if isinstance(raw, dict) and raw.get("forecast_due_date") == utcnow().date().isoformat():
            return _parse_question_set(raw, limit=limit)
    # 只限制旧脚本的实时拉题，独立的 OfficialCache 历史回放不走这里。
    hooks = (
        {}
        if isinstance(_transport, httpx.MockTransport)
        else {"request": [lambda _: require_legacy_network()]}
    )
    with httpx.Client(
        transport=_transport, timeout=timeout, follow_redirects=True, event_hooks=hooks
    ) as client:
        raw = latest_set(client)
    if (
        Path(seed_dir) == SEED_DIR
        and isinstance(raw, dict)
        and raw.get("forecast_due_date") != utcnow().date().isoformat()
    ):
        return []
    return _parse_question_set(raw, limit=limit)


# ---- 提交预测（生成 Forecast Set JSON；上传需先邮件注册）----
def _infer_due_date() -> str:
    """默认拉题只接受 UTC 当期。指定其他历史期次必须显式传入日期。"""
    return utcnow().date().isoformat()


def _try_upload_gcs(path: Path, *, authorized: bool = False) -> bool:
    """仅供切换前单独授权的上传。命令成功也不代表官方已接收。"""
    if authorized is not True:
        return False
    require_legacy_network()
    bucket = os.environ.get(GCS_BUCKET_ENV, "").strip()
    gcloud = shutil.which("gcloud")
    if not bucket or not gcloud:
        raise LLMError("上传需要明确配置 GCS 桶并安装 gcloud")
    require_legacy_network()
    subprocess.run(
        [gcloud, "storage", "cp", str(path), f"gs://{bucket}/"],
        check=True,
        capture_output=True,
        timeout=300,
    )
    return True


def submit_predictions(
    predictions: list[dict],
    *,
    api_token: str,
    forecast_due_date: str | None = None,
    out_dir: str | Path = FORECAST_SET_DIR,
) -> int:
    """只生成本地 Forecast Set 草稿并返回条数，绝不自动上传。

    predictions: [{"question_id" 或 "id": <官方题 id>, "probability": <float>}, ...]
    api_token 为计划固定签名预留（官方通道无 token 机制，忽略）。
    """
    entries: list[dict] = []
    for p in predictions:
        try:
            qid = p.get("question_id", p.get("id"))
            prob = float(p["probability"])
        except (KeyError, TypeError, ValueError) as e:
            raise LLMError(f"预测条目字段缺失/非法: {p!r} ({e})") from e
        if qid in (None, ""):
            raise LLMError(f"预测条目缺 id: {p!r}")
        entries.append({"id": str(qid), "probability": max(0.0, min(1.0, prob))})
    if not entries:
        return 0

    due = forecast_due_date or _infer_due_date()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    fname = f"{due}_forecast_set.json"
    payload = {"forecast_due_date": due, "forecast_set": fname, "forecasts": entries}
    path = out / fname
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(entries)


# ---- 本地记账（append-only JSON ledger）----
def load_ledger(path: str | Path = LEDGER_DEFAULT_PATH) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return data if isinstance(data, list) else []


def record_submissions(entries: list[dict], *, path: str | Path = LEDGER_DEFAULT_PATH) -> int:
    """把提交记录追加进 ledger；精确重复（同题号+同概率）去重。

    条目示例：
      {"question_id": "123", "local_question_id": 5, "title": "...",
       "probability": 0.7, "closes_at": "...", "submitted_at": "...",
       "source": "forecastbench-official", "resolved": False, "outcome": None}
    返回实际写入条数。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    existing = load_ledger(p)
    seen = {
        (str(e.get("question_id")), round(float(e["probability"]), 6))
        for e in existing
        if e.get("question_id") and e.get("probability") is not None
    }
    added = []
    for e in entries:
        key = (str(e.get("question_id")), round(float(e["probability"]), 6))
        if key in seen:
            continue
        seen.add(key)
        added.append(e)
    if added:
        p.write_text(json.dumps(existing + added, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(added)


# 以下是公开历史数据的只读入口。所有请求均为 GET，缓存只写调用方指定的目录。
OFFICIAL_MODELS = {
    "gpt_5_mini": "gpt-5-mini-2025-08-07",
    "gpt_5_nano": "gpt-5-nano-2025-08-07",
    "gpt_5_4": "gpt-5.4-2026-03-05",
}
VARIANT = "zero-shot-with-freeze-values"


def model_file(due: date, arm: str) -> str:
    if arm == "official_naive":
        return f"{due}.ForecastBench.naive-forecaster.json"
    model = OFFICIAL_MODELS[arm]
    if due < date(2026, 7, 5):
        return f"{due}.OpenAI.{model}_zero_shot_with_freeze_values.json"
    return f"{due}.ForecastBench.OpenAI.OpenAI.{model}-run-variant-01-{VARIANT}.json"


def _download(client: httpx.Client, urls: tuple[str, ...], *, archive: bool) -> tuple[bytes, dict]:
    """限制不可信响应大小。优先切换同版本官方端点，暂时性错误只重试一次。"""
    limit = 384 * 1024**2 if archive else 16 * 1024**2
    last = ""
    for attempt in range(2):
        retry = False
        for url in urls:
            headers = {"Accept": "application/vnd.github.raw+json"} if "/contents/" in url else {}
            try:
                with client.stream("GET", url, headers=headers) as response:
                    response.raise_for_status()
                    size = 0
                    chunks = []
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > limit:
                            raise ValueError("官方文件超出大小限制")
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    if archive:
                        if not data.startswith(b"\x1f\x8b"):
                            raise ValueError("下载内容不是 gzip")
                    elif not isinstance(json.loads(data), (list, dict)):
                        raise ValueError("官方 JSON 格式错误")
                    return data, {
                        "url": url,
                        "sha256": sha(data),
                        "size": size,
                        "fetched_at": utcnow().isoformat(),
                        "last_modified": response.headers.get("Last-Modified"),
                    }
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                last = f"HTTP {status}"
                retry |= status >= 500 or status in (408, 429)
            except (ValueError, httpx.HTTPError) as exc:
                last = type(exc).__name__
                retry = True
        if not retry:
            break
        if not attempt:
            time.sleep(0.5)
    raise ValueError(f"ForecastBench 下载失败（{last}） {urls[0]}")


class OfficialCache:
    """保存原件和获取凭据。缓存命中时重新计算摘要，损坏或断网均不退回别的期次。"""

    def __init__(
        self,
        raw: Path,
        client: httpx.Client,
        *,
        offline: bool = False,
        repair: bool = False,
    ):
        self.raw, self.client, self.offline = raw, client, offline
        self.repair = repair
        self.sources: dict[str, dict] = {}
        self._pending: dict[Path, dict] = {}

    def commit(self) -> None:
        """只有全部官方文件通过匹配后，才切换可变的归档指针。"""
        for ref, meta in self._pending.items():
            write_json(ref, meta)
        self._pending.clear()

    def _cached(self, ref: Path, urls: tuple[str, ...], pin: str | None) -> tuple[Path, dict]:
        meta = json.loads(ref.read_bytes())
        digest = meta.get("sha256") if isinstance(meta, dict) else None
        if (
            not isinstance(digest, str)
            or not re.fullmatch("[0-9a-f]{64}", digest)
            or (pin and pin != digest)
            or meta.get("url") not in urls
        ):
            raise ValueError(f"缓存来源或摘要错误 {ref}")
        path = self.raw / digest
        if (
            not path.is_file()
            or path.stat().st_size != meta.get("size")
            or sha(path.read_bytes()) != digest
        ):
            raise ValueError(f"缓存原件损坏或丢失 {path}")
        return path, meta

    def _get(
        self,
        urls: tuple[str, ...],
        *,
        archive: bool = False,
        pin: str | None = None,
        refresh: bool = False,
    ) -> Path:
        ref = self.raw / "refs" / (sha(dumps(urls).encode()) + ".json")
        if pin:
            if not re.fullmatch("[0-9a-f]{64}", pin):
                raise ValueError("无效的 ForecastBench 归档摘要")
            ref = self.raw / (pin + ".json")
        if ref.is_file() and not refresh:
            try:
                path, meta = self._cached(ref, urls, pin)
            except (OSError, ValueError):
                if self.offline or pin or not self.repair:
                    raise
            else:
                self.sources[urls[0]] = meta
                return path
        if self.offline or pin:
            raise ValueError(f"本地缺少指定快照 {pin or urls[0]}")
        data, meta = _download(self.client, urls, archive=archive)
        path = self.raw / meta["sha256"]
        if not path.exists() or sha(path.read_bytes()) != meta["sha256"]:
            atomic(path, data)
        if archive:
            receipt = self.raw / (meta["sha256"] + ".json")
            if receipt.exists():
                try:
                    _, meta = self._cached(receipt, urls, meta["sha256"])
                except (ValueError, OSError):
                    self._pending[receipt] = meta.copy()
            else:
                self._pending[receipt] = meta.copy()
            self._pending[ref] = meta.copy()
        else:
            write_json(ref, meta)
        self.sources[urls[0]] = meta
        return path

    def revision(self, as_of: date) -> tuple[str, datetime]:
        """as_of 按 UTC 当天结束计。检查服务端确实返回不晚于该日的提交。"""
        url = f"{GITHUB_API}/commits?until={as_of}T23:59:59Z&per_page=1"
        data = json.loads(self._get((url,)).read_bytes())
        try:
            commit = data[0]
            ref = commit["sha"]
            stamp = utc_time(commit["commit"]["committer"]["date"])
            if not re.fullmatch("[0-9a-f]{40}", ref) or stamp.date() > as_of:
                raise ValueError("时间或版本不可信")
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise ValueError(f"{as_of} 无可核验的 ForecastBench 历史版本") from exc
        return ref, stamp

    def dataset(self, due: date, ref: str, *, questions: bool = False) -> dict:
        if not re.fullmatch("[0-9a-f]{40}", ref):
            raise ValueError("题集和真值必须绑定完整提交号")
        if questions:
            urls = dataset_urls(f"question_sets/{due}-llm.json", ref)[::-1]
        else:
            urls = dataset_urls(f"resolution_sets/{due}_resolution_set.json", ref)
        return json.loads(self._get(urls).read_bytes())

    def processed(
        self,
        dates: tuple[date, ...],
        *,
        pin: str | None = None,
        refresh: bool = False,
    ) -> dict[date, dict[str, dict]]:
        """只读取精确路径的普通文件。绝不解包路径、符号链接或运行档案中的内容。"""
        if refresh and (pin or self.offline):
            raise ValueError("刷新归档不能与离线或指定摘要同时使用")
        path = self._get((PROCESSED_URL,), archive=True, pin=pin, refresh=refresh)
        wanted = {
            f"forecastbench-processed-forecast-sets/{due}/{model_file(due, arm)}": (due, arm)
            for due in dates
            for arm in (*OFFICIAL_MODELS, "official_naive")
        }
        found = {due: {} for due in dates}
        total = 0
        members = {}
        with tarfile.open(path, mode="r:gz") as tf:
            for member in tf:
                total += member.size
                if total > 10 * 1024**3:
                    raise ValueError("ForecastBench 档案解压超限")
                if member.name not in wanted:
                    continue
                if (
                    not member.isfile()
                    or not 0 < member.size <= 16 * 1024**2
                    or member.name in members
                ):
                    raise ValueError(f"官方模型文件类型、大小或唯一性无效 {member.name}")
                data = tf.extractfile(member).read()
                due, arm = wanted[member.name]
                found[due][arm] = json.loads(data)
                members[member.name] = sha(data)
        missing = sorted(set(wanted).difference(members))
        if missing:
            raise ValueError(f"归档缺少固定版本模型 {missing[0]}，不会用其他模型替代")
        self.sources[PROCESSED_URL]["members"] = members
        return found
