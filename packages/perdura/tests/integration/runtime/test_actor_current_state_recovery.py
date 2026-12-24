from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.instance_state import build_empty_instance_state
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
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
from perdura.infra.persistence.message_log.payload_bytes import encode_payload_bytes
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.instance.definition_state import refuse_instance_object_fact_reducer
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
    InstanceSettingsState,
)
from perdura.kernel.instance.transitions import INSTANCE_TRANSITIONS
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import (
    ActorScope,
    Command,
    CommandDefinition,
    CommandDefinitionRegistry,
    FingerprintProjector,
)
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    MessageDefinitionPublicationLoader,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import (
    ActorCurrentStateInvalid,
    MessageLogDecodeFailed,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Result, Success

from packages.perdura.tests.helpers.actor_deadline import actor_test_deadline

_COMMAND_NAME = CommandName("instance.set_recovery_seed")
_MESSAGE_NAME = parse_message_name("instance.recovery_seed_set")


class _SetSeed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seed: int


class _SeedSet(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seed: int


def _fingerprint(data: BaseModel) -> BaseModel:
    return _SetSeed.model_validate(data)


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    _SetSeed.model_validate(data)
    InstanceState.model_validate(state)
    return True


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _SetSeed.model_validate(data)
    InstanceState.model_validate(state)
    return (
        Message(
            meta=MessageMeta(
                id=MessageId(f"seed-{command.seed}"),
                name=_MESSAGE_NAME,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:backend"),
                ),
                at=OccurredAt(1.0),
            ),
            data=_SeedSet(seed=command.seed),
        ),
    )


def _set_seed(settings: BaseModel, message: Message) -> BaseModel:
    payload = _SeedSet.model_validate(message.data)
    settings_data = InstanceSettingsState.model_validate(settings).model_dump(
        mode="python", round_trip=True
    )
    return InstanceSettingsState.model_validate({**settings_data, "seed": payload.seed})


_REFUSED_COMMAND_NAME = CommandName("instance.set_refused_seed")
_REFUSED_MESSAGE_NAME = parse_message_name("instance.refused_seed_set")


def _decide_refused(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = _SetSeed.model_validate(data)
    InstanceState.model_validate(state)
    return (
        Message(
            meta=MessageMeta(
                id=MessageId(f"refused-seed-{command.seed}"),
                name=_REFUSED_MESSAGE_NAME,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:backend"),
                ),
                at=OccurredAt(2.0),
            ),
            data=_SeedSet(seed=command.seed),
        ),
    )


def _refuse_seed(settings: BaseModel, message: Message) -> BaseModel:
    """Replace one node with a value its own model refuses.

    `model_copy(update=)` runs no validator, so the transition hands the writer
    a settings node whose `seed` is a string. This is the class the per-command
    check exists for: the node was replaced by this command, so the command has
    to be the one that refuses it.
    """

    _SeedSet.model_validate(message.data)
    return InstanceSettingsState.model_validate(settings).model_copy(
        update={"seed": "not-an-integer"},
    )


@pytest.fixture(autouse=True)
def _seed_transitions(monkeypatch: pytest.MonkeyPatch) -> None:
    """The settings object these test facts change, as a core fact declares it."""

    monkeypatch.setitem(INSTANCE_TRANSITIONS, _MESSAGE_NAME, ("settings", _set_seed))
    monkeypatch.setitem(
        INSTANCE_TRANSITIONS, _REFUSED_MESSAGE_NAME, ("settings", _refuse_seed)
    )


def _definitions() -> tuple[
    EffectiveMessageDefinitionRegistry,
    CommittedMessageDefinitionInstaller,
]:
    registry = MessageDefinitionRegistry()
    registry.register(
        MessageDefinition(
            name=_MESSAGE_NAME,
            scope=MessageScope.INSTANCE,
            payload=_SeedSet,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        )
    )
    registry.register(
        MessageDefinition(
            name=_REFUSED_MESSAGE_NAME,
            scope=MessageScope.INSTANCE,
            payload=_SeedSet,
            schema_version=SchemaVersion(1),
            reducer=refuse_instance_object_fact_reducer,
        )
    )
    registry.close()
    return compose_effective_message_definition_registry(registry)


def _commands() -> CommandDefinitionRegistry:
    registry = CommandDefinitionRegistry()
    registry.register(
        CommandDefinition(
            name=_COMMAND_NAME,
            actor_scope=ActorScope.INSTANCE,
            input_model=_SetSeed,
            fingerprint_projector=FingerprintProjector(
                projection_model=_SetSeed,
                covered_input_fields=("seed",),
                project=_fingerprint,
            ),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(_MESSAGE_NAME,),
        )
    )
    registry.register(
        CommandDefinition(
            name=_REFUSED_COMMAND_NAME,
            actor_scope=ActorScope.INSTANCE,
            input_model=_SetSeed,
            fingerprint_projector=FingerprintProjector(
                projection_model=_SetSeed,
                covered_input_fields=("seed",),
                project=_fingerprint,
            ),
            authorizer=_authorize,
            decision=_decide_refused,
            emitted_message_names=(_REFUSED_MESSAGE_NAME,),
        )
    )
    registry.close()
    return registry


class _NoPublications:
    async def load(
        self,
        message: Message,
        state: BaseModel,
    ) -> ValidatedMessageDefinitionPublication:
        del state
        raise AssertionError(
            "_NoPublications.load: unexpected definition publication; "
            f"message_id={message.meta.id!r}"
        )


def _publication_loader() -> MessageDefinitionPublicationLoader:
    return _NoPublications()


class _Observer:
    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        del through_position
        return Success(None)


async def _commit_seed(path: Path, seed: int) -> None:
    definitions, installer = _definitions()
    message_log = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    async with InstanceActor.running(
        message_log=message_log,
        commands=_commands(),
        message_definitions=definitions,
        publication_loader=_publication_loader(),
        publication_installer=installer,
        initial_state=build_empty_instance_state(),
        observer=_Observer(),
        mailbox_capacity=2,
    ) as actor:
        await actor.ref.ask(
            Command(
                command_id=CommandId(f"set-seed-{seed}"),
                name=_COMMAND_NAME,
                data=_SetSeed(seed=seed),
            ),
            deadline=actor_test_deadline(),
        )


def _stored_state(path: Path) -> tuple[tuple[object, ...], ...]:
    with sqlite_transaction(path) as connection:
        rows = connection.execute(
            """
            SELECT partition, record_key, ordinal, payload_json,
                   last_changed_position
            FROM actor_state_record
            ORDER BY partition, record_key
            """
        ).fetchall()
        high_water = connection.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM message_log"
        ).fetchone()
    return (*rows, high_water)


@pytest.mark.anyio
async def test_a_command_that_replaced_a_node_its_model_refuses_commits_nothing(
    tmp_path: Path,
) -> None:
    """COST-COMMIT-001: what the command replaced is what the command checks."""

    path = tmp_path / "domain.db"
    definitions, installer = _definitions()
    message_log = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    before = _stored_state(path)
    async with InstanceActor.running(
        message_log=message_log,
        commands=_commands(),
        message_definitions=definitions,
        publication_loader=_publication_loader(),
        publication_installer=installer,
        initial_state=build_empty_instance_state(),
        observer=_Observer(),
        mailbox_capacity=2,
    ) as actor:
        with pytest.raises(ValueError):
            await actor.ref.ask(
                Command(
                    command_id=CommandId("refused-seed"),
                    name=_REFUSED_COMMAND_NAME,
                    data=_SetSeed(seed=12),
                ),
                deadline=actor_test_deadline(),
            )
        assert _stored_state(path) == before
        # The Command was refused; the Actor was not, so it keeps serving.
        await actor.ref.ask(
            Command(
                command_id=CommandId("set-seed-13"),
                name=_COMMAND_NAME,
                data=_SetSeed(seed=13),
            ),
            deadline=actor_test_deadline(),
        )
    assert _stored_state(path) != before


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

    definitions, _installer = _definitions()
    with pytest.raises(MessageLogDecodeFailed) as invalid:
        await SQLiteMessageLog.open(
            path,
            definitions=definitions,
            scope=MessageScope.INSTANCE,
            owner_id=ActorStateOwnerId("local"),
        )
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
        provisioned = await opened.contexts.snapshot(owner)
        await _change_context_settings(opened, owner, "before-corruption", "retained")
        committed = await opened.contexts.snapshot(owner)
        assert committed.log_position == provisioned.log_position + 1
        assert committed.record.declarations.settings.default_model_id == "retained"

    path = context_store_path(tmp_path, owner)
    current_state_before = _stored_state(path)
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
            await recovered.contexts.snapshot(owner)
        cause = unavailable.value.__cause__
        assert isinstance(cause, MessageLogDecodeFailed)
        assert cause.name == parse_message_name("retired.message")
        with pytest.raises(ContextRuntimeUnavailableError) as retried:
            await recovered.contexts.snapshot(owner)
        assert retried.value.__cause__ is cause
        assert _stored_state(path) == current_state_before
        await _change_context_settings(
            recovered, sibling, "after-corruption", "healthy"
        )
        assert (
            await recovered.contexts.snapshot(sibling)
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
        state = await opened.contexts.snapshot(owner)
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
        committed = await opened.contexts.snapshot(owner)
        assert committed.record.declarations.permissions.rules == updated

    async with native_external_runs(tmp_path, recover=True) as recovered:
        async with recovered.coordinator.hold():
            restored = await recovered.contexts.snapshot(owner)
            lineage = await recovered.configurations.lineage_for_held(restored)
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
        assert restored.log_position == committed.log_position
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
            UPDATE actor_state_record
            SET payload_json = '{"corrupt": true}'
            WHERE partition = 'context.metadata'
            """
        )

    async with native_external_runs(tmp_path, recover=True) as recovered:
        with pytest.raises(ContextRuntimeUnavailableError) as unavailable:
            await recovered.contexts.snapshot(owner)
        cause = unavailable.value.__cause__
        assert isinstance(cause, ActorCurrentStateInvalid)
        assert "digest mismatch" in str(cause)
        with pytest.raises(ContextRuntimeUnavailableError) as retried:
            await recovered.contexts.snapshot(owner)
        assert retried.value.__cause__ is cause
        with sqlite_transaction(owner_path) as connection:
            corrupt_payload = connection.execute(
                """
                SELECT payload_json
                FROM actor_state_record
                WHERE partition = 'context.metadata'
                """
            ).fetchone()
        assert corrupt_payload == ('{"corrupt": true}',)
        assert (
            await recovered.contexts.snapshot(sibling)
        ).record.declarations.settings.default_model_id == "sibling"
        await _change_context_settings(
            recovered, sibling, "sibling-after-corruption", "still-healthy"
        )
        assert (
            await recovered.contexts.snapshot(sibling)
        ).record.declarations.settings.default_model_id == "still-healthy"
        assert recovered.instance.control_plane_fault is None


async def _change_context_settings(
    opened: NativeExternalRuns, owner: ContextId, key: str, model: str
) -> None:
    state = await opened.contexts.snapshot(owner)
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
    "case_value_1",
    [
        pytest.param(
            "\n            UPDATE actor_state_record\n            SET payload_json = '{\"seed\": 99}'\n            WHERE partition = 'instance.settings'\n            ",
            id="corrupt_current_state_refuses_recovery_without_history_fallback",
        ),
        pytest.param(
            "\n            UPDATE actor_state_record\n            SET ordinal = 9\n            WHERE partition = 'instance.settings'\n            ",
            id="non_dense_current_state_order_refuses_readiness",
        ),
    ],
)
async def test_corrupt_current_state_refuses_recovery_without_history_fallback(
    tmp_path: Path, case_value_1: str
) -> None:
    path = tmp_path / "domain.db"
    await _commit_seed(path, 73)
    with sqlite_transaction(path) as connection:
        connection.execute(case_value_1)
    before = _stored_state(path)
    definitions, _installer = _definitions()
    with pytest.raises(ActorCurrentStateInvalid):
        await SQLiteMessageLog.open(
            path,
            definitions=definitions,
            scope=MessageScope.INSTANCE,
            owner_id=ActorStateOwnerId("local"),
        )
    assert _stored_state(path) == before


pytestmark = pytest.mark.contract_family("runtime.storage")
