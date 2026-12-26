"""Native Web transfer effects retain their admitted scope and current refusals."""

from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.code_call_operations import (
    CodeCallContext,
    communication_services,
    open_code_call_context,
)
from helpers.web_request_execution import _WebBuiltinMaterializer
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    CodeRunOperationOrigin,
    OperationAuthorization,
    OperationAuthorizationState,
    OperationOrigin,
    OperationPhase,
    SyscallName,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    NetworkNamespace,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.tool.handle_ready import (
    HandleOperationSubmission,
    WebDownloadIdentity,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import OPERATION, context_of
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    validate_native_source,
)
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallRequest,
    record_handle_request,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RequestId,
)


@dataclass
class _Security:
    current: HostSecurity


@pytest.fixture
async def opened(tmp_path: Path):
    """Transfers of one Context; its store closes with the test."""

    contexts: list[CodeCallContext] = []

    async def fixture(*, request: bool = False):
        context = await open_code_call_context(tmp_path)
        contexts.append(context)
        security = _Security(HostSecurity())
        queries = ContextRuntimeQueries(
            context,
            coordinator=context.coordinator,
            defaults=ExecutionSettings(),
            materializer=_WebBuiltinMaterializer(),
            security=lambda: security.current,
        )
        name = "web.request" if request else "web.download"
        source = await context.records_call(
            name,
            {
                "url": "https://download.test/file",
                **({"method": "GET"} if request else {}),
            },
            phase=OperationPhase.EXECUTING,
        )
        executor = context.executor(
            source,
            services={
                **communication_services(context),
                "configurations": queries,
                "live_permissions": ContextLivePermissions(context.context_id, queries),
            },
        )
        directory = PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=FilesystemNamespace.HOST,
                owner_context_id=None,
                path=str(tmp_path),
                extent=FilesystemObjectExtent.DIRECTORY,
            ),
            level=PermissionLevel.READ_WRITE,
        )
        endpoint = network_endpoint_requirement(
            NetworkDestinationRequirement(host="download.test", port=443),
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.TASK,
            level=PermissionLevel.READ_WRITE if request else PermissionLevel.READ,
        )
        grant = await executor.transfers.prepare(
            directory=directory, endpoint=endpoint, bindings=()
        )
        # A transfer runs as the work of its own call.
        operation_id = source.operation_id
        return context, executor, grant, operation_id, security

    try:
        yield fixture
    finally:
        for context in contexts:
            await context.held.close()


async def _call(context: CodeCallContext, operation_id: OperationId):
    held = await context.rows(lambda rows: rows.get(OPERATION, str(operation_id)))
    assert held is not None
    return held


def _submission(operation_id: str, *, admission=None, operation="web.download"):
    return HandleOperationSubmission(
        operation_id=OperationId(operation_id),
        identity=WebDownloadIdentity(
            download_id="download", url="https://download.test/file"
        ),
        operation=operation,
        timeout_seconds=None if admission is None else 30,
        host_admission=admission,
    )


def _handle(source, operation_id: str, *, admission=None, operation="web.download"):
    """The request of a Handle, with the transfer v0.1.4 recorded beside it."""

    request = record_handle_request(
        source,
        _submission(operation_id, operation=operation),
        requested_at=OccurredAt(10),
    )
    return RecordSyscallRequest.model_validate(
        {
            **dict(request),
            "host_admission": admission,
            "host_source_operation_id": None
            if admission is None
            else source.operation_id,
        }
    )


async def _records(context: CodeCallContext, request) -> None:
    await context.held.happens(
        RECORD_OPERATION,
        RecordOperation(
            operation_id=request.operation_id,
            occurred_at=request.occurred_at,
            request=request,
        ),
    )


async def _new_goal(context: CodeCallContext, source_id: OperationId) -> None:
    """The Context's goal moves on after the source call was granted under it."""

    def move(tx) -> None:
        held = context_of(tx)
        source = tx.get(OPERATION, str(source_id))
        granted = OperationAuthorization(
            state=OperationAuthorizationState.GRANTED,
            request_message_ids=(MessageId("granted"),),
            goal_epoch=held.permission_goal_epoch,
        )
        tx.put(source.model_copy(update={"authorization": granted}))
        tx.put(
            held.model_copy(
                update={"permission_goal_epoch": held.permission_goal_epoch + 1}
            )
        )

    await context.held.store.step(move)


@pytest.mark.anyio
async def test_download_admission_requires_the_exact_code_run_claim(opened) -> None:
    context, _, grant, _, _ = await opened()
    admission = grant.admission
    claim = context.claim.claim_id
    assert admission.code_run_claim_id == claim
    assert (admission.run_id, admission.step_id) == (None, None)

    def validate(origin: CodeRunOperationOrigin) -> None:
        validate_native_source(
            SyscallName("web.download"),
            admission,
            admission.source_operation_id,
            OperationId("download-handle"),
            handle_source_operation_id=admission.source_operation_id,
            context_id=admission.context_id,
            run_id=None,
            origin=origin,
        )

    validate(CodeRunOperationOrigin(claim_message_id=claim))
    with pytest.raises(ValueError, match="native Context or execution"):
        validate(CodeRunOperationOrigin(claim_message_id=MessageId("another-claim")))


@pytest.mark.anyio
async def test_a_transfer_gets_no_operation_beside_its_call(opened) -> None:
    context, executor, grant, call_id, _ = await opened()
    source = await _call(context, call_id)
    with pytest.raises(ContextAccessDenied, match="as the call that made it"):
        await executor.submit_handle_operation(
            _submission("second", admission=grant.admission)
        )
    with pytest.raises(ContextAccessDenied, match="as the call that made it"):
        executor.transfers.operation(OperationId("second"), grant)
    with pytest.raises(ContextCommandRefused):
        await _records(context, _handle(source, "second", admission=grant.admission))
    other = source.model_copy(
        update={"origin": CodeRunOperationOrigin(claim_message_id=MessageId("other"))}
    )
    # Another code's claim is refused before there is a request to record.
    with pytest.raises(ValueError, match="native Context or execution"):
        _handle(other, "from-other-code", admission=grant.admission)


def _validate_handle(origin: OperationOrigin) -> None:
    validate_native_source(
        SyscallName("subagent.run"),
        None,
        None,
        OperationId("handle"),
        handle_source_operation_id=OperationId("call"),
        context_id=ContextId("context"),
        run_id=None,
        origin=origin,
    )


def test_code_may_start_any_handle_and_an_app_port_none() -> None:
    _validate_handle(CodeRunOperationOrigin(claim_message_id=MessageId("claim")))
    with pytest.raises(ValueError, match="distinct invoking execution"):
        _validate_handle(
            AppPortOperationOrigin(
                context_id=ContextId("context"),
                declaring_context_id=ContextId("context"),
                name=PluginName("app"),
                version=PluginVersion("1.0.0"),
                content_digest=PluginContentDigest("0" * 64),
                activation_message_id=MessageId("activation"),
                port_name="port",
                call_id=RequestId("request"),
            )
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("change", "active"),
    [
        pytest.param({}, True, id="executing"),
        pytest.param(
            {"phase": OperationPhase.REQUEST_COMMITTED}, False, id="not-started"
        ),
        pytest.param(
            {
                "origin": CodeRunOperationOrigin(
                    claim_message_id=MessageId("another-claim")
                )
            },
            False,
            id="another-claim",
        ),
        pytest.param(
            {"operation_id": OperationId("another-call")}, False, id="missing"
        ),
    ],
)
async def test_a_handle_without_a_transfer_needs_its_executing_source(
    opened, change: dict[str, object], active: bool
) -> None:
    context, _, _, _, _ = await opened()
    source = await context.records_call(
        "subagent.run",
        phase=change.get("phase", OperationPhase.EXECUTING),
    )
    named = source.model_copy(
        update={key: value for key, value in change.items() if key != "phase"}
    )
    request = _handle(named, "handle", operation="subagent.run")
    if active:
        await _records(context, request)
        assert (await _call(context, request.operation_id)).origin == source.origin
    else:
        with pytest.raises(ContextCommandRefused):
            await _records(context, request)


@pytest.mark.anyio
async def test_new_code_and_a_new_goal_do_not_erase_a_running_web_transfer_scope(
    opened,
):
    context, executor, grant, operation_id, security = await opened()
    await context.held.runs("later-code", context.inference, turn=1)
    await _new_goal(context, executor.call.operation_id)
    job = executor.transfers.operation(operation_id, grant)
    await job.require_permissions((grant.admission.endpoint,))
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(PermissionDeniedError) as failure:
        await job.require_permissions((grant.admission.endpoint,))
    assert grant.admission.endpoint in failure.value.requirements


@pytest.mark.anyio
async def test_an_ended_transfer_may_do_nothing_more(opened) -> None:
    context, executor, grant, operation_id, _ = await opened()
    job = executor.transfers.operation(operation_id, grant)
    await context.held.returns(await _call(context, operation_id), "/a/file")
    with pytest.raises(PermissionUnavailableError) as failure:
        await job.require_permissions((grant.admission.endpoint,))
    assert failure.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE


@pytest.mark.anyio
async def test_background_redirect_follows_the_network_switch(opened):
    context, executor, grant, operation_id, security = await opened()
    another = network_endpoint_requirement(
        NetworkDestinationRequirement(host="other.test", port=443),
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ,
    )
    commands_before = len(context.commands)
    await executor.transfers.operation(operation_id, grant).require_permissions(
        (another,)
    )
    assert len(context.commands) == commands_before
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(PermissionDeniedError) as failure:
        await executor.transfers.operation(operation_id, grant).require_permissions(
            (another,)
        )
    assert another in failure.value.requirements


@pytest.mark.anyio
@pytest.mark.parametrize("transfer_request", [False, True])
@pytest.mark.parametrize("change", ["namespace", "level"])
async def test_current_redirect_grant_cannot_change_the_transfer_route_or_variant(
    opened, transfer_request, change
):
    context, executor, grant, operation_id, _security = await opened(
        request=transfer_request
    )
    endpoint = network_endpoint_requirement(
        NetworkDestinationRequirement(host="other.test", port=443),
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.HOST
        if change == "namespace"
        else NetworkNamespace.TASK,
        level=(PermissionLevel.READ if transfer_request else PermissionLevel.READ_WRITE)
        if change == "level"
        else grant.admission.endpoint.level,
    )
    before = len(context.commands)
    with pytest.raises(PermissionUnavailableError) as failure:
        await executor.transfers.operation(operation_id, grant).require_permissions(
            (endpoint,)
        )
    assert failure.value.requirements == (endpoint,)
    assert len(context.commands) == before


@pytest.mark.anyio
async def test_native_roundtrip_retains_web_transfer_source_without_public_projection(
    opened,
):
    """A download v0.1.4 recorded beside its call stays readable."""

    context, _, grant, call_id, _security = await opened()
    source = await _call(context, call_id)
    operation_id = OperationId("download-handle")
    request = _handle(source, operation_id, admission=grant.admission)
    native = NativeOperationRecord.model_validate(
        {
            **dict(source),
            "operation_id": operation_id,
            "request": request.request,
            "host_admission": request.host_admission,
            "host_source_operation_id": request.host_source_operation_id,
            "host_handle_source_operation_id": source.operation_id,
        }
    )
    restored = NativeOperationRecord.model_validate_json(native.model_dump_json())
    assert restored.host_admission == grant.admission
    assert restored.host_source_operation_id == grant.admission.source_operation_id
    assert restored.public_record().operation_id == operation_id
    assert restored.public_record().request.arguments == {
        "identity": {
            "kind": "web_download",
            "download_id": "download",
            "url": "https://download.test/file",
        }
    }


@pytest.mark.anyio
async def test_network_off_never_stops_the_background_effect(opened):
    context, executor, grant, operation_id, security = await opened()
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(PermissionDeniedError) as failure:
        await executor.transfers.operation(operation_id, grant).require_permissions(
            (grant.admission.endpoint,)
        )
    assert grant.admission.endpoint in failure.value.requirements


@pytest.mark.anyio
async def test_network_off_on_request_refuses_a_background_attempt_without_asking(
    opened,
):
    context, executor, grant, operation_id, security = await opened()
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.ON_REQUEST)
    before = len(context.commands)
    with pytest.raises(PermissionUnavailableError) as failure:
        await executor.transfers.operation(operation_id, grant).require_permissions(
            (grant.admission.endpoint,)
        )
    assert failure.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
    assert len(context.commands) == before


@pytest.mark.anyio
async def test_a_stored_task_rule_does_not_keep_network_off_allowed(opened):
    context, executor, grant, operation_id, security = await opened()
    await _new_goal(context, executor.call.operation_id)
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(PermissionDeniedError) as failure:
        await executor.transfers.operation(operation_id, grant).require_permissions(
            (grant.admission.endpoint,)
        )
    assert grant.admission.endpoint in failure.value.requirements


@pytest.mark.anyio
async def test_arbitrary_request_requires_read_write_for_its_actual_endpoint(opened):
    context, executor, grant, operation_id, _security = await opened(request=True)
    assert grant.admission.endpoint.level is PermissionLevel.READ_WRITE
    assert operation_id == executor.call.operation_id
    await executor.transfers.operation(operation_id, grant).require_permissions(
        (grant.admission.endpoint,)
    )
