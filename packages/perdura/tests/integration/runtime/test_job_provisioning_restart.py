"""Native Context provisioning and Run admission survive SQLite recovery."""

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.instance_rows import views
from helpers.native_external_runs import native_external_runs
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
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


def _intent(context_id: ContextId, parent_id: ContextId) -> ContextProvisioningIntent:
    return ContextProvisioningIntent(
        context_id=context_id,
        parent_context_id=parent_id,
        layer=AgentRole.PERSONAL if parent_id is None else AgentRole.WORKSPACE,
        source_context_id=parent_id,
        operation_id=OperationId(f"create:{context_id}"),
        title="Recoverable Context",
        instructions="Keep committed owner facts through a host restart",
        initial_declarations=ContextDeclarations(),
        initial_responsible=responsible_descriptor(context_id),
        parent_endpoint=responsible_descriptor(parent_id),
    )


def _settings_command(
    opened, context_id: ContextId, command_id: str, model_id: str
) -> Command:
    state = opened.contexts.resident_state(context_id)
    if state is None:
        raise ContextRuntimeUnavailableError(context_id)
    command_identity = CommandId(command_id)
    return Command(
        command_id=command_identity,
        name=CHANGE_CONTEXT_SETTINGS,
        data=ChangeContextSettings(
            context_id=context_id,
            expected_revision=state.record.revision,
            settings=ExecutionSettings(default_model_id=model_id),
            message_id=derive_message_id(command_identity, 0),
            occurred_at=opened.instance.command_time(),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test.context-provisioning"),
            ),
        ),
    )


@pytest.mark.anyio
async def test_context_provisioning_and_opened_fact_survive_recovery(
    tmp_path: Path,
) -> None:
    owner = ContextId("recoverable-child")
    async with native_external_runs(tmp_path) as first:
        parent = first.instance.state.contexts.personal_context_id
        if parent is None:
            raise ValueError("The actual Instance must have its personal Context")
        intent = _intent(owner, parent)
        ready = await first.provisioning.create(intent)
        state = await first.contexts.snapshot(owner)
        instance_state = first.instance.state

        assert ready.intent == intent
        assert ready.phase.value == "ready"
        assert ready.opened_message_id == state.record.opened_message_id
        assert await first.provisioning.create(intent) == ready

    async with native_external_runs(tmp_path, recover=True) as restarted:
        assert views(restarted.instance.state) == views(instance_state)
        assert await restarted.provisioning.create(intent) == ready
        assert await restarted.contexts.snapshot(owner) == state
        assert (await restarted.contexts.snapshot(owner)).runs == ()


@pytest.mark.anyio
async def test_context_settings_retry_and_recovery_keep_one_canonical_receipt(
    tmp_path: Path,
) -> None:
    owner = ContextId("settings-retry-owner")
    async with native_external_runs(tmp_path) as first:
        parent = first.instance.state.contexts.personal_context_id
        if parent is None:
            raise ValueError("The actual Instance must have its personal Context")
        await first.provisioning.create(_intent(owner, parent))
        command = _settings_command(first, owner, "same-settings", "stable-model")
        receipt = await first.contexts.submit(
            owner, command, deadline=create_local_deadline(5)
        )
        assert (
            await first.contexts.submit(
                owner, command, deadline=create_local_deadline(5)
            )
            == receipt
        )
        committed = await first.contexts.snapshot(owner)

    async with native_external_runs(tmp_path, recover=True) as restarted:
        assert (
            await restarted.contexts.submit(
                owner, command, deadline=create_local_deadline(5)
            )
            == receipt
        )
        recovered = await restarted.contexts.snapshot(owner)
        assert recovered == committed
        assert recovered.record.declarations.settings.default_model_id == (
            "stable-model"
        )


@pytest.mark.anyio
async def test_context_creation_without_a_model_is_refused_before_owner_creation(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path) as opened:
        before = opened.instance.state
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "context-without-model"},
            json={
                "instructions": "A Context needs an effective model",
                "spec": {
                    "mcp_servers": [],
                    "sandbox": "workspace-write",
                },
            },
        )

        assert response.status_code == 422
        assert opened.instance.state == before
        personal_context_id = before.contexts.personal_context_id
        if personal_context_id is None:
            raise ValueError("The actual Instance must have its personal Context")
        assert (await opened.contexts.snapshot(personal_context_id)).runs == ()
