"""Vendors answered on this machine at their own HTTPS addresses.

A Host reaches the internet through the proxy its environment names and trusts
the certificates `SSL_CERT_FILE` names. This proxy ends the TLS connection of
every address it scripts and answers it here; it refuses every other address,
so a test that runs behind it contacts nobody. Nothing in the product is
replaced: the Host's own clients, routes and certificate checks run.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from helpers.scripted_mail_servers import create_tls_material


@dataclass(frozen=True)
class VendorRequest:
    """One request as the vendor received it."""

    host: str
    method: str
    path: str
    query: Mapping[str, str]
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> dict[str, object]:
        decoded = json.loads(self.body or b"{}")
        assert isinstance(decoded, dict), decoded
        return decoded

    def form(self) -> dict[str, str]:
        return dict(parse_qsl(self.body.decode()))


@dataclass(frozen=True)
class VendorReply:
    body: bytes = b""
    status: int = 200
    headers: Mapping[str, str] = field(
        default_factory=lambda: {"Content-Type": "application/json"}
    )


def json_reply(value: object, status: int = 200) -> VendorReply:
    return VendorReply(json.dumps(value).encode(), status)


type Vendor = Callable[[VendorRequest], VendorReply]


class ScriptedVendors:
    """The proxy, the vendors behind it and what it refused."""

    def __init__(self, root: Path, vendors: Mapping[str, Vendor]) -> None:
        tls = create_tls_material(root, *vendors)
        self.ca_path = tls.ca_cert_path
        self.refused: list[str] = []
        self.requests: list[VendorRequest] = []
        context = tls.server_context()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            vendor_host = ""

            def do_CONNECT(self) -> None:
                host = self.path.rsplit(":", 1)[0]
                if host not in vendors:
                    outer.refused.append(host)
                    self.send_error(403)
                    self.close_connection = True
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.flush()
                self.connection = context.wrap_socket(self.connection, server_side=True)
                self.rfile = self.connection.makefile("rb")
                self.wfile = self.connection.makefile("wb")
                self.vendor_host = host
                self.close_connection = False

            def _answer(self) -> None:
                if not self.vendor_host:
                    outer.refused.append(self.path)
                    self.send_error(403)
                    self.close_connection = True
                    return
                target = urlsplit(self.path)
                request = VendorRequest(
                    host=self.vendor_host,
                    method=self.command,
                    path=target.path,
                    query=dict(parse_qsl(target.query)),
                    headers={key.lower(): value for key, value in self.headers.items()},
                    body=self._body(),
                )
                outer.requests.append(request)
                reply = vendors[self.vendor_host](request)
                self.send_response(reply.status)
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(reply.body)))
                self.end_headers()
                self.wfile.write(reply.body)
                self.wfile.flush()

            def _body(self) -> bytes:
                if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
                    return self.rfile.read(int(self.headers.get("Content-Length") or 0))
                parts = []
                while size := int(self.rfile.readline().split(b";")[0], 16):
                    parts.append(self.rfile.read(size))
                    self.rfile.readline()
                self.rfile.readline()
                return b"".join(parts)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _answer

            def handle(self) -> None:
                try:
                    super().handle()
                except OSError:
                    # The Host left while its request was open, as it does when
                    # it stops during a long poll.
                    self.close_connection = True

            def finish(self) -> None:
                try:
                    super().finish()
                except OSError:
                    return

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def route(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Have a Host that starts from here on reach the internet through this."""

        address = f"http://127.0.0.1:{self.port}"
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, address)
            monkeypatch.setenv(name.lower(), address)
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(name, "127.0.0.1,localhost")
        monkeypatch.setenv("SSL_CERT_FILE", str(self.ca_path))

    def __enter__(self) -> ScriptedVendors:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()


__all__ = [
    "ScriptedVendors",
    "Vendor",
    "VendorReply",
    "VendorRequest",
    "json_reply",
]
