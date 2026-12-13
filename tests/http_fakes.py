"""A fake aiohttp response that can only be read the bounded way.

v0.4.1 (SWF-SEC-003). It deliberately has no ``json()``, ``text()`` or
``read()``: a client that goes back to aiohttp's unbounded readers fails
every test that uses this fake, instead of passing silently.
"""
import json as _json


class _Content:
    def __init__(self, body: bytes):
        self._body = body

    async def iter_chunked(self, n):
        for i in range(0, len(self._body), n):
            yield self._body[i:i + n]


class FakeHTTPResponse:
    def __init__(self, *, status=200, body=b"", content_type="application/json",
                 content_length=None, charset="utf-8"):
        if not isinstance(body, (bytes, bytearray)):
            body = body.encode() if isinstance(body, str) else _json.dumps(body).encode()
        self.status = status
        self._body = bytes(body)
        self.content = _Content(self._body)
        self.headers = {"Content-Type": content_type}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)
        self.charset = charset
        self.request_info = None
        self.history = ()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")
