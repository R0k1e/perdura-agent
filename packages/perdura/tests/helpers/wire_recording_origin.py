"""One local HTTP origin that records how each request was framed on the wire.

A request's framing is what an origin decides on before it reads anything
else: a body-less method that arrives declaring a body is refused by origins
that never read one. A client-stack double cannot show that, because the
framing headers are added below it, so this origin reads the socket itself and
keeps what it saw.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

BODY_FRAMING_HEADERS = ("content-length", "transfer-encoding")
_BODYLESS_METHODS = frozenset({"GET", "HEAD", "DELETE"})
_PAGE = (
    b"<html><head><title>Framing Fixture</title></head><body><main>"
    b"<h1>Framing Fixture</h1><p>A page an origin serves only to a request "
    b"that declares no body.</p><p>This additional paragraph keeps the page "
    b"structurally meaningful for extraction.</p></main></body></html>"
)
# A body past the size at which a settled result is stored as its own blob.
_LARGE = b'{"served": true, "filler": "' + b"x" * 4096 + b'"}'


@dataclass(frozen=True)
class RecordedRequest:
    """One request as the origin's socket received it."""

    method: str
    path: str
    request_target: str
    headers: tuple[tuple[str, str], ...]
    # Every byte that followed the head, chunk framing included.
    body_wire_bytes: int
    payload: bytes

    @property
    def framing_headers(self) -> tuple[tuple[str, str], ...]:
        """The body-framing headers this request carried, in wire order."""

        return tuple(
            (name, value)
            for name, value in self.headers
            if name in BODY_FRAMING_HEADERS
        )


class _Handler(BaseHTTPRequestHandler):
    def _origin(self) -> WireRecordingOrigin:
        server = self.server
        if not isinstance(server, _Server):
            raise TypeError(
                "wire_recording_origin.py:_Handler._origin: handler is bound to "
                f"an unexpected server; server_type={type(server).__name__}"
            )
        return server.origin

    def _read_chunked(self) -> tuple[int, bytes]:
        wire_bytes = 0
        payload = bytearray()
        while True:
            size_line = self.rfile.readline()
            wire_bytes += len(size_line)
            size = int(size_line.split(b";", 1)[0].strip() or b"0", 16)
            if size == 0:
                break
            chunk = self.rfile.read(size + 2)
            wire_bytes += len(chunk)
            payload.extend(chunk[:size])
        while True:
            trailer = self.rfile.readline()
            wire_bytes += len(trailer)
            if trailer in (b"\r\n", b"\n", b""):
                break
        return wire_bytes, bytes(payload)

    def _serve(self) -> None:
        headers = tuple((name.lower(), value) for name, value in self.headers.items())
        declared = dict(headers)
        if "chunked" in declared.get("transfer-encoding", "").lower():
            wire_bytes, payload = self._read_chunked()
        else:
            payload = self.rfile.read(int(declared.get("content-length", "0")))
            wire_bytes = len(payload)
        request = RecordedRequest(
            method=self.command,
            path=self.path.split("?", 1)[0],
            request_target=self.path,
            headers=headers,
            body_wire_bytes=wire_bytes,
            payload=payload,
        )
        self._origin().record(request)
        if request.method in _BODYLESS_METHODS and request.framing_headers:
            self._respond(HTTPStatus.LENGTH_REQUIRED, b"", "text/plain")
            return
        if request.path == "/page":
            self._respond(HTTPStatus.OK, _PAGE, "text/html; charset=utf-8")
            return
        if request.path == "/large":
            self._respond(HTTPStatus.OK, _LARGE, "application/json")
            return
        self._respond(HTTPStatus.OK, b'{"served": true}', "application/json")

    def _respond(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = _serve
    do_HEAD = _serve
    do_DELETE = _serve
    do_POST = _serve
    do_PUT = _serve

    def log_message(self, format: str, *args: object) -> None:
        del format, args


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, host: str, origin: WireRecordingOrigin) -> None:
        super().__init__((host, 0), _Handler)
        self.origin = origin


@dataclass
class WireRecordingOrigin:
    """A real origin that answers 411 to a body-less method declaring a body."""

    # Not the Task's own network environment: see ``StreamingOrigin.host``.
    host: str = "0.0.0.0"
    port: int = 0
    _requests: list[RecordedRequest] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _server: _Server | None = None
    _thread: threading.Thread | None = None

    def record(self, request: RecordedRequest) -> None:
        with self._lock:
            self._requests.append(request)

    def requests_for(self, path: str) -> tuple[RecordedRequest, ...]:
        with self._lock:
            return tuple(item for item in self._requests if item.path == path)

    def only_request_for(self, path: str) -> RecordedRequest:
        requests = self.requests_for(path)
        if len(requests) != 1:
            raise AssertionError(
                "wire_recording_origin.py:only_request_for: expected exactly one "
                f"request; path={path!r} received={requests!r}"
            )
        return requests[0]

    def url(self, route: str) -> str:
        return f"http://{self.host}:{self.port}{route}"

    def __enter__(self) -> WireRecordingOrigin:
        server = _Server(self.host, self)
        self.port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._server = server
        self._thread = thread
        return self

    def __exit__(self, *_exc: object) -> None:
        server = self._server
        if server is not None:
            server.shutdown()
            server.server_close()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        self._server = None
        self._thread = None


__all__ = ["BODY_FRAMING_HEADERS", "RecordedRequest", "WireRecordingOrigin"]
