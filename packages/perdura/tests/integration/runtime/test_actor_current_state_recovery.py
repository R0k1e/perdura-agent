from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_view import view_context
from helpers.instance_actor import open_instance_log, running_instance
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.object_rows import stored_row
from perdura.infra.persistence.message_log.payload_bytes import encode_payload_bytes
from perdura.infra.runtime.actor_state_recovery import read_instance_rows
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
)
from perdura.kernel.messaging.command import (
    Command,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import (
    ActorCurrentStateInvalid,
    MessageLogDecodeFailed,
    StoredRowInvalid,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)

from packages.perdura.tests.helpers.actor_deadline import actor_test_deadline


async def _commit_seed(path: Path, seed: int) -> None:
    async with running_instance(path) as actor:
        await actor.ref.ask(
            Command(
                command_id=CommandId(f"set-seed-{seed}"),
                name=CHANGE_INSTANCE_SETTINGS_NAME,
                data=ChangeInstanceSettings(
                    patch=InstanceSettingsPatch(seed=seed),
                    message_id=MessageId(f"seed-{seed}"),
                    occurred_at=OccurredAt(1.0),
                    caused_by=None,
                ),
            ),
            deadline=actor_test_deadline(),
        )


def _stored_rows(path: Path) -> tuple[tuple[object, ...], ...]:
    with sqlite_transaction(path) as connection:
        return (
            *connection.execute("SELECT * FROM object ORDER BY number"),
            *connection.execute("SELECT seq, message_id FROM message_log"),
        )


@pytest.mark.anyio
async def test_store_admission_rejects_history_that_no_longer_decodes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    await _commit_seed(path, 73)
    with sqlite_transaction(path) as connection:
        connection.execute(
            """
            UPDATE message_log
            SET name = 'retired.message', data_json = ?
            WHERE seq = 1
            """,
            (encode_payload_bytes("not-json"),),
        )

    with pytest.raises(MessageLogDecodeFailed) as invalid:
        await open_instance_log(path)
    assert invalid.value.name == parse_message_name("retired.message")


@pytest.mark.anyio
async def test_store_admission_rejects_context_history_that_no_longer_decodes(
    tmp_path: Path,
) -> None:
    owner, sibling = ContextId("corrupt-history"), ContextId("healthy-history")
    async with native_external_runs(tmp_path) as opened:
        parent = opened.instance.state.contexts.personal_context_id
        if parent is None:
            raise ValueError("Native Instance has no personal Context")
        for identity in (owner, sibling):
            await opened.provisioning.create(
                ContextProvisioningIntent(
                    context_id=identity,
                    parent_context_id=parent,
                    layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                    operation_id=OperationId(f"provision:{identity}"),
                    title=str(identity),
                    instructions="Retain canonical current state and history",
                    initial_declarations=ContextDeclarations(),
                    initial_responsible=responsible_descriptor(identity),
                    parent_endpoint=responsible_descriptor(parent),
                )
            )
        provisioned = await view_context(opened.contexts, owner)
        await _change_context_settings(opened, owner, "before-corruption", "retained")
        committed = await view_context(opened.contexts, owner)
        assert committed.position == provisioned.position + 1
        assert committed.record.declarations.settings.default_model_id == "retained"

    path = context_store_path(tmp_path, owner)
    current_state_before = _stored_rows(path)
    with sqlite_transaction(path) as connection:
        connection.execute(
            """
            UPDATE message_log
            SET name = 'retired.message', data_json = ?
            """,
            (encode_payload_bytes("not-json"),),
        )

    async with native_external_runs(tmp_path, recover=True) as recovered:
        with pytest.raises(ContextRuntimeUnavailableError) as unavailable:
            await _open_the_owner(recovered, owner)
        cause = unavailable.value.__cause__
        assert isinstance(cause, MessageLogDecodeFailed)
        assert cause.name == parse_message_name("retired.message")
        with pytest.raises(ContextRuntimeUnavailableError) as retried:
            await _open_the_owner(recovered, owner)
        assert retried.value.__cause__ is cause
        assert _stored_rows(path) == current_state_before
        await _change_context_settings(
            recovered, sibling, "after-corruption", "healthy"
        )
        assert (
            await view_context(recovered.contexts, sibling)
        ).record.declarations.settings.default_model_id == "healthy"
        command_id = CommandId("instance-after-context-corruption")
        await recovered.instance.submit_instance(
            Command(
                command_id=command_id,
                name=CHANGE_INSTANCE_SETTINGS_NAME,
                data=ChangeInstanceSettings(
                    patch=InstanceSettingsPatch(default_model_id="healthy-instance"),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=recovered.instance.command_time(),
                    caused_by=None,
                ),
            )
        )
        assert recovered.instance.state.settings.default_model_id == "healthy-instance"
        assert recovered.instance.control_plane_fault is None


@pytest.mark.anyio
async def test_object_permission_updates_keep_their_authority_after_store_recovery(
    tmp_path: Path,
) -> None:
    owner = ContextId("permission-recovery")
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(owner),
        platform="email",
        profile_name="main",
        account_identity="agent@example.com",
        service_identity="imap.example.com",
    )
    counterpart = MessagingCounterpartPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        account=account,
        counterpart_kind=MessagingCounterpartKind.EMAIL,
        counterpart_id="person@example.com",
    )
    rules = (
        ObjectPermissionRule(
            id="account",
            object=account,
            level=PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.TASK,
            owner_context_id=owner,
            goal_epoch=0,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        ),
        ObjectPermissionRule(
            id="counterpart",
            object=counterpart,
            level=PermissionLevel.NONE,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=owner,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        ),
    )
    updated = (
        rules[0].model_copy(update={"level": PermissionLevel.READ_WRITE}),
        rules[1],
    )
    async with native_external_runs(tmp_path) as opened:
        parent = opened.instance.state.contexts.personal_context_id
        if parent is None:
            raise ValueError("Native Instance has no personal Context")
        await opened.provisioning.create(
            ContextProvisioningIntent(
                context_id=owner,
                parent_context_id=parent,
                layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                operation_id=OperationId("provision-permission-recovery"),
                title="Permission recovery",
                instructions="Retain current permission decisions",
                initial_declarations=ContextDeclarations(
                    permissions=PermissionConfiguration(rules=rules)
                ),
                initial_responsible=responsible_descriptor(owner),
                parent_endpoint=responsible_descriptor(parent),
            )
        )
        state = await view_context(opened.contexts, owner)
        command_id = CommandId("update-permission-level")
        await opened.contexts.submit(
            owner,
            Command(
                command_id=command_id,
                name=CommandName("context.change_permissions"),
                data=ChangeContextPermissions(
                    context_id=owner,
                    expected_revision=state.record.revision,
                    permissions=PermissionConfiguration(rules=updated),
                    edit_intent_digest=None,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=opened.instance.command_time(),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test.actor-current-state"),
                    ),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        committed = await view_context(opened.contexts, owner)
        assert committed.record.declarations.permissions.rules == updated

    async with native_external_runs(tmp_path, recover=True) as recovered:
        async with recovered.coordinator.hold():
            restored = await view_context(recovered.contexts, owner)
            lineage = await recovered.configurations.lineage_for_held(
                await recovered.contexts.now(owner)
            )
            write = PermissionRequirement(
                object=account, level=PermissionLevel.READ_WRITE
            )
            forbidden = PermissionRequirement(
                object=counterpart, level=PermissionLevel.READ
            )
            decision = resolve_context_permissions(
                lineage,
                (write, forbidden),
                goal_epoch=restored.record.permission_goal_epoch,
                ownership=(forbidden,),
            )
        assert restored.record.declarations.permissions.rules == updated
        assert restored.position == committed.position
        assert decision.allowed == (write,)
        assert decision.denied == (forbidden,)


@pytest.mark.anyio
async def test_corrupt_context_current_state_quarantines_only_its_owner(
    tmp_path: Path,
) -> None:
    owner, sibling = (
        ContextId("corrupt-current-state"),
        ContextId("healthy-current-state"),
    )
    async with native_external_runs(tmp_path) as opened:
        parent = opened.instance.state.contexts.personal_context_id
        if parent is None:
            raise ValueError("Native Instance has no personal Context")
        for identity in (owner, sibling):
            await opened.provisioning.create(
                ContextProvisioningIntent(
                    context_id=identity,
                    parent_context_id=parent,
                    layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                    operation_id=OperationId(f"provision:{identity}"),
                    title=str(identity),
                    instructions="Keep Context current-state failure owner-local",
                    initial_declarations=ContextDeclarations(),
                    initial_responsible=responsible_descriptor(identity),
                    parent_endpoint=responsible_descriptor(parent),
                )
            )
        await _change_context_settings(opened, owner, "before-corruption", "owner")
        await _change_context_settings(
            opened, sibling, "sibling-before-corruption", "sibling"
        )

    owner_path = context_store_path(tmp_path, owner)
    with sqlite_transaction(owner_path) as connection:
        connection.execute(
            """
            UPDATE object
            SET body = CAST('{"corrupt": true}' AS BLOB)
            WHERE kind = 'context'
            """
        )

    async with native_external_runs(tmp_path, recover=True) as recovered:
        with pytest.raises(ContextRuntimeUnavailableError) as unavailable:
            await _open_the_owner(recovered, owner)
        cause = unavailable.value.__cause__
        assert isinstance(cause, StoredRowInvalid)
        with pytest.raises(ContextRuntimeUnavailableError) as retried:
            await _open_the_owner(recovered, owner)
        assert retried.value.__cause__ is cause
        with sqlite_transaction(owner_path) as connection:
            corrupt_payload = connection.execute(
                """
                SELECT body FROM object WHERE kind = 'context'
                """
            ).fetchone()
        assert corrupt_payload == (b'{"corrupt": true}',)
        assert (
            await view_context(recovered.contexts, sibling)
        ).record.declarations.settings.default_model_id == "sibling"
        await _change_context_settings(
            recovered, sibling, "sibling-after-corruption", "still-healthy"
        )
        assert (
            await view_context(recovered.contexts, sibling)
        ).record.declarations.settings.default_model_id == "still-healthy"
        assert recovered.instance.control_plane_fault is None


async def _open_the_owner(opened: NativeExternalRuns, owner: ContextId) -> None:
    """Send a Command, which opens the owner; a read needs none."""

    command_id = CommandId("wakes-the-owner")
    await opened.contexts.submit(
        owner,
        Command(
            command_id=command_id,
            name=CHANGE_CONTEXT_SETTINGS,
            data=ChangeContextSettings(
                context_id=owner,
                expected_revision=0,
                settings=ExecutionSettings(default_model_id="never"),
                message_id=derive_message_id(command_id, 0),
                occurred_at=opened.instance.command_time(),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("test.actor-current-state"),
                ),
            ),
        ),
        deadline=actor_test_deadline(),
    )


async def _change_context_settings(
    opened: NativeExternalRuns, owner: ContextId, key: str, model: str
) -> None:
    state = await view_context(opened.contexts, owner)
    command_id = CommandId(key)
    await opened.contexts.submit(
        owner,
        Command(
            command_id=command_id,
            name=CHANGE_CONTEXT_SETTINGS,
            data=ChangeContextSettings(
                context_id=owner,
                expected_revision=state.record.revision,
                settings=ExecutionSettings(default_model_id=model),
                message_id=derive_message_id(command_id, 0),
                occurred_at=opened.instance.command_time(),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("test.actor-current-state"),
                ),
            ),
        ),
        deadline=actor_test_deadline(),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "key", "body"),
    [
        pytest.param(
            "settings", "singleton", '{"seed": "many"}', id="a_body_its_model_refuses"
        ),
        pytest.param("unknown", "singleton", "{}", id="a_kind_this_build_lacks"),
        pytest.param("settings", "another", "{}", id="a_key_its_body_does_not_name"),
    ],
)
async def test_a_row_that_does_not_read_refuses_the_store_and_is_not_rebuilt(
    tmp_path: Path, kind: str, key: str, body: str
) -> None:
    path = tmp_path / "domain.db"
    await _commit_seed(path, 73)
    with sqlite_transaction(path) as connection:
        changed = connection.execute(
            "UPDATE object SET kind = ?, key = ?, body = ?, checksum = ? "
            "WHERE kind = 'settings'",
            (kind, key, *stored_row(kind, key, body)),
        )
        assert changed.rowcount == 1
    before = _stored_rows(path)
    log = await open_instance_log(path)
    try:
        with pytest.raises(ActorCurrentStateInvalid):
            await read_instance_rows(log)
    finally:
        await log.close()
    assert _stored_rows(path) == before


pytestmark = pytest.mark.contract_family("runtime.storage")
