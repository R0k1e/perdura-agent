"""Loaded primitives read exact canonical records through typed VFS effects."""

from pathlib import Path

import anyio
import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot, load_builtin_plugin
from helpers.native_handle_result import native_handle_result
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.execution.run_owned_operations import OperationOperation, RunOperation
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallResult,
)
from perdura.abi.json import JsonObject, JsonValue, validate_json_value
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginInstanceKey
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionObject,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    RuntimeResourcePermissionObject,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)


def _loaded_operations(boundary: NativeRunOperationBoundary):
    context_id = boundary.template.context_id
    dispatcher = VFSDispatcher()
    registry = PluginRegistry()
    drivers = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    context = PluginContext(
        plugin_name="runtime",
        instance_key=PluginInstanceKey(
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id=str(context_id),
            name="primitives",
            plugin_version=str(
                next(
                    item.manifest.version
                    for item in builtin_plugin_package_snapshot()
                    if item.manifest.name == "primitives"
                )
            ),
        ),
        registry=registry,
        driver_registry=drivers,
        egress=host_configured_egress,
        shell_runtime=default_shell_runtime_services(),
    )
    status = load_builtin_plugin(context, "primitives")
    assert status.status is PluginLoadStatus.LOADED, status.error
    shell_package = next(
        item
        for item in builtin_plugin_package_snapshot()
        if item.manifest.name == "tool-shell"
    )
    shell_context = PluginContext(
        plugin_name="runtime",
        instance_key=PluginInstanceKey(
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id=str(context_id),
            name="tool-shell",
            plugin_version=str(shell_package.manifest.version),
        ),
        registry=registry,
        driver_registry=drivers,
        egress=host_configured_egress,
        shell_runtime=default_shell_runtime_services(),
    )
    shell_status = load_builtin_plugin(shell_context, "tool-shell")
    assert shell_status.status is PluginLoadStatus.LOADED, shell_status.error
    boundary.bind_installed_runtime(registry, drivers, dispatcher)
    registrar = drivers.require_execution_registrar(
        RunOperation.CANONICAL_CODE.value,
        scope=(OwnerScopeKind.CONTEXT, str(context_id)),
    )
    registrations = tuple(registrar.ops())
    return dispatcher, {item.name: item for item in registrations}


def _settle_target(boundary: NativeRunOperationBoundary) -> None:
    target = boundary.state.operations.require(OperationId("target"))
    settled = target.model_copy(
        update={
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "result": SyscallResult(value={"answer": 42}),
            "terminal_message_id": MessageId("target-settled"),
            "terminal_at": OccurredAt(2),
        }
    )
    boundary.state = boundary.state.model_copy(
        update={
            "operations": boundary.state.operations.model_copy(
                update={
                    "operations": tuple(
                        settled if item.operation_id == target.operation_id else item
                        for item in boundary.state.operations.operations
                    )
                }
            )
        }
    )


async def _read_case(
    boundary: NativeRunOperationBoundary,
    operation: RunOperation | OperationOperation,
    *,
    pending: bool = False,
    arguments: JsonObject | None = None,
) -> tuple[NativeProviderContext, JsonValue]:
    if operation is RunOperation.CANONICAL_CODE:
        step_id = run_by_id(boundary.state, boundary.template.run_id).step_ids[0]
        payload: JsonObject = {"step_id": str(step_id)}
        expected: JsonValue = {"step_id": str(step_id), "canonical_code": "pass"}
    else:
        await native_handle_result(
            boundary,
            source_operation_id=OperationId("target-source"),
            operation_id=OperationId("target"),
            result=None if pending else {"answer": 42},
        )
        if operation is OperationOperation.STATE_READ:
            payload = {"operation_id": "target"}
            expected = {
                "outcome": None if pending else "succeeded",
                "elapsed_seconds": 0,
                "deadline_seconds": None,
                "read": False,
            }
        else:
            payload = {
                "operation_id": "target",
                "settle_seconds": None if pending else 0,
            }
            expected = {
                "kind": "succeeded",
                "result": {"value": {"answer": 42}, "committed_message_ids": []},
            }
    executor = boundary.executor(
        operation.value,
        payload if arguments is None else arguments,
        operation_id=OperationId("read"),
    )
    return NativeProviderContext(executor), validate_json_value(
        expected, location="Operation fixture expected result"
    )


def _deny_read(
    boundary: NativeRunOperationBoundary, operation: RunOperation | OperationOperation
) -> None:
    target: PermissionObject = (
        ContextPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, context_id=boundary.template.context_id
        )
        if operation is RunOperation.CANONICAL_CODE
        else RuntimeResourcePermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=boundary.template.context_id,
            resource_kind="operation",
            resource_identity="target",
        )
    )
    record = boundary.state.record
    rule = ObjectPermissionRule(
        id="operator-none",
        object=target,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=record.context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    declarations = record.declarations.model_copy(
        update={
            "permissions": record.declarations.permissions.model_copy(
                update={"rules": (*record.declarations.permissions.rules, rule)}
            )
        }
    )
    # The executor and ContextLivePermissions share this actual family holder.
    boundary.state = boundary.state.model_copy(
        update={"record": record.model_copy(update={"declarations": declarations})}
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", [RunOperation.CANONICAL_CODE, *OperationOperation]
)
async def test_loaded_primitives_read_the_exact_recorded_value(
    tmp_path: Path, operation: RunOperation | OperationOperation
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    dispatcher, _ = _loaded_operations(boundary)
    context, expected = await _read_case(boundary, operation)
    result = await dispatcher.dispatch(context.request, context)
    assert result.value == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", [RunOperation.CANONICAL_CODE, *OperationOperation]
)
async def test_a_stored_none_does_not_stop_an_in_sandbox_read(
    tmp_path: Path, operation: RunOperation | OperationOperation
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    dispatcher, _ = _loaded_operations(boundary)
    context, expected = await _read_case(boundary, operation)
    _deny_read(boundary, operation)
    result = await dispatcher.dispatch(context.request, context)
    assert result.value == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", [RunOperation.CANONICAL_CODE, *OperationOperation]
)
async def test_a_prepared_read_rechecks_current_none_before_returning_the_value(
    tmp_path: Path, operation: RunOperation | OperationOperation
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    _, registrations = _loaded_operations(boundary)
    context, expected = await _read_case(boundary, operation)
    registration = registrations[operation.value]
    if registration.prepare is None:
        raise RuntimeError("A loaded read has no effect preparation")
    prepared = await registration.prepare(context.request.arguments, context)
    try:
        _deny_read(boundary, operation)
        assert await prepared.invoke(context) == expected
    finally:
        prepared.close()


class _WaitingBoundary(NativeRunOperationBoundary):
    def __init__(self, root: Path):
        super().__init__(root)
        self.subscribed = anyio.Event()
        self.advanced = anyio.Event()
        self.closed = False

    def subscribe(self, context_id):
        if context_id != self.state.record.context_id:
            raise ValueError("Unknown Context")
        self.subscribed.set()
        return self

    async def receive(self) -> LogPosition:
        await self.advanced.wait()
        return LogPosition(1)

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_a_waiting_result_rechecks_none_and_closes_its_subscription(
    tmp_path: Path,
) -> None:
    boundary = _WaitingBoundary(tmp_path)
    dispatcher, _ = _loaded_operations(boundary)
    context, expected = await _read_case(
        boundary, OperationOperation.RESULT_READ, pending=True
    )
    found: list[object] = []

    async def read() -> None:
        result = await dispatcher.dispatch(context.request, context)
        found.append(result.value)

    async with anyio.create_task_group() as group:
        group.start_soon(read)
        await boundary.subscribed.wait()
        _deny_read(boundary, OperationOperation.RESULT_READ)
        _settle_target(boundary)
        boundary.advanced.set()
    assert found == [expected]
    assert boundary.closed


@pytest.mark.anyio
@pytest.mark.parametrize("provenance", ["partial", "forged"])
@pytest.mark.parametrize("operation", list(OperationOperation))
async def test_foreign_result_arguments_do_not_establish_returned_handle_ownership(
    tmp_path: Path, provenance: str, operation: OperationOperation
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    dispatcher, _ = _loaded_operations(boundary)
    arguments: JsonObject = {
        "operation_id": "target",
        "result_owner_context_id": "foreign-context",
    }
    if provenance == "forged":
        arguments.update(
            {
                "result_owner_run_id": "foreign-run",
                "result_source_operation_id": "unrecorded-creator",
            }
        )
    context, _ = await _read_case(
        boundary,
        operation,
        arguments=arguments,
    )
    with pytest.raises(ContextAccessDenied):
        await dispatcher.dispatch(context.request, context)
