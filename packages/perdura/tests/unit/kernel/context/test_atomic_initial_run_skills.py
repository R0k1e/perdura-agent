"""Conversation admission durably commits eager Skills before any Run can start."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import fixture_delivery_policy
from helpers.context_execution import read_responsible, responsible_descriptor
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_transform import MessagePresentationRegistration
from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import ImportedSpeakerRole, dashboard_endpoint_id
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.history_import_commands import (
    ImportChannelHistory,
    ImportedHistoryMessage,
    import_history_message_ids,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    MessageAddressing,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.commands import (
    AdmitConversationRun,
    ContextCommandRefused,
    InitialRunSkill,
    OpenContext,
)
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.current_state import (
    assemble_context_state,
    assemble_current_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.definitions import (
    ADMIT_CONVERSATION_RUN,
    OPEN_CONTEXT,
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextRecord,
    retain_definition_pins,
)
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.messaging.message_log import CommandIdReuseDetected
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
    RuntimeComponentId,
    StepId,
)
from pydantic import BaseModel

OWNER = ContextId("atomic/skills")
PLUGIN = PluginName("research-skills")
BINDING = PluginBinding(
    name=PLUGIN,
    version=PluginVersion("1.0.0"),
    content_digest=PluginContentDigest("a" * 64),
    binding_message_id=MessageId("plugin-bound"),
)
SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("atomic-skill-test"),
)


@dataclass(frozen=True)
class _Publication:
    message: Message
    definitions: tuple[MessageDefinition, ...] = ()
    presentations: tuple[MessagePresentationRegistration, ...] = ()


class _SkillsOnlyPackage:
    """This pinned fixture package declares Skills and no Message definitions."""

    async def load(self, message: Message, state: BaseModel) -> _Publication:
        assert isinstance(state, ContextState)
        assert state.definition_pins == retain_definition_pins((), (BINDING,))
        return _Publication(message)


def _available(configuration: ResolvedContext, plugin: PluginName, name: str) -> bool:
    return (
        plugin == PLUGIN
        and name in {"alpha", "zeta"}
        and any(item.binding == BINDING for item in configuration.plugins)
    )


@asynccontextmanager
async def _actor(root: Path, *, current_only: bool = False):
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, installer = compose_effective_message_definition_registry(registry)
    commands = CommandDefinitionRegistry()
    for definition in context_command_definitions(
        ExecutionConfig(runtime_operation_timeout_seconds=30),
        message_definitions=definitions,
        skill_is_effective=_available,
        delivery_policies=fixture_delivery_policy,
    ):
        commands.register(definition)
    commands.close()
    path = context_store_path(root, OWNER)
    if path.exists():
        log = await SQLiteMessageLog.open(
            path,
            definitions=definitions,
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId(str(OWNER)),
        )
        state = (
            assemble_current_context_state(await log.read_current_state())
            if current_only
            else assemble_context_state(await log.read_complete_state())
        )
    else:
        state = ContextState(
            record=ContextRecord(
                context_id=OWNER,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Atomic Skills",
                instructions="Read",
                provisioning_message_id=MessageId("provisioned"),
                declarations=ContextDeclarations(plugin_bindings=(BINDING,)),
            ),
            definition_pins=retain_definition_pins((), (BINDING,)),
        )
        path.parent.mkdir(parents=True)
        log = await SQLiteMessageLog.create_exclusive(
            path,
            definitions=definitions,
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId(str(OWNER)),
            initial_plan=plan_initial_context_state(state),
        )
    faults = []
    actor = ContextActor(
        message_log=log,
        initial_state=state,
        commands=commands,
        message_definitions=definitions,
        publication_loader=_SkillsOnlyPackage(),
        publication_installer=installer,
        observer=LogAdvanceHub(location="Atomic skill test"),
        on_fault=faults.append,
        mailbox_capacity=8,
        shutdown_timeout_seconds=5,
    )
    async with actor.running():
        yield actor, log
    assert faults == []


async def _open(actor: ContextActor) -> None:
    await actor.ref.ask(
        Command(
            command_id=CommandId("open"),
            name=OPEN_CONTEXT,
            data=OpenContext(
                context_id=OWNER,
                provisioning_message_id=MessageId("provisioned"),
                initial_responsible=responsible_descriptor(OWNER),
                parent_endpoint=None,
                message_id=MessageId("opened"),
                occurred_at=OccurredAt(1),
                source=SOURCE,
            ),
        ),
        deadline=actor_test_deadline(),
    )


async def _prepare(actor: ContextActor) -> None:
    await _open(actor)
    await actor.ref.ask(
        Command(
            command_id=CommandId("post-input"),
            name=POST_MESSAGE,
            data=PostCommunicationMessage(
                channel_id=operator_channel_id(OWNER),
                sender_endpoint_id=dashboard_endpoint_id(OWNER),
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text="Read eagerly"
                ),
                attachments=(),
                message_id=MessageId("operator-input"),
                occurred_at=OccurredAt(2),
                reply_to=None,
                origin=None,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    assert len(actor.state.conversation_inputs) == 1


def _admission(state: ContextState, names=("zeta", "alpha")) -> Command:
    return Command(
        command_id=CommandId("admit-conversation"),
        name=ADMIT_CONVERSATION_RUN,
        data=AdmitConversationRun(
            invocation=RunInvocation(
                context_id=OWNER,
                run_id=RunId("conversation"),
                operation_id=OperationId("conversation-input"),
                communication_origin=RunCommunicationOrigin(
                    source_context_id=OWNER,
                    channel_id=operator_channel_id(OWNER),
                    message_id=MessageId("operator-input"),
                ),
            ),
            configuration=resolve_context(ContextLineage(nodes=(state.record,))),
            responsible=read_responsible(state),
            initial_skills=tuple(
                InitialRunSkill(plugin_name=PLUGIN, name=name) for name in names
            ),
            message_id=MessageId("run-admitted"),
            occurred_at=OccurredAt(3),
            source=SOURCE,
            system_recovery_ceiling=3,
        ),
    )


async def test_queued_admission_recovers_with_all_initial_skills_and_exact_retry(
    tmp_path,
):
    async with _actor(tmp_path) as (actor, log):
        await _prepare(actor)
        command = _admission(actor.state)
        receipt = await actor.ref.ask(command, deadline=actor_test_deadline())
        run = run_by_id(actor.state, RunId("conversation"))
        assert run.phase is RunPhase.QUEUED
        assert tuple(pin.name for pin in run.execution_skills) == ("alpha", "zeta")
        records = (
            await log.read_history(
                after=LogPosition(int(receipt.first_position) - 1), limit=10
            )
        ).records
        # The admitted Run reads its input through its native Inference.
        assert tuple(item.message_name for item in records) == (
            "run.admitted",
            "inference.admitted",
            "run.skill_activated",
            "run.skill_activated",
        )
        assert tuple(item.batch_index for item in records) == (0, 1, 2, 3)
        assert tuple(item.batch_size for item in records) == (4, 4, 4, 4)
        assert tuple(item.command_id for item in records) == (command.command_id,) * 4
        assert tuple(item.message_id for item in records[2:]) == tuple(
            MessageId(
                derive_intent_digest(
                    "context.run.initial_skill", "run-admitted", str(index)
                )
            )
            for index in range(2)
        )
        assert tuple(item.data["name"] for item in records[2:]) == ("zeta", "alpha")
        assert tuple(
            (pin.plugin_name, pin.name, pin.activation_message_id)
            for pin in run.execution_skills
        ) == (
            (PLUGIN, "alpha", records[3].message_id),
            (PLUGIN, "zeta", records[2].message_id),
        )
        assert await actor.ref.ask(command, deadline=actor_test_deadline()) == receipt
    # Closing immediately after the one atomic admission models the crash cut:
    # no post-admit activation command is available to complete recovery.
    async with _actor(tmp_path) as (actor, log):
        assert run_by_id(actor.state, RunId("conversation")) == run
        assert (
            run_by_id(actor.state, RunId("conversation"))
            .configuration.plugins[0]
            .binding
            == BINDING
        )
        assert await actor.ref.ask(command, deadline=actor_test_deadline()) == receipt
        records = (
            await log.read_history(
                after=LogPosition(int(receipt.first_position) - 1), limit=10
            )
        ).records
        assert len(records) == 4


@pytest.mark.parametrize("names", [("zeta", "unknown"), ("alpha", "alpha")])
async def test_invalid_initial_skill_selection_commits_no_partial_run(tmp_path, names):
    async with _actor(tmp_path) as (actor, log):
        await _prepare(actor)
        before = actor.state
        before_history = await log.read_history(after=LogPosition(0), limit=100)
        with pytest.raises(ContextCommandRefused):
            await actor.ref.ask(
                _admission(before, names), deadline=actor_test_deadline()
            )
        assert actor.state == before
        assert await log.read_history(after=LogPosition(0), limit=100) == before_history
        assert actor.state.runs == ()
        assert actor.state.conversation_inputs[0].assigned_run_id is None
    async with _actor(tmp_path) as (actor, _):
        assert actor.state == before


async def test_empty_initial_selection_preserves_plain_conversation_admission(tmp_path):
    async with _actor(tmp_path) as (actor, log):
        await _prepare(actor)
        command = _admission(actor.state, ())
        receipt = await actor.ref.ask(command, deadline=actor_test_deadline())
        assert run_by_id(actor.state, RunId("conversation")).execution_skills == ()
        records = (
            await log.read_history(
                after=LogPosition(int(receipt.first_position) - 1), limit=10
            )
        ).records
        assert tuple(item.message_name for item in records) == (
            "run.admitted",
            "inference.admitted",
        )


async def test_same_command_with_different_initial_selection_is_not_an_exact_retry(
    tmp_path,
):
    async with _actor(tmp_path) as (actor, _):
        await _prepare(actor)
        before = actor.state
        command = _admission(before, ("alpha",))
        await actor.ref.ask(command, deadline=actor_test_deadline())
        committed = actor.state
        with pytest.raises(CommandIdReuseDetected):
            await actor.ref.ask(
                _admission(before, ("zeta",)), deadline=actor_test_deadline()
            )
        assert actor.state == committed


async def test_reopened_context_replays_receipt_before_loading_history(tmp_path):
    async with _actor(tmp_path) as (actor, _):
        await _prepare(actor)
        command = _admission(actor.state, ("alpha",))
        conflict = _admission(actor.state, ("zeta",))
        receipt = await actor.ref.ask(command, deadline=actor_test_deadline())

    async with _actor(tmp_path, current_only=True) as (actor, _):
        assert isinstance(actor.state, CurrentContextState)
        assert await actor.ref.ask(command, deadline=actor_test_deadline()) == receipt
        with pytest.raises(CommandIdReuseDetected):
            await actor.ref.ask(conflict, deadline=actor_test_deadline())
        assert isinstance(actor.state, CurrentContextState)
        new_receipt = await actor.ref.ask(
            Command(
                command_id=CommandId("new-post-after-replay"),
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=operator_channel_id(OWNER),
                    sender_endpoint_id=dashboard_endpoint_id(OWNER),
                    content=TextMessageContent(kind="text", text="A new request"),
                    attachments=(),
                    message_id=MessageId("new-operator-input"),
                    occurred_at=OccurredAt(4),
                    reply_to=None,
                    origin=None,
                ),
            ),
            deadline=actor_test_deadline(),
        )
        assert not isinstance(actor.state, CurrentContextState)
        assert new_receipt.first_position > receipt.last_position


def _bootstrap(state: ContextState, *, invalid: str | None = None) -> Command:
    admission = _admission(state)

    def post(message_id: str, text: str):
        return PostCommunicationMessage(
            channel_id=operator_channel_id(OWNER),
            sender_endpoint_id=dashboard_endpoint_id(OWNER),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
            attachments=(),
            message_id=MessageId(message_id),
            occurred_at=OccurredAt(3),
            reply_to=None,
            origin=None,
        )

    instruction = post("operator-input", "Read eagerly")
    additional = (
        post("additional-1", "Use the table"),
        post("additional-2", "Explain the result"),
    )
    history = ImportChannelHistory(
        channel_id=operator_channel_id(OWNER),
        source="external-run",
        conversation="history",
        messages=(
            ImportedHistoryMessage(
                role=ImportedSpeakerRole.USER, content="Earlier question"
            ),
            ImportedHistoryMessage(
                role=ImportedSpeakerRole.ASSISTANT, content="Earlier answer"
            ),
        ),
        fact_message_ids=import_history_message_ids(CommandId("history"), 2),
        occurred_at=OccurredAt(2),
    )
    data = AdmitConversationRun.model_validate(admission.data).model_copy(
        update={
            "instruction": instruction,
            "additional_inputs": additional,
            "imported_history": history,
        }
    )
    if invalid == "collision":
        data = data.model_copy(
            update={
                "additional_inputs": (
                    additional[0].model_copy(
                        update={"message_id": instruction.message_id}
                    ),
                )
            }
        )
    elif invalid == "origin":
        data = data.model_copy(
            update={
                "instruction": instruction.model_copy(
                    update={"message_id": MessageId("other-instruction")}
                )
            }
        )
    elif invalid == "channel":
        data = data.model_copy(
            update={
                "additional_inputs": (
                    additional[0].model_copy(update={"channel_id": "another-channel"}),
                )
            }
        )
    elif invalid == "ambient":
        data = data.model_copy(
            update={
                "additional_inputs": (
                    additional[0].model_copy(
                        update={"addressing": MessageAddressing.AMBIENT}
                    ),
                )
            }
        )
    elif invalid == "post-origin":
        forged = CommunicationOrigin(
            context_id=OWNER, run_id=RunId("other"), step_id=StepId("other-step")
        )
        data = data.model_copy(
            update={
                "additional_inputs": (
                    additional[0].model_copy(update={"origin": forged}),
                )
            }
        )
    elif invalid == "history-channel":
        data = data.model_copy(
            update={
                "imported_history": history.model_copy(
                    update={"channel_id": "another-channel"}
                )
            }
        )
    elif invalid == "missing-instruction":
        data = data.model_copy(update={"instruction": None})
    elif invalid == "committed-id":
        data = data.model_copy(
            update={
                "instruction": instruction.model_copy(
                    update={"message_id": MessageId("opened")}
                ),
                "invocation": data.invocation.model_copy(
                    update={
                        "communication_origin": RunCommunicationOrigin(
                            source_context_id=OWNER,
                            channel_id=instruction.channel_id,
                            message_id=MessageId("opened"),
                        )
                    }
                ),
            }
        )
    elif invalid == "cross-family-id":
        data = data.model_copy(
            update={
                "additional_inputs": (
                    additional[0].model_copy(
                        update={"message_id": history.fact_message_ids[0]}
                    ),
                )
            }
        )
    elif invalid == "unknown-skill":
        data = data.model_copy(
            update={
                "initial_skills": (InitialRunSkill(plugin_name=PLUGIN, name="unknown"),)
            }
        )
    return admission.model_copy(update={"data": data})


async def test_external_bootstrap_is_one_batch_before_dispatch_or_start(tmp_path):
    async with _actor(tmp_path) as (actor, log):
        await _open(actor)
        command = _bootstrap(actor.state)
        receipt = await actor.ref.ask(command, deadline=actor_test_deadline())
        run = run_by_id(actor.state, RunId("conversation"))
        assert run.phase is RunPhase.QUEUED
        assert tuple(pin.name for pin in run.execution_skills) == ("alpha", "zeta")
        assert tuple(item.message_id for item in actor.state.conversation_inputs) == (
            MessageId("operator-input"),
            MessageId("additional-1"),
            MessageId("additional-2"),
        )
        assert (
            tuple(item.assigned_run_id for item in actor.state.conversation_inputs)
            == (run.invocation.run_id,) * 3
        )
        assert tuple(item.message_id for item in actor.state.inbox.deliveries) == (
            MessageId("operator-input"),
            MessageId("additional-1"),
            MessageId("additional-2"),
        )
        records = (
            await log.read_history(
                after=LogPosition(int(receipt.first_position) - 1), limit=100
            )
        ).records
        assert tuple(item.command_id for item in records) == (
            command.command_id,
        ) * len(records)
        assert tuple(item.batch_index for item in records) == tuple(range(len(records)))
        assert tuple(item.batch_size for item in records) == (len(records),) * len(
            records
        )
        posted = [
            item
            for item in records
            if item.message_name == "communication.message_posted"
        ]
        assert tuple(item.data["content"]["text"] for item in posted[:2]) == (
            "Earlier question",
            "Earlier answer",
        )
        assert tuple(item.message_name for item in records[:4]) == (
            "communication.endpoint_registered",
            "communication.endpoint_registered",
            "communication.member_added",
            "communication.member_added",
        )
        assert tuple(item.data["addressing"] for item in posted) == (
            "ambient",
            "ambient",
            "directed",
            "directed",
            "directed",
        )
        committed = actor.state
        assert await actor.ref.ask(command, deadline=actor_test_deadline()) == receipt
    async with _actor(tmp_path) as (actor, _):
        assert actor.state == committed
        assert await actor.ref.ask(command, deadline=actor_test_deadline()) == receipt


@pytest.mark.parametrize(
    "invalid",
    [
        "collision",
        "origin",
        "channel",
        "ambient",
        "post-origin",
        "history-channel",
        "missing-instruction",
        "cross-family-id",
        "committed-id",
        "unknown-skill",
    ],
)
async def test_invalid_bootstrap_leaves_no_partial_post_import_or_run(
    tmp_path, invalid
):
    async with _actor(tmp_path) as (actor, log):
        await _open(actor)
        before = actor.state
        history = await log.read_history(after=LogPosition(0), limit=100)
        with pytest.raises(ContextCommandRefused):
            await actor.ref.ask(
                _bootstrap(before, invalid=invalid), deadline=actor_test_deadline()
            )
        assert actor.state == before
        assert await log.read_history(after=LogPosition(0), limit=100) == history
        # A refused bootstrap must leave the same Actor available for a valid one.
        await actor.ref.ask(_bootstrap(before), deadline=actor_test_deadline())
        assert len(actor.state.runs) == 1


async def test_instruction_only_bootstrap_needs_no_separate_post(tmp_path):
    async with _actor(tmp_path) as (actor, log):
        await _open(actor)
        command = _bootstrap(actor.state)
        command = command.model_copy(
            update={
                "data": command.data.model_copy(
                    update={
                        "imported_history": None,
                        "additional_inputs": (),
                        "initial_skills": (),
                    }
                )
            }
        )
        receipt = await actor.ref.ask(command, deadline=actor_test_deadline())
        assert tuple(item.message_id for item in actor.state.inbox.deliveries) == (
            MessageId("operator-input"),
        )
        records = (
            await log.read_history(
                after=LogPosition(int(receipt.first_position) - 1), limit=100
            )
        ).records
        assert tuple(item.message_name for item in records) == (
            "communication.message_posted",
            "run.admitted",
            "inference.admitted",
        )
        assert tuple(item.batch_size for item in records) == (3, 3, 3)


def test_history_requires_the_complete_identity_batch_before_admission():
    with pytest.raises(ValueError, match="fact_message_ids"):
        ImportChannelHistory(
            channel_id=operator_channel_id(OWNER),
            source="external-run",
            conversation="history",
            messages=(
                ImportedHistoryMessage(
                    role=ImportedSpeakerRole.USER, content="Earlier question"
                ),
                ImportedHistoryMessage(
                    role=ImportedSpeakerRole.ASSISTANT, content="Earlier answer"
                ),
            ),
            fact_message_ids=(MessageId("only-one"),),
            occurred_at=OccurredAt(2),
        )
