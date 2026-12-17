"""web.search/request/download tools and VFS drivers."""

import asyncio
import base64
import hashlib
import secrets
import socket
import urllib.parse
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, ClassVar, Self

import httpx
from perdura.abi.execution.agent_failure import (
    FailureClause,
    OperationRefused,
    stated_text_sentence,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.network import NetworkEgressPort
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.run_owned_operations import (
    RunOwnedOperationPort,
    WebTransferHandlePort,
    require_run_owned_operations,
)
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.search_admission import (
    WEB_SEARCH_START,
    ConfiguredSearchAdmission,
    ModelSearchAdmission,
    SearchAdmission,
)
from perdura.abi.execution.syscall import (
    OperationOrigin,
    OperationOutcome,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.web_transfer_admission import WebTransferOperationPort
from perdura.abi.execution.workdir import PRIVATE_DOWNLOADS_ROOT_RELATIVE
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
    NetworkEgressDenied,
    http_destination,
)
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.implementation import PluginImplementationResolver
from perdura.abi.plugin.network_permission import (
    NetworkPermissionBindingPort,
    network_endpoint_requirement,
)
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    ContextPermissionObject,
    NetworkNamespace,
    PermissionDeniedError,
    PermissionDisclosure,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    RuntimeResourcePermissionObject,
    WebRequestAction,
)
from perdura.abi.plugin.provider import ProviderModelConfig
from perdura.abi.plugin.provider_search import (
    PreparedProviderSearchPort,
    ProviderSearchError,
    ProviderSearchExecutor,
    ProviderSearchRequest,
    ProviderSearchRow,
    WebSearchProvider,
)
from perdura.abi.plugin.resource_driver import (
    FDResource,
    ResourceDriver,
)
from perdura.abi.plugin.secret_binding_permission import (
    secret_binding_object,
)
from perdura.abi.plugin.secret_boundary import (
    boundary_bindings,
    boundary_credentials,
    filled_arguments,
)
from perdura.abi.plugin.security import (
    SecretMask,
    SecretMaskedError,
    secret_mask,
)
from perdura.abi.plugin.upstream_error import (
    UpstreamErrorText,
    error_body,
    upstream_error_text,
)
from perdura.abi.plugin.web_search_configuration import (
    WebSearchSettingsView,
    web_search_endpoint,
)
from perdura.abi.temporal import admit_duration_seconds
from perdura.abi.tool.async_result import AsyncResultMixin, read_async_result
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolCallOutcome,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.gist import (
    PREVIEW_KEYS,
    digest_outcome,
    first_items,
    shape_digest,
    text_digest,
)
from perdura.abi.tool.handle import (
    BaseHandle,
    CancellableMixin,
    HandleTool,
)
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleIdentityKind,
    HandleOperationSubmission,
    WebDownloadIdentity,
    WebRequestIdentity,
    WebSearchIdentity,
)
from perdura.abi.tool.handle_status import SessionState
from perdura.abi.tool.registration import builtin_handle, builtin_tool
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    CallableExecutionKind,
    CallableExecutionSpec,
    CancellableProtocol,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleProjectionSource,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    ToolEffect,
    ToolGist,
    ToolTier,
    handle_method_contract,
)
from perdura.plugins.builtin.web.arg_types import WebSearchArgs
from perdura.plugins.builtin.web.defaults import default_web_search_settings
from perdura.plugins.builtin.web.download_egress import DownloadReadEgress
from perdura.plugins.builtin.web.http_request import (
    DATA_BASE64_KEY,
    DEFAULT_WEB_REQUEST_TIMEOUT_S,
    DIGEST_AUTH,
    FILE_CONTENT_BASE64_KEY,
    MaskedFileWriter,
    PreparedWebRequest,
    SendableWebRequest,
    WebBodyPlace,
    WebRequestFailed,
    WebResponseKind,
    credential_redirect_guard,
    earlier_snapshot,
    filename_from_response,
    prepare_web_request,
    response_content_type,
    send_web_request,
    settle_web_request,
    userinfo_basic_credential,
    validate_request_url,
)
from perdura.plugins.builtin.web.types import DownloadedFile
from perdura.plugins.network_httpx import EgressAsyncTransport, host_configured_client
from perdura.plugins.tool.download_files import (
    DownloadDestination,
    DownloadDestinationAuthority,
    DownloadDirectory,
)
from perdura.plugins.tool.handle_completion_tasks import (
    CompletionSettlement,
    HandleCompletionTasks,
    HandleOperationCancelled,
    await_operation_outcome,
)
from perdura.primitive.identities import ContextId, InstanceId, RunId, StepId
from perdura.primitive.secret_input import SecretEncoding, SecretInput
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

QueryParams = dict[str, str | int | float | None]
WebRequestFile = str | bytes | tuple[str, str | bytes] | tuple[str, str | bytes, str]
_JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)


class WebSearchItem(BaseModel):
    """One ranked public search result returned by ``web.search``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rank: int
    title: str
    url: str
    snippet: str | None


class WebSearchResultsView(BaseModel):
    """What ``WebSearchHandle.get()`` returns on every route.

    A search that failed raises from ``get()``, so the value states only the
    query and its ranked rows. A value committed with route fields beside
    them still reads as these two.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    query: str
    results: list[WebSearchItem]


WEB_SEARCH_CANCEL = "web.search_cancel"
# The durable handle operation keeps the Handle's own name; only the submission
# takes another one, so a launch value is never read as a receipt.
_WEB_SEARCH_OPERATION = "web.search"
_SEARCH_ID_BYTES = 6
DEFAULT_WEB_SEARCH_TIMEOUT_S = 120.0


@builtin_handle
class WebSearchHandle(CancellableMixin, AsyncResultMixin, BaseHandle):
    """Handle for one web search running in the background."""

    operation_id: OperationId = Field(frozen=True)
    search_id: str = Field(frozen=True)
    query: str = ""
    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.WEB_SEARCH,
        handle_type="WebSearchHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Await or cancel one asynchronous web search.",
        visible_prefix="web.search",
        resource_type="web_search",
        identity_fields=("operation_id", "search_id"),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        protocols=(
            AsyncResultProtocol(
                method=handle_method_contract(
                    "get",
                    description=(
                        "Return the query and its ranked results. A search that "
                        "ran past its timeout raises OperationTimedOut, a "
                        "search that failed raises OperationFailed, and a "
                        "cancelled search raises OperationCancelled, instead of "
                        "returning."
                    ),
                    signature="async def get() -> WebSearchResultsDict",
                    executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"operation.result.read"}),
                    effect=ToolEffect.OBSERVE,
                    result_authority=MessageAuthority.EXTERNAL,
                ),
                result_authority=MessageAuthority.EXTERNAL,
            ),
            CancellableProtocol(
                operation=WEB_SEARCH_CANCEL,
                method=handle_method_contract(
                    "cancel",
                    description="Cancel this web search before it finishes.",
                    signature="async def cancel() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({WEB_SEARCH_CANCEL}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="query",
                        source=HandleProjectionSource.DETAILS_THEN_IDENTITY,
                        clip=120,
                    ),
                )
            ),
        ),
    )

    @classmethod
    def result_value(cls, committed: object) -> dict[str, object]:
        return WebSearchResultsView.model_validate(committed).model_dump(mode="json")

    class get(HandleTool):
        async def __call__(self) -> dict[str, object]:
            handle = self._handle
            if not isinstance(handle, WebSearchHandle):
                raise TypeError("WebSearchHandle.get called on wrong handle type")
            return WebSearchHandle.result_value(
                await read_async_result(handle, operation_id=str(handle.operation_id))
            )


@builtin_tool(module="web")
class WebSearchTool(Tool):
    """Start a web search and return its handle."""

    contract = tool_contract(
        name="search",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({WEB_SEARCH_START}),
        ),
        description=(
            "Start a web search and return its handle at once; await "
            "handle.get() reads the ranked results with titles, URLs and "
            "snippets from its result reader. It returns at most "
            "num_results rows and does not say whether more exist: search "
            "again with other words. Split a complex boolean OR "
            "into multiple calls."
        ),
        signature=(
            "await web.search(query: str, num_results: int = 10, *, "
            f"timeout: float = {DEFAULT_WEB_SEARCH_TIMEOUT_S:g}) -> WebSearchHandle"
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type="WebSearchHandle",
        result_authority=MessageAuthority.EXTERNAL,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        query: str,
        num_results: int = 10,
        *,
        timeout: float = DEFAULT_WEB_SEARCH_TIMEOUT_S,
    ) -> WebSearchHandle:
        result = await self._ctx.sys_call(
            WEB_SEARCH_START,
            {"query": query, "num_results": num_results, "timeout": timeout},
        )
        if not isinstance(result, dict):
            raise RuntimeError(
                f"web.search: expected a metadata object from {WEB_SEARCH_START}"
            )
        return WebSearchHandle(
            operation_id=OperationId(str(result.get("operation_id") or "")),
            search_id=str(result.get("search_id") or ""),
            query=query,
        )


WEB_REQUEST_START = "web.request_start"
WEB_REQUEST_CANCEL = "web.request_cancel"
_WEB_REQUEST_OPERATION = "web.request"
_REQUEST_ID_BYTES = 6


class WebRedirectView(BaseModel):
    """One redirect hop a request followed before its final response."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    status_code: int
    reason: str
    url: str
    headers: dict[str, str]


class WebResponseView(BaseModel):
    """The snapshot ``WebRequestHandle.get()`` returns.

    It is also the one reader of a snapshot committed before the body rule:
    ``read`` restates such a record in today's keys.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="ignore",
        populate_by_name=True,
        protected_namespaces=(),
        serialize_by_alias=True,
    )

    status_code: int
    reason: str
    ok: bool
    url: str
    headers: dict[str, str]
    cookies: dict[str, str]
    history: list[WebRedirectView]
    encoding: str | None
    elapsed: float | None
    content_type: str
    kind: WebResponseKind
    size_bytes: int | None
    body: WebBodyPlace
    json_body: JsonValue | None = Field(default=None, alias="json")
    text: str | None = None
    content_path: str | None = None
    markdown: str | None = None
    title: str | None = None

    @classmethod
    def read(cls, committed: object) -> "WebResponseView":
        if isinstance(committed, Mapping) and "body" not in committed:
            return cls.model_validate(
                earlier_snapshot({str(key): item for key, item in committed.items()})
            )
        return cls.model_validate(committed)


@builtin_handle
class WebRequestHandle(CancellableMixin, AsyncResultMixin, BaseHandle):
    """Handle for one HTTP request running in the background."""

    operation_id: OperationId = Field(frozen=True)
    request_id: str = Field(frozen=True)
    method: str = ""
    url: str = ""
    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.WEB_REQUEST,
        handle_type="WebRequestHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Await or cancel one asynchronous HTTP request.",
        visible_prefix="web.request",
        resource_type="web_request",
        identity_fields=("operation_id", "request_id"),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        protocols=(
            AsyncResultProtocol(
                method=handle_method_contract(
                    "get",
                    description=(
                        "Return the response as a plain dict, not a "
                        "requests.Response: read result['status_code'] and "
                        "result['json'], not result.status_code or "
                        "result.json(). Any HTTP status is a "
                        "response: test its ok. A request that ran past its "
                        "timeout raises OperationTimedOut, one that got no "
                        "response raises OperationFailed, and a cancelled "
                        "request raises OperationCancelled, instead of "
                        "returning. Text or JSON up to 1 MiB is under text or "
                        "json; binary or larger bodies are saved under "
                        "me.agentdir/downloads/ and named by content_path."
                    ),
                    signature="async def get() -> WebResponseDict",
                    executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.DIGEST,
                    kernel_ops=frozenset({"operation.result.read"}),
                    effect=ToolEffect.OBSERVE,
                    result_authority=MessageAuthority.EXTERNAL,
                ),
                result_authority=MessageAuthority.EXTERNAL,
            ),
            CancellableProtocol(
                operation=WEB_REQUEST_CANCEL,
                method=handle_method_contract(
                    "cancel",
                    description="Cancel this HTTP request before it finishes.",
                    signature="async def cancel() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({WEB_REQUEST_CANCEL}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="method",
                        source=HandleProjectionSource.DETAILS_THEN_IDENTITY,
                        clip=16,
                    ),
                    HandleScalarProjection(
                        display_key="url",
                        source=HandleProjectionSource.DETAILS_THEN_IDENTITY,
                        clip=120,
                    ),
                )
            ),
        ),
    )

    @classmethod
    def result_value(cls, committed: object) -> dict[str, object]:
        return WebResponseView.read(committed).model_dump(mode="json")

    @classmethod
    def result_digest(cls, value: object) -> object:
        """The response without its body: what answered, and where the body is.

        Headers, cookies and the redirect history are counts and names; an
        inline body is its size and head, and a file body is its path.
        """

        response = WebResponseView.read(value)
        digest: dict[str, object] = {
            "status_code": response.status_code,
            "reason": response.reason,
            "ok": response.ok,
            "url": response.url,
            "content_type": response.content_type,
            "elapsed": response.elapsed,
            "kind": response.kind.value,
            "size_bytes": response.size_bytes,
            "headers": _names_digest(response.headers),
        }
        if response.cookies:
            digest["cookies"] = _names_digest(response.cookies)
        if response.history:
            digest["history"] = {
                "items": len(response.history),
                "status_codes": first_items(
                    [hop.status_code for hop in response.history]
                ),
            }
        if response.text is not None:
            digest["text"] = text_digest(response.text)
        if response.json_body is not None:
            digest["json"] = shape_digest(response.json_body)
        if response.markdown is not None:
            digest["markdown"] = text_digest(response.markdown)
        if response.title is not None:
            digest["title"] = response.title
        if response.content_path is not None:
            digest["content_path"] = response.content_path
        if response.body is WebBodyPlace.NOT_KEPT:
            digest["body"] = response.body.value
        return digest

    class get(HandleTool):
        async def __call__(self) -> ToolCallOutcome[dict[str, object]]:
            handle = self._handle
            if not isinstance(handle, WebRequestHandle):
                raise TypeError("WebRequestHandle.get called on wrong handle type")
            return digest_outcome(
                WebRequestHandle.result_value(
                    await read_async_result(
                        handle, operation_id=str(handle.operation_id)
                    )
                ),
                WebRequestHandle.result_digest,
            )


def _names_digest(named: Mapping[str, str]) -> dict[str, object]:
    return {"items": len(named), "keys": list(named)[:PREVIEW_KEYS]}


def _refuse_bytes(value: object, *, argument: str) -> None:
    """Bytes cross only where the tool encodes them: ``data`` and file content."""

    if isinstance(value, bytes | bytearray | memoryview):
        raise TypeError(
            f"web.request: bytes in {argument} cannot be sent; bytes are "
            "accepted as data and as files content"
        )
    if isinstance(value, Mapping):
        for item in value.values():
            _refuse_bytes(item, argument=argument)
    elif isinstance(value, list | tuple):
        for item in value:
            _refuse_bytes(item, argument=argument)


def _encoded_bytes(value: bytes | bytearray | memoryview) -> str:
    return base64.b64encode(bytes(value)).decode("ascii")


def _file_part(field_name: str, spec: object) -> dict[str, object]:
    """One multipart part in the form that crosses to the Host.

    Takes what ``requests`` takes for one field: content, a file object, or
    ``(filename, content[, content_type[, headers]])``.
    """

    filename: object = field_name
    content: object = spec
    content_type: object = None
    headers: object = None
    if isinstance(spec, list | tuple):
        if not 2 <= len(spec) <= 4:
            raise ValueError(
                "web.request: a files value is content or (filename, content"
                f"[, content_type[, headers]]); field={field_name!r}"
            )
        filename, content, *rest = spec
        content_type = rest[0] if rest else None
        headers = rest[1] if len(rest) > 1 else None
    reader = getattr(content, "read", None)
    if callable(reader):
        named = getattr(content, "name", None)
        if isinstance(named, str) and not isinstance(spec, list | tuple):
            filename = Path(named).name
        content = reader()
    part: dict[str, object] = {
        "field": field_name,
        "filename": filename,
        "content_type": content_type,
        "headers": headers,
    }
    if isinstance(content, bytes | bytearray | memoryview):
        part[FILE_CONTENT_BASE64_KEY] = _encoded_bytes(content)
    else:
        part["content"] = content
    return part


def _file_parts(files: object) -> list[dict[str, object]]:
    entries = files.items() if isinstance(files, Mapping) else files
    if not isinstance(entries, Iterable):
        raise TypeError("web.request: files must be a dict or a list of pairs")
    parts: list[dict[str, object]] = []
    for entry in entries:
        if not isinstance(entry, list | tuple) or len(entry) != 2:
            raise ValueError("web.request: files as a list must hold (field, value)")
        parts.append(_file_part(str(entry[0]), entry[1]))
    return parts


@builtin_tool(module="web")
class WebRequestTool(Tool):
    """Start an HTTP request and return its handle."""

    contract = tool_contract(
        name="request",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({WEB_REQUEST_START}),
        ),
        description=(
            "Start an HTTP request with the arguments requests takes and "
            "return its handle at once; await handle.get() reads the "
            "response. data wins if json is also passed. timeout is seconds "
            "for the whole request, or (connect, read). auth is (user, "
            f"password), or ({DIGEST_AUTH!r}, user, password) for Digest. "
            "markdown=True adds the main content of an HTML page as Markdown under markdown and its title under title, keeping the raw body; both are None for a response that is not HTML and for a page with no extractable main content, such as one built by scripts, which the browser reads. A "
            "secret reference may stand for any string value or sit inside "
            "one, including URL paths and query values, but never a key, method, scheme, host or port. Perdura substitutes it when sending and masks it as *** in responses."
        ),
        signature=(
            "await web.request(method: str, url: str, *, "
            "params: dict[str, object] | list[tuple[str, object]] | str | None = None, "
            "data: dict[str, object] | list[tuple[str, object]] | str | bytes | None = None, "
            "json: object | None = None, "
            "headers: dict[str, str] | None = None, "
            "cookies: dict[str, str] | None = None, "
            "files: dict[str, object] | list[tuple[str, object]] | None = None, "
            "auth: tuple[str, str] | tuple[str, str, str] | None = None, "
            "timeout: float | tuple[float, float] = "
            f"{DEFAULT_WEB_REQUEST_TIMEOUT_S:g}, "
            "allow_redirects: bool = True, markdown: bool = False) -> WebRequestHandle"
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type="WebRequestHandle",
        result_authority=MessageAuthority.EXTERNAL,
        secret_inputs=(
            SecretInput(
                path="url",
                sink="web.request.url",
                encode=SecretEncoding.URL_COMPONENT,
            ),
            SecretInput(path="headers", sink="web.request.headers"),
            *(
                SecretInput(path=name, sink="web.request.body")
                for name in ("params", "data", "json", "cookies", "files", "auth")
            ),
        ),
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        method: str,
        url: str,
        *,
        params: object | None = None,
        data: object | None = None,
        json: object | None = None,
        headers: Mapping[str, object] | None = None,
        cookies: Mapping[str, object] | None = None,
        files: object | None = None,
        auth: Sequence[object] | None = None,
        timeout: float | Sequence[float] = DEFAULT_WEB_REQUEST_TIMEOUT_S,
        allow_redirects: bool = True,
        markdown: bool = False,
    ) -> WebRequestHandle:
        arguments: dict[str, object] = {
            "method": method,
            "url": url,
            "timeout": timeout,
            "allow_redirects": allow_redirects,
            "markdown": markdown,
        }
        for argument, value in (
            ("params", params),
            ("json", json),
            ("headers", headers),
            ("cookies", cookies),
            ("auth", auth),
        ):
            if value is not None:
                _refuse_bytes(value, argument=argument)
                arguments[argument] = value
        if isinstance(data, bytes | bytearray | memoryview):
            arguments[DATA_BASE64_KEY] = _encoded_bytes(data)
        elif data is not None:
            _refuse_bytes(data, argument="a data field")
            arguments["data"] = data
        if files is not None:
            arguments["files"] = _file_parts(files)
        result = await self._ctx.sys_call(WEB_REQUEST_START, arguments)
        if not isinstance(result, dict):
            raise RuntimeError(
                f"web.request: expected a metadata object from {WEB_REQUEST_START}"
            )
        return WebRequestHandle(
            operation_id=OperationId(str(result.get("operation_id") or "")),
            request_id=str(result.get("request_id") or ""),
            method=method,
            url=str(url),
        )


@builtin_handle
class WebDownloadHandle(CancellableMixin, AsyncResultMixin, BaseHandle):
    """Handle for a background web download.

    `get()` is explicit and returns only the downloaded file path. Use
    show(path=...) afterwards to inspect images or make a selected PDF page
    visible; pass page=n for another PDF page.
    """

    operation_id: OperationId = Field(frozen=True)
    download_id: str = Field(frozen=True)
    url: str = ""
    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.WEB_DOWNLOAD,
        handle_type="WebDownloadHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Cancel or await one asynchronous web download.",
        visible_prefix="web.download",
        resource_type="web_download",
        identity_fields=("operation_id", "download_id"),
        protocols=(
            AsyncResultProtocol(
                method=handle_method_contract(
                    "get",
                    description=(
                        "Return the absolute path of the downloaded file, "
                        "under me.agentdir/downloads/: the return is the plain "
                        "path string "
                        "itself, with no get(key) method. A download that "
                        "produced no file raises instead of returning an "
                        "error object."
                    ),
                    signature="async def get() -> str",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"operation.result.read"}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
                result_authority=MessageAuthority.RUNTIME,
            ),
            CancellableProtocol(
                operation="web.download_cancel",
                method=handle_method_contract(
                    "cancel",
                    description=("Cancel this web download."),
                    signature="async def cancel() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"web.download_cancel"}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="url",
                        source=HandleProjectionSource.DETAILS_THEN_IDENTITY,
                        clip=120,
                    ),
                )
            ),
        ),
    )


DEFAULT_WEB_DOWNLOAD_TIMEOUT_S = 300.0


@builtin_tool(module="web")
class WebDownloadTool(Tool):
    """Download a URL into the Task-private root and return a download handle."""

    contract = tool_contract(
        name="download",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"web.download"}),
        ),
        description=(
            "Start downloading a URL into me.agentdir/downloads/ and return a "
            "Handle whose get() returns the absolute path under me.agentdir/downloads/. Secret references follow web.request rules."
        ),
        signature=(
            "await web.download(url: str, *, filename: str | None = None, "
            f"timeout: float = {DEFAULT_WEB_DOWNLOAD_TIMEOUT_S:g}, max_bytes: int | None = None, "
            "headers: dict[str, str] | None = None) -> WebDownloadHandle"
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type="WebDownloadHandle",
        result_authority=MessageAuthority.RUNTIME,
        secret_inputs=(
            SecretInput(
                path="url",
                sink="web.download.url",
                encode=SecretEncoding.URL_COMPONENT,
            ),
            SecretInput(path="headers", sink="web.download.headers"),
        ),
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        url: str,
        *,
        filename: str | None = None,
        timeout: float = DEFAULT_WEB_DOWNLOAD_TIMEOUT_S,
        max_bytes: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> WebDownloadHandle:
        result = await self._ctx.sys_call(
            "web.download",
            {
                "url": url,
                "filename": filename,
                "timeout": timeout,
                "max_bytes": max_bytes,
                "headers": headers or {},
            },
        )
        if not isinstance(result, dict):
            raise RuntimeError("web.download: expected metadata dict from web.download")
        handle = WebDownloadHandle(
            operation_id=OperationId(str(result.get("operation_id") or "")),
            download_id=str(result.get("download_id") or ""),
            url=url,
        )
        return handle


@builtin_tool(module="web")
class WebDownloadFileTool(Tool):
    """Wait for the recorded download result in a managed Code program."""

    contract = tool_contract(
        name="download_file",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"web.download", "operation.result.read"}),
        ),
        description=(
            "In managed Code, download a URL and return the absolute file path. "
            "Use web.download when the program needs a cancellable Handle. "
            "Secret references follow web.download rules."
        ),
        signature=(
            "await web.download_file(url: str, *, filename: str | None = None, "
            f"timeout: float = {DEFAULT_WEB_DOWNLOAD_TIMEOUT_S:g}, max_bytes: int | None = None, "
            "headers: dict[str, str] | None = None) -> str"
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
        secret_inputs=WebDownloadTool.contract.secret_inputs,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx
        self._download = WebDownloadTool()
        self._download.setup(ctx)

    async def __call__(
        self,
        url: str,
        *,
        filename: str | None = None,
        timeout: float = DEFAULT_WEB_DOWNLOAD_TIMEOUT_S,
        max_bytes: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        if self._ctx.execution_mode != "code":
            raise ValueError("web.download_file requires managed Code")
        transfer = await self._download(
            url,
            filename=filename,
            timeout=timeout,
            max_bytes=max_bytes,
            headers=headers,
        )
        path = await transfer
        if not isinstance(path, str):
            raise TypeError("A completed Web download must return a file path")
        return path


# ── WebClients / make_web_ops — per-kernel web client state and op factory ──────


class WebClients:
    """Per-Kernel Web client configuration for fixed provider endpoints."""

    def __init__(self) -> None:
        self._user_agent: str = "Perdura/0.1 (+https://github.com/perdura)"

    def get_search(
        self,
        egress: HostConfiguredEgressFactory,
        endpoint: str,
    ) -> httpx.AsyncClient:
        return host_configured_client(
            egress,
            endpoint,
            headers={"User-Agent": self._user_agent},
        )

    async def shutdown(self) -> None:
        return None


class PreparedRequestStart(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    request: PreparedWebRequest
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    operation_id: OperationId


class PreparedWebCancel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation_id: OperationId
    resource_id: str = Field(min_length=1)
    context_id: ContextId
    run_id: RunId


def _endpoint_requirement(
    instance_id: InstanceId, url: str, level: PermissionLevel
) -> PermissionRequirement:
    destination = http_destination(url)
    return network_endpoint_requirement(
        destination,
        instance_id=instance_id,
        namespace=NetworkNamespace.TASK,
        level=level,
    )


class WebRequestDriver:
    """Runs each ``web.request`` as a background task on the shared Handle path.

    Arguments are validated and every secret reference is resolved in the
    submitting Step, so a refusal fails that Step. The exchange runs under
    the request's one deadline. Submission, completion, cancellation and Job
    release are the shared async Handle mechanisms.
    """

    def __init__(self, *, implementations: PluginImplementationResolver) -> None:
        self._implementations = implementations
        self._completions = HandleCompletionTasks()
        self._requests: dict[OperationId, asyncio.Task[dict[str, JsonValue]]] = {}

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                WEB_REQUEST_START,
                cls.web_request_start,
                prepare=KernelPreparationBinding(cls._prepare_start, owner_type=cls),
                module="web",
                # Returns a Handle; the request runs in its own task.
                ceiling=SyscallCeiling.LOCAL,
            ),
            kernel_op(
                WEB_REQUEST_CANCEL,
                cls.web_request_cancel,
                module="web",
                prepare=KernelPreparationBinding(cls._prepare_cancel, owner_type=cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def open_context(self, context_id: ContextId) -> None:
        await self._completions.open_context(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        await self._completions.release_context(context_id)

    async def shutdown(self) -> None:
        await self._completions.shutdown()

    async def _prepare_start(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = prepare_web_request(_json_arguments(arguments))
        command = PreparedRequestStart(
            request=request,
            context_id=ctx.context_id,
            run_id=ctx.run_id,
            step_id=ctx.step_id,
            operation_id=ctx.operation_id,
        )
        destination = await DownloadDestination.prepare(
            str(ctx.private_root / PRIVATE_DOWNLOADS_ROOT_RELATIVE), ctx
        )
        aliases = destination.refusal_aliases()

        async def execute(
            prepared: PreparedRequestStart, current: StepKernelCtx
        ) -> JsonValue:
            return await self._execute_start(prepared, destination, current)

        return PreparedEffect(
            provider_input=command,
            _execute=execute,
            requirements=(
                _endpoint_requirement(
                    ctx.instance_id, request.url, PermissionLevel.READ_WRITE
                ),
                destination.requirement,
            ),
            ownership=ctx.filesystem_ownership,
            refusal_aliases=aliases,
            _close=destination.close,
            display=WebRequestAction(method=request.method, url=request.url),
        )

    async def _prepare_cancel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        command = PreparedWebCancel(
            operation_id=OperationId(str(arguments.get("operation_id") or "")),
            resource_id=str(arguments.get("request_id") or ""),
            context_id=ctx.context_id,
            run_id=ctx.run_id,
        )
        record = require_run_owned_operations(ctx).handle_operation_record(
            command.operation_id
        )
        if (
            record is None
            or record.context_id != ctx.context_id
            or record.run_id != ctx.run_id
        ):
            raise PermissionError("Web request operation belongs to another source")
        requirement = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                resource_kind="web_request",
                resource_identity=str(command.operation_id),
            ),
            level=PermissionLevel.READ_WRITE,
        )
        return PreparedEffect(
            provider_input=command,
            _execute=self._execute_cancel,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def _execute_cancel(
        self, command: PreparedWebCancel, ctx: StepKernelCtx
    ) -> JsonValue:
        if (command.context_id, command.run_id) != (ctx.context_id, ctx.run_id):
            raise PermissionError("Prepared cancellation belongs to another source")
        return _JSON_VALUE_ADAPTER.validate_python(
            await self.web_request_cancel(
                {
                    "operation_id": str(command.operation_id),
                    "request_id": command.resource_id,
                },
                ctx,
            )
        )

    async def web_request_start(
        self, arguments: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]:
        raise RuntimeError("Web requests execute only a prepared effect")

    async def _execute_start(
        self,
        command: PreparedRequestStart,
        destination: DownloadDestination,
        ctx: StepKernelCtx,
    ) -> JsonValue:
        if (
            command.context_id,
            command.run_id,
            command.step_id,
            command.operation_id,
        ) != (ctx.context_id, ctx.run_id, ctx.step_id, ctx.operation_id):
            raise PermissionError("Prepared web request belongs to another source")
        prepared = command.request
        network = _require_network_egress(ctx, operation="web.request")
        if not isinstance(network, NetworkPermissionBindingPort):
            raise TypeError(
                "A web request requires its actual rebindable network owner"
            )
        operations = require_run_owned_operations(ctx)
        endpoint = _endpoint_requirement(
            ctx.instance_id, prepared.url, PermissionLevel.READ_WRITE
        )
        grant = await operations.prepare_web_transfer_admission(
            directory=destination.requirement,
            endpoint=endpoint,
            bindings=boundary_bindings(),
            refusal_aliases=await destination.readmit(ctx),
        )
        filled = filled_arguments()
        sendable = settle_web_request(
            prepared,
            filled=None if filled is None else prepare_web_request(filled),
            credentials=boundary_credentials(),
        )
        timeout_seconds = prepared.timeout.total_seconds
        context_id = ctx.context_id
        request_id = secrets.token_hex(_REQUEST_ID_BYTES)
        operation_id = OperationId(f"handle:web-request:{context_id}:{request_id}")
        identity = WebRequestIdentity(
            request_id=request_id, method=prepared.method, url=prepared.url
        )
        directory = await destination.acquire(ctx)
        try:
            await operations.submit_handle_operation(
                HandleOperationSubmission(
                    operation_id=operation_id,
                    identity=identity,
                    operation=_WEB_REQUEST_OPERATION,
                    timeout_seconds=timeout_seconds,
                    host_admission=grant.admission,
                )
            )
            job = operations.web_transfer_operation(operation_id, grant)
            deadline = LocalDeadline(
                asyncio.get_running_loop().time() + timeout_seconds
            )
            task = asyncio.create_task(
                self._run(
                    sendable,
                    egress=network.with_admission(job),
                    download_dir=directory,
                    job=job,
                    request_id=request_id,
                    deadline=deadline,
                    implementations=self._implementations,
                ),
                name=f"web-request-{request_id}",
            )
        except BaseException:
            directory.close()
            raise
        task.add_done_callback(lambda _finished: directory.close())
        self._requests[operation_id] = task

        async def close() -> None:
            await self._stop(operation_id)

        self._completions.register_context_work(
            operation_id, run_id=ctx.run_id, context_id=context_id, close=close
        )
        task.add_done_callback(
            lambda finished: self._on_request_finished(
                finished,
                run_id=ctx.run_id,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                context_id=context_id,
                timeout_seconds=timeout_seconds,
            )
        )
        return {
            "operation_id": str(operation_id),
            "request_id": request_id,
            "method": prepared.method,
            "url": prepared.url,
        }

    async def web_request_cancel(
        self,
        data: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        operation_id = OperationId(str(data.get("operation_id") or ""))
        request_id = str(data.get("request_id") or "")
        if not operation_id or not request_id:
            raise OperationRefused(
                "web.request_cancel: it needs the request to cancel.",
                details={
                    "operation_id": str(operation_id),
                    "request_id": request_id,
                },
            )
        current_run_id = str(ctx.run_id or "")
        if not current_run_id:
            raise ValueError("web.request_cancel: run_id is required")
        record = require_run_owned_operations(ctx).handle_operation_record(operation_id)
        record_owner = str(record.run_id) if record is not None else ""
        if record is None or record_owner != current_run_id:
            raise RuntimeError(
                "WebRequestDriver.web_request_cancel: operation access denied; "
                f"operation_id={operation_id!r} expected_run_id={current_run_id!r} "
                f"actual_run_id={record_owner!r}"
            )
        if record.result is not None or record.error is not None:
            return {"ok": True, "cancelled": False, "request_id": request_id}
        cancelled = await self._stop(operation_id)
        return {"ok": True, "cancelled": cancelled, "request_id": request_id}

    @staticmethod
    async def _run(
        sendable: SendableWebRequest,
        *,
        egress: NetworkEgressPort,
        download_dir: DownloadDirectory,
        job: WebTransferOperationPort,
        request_id: str,
        deadline: LocalDeadline,
        implementations: PluginImplementationResolver,
    ) -> dict[str, JsonValue]:
        remaining = deadline.remaining_seconds(asyncio.get_running_loop().time())
        try:
            async with asyncio.timeout_at(deadline.monotonic_at):
                return await send_web_request(
                    sendable,
                    egress=egress,
                    download_dir=download_dir,
                    job=job,
                    request_id=request_id,
                    remaining_seconds=remaining,
                    implementations=implementations,
                )
        finally:
            download_dir.close()

    async def _stop(self, operation_id: OperationId) -> bool:
        task = self._requests.get(operation_id)
        if task is None or task.done():
            return False
        task.cancel()
        await asyncio.wait({task})
        return task.cancelled()

    def _on_request_finished(
        self,
        finished: asyncio.Task[dict[str, JsonValue]],
        *,
        run_id: RunId,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: WebRequestIdentity,
        context_id: ContextId,
        timeout_seconds: float,
    ) -> None:
        self._requests.pop(operation_id, None)
        if not finished.cancelled():
            finished.exception()
        self._completions.schedule(
            operation_id,
            lambda: self._complete(
                finished,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                timeout_seconds=timeout_seconds,
            ),
            run_id=run_id,
            context_id=context_id,
            settlement=CompletionSettlement(
                operations=operations,
                identity=identity,
                operation=_WEB_REQUEST_OPERATION,
            ),
        )

    @staticmethod
    async def _complete(
        finished: asyncio.Task[dict[str, JsonValue]],
        *,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: WebRequestIdentity,
        timeout_seconds: float,
    ) -> None:
        try:
            snapshot = await await_operation_outcome(finished)
        except HandleOperationCancelled:
            status = OperationOutcome.CANCELLED
            error = _request_error(
                SyscallErrorCategory.EXTERNAL,
                "web_request_cancelled",
                "web.request was cancelled",
                identity,
            )
        except TimeoutError:
            status = OperationOutcome.TIMED_OUT
            error = _request_error(
                SyscallErrorCategory.TIMEOUT,
                "web_request_timed_out",
                f"web.request ran out of time after {timeout_seconds:g} seconds",
                identity,
                {"timeout_seconds": timeout_seconds},
            )
        except WebRequestFailed as failure:
            status = OperationOutcome.FAILED
            error = _request_error(
                SyscallErrorCategory.EXTERNAL,
                "web_request_failed",
                str(failure),
                identity,
            )
        except NetworkEgressDenied as denied:
            status = OperationOutcome.FAILED
            policy_error = (
                None
                if denied.refusal is None
                else permission_failure(
                    denied.refusal.to_exception(), operation_id=operation_id
                )
            )
            error = (
                policy_error
                if policy_error is not None
                else _request_error(
                    SyscallErrorCategory.POLICY,
                    "network_permission_denied",
                    str(denied),
                    identity,
                )
            )
        except (
            PermissionDeniedError,
            PermissionUnavailableError,
            PermissionRequiredError,
        ) as failure:
            status = OperationOutcome.FAILED
            policy_error = permission_failure(failure, operation_id=operation_id)
            if policy_error is None:
                raise ValueError(
                    "A canonical web refusal did not normalize"
                ) from failure
            error = policy_error
        except Exception as failure:
            status = OperationOutcome.FAILED
            error = _request_error(
                SyscallErrorCategory.EXTERNAL,
                "web_request_failed",
                _request_failure_text(failure, identity.url),
                identity,
            )
        else:
            await operations.complete_handle_operation(
                HandleCompletionWithResult(
                    operation_id=operation_id,
                    identity=identity,
                    operation=_WEB_REQUEST_OPERATION,
                    status=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value=snapshot),
                )
            )
            return
        await operations.complete_handle_operation(
            HandleCompletionWithError(
                operation_id=operation_id,
                identity=identity,
                operation=_WEB_REQUEST_OPERATION,
                status=status,
                error=error,
            )
        )


def _request_failure_text(error: Exception, url: str) -> str:
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, socket.gaierror):
            return f"web.request failed: could not resolve host {urllib.parse.urlsplit(url).hostname}."
        cause = cause.__cause__
    if isinstance(error, httpx.TimeoutException):
        return (
            "web.request timed out; inspect the destination before repeating an effect."
        )
    return f"web.request failed: {error}. Inspect the destination and request before retrying."


def _request_error(
    category: SyscallErrorCategory,
    code: str,
    summary: str,
    identity: WebRequestIdentity,
    stated: JsonObject | None = None,
) -> SyscallError:
    return SyscallError(
        category=category,
        code=SyscallErrorCode(code),
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This call"
        ),
        details={
            "request_id": identity.request_id,
            "method": identity.method,
            "url": identity.url,
            **(stated or {}),
        },
    )


@dataclass(frozen=True)
class SearchProviderConfig:
    """The selected route carried by a public prepared web search."""

    provider: WebSearchProvider
    api_key: str = field(default="", repr=False)
    executor: ProviderSearchExecutor | None = None
    model_config: ProviderModelConfig | None = None
    prepared_port: PreparedProviderSearchPort | None = field(default=None, repr=False)
    resolve_api_key: Callable[[], Awaitable[str]] | None = field(
        default=None, repr=False
    )


class WebSearchProviderError(ValueError):
    """Provider-scoped web.search failure of the one selected route."""

    def __init__(
        self,
        *,
        provider: WebSearchProvider,
        message: str,
        retryable: bool,
        status_code: int | None = None,
        upstream_error: UpstreamErrorText | None = None,
        answer_text: str | None = None,
        attempts: int = 1,
        mask: SecretMask | None = None,
    ) -> None:
        super().__init__(message if mask is None else mask.text(message))
        self.provider = provider
        self.retryable = retryable
        self.status_code = status_code
        self.upstream_error = (
            upstream_error
            if mask is None or upstream_error is None
            else upstream_error_text(
                body=upstream_error.as_details(),
                text=upstream_error.message,
                error_type=upstream_error.type or "ProviderSearchError",
                credentials=mask.forms,
                status=upstream_error.status,
            )
        )
        self.answer_text = (
            answer_text
            if mask is None or answer_text is None
            else mask.text(answer_text)
        )
        self.attempts = attempts
        self.mask = mask

    @classmethod
    def from_provider_error(
        cls, failure: ProviderSearchError, *, mask: SecretMask | None = None
    ) -> Self:
        return cls(
            provider=WebSearchProvider.PROVIDER,
            retryable=failure.retryable,
            status_code=failure.status_code,
            upstream_error=failure.upstream_error,
            answer_text=failure.answer_text,
            message=f"web.search: the model's own search route failed: {failure!s}",
            mask=mask,
        )

    def details(self) -> JsonObject:
        """What the failed route answered, as the fields a failure carries."""

        stated: JsonObject = {
            "provider": self.provider.value,
            "attempts": self.attempts,
        }
        if self.status_code is not None:
            stated["status_code"] = self.status_code
        if self.upstream_error is not None:
            stated["upstream_error"] = self.upstream_error.as_details()
        if self.answer_text is not None:
            stated["answer_text"] = self.answer_text
        return stated


@dataclass(frozen=True)
class _WebDownloadResult:
    file: DownloadedFile | None = None
    error: str | None = None


@dataclass(frozen=True)
class _DownloadWriteResult:
    target_path: Path
    content_type: str
    size_bytes: int
    sha256: str


class WebDownloadTransfer(FDResource):
    resource_type = "web_download"

    def __init__(
        self,
        *,
        operation_id: OperationId,
        download_id: str,
        url: str,
        task: asyncio.Task[_WebDownloadResult],
    ) -> None:
        self.operation_id = operation_id
        self.download_id = download_id
        self.url = url
        self._task = task

    async def close(self) -> None:
        """Stop the transfer and return once it has ended.

        A cancel request alone leaves the transfer running until the loop next
        schedules it, so a Job release or Host shutdown built on it could
        return while the transfer still opens or holds its partial file.
        Awaiting the end means the transfer's own cleanup has run.
        """

        if not self._task.done():
            self._task.cancel()
        await asyncio.wait((self._task,))


class PreparedDownloadStart(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    url: str
    headers: JsonObject
    filename: str | None
    timeout_seconds: float
    max_bytes: int | None
    context_id: ContextId
    origin: OperationOrigin
    operation_id: OperationId

    @classmethod
    def from_request(
        cls,
        arguments: JsonObject,
        *,
        context_id: ContextId,
        origin: OperationOrigin,
        operation_id: OperationId,
    ) -> Self:
        if arguments.get("connect_id"):
            raise ValueError("Download reconnection uses its retained Handle identity")
        url = str(arguments.get("url") or "").strip()
        validate_request_url(url, tool="web.download")
        headers = _json_arguments(arguments.get("headers") or {})
        timeout_seconds = admit_duration_seconds(
            arguments.get("timeout", DEFAULT_WEB_DOWNLOAD_TIMEOUT_S),
            parameter="timeout",
        )
        maximum = arguments.get("max_bytes")
        if maximum is not None and (
            not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 1
        ):
            raise ValueError("web.download max_bytes must be a positive integer")
        return cls(
            url=url,
            headers=headers,
            filename=_optional_string(arguments.get("filename")),
            timeout_seconds=timeout_seconds,
            max_bytes=maximum,
            context_id=context_id,
            origin=origin,
            operation_id=operation_id,
        )


class WebDownloadDriver(ResourceDriver):
    resource_type = "web_download"

    def __init__(self) -> None:
        self._downloads: dict[str, WebDownloadTransfer] = {}
        self._download_owners: dict[str, str] = {}
        self._completions = HandleCompletionTasks()

    def _is_authorized_live_download_access(
        self,
        context_id: str,
        download_id: str,
    ) -> bool:
        return self._download_owners.get(download_id) == context_id

    @property
    def held_handle_types(self) -> frozenset[str]:
        return frozenset({WebDownloadHandle.contract.handle_type})

    def holds(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> bool:
        download_id = identity.get("download_id")
        if not isinstance(download_id, str) or not download_id:
            raise ValueError("WebDownloadDriver.holds: identity carries no download_id")
        return (
            download_id in self._downloads
            and self._is_authorized_live_download_access(str(context_id), download_id)
        )

    def recorded_end(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> SessionState | None:
        del identity, context_id
        return None

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "web.download",
                cls.web_download,
                prepare=KernelPreparationBinding(cls._prepare_download, owner_type=cls),
                module="web",
                ceiling=SyscallCeiling.LOCAL,
            ),
            kernel_op(
                "web.download_cancel",
                cls.web_download_cancel,
                prepare=KernelPreparationBinding(cls._prepare_cancel, owner_type=cls),
                module="web",
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def _prepare_download(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        command = PreparedDownloadStart.from_request(
            arguments,
            context_id=ctx.context_id,
            origin=ctx.operation_origin,
            operation_id=ctx.operation_id,
        )
        destination = await DownloadDestination.prepare(
            str(ctx.private_root / PRIVATE_DOWNLOADS_ROOT_RELATIVE), ctx
        )
        entry = (
            destination.directory
            if destination.directory is not None
            else destination.creation
        )
        if entry is None:
            destination.close()
            raise ValueError("Download destination has no actual source")
        aliases = destination.refusal_aliases()

        async def execute(
            prepared: PreparedDownloadStart, current: StepKernelCtx
        ) -> JsonValue:
            return await self._execute_download(prepared, destination, current)

        return PreparedEffect(
            provider_input=command,
            _execute=execute,
            requirements=(
                _endpoint_requirement(
                    ctx.instance_id, command.url, PermissionLevel.READ
                ),
                destination.requirement,
            ),
            ownership=ctx.filesystem_ownership,
            refusal_aliases=aliases,
            _close=destination.close,
        )

    async def _prepare_cancel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        command = PreparedWebCancel(
            operation_id=OperationId(str(arguments.get("operation_id") or "")),
            resource_id=str(arguments.get("download_id") or ""),
            context_id=ctx.context_id,
            run_id=ctx.run_id,
        )
        record = require_run_owned_operations(ctx).handle_operation_record(
            command.operation_id
        )
        if (
            record is None
            or record.context_id != ctx.context_id
            or record.request.name != "web.download"
        ):
            raise PermissionError("Download operation belongs to another source")
        requirement = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                resource_kind="web_download",
                resource_identity=str(command.operation_id),
            ),
            level=PermissionLevel.READ_WRITE,
        )
        return PreparedEffect(
            provider_input=command,
            _execute=self._execute_cancel,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def _execute_cancel(
        self, command: PreparedWebCancel, ctx: StepKernelCtx
    ) -> JsonValue:
        if (command.context_id, command.run_id) != (ctx.context_id, ctx.run_id):
            raise PermissionError("Prepared cancellation belongs to another source")
        return _JSON_VALUE_ADAPTER.validate_python(
            await self.web_download_cancel(
                {
                    "operation_id": str(command.operation_id),
                    "download_id": command.resource_id,
                },
                ctx,
            )
        )

    async def web_download(
        self, args: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]:
        raise RuntimeError("Downloads execute only a prepared effect")

    async def open(
        self, args: dict[str, Any], ctx: StepKernelCtx
    ) -> WebDownloadTransfer:
        connect_id = str(args.get("connect_id") or "")
        resource = self._downloads.get(connect_id)
        if resource is None or not self._is_authorized_live_download_access(
            str(ctx.context_id), connect_id
        ):
            raise PermissionError(
                "Download reconnection requires its retained identity"
            )
        return resource

    async def _execute_download(
        self,
        command: PreparedDownloadStart,
        destination: DownloadDestination,
        ctx: StepKernelCtx,
    ) -> JsonValue:
        if (
            command.context_id,
            command.origin,
            command.operation_id,
        ) != (ctx.context_id, ctx.operation_origin, ctx.operation_id):
            raise PermissionError("Prepared download belongs to another source")
        network = _require_network_egress(ctx, operation="web.download")
        if not isinstance(network, NetworkPermissionBindingPort):
            raise TypeError("A download requires its actual rebindable network owner")
        return await self.start_download(
            command,
            destination,
            files=ctx,
            operations=require_run_owned_operations(ctx),
            network=network,
            instance_id=ctx.instance_id,
            run_id=ctx.run_id,
        )

    async def start_download(
        self,
        command: PreparedDownloadStart,
        destination: DownloadDestination,
        *,
        files: DownloadDestinationAuthority,
        operations: WebTransferHandlePort,
        network: NetworkPermissionBindingPort,
        instance_id: InstanceId,
        run_id: RunId | None,
    ) -> JsonValue:
        endpoint = _endpoint_requirement(instance_id, command.url, PermissionLevel.READ)
        grant = await operations.prepare_web_transfer_admission(
            directory=destination.requirement,
            endpoint=endpoint,
            bindings=boundary_bindings(),
            refusal_aliases=await destination.readmit(files),
        )
        resolved = _resolve_download(
            command.url,
            command.headers,
            filled=filled_arguments(),
            credentials=boundary_credentials(),
        )
        directory = await destination.acquire(files)
        download_id = secrets.token_hex(_REQUEST_ID_BYTES)
        operation_id = OperationId(f"handle:web:{command.context_id}:{download_id}")
        identity = WebDownloadIdentity(download_id=download_id, url=command.url)
        try:
            await operations.submit_handle_operation(
                HandleOperationSubmission(
                    operation_id=operation_id,
                    identity=identity,
                    operation="web.download",
                    timeout_seconds=command.timeout_seconds,
                    host_admission=grant.admission,
                )
            )
            job = operations.web_transfer_operation(operation_id, grant)
            egress = DownloadReadEgress(network.with_admission(job))
            deadline = LocalDeadline(
                asyncio.get_running_loop().time() + command.timeout_seconds
            )
            task = asyncio.create_task(
                _run_download(
                    url=command.url,
                    resolved=resolved,
                    directory=directory,
                    requested_filename=command.filename,
                    deadline=deadline,
                    max_bytes=command.max_bytes,
                    download_id=download_id,
                    egress=egress,
                    job=job,
                ),
                name=f"web-download-{download_id}",
            )
        except BaseException:
            directory.close()
            raise
        task.add_done_callback(lambda _finished: directory.close())
        resource = WebDownloadTransfer(
            operation_id=operation_id,
            download_id=download_id,
            url=command.url,
            task=task,
        )
        self._downloads[download_id] = resource
        self._download_owners[download_id] = str(command.context_id)
        self._completions.register_context_work(
            operation_id,
            run_id=run_id,
            context_id=command.context_id,
            close=resource.close,
        )
        task.add_done_callback(
            lambda future: self._schedule_download_completion(
                future,
                run_id=run_id,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                context_id=command.context_id,
            )
        )
        return {
            "operation_id": str(operation_id),
            "download_id": download_id,
            "url": command.url,
        }

    async def _resolve_identity_resource(
        self,
        ctx: StepKernelCtx,
        *,
        download_id: str,
    ) -> WebDownloadTransfer:
        resource = await self.open({"connect_id": download_id}, ctx)
        if not isinstance(resource, WebDownloadTransfer):
            raise RuntimeError(
                "WebDownloadDriver._resolve_identity_resource: expected WebDownloadTransfer"
            )
        return resource

    async def read(
        self,
        resource: WebDownloadTransfer,
        args: dict[str, Any],
        ctx: StepKernelCtx,
    ) -> object:
        mode = str(args.get("mode") or "metadata")
        if mode != "metadata":
            raise OperationRefused(
                "web.download read: only mode='metadata' is supported.",
                details={"mode": mode, "download_id": resource.download_id},
            )
        return {
            "operation_id": str(resource.operation_id),
            "download_id": resource.download_id,
            "url": resource.url,
            "done": resource._task.done(),
        }

    async def open_context(self, context_id: ContextId) -> None:
        await self._completions.open_context(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        await self._completions.release_context(context_id)
        # A released Job's transfer will never commit a completion, so the
        # `finally` that ordinarily forgets it will never run either. Forget
        # it here instead: a departed Job owns no reachable live download.
        for download_id, owner_context_id in tuple(self._download_owners.items()):
            if owner_context_id == str(context_id):
                self._finish_download_tracking(download_id=download_id)

    async def shutdown(self) -> None:
        """End every transfer this provider still holds.

        A Job release is bounded by the Host's cleanup budget, so it can stop
        before it reaches this provider. The owner's shutdown is the last point
        that still holds those transfers; it ends them here and returns only
        after each one's cleanup.
        """

        await self._completions.shutdown()
        self._downloads.clear()
        self._download_owners.clear()

    def _schedule_download_completion(
        self,
        future: asyncio.Future[_WebDownloadResult],
        *,
        run_id: RunId | None,
        operations: WebTransferHandlePort,
        operation_id: OperationId,
        identity: WebDownloadIdentity,
        context_id: ContextId,
    ) -> None:
        self._completions.schedule(
            operation_id,
            lambda: self._complete_download_operation_and_cleanup(
                future,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
            ),
            run_id=run_id,
            context_id=context_id,
            settlement=CompletionSettlement(
                operations=operations,
                identity=identity,
                operation="web.download",
            ),
        )

    async def _complete_download_operation_and_cleanup(
        self,
        future: asyncio.Future[_WebDownloadResult],
        *,
        operations: WebTransferHandlePort,
        operation_id: OperationId,
        identity: WebDownloadIdentity,
    ) -> None:
        try:
            await self._complete_download_operation(
                future,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
            )
        finally:
            self._finish_download_tracking(download_id=identity.download_id)

    def _finish_download_tracking(self, *, download_id: str) -> None:
        self._downloads.pop(download_id, None)
        self._download_owners.pop(download_id, None)

    @staticmethod
    async def _complete_download_operation(
        future: asyncio.Future[_WebDownloadResult],
        *,
        operations: WebTransferHandlePort,
        operation_id: OperationId,
        identity: WebDownloadIdentity,
    ) -> None:
        try:
            result = await await_operation_outcome(future)
        except HandleOperationCancelled:
            error_summary = f"Web download {identity.download_id!r} was cancelled"
            status = OperationOutcome.CANCELLED
            category = SyscallErrorCategory.EXTERNAL
            code = "web_download_cancelled"
        except TimeoutError:
            error_summary = f"Web download {identity.download_id!r} ran out of time"
            status = OperationOutcome.TIMED_OUT
            category = SyscallErrorCategory.TIMEOUT
            code = "web_download_timed_out"
        except NetworkEgressDenied as denied:
            policy_error = (
                None
                if denied.refusal is None
                else permission_failure(
                    denied.refusal.to_exception(), operation_id=operation_id
                )
            )
            error = (
                policy_error
                if policy_error is not None
                else SyscallError(
                    category=SyscallErrorCategory.POLICY,
                    code=SyscallErrorCode("network_permission_denied"),
                    developer=DeveloperDiagnostic(summary=str(denied)),
                    agent_sentence=str(denied),
                    details={},
                )
            )
            await operations.complete_handle_operation(
                HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation="web.download",
                    status=OperationOutcome.FAILED,
                    error=error,
                )
            )
            return
        except (
            PermissionDeniedError,
            PermissionUnavailableError,
            PermissionRequiredError,
        ) as failure:
            policy_error = permission_failure(failure, operation_id=operation_id)
            if policy_error is None:
                raise ValueError(
                    "A canonical download refusal did not normalize"
                ) from failure
            await operations.complete_handle_operation(
                HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation="web.download",
                    status=OperationOutcome.FAILED,
                    error=policy_error,
                )
            )
            return
        except Exception as exception:
            error_summary = (
                f"Web download {identity.download_id!r} failed: "
                f"{type(exception).__name__}: {exception}"
            )
            status = OperationOutcome.FAILED
            category = SyscallErrorCategory.EXTERNAL
            code = "web_download_failed"
        else:
            if result.error is None and result.file is not None:
                await operations.complete_handle_operation(
                    HandleCompletionWithResult(
                        operation_id=operation_id,
                        identity=identity,
                        operation="web.download",
                        status=OperationOutcome.SUCCEEDED,
                        result=SyscallResult(
                            value=result.file.path,
                        ),
                    )
                )
                return
            error_summary = result.error or (
                "Web download produced no file; "
                f"download_id={identity.download_id!r} url={identity.url!r}"
            )
            status = OperationOutcome.FAILED
            category = SyscallErrorCategory.EXTERNAL
            code = "web_download_failed"
        await operations.complete_handle_operation(
            HandleCompletionWithError(
                operation_id=operation_id,
                identity=identity,
                operation="web.download",
                status=status,
                error=SyscallError(
                    category=category,
                    code=SyscallErrorCode(code),
                    developer=DeveloperDiagnostic(summary=error_summary),
                    agent_sentence=stated_text_sentence(
                        None,
                        error_summary,
                        FailureClause.DID_NOT_COMPLETE,
                        subject="This call",
                    ),
                    details={"download_id": identity.download_id, "url": identity.url},
                ),
            )
        )

    async def web_download_cancel(
        self,
        data: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        """Cancel the current task's running web-download Operation."""
        operation_id = OperationId(str(data.get("operation_id") or ""))
        download_id = str(data.get("download_id") or "")
        if not operation_id or not download_id:
            raise OperationRefused(
                "web.download_cancel: it needs the download to cancel.",
                details={
                    "operation_id": str(operation_id),
                    "download_id": download_id,
                },
            )
        current_run_id = str(ctx.run_id or "")
        if not current_run_id:
            raise ValueError("web.download_cancel: run_id is required")
        operations = require_run_owned_operations(ctx)
        record = operations.handle_operation_record(operation_id)
        current_context_id = str(ctx.context_id or "")
        if (
            record is None
            or str(record.context_id) != current_context_id
            or str(record.request.name) != "web.download"
        ):
            raise RuntimeError(
                "WebDownloadDriver.web_download_cancel: operation access denied; "
                f"operation_id={operation_id!r} context_id={current_context_id!r}"
            )
        try:
            return await self.cancel_download(record, download_id)
        except PermissionError as refusal:
            raise RuntimeError(str(refusal)) from refusal

    async def cancel_download(
        self, record: OperationRecord, download_id: str
    ) -> dict[str, object]:
        arguments = record.request.arguments
        if not isinstance(arguments, dict):
            raise ValueError(
                "web.download_cancel: recorded arguments must be an object"
            )
        identity = WebDownloadIdentity.model_validate(arguments.get("identity"))
        if identity.download_id != download_id:
            raise PermissionError(
                "The requested download differs from its recorded Handle"
            )
        if record.outcome is not None:
            return {"ok": True, "cancelled": False, "download_id": download_id}
        if not self._is_authorized_live_download_access(
            str(record.context_id), download_id
        ):
            raise PermissionError("The download is outside this live driver")
        resource = self._downloads.get(download_id)
        if resource is None:
            return {"ok": True, "cancelled": False, "download_id": download_id}
        await resource.close()
        return {"ok": True, "cancelled": True, "download_id": download_id}


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _mapping_value(value: object, key: str) -> object | None:
    if not isinstance(value, dict):
        return None
    for item_key, item_value in value.items():
        if str(item_key) == key:
            return item_value
    return None


def _require_network_egress(ctx: StepKernelCtx, *, operation: str) -> NetworkEgressPort:
    egress = ctx.network_egress
    if egress is None:
        raise RuntimeError(
            f"{operation}: Host network egress is not bound to the Step context; "
            f"run_id={ctx.run_id!r} step_id={ctx.step_id!r}"
        )
    return egress


@dataclass(frozen=True)
class _ResolvedDownload:
    """A download's URL and headers with every reference resolved."""

    url: str = field(repr=False)
    headers: dict[str, str] = field(repr=False)
    mask: SecretMask = field(repr=False)


def _json_arguments(arguments: object) -> JsonObject:
    """Syscall arguments as the JSON object the bus delivered."""

    validated = _JSON_VALUE_ADAPTER.validate_python(arguments)
    if not isinstance(validated, dict):
        raise TypeError("web: syscall arguments must be a JSON object")
    return validated


def _resolve_download(
    url: str,
    headers_raw: object,
    *,
    filled: JsonObject | None,
    credentials: tuple[str, ...],
) -> _ResolvedDownload:
    """The download's URL and headers as sent: the filled copy when there is one."""

    source_url = url
    source_headers: object = headers_raw
    if filled is not None:
        source_url = str(filled.get("url") or "").strip()
        source_headers = filled.get("headers")
    if source_headers is None:
        source_headers = {}
    if not isinstance(source_headers, dict):
        raise ValueError("web.download: headers must be a dict")
    headers_json = _json_arguments(source_headers)
    return _ResolvedDownload(
        url=source_url,
        headers={str(key): str(value) for key, value in headers_json.items()},
        mask=secret_mask(
            credentials, derived=userinfo_basic_credential(url, source_url)
        ),
    )


async def _run_download(
    *,
    url: str,
    resolved: _ResolvedDownload,
    directory: DownloadDirectory,
    requested_filename: str | None,
    deadline: LocalDeadline,
    max_bytes: int | None,
    download_id: str,
    egress: NetworkEgressPort,
    job: WebTransferOperationPort,
) -> _WebDownloadResult:
    """Own the retained destination until this admitted native effect ends."""
    timeout_s = deadline.remaining_seconds(asyncio.get_running_loop().time())
    try:
        async with asyncio.timeout_at(deadline.monotonic_at):
            result = await _download_to_file(
                url=url,
                resolved=resolved,
                directory=directory,
                requested_filename=requested_filename,
                timeout_s=timeout_s,
                max_bytes=max_bytes,
                download_id=download_id,
                egress=egress,
                job=job,
            )
        return _WebDownloadResult(
            file=DownloadedFile(
                path=str(result.target_path),
                url=url,
                filename=result.target_path.name,
                content_type=result.content_type,
                size_bytes=result.size_bytes,
                sha256=result.sha256,
            )
        )
    except (
        PermissionDeniedError,
        PermissionUnavailableError,
        PermissionRequiredError,
        NetworkEgressDenied,
    ):
        raise
    except TimeoutError:
        raise
    except httpx.TimeoutException:
        return _WebDownloadResult(
            error=f"web.download timed out: url={url!r}, download_id={download_id!r}, timeout={timeout_s}, content_type='application/octet-stream', bytes_written=0"
        )
    except Exception as exc:
        return _WebDownloadResult(
            error=f"web.download failed: url={url!r}, download_id={download_id!r}, target_path='', content_type='application/octet-stream', bytes_written=0, reason={type(exc).__name__}: {resolved.mask.text(str(exc))}"
        )
    finally:
        directory.close()


async def _download_to_file(
    *,
    url: str,
    resolved: _ResolvedDownload,
    directory: DownloadDirectory,
    requested_filename: str | None,
    timeout_s: float,
    max_bytes: int | None,
    download_id: str,
    egress: NetworkEgressPort,
    job: WebTransferOperationPort,
) -> _DownloadWriteResult:
    bytes_written = 0
    digest = hashlib.sha256()
    async with httpx.AsyncClient(
        transport=EgressAsyncTransport(egress),
        timeout=timeout_s,
        follow_redirects=True,
        event_hooks={
            "request": [
                credential_redirect_guard(
                    url=resolved.url, headers=resolved.headers, mask=resolved.mask
                )
            ]
        },
    ) as client:
        async with client.stream(
            "GET", resolved.url, headers=resolved.headers
        ) as response:
            response.raise_for_status()
            filename = filename_from_response(
                url, response, requested_filename, mask=resolved.mask
            )
            destination = await directory.reserve(filename, job)
            try:
                stage = await destination.stage(download_id, job)
                try:
                    writer = MaskedFileWriter(stage.stream, resolved.mask)
                    async for chunk in response.aiter_bytes():
                        bytes_written += len(chunk)
                        if max_bytes is not None and bytes_written > max_bytes:
                            raise OperationRefused(
                                "web.download: the response is larger than "
                                "max_bytes, so the download was stopped.",
                                details={
                                    "url": url,
                                    "download_id": download_id,
                                    "max_bytes": max_bytes,
                                    "bytes_written": bytes_written,
                                },
                            )
                        digest.update(chunk)
                        # A later explicit none is observed before every byte mutation.
                        await stage.authorize_write()
                        writer.write(chunk)
                    await stage.authorize_write()
                    writer.finish()
                    await stage.commit(job)
                    return _DownloadWriteResult(
                        target_path=destination.path,
                        content_type=response_content_type(response),
                        size_bytes=bytes_written,
                        sha256=digest.hexdigest(),
                    )
                finally:
                    stage.close()
            finally:
                destination.close()


async def _search_selected_route(
    clients: WebClients,
    query: str,
    num: int,
    provider_config: SearchProviderConfig,
    egress: HostConfiguredEgressFactory,
    operation_deadline: LocalDeadline | None = None,
) -> tuple[WebSearchItem, ...]:
    """Ask the one selected route, retrying a transport error on that route."""

    used_credentials: list[str] = []
    for attempt in range(1, _SEARCH_MAX_ATTEMPTS + 1):
        try:
            attempt_config = provider_config
            if provider_config.resolve_api_key is not None:
                api_key = await provider_config.resolve_api_key()
                if api_key not in used_credentials:
                    used_credentials.append(api_key)
                attempt_config = replace(provider_config, api_key=api_key)
            if operation_deadline is None:
                items = await _search_provider(
                    clients, query, num, attempt_config, egress
                )
            else:
                items = await _search_provider(
                    clients,
                    query,
                    num,
                    attempt_config,
                    egress,
                    operation_deadline=operation_deadline,
                )
        except SecretMaskedError as failure:
            cause = failure.error
            if not isinstance(cause, httpx.HTTPError):
                raise
            if attempt < _SEARCH_MAX_ATTEMPTS:
                continue
            raise _search_transport_error(
                cause,
                attempt_config,
                attempts=attempt,
                mask=secret_mask((*used_credentials, *failure.mask.forms)),
            ) from None
        except httpx.HTTPError as exc:
            if attempt < _SEARCH_MAX_ATTEMPTS:
                continue
            raise _search_transport_error(
                exc,
                attempt_config,
                attempts=attempt,
                mask=secret_mask(used_credentials),
            ) from None
        except WebSearchProviderError as failure:
            if not used_credentials:
                raise
            raise WebSearchProviderError(
                provider=failure.provider,
                message=str(failure),
                retryable=failure.retryable,
                status_code=failure.status_code,
                upstream_error=failure.upstream_error,
                answer_text=failure.answer_text,
                attempts=failure.attempts,
                mask=secret_mask(used_credentials),
            ) from None
        except (
            PermissionDeniedError,
            PermissionRequiredError,
            PermissionUnavailableError,
        ):
            raise
        except TimeoutError as failure:
            if not used_credentials:
                raise
            raise TimeoutError(
                secret_mask(used_credentials).text(str(failure))
            ) from None
        except Exception as failure:
            if not used_credentials:
                raise
            raise SecretMaskedError(failure, secret_mask(used_credentials)) from None
        else:
            mask = secret_mask(used_credentials)
            return tuple(
                item.model_copy(
                    update={
                        "title": mask.text(item.title),
                        "url": mask.text(item.url),
                        "snippet": None
                        if item.snippet is None
                        else mask.text(item.snippet),
                    }
                )
                for item in items
            )
    raise ValueError(
        "web.search: the retry bound admits no attempt; "
        f"max_attempts={_SEARCH_MAX_ATTEMPTS}"
    )


def _search_transport_error(
    failure: httpx.HTTPError,
    provider_config: SearchProviderConfig,
    *,
    attempts: int,
    mask: SecretMask | None = None,
) -> WebSearchProviderError:
    stated = upstream_error_text(
        body=None,
        text=str(failure),
        error_type=type(failure).__name__,
        credentials=(
            *_route_credentials(provider_config),
            *(() if mask is None else mask.forms),
        ),
    )
    kind = (
        "timed out"
        if isinstance(failure, httpx.TimeoutException)
        else "could not be reached"
    )
    return WebSearchProviderError(
        provider=provider_config.provider,
        retryable=True,
        upstream_error=stated,
        attempts=attempts,
        message=(
            f"web.search: the {provider_config.provider.value} route {kind} on each of "
            f"{attempts} attempts: {stated.message}"
        ),
        mask=mask,
    )


def _route_credentials(
    provider_config: SearchProviderConfig,
) -> tuple[str | None, ...]:
    model_config = provider_config.model_config
    return (
        provider_config.api_key,
        model_config.api_key if isinstance(model_config, ProviderModelConfig) else None,
    )


async def _search_provider(
    clients: WebClients,
    query: str,
    num: int,
    provider_config: SearchProviderConfig,
    egress: HostConfiguredEgressFactory,
    *,
    operation_deadline: LocalDeadline | None = None,
) -> list[WebSearchItem]:
    if provider_config.provider is WebSearchProvider.TAVILY:
        return await _search_tavily(
            clients, query, num, provider_config.api_key, egress
        )
    if provider_config.provider is WebSearchProvider.BRAVE:
        return await _search_brave(clients, query, num, provider_config.api_key, egress)
    if provider_config.provider is WebSearchProvider.SERPAPI:
        return await _search_serpapi(
            clients, query, num, provider_config.api_key, egress
        )
    if provider_config.provider is WebSearchProvider.JINA:
        return await _search_jina(clients, query, num, provider_config.api_key, egress)
    if provider_config.provider is WebSearchProvider.PROVIDER:
        return await _search_active_provider(
            clients,
            query,
            num,
            provider_config,
            egress,
            operation_deadline=operation_deadline,
        )
    raise ValueError(f"web.search: unsupported provider {provider_config.provider!r}")


async def _search_active_provider(
    clients: WebClients,
    query: str,
    num: int,
    provider_config: SearchProviderConfig,
    egress: HostConfiguredEgressFactory,
    *,
    operation_deadline: LocalDeadline | None = None,
) -> list[WebSearchItem]:
    try:
        if provider_config.prepared_port is not None:
            rows = await provider_config.prepared_port.invoke(
                query, num, operation_deadline
            )
        else:
            executor = provider_config.executor
            if executor is None:
                raise ValueError(
                    "web.search: provider server-side search has no executor"
                )
            configured_auth_file = (
                None
                if provider_config.model_config is None
                else provider_config.model_config.args.get("auth_file")
            )
            rows = await executor(
                ProviderSearchRequest(
                    query=query,
                    num_results=num,
                    egress=egress,
                    model=(
                        ""
                        if provider_config.model_config is None
                        else provider_config.model_config.model_name
                    ),
                    api_base=(
                        None
                        if provider_config.model_config is None
                        else provider_config.model_config.api_base
                    ),
                    api_key=(
                        None
                        if provider_config.model_config is None
                        else provider_config.model_config.api_key
                    ),
                    deadline=operation_deadline,
                    auth_file=(
                        Path(configured_auth_file.strip()).expanduser()
                        if isinstance(configured_auth_file, str)
                        and configured_auth_file.strip()
                        else None
                    ),
                )
            )
    except SecretMaskedError as failure:
        if isinstance(failure.error, ProviderSearchError):
            raise WebSearchProviderError.from_provider_error(
                failure.error, mask=failure.mask
            ) from None
        if isinstance(failure.error, TimeoutError):
            raise TimeoutError(str(failure)) from None
        raise
    except ProviderSearchError as exc:
        raise WebSearchProviderError.from_provider_error(exc) from exc
    results = _provider_rows_to_results(rows, num)
    if not results:
        raise WebSearchProviderError(
            provider=WebSearchProvider.PROVIDER,
            message=(
                "web.search: provider server-side search returned no citations; "
                "the route did not provide a searched answer"
            ),
            retryable=True,
        )
    return results


@dataclass(frozen=True)
class PreparedWebSearch:
    """One search whose route the submitting Step has already resolved."""

    query: str
    num_results: int
    provider: SearchProviderConfig
    host_admission: SearchAdmission


class _PreparedSearchStartInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    query: str = Field(min_length=1)
    num_results: int
    timeout_seconds: float = Field(gt=0)
    provider: WebSearchProvider
    host_admission: SearchAdmission


class _PreparedSearchCancelInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId = Field(min_length=1)
    search_id: str = Field(min_length=1)


class WebSearchDriver:
    """Runs each ``web.search`` as a background task on the shared Handle path.

    Settings and the provider capability are resolved in the submitting Step.
    Each attempt acquires credentials through its admitted native Operation; submission,
    completion, cancellation and Job release are the shared async Handle
    mechanisms. The search's one deadline bounds the selected route.
    """

    def __init__(
        self,
        *,
        host_egress: HostConfiguredEgressFactory,
        settings: WebSearchSettingsView | None = None,
        settings_resolver: Callable[[StepKernelCtx], Awaitable[WebSearchSettingsView]]
        | None = None,
    ) -> None:
        self._host_egress = host_egress
        self._clients = WebClients()
        self._settings = (
            settings if settings is not None else default_web_search_settings()
        )
        self._settings_resolver = settings_resolver
        self._completions = HandleCompletionTasks()
        self._searches: dict[OperationId, asyncio.Task[WebSearchResultsView]] = {}

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                WEB_SEARCH_START,
                cls.web_search_start,
                module="web",
                ceiling=SyscallCeiling.LOCAL,
                prepare=KernelPreparationBinding(cls._prepare_start, owner_type=cls),
            ),
            kernel_op(
                WEB_SEARCH_CANCEL,
                cls.web_search_cancel,
                module="web",
                prepare=KernelPreparationBinding(cls._prepare_cancel, owner_type=cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def open_context(self, context_id: ContextId) -> None:
        await self._completions.open_context(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        await self._completions.release_context(context_id)

    async def shutdown(self) -> None:
        await self._completions.shutdown()

    async def prepare(
        self, search_args: WebSearchArgs, ctx: StepKernelCtx
    ) -> PreparedWebSearch:
        effective_settings = self._settings
        if self._settings_resolver is not None:
            effective_settings = await self._settings_resolver(ctx)
        if effective_settings.providers:
            selected = effective_settings.providers[0]
            operations = require_run_owned_operations(ctx)
            service = await operations.prepare_search_service(selected)
            if service.provider is not selected:
                raise PermissionError(
                    "Search preparation changed its selected provider"
                )
            return PreparedWebSearch(
                query=search_args.query,
                num_results=search_args.num_results,
                provider=SearchProviderConfig(provider=selected),
                host_admission=service,
            )
        selected_model = ctx.active_model_metadata
        if selected_model is None:
            raise ValueError("web.search: no actual selected model is bound")
        port = await require_run_owned_operations(ctx).prepare_provider_search(
            selected_model, self._host_egress
        )
        return PreparedWebSearch(
            query=search_args.query,
            num_results=search_args.num_results,
            provider=SearchProviderConfig(
                provider=WebSearchProvider.PROVIDER, prepared_port=port
            ),
            host_admission=port.host_admission,
        )

    async def run(
        self, prepared: PreparedWebSearch, *, deadline: LocalDeadline
    ) -> WebSearchResultsView:
        """Search under one absolute deadline; expiry raises ``TimeoutError``."""
        async with asyncio.timeout_at(deadline.monotonic_at):
            results = await _search_selected_route(
                self._clients,
                prepared.query,
                prepared.num_results,
                prepared.provider,
                self._host_egress,
                operation_deadline=deadline,
            )
        return WebSearchResultsView(query=prepared.query, results=list(results))

    async def _prepare_start(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        search_args = WebSearchArgs.from_dict(arguments)
        timeout_seconds = admit_duration_seconds(
            arguments.get("timeout"), parameter="timeout"
        )
        prepared = await self.prepare(search_args, ctx)
        admission = prepared.host_admission
        provider_input = _PreparedSearchStartInput(
            query=prepared.query,
            num_results=prepared.num_results,
            timeout_seconds=timeout_seconds,
            provider=prepared.provider.provider,
            host_admission=admission,
        )
        requirements = (
            PermissionRequirement(object=admission.service, level=PermissionLevel.READ),
            *(
                PermissionRequirement(
                    object=secret_binding_object(
                        admission.service.instance_id, binding
                    ),
                    level=PermissionLevel.READ,
                )
                for binding in admission.bindings
            ),
        )
        disclosure = (
            PermissionDisclosureContext(
                kind=PermissionDisclosure.MODEL_CONFIGURATION,
                model_id=admission.model_id,
            )
            if isinstance(admission, ModelSearchAdmission)
            else PUBLIC_PERMISSION_DISCLOSURE
        )

        async def execute(
            value: _PreparedSearchStartInput, current: StepKernelCtx
        ) -> JsonObject:
            selected = replace(
                prepared,
                query=value.query,
                num_results=value.num_results,
                host_admission=value.host_admission,
            )
            return await self._start_prepared(selected, value.timeout_seconds, current)

        return PreparedEffect(
            provider_input=provider_input,
            _execute=execute,
            requirements=requirements,
            disclosure=disclosure,
        )

    async def web_search_start(
        self, arguments: dict[str, object], ctx: StepKernelCtx
    ) -> JsonObject:
        prepared = await self._prepare_start(_json_arguments(arguments), ctx)
        try:
            await ctx.require_permissions(
                prepared.requirements,
                ownership=prepared.ownership,
                disclosure=prepared.disclosure,
                reason="Start the exact prepared search service",
            )
            result = await prepared.invoke(ctx)
            if not isinstance(result, dict):
                raise TypeError("Prepared search start must return a JSON object")
            return result
        finally:
            prepared.close()

    async def _start_prepared(
        self,
        prepared: PreparedWebSearch,
        timeout_seconds: float,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        context_id = ContextId(str(ctx.context_id))
        search_id = secrets.token_hex(_SEARCH_ID_BYTES)
        operation_id = OperationId(f"handle:web-search:{context_id}:{search_id}")
        identity = WebSearchIdentity(search_id=search_id, query=prepared.query)
        operations = require_run_owned_operations(ctx)
        if (
            not isinstance(prepared.host_admission, ConfiguredSearchAdmission)
            and prepared.provider.prepared_port is None
        ):
            raise ValueError("Model search requires its prepared provider port")
        await operations.submit_search_handle(
            HandleOperationSubmission(
                operation_id=operation_id,
                identity=identity,
                operation=_WEB_SEARCH_OPERATION,
                timeout_seconds=timeout_seconds,
            ),
            prepared.host_admission,
        )
        if isinstance(prepared.host_admission, ConfiguredSearchAdmission):
            admission = prepared.host_admission

            async def resolve_api_key() -> str:
                resolver = await operations.materialize_search_handle(operation_id)
                value = resolver.resolve(str(admission.bindings[0].name))
                if not value:
                    raise ValueError("The admitted search credential is unavailable")
                return value

            bound_provider = replace(prepared.provider, resolve_api_key=resolve_api_key)
        else:
            port = prepared.provider.prepared_port
            if port is None:
                raise ValueError("Model search requires its prepared provider port")
            bound_provider = replace(
                prepared.provider, prepared_port=port.bind(operation_id)
            )
        bound_search = replace(prepared, provider=bound_provider)
        deadline = LocalDeadline(asyncio.get_running_loop().time() + timeout_seconds)
        task = asyncio.create_task(
            self.run(bound_search, deadline=deadline), name=f"web-search-{search_id}"
        )
        self._searches[operation_id] = task

        async def close() -> None:
            await self._stop(operation_id)

        # The Handle's own `cancel()` and a Job release stop the search the
        # same way, so releasing a Job reuses the one closer.
        self._completions.register_context_work(
            operation_id, run_id=ctx.run_id, context_id=context_id, close=close
        )
        task.add_done_callback(
            lambda finished: self._on_search_finished(
                finished,
                run_id=ctx.run_id,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                context_id=context_id,
                timeout_seconds=timeout_seconds,
            )
        )
        return {
            "operation_id": str(operation_id),
            "search_id": search_id,
            "query": prepared.query,
        }

    def _search_record(
        self, value: _PreparedSearchCancelInput, ctx: StepKernelCtx
    ) -> OperationRecord:
        record = require_run_owned_operations(ctx).handle_operation_record(
            value.operation_id
        )
        if (
            record is None
            or str(record.context_id) != str(ctx.context_id)
            or str(record.run_id) != str(ctx.run_id)
            or str(record.request.name) != _WEB_SEARCH_OPERATION
        ):
            raise RuntimeError(
                "Search cancellation requires its exact owning operation"
            )
        arguments = record.request.arguments
        if not isinstance(arguments, dict):
            raise ValueError("Search operation must retain its canonical identity")
        identity = WebSearchIdentity.model_validate(arguments.get("identity"))
        if identity.search_id != value.search_id:
            raise RuntimeError(
                "Search cancellation identity differs from its operation"
            )
        return record

    async def _prepare_cancel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        value = _PreparedSearchCancelInput.model_validate(arguments)
        context_read = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=ctx.instance_id, context_id=ContextId(str(ctx.context_id))
            ),
            level=PermissionLevel.READ,
        )
        await ctx.require_permissions(
            (context_read,),
            ownership=(context_read,),
            reason="Read the current Context's canonical search operation",
        )
        record = self._search_record(value, ctx)
        operation = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=record.context_id,
                resource_kind="operation",
                resource_identity=str(record.operation_id),
            ),
            level=PermissionLevel.READ_WRITE,
        )
        requirements = (context_read, operation)
        return PreparedEffect(
            provider_input=value,
            _execute=self._cancel_prepared,
            requirements=requirements,
            ownership=requirements,
        )

    async def _cancel_prepared(
        self, value: _PreparedSearchCancelInput, ctx: StepKernelCtx
    ) -> JsonObject:
        record = self._search_record(value, ctx)
        if record.result is not None or record.error is not None:
            return {"ok": True, "cancelled": False, "search_id": value.search_id}
        cancelled = await self._stop(value.operation_id)
        return {"ok": True, "cancelled": cancelled, "search_id": value.search_id}

    async def web_search_cancel(
        self, data: dict[str, object], ctx: StepKernelCtx
    ) -> JsonObject:
        prepared = await self._prepare_cancel(_json_arguments(data), ctx)
        try:
            await ctx.require_permissions(
                prepared.requirements,
                ownership=prepared.ownership,
                disclosure=prepared.disclosure,
                reason="Cancel the exact owned search operation",
            )
            result = await prepared.invoke(ctx)
            if not isinstance(result, dict):
                raise TypeError(
                    "Prepared search cancellation must return a JSON object"
                )
            return result
        finally:
            prepared.close()

    async def _stop(self, operation_id: OperationId) -> bool:
        task = self._searches.get(operation_id)
        if task is None or task.done():
            return False
        task.cancel()
        await asyncio.wait({task})
        return task.cancelled()

    def _on_search_finished(
        self,
        finished: asyncio.Task[WebSearchResultsView],
        *,
        run_id: RunId,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: WebSearchIdentity,
        context_id: ContextId,
        timeout_seconds: float,
    ) -> None:
        self._searches.pop(operation_id, None)
        # A search that failed after its Job was released has nobody to commit
        # to; retrieving the error keeps it from surfacing as an unretrieved
        # task exception long after the run that made it.
        if not finished.cancelled():
            finished.exception()
        self._completions.schedule(
            operation_id,
            lambda: self._complete(
                finished,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                timeout_seconds=timeout_seconds,
            ),
            run_id=run_id,
            context_id=context_id,
            settlement=CompletionSettlement(
                operations=operations,
                identity=identity,
                operation=_WEB_SEARCH_OPERATION,
            ),
        )

    @staticmethod
    async def _complete(
        finished: asyncio.Task[WebSearchResultsView],
        *,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: WebSearchIdentity,
        timeout_seconds: float,
    ) -> None:
        try:
            results = await await_operation_outcome(finished)
        except HandleOperationCancelled:
            status = OperationOutcome.CANCELLED
            error = _search_error(
                SyscallErrorCategory.EXTERNAL,
                "web_search_cancelled",
                "web.search was cancelled",
                identity,
            )
        except TimeoutError:
            status = OperationOutcome.TIMED_OUT
            error = _search_error(
                SyscallErrorCategory.TIMEOUT,
                "web_search_timed_out",
                f"web.search ran out of time after {timeout_seconds:g} seconds",
                identity,
                {"timeout_seconds": timeout_seconds},
            )
        except WebSearchProviderError as failure:
            status = OperationOutcome.FAILED
            error = _search_error(
                SyscallErrorCategory.EXTERNAL,
                "web_search_failed",
                str(failure),
                identity,
                failure.details(),
            )
        except (
            PermissionDeniedError,
            PermissionRequiredError,
            PermissionUnavailableError,
        ) as failure:
            status = OperationOutcome.FAILED
            policy_error = permission_failure(failure, operation_id=operation_id)
            if policy_error is None:
                raise RuntimeError(
                    "A permission refusal has no policy projection"
                ) from failure
            error = policy_error
        except Exception as failure:
            status = OperationOutcome.FAILED
            error = _search_error(
                SyscallErrorCategory.EXTERNAL,
                "web_search_failed",
                f"web.search failed: {type(failure).__name__}: {failure}",
                identity,
            )
        else:
            await operations.complete_handle_operation(
                HandleCompletionWithResult(
                    operation_id=operation_id,
                    identity=identity,
                    operation=_WEB_SEARCH_OPERATION,
                    status=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value=results.model_dump(mode="json")),
                )
            )
            return
        await operations.complete_handle_operation(
            HandleCompletionWithError(
                operation_id=operation_id,
                identity=identity,
                operation=_WEB_SEARCH_OPERATION,
                status=status,
                error=error,
            )
        )


def _search_error(
    category: SyscallErrorCategory,
    code: str,
    summary: str,
    identity: WebSearchIdentity,
    stated: JsonObject | None = None,
) -> SyscallError:
    return SyscallError(
        category=category,
        code=SyscallErrorCode(code),
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This call"
        ),
        details={
            "search_id": identity.search_id,
            "query": identity.query,
            **(stated or {}),
        },
    )


def _stated_status_error(
    exc: httpx.HTTPStatusError, *, api_key: str
) -> UpstreamErrorText:
    """What a keyed backend answered a refused request with."""

    response = exc.response
    try:
        body = error_body(response.json())
    except ValueError:
        body = None
    return upstream_error_text(
        body=body,
        text=response.text,
        error_type=type(exc).__name__,
        credentials=(api_key,),
        status=response.status_code,
    )


def _search_jina_status_error(
    *, query: str, num: int, exc: httpx.HTTPStatusError, api_key: str
) -> WebSearchProviderError:
    status_code = exc.response.status_code
    stated = _stated_status_error(exc, api_key=api_key)
    if status_code == 402:
        return WebSearchProviderError(
            provider=WebSearchProvider.JINA,
            retryable=True,
            status_code=status_code,
            upstream_error=stated,
            message=(
                "web.search: Jina search quota is exhausted with HTTP 402. "
                f"query={query!r}, num_results={num}, response={stated.message!r}. "
                "web.search through Jina fails until the account is recharged; "
                "already-known URLs, direct source sites and non-Jina tools do not "
                "depend on it."
            ),
        )
    if status_code == 422:
        return WebSearchProviderError(
            provider=WebSearchProvider.JINA,
            retryable=False,
            status_code=status_code,
            upstream_error=stated,
            message=(
                "web.search: Jina rejected the query with HTTP 422. "
                f"query={query!r}, num_results={num}, response={stated.message!r}. "
                "Use simpler natural-language queries; split boolean OR expressions "
                "or heavily quoted phrases into multiple web.search calls."
            ),
        )
    return WebSearchProviderError(
        provider=WebSearchProvider.JINA,
        retryable=_is_retryable_search_status(status_code),
        status_code=status_code,
        upstream_error=stated,
        message=(
            "web.search: Jina request failed. "
            f"query={query!r}, num_results={num}, status_code={status_code}, "
            f"response={stated.message!r}"
        ),
    )


# Attempts one selected search route gets for a transport error.
_SEARCH_MAX_ATTEMPTS = 3


def _is_retryable_search_status(status_code: int) -> bool:
    return status_code in {401, 402, 403, 429, 432, 433} or status_code >= 500


def _search_status_error(
    *,
    provider: WebSearchProvider,
    query: str,
    num: int,
    exc: httpx.HTTPStatusError,
    api_key: str,
) -> WebSearchProviderError:
    status_code = exc.response.status_code
    stated = _stated_status_error(exc, api_key=api_key)
    return WebSearchProviderError(
        provider=provider,
        retryable=_is_retryable_search_status(status_code),
        status_code=status_code,
        upstream_error=stated,
        message=(
            f"web.search: {provider.value} request failed. "
            f"query={query!r}, num_results={num}, status_code={status_code}, "
            f"response={stated.message!r}"
        ),
    )


async def _search_tavily(
    clients: WebClients,
    query: str,
    num: int,
    api_key: str,
    egress: HostConfiguredEgressFactory,
) -> list[WebSearchItem]:
    endpoint = web_search_endpoint(WebSearchProvider.TAVILY)
    async with clients.get_search(egress, endpoint) as client:
        response = await client.post(
            endpoint,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "query": query,
                "max_results": num,
                "search_depth": "basic",
                "include_answer": False,
            },
        )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise _search_status_error(
            provider=WebSearchProvider.TAVILY,
            query=query,
            num=num,
            exc=exc,
            api_key=api_key,
        ) from exc
    data = response.json()
    results = _list_value(data, "results")
    return _search_rows_to_results(
        results,
        num,
        title_key="title",
        url_key="url",
        snippet_key="content",
        rank_key=None,
    )


async def _search_brave(
    clients: WebClients,
    query: str,
    num: int,
    api_key: str,
    egress: HostConfiguredEgressFactory,
) -> list[WebSearchItem]:
    endpoint = web_search_endpoint(WebSearchProvider.BRAVE)
    async with clients.get_search(egress, endpoint) as client:
        response = await client.get(
            endpoint,
            headers={"X-Subscription-Token": api_key},
            params={"q": query, "count": num},
        )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise _search_status_error(
            provider=WebSearchProvider.BRAVE,
            query=query,
            num=num,
            exc=exc,
            api_key=api_key,
        ) from exc
    data = response.json()
    web_results = _mapping_value(data, "web")
    results = _list_value(web_results, "results")
    return _search_rows_to_results(
        results,
        num,
        title_key="title",
        url_key="url",
        snippet_key="description",
        rank_key=None,
    )


async def _search_serpapi(
    clients: WebClients,
    query: str,
    num: int,
    api_key: str,
    egress: HostConfiguredEgressFactory,
) -> list[WebSearchItem]:
    endpoint = web_search_endpoint(WebSearchProvider.SERPAPI)
    async with clients.get_search(egress, endpoint) as client:
        response = await client.get(
            endpoint,
            params={
                "engine": "google",
                "q": query,
                "num": num,
                "api_key": api_key,
            },
        )
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise _search_status_error(
            provider=WebSearchProvider.SERPAPI,
            query=query,
            num=num,
            exc=exc,
            api_key=api_key,
        ) from exc
    data = response.json()
    results = _list_value(data, "organic_results")
    return _search_rows_to_results(
        results,
        num,
        title_key="title",
        url_key="link",
        snippet_key="snippet",
        rank_key="position",
    )


def _list_value(value: object, key: str) -> list[object]:
    items = _mapping_value(value, key)
    if not isinstance(items, list):
        raise OperationRefused(
            "web.search: the search backend answered without a readable list of "
            "results.",
            details={"key": key, "value_type": type(items).__name__},
        )
    return [item for item in items]


def _search_rows_to_results(
    rows: list[object],
    num: int,
    *,
    title_key: str,
    url_key: str,
    snippet_key: str,
    rank_key: str | None,
) -> list[WebSearchItem]:
    results: list[WebSearchItem] = []
    for fallback_rank, item in enumerate(rows[:num], start=1):
        if not isinstance(item, dict):
            continue
        rank_value = _mapping_value(item, rank_key) if rank_key is not None else None
        results.append(
            WebSearchItem(
                rank=_search_rank(rank_value, fallback_rank),
                title=str(_mapping_value(item, title_key) or ""),
                url=str(_mapping_value(item, url_key) or ""),
                snippet=_optional_snippet(_mapping_value(item, snippet_key)),
            )
        )
    return results


def _search_rank(value: object, fallback: int) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return fallback


async def _search_jina(
    clients: WebClients,
    query: str,
    num: int,
    api_key: str,
    egress: HostConfiguredEgressFactory,
) -> list[WebSearchItem]:
    encoded = urllib.parse.quote_plus(query)
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "X-With-Links-Summary": "false",
    }
    endpoint = web_search_endpoint(WebSearchProvider.JINA)
    async with clients.get_search(egress, endpoint) as client:
        resp = await client.get(
            f"{endpoint}{encoded}",
            headers=headers,
            params={"count": num},
        )
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise _search_jina_status_error(
            query=query, num=num, exc=exc, api_key=api_key
        ) from exc
    data = resp.json()
    items = data.get("data", [])
    if not isinstance(items, list):
        raise OperationRefused(
            "web.search: the search backend answered without a readable list of "
            "results.",
            details={"key": "data", "value_type": type(items).__name__},
        )
    results: list[WebSearchItem] = []
    for rank, item in enumerate(items[:num], start=1):
        if not isinstance(item, dict):
            continue
        results.append(
            WebSearchItem(
                rank=rank,
                title=str(_mapping_value(item, "title") or ""),
                url=str(_mapping_value(item, "url") or ""),
                snippet=_optional_snippet(_mapping_value(item, "description")),
            )
        )
    return results


# ── Subscription-backed web.search (Claude Code / OpenAI Codex server tools) ──
#
# These backends reuse the LLM subscription OAuth token (passed in as `api_key`
# by the resolver) to invoke each provider's server-side web_search tool, and
# map the streamed results onto the standard WebSearchItem contract.


def _provider_rows_to_results(
    rows: Sequence[ProviderSearchRow], num: int
) -> list[WebSearchItem]:
    results: list[WebSearchItem] = []
    seen: set[str] = set()
    for row in rows:
        if not row.url or row.url in seen:
            continue
        seen.add(row.url)
        results.append(
            WebSearchItem(
                rank=len(results) + 1,
                title=row.title,
                url=row.url,
                snippet=_optional_snippet(row.snippet),
            )
        )
        if len(results) >= num:
            break
    return results


def _optional_snippet(value: object) -> str | None:
    """A snippet a backend gave, or None when it gave none."""
    if value is None:
        return None
    return str(value) or None
