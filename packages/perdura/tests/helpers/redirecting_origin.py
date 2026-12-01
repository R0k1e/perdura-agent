"""A real local origin that answers `/start` with a redirect and records every path."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:
        server = self.server
        if not isinstance(server, _Server):
            raise TypeError(
                "redirecting_origin.py:_Handler.do_GET: handler is bound to an "
                f"unexpected server; server_type={type(server).__name__}"
            )
        origin = server.origin
        origin.record(self.path)
        if self.path == "/start" and origin.redirect_to is not None:
            self.send_response(302)
            self.send_header("Location", origin.redirect_to)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b'{"served": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, origin: RedirectingOrigin) -> None:
        # Not the Task's own network environment: it names a Host service.
        super().__init__(("0.0.0.0", 0), _Handler)
        self.origin = origin


class RedirectingOrigin:
    """Serves `/start` as a 302 to `redirect_to` (when set) and 200 elsewhere."""

    host = "0.0.0.0"

    def __init__(self, *, redirect_to: str | None = None) -> None:
        self.redirect_to = redirect_to
        self._paths: list[str] = []
        self._lock = threading.Lock()
        self._server = _Server(self)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def url(self, path: str) -> str:
        return f"http://{self.host}:{self.port}{path}"

    def record(self, path: str) -> None:
        with self._lock:
            self._paths.append(path)

    def hits(self, path: str) -> int:
        with self._lock:
            return self._paths.count(path)

    def __enter__(self) -> RedirectingOrigin:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
