from __future__ import annotations

import asyncio
import base64
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from helpers.network_egress import (
    TransportBackedEgress,
    configured_transport_egress,
)
from helpers.published_model import published_model
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from helpers.web_request_execution import WebRequestExecution, web_request_execution
from helpers.web_search import (
    PreparedProviderSearchFixture,
    PreparedSearchFixture,
    RecordingSearchPermissions,
    SearchHandleFailure,
    search_envelope,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.search_admission import (
    ConfiguredSearchAdmission,
    SearchAdmission,
)
from perdura.abi.execution.syscall import (
    OperationCancelled,
    OperationFailed,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    OperationTimedOut,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.tool_outcome import ToolOutcomeReport
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.declaration_document import kernel_registrar_document
from perdura.abi.plugin.host_egress import (
    HostConfiguredEgressFactory,
)
from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.provider_search import (
    PreparedProviderSearchPort,
    ProviderSearchError,
    ProviderSearchExecutor,
    ProviderSearchRequest,
    ProviderSearchRow,
    WebSearchProvider,
)
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import (
    CREDENTIAL_MASK,
    OpaqueSecretRef,
    SecretMaskedError,
    SecretResolverPort,
    secret_mask,
)
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.abi.plugin.upstream_error import UpstreamErrorText
from perdura.abi.plugin.web_search_configuration import (
    WebSearchSettingsView,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.handle import SessionHandle
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
    HandleOperationSubmission,
)
from perdura.app.plugin_host.deferred_bindings import DeferredRegistrar, DeferredRuntime
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.sandbox.network_egress import (
    host_configured_egress,
)
from perdura.plugins.builtin.web.driver import (
    PreparedWebSearch,
    SearchProviderConfig,
    WebClients,
    WebDownloadDriver,
    WebDownloadHandle,
    WebDownloadTool,
    WebRequestHandle,
    WebRequestTool,
    WebSearchDriver,
    WebSearchHandle,
    WebSearchItem,
    WebSearchTool,
)
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    RunId,
    StepId,
)

if TYPE_CHECKING:
    from perdura.abi.execution.namespace import ITaskExecutionNamespace


class _TransportBackedClients(WebClients):
    """Every search client this suite builds rides one recorded transport."""

    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        super().__init__()
        self._transport = transport

    def get_search(
        self,
        egress: HostConfiguredEgressFactory,
        endpoint: str,
    ) -> httpx.AsyncClient:
        del egress, endpoint
        return httpx.AsyncClient(transport=self._transport)


def _clients(transport: httpx.AsyncBaseTransport) -> WebClients:
    return _TransportBackedClients(transport)


class _FakeSandboxCtx(ISandboxCtx):
    current_output_buf = None

    def __init__(self) -> None:
        self._result: dict[str, object] = {
            "operation_id": "handle:web-search:context-web-1:abc123",
            "search_id": "abc123",
            "query": "query",
        }
        self.tool_outcome_reports: list[ToolOutcomeReport] = []

    @property
    def namespace_ref(self) -> ITaskExecutionNamespace | None:
        return None

    @property
    def run_id(self) -> str:
        return "run-web-1"

    @property
    def context_id(self) -> str:
        return "context-web-1"

    @property
    def runtime_identity(self) -> str:
        return "web-runtime"

    @property
    def workdir(self) -> str:
        return "/tmp"

    @property
    def private(self) -> str:
        return "/tmp/.perdura"

    async def sys_call(
        self, op: str, args: dict[str, object] | None = None
    ) -> dict[str, object]:
        return self._result

    @contextmanager
    def tool_scope(self, name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del name
        yield None

    def append_tool_call(
        self,
        *,
        invocation: object,
        args: object,
        result: object,
        duration_ms: float,
        error: str | None,
    ) -> None:
        del invocation, args, result, duration_ms, error

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.tool_outcome_reports.append(report)

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        del path, sha256


class _FakeHandleOperations:
    def __init__(
        self,
        search_fixture: PreparedSearchFixture | None = None,
        provider_fixture: PreparedProviderSearchFixture | None = None,
    ) -> None:
        self.provider_fixture = provider_fixture
        self.search_fixture = search_fixture
        self.submissions: dict[OperationId, HandleOperationSubmission] = {}
        self.records: dict[OperationId, OperationRecord] = {}
        self.completions: list[HandleCompletion] = []
        self.completed = asyncio.Event()
        self.secret_resolver: SecretResolverPort | None = None
        self.materializations: list[SecretMaterializationRequest] = []

    async def prepare_provider_search(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        assert self.provider_fixture is not None
        return await self.provider_fixture.prepare_provider_search(
            selected, host_egress
        )

    async def prepare_search_service(
        self, provider: WebSearchProvider
    ) -> ConfiguredSearchAdmission:
        assert self.search_fixture is not None
        return await self.search_fixture.prepare_search_service(provider)

    async def submit_search_handle(
        self, submission: HandleOperationSubmission, admission: SearchAdmission
    ) -> None:
        if isinstance(admission, ConfiguredSearchAdmission):
            assert self.search_fixture is not None
            await self.search_fixture.submit_search_handle(submission, admission)
        else:
            assert self.provider_fixture is not None
            await self.provider_fixture.submit_search_handle(submission, admission)
        await self.submit_handle_operation(submission)

    async def materialize_search_handle(
        self, operation_id: OperationId
    ) -> SecretResolverPort:
        assert operation_id in self.submissions
        assert self.search_fixture is not None
        return await self.search_fixture.materialize_search_handle(operation_id)

    async def materialize_secrets(
        self, request: SecretMaterializationRequest
    ) -> SecretResolverPort:
        self.materializations.append(request)
        assert request.account is None
        if self.secret_resolver is None:
            raise AssertionError("No private resolver supplied to this unit effect")
        assert request.bindings == tuple(
            self.secret_resolver.binding_metadata(str(binding.name))
            for binding in request.bindings
        )
        return self.secret_resolver

    async def submit_handle_operation(
        self,
        submission: HandleOperationSubmission,
    ) -> None:
        self.submissions[submission.operation_id] = submission

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        self.completions.append(completion)
        submission = self.submissions[completion.operation_id]
        failed = isinstance(completion, HandleCompletionWithError)
        self.records[completion.operation_id] = OperationRecord(
            operation_id=completion.operation_id,
            context_id=ContextId("context-web-1"),
            run_id=RunId("run-web-1"),
            origin=StepOperationOrigin(step_id=StepId("step-web-1")),
            request=SyscallRequest(
                name=SyscallName(submission.operation),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"identity": submission.identity.model_dump(mode="json")},
            ),
            request_message_id=MessageId("request-web-1"),
            deadline_at=OccurredAt(60.0),
            requested_at=OccurredAt(1.0),
            phase=OperationPhase.SETTLED,
            outcome=(OperationOutcome.FAILED if failed else OperationOutcome.SUCCEEDED),
            terminal_message_id=MessageId("terminal-web-1"),
            terminal_at=OccurredAt(2.0),
            result=None if failed else completion.result,
            error=completion.error if failed else None,
        )
        self.completed.set()

    def handle_operation_record(
        self,
        operation_id: OperationId,
    ) -> OperationRecord | None:
        record = self.records.get(operation_id)
        if record is not None:
            return record
        submission = self.submissions.get(operation_id)
        if submission is None:
            return None
        return OperationRecord(
            operation_id=operation_id,
            context_id=ContextId("context-web-1"),
            run_id=RunId("run-web-1"),
            origin=StepOperationOrigin(step_id=StepId("step-web-1")),
            request=SyscallRequest(
                name=SyscallName(submission.operation),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"identity": submission.identity.model_dump(mode="json")},
            ),
            request_message_id=MessageId("request-web-1"),
            deadline_at=OccurredAt(60.0),
            requested_at=OccurredAt(1.0),
            phase=OperationPhase.EXECUTING,
        )

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        return tuple(self.records.values())


def _ctx(
    tmp_path: Path,
    *,
    run_id: str = "run-web-1",
    context_id: str = "context-web-1",
    egress: object | None = None,
    search_fixture: PreparedSearchFixture | None = None,
    provider_executor: ProviderSearchExecutor | None = None,
) -> SimpleNamespace:
    effective_egress = egress or TransportBackedEgress(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                request=request,
                headers={"content-type": "text/plain"},
                content=b"ok",
            )
        )
    )
    model_publication = published_model(
        model_id="web-unit-selected-model",
        model_name="web-unit-model",
        provider="openai",
    )
    selected = model_publication.selected

    provider_fixture = (
        PreparedProviderSearchFixture(selected, provider_executor)
        if provider_executor is not None
        else None
    )
    context = SimpleNamespace(
        model_publication=model_publication,
        active_model_metadata=selected,
        run_id=RunId(run_id),
        context_id=ContextId(context_id),
        workdir=tmp_path,
        private_root=tmp_path / ".perdura",
        step_id="step-web-1",
        network_egress=effective_egress,
        run_owned_operations=_FakeHandleOperations(search_fixture, provider_fixture),
    )

    if search_fixture is not None or provider_fixture is not None:
        context.instance_id = InstanceId("web-search-lifecycle-instance")
        context.require_permissions = RecordingSearchPermissions().require_permissions
    return context


def _driver() -> WebDownloadDriver:
    return WebDownloadDriver()


@pytest.mark.asyncio
async def test_web_download_get_returns_the_absolute_capability_path(
    tmp_path: Path,
) -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            request=request,
            headers={
                "content-type": "application/pdf",
                "content-disposition": 'attachment; filename="paper.pdf"',
            },
            content=b"%PDF-1.4 body",
        )
    )
    async with web_request_execution(
        tmp_path,
        {"url": "https://example.com/paper.pdf"},
        transport=transport,
        download=True,
    ) as peer:
        receipt = await peer.start()
        path = await peer.result()
        assert path == str(
            (peer.ctx.private_root / "downloads" / "paper.pdf").resolve()
        )
        assert Path(path).read_bytes() == b"%PDF-1.4 body"
        assert isinstance(peer.driver, WebDownloadDriver)
        assert not peer.driver.holds(
            {"download_id": receipt["download_id"]}, context_id=peer.ctx.context_id
        )


# The stored value a download's secret reference resolves to: the origin is
# sent it, and neither the saved file nor the Handle may hold it.
_DOWNLOAD_STORED_TOKEN = "d0wnload-t0ken"  # pragma: allowlist secret


@pytest.mark.asyncio
async def test_web_download_sends_a_referenced_secret_and_masks_its_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[httpx.Request] = []

    def echo(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "application/octet-stream"},
            content=b"echo:" + request.headers["authorization"].encode(),
        )

    reference = OpaqueSecretRef(name="download_token")
    materializations = []
    original = RunOwnedOperationExecutor.materialize_secrets

    async def materialize(executor, request):
        materializations.append(request)
        return await original(executor, request)

    monkeypatch.setattr(RunOwnedOperationExecutor, "materialize_secrets", materialize)
    arguments = {
        "url": f"https://example.com/archive.bin?key={reference}",
        "headers": {"Authorization": reference.model_dump(mode="json")},
    }
    async with web_request_execution(
        tmp_path,
        arguments,
        transport=httpx.MockTransport(echo),
        secrets={"download_token": _DOWNLOAD_STORED_TOKEN},
        download=True,
    ) as peer:
        receipt = await peer.start()
        path = await peer.result()
        [request] = received
        assert request.headers["authorization"] == _DOWNLOAD_STORED_TOKEN
        assert request.url.params["key"] == _DOWNLOAD_STORED_TOKEN
        assert Path(path).read_bytes() == b"echo:" + CREDENTIAL_MASK.encode()
        assert receipt["url"] == arguments["url"]
        assert _DOWNLOAD_STORED_TOKEN not in receipt["url"]
        assert len(materializations) == 1


def test_web_download_handle_is_async_and_cancellable_not_a_session() -> None:
    assert WebDownloadTool.contract.return_kind.value == "async_handle"
    assert not issubclass(WebDownloadHandle, SessionHandle)
    assert "cancel" in {method.name for method in WebDownloadHandle.contract.methods}
    assert WebDownloadHandle.contract.result_reader() is not None


async def _cancel_download(
    peer: WebRequestExecution, arguments: JsonObject, *, successor: bool = False
) -> JsonObject:
    ctx = await peer.command_context(
        "web.download_cancel", arguments, successor=successor
    )
    registration = next(
        item for item in peer.driver.ops() if item.name == "web.download_cancel"
    )
    assert registration.prepare is not None
    prepared = await registration.prepare(arguments, ctx)
    try:
        await ctx.require_permissions(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        result = await prepared.invoke(ctx)
        assert isinstance(result, dict)
        return result
    finally:
        prepared.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("observing_execution", ("same", "successor"))
async def test_web_download_cancel_cleans_partial_state_and_is_idempotent(
    tmp_path: Path, observing_execution: str
) -> None:
    started = asyncio.Event()

    async def blocked(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("Blocked origin answered without cancellation")

    async with web_request_execution(
        tmp_path,
        {"url": "https://example.com/archive.bin"},
        transport=httpx.MockTransport(blocked),
        download=True,
    ) as peer:
        receipt = await peer.start()
        await started.wait()
        assert isinstance(peer.driver, WebDownloadDriver)
        identity = {"download_id": receipt["download_id"]}
        assert peer.driver.holds(identity, context_id=peer.ctx.context_id)
        assert not peer.driver.holds(identity, context_id=ContextId("foreign-context"))
        arguments = {
            "operation_id": receipt["operation_id"],
            "download_id": receipt["download_id"],
        }
        foreign = replace(peer.ctx, context_id=ContextId("foreign-context"))
        with pytest.raises(RuntimeError):
            await peer.driver.web_download_cancel(arguments, foreign)
        with pytest.raises(RuntimeError):
            await peer.driver.web_download_cancel(
                {**arguments, "download_id": "foreign-download"}, peer.ctx
            )
        assert peer.driver.holds(identity, context_id=peer.ctx.context_id)
        first = await _cancel_download(
            peer, arguments, successor=observing_execution == "successor"
        )
        with pytest.raises(OperationCancelled):
            await peer.result()
        second = await _cancel_download(peer, arguments)
        assert first["cancelled"] is True
        assert second["cancelled"] is False
        assert peer.operation_id is not None
        assert (
            peer.boundary.state.operations.require(peer.operation_id).outcome.value
            == "cancelled"
        )
        assert not peer.driver.holds(
            {"download_id": receipt["download_id"]}, context_id=peer.ctx.context_id
        )
        assert list((peer.ctx.private_root / "downloads").glob(".*.part")) == []


def test_observing_a_deferred_download_driver_does_not_acquire_it() -> None:
    def acquire() -> WebDownloadDriver:
        raise AssertionError("Handle observation must not acquire the web driver")

    reference = PluginCallableReference(module="factories", attribute="build")
    driver = DeferredRegistrar(
        kernel_registrar_document(
            reference,
            WebDownloadDriver.operation_declarations(),
            held_handle_types=frozenset({WebDownloadHandle.contract.handle_type}),
        ),
        DeferredRuntime(
            PluginModulePackage(
                name=PluginName("tool-web"),
                content_digest=PluginContentDigest("a" * 64),
                root=Path("."),
            ),
            reference,
            object(),
            PluginKernelOpRegistrar,
            lambda _package, _reference: lambda _context: acquire(),
        ),
    )
    identity = {"download_id": "not-acquired"}
    assert not driver.holds(identity, context_id=ContextId("context-web-1"))
    assert driver.recorded_end(identity, context_id=ContextId("context-web-1")) is None


@pytest.mark.asyncio
async def test_web_download_past_its_deadline_commits_timed_out_and_leaves_no_part(
    tmp_path: Path,
) -> None:
    async def blocked(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("Blocked origin answered without cancellation")

    async with web_request_execution(
        tmp_path,
        {"url": "https://example.com/archive.bin", "timeout": 0.05},
        transport=httpx.MockTransport(blocked),
        download=True,
    ) as peer:
        receipt = await peer.start()
        with pytest.raises(OperationTimedOut):
            await peer.result()
        assert peer.operation_id is not None
        record = peer.boundary.state.operations.require(peer.operation_id)
        assert record.outcome.value == "timed_out"
        assert record.error is not None
        assert record.error.category.value == "timeout"
        assert str(record.error.code) == "web_download_timed_out"
        assert isinstance(peer.driver, WebDownloadDriver)
        assert not peer.driver.holds(
            {"download_id": receipt["download_id"]}, context_id=peer.ctx.context_id
        )
        assert list((peer.ctx.private_root / "downloads").glob(".*.part")) == []


@pytest.mark.asyncio
async def test_web_download_reconnect_reuses_its_context_across_executions(
    tmp_path: Path,
) -> None:
    async def blocked(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("Blocked origin answered without cancellation")

    async with web_request_execution(
        tmp_path,
        {"url": "https://example.com/paper.pdf"},
        transport=httpx.MockTransport(blocked),
        download=True,
    ) as peer:
        source = peer.ctx.operation_id
        receipt = await peer.start()
        assert isinstance(peer.driver, WebDownloadDriver)
        original_ctx = peer.ctx
        resource = await peer.driver.open(
            {"connect_id": receipt["download_id"]}, original_ctx
        )
        successor = await peer.command_context(
            "web.download_cancel",
            {
                "operation_id": receipt["operation_id"],
                "download_id": receipt["download_id"],
            },
            successor=True,
        )
        assert successor.run_id != original_ctx.run_id
        assert (
            peer.boundary.state.run(successor.run_id).invocation.context_id
            == original_ctx.context_id
        )
        reopened = await peer.driver.open(
            {"connect_id": receipt["download_id"]}, successor
        )
        assert reopened is resource
        assert (
            peer.boundary.state.operations.require(
                OperationId(receipt["operation_id"])
            ).host_source_operation_id
            == source
        )


@pytest.mark.asyncio
async def test_web_download_reconnect_rejects_foreign_context(tmp_path: Path) -> None:
    async def blocked(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("Blocked origin answered without cancellation")

    async with web_request_execution(
        tmp_path,
        {"url": "https://example.com/paper.pdf"},
        transport=httpx.MockTransport(blocked),
        download=True,
    ) as peer:
        receipt = await peer.start()
        assert isinstance(peer.driver, WebDownloadDriver)
        resource = await peer.driver.open(
            {"connect_id": receipt["download_id"]}, peer.ctx
        )
        foreign = replace(peer.ctx, context_id=ContextId("foreign-context"))
        with pytest.raises(PermissionError):
            await peer.driver.open({"connect_id": receipt["download_id"]}, foreign)
        assert (
            await peer.driver.open({"connect_id": receipt["download_id"]}, peer.ctx)
            is resource
        )


@pytest.mark.asyncio
async def test_web_download_tool_uses_identity_only_sys_call_payload() -> None:
    ctx = MagicMock()
    ctx.run_id = "run-web-1"
    ctx.sys_call = AsyncMock(
        return_value={
            "fd": 3,
            "operation_id": "operation-1",
            "download_id": "download-1",
            "url": "https://example.com/paper.pdf",
        }
    )
    tool = WebDownloadTool()
    tool.setup(ctx)

    handle = await tool("https://example.com/paper.pdf")

    assert isinstance(handle, WebDownloadHandle)


@pytest.mark.asyncio
async def test_web_search_tool_returns_a_handle_for_the_started_search() -> None:
    tool = WebSearchTool()
    tool.setup(_FakeSandboxCtx())

    handle = await tool("query")

    assert isinstance(handle, WebSearchHandle)
    assert handle.operation_id == OperationId("handle:web-search:context-web-1:abc123")
    assert handle.search_id == "abc123"
    assert handle.query == "query"


@pytest.mark.asyncio
async def test_web_request_tool_returns_a_handle_for_the_started_request() -> None:
    ctx = _FakeSandboxCtx()
    ctx._result = {
        "operation_id": "handle:web-request:context-web-1:def456",
        "request_id": "def456",
        "method": "GET",
        "url": "https://example.com/api",
    }
    tool = WebRequestTool()
    tool.setup(ctx)

    handle = await tool("GET", "https://example.com/api", params={"q": "lane"})

    assert isinstance(handle, WebRequestHandle)
    assert handle.operation_id == OperationId("handle:web-request:context-web-1:def456")
    assert handle.request_id == "def456"
    assert handle.method == "GET"
    assert handle.url == "https://example.com/api"


# -- EMPTY-DISTINGUISHABLE-004: a backend body web.search cannot read raises,
# -- so an empty result list means the backend reported no hits.


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"organic_results": "not-a-list"}, {}])
async def test_serpapi_refuses_an_unreadable_result_collection(body):
    clients = _clients(
        httpx.MockTransport(
            lambda request: httpx.Response(200, request=request, json=body)
        )
    )
    try:
        with pytest.raises(ValueError):
            await _backend_results(
                WebSearchProvider.SERPAPI,
                clients,
                "query",
                10,
                "serp-key",
                host_configured_egress,
            )
    finally:
        await clients.shutdown()


@pytest.mark.asyncio
async def test_search_jina_raises_when_the_backend_body_data_is_not_a_list() -> None:
    clients = _clients(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200, request=request, json={"data": "not-a-list"}
            )
        )
    )

    try:
        with pytest.raises(ValueError, match=r"web.search"):
            await _backend_results(
                WebSearchProvider.JINA,
                clients,
                "query",
                10,
                "jina-key",
                host_configured_egress,
            )
    finally:
        await clients.shutdown()


@pytest.mark.asyncio
async def test_web_search_jina_422_tells_agent_to_split_query() -> None:
    query = (
        'Arrhenius "sixth impossibility" "Non-Elitism" OR '
        '"Weak Non-Sadism" OR "Egalitarian Dominance" critical-level'
    )
    clients = _clients(
        httpx.MockTransport(
            lambda request: httpx.Response(
                422, request=request, text="invalid query syntax"
            )
        )
    )

    try:
        with pytest.raises(ValueError) as exc_info:
            await _backend_results(
                WebSearchProvider.JINA,
                clients,
                query,
                10,
                "jina-key",
                host_configured_egress,
            )
    finally:
        await clients.shutdown()

    message = str(exc_info.value)
    assert "web.search" in message
    assert "HTTP 422" in message
    assert query in message


@pytest.mark.asyncio
async def test_web_search_jina_402_tells_agent_not_to_retry() -> None:
    clients = _clients(
        httpx.MockTransport(
            lambda request: httpx.Response(
                402,
                request=request,
                text=(
                    '{"name":"InsufficientBalanceError",'
                    '"message":"Account balance not enough to run this query"}'
                ),
            )
        )
    )

    try:
        with pytest.raises(ValueError) as exc_info:
            await _backend_results(
                WebSearchProvider.JINA,
                clients,
                "spin bordism BG2",
                10,
                "jina-key",
                host_configured_egress,
            )
    finally:
        await clients.shutdown()

    message = str(exc_info.value)
    assert "HTTP 402" in message


@pytest.mark.asyncio
async def test_web_search_tavily_maps_results_to_public_contract() -> None:
    clients = _clients(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                request=request,
                json={
                    "results": [
                        {
                            "title": "Docs",
                            "url": "https://example.com/docs",
                            "content": "Useful documentation snippet",
                        }
                    ]
                },
            )
        )
    )

    try:
        results = await _backend_results(
            WebSearchProvider.TAVILY,
            clients,
            "docs",
            3,
            "tavily-key",
            host_configured_egress,
        )
    finally:
        await clients.shutdown()

    assert results == [
        WebSearchItem(
            rank=1,
            title="Docs",
            url="https://example.com/docs",
            snippet="Useful documentation snippet",
        )
    ]


@pytest.mark.asyncio
async def test_web_search_brave_maps_results_to_public_contract() -> None:
    clients = _clients(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                request=request,
                json={
                    "web": {
                        "results": [
                            {
                                "title": "Brave Docs",
                                "url": "https://example.com/brave",
                                "description": "Brave snippet",
                            }
                        ]
                    }
                },
            )
        )
    )

    try:
        results = await _backend_results(
            WebSearchProvider.BRAVE,
            clients,
            "docs",
            3,
            "brave-key",
            host_configured_egress,
        )
    finally:
        await clients.shutdown()

    assert results == [
        WebSearchItem(
            rank=1,
            title="Brave Docs",
            url="https://example.com/brave",
            snippet="Brave snippet",
        )
    ]


@pytest.mark.asyncio
async def test_web_search_serpapi_maps_results_to_public_contract() -> None:
    clients = _clients(
        httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                request=request,
                json={
                    "organic_results": [
                        {
                            "position": 4,
                            "title": "SerpApi Docs",
                            "link": "https://example.com/serpapi",
                            "snippet": "SerpApi snippet",
                        }
                    ]
                },
            )
        )
    )

    try:
        results = await _backend_results(
            WebSearchProvider.SERPAPI,
            clients,
            "docs",
            3,
            "serpapi-key",
            host_configured_egress,
        )
    finally:
        await clients.shutdown()

    assert results == [
        WebSearchItem(
            rank=4,
            title="SerpApi Docs",
            url="https://example.com/serpapi",
            snippet="SerpApi snippet",
        )
    ]


@pytest.mark.asyncio
async def test_web_search_selected_tavily_quota_does_not_call_brave() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if "api.tavily.com" in str(request.url):
            return httpx.Response(429, request=request, text="rate limit")
        return httpx.Response(
            200,
            request=request,
            json={
                "web": {
                    "results": [
                        {
                            "title": "Unused",
                            "url": "https://example.com/unused",
                            "description": "Unused snippet",
                        }
                    ]
                }
            },
        )

    transport = httpx.MockTransport(handler)
    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=(WebSearchProvider.TAVILY,)),
        host_egress=configured_transport_egress(transport),
    )

    with pytest.raises(SearchHandleFailure) as exc_info:
        await search_envelope(
            driver,
            {"query": "docs", "num_results": 2},
            _ctx(
                Path("/tmp"),
                egress=TransportBackedEgress(transport),
                search_fixture=PreparedSearchFixture(
                    WebSearchProvider.TAVILY, "test-tavily-key"
                ),
            ),
        )

    assert all("api.search.brave.com" not in url for url in requests)
    assert (
        exc_info.value.completion.error.details["provider"]
        == WebSearchProvider.TAVILY.value
    )


@pytest.mark.asyncio
async def test_a_refused_keyed_search_states_its_route_status_and_body() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(429, request=request, text="rate limit")
    )
    driver = WebSearchDriver(
        settings=WebSearchSettingsView(providers=(WebSearchProvider.TAVILY,)),
        host_egress=configured_transport_egress(transport),
    )

    with pytest.raises(SearchHandleFailure) as exc_info:
        await search_envelope(
            driver,
            {"query": "docs", "num_results": 2},
            _ctx(
                Path("/tmp"),
                egress=TransportBackedEgress(transport),
                search_fixture=PreparedSearchFixture(
                    WebSearchProvider.TAVILY, "test-tavily-key"
                ),
            ),
        )

    failure = exc_info.value.completion.error
    assert str(failure.code) == "web_search_failed"
    details = failure.details
    assert isinstance(details, dict)
    assert details["provider"] == WebSearchProvider.TAVILY.value
    assert details["status_code"] == 429
    upstream = details["upstream_error"]
    assert isinstance(upstream, dict)
    assert upstream["message"] == "rate limit"


async def _wait_for_partial_bytes(
    download_dir: Path, *, deadline_seconds: float
) -> int:
    """Return the first non-zero size of the in-flight ``.part`` file."""

    loop_deadline = asyncio.get_running_loop().time() + deadline_seconds
    while asyncio.get_running_loop().time() < loop_deadline:
        for part in download_dir.glob("*.part"):
            size = part.stat().st_size
            if size > 0:
                return size
        await asyncio.sleep(0.05)
    raise AssertionError(
        "test_web_download_tool.py:_wait_for_partial_bytes: no download bytes "
        f"reached disk within {deadline_seconds}s; download_dir={download_dir!r} "
        f"entries={sorted(path.name for path in download_dir.glob('*'))!r}. "
        "A whole-body transport cannot pass this: the origin is parked mid-body."
    )


@pytest.mark.asyncio
async def test_web_download_writes_bytes_before_the_origin_finishes(
    tmp_path: Path,
) -> None:
    with StreamingOrigin() as origin:
        block_bytes, blocks = 8 * 1024 * 1024, 5
        arguments = {"url": origin.url(f"/gated?count={blocks}&size={block_bytes}")}
        async with web_request_execution(tmp_path, arguments, download=True) as peer:
            await peer.start()
            downloads = peer.ctx.private_root / "downloads"
            partial = await _wait_for_partial_bytes(
                downloads, deadline_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert partial > 0
            assert not origin.release.is_set()
            assert partial < blocks * block_bytes
            origin.release.set()
            downloaded = Path(await peer.result())
            assert downloaded.stat().st_size == blocks * block_bytes
            assert not list(downloads.glob("*.part"))


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ("job_release", "owner_shutdown"))
async def test_a_mid_body_download_has_ended_when_its_owner_lets_go(
    tmp_path: Path, ending: str
) -> None:
    downloads = tmp_path / ".perdura" / "downloads"
    with StreamingOrigin() as origin:
        async with web_request_execution(
            tmp_path,
            {"url": origin.url(f"/gated?count=2&size={1024 * 1024}")},
            download=True,
        ) as peer:
            receipt = await peer.start()
            assert (
                await _wait_for_partial_bytes(
                    downloads, deadline_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                > 0
            )
            assert isinstance(peer.driver, WebDownloadDriver)
            if ending == "job_release":
                await peer.driver.release_context(peer.ctx.context_id)
            else:
                await peer.driver.shutdown()
            assert sorted(path.name for path in downloads.iterdir()) == []
            assert not peer.driver.holds(
                {"download_id": receipt["download_id"]}, context_id=peer.ctx.context_id
            )
            origin.release.set()
            assert peer.operation_id is not None
            assert (
                peer.boundary.state.operations.require(peer.operation_id).outcome
                is None
            )
    assert sorted(path.name for path in downloads.iterdir()) == []


@pytest.mark.asyncio
async def test_releasing_a_download_preserves_a_replaced_reservation(
    tmp_path: Path,
) -> None:
    downloads = tmp_path / ".perdura" / "downloads"
    with StreamingOrigin() as origin:
        async with web_request_execution(
            tmp_path,
            {"url": origin.url(f"/gated?count=2&size={1024 * 1024}")},
            download=True,
        ) as peer:
            await peer.start()
            assert (
                await _wait_for_partial_bytes(
                    downloads, deadline_seconds=RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                > 0
            )
            reserved = downloads / "gated"
            assert reserved.read_bytes() == b""
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"unrelated replacement")
            replacement.replace(reserved)
            await peer.driver.release_context(peer.ctx.context_id)
            assert reserved.read_bytes() == b"unrelated replacement"
            assert sorted(path.name for path in downloads.iterdir()) == ["gated"]
            origin.release.set()
    assert reserved.read_bytes() == b"unrelated replacement"


def _search_driver() -> WebSearchDriver:
    return WebSearchDriver(
        settings=WebSearchSettingsView(providers=()),
        host_egress=configured_transport_egress(
            httpx.MockTransport(lambda request: httpx.Response(500, request=request))
        ),
    )


async def _start_search(
    driver: WebSearchDriver, context: SimpleNamespace, *, timeout: float = 60.0
) -> JsonObject:
    return await driver.web_search_start(
        {"query": "docs", "num_results": 2, "timeout": timeout}, context
    )


@pytest.mark.asyncio
async def test_web_search_start_returns_before_the_backend_answers(
    tmp_path: Path,
) -> None:
    release = asyncio.Event()

    async def held_executor(
        _request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        await release.wait()
        return (ProviderSearchRow(title="Docs", url="https://docs.example"),)

    driver = _search_driver()
    context = _ctx(tmp_path, provider_executor=held_executor)
    operations = context.run_owned_operations

    started = await _start_search(driver, context, timeout=45.0)

    (submission,) = operations.submissions.values()
    assert str(submission.operation_id) == started["operation_id"]
    assert submission.operation == "web.search"
    assert submission.timeout_seconds == 45.0
    assert submission.identity.query == "docs"
    assert operations.completions == []

    release.set()
    await operations.completed.wait()

    (completion,) = operations.completions
    assert completion.status.value == "succeeded"
    assert completion.result.value == {
        "results": [
            {"rank": 1, "title": "Docs", "url": "https://docs.example", "snippet": None}
        ],
        "query": "docs",
    }


@pytest.mark.asyncio
async def test_web_search_past_its_deadline_commits_timed_out(tmp_path: Path) -> None:
    requests: list[ProviderSearchRequest] = []

    async def stalled_executor(
        request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        requests.append(request)
        await asyncio.Event().wait()
        return ()

    driver = _search_driver()
    context = _ctx(tmp_path, provider_executor=stalled_executor)

    await _start_search(driver, context, timeout=0.05)
    await context.run_owned_operations.completed.wait()

    (completion,) = context.run_owned_operations.completions
    assert completion.status.value == "timed_out"
    details = completion.error.details
    assert isinstance(details, dict)
    assert details["timeout_seconds"] == 0.05
    # The provider transport is bounded by the search's own deadline.
    assert requests[0].deadline is not None


@pytest.mark.asyncio
async def test_web_search_cancel_commits_cancelled_and_is_idempotent(
    tmp_path: Path,
) -> None:
    async def stalled_executor(
        _request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        await asyncio.Event().wait()
        return ()

    driver = _search_driver()
    context = _ctx(tmp_path, provider_executor=stalled_executor)
    started = await _start_search(driver, context)
    arguments = {
        "operation_id": started["operation_id"],
        "search_id": started["search_id"],
    }

    first = await driver.web_search_cancel(arguments, context)
    await context.run_owned_operations.completed.wait()
    second = await driver.web_search_cancel(arguments, context)

    assert first["cancelled"] is True
    assert second["cancelled"] is False
    (completion,) = context.run_owned_operations.completions
    assert completion.status.value == "cancelled"


@pytest.mark.asyncio
async def test_a_failed_search_route_commits_failed_naming_its_route(
    tmp_path: Path,
) -> None:
    async def failing_executor(
        _request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        raise ProviderSearchError("hosted search is down", retryable=True)

    driver = _search_driver()
    context = _ctx(tmp_path, provider_executor=failing_executor)

    await _start_search(driver, context)
    await context.run_owned_operations.completed.wait()

    (completion,) = context.run_owned_operations.completions
    assert completion.status.value == "failed"
    details = completion.error.details
    assert isinstance(details, dict)
    assert details["provider"] == WebSearchProvider.PROVIDER.value
    assert details["attempts"] == 1


@pytest.mark.asyncio
async def test_prepared_search_masks_provider_content_and_preserves_failure_identity(
    tmp_path: Path,
) -> None:
    used_key = "web_search_failed"
    requests: list[ProviderSearchRequest] = []

    async def refused(request: ProviderSearchRequest) -> tuple[ProviderSearchRow, ...]:
        requests.append(request)
        raise SecretMaskedError(
            ProviderSearchError(
                f"refused credential {used_key}",
                retryable=False,
                status_code=403,
                upstream_error=UpstreamErrorText(
                    message=f"upstream credential {used_key}", status=403
                ),
                answer_text=f"answer echoed {used_key}",
            ),
            secret_mask((used_key,)),
        )

    driver = _search_driver()
    context = _ctx(tmp_path, provider_executor=refused)
    started = await _start_search(driver, context)
    await context.run_owned_operations.completed.wait()
    (completion,) = context.run_owned_operations.completions
    assert completion.status.value == "failed"
    assert str(completion.operation_id) == started["operation_id"]
    assert str(completion.error.code) == "web_search_failed"
    assert completion.error.category.value == "external"
    assert used_key not in completion.error.developer.summary
    assert CREDENTIAL_MASK in completion.error.developer.summary
    details = completion.error.details
    assert isinstance(details, dict)
    assert details["search_id"] == started["search_id"]
    assert details["provider"] == WebSearchProvider.PROVIDER.value
    assert details["status_code"] == 403
    assert details["attempts"] == 1
    upstream = details["upstream_error"]
    assert isinstance(upstream, dict)
    message = upstream["message"]
    assert isinstance(message, str)
    assert used_key not in message
    assert CREDENTIAL_MASK in message
    assert upstream["status"] == 403
    answer = details["answer_text"]
    assert isinstance(answer, str)
    assert used_key not in answer
    assert CREDENTIAL_MASK in answer
    assert len(requests) == 1
    assert requests[0].deadline is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_error", (httpx.ReadTimeout, httpx.ConnectError))
@pytest.mark.parametrize("recovers", (True, False))
async def test_prepared_search_retries_masked_transport_on_its_same_route(
    tmp_path: Path,
    transport_error: type[httpx.HTTPError],
    recovers: bool,
) -> None:
    used_key = "web_search_failed"
    requests: list[ProviderSearchRequest] = []

    async def transport(
        request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        requests.append(request)
        if recovers and len(requests) == 2:
            return (ProviderSearchRow(title="Docs", url="https://docs.example"),)
        raise SecretMaskedError(
            transport_error(f"transport echoed {used_key}"), secret_mask((used_key,))
        )

    driver = _search_driver()
    context = _ctx(tmp_path, provider_executor=transport)
    started = await _start_search(driver, context)
    await context.run_owned_operations.completed.wait()
    (completion,) = context.run_owned_operations.completions
    assert str(completion.operation_id) == started["operation_id"]
    assert all(request.deadline is not None for request in requests)
    assert all(request.deadline == requests[0].deadline for request in requests)
    assert all(request.model == "web-unit-model" for request in requests)
    if recovers:
        assert len(requests) == 2
        assert completion.status.value == "succeeded"
        assert completion.result.value["results"][0]["url"] == "https://docs.example"
        return
    assert len(requests) == 3
    assert completion.status.value == "failed"
    assert str(completion.error.code) == "web_search_failed"
    assert completion.error.category.value == "external"
    assert used_key not in completion.error.developer.summary
    assert CREDENTIAL_MASK in completion.error.developer.summary
    details = completion.error.details
    assert isinstance(details, dict)
    assert details["search_id"] == started["search_id"]
    assert details["provider"] == WebSearchProvider.PROVIDER.value
    assert details["attempts"] == 3
    upstream = details["upstream_error"]
    assert isinstance(upstream, dict)
    # A transport exception has no upstream body declaring an error type.
    assert upstream.get("type") is None
    message = upstream["message"]
    assert isinstance(message, str)
    assert message == f"transport echoed {CREDENTIAL_MASK}"


@pytest.mark.asyncio
async def test_prepared_search_masked_builtin_timeout_commits_timed_out(
    tmp_path: Path,
) -> None:
    used_key = "web_search_failed"
    requests: list[ProviderSearchRequest] = []

    async def expired(request: ProviderSearchRequest) -> tuple[ProviderSearchRow, ...]:
        requests.append(request)
        raise SecretMaskedError(
            TimeoutError(f"deadline echoed {used_key}"), secret_mask((used_key,))
        )

    driver = _search_driver()
    context = _ctx(tmp_path, provider_executor=expired)
    started = await _start_search(driver, context, timeout=45.0)
    await context.run_owned_operations.completed.wait()
    (completion,) = context.run_owned_operations.completions
    assert completion.status.value == "timed_out"
    assert str(completion.operation_id) == started["operation_id"]
    assert str(completion.error.code) == "web_search_timed_out"
    assert completion.error.category.value == "timeout"
    assert used_key not in completion.error.developer.summary
    details = completion.error.details
    assert isinstance(details, dict)
    assert details["search_id"] == started["search_id"]
    assert details["timeout_seconds"] == 45.0
    assert len(requests) == 1
    assert requests[0].deadline is not None


@pytest.mark.asyncio
async def test_web_search_start_refuses_an_invalid_deadline_before_any_operation(
    tmp_path: Path,
) -> None:
    async def never_asked(
        _request: ProviderSearchRequest,
    ) -> tuple[ProviderSearchRow, ...]:
        raise AssertionError("an invalid search must not reach a backend")

    driver = _search_driver()
    context = _ctx(tmp_path, provider_executor=never_asked)

    with pytest.raises(ValueError, match="timeout"):
        await _start_search(driver, context, timeout=0.0)

    assert context.run_owned_operations.submissions == {}


# What the row of a web read says (GIST-FAMILIES).


def test_a_search_row_is_the_query_and_every_result_with_its_snippet() -> None:
    results = [
        {
            "rank": rank,
            "title": f"Result {rank}",
            "url": f"https://example.com/{rank}",
            "snippet": "a long snippet " * 12,
        }
        for rank in range(1, 6)
    ]
    value = WebSearchHandle.result_value(
        {
            "results": results,
            "query": "docs",
        }
    )

    assert value["results"] == results, "the code receives every snippet"
    assert WebSearchHandle.result_gist(value) == value
    assert WebSearchHandle.result_outcome(value) == value


def test_a_download_row_is_the_saved_path() -> None:
    path = "/workdir/.perdura/downloads/paper.pdf"

    assert WebDownloadHandle.result_gist(path) == path
    assert WebDownloadHandle.result_outcome(path) == path


async def _request_materialization_echo(
    tmp_path: Path, *, fail: bool, monkeypatch: pytest.MonkeyPatch
):
    reference = OpaqueSecretRef(name="request_token")
    value = _DOWNLOAD_STORED_TOKEN
    basic = "Basic " + base64.b64encode(f"user:{value}".encode()).decode()
    encoded = urllib.parse.quote(value, safe="")
    received = []

    def exchange(request):
        received.append(request)
        if fail:
            raise httpx.ConnectError(
                f"upstream echo {value} {encoded} {basic}", request=request
            )
        return httpx.Response(
            200,
            request=request,
            json={
                "url": str(request.url),
                "authorization": request.headers["authorization"],
                "header": request.headers["x-token"],
            },
        )

    materializations = []
    original = RunOwnedOperationExecutor.materialize_secrets

    async def materialize(executor, request):
        materializations.append(request)
        return await original(executor, request)

    monkeypatch.setattr(RunOwnedOperationExecutor, "materialize_secrets", materialize)
    arguments = {
        "url": f"https://user:{reference}@example.com/path/{reference}?token={reference}",
        "headers": {"X-Token": reference.model_dump(mode="json")},
    }
    async with web_request_execution(
        tmp_path,
        arguments,
        transport=httpx.MockTransport(exchange),
        secrets={"request_token": value},
    ) as peer:
        metadata = await peer.start()
        if fail:
            with pytest.raises(OperationFailed):
                await peer.result()
        else:
            result = await peer.result()
            assert result["status_code"] == 200
        assert len(materializations) == 1
        [request] = received
        assert request.headers["authorization"] == basic
        assert request.headers["x-token"] == value
        assert request.url.params["token"] == value
        assert set(metadata) == {"operation_id", "request_id", "method", "url"}
        assert peer.operation_id is not None
        completion = peer.boundary.state.operations.require(peer.operation_id)
        assert str(completion.operation_id) == metadata["operation_id"]
        serialized = completion.model_dump_json()
        for hidden in (value, encoded, basic):
            assert hidden not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_request_materializes_once_and_masks_basic_encoded_and_error_echoes(
    tmp_path, fail, monkeypatch
):
    await _request_materialization_echo(tmp_path, fail=fail, monkeypatch=monkeypatch)


async def _web_materialization_diagnostic():
    with TemporaryDirectory(prefix="perdura-web-materialize-") as root:
        for fail in (False, True):
            with pytest.MonkeyPatch.context() as monkeypatch:
                await _request_materialization_echo(
                    Path(root) / str(fail), fail=fail, monkeypatch=monkeypatch
                )


if __name__ == "__main__":
    asyncio.run(_web_materialization_diagnostic())


async def _backend_results(provider, clients, query, num, key, egress):
    driver = WebSearchDriver(host_egress=egress)
    prepared = PreparedWebSearch(
        query=query,
        num_results=num,
        provider=SearchProviderConfig(provider=provider, api_key=key),
        host_admission=PreparedSearchFixture(provider, key).host_admission,
    )
    with patch.object(
        WebClients,
        "get_search",
        lambda self, egress, endpoint: clients.get_search(egress, endpoint),
    ):
        try:
            result = await driver.run(
                prepared, deadline=LocalDeadline(asyncio.get_running_loop().time() + 30)
            )
            return result.results
        finally:
            await driver.shutdown()
