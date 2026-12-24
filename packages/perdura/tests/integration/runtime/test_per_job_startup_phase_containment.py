"""Current owner isolation and Instance startup refusal boundaries."""

from functools import partial
from pathlib import Path

import pytest
from helpers.config_service import build_test_bootstrap_config
from helpers.context_execution import responsible_descriptor
from helpers.context_view import view_context
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.native_external_runs import native_external_runs
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_run_closing import ContextRunClosing
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    REQUEST_CONTEXT_CLOSE,
    FinalizeContextClose,
    RequestContextClose,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OperationId,
    RuntimeComponentId,
)

pytestmark = [
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]


def _intent(
    context_id: ContextId,
    parent_id: ContextId,
    *,
    layer: AgentRole = AgentRole.WORKSPACE,
) -> ContextProvisioningIntent:
    return ContextProvisioningIntent(
        context_id=context_id,
        parent_context_id=parent_id,
        layer=layer,
        source_context_id=parent_id,
        operation_id=OperationId(f"create:{context_id}"),
        title=str(context_id),
        instructions="Keep a sibling Context available through owner failure",
        initial_declarations=ContextDeclarations(),
        initial_responsible=responsible_descriptor(context_id),
        parent_endpoint=responsible_descriptor(parent_id),
    )


def _settings_command(opened, context_id: ContextId, key: str, model: str) -> Command:
    current = opened.contexts.resident_state(context_id)
    if current is None:
        raise ContextRuntimeUnavailableError(context_id)
    command_id = CommandId(key)
    return Command(
        command_id=command_id,
        name=CHANGE_CONTEXT_SETTINGS,
        data=ChangeContextSettings(
            context_id=context_id,
            expected_revision=current.record.revision,
            settings=ExecutionSettings(default_model_id=model),
            message_id=derive_message_id(command_id, 0),
            occurred_at=opened.instance.command_time(),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test.owner-containment"),
            ),
        ),
    )


def _reject_next_owner_commit(path: Path) -> None:
    with sqlite_transaction(path) as connection:
        connection.execute(
            """CREATE TRIGGER reject_next_owner_commit
               BEFORE UPDATE ON actor_state_root
               BEGIN SELECT RAISE(ABORT, 'injected Context owner commit failure'); END"""
        )


def _leaf_exceptions(error: BaseException):
    if isinstance(error, BaseExceptionGroup):
        for nested in error.exceptions:
            yield from _leaf_exceptions(nested)
    else:
        yield error


@pytest.mark.anyio
async def test_a_context_storage_fault_quarantines_only_its_owner(
    tmp_path: Path,
) -> None:
    broken, sibling = ContextId("broken-owner"), ContextId("healthy-sibling")
    async with native_external_runs(tmp_path) as opened:
        parent = opened.instance.state.contexts.personal_context_id
        if parent is None:
            raise ValueError("The actual Instance must have its personal Context")
        await opened.provisioning.create(_intent(broken, parent))
        await opened.provisioning.create(_intent(sibling, parent))
        before = await view_context(opened.contexts, broken)

        _reject_next_owner_commit(context_store_path(tmp_path, broken))
        with pytest.raises(ActorFaultedError):
            await opened.contexts.submit(
                broken,
                _settings_command(opened, broken, "broken-write", "not-committed"),
                deadline=create_local_deadline(5),
            )
        with pytest.raises(ContextRuntimeUnavailableError):
            await view_context(opened.contexts, broken)

        await opened.contexts.submit(
            sibling,
            _settings_command(opened, sibling, "sibling-write", "healthy"),
            deadline=create_local_deadline(5),
        )
        assert (
            await view_context(opened.contexts, sibling)
        ).record.declarations.settings.default_model_id == "healthy"
        assert opened.instance.control_plane_fault is None

        with sqlite_transaction(context_store_path(tmp_path, broken)) as connection:
            connection.execute("DROP TRIGGER reject_next_owner_commit")

    async with native_external_runs(tmp_path, recover=True) as restarted:
        assert await view_context(restarted.contexts, broken) == before
        assert (
            await view_context(restarted.contexts, sibling)
        ).record.declarations.settings.default_model_id == "healthy"


@pytest.mark.anyio
async def test_ancestor_repair_opens_only_the_parent_with_a_recorded_closure(
    tmp_path: Path,
) -> None:
    open_parent, open_child = ContextId("open-parent"), ContextId("open-child")
    closed_parent, old_child = ContextId("closed-parent"), ContextId("legacy-child")
    async with native_external_runs(tmp_path) as opened:
        personal = opened.instance.state.contexts.personal_context_id
        assert personal is not None
        for parent, child in ((open_parent, open_child), (closed_parent, old_child)):
            await opened.provisioning.create(_intent(parent, personal))
            await opened.provisioning.create(
                _intent(child, parent, layer=AgentRole.CHILD)
            )
        # The old close path committed the parent's transitions without
        # requesting closure of its child.
        source = RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test.legacy-close"),
        )
        for name, data_type in (
            (REQUEST_CONTEXT_CLOSE, RequestContextClose),
            (FINALIZE_CONTEXT_CLOSE, FinalizeContextClose),
        ):
            parent = await view_context(opened.contexts, closed_parent)
            command_id = CommandId(str(name))
            await opened.contexts.submit(
                closed_parent,
                Command(
                    command_id=command_id,
                    name=name,
                    data=data_type(
                        context_id=closed_parent,
                        expected_revision=parent.record.revision,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=opened.instance.command_time(),
                        source=source,
                    ),
                ),
                deadline=create_local_deadline(5),
            )
        assert (
            await view_context(opened.contexts, old_child)
        ).record.lifecycle is ContextLifecycle.OPEN

    class ExecutionWake:
        async def start(self, context_id: ContextId) -> None:
            pytest.fail(
                f"The ancestor repair must not start an execution: {context_id}"
            )

    async with native_external_runs(tmp_path, recover=True) as restarted:
        closing = ContextRunClosing(
            contexts=restarted.contexts,
            directory=lambda: restarted.instance.state.contexts,
            commands=restarted.commands,
            coordinator=restarted.coordinator,
            execution=ExecutionWake(),
            deadline=partial(create_local_deadline, 5),
            clock=restarted.instance.command_time,
        )
        await closing.repair_closed_ancestors(restarted.contexts.read_startup_lifecycle)
        with pytest.raises(ContextRuntimeUnavailableError):
            await view_context(restarted.contexts, open_parent)
        assert (
            await view_context(restarted.contexts, open_child)
        ).record.lifecycle is ContextLifecycle.OPEN
        assert (
            await view_context(restarted.contexts, old_child)
        ).record.lifecycle is ContextLifecycle.CLOSING


@pytest.mark.anyio
async def test_instance_plugin_binding_convergence_failure_refuses_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_convergence(self, runtime) -> None:
        del self, runtime
        raise RuntimeError("injected Instance plugin binding convergence failure")

    monkeypatch.setattr(PluginUseCases, "reconcile_builtin_bindings", fail_convergence)
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )

    with pytest.raises(ExceptionGroup) as raised:
        async with factory.open(
            config=build_test_bootstrap_config(),
            store_root=tmp_path,
            shutdown_deadline=1.0,
            backend_server_state=build_local_only_backend_server_state(),
        ):
            pytest.fail("Application readiness must follow Instance convergence")
    assert any(
        isinstance(error, RuntimeError)
        and "Instance plugin binding convergence failure" in str(error)
        for error in _leaf_exceptions(raised.value)
    )
