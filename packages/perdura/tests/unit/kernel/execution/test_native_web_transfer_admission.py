"""Native Web transfer effects retain their admitted scope and current refusals."""

from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.web_request_execution import NativeWebContexts, _WebBuiltinMaterializer
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    CodeRunOperationOrigin,
    OperationOrigin,
    OperationPhase,
    SyscallName,
    SyscallResult,
)
from perdura.abi.execution.web_transfer_admission import WebTransferAdmission
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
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
    WebRequestIdentity,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.context.code_run_state import CodeRunClaim, CodeRunId
from perdura.kernel.context.operation_state import (
    reduce_context_operations,
    syscall_origin_is_active,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    NativeOperationState,
    validate_native_source,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallSuccess,
    decide_record_request,
    record_handle_request,
)
from perdura.primitive.identities import (
    CommandId,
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


async def web_transfer_fixture(tmp_path: Path, *, request=False):
    boundary = NativeRunOperationBoundary(tmp_path)
    security = _Security(HostSecurity())
    executor = boundary.executor(
        "web.request_start" if request else "web.download",
        {"url": "https://download.test/file", **({"method": "GET"} if request else {})},
        operation_id=OperationId("download-source"),
    )

    executor = replace(
        executor,
        contexts=NativeWebContexts(boundary),
        services=replace(
            executor.services,
            configurations=ContextRuntimeQueries(
                NativeWebContexts(boundary),
                coordinator=boundary.coordinator,
                defaults=ExecutionSettings(),
                materializer=_WebBuiltinMaterializer(),
                security=lambda security=security: security.current,
            ),
        ),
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
    grant = await executor.prepare_web_transfer_admission(
        directory=directory, endpoint=endpoint, bindings=()
    )
    operation_id = OperationId("download-handle")
    await executor.submit_handle_operation(
        HandleOperationSubmission(
            operation_id=operation_id,
            identity=(
                WebRequestIdentity(
                    request_id="request", method="GET", url="https://download.test/file"
                )
                if request
                else WebDownloadIdentity(
                    download_id="download", url="https://download.test/file"
                )
            ),
            operation="web.request" if request else "web.download",
            timeout_seconds=30,
            host_admission=grant.admission,
        )
    )
    return boundary, executor, grant, operation_id, security


@pytest.mark.anyio
async def test_download_admission_requires_the_exact_code_run_claim(
    tmp_path: Path,
) -> None:
    _, _, grant, handle_id, _ = await web_transfer_fixture(tmp_path)
    legacy = grant.admission.model_dump(mode="json")
    assert "code_run_claim_id" not in legacy
    legacy.pop("run_id")
    legacy.pop("step_id")
    claim = MessageId("download-claim")
    admission = WebTransferAdmission.model_validate(
        {**legacy, "code_run_claim_id": claim}
    )

    def validate(origin: CodeRunOperationOrigin) -> None:
        validate_native_source(
            SyscallName("web.download"),
            admission,
            admission.source_operation_id,
            handle_id,
            handle_source_operation_id=admission.source_operation_id,
            context_id=admission.context_id,
            run_id=None,
            origin=origin,
        )

    validate(CodeRunOperationOrigin(claim_message_id=claim))
    with pytest.raises(ValueError, match="native Context or execution"):
        validate(CodeRunOperationOrigin(claim_message_id=MessageId("another-claim")))


@pytest.mark.anyio
async def test_native_download_registration_checks_the_recorded_source_phase(
    tmp_path: Path,
) -> None:
    boundary, _, grant, handle_id, _ = await web_transfer_fixture(tmp_path)
    state = boundary.state
    context_id = state.record.context_id
    claim_id = MessageId("code-download")
    origin = CodeRunOperationOrigin(claim_message_id=claim_id)
    legacy = grant.admission.model_dump(mode="json", exclude={"run_id", "step_id"})
    admission = WebTransferAdmission.model_validate(
        {**legacy, "code_run_claim_id": claim_id}
    )
    source = state.operations.require(admission.source_operation_id).model_copy(
        update={"run_id": None, "origin": origin}
    )
    handle = state.operations.require(handle_id)
    command = record_handle_request(
        source,
        HandleOperationSubmission(
            operation_id=handle_id,
            identity=WebDownloadIdentity(
                download_id="download", url="https://download.test/file"
            ),
            operation="web.download",
            timeout_seconds=30,
            host_admission=admission,
        ),
        admission=admission,
        requested_at=handle.requested_at,
    )
    queue = state.code_runs.model_copy(
        update={
            "running": (
                CodeRunClaim(
                    code_run_id=CodeRunId("download"),
                    context_id=context_id,
                    claim_id=claim_id,
                ),
            )
        },
    )

    def with_source(record: NativeOperationRecord):
        return state.model_copy(
            update={
                "code_runs": queue,
                "operations": NativeOperationState(operations=(record,)),
            }
        )

    candidate = with_source(source)
    allowed = syscall_origin_is_active(command, candidate)
    assert allowed
    (fact,) = decide_record_request(command, origin_is_active=allowed)
    committed = reduce_context_operations(candidate, fact)
    assert isinstance(committed, type(state))
    assert committed.operations.require(handle_id).origin == origin
    assert not syscall_origin_is_active(
        command,
        with_source(
            source.model_copy(update={"phase": OperationPhase.REQUEST_COMMITTED})
        ),
    )
    assert not syscall_origin_is_active(
        command,
        with_source(
            source.model_copy(
                update={
                    "origin": CodeRunOperationOrigin(
                        claim_message_id=MessageId("other")
                    )
                }
            )
        ),
    )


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
    tmp_path: Path, change: dict[str, object], active: bool
) -> None:
    boundary, _, grant, handle_id, _ = await web_transfer_fixture(tmp_path)
    state = boundary.state
    claim_id = MessageId("code-handle")
    source = state.operations.require(grant.admission.source_operation_id).model_copy(
        update={
            "run_id": None,
            "origin": CodeRunOperationOrigin(claim_message_id=claim_id),
        }
    )
    command = record_handle_request(
        source,
        HandleOperationSubmission(
            operation_id=handle_id,
            identity=WebDownloadIdentity(
                download_id="download", url="https://download.test/file"
            ),
            operation="subagent.run",
            timeout_seconds=None,
        ),
        admission=None,
        requested_at=OccurredAt(10),
    )
    candidate = state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={
                    "running": (
                        CodeRunClaim(
                            code_run_id=CodeRunId("handle"),
                            context_id=state.record.context_id,
                            claim_id=claim_id,
                        ),
                    )
                }
            ),
            "operations": NativeOperationState(
                operations=(source.model_copy(update=change),)
            ),
        }
    )
    assert syscall_origin_is_active(command, candidate) is active


@pytest.mark.anyio
async def test_settled_source_and_new_goal_do_not_erase_a_running_web_transfer_scope(
    tmp_path,
):
    boundary, executor, grant, operation_id, security = await web_transfer_fixture(
        tmp_path
    )
    await boundary.family.submit(
        Command(
            command_id=CommandId("source-settled"),
            name=RECORD_SYSCALL_SUCCESS,
            data=RecordSyscallSuccess(
                operation_id=executor.operation_id,
                message_id=MessageId("source-result"),
                occurred_at=OccurredAt(11),
                result=SyscallResult(value={"operation_id": str(operation_id)}),
            ),
        )
    )
    record = boundary.state.record
    boundary.state = boundary.state.model_copy(
        update={
            "record": record.model_copy(
                update={
                    "permission_goal_epoch": record.permission_goal_epoch + 1,
                }
            )
        }
    )
    job = executor.web_transfer_operation(operation_id, grant)
    await job.require_permissions((grant.admission.endpoint,))
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(PermissionDeniedError) as failure:
        await job.require_permissions((grant.admission.endpoint,))
    assert grant.admission.endpoint in failure.value.requirements


@pytest.mark.anyio
async def test_background_redirect_follows_the_network_switch(tmp_path):
    boundary, executor, grant, operation_id, security = await web_transfer_fixture(
        tmp_path
    )
    another = network_endpoint_requirement(
        NetworkDestinationRequirement(host="other.test", port=443),
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ,
    )
    commands_before = len(boundary.commands)
    await executor.web_transfer_operation(operation_id, grant).require_permissions(
        (another,)
    )
    assert len(boundary.commands) == commands_before
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(PermissionDeniedError) as failure:
        await executor.web_transfer_operation(operation_id, grant).require_permissions(
            (another,)
        )
    assert another in failure.value.requirements


@pytest.mark.anyio
@pytest.mark.parametrize("transfer_request", [False, True])
@pytest.mark.parametrize("change", ["namespace", "level"])
async def test_current_redirect_grant_cannot_change_the_transfer_route_or_variant(
    tmp_path, transfer_request, change
):
    boundary, executor, grant, operation_id, _security = await web_transfer_fixture(
        tmp_path, request=transfer_request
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
    before = len(boundary.commands)
    with pytest.raises(PermissionUnavailableError) as failure:
        await executor.web_transfer_operation(operation_id, grant).require_permissions(
            (endpoint,)
        )
    assert failure.value.requirements == (endpoint,)
    assert len(boundary.commands) == before


@pytest.mark.anyio
async def test_native_roundtrip_retains_web_transfer_source_without_public_projection(
    tmp_path,
):
    boundary, _, grant, operation_id, _security = await web_transfer_fixture(tmp_path)
    native = boundary.state.operations.require(operation_id)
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
async def test_network_off_never_stops_the_background_effect(tmp_path):
    boundary, executor, grant, operation_id, security = await web_transfer_fixture(
        tmp_path
    )
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(PermissionDeniedError) as failure:
        await executor.web_transfer_operation(operation_id, grant).require_permissions(
            (grant.admission.endpoint,)
        )
    assert grant.admission.endpoint in failure.value.requirements


@pytest.mark.anyio
async def test_network_off_on_request_refuses_a_background_attempt_without_asking(
    tmp_path,
):
    boundary, executor, grant, operation_id, security = await web_transfer_fixture(
        tmp_path
    )
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.ON_REQUEST)
    before = len(boundary.commands)
    with pytest.raises(PermissionUnavailableError) as failure:
        await executor.web_transfer_operation(operation_id, grant).require_permissions(
            (grant.admission.endpoint,)
        )
    assert failure.value.reason is PermissionUnavailableReason.SOURCE_NOT_LIVE
    assert len(boundary.commands) == before


@pytest.mark.anyio
async def test_a_stored_task_rule_does_not_keep_network_off_allowed(tmp_path):
    boundary, executor, grant, operation_id, security = await web_transfer_fixture(
        tmp_path
    )
    record = boundary.state.record
    boundary.state = boundary.state.model_copy(
        update={
            "record": record.model_copy(
                update={"permission_goal_epoch": record.permission_goal_epoch + 1}
            )
        }
    )
    security.current = HostSecurity(network=False, approval=ApprovalPolicy.NEVER)
    with pytest.raises(PermissionDeniedError) as failure:
        await executor.web_transfer_operation(operation_id, grant).require_permissions(
            (grant.admission.endpoint,)
        )
    assert grant.admission.endpoint in failure.value.requirements


@pytest.mark.anyio
async def test_arbitrary_request_requires_read_write_for_its_actual_endpoint(tmp_path):
    boundary, executor, grant, operation_id, _security = await web_transfer_fixture(
        tmp_path, request=True
    )
    assert grant.admission.endpoint.level is PermissionLevel.READ_WRITE
    await executor.web_transfer_operation(operation_id, grant).require_permissions(
        (grant.admission.endpoint,)
    )
    restored = NativeOperationRecord.model_validate_json(
        boundary.state.operations.require(operation_id).model_dump_json()
    )
    assert restored.host_admission == grant.admission
