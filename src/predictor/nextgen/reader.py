"""Read a private ledger over an operator-selected loopback tunnel.

The identity catches accidental misrouting. The local account or an already
authenticated SSH tunnel supplies access control, never this public digest.
"""

from __future__ import annotations

import base64
import binascii
import http.client
import json
import re
import secrets
import unicodedata
from contextlib import nullcontext

from . import PROTOCOL
from .common import dashboard_instance, dumps, instant, iso, sha
from .db import Ledger, Tx

PATH = "/api/v2/reader"
READS = frozenset(
    {"overview", "events", "question", "performance", "health", "experiments", "scenario"}
)
_ID = re.compile("[0-9a-f]{32}")
_MAX_QUERY = 4096
_MAX_REPLY = 256 * 1024
_BASE_FIELDS = {"reader", "protocol", "identity", "nonce"}
_REPLY_FIELDS = _BASE_FIELDS | {"as_of", "request_sha256", "result"}


class ReaderError(ValueError):
    """Safe for terminal display. Never echo request, headers or remote error bodies."""


def parse_target(value: str) -> tuple[int, str]:
    match = (
        re.fullmatch(r"([1-9][0-9]{3,4})/([0-9a-f]{32})", value) if isinstance(value, str) else None
    )
    if not match or not 1024 <= int(match[1]) <= 65535:
        raise ReaderError("应提供本机转发端口和 32 位账本标识，例如 PORT/ID。")
    return int(match[1]), match[2]


def _identity(db: Ledger, t: Tx) -> str:
    from .backup import _source_id

    installation = t.one("SELECT id,installed_at,protocol,checksum FROM meta ORDER BY id LIMIT 1")
    return sha(
        dumps(
            [PROTOCOL, dashboard_instance(db.home), _source_id(t, db.home), installation]
        ).encode()
    )[:32]


def identity(db: Ledger) -> str:
    with db.tx() as t:
        return _identity(db, t)


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate field")
    return result


def _invalid_number(_):
    raise ValueError("not a finite JSON number")


def _json(raw):
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid_number)


def _query(raw: str):
    from .interaction import Request

    try:
        if not isinstance(raw, str) or len(raw.encode()) > _MAX_QUERY:
            raise ValueError
        request = _json(raw)
        if not isinstance(request, dict) or request.get("action") not in READS:
            raise ValueError
        if any(
            unicodedata.category(char) in ("Cc", "Cf")
            for value in request.values()
            if isinstance(value, str)
            for char in value
        ):
            raise ValueError
        parsed = Request.model_validate(request)
        canonical = dumps(request).encode()
        if len(canonical) > _MAX_QUERY:
            raise ValueError
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ReaderError("仅支持只读查询，请核对操作、字段和长度。") from None
    return parsed, canonical


class _Snapshot:
    """Share one read-only transaction even when a projection calls another reader."""

    def __init__(self, db: Ledger, t: Tx):
        self.home, self.pg, self.path, self.config = db.home, db.pg, db.path, db.config
        self._t = t
        self._at = db.now()

    def tx(self, *, write=False, install=False):
        if write or install:
            raise PermissionError("只读终端不能修改账本")
        return nullcontext(self._t)

    def now(self):
        return self._at

    def clock(self):
        return instant(self._at)


def respond(request, ledger):
    """Called only by the internal HTTP router. Query data stays out of URLs."""
    from fastapi.responses import JSONResponse

    from . import interaction

    def response(status, data=None):
        return JSONResponse(
            data if data is not None else {"ok": False},
            status_code=status,
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    h = request.headers
    if not request.client or request.client.host not in ("127.0.0.1", "::1"):
        return response(403)
    if any(
        k.startswith(("sec-fetch-", "x-forwarded-"))
        or k
        in (
            "origin",
            "referer",
            "via",
            "forwarded",
            "x-real-ip",
            "authorization",
            "cookie",
            "proxy-authorization",
        )
        for k in h
    ):
        return response(403)
    if (
        request.url.query
        or h.getlist("content-length") not in ([], ["0"])
        or "transfer-encoding" in h
        or h.getlist("x-foresight-reader") != ["1"]
        or any(
            len(h.getlist(k)) > 1
            for k in ("x-foresight-query", "x-foresight-ledger", "x-foresight-nonce")
        )
        or not _ID.fullmatch(h.get("x-foresight-nonce", ""))
    ):
        return response(400)
    nonce = h["x-foresight-nonce"]
    target, encoded = h.get("x-foresight-ledger"), h.get("x-foresight-query")
    if (encoded is None) != (target is None):
        return response(400)
    if encoded is not None and len(encoded) > 4 * ((_MAX_QUERY + 2) // 3):
        return response(413)
    try:
        db = ledger()
        with db.tx() as t:
            pin = _identity(db, t)
            packet = dict(reader=1, protocol=PROTOCOL, identity=pin, nonce=nonce)
            if encoded is None:
                return response(200, packet)
            if target != pin:
                return response(409)
            try:
                data = base64.b64decode(encoded, altchars=b"-_", validate=True)
                if base64.urlsafe_b64encode(data).decode() != encoded:
                    return response(400)
                query, canonical = _query(data.decode("utf-8"))
            except (ValueError, binascii.Error):
                return response(400)
            view = _Snapshot(db, t)
            try:
                result = interaction.ask(view, query)
            except (KeyError, ValueError):
                return response(422)
            # The owner can inspect detailed failures at the server. Never
            # transport arbitrary exception messages in the terminal health list.
            if query.action == "health":
                for job in result.get("jobs", []):
                    if job.get("error"):
                        job["error"] = "请在主机上核查任务日志"
            packet.update(as_of=view.now(), request_sha256=sha(canonical), result=result)
        if len(dumps(packet).encode()) > _MAX_REPLY:
            return response(413)
        return response(200, packet)
    except Exception:
        return response(503)


def _receive(conn, pin: str, query: bytes | None = None) -> dict:
    nonce = secrets.token_hex(16)
    headers = {
        "X-Foresight-Reader": "1",
        "X-Foresight-Nonce": nonce,
        "Cache-Control": "no-store",
    }
    if query is not None:
        headers.update(
            {
                "X-Foresight-Ledger": pin,
                "X-Foresight-Query": base64.urlsafe_b64encode(query).decode(),
            }
        )
    conn.request("GET", PATH, headers=headers)
    with conn.getresponse() as r:
        if r.status == 409:
            raise ReaderError("账本标识已变化，停止读取。")
        if r.status == 422:
            raise ReaderError("主机无法按此条件作答，请核对题号或试算条件。")
        size = r.getheader("Content-Length", "")
        if (
            r.status != 200
            or r.getheader("Content-Type") != "application/json"
            or not re.fullmatch("[0-9]{1,6}", size)
            or not 0 < int(size) <= _MAX_REPLY
            or r.getheader("Transfer-Encoding")
            or r.getheader("Content-Encoding")
            or r.getheader("Cache-Control") != "private, no-store"
        ):
            raise ReaderError("只读端点响应无效，请核对主机版本及连接。")
        body = r.read(int(size))
        if len(body) != int(size):
            raise ReaderError("只读响应不完整。")
    payload = _json(body.decode("utf-8"))
    if (
        not isinstance(payload, dict)
        or type(payload.get("reader")) is not int
        or payload["reader"] != 1
        or payload.get("protocol") != PROTOCOL
        or payload.get("nonce") != nonce
        or payload.get("identity") != pin
    ):
        raise ReaderError("主机身份、协议或请求回执不符，已停止读取。")
    return payload


def read_packet(target: str, raw: str) -> dict:
    """No DNS, environment proxies, redirects, retry, credentials or fallback ledger."""
    port, pin = parse_target(target)
    _, query = _query(raw)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=12)
    try:
        conn.connect()
        conn.auto_open = 0
        sock = conn.sock
        head = _receive(conn, pin)
        if sock is None or sock is not conn.sock or set(head) != _BASE_FIELDS:
            raise ReaderError("握手连接已关闭或响应不符，尚未发送问题。")
        reply = _receive(conn, pin, query)
        if (
            set(reply) != _REPLY_FIELDS
            or not isinstance(reply["result"], dict)
            or reply.get("request_sha256") != sha(query)
            or not isinstance(reply["as_of"], str)
            or iso(reply["as_of"]) != reply["as_of"]
        ):
            raise ReaderError("查询和返回的账本快照不匹配。")
        return reply
    except ReaderError:
        raise
    except (
        http.client.HTTPException,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        OverflowError,
        RecursionError,
    ):
        raise ReaderError("无法核对只读主机，请检查本机转发端口和账本标识。") from None
    finally:
        conn.close()


def fetch(target: str, raw: str) -> dict:
    return read_packet(target, raw)["result"]
