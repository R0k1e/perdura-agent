"""What ``web.request`` sends, returns, masks and refuses.

Each call crosses the Tool as the sandbox makes it, is encoded as the syscall
bus encodes it, and is carried out by the kernel-level request against an
origin double, so a form the Agent can write is the form that is tested.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import traceback
import urllib.parse
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import requests
from helpers.json_narrowing import as_dict, as_list
from helpers.result_gist import result_gist
from helpers.streaming_origin import StreamingOrigin
from helpers.web_request_execution import web_request_execution
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.execution.syscall import (
    OperationFailed,
    OperationTimedOut,
    SyscallErrorCategory,
)
from perdura.abi.plugin.host_egress import NetworkEgressDenied, http_destination
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PendingObjectApproval,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.permission_refusal import (
    PendingPermissionRefusal,
)
from perdura.abi.plugin.security import (
    CREDENTIAL_MASK,
    OpaqueSecretRef,
    SecretInjectionError,
    SecretNotBoundError,
    secret_mask,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.gist import HEAD_CHARS, PREVIEW_KEYS
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.execution.public_value_projection import project_runtime_leaf
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.web.driver import WebRequestHandle, WebRequestTool
from perdura.plugins.builtin.web.http_request import (
    INLINE_BODY_BYTES,
    MARKDOWN_INPUT_BYTES,
    MaskedFileWriter,
    admit_web_timeout,
)
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
)
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT, clip_cell

# The stored value of the one secret these tests bind. The Host sends it; no
# snapshot, row, file or failure text handed back to a Step may contain it.
STORED_TOKEN = "t0ken/with space&more"  # pragma: allowlist secret
TOKEN_NAME = "api_token"
REFERENCE = OpaqueSecretRef(name=TOKEN_NAME)
_NETWORK_CONTEXT = ContextId("web-network-context")


def _network_off(boundary) -> None:
    run = boundary.state.runs[-1]
    configuration = run.configuration.model_copy(
        update={
            "settings": run.configuration.settings.model_copy(
                update={"network": False, "approval": ApprovalPolicy.NEVER}
            )
        }
    )
    boundary.state = boundary.state.with_execution(
        run.model_copy(update={"configuration": configuration})
    )


class _NetworkLineage:
    def __init__(self, *, network: bool, approval: ApprovalPolicy, always_allow=()):
        self.current = ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=_NETWORK_CONTEXT,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Web network",
                    instructions="",
                ),
            ),
            network=network,
            approval=approval,
            always_allow=always_allow,
        )

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert context_id == _NETWORK_CONTEXT
        return self.current


class _NetworkAdmission:
    def __init__(self, lineage: _NetworkLineage):
        self.live = ContextLivePermissions(_NETWORK_CONTEXT, lineage)

    async def require_permissions(self, requirements, *, reason: str, ownership=()):
        decision = await self.live.resolve(requirements, ownership=ownership)
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionError("network switch left a request unanswered")


Handler = Callable[[httpx.Request], httpx.Response]

_SNAPSHOT_KEYS = {
    "status_code",
    "reason",
    "ok",
    "url",
    "headers",
    "cookies",
    "history",
    "encoding",
    "elapsed",
    "content_type",
    "kind",
    "size_bytes",
    "body",
    "json",
    "text",
    "content_path",
    "markdown",
    "title",
}


def _resolver() -> SecretResolver:
    return SecretResolver(resolve_instance_secret={TOKEN_NAME: STORED_TOKEN}.get)


class _Origin:
    """An origin double that records every request it was sent."""

    def __init__(self, handler: Handler | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler or _echo

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    @property
    def last(self) -> httpx.Request:
        return self.requests[-1]


def _echo(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        request=request,
        json={
            "url": str(request.url),
            "authorization": request.headers.get("authorization"),
            "cookie": request.headers.get("cookie"),
            "body": request.content.decode("latin-1"),
        },
    )


class _BusCtx:
    """A sandbox context that encodes syscall arguments as the bus does."""

    def __init__(self) -> None:
        self.arguments: dict[str, object] = {}

    async def sys_call(self, name: str, arguments: dict[str, object]) -> object:
        del name
        self.arguments = json.loads(json.dumps(arguments, default=project_runtime_leaf))
        return {"operation_id": "handle:web-request:job:1", "request_id": "1"}


async def _call(
    origin: _Origin,
    tmp_path: Path,
    method: str,
    url: str,
    *,
    resolver: SecretResolver | None = None,
    requirements: tuple[PermissionRequirement, ...] = (),
    **arguments: object,
) -> dict[str, object]:
    bus = _BusCtx()
    tool = WebRequestTool()
    tool.setup(bus)
    await tool(method, url, **arguments)
    async with web_request_execution(
        tmp_path,
        bus.arguments,
        transport=httpx.MockTransport(origin),
        secrets=None
        if resolver is None
        else {TOKEN_NAME: resolver.resolve(TOKEN_NAME)},
        requirements=requirements,
    ) as peer:
        snapshot = await peer.result()
    return as_dict(snapshot, description="web.request snapshot")


def _prepared(method: str, url: str, **arguments: object) -> requests.PreparedRequest:
    return requests.Request(method, url, **arguments).prepare()


def _query(url: str) -> list[tuple[str, str]]:
    return urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"q": "lane", "tag": ["a", "b"], "skip": None, "n": 3},
        [("q", "lane"), ("q", "again")],
        "q=lane&raw=1",
    ],
)
async def test_params_are_sent_as_requests_sends_them(
    tmp_path: Path, params: object
) -> None:
    origin = _Origin()
    url = "https://example.com/api"

    await _call(origin, tmp_path, "GET", url, params=params)

    assert _query(str(origin.last.url)) == _query(
        str(_prepared("GET", url, params=params).url)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {"a": "1", "b": ["x", "y"]},
        [("a", "1"), ("a", "2")],
        "raw text body",
        b"\x00\x01\xfe bytes",
    ],
)
async def test_data_is_sent_as_requests_sends_it(tmp_path: Path, data: object) -> None:
    origin = _Origin()
    url = "https://example.com/api"

    await _call(origin, tmp_path, "POST", url, data=data)

    expected = _prepared("POST", url, data=data)
    expected_body = expected.body
    if isinstance(expected_body, str):
        expected_body = expected_body.encode()
    assert origin.last.content == expected_body
    assert origin.last.headers.get("content-type") == expected.headers.get(
        "Content-Type"
    )


@pytest.mark.asyncio
async def test_data_wins_when_json_is_also_passed(tmp_path: Path) -> None:
    origin = _Origin()
    url = "https://example.com/api"

    await _call(origin, tmp_path, "POST", url, data={"a": "1"}, json={"b": 2})

    expected = _prepared("POST", url, data={"a": "1"}, json={"b": 2})
    assert origin.last.content.decode() == expected.body
    assert origin.last.headers["content-type"] == expected.headers["Content-Type"]


@pytest.mark.asyncio
async def test_json_alone_is_the_body(tmp_path: Path) -> None:
    origin = _Origin()

    await _call(origin, tmp_path, "POST", "https://example.com/api", json={"b": [1]})

    assert json.loads(origin.last.content) == {"b": [1]}
    assert origin.last.headers["content-type"] == "application/json"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("files", "filename", "content_type", "extra_header"),
    [
        ({"doc": b"file-bytes"}, "doc", None, None),
        ({"doc": ("a.bin", b"file-bytes")}, "a.bin", None, None),
        (
            {"doc": ("a.txt", b"file-bytes", "text/x-custom")},
            "a.txt",
            "text/x-custom",
            None,
        ),
        (
            {"doc": ("a.txt", b"file-bytes", "text/x-custom", {"X-Part": "p1"})},
            "a.txt",
            "text/x-custom",
            "X-Part: p1",
        ),
        ([("doc", ("a.txt", b"file-bytes"))], "a.txt", None, None),
    ],
)
async def test_each_files_form_is_one_multipart_part(
    tmp_path: Path,
    files: object,
    filename: str,
    content_type: str | None,
    extra_header: str | None,
) -> None:
    origin = _Origin()

    await _call(origin, tmp_path, "POST", "https://example.com/upload", files=files)

    body = origin.last.content
    assert origin.last.headers["content-type"].startswith("multipart/form-data")
    assert f'name="doc"; filename="{filename}"'.encode() in body
    assert b"\r\n\r\nfile-bytes\r\n" in body
    if content_type is not None:
        assert f"Content-Type: {content_type}".encode() in body
    if extra_header is not None:
        assert extra_header.encode() in body


@pytest.mark.asyncio
async def test_a_file_object_is_read_in_the_step_and_named_by_its_file(
    tmp_path: Path,
) -> None:
    origin = _Origin()
    upload = tmp_path / "report.csv"
    upload.write_bytes(b"a,b\n1,2\n")

    with upload.open("rb") as stream:
        await _call(
            origin, tmp_path, "POST", "https://example.com/upload", files={"f": stream}
        )
    await _call(
        origin,
        tmp_path,
        "POST",
        "https://example.com/upload",
        files={"g": io.BytesIO(b"in-memory")},
    )

    first, second = origin.requests
    assert b'name="f"; filename="report.csv"' in first.content
    assert b"a,b\n1,2\n" in first.content
    assert b"in-memory" in second.content


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"json": {"blob": b"\x00"}},
        {"params": {"blob": b"\x00"}},
        {"headers": {"X-Blob": b"\x00"}},
        {"cookies": {"blob": b"\x00"}},
        {"data": {"blob": b"\x00"}},
    ],
)
async def test_bytes_outside_data_and_file_content_are_refused_in_the_step(
    tmp_path: Path, arguments: dict[str, object]
) -> None:
    origin = _Origin()

    with pytest.raises(TypeError):
        await _call(origin, tmp_path, "POST", "https://example.com/api", **arguments)


@pytest.mark.asyncio
async def test_cookies_and_headers_reach_the_origin(tmp_path: Path) -> None:
    origin = _Origin()

    await _call(
        origin,
        tmp_path,
        "GET",
        "https://example.com/api",
        cookies={"session": "abc"},
        headers={"X-Trace": "t1"},
    )

    assert origin.last.headers["cookie"] == "session=abc"
    assert origin.last.headers["x-trace"] == "t1"


def test_a_timeout_is_a_whole_deadline_or_a_connect_and_read_pair() -> None:
    whole = admit_web_timeout(7)
    pair = admit_web_timeout([3, 20])

    assert (whole.total_seconds, whole.connect_seconds, whole.read_seconds) == (7, 7, 7)
    assert (pair.total_seconds, pair.connect_seconds, pair.read_seconds) == (23, 3, 20)


@pytest.mark.parametrize("timeout", [None, 0, -1, True, [1], [1, 2, 3], [1, 0], "5"])
def test_an_unbounded_or_malformed_timeout_is_refused(timeout: object) -> None:
    with pytest.raises(ValueError):
        admit_web_timeout(timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [0.02, (5, 0.02)])
async def test_an_origin_slower_than_the_bound_times_out(
    tmp_path: Path, timeout: object
) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.5)
        return httpx.Response(200, request=request, content=b"late")

    with pytest.raises(OperationTimedOut) as timed_out:
        await _call(
            _Origin(slow), tmp_path, "GET", "https://example.com/slow", timeout=timeout
        )
    error = timed_out.value.error
    assert error.category is SyscallErrorCategory.TIMEOUT
    assert error.code == "web_request_timed_out"
    assert "0.02 to wait for data" in error.agent_sentence


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", [("ada", "pw"), ["ada", "pw"]])
async def test_a_user_and_password_are_sent_as_basic(
    tmp_path: Path, auth: object
) -> None:
    origin = _Origin()

    await _call(origin, tmp_path, "GET", "https://example.com/api", auth=auth)

    assert origin.last.headers["authorization"] == (
        "Basic " + base64.b64encode(b"ada:pw").decode()
    )


def _md5(text: str) -> str:
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


def _digest_origin(user: str, password: str) -> Handler:
    realm, nonce = "vault", "server-nonce-1"

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("authorization", "")
        if not header.startswith("Digest "):
            return httpx.Response(
                401,
                request=request,
                headers={
                    "www-authenticate": (
                        f'Digest realm="{realm}", nonce="{nonce}", qop="auth", '
                        "algorithm=MD5"
                    )
                },
            )
        fields = dict(
            (key.strip(), value.strip().strip('"'))
            for key, _, value in (
                part.partition("=") for part in header[len("Digest ") :].split(",")
            )
        )
        expected = _md5(
            ":".join(
                (
                    _md5(f"{user}:{realm}:{password}"),
                    nonce,
                    fields["nc"],
                    fields["cnonce"],
                    "auth",
                    _md5(f"{request.method}:{fields['uri']}"),
                )
            )
        )
        accepted = fields["response"] == expected and fields["username"] == user
        return httpx.Response(200 if accepted else 403, request=request, json={})

    return handler


@pytest.mark.asyncio
async def test_a_digest_challenge_is_answered_by_the_host_with_a_stored_password(
    tmp_path: Path,
) -> None:
    origin = _Origin(_digest_origin("ada", STORED_TOKEN))

    snapshot = await _call(
        origin,
        tmp_path,
        "GET",
        "https://example.com/vault",
        resolver=_resolver(),
        auth=("digest", "ada", REFERENCE),
    )

    assert snapshot["status_code"] == 200
    assert len(origin.requests) == 2


@pytest.mark.asyncio
async def test_a_three_part_auth_that_is_not_digest_is_refused(tmp_path: Path) -> None:
    origin = _Origin()

    with pytest.raises(ValueError):
        await _call(
            origin, tmp_path, "GET", "https://example.com/api", auth=("ntlm", "a", "b")
        )


def _redirecting(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/start":
        return httpx.Response(
            301, request=request, headers={"location": "/middle", "set-cookie": "a=1"}
        )
    if request.url.path == "/middle":
        return httpx.Response(
            302, request=request, headers={"location": "/end", "set-cookie": "b=2"}
        )
    return httpx.Response(
        200,
        request=request,
        headers={"content-type": "application/json; charset=utf-8"},
        json={"value": "done"},
    )


@pytest.mark.asyncio
async def test_a_snapshot_is_the_response_as_data(tmp_path: Path) -> None:
    origin = _Origin(_redirecting)

    snapshot = await _call(origin, tmp_path, "GET", "https://example.com/start")

    assert set(snapshot) == _SNAPSHOT_KEYS
    assert snapshot["status_code"] == 200
    assert snapshot["reason"] == "OK"
    assert snapshot["ok"] is True
    assert snapshot["url"] == "https://example.com/end"
    assert snapshot["cookies"] == {"a": "1", "b": "2"}
    assert [
        (
            hop["status_code"],
            hop["reason"],
            hop["url"],
            as_dict(hop["headers"], description="hop headers")["location"],
        )
        for hop in (
            as_dict(item, description="redirect hop")
            for item in as_list(snapshot["history"], description="redirect history")
        )
    ] == [
        (301, "Moved Permanently", "https://example.com/start", "/middle"),
        (302, "Found", "https://example.com/middle", "/end"),
    ]
    assert snapshot["encoding"] == "utf-8"
    assert isinstance(snapshot["elapsed"], float)
    assert snapshot["content_type"] == "application/json"
    assert (snapshot["kind"], snapshot["body"]) == ("json", "inline")
    assert snapshot["json"] == {"value": "done"}
    assert snapshot["headers"]["content-type"] == "application/json; charset=utf-8"


@pytest.mark.asyncio
async def test_a_redirect_is_the_response_when_redirects_are_not_followed(
    tmp_path: Path,
) -> None:
    origin = _Origin(_redirecting)

    snapshot = await _call(
        origin, tmp_path, "GET", "https://example.com/start", allow_redirects=False
    )

    assert snapshot["status_code"] == 301
    assert snapshot["history"] == []
    assert len(origin.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [404, 429, 503])
async def test_an_error_status_is_a_response_and_is_not_retried(
    tmp_path: Path, status_code: int
) -> None:
    origin = _Origin(
        lambda request: httpx.Response(
            status_code,
            request=request,
            headers={"content-type": "text/plain"},
            content=b"no",
        )
    )

    snapshot = await _call(origin, tmp_path, "GET", "https://example.com/missing")

    assert (snapshot["status_code"], snapshot["ok"]) == (status_code, False)
    assert snapshot["text"] == "no"
    assert len(origin.requests) == 1


@pytest.mark.asyncio
async def test_a_request_sends_the_user_agent_of_the_http_library(
    tmp_path: Path,
) -> None:
    origin = _Origin()

    await _call(origin, tmp_path, "GET", "https://example.com/api")

    async with httpx.AsyncClient() as library_default:
        assert (
            origin.last.headers["user-agent"] == library_default.headers["user-agent"]
        )


@pytest.mark.asyncio
async def test_an_exchange_with_no_response_fails_instead_of_returning(
    tmp_path: Path,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(OperationFailed) as failure:
        await _call(_Origin(refuse), tmp_path, "GET", "https://example.com/down")
    assert failure.value.error.category is SyscallErrorCategory.EXTERNAL
    assert failure.value.error.code == "web_request_failed"


def _answering(content_type: str, body: bytes, status_code: int = 200) -> _Origin:
    return _Origin(
        lambda request: httpx.Response(
            status_code,
            request=request,
            headers={"content-type": content_type},
            content=body,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "body", "kind", "field", "value"),
    [
        ("application/json", b'{"a": 1}', "json", "json", {"a": 1}),
        ("application/ld+json", b'{"a": 1}', "json", "json", {"a": 1}),
        ("text/plain", b"hello", "text", "text", "hello"),
        ("application/atom+xml", b"<feed/>", "text", "text", "<feed/>"),
        ("text/plain", b"", "text", "text", ""),
    ],
)
async def test_a_small_text_or_json_body_is_in_the_value(
    tmp_path: Path,
    content_type: str,
    body: bytes,
    kind: str,
    field: str,
    value: object,
) -> None:
    snapshot = await _call(
        _answering(content_type, body), tmp_path, "GET", "https://example.com/x"
    )

    assert (snapshot["kind"], snapshot["body"]) == (kind, "inline")
    assert snapshot[field] == value
    assert snapshot["content_path"] is None
    assert snapshot["size_bytes"] == len(body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content_type", "body", "kind"),
    [
        ("text/html", b"<p>" + b"x" * (INLINE_BODY_BYTES + 1), "text"),
        ("application/json", b"[" + b"1," * INLINE_BODY_BYTES + b"1]", "json"),
        ("application/pdf", b"%PDF-1.7 small", "binary"),
        ("application/json", b"%PDF-1.7 mislabelled", "binary"),
        ("application/atom+xml", b"%PDF-1.7 mislabelled", "binary"),
        ("image/png", b"\x89PNG\r\n\x1a\n pixels", "binary"),
    ],
    ids=[
        "large-html",
        "large-json",
        "pdf",
        "json-labelled-pdf",
        "atom-labelled-pdf",
        "png",
    ],
)
async def test_a_binary_or_larger_body_is_a_file_the_value_names(
    tmp_path: Path, content_type: str, body: bytes, kind: str
) -> None:
    origin = _answering(content_type, body)

    snapshot = await _call(origin, tmp_path, "GET", "https://example.com/files/report")

    assert (snapshot["kind"], snapshot["body"]) == (kind, "file")
    assert (snapshot["json"], snapshot["text"]) == (None, None)
    path = Path(str(snapshot["content_path"]))
    assert path.is_absolute()
    assert path.parent == (tmp_path / ".perdura" / "downloads").resolve()
    assert path.read_bytes() == body
    assert snapshot["size_bytes"] == len(body)
    assert len(origin.requests) == 1
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]


@pytest.mark.asyncio
async def test_a_body_at_the_inline_limit_stays_in_the_value(tmp_path: Path) -> None:
    body = b"x" * INLINE_BODY_BYTES

    snapshot = await _call(
        _answering("text/plain", body), tmp_path, "GET", "https://example.com/x"
    )

    assert snapshot["body"] == "inline"
    assert snapshot["text"] == body.decode()


def _row(snapshot: dict[str, object]) -> dict[str, object]:
    return as_dict(
        result_gist(WebRequestHandle, WebRequestHandle.result_value(snapshot)),
        description="web.request row",
    )


@pytest.mark.asyncio
async def test_a_row_states_the_response_and_never_its_body(tmp_path: Path) -> None:
    long_text = "line\n" * 20_000
    snapshot = await _call(
        _Origin(
            lambda request: httpx.Response(
                200,
                request=request,
                headers={
                    "content-type": "text/plain",
                    "set-cookie": "session=cookie-value-not-for-a-row",
                    "x-long": "header-value-not-for-a-row",
                },
                content=long_text.encode(),
            )
        ),
        tmp_path,
        "GET",
        "https://example.com/log",
    )

    row = _row(snapshot)

    for whole in (
        "status_code",
        "reason",
        "ok",
        "url",
        "content_type",
        "elapsed",
        "kind",
        "size_bytes",
    ):
        assert row[whole] == snapshot[whole]
    assert row["headers"] == {
        "items": len(snapshot["headers"]),
        "keys": list(snapshot["headers"])[:PREVIEW_KEYS],
    }
    assert row["cookies"] == {"items": 1, "keys": ["session"]}
    assert row["text"] == {
        "chars": len(long_text),
        "lines": 20_000,
        "head": clip_cell(long_text, HEAD_CHARS),
    }
    assert len(repr(row)) < MAILBOX_ITEM_TEXT_CHAR_LIMIT


@pytest.mark.asyncio
async def test_a_json_row_is_its_shape_and_a_file_row_is_its_path(
    tmp_path: Path,
) -> None:
    json_snapshot = await _call(
        _answering(
            "application/json", json.dumps({"items": list(range(500))}).encode()
        ),
        tmp_path,
        "GET",
        "https://example.com/api",
    )
    file_snapshot = await _call(
        _answering("application/pdf", b"%PDF-1.7 body"),
        tmp_path,
        "GET",
        "https://example.com/paper.pdf",
    )
    redirected = await _call(
        _Origin(_redirecting), tmp_path, "GET", "https://example.com/start"
    )

    json_row = _row(json_snapshot)
    file_row = _row(file_snapshot)

    assert json_row["json"]["type"] == "dict"
    assert json_row["json"]["keys"] == ["items"]
    assert file_row["content_path"] == file_snapshot["content_path"]
    assert "text" not in file_row and "json" not in file_row
    assert _row(redirected)["history"] == {"items": 2, "status_codes": [301, 302]}


@pytest.mark.parametrize(
    ("kind", "body"),
    [("json", "inline"), ("text", "inline"), ("binary", "not_kept")],
)
def test_a_snapshot_committed_before_bodies_were_kept_still_reads(
    kind: str, body: str
) -> None:
    earlier = {
        "kind": kind,
        "status_code": 404,
        "content_type": "application/json",
        "download_required": kind == "binary",
        "json": {"a": 1} if kind == "json" else None,
        "text": "hello" if kind == "text" else None,
        "headers": {"content-type": "application/json"},
        "url": "https://example.com/old",
        "ok": False,
    }

    value = WebRequestHandle.result_value(earlier)
    row = WebRequestHandle.result_digest(earlier)

    assert set(value) == _SNAPSHOT_KEYS
    for key in (
        "kind",
        "status_code",
        "content_type",
        "json",
        "text",
        "headers",
        "url",
        "ok",
    ):
        assert value[key] == earlier[key]
    assert value["reason"] == "Not Found"
    assert (value["encoding"], value["elapsed"], value["size_bytes"]) == (
        None,
        None,
        None,
    )
    assert (value["cookies"], value["history"]) == ({}, [])
    assert value["body"] == body
    assert isinstance(row, dict) and row["status_code"] == 404


@pytest.mark.asyncio
async def test_a_reference_in_every_value_position_reaches_the_origin_as_its_value(
    tmp_path: Path,
) -> None:
    origin = _Origin()
    encoded = urllib.parse.quote(STORED_TOKEN, safe="")

    await _call(
        origin,
        tmp_path,
        "POST",
        f"https://example.com/bot{REFERENCE}/send?sig={REFERENCE}#{REFERENCE}",
        resolver=_resolver(),
        params={"key": REFERENCE},
        headers={"Authorization": f"Bearer {REFERENCE}", "X-Whole": REFERENCE},
        cookies={"session": REFERENCE},
        json={"outer": [{"inner": {"token": REFERENCE}}]},
    )
    json_request = origin.last
    await _call(
        origin,
        tmp_path,
        "POST",
        f"https://ada:{REFERENCE}@example.com/form",
        resolver=_resolver(),
        data={"field": REFERENCE, "note": f"t={REFERENCE}"},
        files={"doc": ("a.txt", REFERENCE)},
    )
    form_request = origin.last
    await _call(
        origin,
        tmp_path,
        "POST",
        "https://example.com/raw",
        resolver=_resolver(),
        data=f"raw {REFERENCE}",
        auth=("ada", REFERENCE),
    )
    raw_request = origin.last

    assert json_request.url.raw_path.decode().startswith(f"/bot{encoded}/send?")
    assert dict(_query(str(json_request.url))) == {
        "sig": STORED_TOKEN,
        "key": STORED_TOKEN,
    }
    assert json_request.headers["authorization"] == f"Bearer {STORED_TOKEN}"
    assert json_request.headers["x-whole"] == STORED_TOKEN
    assert json_request.headers["cookie"] == f"session={STORED_TOKEN}"
    assert json.loads(json_request.content) == {
        "outer": [{"inner": {"token": STORED_TOKEN}}]
    }
    basic = "Basic " + base64.b64encode(f"ada:{STORED_TOKEN}".encode()).decode()
    assert form_request.headers["authorization"] == basic
    assert f'name="field"\r\n\r\n{STORED_TOKEN}\r\n'.encode() in form_request.content
    assert f"t={STORED_TOKEN}".encode() in form_request.content
    assert b'filename="a.txt"\r\n' in form_request.content
    assert f"\r\n\r\n{STORED_TOKEN}\r\n".encode() in form_request.content
    assert raw_request.content == f"raw {STORED_TOKEN}".encode()
    assert raw_request.headers["authorization"] == basic


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "url", "arguments"),
    [
        (f"{REFERENCE}", "https://example.com/x", {}),
        ("GET", f"https://{REFERENCE}/x", {}),
        ("GET", f"https://example.com:{REFERENCE}/x", {}),
        ("GET", "https://example.com/x", {"headers": {f"{REFERENCE}": "v"}}),
        ("GET", "https://example.com/x", {"params": {f"{REFERENCE}": "v"}}),
        ("POST", "https://example.com/x", {"json": {"a": {f"{REFERENCE}": 1}}}),
        ("POST", "https://example.com/x", {"cookies": {f"{REFERENCE}": "v"}}),
    ],
)
async def test_a_reference_is_refused_where_the_host_sends_no_value(
    tmp_path: Path, method: str, url: str, arguments: dict[str, object]
) -> None:
    origin = _Origin()

    with pytest.raises(SecretInjectionError):
        await _call(origin, tmp_path, method, url, resolver=_resolver(), **arguments)


@pytest.mark.asyncio
async def test_an_unbound_name_and_a_missing_resolver_send_nothing(
    tmp_path: Path,
) -> None:
    origin = _Origin()
    unbound = OpaqueSecretRef(name="never_bound")

    with pytest.raises(ValueError):
        await _call(
            origin,
            tmp_path,
            "GET",
            "https://example.com/x",
            resolver=_resolver(),
            headers={"Authorization": unbound},
        )
    with pytest.raises(SecretNotBoundError):
        await _call(
            origin,
            tmp_path,
            "GET",
            "https://example.com/x",
            headers={"Authorization": REFERENCE},
        )
    without_reference = await _call(origin, tmp_path, "GET", "https://example.com/x")

    assert len(origin.requests) == 1
    assert without_reference["status_code"] == 200


def _echoing_everywhere(request: httpx.Request) -> httpx.Response:
    token = request.headers["x-token"]
    if request.url.path == "/hop":
        return httpx.Response(
            302,
            request=request,
            headers={
                "location": "/final?" + request.url.query.decode(),
                "set-cookie": f"hop={urllib.parse.quote(token, safe='')}",
            },
        )
    if request.url.path == "/file":
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "application/octet-stream"},
            content=b"\x00" + token.encode() + b"\x01",
        )
    if request.url.path == "/text":
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/plain"},
            content=f"saw {token} and {request.headers['authorization']}".encode(),
        )
    return httpx.Response(
        200,
        request=request,
        headers={"x-echo": token, token.replace(" ", "-").replace("/", "-"): "k"},
        json={"token": token, token: "as a key", "url": str(request.url)},
    )


def _everything_a_step_can_read(snapshot: dict[str, object]) -> str:
    row = _row(snapshot)
    files = ""
    if snapshot["content_path"] is not None:
        files = Path(str(snapshot["content_path"])).read_bytes().decode("latin-1")
    return json.dumps([snapshot, row], ensure_ascii=False) + files


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/hop", "/file", "/text", "/final"])
async def test_what_the_origin_echoes_back_is_masked_everywhere(
    tmp_path: Path, path: str
) -> None:
    origin = _Origin(_echoing_everywhere)

    snapshot = await _call(
        origin,
        tmp_path,
        "GET",
        f"https://example.com{path}",
        resolver=_resolver(),
        params={"key": REFERENCE},
        headers={"X-Token": REFERENCE},
        auth=("ada", REFERENCE),
    )

    readable = _everything_a_step_can_read(snapshot)
    basic_credential = base64.b64encode(f"ada:{STORED_TOKEN}".encode()).decode()
    assert origin.last.headers["x-token"] == STORED_TOKEN
    assert CREDENTIAL_MASK in readable
    for sent_form in (
        STORED_TOKEN,
        urllib.parse.quote(STORED_TOKEN, safe=""),
        urllib.parse.quote_plus(STORED_TOKEN),
        basic_credential,
    ):
        assert sent_form not in readable


@pytest.mark.asyncio
async def test_a_response_that_echoes_nothing_is_returned_unchanged(
    tmp_path: Path,
) -> None:
    def plain(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, json={"stars": "***", "n": 1})

    snapshot = await _call(
        _Origin(plain),
        tmp_path,
        "GET",
        "https://example.com/api",
        resolver=_resolver(),
        headers={"X-Token": REFERENCE},
    )

    assert snapshot["json"] == {"stars": "***", "n": 1}
    assert snapshot["url"] == "https://example.com/api"


@pytest.mark.asyncio
async def test_a_failure_states_no_value_the_host_sent(tmp_path: Path) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    with pytest.raises(OperationFailed) as failure:
        await _call(
            _Origin(refuse),
            tmp_path,
            "GET",
            f"https://example.com/bot{REFERENCE}/x",
            resolver=_resolver(),
        )

    stated = str(failure.value)
    assert CREDENTIAL_MASK in stated
    assert urllib.parse.quote(STORED_TOKEN, safe="") not in stated
    assert STORED_TOKEN not in stated


@pytest.mark.parametrize("block_size", [1, 2, 3, 7, 64])
def test_a_value_split_across_two_blocks_of_a_file_body_is_still_masked(
    block_size: int,
) -> None:
    body = b"head " + STORED_TOKEN.encode() + b" middle " + STORED_TOKEN.encode()
    written = io.BytesIO()
    writer = MaskedFileWriter(written, secret_mask((STORED_TOKEN,)))

    for start in range(0, len(body), block_size):
        writer.write(body[start : start + block_size])
    writer.finish()

    mask = CREDENTIAL_MASK.encode()
    assert written.getvalue() == b"head " + mask + b" middle " + mask


@pytest.mark.asyncio
async def test_every_redirect_hop_is_authorised_again(tmp_path: Path) -> None:
    """A redirected hop is a new endpoint, so it needs its own permission."""

    async def get(
        url: str, *ports: int, denied_port: int | None = None
    ) -> dict[str, object]:
        async with web_request_execution(
            tmp_path, {"method": "GET", "url": url}
        ) as peer:
            requirements = tuple(
                network_endpoint_requirement(
                    NetworkDestinationRequirement(host="0.0.0.0", port=port),
                    instance_id=LOCAL_INSTANCE_ID,
                    namespace=NetworkNamespace.TASK,
                    level=PermissionLevel.READ_WRITE,
                )
                for port in ports
            )
            peer.grant(*requirements)
            if denied_port is not None:
                denied = network_endpoint_requirement(
                    NetworkDestinationRequirement(host="0.0.0.0", port=denied_port),
                    instance_id=LOCAL_INSTANCE_ID,
                    namespace=NetworkNamespace.TASK,
                    level=PermissionLevel.READ_WRITE,
                )
                peer.grant(denied, level=PermissionLevel.NONE)
            return as_dict(await peer.result(), description="web.request snapshot")

    with StreamingOrigin() as entry, StreamingOrigin() as elsewhere:
        redirecting = entry.url(f"/redirect?location={elsewhere.url('/hello')}")

        followed = await get(redirecting, entry.port, denied_port=elsewhere.port)
        assert followed["text"] == "hello"

        async with web_request_execution(
            tmp_path, {"method": "GET", "url": redirecting}
        ) as peer:
            _network_off(peer.boundary)
            with pytest.raises(PermissionDeniedError):
                await peer.result()

        result = await get(redirecting, entry.port, elsewhere.port)

    assert result["text"] == "hello"
    assert [
        as_dict(hop, description="redirect hop")["status_code"]
        for hop in as_list(result["history"], description="redirect history")
    ] == [302]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [
        "https://elsewhere.test/end",
        "http://example.com/end",
        "https://example.com:444/end",
    ],
)
async def test_origin_changing_redirects_drop_all_request_credentials(
    tmp_path: Path, target: str
) -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": target}, request=request)
        if request.url.path == "/end":
            return httpx.Response(302, headers={"location": "/final"}, request=request)
        return _echo(request)

    origin = _Origin(redirect)
    await _call(
        origin,
        tmp_path,
        "GET",
        "https://example.com/start",
        requirements=(
            network_endpoint_requirement(
                http_destination(target),
                instance_id=LOCAL_INSTANCE_ID,
                namespace=NetworkNamespace.TASK,
                level=PermissionLevel.READ_WRITE,
            ),
        ),
        headers={
            "Authorization": f"Bearer {STORED_TOKEN}",
            "Proxy-Authorization": f"Bearer {STORED_TOKEN}",
            "X-Trace": "trace",
        },
        cookies={"session": STORED_TOKEN},
    )

    assert len(origin.requests) == 3
    assert origin.requests[0].headers["authorization"] == f"Bearer {STORED_TOKEN}"
    for redirected in origin.requests[1:]:
        credentials = {
            name: redirected.headers.get(name)
            for name in ("authorization", "proxy-authorization", "cookie")
        }
        assert credentials == dict.fromkeys(credentials)
        assert redirected.headers["x-trace"] == "trace"


@pytest.mark.asyncio
async def test_same_origin_redirects_keep_authorized_credentials(
    tmp_path: Path,
) -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(
                302,
                headers={"location": "https://example.com:443/end"},
                request=request,
            )
        return _echo(request)

    origin = _Origin(redirect)
    await _call(
        origin,
        tmp_path,
        "GET",
        "https://example.com/start",
        resolver=_resolver(),
        headers={"Authorization": f"Bearer {REFERENCE}", "X-Api-Key": REFERENCE},
        cookies={"session": REFERENCE},
    )
    assert origin.last.headers["authorization"] == f"Bearer {STORED_TOKEN}"
    assert origin.last.headers["x-api-key"] == STORED_TOKEN
    assert origin.last.headers["cookie"] == f"session={STORED_TOKEN}"


@pytest.mark.asyncio
async def test_opaque_credentials_are_stripped_once_a_redirect_leaves_the_origin(
    tmp_path,
):
    hops = {
        "/start": "https://example.com/same",
        "/same": "https://elsewhere.test/away",
        "/away": "https://example.com/returned",
    }

    def redirect(request):
        location = hops.get(request.url.path)
        if location is None:
            return _echo(request)
        return httpx.Response(302, headers={"location": location}, request=request)

    origin = _Origin(redirect)
    endpoint = network_endpoint_requirement(
        http_destination("https://elsewhere.test/away"),
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ_WRITE,
    )
    snapshot = await _call(
        origin,
        tmp_path,
        "GET",
        "https://example.com/start",
        resolver=_resolver(),
        requirements=(endpoint,),
        headers={"Authorization": f"Bearer {REFERENCE}", "X-Api-Key": REFERENCE},
    )
    assert [request.url.path for request in origin.requests] == [
        "/start",
        "/same",
        "/away",
        "/returned",
    ]
    for same_origin in origin.requests[:2]:
        assert same_origin.headers["authorization"] == f"Bearer {STORED_TOKEN}"
        assert same_origin.headers["x-api-key"] == STORED_TOKEN
    # The return to the original origin does not re-attach credentials.
    for stripped in origin.requests[2:]:
        assert stripped.headers.get("authorization") is None
        assert stripped.headers.get("x-api-key") is None
    assert snapshot["status_code"] == 200
    assert STORED_TOKEN not in str(snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("download", [False, True])
@pytest.mark.parametrize("policy", ["missing", "none", "granted", "network-off"])
async def test_redirect_uses_the_network_switch_and_preserves_raw_header_rules(
    tmp_path, download, policy
):
    target = "https://elsewhere.test/end"
    contacts = []

    def origin(request):
        contacts.append(request)
        if request.url.host == "example.com":
            return httpx.Response(302, headers={"location": target}, request=request)
        return httpx.Response(
            200,
            content=b"redirect bytes",
            headers={"content-type": "text/plain"},
            request=request,
        )

    arguments = {
        "url": "https://example.com/start",
        "headers": {
            "X-Trace": "ordinary",
            "Authorization": "Bearer raw",
            "Proxy-Authorization": "raw-proxy",
            "Cookie": "raw-cookie",
        },
    }
    if not download:
        arguments["method"] = "GET"
    async with web_request_execution(
        tmp_path, arguments, transport=httpx.MockTransport(origin), download=download
    ) as peer:
        endpoint = network_endpoint_requirement(
            http_destination(target),
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.TASK,
            level=PermissionLevel.READ if download else PermissionLevel.READ_WRITE,
        )
        if policy == "none":
            peer.grant(endpoint, level=PermissionLevel.NONE)
        elif policy == "granted":
            peer.grant(endpoint)
        elif policy == "network-off":
            _network_off(peer.boundary)
        if policy == "network-off":
            with pytest.raises(PermissionDeniedError):
                await peer.result()
            assert contacts == []
        else:
            result = await peer.result()
            assert len(contacts) == 2
            assert contacts[1].headers["x-trace"] == "ordinary"
            assert all(
                contacts[1].headers.get(name) is None
                for name in ("authorization", "proxy-authorization", "cookie")
            )
            if download:
                assert isinstance(result, str)
                assert Path(result).read_bytes() == b"redirect bytes"
            else:
                assert (
                    as_dict(result, description="completed request")["text"]
                    == "redirect bytes"
                )


@pytest.mark.asyncio
async def test_download_follows_a_cross_origin_redirect_without_opaque_credentials(
    tmp_path,
):
    contacts = []
    target = "https://elsewhere.test/end"

    def origin(request):
        contacts.append(request)
        if request.url.host == "elsewhere.test":
            return httpx.Response(
                200,
                content=b"redirect bytes",
                headers={"content-type": "text/plain"},
                request=request,
            )
        return httpx.Response(302, headers={"location": target}, request=request)

    async with web_request_execution(
        tmp_path,
        {"url": "https://example.com/start", "headers": {"X-Api-Key": str(REFERENCE)}},
        transport=httpx.MockTransport(origin),
        secrets={TOKEN_NAME: STORED_TOKEN},
        download=True,
    ) as peer:
        peer.grant(
            network_endpoint_requirement(
                http_destination(target),
                instance_id=LOCAL_INSTANCE_ID,
                namespace=NetworkNamespace.TASK,
                level=PermissionLevel.READ,
            )
        )
        result = await peer.result()
        assert len(contacts) == 2
        assert contacts[0].headers["x-api-key"] == STORED_TOKEN
        assert contacts[1].headers.get("x-api-key") is None
        assert isinstance(result, str)
        assert Path(result).read_bytes() == b"redirect bytes"


async def _driver_refusal_before_values(tmp_path, monkeypatch, *, network_refused=True):
    origin = _Origin()
    arguments = {"method": "GET", "url": f"https://example.com/path?token={REFERENCE}"}
    async with web_request_execution(
        tmp_path,
        arguments,
        transport=httpx.MockTransport(origin),
        secrets={TOKEN_NAME: STORED_TOKEN},
    ) as peer:
        reads = []
        backend = peer.boundary.template.secret_backend
        real_resolve = backend.resolve

        def read(binding, revision):
            reads.append((binding, revision))
            return real_resolve(binding, revision)

        monkeypatch.setattr(backend, "resolve", read)
        if network_refused:
            selected = next(
                requirement
                for requirement in peer.prepared.requirements
                if isinstance(requirement.object, NetworkEndpointPermissionObject)
            )
            _network_off(peer.boundary)
            with pytest.raises(PermissionDeniedError) as denied:
                await peer.start()
            assert selected in denied.value.requirements
            assert reads == []
            assert origin.requests == []
            return
        peer.grant(*peer.secret_requirements, level=PermissionLevel.NONE)
        await peer.result()
        assert origin.requests
        assert reads


@pytest.mark.asyncio
async def test_driver_network_refusal_reads_no_opaque_values(tmp_path, monkeypatch):
    await _driver_refusal_before_values(tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_stored_secret_none_still_starts_the_request(tmp_path, monkeypatch):
    await _driver_refusal_before_values(tmp_path, monkeypatch, network_refused=False)


async def _endpoint_admission():
    destination = NetworkDestinationRequirement(host="web.example.test", port=80)
    lineage = _NetworkLineage(
        network=False,
        approval=ApprovalPolicy.NEVER,
        always_allow=(
            AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="web.example.test:80"),
        ),
    )
    authority = TaskEgressAuthority(
        admission=_NetworkAdmission(lineage),
        instance_id=LOCAL_INSTANCE_ID,
    )
    await authority.authorize(destination)
    with pytest.raises(NetworkEgressDenied) as failure:
        await authority.authorize(
            NetworkDestinationRequirement(host="web.example.test", port=8080)
        )
    assert failure.value.refusal is not None


@pytest.mark.asyncio
async def test_an_endpoint_grant_admits_its_host_and_port_and_no_other_port():
    await _endpoint_admission()


@pytest.mark.asyncio
async def test_http_failure_mask_preserves_pending_requirement_card_and_destination(
    tmp_path,
):
    destination = NetworkDestinationRequirement(host="example.com", port=443)
    requirement = network_endpoint_requirement(
        destination,
        instance_id=InstanceId("web-wrapper-fixture"),
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ_WRITE,
    )
    card = MessageId("web-wrapper-existing-card")
    refusal = PendingPermissionRefusal(
        pending_approvals=(
            PendingObjectApproval(
                requirement=requirement,
                request_message_id=card,
            ),
        )
    )

    def refuse(_request):
        raise NetworkEgressDenied(
            f"upstream refused credential {STORED_TOKEN}",
            refusal=refusal,
            destination=destination,
        )

    origin = _Origin(refuse)
    with pytest.raises(OperationFailed) as caught:
        await _call(
            origin,
            tmp_path,
            "GET",
            f"https://example.com/path?token={REFERENCE}",
            resolver=_resolver(),
        )
    failure = caught.value
    assert failure.error.category is SyscallErrorCategory.POLICY
    assert failure.error.code == "object_permission_required"
    assert failure.error.details["requirements"] == [
        requirement.model_dump(mode="json")
    ]
    assert failure.error.details["pending_approvals"] == [
        PendingObjectApproval(
            requirement=requirement, request_message_id=card
        ).model_dump(mode="json")
    ]
    assert len(origin.requests) == 1
    assert STORED_TOKEN not in str(failure)
    assert STORED_TOKEN not in "".join(traceback.format_exception(failure))


_ARTICLE = """<html><head><title>Field Notes | Example Site</title></head><body>
<nav><ul><li><a href="/home">NAVHOME</a></li><li><a href="/about">NAVABOUT</a></li></ul></nav>
<article><h1>Field Notes</h1>
<p>The first paragraph of the article carries enough words to be taken as the main content of the page.</p>
<h2>Inventory</h2>
<p>The second paragraph points at <a href="https://example.org/more">further reading</a> and goes on a while.</p>
<ul><li>alpha item</li><li>beta item</li></ul>
<table><tr><th>Name</th><th>Qty</th></tr><tr><td>apple</td><td>3</td></tr><tr><td>pear</td><td>5</td></tr></table>
<p>A closing paragraph rounds the article off with a few more plain words for the extractor.</p>
</article>
<footer>FOOTERCOPYRIGHT all rights reserved</footer></body></html>"""

_SCRIPT_ONLY = (
    "<html><head><title>App</title></head><body><div id='root'></div>"
    "<script>document.getElementById('root').textContent = 'built later'</script>"
    "</body></html>"
)


async def _read_page(
    tmp_path: Path, content_type: str, body: bytes, **arguments: object
) -> dict[str, object]:
    return await _call(
        _answering(content_type, body),
        tmp_path,
        "GET",
        "https://example.com/page",
        **arguments,
    )


@pytest.mark.asyncio
async def test_markdown_is_the_main_content_without_navigation_or_footer(
    tmp_path: Path,
) -> None:
    snapshot = await _read_page(
        tmp_path, "text/html; charset=utf-8", _ARTICLE.encode(), markdown=True
    )

    markdown = snapshot["markdown"]
    assert isinstance(markdown, str)
    assert "first paragraph of the article" in markdown
    assert "closing paragraph" in markdown
    assert "## Inventory" in markdown
    assert "NAVHOME" not in markdown
    assert "FOOTERCOPYRIGHT" not in markdown
    assert isinstance(snapshot["title"], str) and snapshot["title"]


@pytest.mark.asyncio
async def test_markdown_keeps_tables_lists_and_links(tmp_path: Path) -> None:
    snapshot = await _read_page(tmp_path, "text/html", _ARTICLE.encode(), markdown=True)

    markdown = str(snapshot["markdown"])
    assert "[further reading](https://example.org/more)" in markdown
    assert "alpha item" in markdown and "beta item" in markdown
    table_rows = [line for line in markdown.splitlines() if line.startswith("|")]
    assert any("apple" in row and "3" in row for row in table_rows)
    assert any("pear" in row and "5" in row for row in table_rows)


@pytest.mark.asyncio
async def test_the_raw_body_stays_beside_the_markdown(tmp_path: Path) -> None:
    snapshot = await _read_page(tmp_path, "text/html", _ARTICLE.encode(), markdown=True)

    assert snapshot["text"] == _ARTICLE
    assert (snapshot["kind"], snapshot["body"]) == ("text", "inline")


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{}, {"markdown": False}])
async def test_without_markdown_both_keys_are_none(
    tmp_path: Path, arguments: dict[str, object]
) -> None:
    snapshot = await _read_page(tmp_path, "text/html", _ARTICLE.encode(), **arguments)

    assert (snapshot["markdown"], snapshot["title"]) == (None, None)
    assert snapshot["text"] == _ARTICLE


@pytest.mark.asyncio
async def test_a_page_built_by_scripts_has_no_markdown(tmp_path: Path) -> None:
    snapshot = await _read_page(
        tmp_path, "text/html", _SCRIPT_ONLY.encode(), markdown=True
    )

    assert (snapshot["markdown"], snapshot["title"]) == (None, None)
    assert snapshot["text"] == _SCRIPT_ONLY


@pytest.mark.asyncio
async def test_a_json_response_is_unaffected_by_markdown(tmp_path: Path) -> None:
    snapshot = await _read_page(
        tmp_path, "application/json", b'{"a": 1}', markdown=True
    )

    assert snapshot["json"] == {"a": 1}
    assert (snapshot["markdown"], snapshot["title"]) == (None, None)


@pytest.mark.asyncio
async def test_a_large_page_is_extracted_from_its_file_and_a_huge_one_is_not(
    tmp_path: Path,
) -> None:
    filler = "<p>" + "padding words " * 40 + "</p>"
    large = _ARTICLE.replace("</article>", filler * 3000 + "</article>").encode()
    assert INLINE_BODY_BYTES < len(large) < MARKDOWN_INPUT_BYTES
    huge = b"<html><body><article>" + b"<p>" + b"x" * MARKDOWN_INPUT_BYTES

    extracted = await _read_page(tmp_path / "large", "text/html", large, markdown=True)
    skipped = await _read_page(tmp_path / "huge", "text/html", huge, markdown=True)

    assert (
        extracted["body"] == "file" and Path(str(extracted["content_path"])).is_file()
    )
    assert "first paragraph of the article" in str(extracted["markdown"])
    assert Path(str(extracted["content_path"])).read_bytes() == large
    assert skipped["body"] == "file"
    assert (skipped["markdown"], skipped["title"]) == (None, None)
    assert Path(str(skipped["content_path"])).read_bytes() == huge


@pytest.mark.asyncio
async def test_a_long_markdown_is_shown_as_a_digest_and_never_cut(
    tmp_path: Path,
) -> None:
    snapshot = await _read_page(tmp_path, "text/html", _ARTICLE.encode(), markdown=True)

    row = _row(snapshot)

    assert isinstance(snapshot["markdown"], str)
    assert row["markdown"] != snapshot["markdown"]
    assert as_dict(row["markdown"], description="markdown digest")["chars"] == len(
        snapshot["markdown"]
    )
    assert row["title"] == snapshot["title"]
