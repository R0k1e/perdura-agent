"""A real local origin whose page polls ``/poll`` and counts every poll."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


def _page(poll_base: str, start_after_ms: int, *, cross_origin: bool) -> bytes:
    mode = ", mode: 'no-cors'" if cross_origin else ""
    acknowledge = (
        ""
        if cross_origin
        else "await fetch('/rendered?value=' + encodeURIComponent(message));"
    )
    return (
        "<!doctype html><html><body><output id='message'>start</output><script>"
        f"setTimeout(() => setInterval(async () => {{"
        f"  const r = await fetch('{poll_base}/poll', {{cache: 'no-store'{mode}}});"
        "  try { const message = await r.text();"
        "        document.getElementById('message').textContent = message;"
        f"        {acknowledge} }}"
        "  catch (e) {}"
        f"}}, 250), {start_after_ms});</script></body></html>"
    ).encode()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:
        server = self.server
        if not isinstance(server, _PollingServer):
            raise TypeError(
                "polling_origin.py:_Handler.do_GET: handler is bound to an "
                f"unexpected server; server_type={type(server).__name__}"
            )
        origin = server.origin
        if self.path.startswith("/poll"):
            body = origin.poll_hit()
        elif self.path.startswith("/rendered?"):
            (value,) = parse_qs(urlsplit(self.path).query)["value"]
            origin.rendered(value)
            body = b""
        else:
            body = origin.page
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _PollingServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, origin: PollingOrigin) -> None:
        super().__init__((origin.host, 0), _Handler)
        self.origin = origin


class PollingOrigin:
    """Serves one page that polls; ``message`` is what the next poll answers."""

    def __init__(
        self, *, polls: PollingOrigin | str | None = None, start_after_ms: int = 0
    ) -> None:
        self.host = "127.0.0.1"
        self.message = "start"
        self._hits = 0
        self._observed = threading.Condition()
        self._rendered: set[str] = set()
        self._server = _PollingServer(self)
        self.port = int(self._server.server_address[1])
        self._polls = polls
        self._start_after_ms = start_after_ms
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def page(self) -> bytes:
        target = self._polls
        if target is None:
            return _page("", self._start_after_ms, cross_origin=False)
        base = target if isinstance(target, str) else f"http://0.0.0.0:{target.port}"
        return _page(base, self._start_after_ms, cross_origin=True)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"

    @property
    def hits(self) -> int:
        with self._observed:
            return self._hits

    def poll_hit(self) -> bytes:
        with self._observed:
            self._hits += 1
            self._observed.notify_all()
            return self.message.encode()

    def rendered(self, value: str) -> None:
        with self._observed:
            self._rendered.add(value)
            self._observed.notify_all()

    def wait_for_hits(self, count: int, timeout: float) -> bool:
        with self._observed:
            return self._observed.wait_for(lambda: self._hits >= count, timeout)

    def wait_for_rendered(self, value: str, timeout: float) -> bool:
        with self._observed:
            return self._observed.wait_for(lambda: value in self._rendered, timeout)

    def __enter__(self) -> PollingOrigin:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
