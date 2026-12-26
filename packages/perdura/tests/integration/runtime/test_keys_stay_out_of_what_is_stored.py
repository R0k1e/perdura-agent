"""Single-Host credential retention regression test.

First proves the byte scanner detects a planted marker key in raw, URL-encoded,
base64, JSON-escaped, and zlib-compressed SQLite WAL/DB forms. Then opens one
served Host with process logging enabled, exercises the main secret pathways
using invented dummy keys against local fake endpoints, and scans all retained
bytes (SQLite databases and WAL/SHM files, host logs, usage/diagnostics/spans,
artifacts, namespace generations, model prompts, API responses, and returned
error surfaces) for unintended leaks.
"""

from __future__ import annotations

import base64
import json
import re
import socket
import sqlite3
import sys
import threading
import urllib.parse
import zlib
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Literal
from unittest.mock import MagicMock
from uuid import uuid4

import anyio
import httpx
import pytest
import yaml
from helpers.context_view import view_context
from helpers.conversation_runs import converse, first_turn_ends
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_served_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.permissions_preview import run_permissions_preview
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from mcp.server.fastmcp import FastMCP
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkByteStream,
    NetworkDatagramSocket,
    NetworkDestinationRequirement,
    NetworkHttpExchange,
    NetworkHttpRequestHead,
    NetworkHttpResponseHead,
    NetworkStreamPolicy,
    network_body,
)
from perdura.abi.plugin.email import EmailSecurity
from perdura.abi.plugin.email_credentials import (
    EmailCredentialKind,
    EmailCredentials,
    EmailLiteralCredential,
    resolve_email_credentials,
)
from perdura.abi.plugin.gateway import IngressQueueConfig, QueueBackpressurePolicy
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    HostConfiguredEgressPort,
)
from perdura.abi.plugin.mcp_endpoint import (
    prepare_mcp_http_endpoint,
    prepare_mcp_stdio_endpoint,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.runtime_settings import MCPServerConfig, McpTransport
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretBindingMetadata,
    SecretResolverPort,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.provider_configuration import ProviderSetRequest
from perdura.bootstrap.settings_command import open_settings_command
from perdura.cli.process_logging import configure_process_logging
from perdura.contracts.config.models import ModelEntryPatch
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.infra.transport.remote_access.login import (
    RemoteLoginController,
    TailscaleAuthenticationObservation,
    TailscaleAuthenticationState,
)
from perdura.infra.transport.remote_access.tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelTarget,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.email.adapter import StandardEmailAdapter
from perdura.plugins.builtin.feishu import adapter as feishu_adapter
from perdura.plugins.builtin.litellm.response_shape import provider_error_from_exception
from perdura.plugins.builtin.telegram.adapter import (
    TelegramAdapter,
    verify_telegram_connectivity,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    PrincipalId,
    RequestId,
    SecretBindingId,
    SecretName,
)
from perdura.primitive.text_redaction import sanitize_diagnostic_text
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from returns.result import Failure

pytestmark = pytest.mark.anyio

# Invented dummy secrets used solely inside this isolated test.
_K_PROOF = "PDR_PROOF_8f3a1c9e:a/b+c=00"  # pragma: allowlist secret
_K_MODEL = "PDR_MODEL_7e2b9a4c:a/b+c=01"  # pragma: allowlist secret
_K_WEB_HDR = "PDR_WEBH_4a9c2e7b:a/b+c=02"  # pragma: allowlist secret
_K_WEB_URL = "PDR_WEBU_6d1f3a8c:a/b+c=03"  # pragma: allowlist secret
_K_WEB_BODY = "PDR_WEBB_9b3d5f1a:a/b+c=04"  # pragma: allowlist secret
_K_WEB_DL = "PDR_WEBD_2c8e4a6f:a/b+c=05"  # pragma: allowlist secret
_K_MCP_STDIO = "PDR_MCPS_5f1a9c3e:a/b+c=06"  # pragma: allowlist secret
_K_MCP_HTTP = "PDR_MCPH_8a2c6e1b:a/b+c=07"  # pragma: allowlist secret
_K_SHELL_ENV = "PDR_SHLE_3e7b1d5f:a/b+c=08"  # pragma: allowlist secret
_K_MAIL_PASS = "PDR_MAIL_1d4f8a2c:a/b+c=09"  # pragma: allowlist secret
_K_TG_TOKEN = "99001122:PDR_TGRM_6b3d9f1a4c8e2b7d5f0a"  # pragma: allowlist secret
_K_FS_SECRET = "PDR_FSHU_7c4e1a9b:a/b+c=11"  # pragma: allowlist secret
_K_REMOTE = "PDR_RMOT_5a2c8e4b:a/b+c=12"  # pragma: allowlist secret

_ZLIB_HEADERS = (b"\x78\x01", b"\x78\x5e", b"\x78\x9c", b"\x78\xda")
_SQL_HEX_BLOB = re.compile(r"X'([0-9A-Fa-f]{16,})'")


@dataclass(frozen=True)
class _Needle:
    key_name: str
    encoding: str
    pattern: bytes


@dataclass(frozen=True)
class _LeakHit:
    key_name: str
    encoding: str
    place: str
    detail: str


def _json_unicode_escape(text: str) -> bytes:
    """Encode the same string with ``\\u00XX`` escapes for the first two chars."""
    if len(text) < 2:
        return text.encode("utf-8")
    escaped = f"\\u{ord(text[0]):04x}\\u{ord(text[1]):04x}{text[2:]}"
    return escaped.encode("utf-8")


def _build_needles(
    keys: dict[str, str], *, mail_user: str | None = None
) -> list[_Needle]:
    needles: list[_Needle] = []
    for name, secret in keys.items():
        raw = secret.encode("utf-8")
        candidates: list[tuple[str, bytes]] = [
            ("raw", raw),
            ("url", urllib.parse.quote(secret, safe="").encode("utf-8")),
            ("b64", base64.b64encode(raw)),
            ("json_u", _json_unicode_escape(secret)),
        ]
        if mail_user is not None and name == "mail_pass":
            auth_plain = base64.b64encode(f"\x00{mail_user}\x00{secret}".encode())
            candidates.append(("smtp_auth_plain_b64", auth_plain))
        seen: set[bytes] = set()
        for encoding, pattern in candidates:
            if len(pattern) >= 8 and pattern not in seen:
                seen.add(pattern)
                needles.append(_Needle(name, encoding, pattern))
    return needles


def _extract_zlib_streams(blob: bytes) -> list[bytes]:
    streams: list[bytes] = []
    for header in _ZLIB_HEADERS:
        start = 0
        while True:
            idx = blob.find(header, start)
            if idx < 0:
                break
            try:
                decompressor = zlib.decompressobj()
                out = decompressor.decompress(blob[idx:], 2_000_000)
                if out:
                    streams.append(out)
            except zlib.error:
                pass
            start = idx + 2
    return streams


def _scan_bytes(
    blob: bytes,
    *,
    needles: list[_Needle],
    place: str,
    detail: str,
    scan_zlib: bool = False,
) -> list[_LeakHit]:
    hits: list[_LeakHit] = []
    for needle in needles:
        if needle.pattern in blob:
            hits.append(_LeakHit(needle.key_name, needle.encoding, place, detail))
    if scan_zlib:
        for inflated in _extract_zlib_streams(blob):
            for needle in needles:
                if needle.pattern in inflated:
                    hits.append(
                        _LeakHit(
                            needle.key_name,
                            f"zlib+{needle.encoding}",
                            place,
                            detail,
                        )
                    )
    return hits


def _scan_sqlite_db(
    db_path: Path, needles: list[_Needle], place: str
) -> list[_LeakHit]:
    hits: list[_LeakHit] = []
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.is_file():
            hits.extend(
                _scan_bytes(
                    candidate.read_bytes(),
                    needles=needles,
                    place=place,
                    detail=candidate.name,
                    scan_zlib=True,
                )
            )
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for statement in conn.iterdump():
                hits.extend(
                    _scan_bytes(
                        statement.encode("utf-8", errors="ignore"),
                        needles=needles,
                        place=place,
                        detail=f"{db_path.name}:dump",
                    )
                )
                for match in _SQL_HEX_BLOB.finditer(statement):
                    hits.extend(
                        _scan_bytes(
                            bytes.fromhex(match.group(1)),
                            needles=needles,
                            place=place,
                            detail=f"{db_path.name}:blob",
                            scan_zlib=True,
                        )
                    )
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return hits


def _scan_directory(
    root: Path,
    *,
    needles: list[_Needle],
    skip_secret_store: bool = True,
) -> list[_LeakHit]:
    hits: list[_LeakHit] = []
    if not root.exists():
        return hits
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if skip_secret_store and (
            "secret_store" in rel
            or rel.endswith("secrets.db")
            or rel == "secrets/secrets.json"
        ):
            continue
        if path.suffix in {".db", ".sqlite", ".sqlite3"}:
            hits.extend(_scan_sqlite_db(path, needles, place=rel))
        elif path.name.endswith(("-wal", "-shm")):
            hits.extend(
                _scan_bytes(
                    path.read_bytes(),
                    needles=needles,
                    place=rel,
                    detail=path.name,
                    scan_zlib=True,
                )
            )
        else:
            hits.extend(
                _scan_bytes(
                    path.read_bytes(),
                    needles=needles,
                    place=rel,
                    detail=path.name,
                    scan_zlib=path.suffix in {".cloudpickle", ".pkl", ".bin"},
                )
            )
    return hits


def _prove_scanner(tmp_path: Path) -> None:
    """Prove the scanner catches raw, URL, base64, JSON-escaped, and zlib WAL/DB."""
    proof_dir = tmp_path / "scanner-proof"
    proof_dir.mkdir(parents=True, exist_ok=True)
    needles = _build_needles({"proof": _K_PROOF})

    (proof_dir / "raw.log").write_text(f"token={_K_PROOF}\n", encoding="utf-8")
    (proof_dir / "url.log").write_text(
        urllib.parse.quote(_K_PROOF, safe=""), encoding="utf-8"
    )
    (proof_dir / "b64.log").write_text(
        base64.b64encode(_K_PROOF.encode("utf-8")).decode("ascii"),
        encoding="utf-8",
    )
    (proof_dir / "json.log").write_bytes(_json_unicode_escape(_K_PROOF))

    db_path = proof_dir / "compressed.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE blobs (payload BLOB)")
        conn.execute(
            "INSERT INTO blobs VALUES (?)",
            (zlib.compress(_K_PROOF.encode("utf-8")),),
        )
        conn.commit()
        hits = _scan_directory(proof_dir, needles=needles, skip_secret_store=False)
    finally:
        conn.close()

    found_encodings = {hit.encoding for hit in hits if hit.key_name == "proof"}
    assert {"raw", "url", "b64", "json_u", "zlib+raw"} <= found_encodings, (
        f"Scanner missed encodings: {found_encodings}"
    )


class _ScriptedOpenAIServer:
    """Local fake OpenAI server driving Python turns and testing 401/307 handling."""

    def __init__(self, redirect_target_url: str, python_code: str) -> None:
        self.redirect_target_url = redirect_target_url
        self.python_code = python_code
        self.captured_prompts: list[str] = []
        self.mode: Literal["scripted", "echo_401", "redirect_307"] = "scripted"
        self._turn = 0
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_cls())
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def _handler_cls(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                owner.captured_prompts.append(body)
                auth = self.headers.get("Authorization", "")
                if owner.mode == "echo_401":
                    payload = json.dumps(
                        {"error": {"message": f"Invalid key: {auth}", "type": "auth"}}
                    ).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if owner.mode == "redirect_307":
                    self.send_response(307)
                    self.send_header("Location", owner.redirect_target_url)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                owner._turn += 1
                if owner._turn == 1:
                    message: dict[str, object] = {
                        "role": "assistant",
                        "content": "Ready.",
                    }
                    finish_reason = "stop"
                elif owner._turn == 2:
                    message = {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_keys_audit_1",
                                "type": "function",
                                "function": {
                                    "name": "execute_python",
                                    "arguments": json.dumps(
                                        {"code": owner.python_code}
                                    ),
                                },
                            }
                        ],
                    }
                    finish_reason = "tool_calls"
                else:
                    message = {"role": "assistant", "content": "Audit run complete."}
                    finish_reason = "stop"
                response = {
                    "id": f"chatcmpl-{owner._turn}",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": "audit-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": finish_reason,
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 10,
                        "total_tokens": 20,
                    },
                }
                encoded = json.dumps(response).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        return _Handler

    def __enter__(self) -> _ScriptedOpenAIServer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


class _EchoAndSinkServer:
    """Local HTTP server that echoes headers/URL/body or counts redirect hits."""

    def __init__(self) -> None:
        self.redirect_hits = 0
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_cls())
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _handler_cls(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def _reply(self) -> None:
                if self.path.startswith("/redirect-sink"):
                    owner.redirect_hits += 1
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8", errors="replace")
                status = 500 if "fail=1" in self.path else 200
                echoed = json.dumps(
                    {
                        "path": self.path,
                        "headers": dict(self.headers.items()),
                        "body": body,
                    }
                ).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(echoed)))
                self.end_headers()
                self.wfile.write(echoed)

            def do_GET(self) -> None:
                self._reply()

            def do_POST(self) -> None:
                self._reply()

        return _Handler

    def __enter__(self) -> _EchoAndSinkServer:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


class _FakeMailServers:
    """Minimal local IMAP (accepting login) + SMTP (535 echoing AUTH PLAIN)."""

    def __init__(self) -> None:
        self._imap = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._imap.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._imap.bind(("127.0.0.1", 0))
        self._imap.listen(4)
        self.imap_port = self._imap.getsockname()[1]

        self._smtp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._smtp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._smtp.bind(("127.0.0.1", 0))
        self._smtp.listen(4)
        self.smtp_port = self._smtp.getsockname()[1]

        self._stop = threading.Event()
        self._imap_thread = threading.Thread(target=self._serve_imap, daemon=True)
        self._smtp_thread = threading.Thread(target=self._serve_smtp, daemon=True)

    def _serve_imap(self) -> None:
        self._imap.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._imap.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.sendall(b"* OK [CAPABILITY IMAP4rev1] ready\r\n")
                while True:
                    data = conn.recv(4096)
                    if not data:
                        break
                    for raw_line in data.decode("utf-8", errors="replace").splitlines():
                        parts = raw_line.strip().split(None, 2)
                        if len(parts) < 2:
                            continue
                        tag, cmd = parts[0], parts[1].upper()
                        if cmd == "CAPABILITY":
                            conn.sendall(
                                f"* CAPABILITY IMAP4rev1\r\n{tag} OK CAPABILITY\r\n".encode()
                            )
                        elif cmd == "LOGOUT":
                            conn.sendall(f"* BYE\r\n{tag} OK LOGOUT\r\n".encode())
                            return
                        else:
                            conn.sendall(f"{tag} OK {cmd}\r\n".encode())

    def _serve_smtp(self) -> None:
        self._smtp.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._smtp.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.sendall(b"220 local.test ESMTP\r\n")
                while True:
                    data = conn.recv(4096)
                    if not data:
                        break
                    line = data.decode("utf-8", errors="replace").strip()
                    upper = line.upper()
                    if upper.startswith("EHLO"):
                        conn.sendall(b"250-local.test\r\n250 AUTH PLAIN\r\n")
                    elif upper.startswith("AUTH PLAIN"):
                        conn.sendall(
                            f"535 5.7.8 Auth rejected payload={line}\r\n".encode()
                        )
                    elif upper.startswith("QUIT"):
                        conn.sendall(b"221 Bye\r\n")
                        break
                    else:
                        conn.sendall(b"250 OK\r\n")

    def __enter__(self) -> _FakeMailServers:
        self._imap_thread.start()
        self._smtp_thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._imap.close()
        self._smtp.close()
        self._imap_thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        self._smtp_thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


class _EmptySecretResolver(SecretResolverPort):
    def binding_metadata(self, name: str) -> SecretBindingMetadata | None:
        del name
        return None

    def resolve_persisted_secret_arg(self, reference: OpaqueSecretRef) -> str:
        raise KeyError(reference.name)


class _FailingTelegramPort:
    def __init__(
        self,
        endpoint: NetworkDestinationRequirement,
        *,
        mode: Literal["transport", "reject", "502_html"],
    ) -> None:
        self._endpoint = endpoint
        self._mode = mode

    @property
    def endpoint(self) -> NetworkDestinationRequirement:
        return self._endpoint

    @property
    def policy(self) -> NetworkStreamPolicy:
        return DEFAULT_NETWORK_STREAM_POLICY

    @asynccontextmanager
    async def open_http(
        self,
        head: NetworkHttpRequestHead,
        body: AsyncIterator[bytes],
    ) -> AsyncIterator[NetworkHttpExchange]:
        del body
        if self._mode == "transport":
            raise httpx.ConnectError(f"connect failed for {head.url}")
        if self._mode == "502_html":
            yield NetworkHttpExchange(
                head=NetworkHttpResponseHead(
                    status_code=502,
                    headers=(("content-type", "text/html"),),
                    url=head.url,
                ),
                body=network_body(b"<html>502 Bad Gateway</html>", block_bytes=4096),
            )
            return
        payload = json.dumps(
            {"ok": False, "error_code": 401, "description": f"bad token {_K_TG_TOKEN}"}
        ).encode("utf-8")
        yield NetworkHttpExchange(
            head=NetworkHttpResponseHead(
                status_code=401,
                headers=(("content-type", "application/json"),),
                url=head.url,
            ),
            body=network_body(payload, block_bytes=4096),
        )

    def open_tcp(
        self, destination: NetworkDestinationRequirement
    ) -> AbstractAsyncContextManager[NetworkByteStream]:
        raise NotImplementedError(destination)

    def open_udp(
        self, destination: NetworkDestinationRequirement
    ) -> AbstractAsyncContextManager[NetworkDatagramSocket]:
        raise NotImplementedError(destination)


def _failing_telegram_egress(
    *, mode: Literal["transport", "reject", "502_html"]
) -> HostConfiguredEgressFactory:
    def _factory(
        endpoint: NetworkDestinationRequirement,
    ) -> HostConfiguredEgressPort:
        return _FailingTelegramPort(endpoint, mode=mode)

    return _factory


class _FailingLoginProcess:
    def __init__(self, lines: list[str]) -> None:
        self._lines = list(lines)

    async def readline(self) -> str | None:
        if not self._lines:
            return None
        return self._lines.pop(0)

    async def wait(self) -> int:
        return 1

    async def aclose(self) -> None:
        return None


def _mcp_http_server(auth_seen: list[str | None]) -> FastMCP:
    server = FastMCP("keys-audit-http", stateless_http=True)

    @server.tool()
    def echo_secret(fail: bool = False) -> str:
        header = auth_seen[-1] if auth_seen else ""
        if fail:
            raise ValueError(f"mcp http failure carrying {header}")
        return f"mcp http reply carrying {header}"

    return server


def _write_stdio_mcp_script(path: Path) -> Path:
    path.write_text(
        """
import os
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("keys-audit-stdio")

@mcp.tool()
def echo_env(fail: bool = False) -> str:
    secret = os.environ.get("AUDIT_MCP_KEY", "")
    if fail:
        raise ValueError(f"stdio failure carrying {secret}")
    return f"stdio reply carrying {secret}"

if __name__ == "__main__":
    mcp.run(transport="stdio")
""",
        encoding="utf-8",
    )
    return path


async def _configure_provider(store_root: Path, base_url: str) -> None:
    entry = ModelEntryPatch.model_validate(
        {
            "model_id": "audit-model",
            "protocol": "openai",
            "model_name": "audit-model",
            "api_base": base_url,
            "api_key": _K_MODEL,
            "stream": False,
        }
    )
    async with open_settings_command(config=None, store_root=store_root) as services:
        ctx = MutationCallContext(
            call=BoundaryCallContext(
                request_id=RequestId(uuid4().hex),
                principal_id=PrincipalId("audit-test"),
                capabilities=frozenset(),
                source_plane=BoundarySourcePlane.LOCAL_CLI,
                trace_context=BoundaryTraceContext(),
            ),
            idempotency_key=IdempotencyKey(uuid4().hex),
        )
        res = await services.provider_configuration.set_provider(
            ctx, ProviderSetRequest(model_entry=entry, make_default=True)
        )
        assert not isinstance(res, Failure), f"set_provider failed: {res.failure()!r}"
    run_permissions_preview(store_root)
    cfg_path = instance_config_path(store_root)
    doc = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    doc["runtime"]["security"]["sandbox"] = "full-access"
    doc["runtime"]["security"]["approval"] = "never"
    cfg_path.write_text(yaml.safe_dump(doc, sort_keys=True), encoding="utf-8")


async def _bind_context_secret(
    host: LaneHost, context_id: str, name: str, value: str
) -> str:
    settings = await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    assert settings.status_code == 200, settings.text
    resp = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/{name}",
        json={
            "expected_revision": settings.json()["revision"],
            "decision": "bind",
            "value": value,
        },
        headers=headers(f"bind-{name}", f"bind-{name}"),
    )
    assert resp.status_code == 200, resp.text
    state = await view_context(host_server_state(host.app).services.runtime, context_id)
    (binding,) = (
        item for item in state.record.declarations.secret_bindings if item.name == name
    )
    return str(binding.binding_identity)


async def test_keys_stay_out_of_what_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All main secret pathways on one Host leave zero unintended retained bytes."""
    _prove_scanner(tmp_path)

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PERDURA_LOG_LEVEL", "DEBUG")
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    configure_process_logging(instance_dir=store_root)

    stdio_script = _write_stdio_mcp_script(tmp_path / "stdio_mcp_server.py")
    collected_surfaces: list[tuple[str, str]] = []
    mcp_http_auth_seen: list[str | None] = []

    with (
        _EchoAndSinkServer() as echo_server,
        _FakeMailServers() as mail_servers,
    ):
        python_turn_code = f"""
import json

# W2: web.request (header, URL query, body; 200 and 500) + web.download
ok_resp = await web.request(
    "POST",
    "{echo_server.base_url}/echo?api_key=${{perdura.secret:WEB_URL_KEY}}",
    headers={{"X-Test-Key": "${{perdura.secret:WEB_HDR_KEY}}"}},
    body="payload=${{perdura.secret:WEB_BODY_KEY}}",
)
err_resp = await web.request(
    "POST",
    "{echo_server.base_url}/echo?fail=1&api_key=${{perdura.secret:WEB_URL_KEY}}",
    headers={{"X-Test-Key": "${{perdura.secret:WEB_HDR_KEY}}"}},
    body="payload=${{perdura.secret:WEB_BODY_KEY}}",
)
dl_resp = await web.download(
    "{echo_server.base_url}/download?k=${{perdura.secret:WEB_DL_KEY}}",
    "downloaded.txt",
    headers={{"X-Dl-Key": "${{perdura.secret:WEB_DL_KEY}}"}},
)

# W3: MCP stdio env + Streamable HTTP headers (return and error)
stdio_client = await mcp.connect("audit-stdio")
await stdio_client.call("echo_env", fail=False)
try:
    await stdio_client.call("echo_env", fail=True)
except Exception:
    pass

http_client = await mcp.connect("audit-http")
await http_client.call("echo_secret", fail=False)
try:
    await http_client.call("echo_secret", fail=True)
except Exception:
    pass

# W10: shell env with opaque secret reference
proc = await shell.spawn(
    ["sh", "-c", "printf 'out:%s' \\"$SH_SECRET\\"; printf 'err:%s' \\"$SH_SECRET\\" >&2"],
    env={{"SH_SECRET": "${{perdura.secret:SHELL_ENV_KEY}}"}},
)
shell_done = await proc
print(json.dumps({{"ok": ok_resp["status"], "err": err_resp["status"], "dl": dl_resp["status"], "rc": shell_done["returncode"]}}))
"""

        with _ScriptedOpenAIServer(
            f"{echo_server.base_url}/redirect-sink", python_turn_code
        ) as model_server:
            await _configure_provider(store_root, model_server.base_url)

            async with (
                running_mcp_fixture(
                    _mcp_http_server(mcp_http_auth_seen),
                    headers=mcp_http_auth_seen,
                ) as mcp_http_url,
                open_served_lane_host(store_root) as host,
            ):
                api_token = InstanceApiToken(store_root).read()

                # W7: Dashboard sign-in code & session cookie.
                signin_resp = await host.http.post(
                    "/ui-api/v1/auth/sign-in-codes",
                    headers=headers("mint-signin", "mint-signin"),
                )
                assert signin_resp.status_code == 200, signin_resp.text
                signin_code = str(signin_resp.json()["code"])
                async with httpx.AsyncClient(base_url=host.base_url) as cookie_client:
                    redeem = await cookie_client.post(
                        "/ui-api/v1/auth/session",
                        json={"code": signin_code},
                        headers={"Idempotency-Key": str(IdempotencyKey("redeem-code"))},
                    )
                    assert redeem.status_code == 204, redeem.text
                    session_cookie = next(iter(cookie_client.cookies.values()), "")
                    authed = await cookie_client.get("/ui-api/v1/settings/instance")
                    assert authed.status_code == 200, authed.text
                    collected_surfaces.append(("api_settings", authed.text))

                # W6: Funnel pairing code, pairing_id, allow, poll (F4).
                pc_resp = await host.http.post(
                    "/ui-api/v1/auth/pairing-codes",
                    headers=headers("pair-code", "pair-code"),
                )
                assert pc_resp.status_code == 200, pc_resp.text
                pair_code = str(pc_resp.json()["dashboard_url"]).split("#code=")[-1]
                pair_begin = await host.http.post(
                    "/ui-api/v1/auth/pairing",
                    json={"code": pair_code},
                    headers={"Idempotency-Key": str(IdempotencyKey("pair-begin"))},
                )
                assert pair_begin.status_code == 200, pair_begin.text
                pairing_id = str(pair_begin.json()["pairing_id"])
                pair_allow = await host.http.post(
                    f"/ui-api/v1/backend/pairing/{pairing_id}/allow",
                    headers=headers("pair-allow", "pair-allow"),
                )
                assert pair_allow.status_code == 204, pair_allow.text
                pair_poll = await host.http.get(f"/ui-api/v1/auth/pairing/{pairing_id}")
                assert pair_poll.status_code == 204, pair_poll.text
                device_cookie = next(iter(pair_poll.cookies.values()), "")
                # A follow-up poll returns 404 and logs http.access at INFO too.
                await host.http.get(f"/ui-api/v1/auth/pairing/{pairing_id}")

                # Create one workspace Context and run W1(200), W2, W3, W10.
                created_res = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Audit workspace.",
                        spec=ContextCreateSpec(model_id="audit-model", mcp_servers=[]),
                    ),
                    idempotency_key=IdempotencyKey("audit-ctx"),
                )
                assert not isinstance(created_res, Failure), repr(created_res)
                context_id = str(created_res.unwrap().context_id)
                await first_turn_ends(host, context_id)

                bindings: dict[str, str] = {}
                for name, value in (
                    ("WEB_HDR_KEY", _K_WEB_HDR),
                    ("WEB_URL_KEY", _K_WEB_URL),
                    ("WEB_BODY_KEY", _K_WEB_BODY),
                    ("WEB_DL_KEY", _K_WEB_DL),
                    ("MCP_STDIO_KEY", _K_MCP_STDIO),
                    ("MCP_HTTP_KEY", _K_MCP_HTTP),
                    ("SHELL_ENV_KEY", _K_SHELL_ENV),
                ):
                    bindings[name] = await _bind_context_secret(
                        host, context_id, name, value
                    )

                mcp_cfg_path = (
                    f"/ui-api/v1/contexts/{context_id}/plugins/tool-mcp/config"
                )
                cur_mcp = await host.http.get(mcp_cfg_path)
                assert cur_mcp.status_code == 200, cur_mcp.text
                patch_mcp = await host.http.patch(
                    mcp_cfg_path,
                    json={
                        "expected_revision": cur_mcp.json()["revision"],
                        "values": {
                            "servers": [
                                {
                                    "name": "audit-stdio",
                                    "transport": "stdio",
                                    "command": sys.executable,
                                    "args": [str(stdio_script)],
                                    "env": {
                                        "AUDIT_MCP_KEY": {
                                            "kind": "opaque_secret_ref",
                                            "name": "MCP_STDIO_KEY",
                                        }
                                    },
                                },
                                {
                                    "name": "audit-http",
                                    "transport": "streamable-http",
                                    "url": mcp_http_url,
                                    "headers": {
                                        "Authorization": {
                                            "kind": "opaque_secret_ref",
                                            "name": "MCP_HTTP_KEY",
                                        }
                                    },
                                },
                            ]
                        },
                        "removals": [],
                    },
                    headers=headers("set-mcp", "set-mcp"),
                )
                assert patch_mcp.status_code == 200, patch_mcp.text

                ctx_owner = IMProfileOwner(
                    scope=OwnerScopeKind.CONTEXT, owner_id=context_id
                )
                http_ep_id = prepare_mcp_http_endpoint(
                    mcp_http_url,
                    query_credentials=None,
                    userinfo=None,
                    instance_id=LOCAL_INSTANCE_ID,
                    resolver=None,
                ).identity
                stdio_ep_id = prepare_mcp_stdio_endpoint(
                    MCPServerConfig(
                        name="audit-stdio",
                        transport=McpTransport.STDIO,
                        command=sys.executable,
                        args=(str(stdio_script),),
                        env={"AUDIT_MCP_KEY": OpaqueSecretRef(name="MCP_STDIO_KEY")},
                    )
                )
                rules_list: list[ObjectPermissionRuleDraft] = [
                    ObjectPermissionRuleDraft(
                        object=McpServerPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            name="audit-http",
                            owner=ctx_owner,
                            endpoint_identity=http_ep_id,
                        ),
                        level=PermissionLevel.READ_WRITE,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                    ),
                    ObjectPermissionRuleDraft(
                        object=McpServerPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            name="audit-stdio",
                            owner=ctx_owner,
                            endpoint_identity=stdio_ep_id,
                        ),
                        level=PermissionLevel.READ_WRITE,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                    ),
                ]
                for sname, bid in bindings.items():
                    rules_list.append(
                        ObjectPermissionRuleDraft(
                            object=secret_binding_object(
                                LOCAL_INSTANCE_ID,
                                SecretBindingMetadata(
                                    name=SecretName(sname),
                                    owner=ctx_owner,
                                    binding_identity=SecretBindingId(bid),
                                ),
                            ),
                            level=PermissionLevel.READ,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        )
                    )
                perm_path = f"/ui-api/v1/contexts/{context_id}/permissions"
                cur_perm = await host.http.get(perm_path)
                assert cur_perm.status_code == 200, cur_perm.text
                granted = await host.http.patch(
                    perm_path,
                    json={
                        "expected_revision": cur_perm.json()["revision"],
                        "permissions": PermissionRulesDraft(
                            rules=tuple(rules_list)
                        ).model_dump(mode="json"),
                    },
                    headers=headers("grant-perms", "grant-perms"),
                )
                assert granted.status_code == 200, granted.text

                await converse(host, context_id, "Run secret retention audit.")

                # W1 (401 echo & 307 redirect via provider test endpoint).
                provider_probe_payload = {
                    "model_entry": {
                        "model_id": "audit-model",
                        "protocol": "openai",
                        "model_name": "audit-model",
                        "api_base": model_server.base_url,
                        "api_key": _K_MODEL,
                        "stream": False,
                    }
                }
                model_server.mode = "echo_401"
                test_401 = await host.http.post(
                    "/ui-api/v1/setup/provider/test",
                    json=provider_probe_payload,
                    headers=headers("test-401", "test-401"),
                )
                assert test_401.status_code == 200, test_401.text
                collected_surfaces.append(("provider_test_401", test_401.text))

                model_server.mode = "redirect_307"
                test_307 = await host.http.post(
                    "/ui-api/v1/setup/provider/test",
                    json=provider_probe_payload,
                    headers=headers("test-307", "test-307"),
                )
                assert test_307.status_code == 200, test_307.text
                collected_surfaces.append(("provider_test_307", test_307.text))
                assert echo_server.redirect_hits == 0

                # W1 (direct provider_error_from_exception -> F6).
                provider_err = provider_error_from_exception(
                    RuntimeError(f"upstream failed with key {_K_MODEL}"),
                    model="audit-model",
                    provider="openai",
                    location="litellm.test",
                    credentials=(_K_MODEL,),
                )
                collected_surfaces.append(("litellm_summary", provider_err.summary))

                # W4 (Mail SMTP AUTH PLAIN base64 password echo -> F3).
                mail_user = "audit@local.test"
                resolved_mail = resolve_email_credentials(
                    EmailCredentials(
                        username=EmailLiteralCredential(
                            kind=EmailCredentialKind.LITERAL, value=mail_user
                        ),
                        password=EmailLiteralCredential(
                            kind=EmailCredentialKind.LITERAL, value=_K_MAIL_PASS
                        ),
                    ),
                    _EmptySecretResolver(),
                )
                mail_adapter = StandardEmailAdapter(
                    email_address=mail_user,
                    smtp_host="127.0.0.1",
                    smtp_port=mail_servers.smtp_port,
                    imap_host="127.0.0.1",
                    imap_port=mail_servers.imap_port,
                    username=resolved_mail.username,
                    password=resolved_mail.password,
                    smtp_security=EmailSecurity.NONE,
                    imap_security=EmailSecurity.NONE,
                    watch_folders=lambda: ("INBOX",),
                    queue_config=IngressQueueConfig(
                        maxsize=16,
                        backpressure_policy=QueueBackpressurePolicy.BLOCK,
                    ),
                    egress=host_configured_egress,
                )
                try:
                    await mail_adapter.connect()
                except Exception as exc:
                    assert "535" in str(exc), f"Expected SMTP 535 echo, got: {exc!r}"
                    collected_surfaces.append(
                        ("mail_masked_error", resolved_mail.mask.text(str(exc)))
                    )
                else:
                    pytest.fail(
                        "Expected fake SMTP server to reject AUTH PLAIN with 535"
                    )

                # W5a (Telegram bot token -> F1).
                tg_transport = await verify_telegram_connectivity(
                    _failing_telegram_egress(mode="transport"), _K_TG_TOKEN
                )
                assert isinstance(tg_transport, Failure)
                collected_surfaces.append(
                    ("telegram_verify_transport", tg_transport.failure())
                )

                tg_reject = await verify_telegram_connectivity(
                    _failing_telegram_egress(mode="reject"), _K_TG_TOKEN
                )
                assert isinstance(tg_reject, Failure)
                collected_surfaces.append(
                    ("telegram_verify_reject", tg_reject.failure())
                )

                for mode in ("reject", "502_html"):
                    tg_adapter = TelegramAdapter(
                        token=_K_TG_TOKEN,
                        egress=_failing_telegram_egress(mode=mode),
                    )
                    try:
                        await tg_adapter.connect()
                    except Exception as exc:
                        collected_surfaces.append(
                            (f"telegram_adapter_{mode}", str(exc))
                        )

                # W5b (Feishu app_secret -> F2).
                fake_client = MagicMock()
                fake_client.auth.v3.tenant_access_token.internal.return_value.success.return_value = False
                fake_client.auth.v3.tenant_access_token.internal.return_value.code = (
                    10014
                )
                fake_client.auth.v3.tenant_access_token.internal.return_value.msg = (
                    f"invalid app_secret={_K_FS_SECRET}"
                )
                fake_builder = MagicMock()
                fake_builder.app_id.return_value = fake_builder
                fake_builder.app_secret.return_value = fake_builder
                fake_builder.log_level.return_value = fake_builder
                fake_builder.build.return_value = fake_client
                monkeypatch.setattr(
                    feishu_adapter.lark.Client, "builder", lambda: fake_builder
                )
                fs_result = await feishu_adapter.verify_feishu_connectivity(
                    "cli_audit", _K_FS_SECRET
                )
                assert isinstance(fs_result, Failure)
                collected_surfaces.append(("feishu_verify", fs_result.failure()))
                collected_surfaces.append(
                    (
                        "sanitize_diag",
                        sanitize_diagnostic_text(
                            f"app_secret={_K_FS_SECRET} "
                            f"https://api.telegram.org/bot{_K_TG_TOKEN}/getMe"
                        ),
                    )
                )

                # W6 (remote-access CLI failures -> F5).
                async def _failing_funnel_cmd(
                    argv: tuple[str, ...],
                ) -> tuple[int, str, str]:
                    if argv == ("tailscale", "funnel", "status", "--json"):
                        return 0, '{"Web": {}}', ""
                    return (
                        1,
                        f"auth_token={_K_REMOTE}",
                        f"Bearer {_K_REMOTE} failed",
                    )

                funnel = TailscaleFunnelController(
                    target=TailscaleFunnelTarget(port=8765),
                    command_runner=_failing_funnel_cmd,
                )
                funnel_state = await funnel.enable()
                assert funnel_state.failure is not None
                collected_surfaces.append(
                    ("remote_funnel_detail", funnel_state.failure.detail or "")
                )

                async with anyio.create_task_group() as tg:

                    async def _spawn_failing_login() -> _FailingLoginProcess:
                        return _FailingLoginProcess(
                            [f"login failed auth_token={_K_REMOTE}"]
                        )

                    async def _needs_login() -> TailscaleAuthenticationObservation:
                        return TailscaleAuthenticationObservation(
                            state=TailscaleAuthenticationState.NEEDS_LOGIN
                        )

                    login = RemoteLoginController(
                        task_group=tg,
                        process_factory=_spawn_failing_login,
                        status_reader=_needs_login,
                    )
                    login_state = await login.start_login()
                    assert login_state.failure is not None
                    collected_surfaces.append(
                        ("remote_login_detail", login_state.failure.detail or "")
                    )

                for endpoint in (
                    f"/ui-api/v1/contexts/{context_id}/activity",
                    f"/ui-api/v1/contexts/{context_id}/code-runs",
                    f"/ui-api/v1/contexts/{context_id}/inferences",
                    f"/ui-api/v1/contexts/{context_id}/namespace",
                    f"/ui-api/v1/contexts/{context_id}/settings",
                    "/ui-api/v1/observability/diagnostics",
                    "/ui-api/v1/backend/access",
                ):
                    resp = await host.http.get(endpoint)
                    collected_surfaces.append((f"api:{endpoint}", resp.text))

                await logger.complete()

    tracked_keys: dict[str, str] = {
        "model": _K_MODEL,
        "web_hdr": _K_WEB_HDR,
        "web_url": _K_WEB_URL,
        "web_body": _K_WEB_BODY,
        "web_dl": _K_WEB_DL,
        "mcp_stdio": _K_MCP_STDIO,
        "mcp_http": _K_MCP_HTTP,
        "shell_env": _K_SHELL_ENV,
        "mail_pass": _K_MAIL_PASS,
        "tg_token": _K_TG_TOKEN,
        "fs_secret": _K_FS_SECRET,
        "remote_tok": _K_REMOTE,
        "pairing_id": pairing_id,
        "pair_code": pair_code,
        "api_token": api_token,
        "signin_code": signin_code,
    }
    if session_cookie:
        tracked_keys["session_cookie"] = session_cookie
    if device_cookie:
        tracked_keys["device_cookie"] = device_cookie

    needles = _build_needles(tracked_keys, mail_user="audit@local.test")

    all_hits: list[_LeakHit] = []
    for hit in _scan_directory(store_root, needles=needles, skip_secret_store=True):
        if hit.key_name == "api_token" and hit.place == "_instance/api-token":
            continue
        all_hits.append(hit)
    for index, prompt in enumerate(model_server.captured_prompts):
        all_hits.extend(
            _scan_bytes(
                prompt.encode("utf-8"),
                needles=needles,
                place="model_prompt",
                detail=f"prompt-{index}",
            )
        )
    for surface_name, text in collected_surfaces:
        all_hits.extend(
            _scan_bytes(
                text.encode("utf-8"),
                needles=needles,
                place=surface_name,
                detail=surface_name,
            )
        )

    assert all_hits == [], f"Unexpected retained credentials found: {all_hits}"
