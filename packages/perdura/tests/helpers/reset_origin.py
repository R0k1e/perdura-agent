"""A real TCP origin that resets its first connections, for browser navigation tests."""

from __future__ import annotations

import socket
import struct
import threading

from perdura.abi.plugin.permission import NetworkNamespace
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority

from helpers.network_object_admission import endpoint_authority, endpoint_rule
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS

_PAGE_BODY = (
    b"<!doctype html><html><body><output id='result'>served after "
    b"retry</output></body></html>"
)


class ResetThenServeOrigin:
    """A real TCP origin whose first N connections reset before any byte.

    Every connection after that serves a minimal real HTML page. Mirrors a
    local proxy client (Playwright) whose very first attempt loses the
    connection before the origin answers, which is what a Chromium
    `net::ERR_CONNECTION_RESET`/`net::ERR_EMPTY_RESPONSE` navigate failure
    looks like at the socket level.
    """

    def __init__(self, *, resets_before_success: int) -> None:
        self.host = "127.0.0.1"
        self.port = 0
        self.connection_count = 0
        self._resets_before_success = resets_before_success
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, 0))
        sock.listen(8)
        sock.settimeout(0.5)
        self.port = sock.getsockname()[1]
        self._sock = sock
        thread = threading.Thread(target=self._serve, daemon=True)
        thread.start()
        self._thread = thread

    def _serve(self) -> None:
        sock = self._sock
        if sock is None:
            raise RuntimeError(
                "reset_origin.py:ResetThenServeOrigin._serve: server socket is unset"
            )
        while not self._stop.is_set():
            try:
                connection, _address = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with self._lock:
                index = self.connection_count
                self.connection_count += 1
            if index < self._resets_before_success:
                connection.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
                connection.close()
                continue
            self._serve_page(connection)

    def _serve_page(self, connection: socket.socket) -> None:
        try:
            connection.recv(65536)
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/html; charset=utf-8\r\n"
                b"Content-Length: " + str(len(_PAGE_BODY)).encode("ascii") + b"\r\n"
                b"Connection: close\r\n\r\n" + _PAGE_BODY
            )
            connection.sendall(response)
        finally:
            connection.close()

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        if sock is not None:
            sock.close()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)

    def __enter__(self) -> ResetThenServeOrigin:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/page"


def authority_for(origin: ResetThenServeOrigin) -> TaskEgressAuthority:
    return endpoint_authority(
        rules=(
            endpoint_rule(origin.host, origin.port, namespace=NetworkNamespace.HOST),
        ),
    )


__all__ = ["ResetThenServeOrigin", "authority_for"]
