"""DeepSeek Search → 证据块 + 允许引用集（预测器与 B 类揭晓器共用）。

2026-10 起 DeepSeek 的搜索是独立 REST 接口 /v1/tools/search；/v1/responses 的
web_search 工具不再真正执行（output 无 web_search_call）——护栏全灭。此模块把
「搜索 → 证据块 + 可引用 URL 集」这一层收在一处，两条链路（预测 / 揭晓）共用。
"""

from dataclasses import dataclass
from datetime import datetime

from predictor.ops.legacy import db_time


@dataclass(frozen=True)
class SearchDocument:
    url: str
    title: str
    source: str
    content: str
    published_at: datetime | None


def _text(result: dict, *keys: str) -> str:
    for key in keys:
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _publication(result: dict) -> tuple[str, datetime | None]:
    for key in ("published_at", "date"):
        value = _text(result, key)
        if value:
            try:
                return value, db_time(datetime.fromisoformat(value))
            except (ValueError, OverflowError):
                continue
    return "", None


def evidence_documents(
    results: list[dict], *, limit: int = 8
) -> tuple[str, dict[str, SearchDocument]]:
    """同一份截断后的正文用于提示和入库，每个 URL 只展示一个明确的版本。"""
    chunks: list[str] = []
    docs: dict[str, SearchDocument] = {}
    for r in results[:limit]:
        if not isinstance(r, dict):
            continue
        url = _text(r, "url")
        body = _text(r, "summary", "snippet", "content")[:900]
        if not url or not body or url in docs:
            continue
        date, published_at = _publication(r)
        doc = SearchDocument(
            url=url,
            title=_text(r, "title") or url,
            source=_text(r, "site_name", "source") or "llm_websearch",
            content=body,
            published_at=published_at,
        )
        docs[url] = doc
        meta = [
            doc.source,
            date,
            f"authority={r.get('authority')}" if r.get("authority") is not None else "",
        ]
        chunks.append(
            f"### {doc.title}\nURL: {doc.url}\n{' · '.join(m for m in meta if m)}\n{doc.content}"
        )
    if not chunks:
        return "", {}
    return "\n\n【检索结果】（citations 只能取下列 URL）\n" + "\n\n".join(chunks), docs


def evidence_block(results: list[dict], *, limit: int = 8) -> tuple[str, list[str]]:
    """保留旧接口的证据块和可引用 URL 列表。"""
    block, docs = evidence_documents(results, limit=limit)
    return block, list(docs)


async def asearch_evidence(
    client, query: str, *, ori_question: str | None = None, count: int = 8
) -> tuple[str, list[str]]:
    """异步入口（预测器在事件循环内调用）。"""
    results = await client.asearch(query, count=count, ori_question=ori_question)
    return evidence_block(results)


def search_evidence(
    client, query: str, *, ori_question: str | None = None, count: int = 8
) -> tuple[str, list[str]]:
    """同步入口（揭晓器在同步上下文调用）。"""
    return evidence_block(client.search(query, count=count, ori_question=ori_question))
