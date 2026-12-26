"""Real local origins that stream, gate, echo, and fail on demand.

Every route writes incrementally and flushes, so a consumer that only appears
to stream cannot pass: the gated routes block until the test observes partial
delivery, and the upload route announces its first received block before the
producer is allowed to continue.
"""

from __future__ import annotations

import json
import socket
import socketserver
import ssl
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_mail_servers import create_tls_material

_GATE_TIMEOUT_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS
_BLOCK_FILL = b"\xa5"


def block_payload(size: int) -> bytes:
    """The one deterministic block body every origin route writes."""

    return _BLOCK_FILL * size


class _StreamingHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def origin(self) -> StreamingOrigin:
        server = self.server
        if not isinstance(server, _StreamingHttpServer):
            raise TypeError(
                "streaming_origin.py:_StreamingHandler.origin: handler is bound to "
                f"an unexpected server; server_type={type(server).__name__}"
            )
        return server.origin

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def _query(self) -> dict[str, list[str]]:
        return parse_qs(urlsplit(self.path).query)

    def _int_param(self, name: str, default: int) -> int:
        values = self._query().get(name)
        return int(values[0]) if values else default

    def _route(self) -> str:
        return urlsplit(self.path).path

    def _read_request_body(self) -> int:
        declared = self.headers.get("Content-Length")
        chunked = (self.headers.get("Transfer-Encoding") or "").lower() == "chunked"
        total = 0
        if chunked:
            while True:
                size_line = self.rfile.readline().strip()
                size = int(size_line.split(b";", 1)[0] or b"0", 16)
                if size == 0:
                    self.rfile.readline()
                    break
                total += len(self.rfile.read(size))
                self.rfile.readline()
                self.origin.first_upload_block.set()
            return total
        remaining = int(declared) if declared is not None else 0
        while remaining > 0:
            block = self.rfile.read(min(remaining, 1024 * 1024))
            if not block:
                break
            remaining -= len(block)
            total += len(block)
            self.origin.first_upload_block.set()
        return total

    def do_GET(self) -> None:
        route = self._route()
        self.origin.asked[self.path] += 1
        if route == "/large-page":
            self._serve_large_page()
            return
        if route == "/sse-page":
            self._serve_sse_page()
            return
        if route == "/blocks":
            self._serve_blocks(gated=False)
            return
        if route == "/gated":
            self._serve_blocks(gated=True)
            return
        if route == "/sse":
            self._serve_sse()
            return
        if route == "/redirect":
            self._serve_redirect()
            return
        if route == "/slow":
            self._serve_slow()
            return
        if route == "/crash":
            self._serve_crash()
            return
        if route == "/hello":
            self._serve_bytes(b"hello", "text/plain")
            return
        self.send_error(404, f"unknown route {route!r}")

    def _serve_sse_page(self) -> None:
        payload = b"""<!doctype html>
<html><body><output id="result">waiting</output><script>
const source = new EventSource('/sse');
source.addEventListener('first', (event) => {
  document.getElementById('result').textContent = event.data;
  document.getElementById('result').dataset.ready = 'true';
});
</script></body></html>"""
        self._serve_bytes(payload, "text/html; charset=utf-8")

    def _serve_large_page(self) -> None:
        payload = b"""<!doctype html>
<html><body><output id="result">waiting</output><script>
fetch('/blocks?count=5&size=8388608').then((response) => response.arrayBuffer()).then((body) => {
  document.getElementById('result').textContent = String(body.byteLength);
  document.getElementById('result').dataset.ready = 'true';
});
</script></body></html>"""
        self._serve_bytes(payload, "text/html; charset=utf-8")

    def do_POST(self) -> None:
        route = self._route()
        if route != "/upload":
            self.send_error(404, f"unknown route {route!r}")
            return
        total = self._read_request_body()
        self.origin.upload_total = total
        self._serve_bytes(
            json.dumps({"received": total}).encode("utf-8"),
            "application/json",
        )

    def _serve_bytes(self, payload: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()

    def _serve_blocks(self, *, gated: bool) -> None:
        count = self._int_param("count", 1)
        size = self._int_param("size", 1024)
        block = block_payload(size)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(count * size))
        self.end_headers()
        for index in range(count):
            self.wfile.write(block)
            self.wfile.flush()
            if gated and index == 0:
                self.origin.first_block_written.set()
                self.origin.release.wait(_GATE_TIMEOUT_SECONDS)

    def _serve_sse(self) -> None:
        count = self._int_param("count", 1)
        size = self._int_param("size", 1024)
        first = b"event: first\ndata: opening\n\n"
        bulk = b"event: bulk\ndata: " + block_payload(size) + b"\n\n"
        last = b"event: last\ndata: closing\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        # Length-delimited rather than close-delimited: the property under test
        # is when the first event arrives, not how the stream ends, and a
        # close-delimited body races the client's last read.
        self.send_header(
            "Content-Length", str(len(first) + count * len(bulk) + len(last))
        )
        self.end_headers()
        self.wfile.write(first)
        self.wfile.flush()
        self.origin.first_block_written.set()
        self.origin.release.wait(_GATE_TIMEOUT_SECONDS)
        for index in range(count):
            self.wfile.write(bulk)
            self.wfile.flush()
            del index
        self.wfile.write(last)
        self.wfile.flush()

    def _serve_redirect(self) -> None:
        location = self._query().get("location", [""])[0]
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_slow(self) -> None:
        seconds = float(self._query().get("seconds", ["5"])[0])
        time.sleep(seconds)
        self._serve_bytes(b"late", "text/plain")

    def _serve_crash(self) -> None:
        size = self._int_param("size", 1024)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size * 2))
        self.end_headers()
        self.wfile.write(block_payload(size))
        self.wfile.flush()
        self.close_connection = True
        self.connection.close()


class _StreamingHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        origin: StreamingOrigin,
    ) -> None:
        self.origin = origin
        super().__init__(address, handler)

    def handle_error(self, request: object, client_address: object) -> None:
        del request, client_address


@dataclass
class StreamingOrigin:
    """One real HTTP origin with gated, streaming, and failing routes."""

    # Not the Task's own network environment: the unspecified address is a
    # kernel behavior rather than a property of the address, so a Task reaching
    # it needs its own Network permission. That is what makes this fixture an
    # external origin while staying entirely on this machine.
    host: str = "0.0.0.0"
    port: int = 0
    upload_total: int = 0
    # How often each path was asked for, its query included.
    asked: Counter[str] = field(default_factory=Counter)
    release: threading.Event = field(default_factory=threading.Event)
    first_block_written: threading.Event = field(default_factory=threading.Event)
    first_upload_block: threading.Event = field(default_factory=threading.Event)
    _server: _StreamingHttpServer | None = None
    _thread: threading.Thread | None = None

    def start(self) -> None:
        server = _StreamingHttpServer((self.host, 0), _StreamingHandler, self)
        self.port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._server = server
        self._thread = thread

    def stop(self) -> None:
        self.release.set()
        server = self._server
        if server is not None:
            # shutdown waits for the in-flight handler. A browser that stops
            # reading leaves that write blocked, which used to hold the worker
            # until the integration shard's ceiling. Close the socket if the
            # handler has not returned.
            closer = threading.Thread(target=server.shutdown, daemon=True)
            closer.start()
            # product-budget: shutdown can wait on a held stream; the close below releases it and the join after it waits
            closer.join(timeout=2)
            server.server_close()
            closer.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        self._server = None
        self._thread = None

    def __enter__(self) -> StreamingOrigin:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def url(self, route: str) -> str:
        return f"{self.base_url}{route}"


class _EchoHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        if not isinstance(server, _EchoTcpServer):
            raise TypeError(
                "streaming_origin.py:_EchoHandler.handle: unexpected server; "
                f"server_type={type(server).__name__}"
            )
        connection = server.wrap(self.request)
        try:
            while True:
                block = connection.recv(1024 * 1024)
                if not block:
                    break
                connection.sendall(block)
        finally:
            connection.close()


class _EchoTcpServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        context: ssl.SSLContext | None,
    ) -> None:
        self._context = context
        super().__init__(address, _EchoHandler)

    def wrap(self, connection: socket.socket) -> socket.socket:
        if self._context is None:
            return connection
        return self._context.wrap_socket(connection, server_side=True)

    def handle_error(self, request: object, client_address: object) -> None:
        del request, client_address


@dataclass
class EchoOrigin:
    """One real TCP origin that echoes every byte back, optionally under TLS."""

    # Not the Task's own network environment: the unspecified address is a
    # kernel behavior rather than a property of the address, so a Task reaching
    # it needs its own Network permission. That is what makes this fixture an
    # external origin while staying entirely on this machine.
    host: str = "0.0.0.0"
    tls_root: Path | None = None
    port: int = 0
    ca_cert_path: Path | None = None
    _server: _EchoTcpServer | None = None
    _thread: threading.Thread | None = None

    def start(self) -> None:
        context: ssl.SSLContext | None = None
        if self.tls_root is not None:
            material = create_tls_material(self.tls_root, self.host)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(
                str(material.server_cert_path),
                str(material.server_key_path),
            )
            self.ca_cert_path = material.ca_cert_path
        server = _EchoTcpServer((self.host, 0), context)
        self.port = int(server.server_address[1])
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self._server = server
        self._thread = thread

    def stop(self) -> None:
        server = self._server
        if server is not None:
            server.shutdown()
            server.server_close()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        self._server = None
        self._thread = None

    def __enter__(self) -> EchoOrigin:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


__all__ = ["EchoOrigin", "StreamingOrigin", "block_payload"]
