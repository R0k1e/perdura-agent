"""Prepared Shell resources use native ownership and current canonical policy.

Only the external Shell transport is recorded; permissions and handle admission
use the existing native command/reducer boundary.
"""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.handle_work import HandleWorkHost
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from helpers.prepared_shell_context import (
    recorded_shell_context,
    shell_context_resources,
)
from helpers.shell_filesystem_plan import compiled_shell_filesystem_plan
from helpers.shell_runtime import default_shell_runtime_services
from helpers.verified_routes import route_for
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.shell_runtime import (
    PersistentShellPort,
    ShellCancelOutcome,
    ShellRunningAs,
)
from perdura.abi.tool.handle_status import SessionState
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.abi.tool.results import ShellOutput, ShellOutputRun, ShellStream
from perdura.plugins.builtin.shell.driver import (
    ShellDriver,
)
from perdura.primitive.identities import ContextId, OperationId, RunId


async def shell_fixture(root: Path):
    boundary = NativeRunOperationBoundary(root)
    executor = boundary.executor("shell.spawn", {}, operation_id=OperationId("source"))
    native = NativeProviderContext(executor)
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = native.instance_id
    context.context_id = native.context_id
    context.run_id = native.run_id
    context.run_owned_operations = executor
    context.require_permissions = native.require_permissions

    @asynccontextmanager
    async def authorized(requirements, *, ownership=(), refusal_aliases=(), verify=()):
        await executor.require_permissions(
            requirements,
            reason="Use the exact prepared Shell resource",
            ownership=ownership,
            refusal_aliases=refusal_aliases,
        )
        yield compiled_shell_filesystem_plan(root=root)

    @asynccontextmanager
    async def authorized_routes(
        requirements, *, ownership=(), refusal_aliases=(), verify=(), read=()
    ):
        await executor.require_permissions(
            requirements,
            reason="Use the exact prepared Shell resource",
            ownership=ownership,
            refusal_aliases=refusal_aliases,
        )
        yield (
            compiled_shell_filesystem_plan(root=root),
            tuple(route_for(source) for source in read),
        )

    context.authorized_execution = authorized
    context.authorized_execution_routes = authorized_routes
    transport = MagicMock(spec=PersistentShellPort)
    transport.stop = AsyncMock()
    transport.get_cwd.return_value = str(root)
    transport.close_network_invocation.return_value = ()
    invocation = MagicMock()
    invocation.invocation_id = "invocation"
    invocation.completion = asyncio.get_running_loop().create_future()
    invocation.running_as = ShellRunningAs.PROCESS_GROUP
    invocation.output.return_value = ShellOutput(
        stdout="held",
        stderr="",
        order=(ShellOutputRun(stream=ShellStream.STDOUT, lines=1, at=1),),
    )

    async def spawn_with_fence(*args, before_release=None, **kwargs):
        if before_release is not None:
            await before_release()
        return invocation

    transport.spawn_with_env = AsyncMock(side_effect=spawn_with_fence)

    async def cancel(invocation_id: str) -> ShellCancelOutcome:
        invocation.completion.cancel()
        return ShellCancelOutcome.CANCELLED

    transport.cancel_invocation = AsyncMock(side_effect=cancel)
    launch = AsyncMock(return_value=transport)
    environment = MagicMock(
        wraps=default_shell_runtime_services().execution_environment
    )
    driver = ShellDriver(
        open_shell_session=launch,
        execution_environment=environment,
        boundary_violation_detector=MagicMock(return_value=None),
    )
    operations = HandleWorkHost()
    prepared_context = recorded_shell_context(
        workdir=root,
        context_id=native.context_id,
        run_id=native.run_id,
        operations=operations,
    )
    prepared_context.require_permissions = native.require_permissions
    prepared_context.authorized_execution = authorized
    prepared_context.authorized_execution_routes = authorized_routes
    context = prepared_context
    spawned = await operations.call(
        driver.prepare_spawn,
        "shell.spawn",
        {"session_id": "session", "command": ["printf", "held"]},
        context,
    )
    launch.reset_mock()
    environment.reset_mock()
    arguments = {
        "session_id": "session",
        "invocation_id": spawned["invocation_id"],
        "operation_id": spawned["operation_id"],
    }
    return (
        boundary,
        context,
        driver,
        transport,
        invocation,
        arguments,
        launch,
        environment,
    )


def set_rule(boundary, target, level):
    state = boundary.state
    rule = ObjectPermissionRule(
        id="current-shell-rule",
        object=target,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=state.record.context_id,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    boundary.state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "declarations": state.record.declarations.model_copy(
                        update={
                            "permissions": PermissionConfiguration(rules=(rule,)),
                        }
                    ),
                }
            )
        }
    )


@pytest.mark.parametrize(
    "method",
    (
        "prepare_invocation_cancel",
        "prepare_invocation_history",
        "prepare_invocation_observe",
        "prepare_session_history",
        "prepare_close",
    ),
)
async def test_preparation_has_no_effect_and_stored_none_does_not_stop_it(
    tmp_path: Path, method: str
):
    (
        boundary,
        context,
        driver,
        transport,
        invocation,
        args,
        launch,
        environment,
    ) = await shell_fixture(tmp_path)
    prepared = await getattr(driver, method)(args, context)
    launch.assert_not_awaited()
    environment.assert_not_called()
    transport.assert_not_called()
    transport.cancel_invocation.assert_not_awaited()
    transport.stop.assert_not_awaited()
    invocation.output.assert_not_called()
    set_rule(boundary, prepared.requirements[0].object, PermissionLevel.NONE)
    result = await prepared.invoke(context)
    if method == "prepare_invocation_cancel":
        assert result["cancelled"] is True
        transport.cancel_invocation.assert_awaited_with("invocation")
    elif method == "prepare_invocation_history":
        assert result["items"][0]["text"] == "held"
    elif method == "prepare_invocation_observe":
        assert result["stdout_tail"] == "held"
    elif method == "prepare_session_history":
        assert result["items"][0]["invocation_id"] == args["invocation_id"]
    elif method == "prepare_close":
        assert result["closed"] is True
        transport.stop.assert_awaited_once()
        assert not driver.holds(
            {"session_id": "session"}, context_id=context.context_id
        )
    else:
        raise AssertionError(method)
    prepared.close()
    if method != "prepare_close":
        assert driver.holds({"session_id": "session"}, context_id=context.context_id)
        transport.stop.assert_not_awaited()


async def test_foreign_context_cannot_prepare_an_owned_invocation_or_session(
    tmp_path: Path,
):
    _, context, driver, transport, invocation, args, _, _ = await shell_fixture(
        tmp_path
    )
    context.context_id = ContextId("foreign-context")
    for method in (driver.prepare_invocation_history, driver.prepare_session_history):
        with pytest.raises(PermissionError):
            await method(args, context)
    transport.stop.assert_not_awaited()
    invocation.output.assert_not_called()


async def test_history_and_observe_read_the_held_source_under_read_permission(
    tmp_path: Path,
):
    boundary, context, driver, transport, invocation, args, _, _ = await shell_fixture(
        tmp_path
    )
    history = await driver.prepare_invocation_history(args, context)
    assert history.requirements[0].level is PermissionLevel.READ
    set_rule(boundary, history.requirements[0].object, PermissionLevel.READ)
    result = await history.invoke(context)
    assert result["items"][0]["text"] == "held"
    observe = await driver.prepare_invocation_observe(args, context)
    assert observe.requirements[0].level is PermissionLevel.READ
    assert (await observe.invoke(context))["stdout_tail"] == "held"
    session_history = await driver.prepare_session_history(args, context)
    assert session_history.requirements[0].level is PermissionLevel.READ
    assert (await session_history.invoke(context))["items"][0]["invocation_id"] == args[
        "invocation_id"
    ]
    assert invocation.output.call_count == 2
    transport.cancel_invocation.assert_not_awaited()
    transport.stop.assert_not_awaited()


async def test_owned_cancel_and_close_require_write_effects_and_preserve_close(
    tmp_path: Path,
):
    boundary, context, driver, transport, _, args, _, _ = await shell_fixture(tmp_path)
    cancel = await driver.prepare_invocation_cancel(args, context)
    assert cancel.requirements[0].level is PermissionLevel.READ_WRITE
    set_rule(boundary, cancel.requirements[0].object, PermissionLevel.READ_WRITE)
    assert (await cancel.invoke(context))["cancelled"] is True
    transport.cancel_invocation.assert_awaited_with("invocation")
    close = await driver.prepare_close(args, context)
    assert close.requirements[0].level is PermissionLevel.READ_WRITE
    set_rule(boundary, close.requirements[0].object, PermissionLevel.READ_WRITE)
    assert (await close.invoke(context))["closed"] is True
    transport.stop.assert_awaited_once()
    assert not driver.holds({"session_id": "session"}, context_id=context.context_id)
    close.close()
    transport.stop.assert_awaited_once()


@pytest.mark.parametrize("operation", ("external", "sudo"))
async def test_only_a_sudo_command_follows_a_principal_that_changed_before_it_started(
    tmp_path: Path, operation: str
):
    _, context, _, _, _, _, launch, environment = await shell_fixture(tmp_path)
    start = AsyncMock(side_effect=RuntimeError("the process started"))
    driver = ShellDriver(
        open_shell_session=launch,
        execution_environment=environment,
        boundary_violation_detector=MagicMock(return_value=None),
        open_task_shell_process=start,
        open_external_shell_process=start,
    )

    @asynccontextmanager
    async def approved(requirements, **_):
        yield compiled_shell_filesystem_plan(root=tmp_path)

    @asynccontextmanager
    async def approved_routes(requirements, *, read=(), **_):
        yield (
            compiled_shell_filesystem_plan(root=tmp_path),
            tuple(route_for(source) for source in read),
        )

    context.authorized_execution = approved
    context.authorized_execution_routes = approved_routes
    prepare = (
        driver.prepare_external if operation == "external" else driver.prepare_sudo
    )
    prepared = await prepare(
        {"command": ["true"], "justification": "Exercise a changed principal"}, context
    )
    granted = prepared.requirements[0].object
    environment.side_effect = lambda kind, ctx: granted.model_copy(
        update={"principal_identity": "another-principal"}
    )

    if operation == "external":
        with pytest.raises(PermissionError, match="principal has changed"):
            await prepared.begin(context)
        start.assert_not_awaited()
    else:
        with pytest.raises(RuntimeError, match="the process started"):
            await prepared.begin(context)
    prepared.close()


async def test_caller_mutation_cannot_redirect_the_frozen_invocation(tmp_path: Path):
    _, context, driver, _, invocation, arguments, _, _ = await shell_fixture(tmp_path)
    prepared = await driver.prepare_invocation_history(arguments, context)
    arguments.update(
        operation_id="another-operation", invocation_id="another-invocation"
    )
    assert (await prepared.invoke(context))["items"][0]["text"] == "held"
    invocation.output.assert_called_once()
    prepared.close()


@pytest.mark.parametrize(
    "method",
    (
        "prepare_invocation_cancel",
        "prepare_invocation_observe",
        "prepare_close",
    ),
)
async def test_foreign_context_cannot_cancel_observe_or_close_an_owned_session(
    tmp_path: Path, method: str
):
    _, context, driver, transport, _, args, _, _ = await shell_fixture(tmp_path)
    owner = context.context_id
    context.context_id = ContextId("foreign-context")
    with pytest.raises(PermissionError):
        await getattr(driver, method)(args, context)
    transport.stop.assert_not_awaited()
    transport.cancel_invocation.assert_not_awaited()
    assert driver.holds({"session_id": "session"}, context_id=owner)
    assert not driver.holds(
        {"session_id": "session"}, context_id=ContextId("foreign-context")
    )


async def test_a_closed_shell_session_refuses_a_later_observation(tmp_path: Path):
    _, context, driver, transport, _, args, _, _ = await shell_fixture(tmp_path)
    await (await driver.prepare_close({"session_id": "session"}, context)).invoke(
        context
    )
    transport.stop.reset_mock()
    with pytest.raises(ResourceClosed) as raised:
        prepared = await driver.prepare_invocation_observe(args, context)
        await prepared.invoke(context)
    assert raised.value.reason is SessionState.CLOSED
    assert not driver.holds({"session_id": "session"}, context_id=context.context_id)
    transport.stop.assert_not_awaited()


async def test_a_closed_shell_session_refuses_a_fresh_history_read_as_closed(
    tmp_path: Path,
):
    _, context, driver, _, _, args, _, _ = await shell_fixture(tmp_path)
    await (await driver.prepare_close({"session_id": "session"}, context)).invoke(
        context
    )
    with pytest.raises(ResourceClosed):
        await driver.prepare_session_history(args, context)


async def test_a_shell_session_records_who_closed_it_and_hides_it_from_others(
    tmp_path: Path,
):
    _, context, driver, _, _, _, _, _ = await shell_fixture(tmp_path)
    identity = {"session_id": "session"}
    assert driver.recorded_end(identity, context_id=context.context_id) is None
    await (await driver.prepare_close(identity, context)).invoke(context)

    assert (
        driver.recorded_end(identity, context_id=context.context_id)
        is SessionState.CLOSED
    )
    assert driver.recorded_end(identity, context_id=ContextId("foreign")) is None
    assert (
        driver.recorded_end({"session_id": "never"}, context_id=context.context_id)
        is None
    )


async def test_a_held_shell_session_serves_a_later_execution_of_its_context(
    tmp_path: Path,
):
    _, context, driver, _, _, args, _, _ = await shell_fixture(tmp_path)
    context.run_id = RunId("later-run")
    prepared = await driver.prepare_session_history(args, context)
    assert (await prepared.invoke(context))["items"][0]["invocation_id"] == args[
        "invocation_id"
    ]
    assert driver.holds({"session_id": "session"}, context_id=context.context_id)
    prepared.close()


@pytest.fixture(autouse=True)
def shell_sources():
    with shell_context_resources():
        yield
