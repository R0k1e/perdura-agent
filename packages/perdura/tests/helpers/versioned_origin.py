"""A real local origin whose pages state a version, or state none."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType


@dataclass
class Page:
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:
        server = self.server
        assert isinstance(server, _VersionedServer)
        page = server.pages.get(self.path)
        if page is None:
            self._answer(404, {}, b"")
            return
        unchanged = any(
            self.headers.get(condition) == page.headers.get(header, object())
            for condition, header in (
                ("If-None-Match", "ETag"),
                ("If-Modified-Since", "Last-Modified"),
            )
        )
        server.statuses.append(304 if unchanged else 200)
        self._answer(
            304 if unchanged else 200, page.headers, b"" if unchanged else page.body
        )

    def _answer(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _VersionedServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.pages: dict[str, Page] = {}
        self.statuses: list[int] = []


class VersionedOrigin:
    """``pages`` is what each path serves now; ``statuses`` what it answered."""

    def __init__(self) -> None:
        self._server = _VersionedServer()
        self.pages = self._server.pages
        self.statuses = self._server.statuses
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}{path}"

    def __enter__(self) -> VersionedOrigin:
        self._thread.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        del kind, error, traceback
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
