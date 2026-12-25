"""Loaded primitives read exact canonical records through typed VFS effects."""

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import anyio
import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot, load_builtin_plugin
from helpers.code_call_operations import (
    CodeCallContext,
    CodeCallPorts,
    installed_runtime,
    open_code_call_context,
    records_shell_handle,
)
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.execution.run_owned_operations import OperationOperation, RunOperation
from perdura.abi.execution.syscall import (
    OperationPhase,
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
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.rows import CODE_RUN_RECORD
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    LogPosition,
    OperationId,
)


@pytest.fixture
async def code(tmp_path: Path) -> AsyncIterator[CodeCallContext]:
    opened = await open_code_call_context(tmp_path)
    try:
        yield opened
    finally:
        await opened.held.close()


def _loaded_operations(code: CodeCallContext):
    context_id = code.context_id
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
    configurations = installed_runtime(
        code, registry=registry, drivers=drivers, dispatcher=dispatcher
    )
    registrar = drivers.require_execution_registrar(
        RunOperation.CANONICAL_CODE.value,
        scope=(OwnerScopeKind.CONTEXT, str(context_id)),
    )
    registrations = tuple(registrar.ops())
    return dispatcher, {item.name: item for item in registrations}, configurations


async def _read_case(
    code: CodeCallContext,
    configurations: ContextRuntimeQueries,
    operation: RunOperation | OperationOperation,
    *,
    pending: bool = False,
    arguments: JsonObject | None = None,
) -> tuple[CodeCallPorts, JsonValue]:
    target: NativeOperationRecord | None = None
    if operation is RunOperation.CANONICAL_CODE:
        record = await code.rows(
            lambda rows: rows.get(CODE_RUN_RECORD, str(code.claim.code_run_id))
        )
        payload: JsonObject = {"step_id": str(code.claim.claim_id)}
        expected: JsonValue = {
            "code_run_id": str(record.code_run_id),
            "title": record.title,
            "canonical_code": "pass",
        }
    else:
        _, target, _ = await records_shell_handle(
            code, "target", result=None if pending else {"answer": 42}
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
    call = await code.records_call(
        operation.value,
        payload if arguments is None else arguments,
        phase=OperationPhase.EXECUTING,
    )
    executor = code.executor(call, services={"configurations": configurations})
    if target is not None:
        # No time passes between the dispatch of the Operation and this read.
        executor = replace(executor, clock=lambda: target.requested_at)
    return CodeCallPorts(executor), validate_json_value(
        expected, location="Operation fixture expected result"
    )


async def _deny_read(
    code: CodeCallContext, operation: RunOperation | OperationOperation
) -> None:
    target: PermissionObject = (
        ContextPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, context_id=code.context_id
        )
        if operation is RunOperation.CANONICAL_CODE
        else RuntimeResourcePermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=code.context_id,
            resource_kind="operation",
            resource_identity="target",
        )
    )
    await code.held.permits(
        ObjectPermissionRule(
            id="operator-none",
            object=target,
            level=PermissionLevel.NONE,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=code.context_id,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", [RunOperation.CANONICAL_CODE, *OperationOperation]
)
async def test_loaded_primitives_read_the_exact_recorded_value(
    code: CodeCallContext, operation: RunOperation | OperationOperation
) -> None:
    dispatcher, _, configurations = _loaded_operations(code)
    context, expected = await _read_case(code, configurations, operation)
    result = await dispatcher.dispatch(context.request, context)
    assert result.value == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", [RunOperation.CANONICAL_CODE, *OperationOperation]
)
async def test_a_stored_none_does_not_stop_an_in_sandbox_read(
    code: CodeCallContext, operation: RunOperation | OperationOperation
) -> None:
    dispatcher, _, configurations = _loaded_operations(code)
    context, expected = await _read_case(code, configurations, operation)
    await _deny_read(code, operation)
    result = await dispatcher.dispatch(context.request, context)
    assert result.value == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation", [RunOperation.CANONICAL_CODE, *OperationOperation]
)
async def test_a_prepared_read_rechecks_current_none_before_returning_the_value(
    code: CodeCallContext, operation: RunOperation | OperationOperation
) -> None:
    _, registrations, configurations = _loaded_operations(code)
    context, expected = await _read_case(code, configurations, operation)
    registration = registrations[operation.value]
    if registration.prepare is None:
        raise RuntimeError("A loaded read has no effect preparation")
    prepared = await registration.prepare(context.request.arguments, context)
    try:
        await _deny_read(code, operation)
        assert await prepared.invoke(context) == expected
    finally:
        prepared.close()


class _Waiting:
    def __init__(self) -> None:
        self.subscribed = anyio.Event()
        self.advanced = anyio.Event()
        self.closed = False

    def subscribe(self, context_id):
        del context_id
        self.subscribed.set()
        return self

    async def receive(self) -> LogPosition:
        await self.advanced.wait()
        return LogPosition(1)

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_a_waiting_result_rechecks_none_and_closes_its_subscription(
    code: CodeCallContext,
) -> None:
    waits = _Waiting()
    code.subscribe = waits.subscribe
    dispatcher, _, configurations = _loaded_operations(code)
    context, expected = await _read_case(
        code, configurations, OperationOperation.RESULT_READ, pending=True
    )
    found: list[object] = []

    async def read() -> None:
        result = await dispatcher.dispatch(context.request, context)
        found.append(result.value)

    async with anyio.create_task_group() as group:
        group.start_soon(read)
        await waits.subscribed.wait()
        await _deny_read(code, OperationOperation.RESULT_READ)
        await code.held.returns(
            await code.held.call(OperationId("target")), {"answer": 42}
        )
        waits.advanced.set()
    assert found == [expected]
    assert waits.closed


@pytest.mark.anyio
@pytest.mark.parametrize("provenance", ["partial", "forged"])
@pytest.mark.parametrize("operation", list(OperationOperation))
async def test_foreign_result_arguments_do_not_establish_returned_handle_ownership(
    code: CodeCallContext, provenance: str, operation: OperationOperation
) -> None:
    dispatcher, _, configurations = _loaded_operations(code)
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
        code,
        configurations,
        operation,
        arguments=arguments,
    )
    with pytest.raises(ContextAccessDenied):
        await dispatcher.dispatch(context.request, context)
