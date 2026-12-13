"""Bounded reading of provider API responses.

v0.4.1 (SWF-SEC-003). Up to v0.4.0, eleven JSON and text reads in the
provider clients used aiohttp's ``resp.json()`` / ``resp.text()``, which
read whatever the server sends into memory before parsing. The v0.4.0
security review measured it: a 380 MB JSON body read that way took the
process to 2.25 GB of memory. On a Raspberry Pi that ends Home Assistant.
The radar download (v0.3.1) and the MeteoSwiss station CSV (v0.3.4)
already had limits; the JSON APIs did not.

**The limit.** 8 MB per response. The largest real responses this
integration receives are a few hundred kilobytes (an Open-Meteo forecast
with the full variable set, the Swiss-wide Wetter-Alarm list), so the
limit leaves well over ten times the headroom while capping the worst case
at tens of megabytes of parsed Python objects instead of gigabytes.

**Behaviour kept from aiohttp.** ``read_json`` checks the Content-Type the
same way ``resp.json()`` does by default (raising aiohttp's own
ContentTypeError), and skips the check when ``content_type=None`` is
passed, as the Wetter-Alarm and Open-Meteo metadata calls did before. A
declared Content-Length above the limit is refused before any byte is
read; a response without one is cut off as soon as it passes the limit.
"""
from __future__ import annotations

import json
from typing import Any, Optional

MAX_API_RESPONSE_BYTES = 8 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024


class ResponseTooLarge(ValueError):
    """The server sent, or announced, more than the allowed number of bytes."""


async def read_bounded(resp: Any, *, limit: int = MAX_API_RESPONSE_BYTES) -> bytes:
    """Read the whole body, refusing anything above ``limit`` bytes."""
    declared = resp.headers.get("Content-Length") if resp.headers is not None else None
    if declared is not None:
        try:
            announced = int(declared)
        except (TypeError, ValueError):
            announced = None  # unparseable: rely on the streaming bound
        if announced is not None and announced > limit:
            raise ResponseTooLarge(
                f"response announces {announced} bytes, above the {limit} limit"
            )
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.content.iter_chunked(_CHUNK_BYTES):
        total += len(chunk)
        if total > limit:
            raise ResponseTooLarge(f"response exceeded the {limit} byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _check_content_type(resp: Any, expected: str) -> None:
    import aiohttp

    actual = (resp.headers.get("Content-Type", "") if resp.headers is not None else "").lower()
    if expected not in actual:
        raise aiohttp.ContentTypeError(
            resp.request_info,
            resp.history,
            status=resp.status,
            message=f"Attempt to decode JSON with unexpected mimetype: {actual}",
            headers=resp.headers,
        )


async def read_json(
    resp: Any,
    *,
    content_type: Optional[str] = "application/json",
    limit: int = MAX_API_RESPONSE_BYTES,
) -> Any:
    """Bounded replacement for ``await resp.json(content_type=...)``."""
    if content_type is not None:
        _check_content_type(resp, content_type)
    body = await read_bounded(resp, limit=limit)
    if not body.strip():
        # aiohttp's resp.json() returns None for an empty body.
        return None
    return json.loads(body.decode(_charset(resp)))


async def read_text(resp: Any, *, limit: int = MAX_API_RESPONSE_BYTES) -> str:
    """Bounded replacement for ``await resp.text()``."""
    body = await read_bounded(resp, limit=limit)
    return body.decode(_charset(resp), errors="replace")


def _charset(resp: Any) -> str:
    charset = getattr(resp, "charset", None)
    if not charset:
        return "utf-8"
    try:
        "".encode(charset)
    except LookupError:
        return "utf-8"
    return charset
