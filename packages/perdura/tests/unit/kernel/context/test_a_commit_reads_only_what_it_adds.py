"""A posted Message costs its commit the same however long the conversation is.

A Context's owner commits each post on its complete state. Every lookup the
commit makes -- duplicate identity, the reply parent, the section tail, the
Steps that own Messages -- reads an index carried from the state before, so
the commit reads the Messages it adds and the tail entries it appends, never
the whole history.
"""

from __future__ import annotations

import inspect
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import fixture_delivery_policy
from helpers.context_execution import responsible_descriptor
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.commands import OpenContext
from perdura.kernel.context.context_sections import StoredContextEntry
from perdura.kernel.context.current_state import plan_initial_context_state
from perdura.kernel.context.definitions import (
    OPEN_CONTEXT,
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.primitive.identity_span import CROSS_CHECK_INCREMENTAL_STATE_ENV

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_OWNER = ContextId("long-conversation")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("commit-cost-test"),
)


class _NoPublications:
    async def load(self, message, state):
        raise AssertionError(message.meta.name)


class _Reads:
    """How many times the commit under watch read a Message or a tail entry."""

    def __init__(self) -> None:
        self.messages: Counter[str] = Counter()
        self.stored_entries = 0
        self.watching = False


@contextmanager
def _watched(monkeypatch: pytest.MonkeyPatch):
    reads = _Reads()
    read_attribute = object.__getattribute__

    def read_message(message: PostedCommunicationMessage, name: str):
        if reads.watching and not name.startswith("__"):
            frame = inspect.currentframe()
            caller = None if frame is None else frame.f_back
            assert caller is not None
            code = caller.f_code
            reads.messages[f"{code.co_filename}:{code.co_name}"] += 1
        return read_attribute(message, name)

    original_init = StoredContextEntry.__init__

    def build_stored_entry(entry: StoredContextEntry, /, **data: object) -> None:
        if reads.watching:
            reads.stored_entries += 1
        original_init(entry, **data)

    monkeypatch.setattr(PostedCommunicationMessage, "__getattribute__", read_message)
    monkeypatch.setattr(StoredContextEntry, "__init__", build_stored_entry)
    yield reads


async def _post(actor: ContextActor, index: int, sender: EndpointId) -> None:
    await actor.ref.ask(
        Command(
            command_id=CommandId(f"post-{index}"),
            name=POST_MESSAGE,
            data=PostCommunicationMessage(
                channel_id=operator_channel_id(_OWNER),
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT, text=f"log entry {index}"
                ),
                attachments=(),
                message_id=MessageId(f"entry-{index}"),
                occurred_at=OccurredAt(2 + index),
                reply_to=MessageId(f"entry-{index - 1}") if index % 3 == 2 else None,
                origin=None,
            ),
        ),
        deadline=actor_test_deadline(),
    )


async def _reads_of_one_post(
    root: Path, monkeypatch: pytest.MonkeyPatch, history: int, sender: EndpointId
) -> tuple[Counter[str], int]:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.close()
    definitions, installer = compose_effective_message_definition_registry(registry)
    commands = CommandDefinitionRegistry()
    for definition in context_command_definitions(
        ExecutionConfig(runtime_operation_timeout_seconds=30),
        message_definitions=definitions,
        skill_is_effective=lambda *_: False,
        delivery_policies=fixture_delivery_policy,
    ):
        commands.register(definition)
    commands.close()
    state = ContextState(
        record=ContextRecord(
            context_id=_OWNER,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Long conversation",
            instructions="Keep the log",
            provisioning_message_id=MessageId("provisioned"),
        )
    )
    log = await SQLiteMessageLog.create_exclusive(
        root / f"{history}-{sender}.db",
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(_OWNER)),
        initial_plan=plan_initial_context_state(state),
    )
    faults: list[BaseException] = []
    actor = ContextActor(
        message_log=log,
        initial_state=state,
        commands=commands,
        message_definitions=definitions,
        publication_loader=_NoPublications(),
        publication_installer=installer,
        observer=LogAdvanceHub(location="Commit cost test"),
        on_fault=faults.append,
        mailbox_capacity=8,
        shutdown_timeout_seconds=5,
    )
    with _watched(monkeypatch) as reads:
        async with actor.running():
            await actor.ref.ask(
                Command(
                    command_id=CommandId("open"),
                    name=OPEN_CONTEXT,
                    data=OpenContext(
                        context_id=_OWNER,
                        provisioning_message_id=MessageId("provisioned"),
                        initial_responsible=responsible_descriptor(_OWNER),
                        parent_endpoint=None,
                        message_id=MessageId("opened"),
                        occurred_at=OccurredAt(1),
                        source=_SOURCE,
                    ),
                ),
                deadline=actor_test_deadline(),
            )
            for index in range(history):
                await _post(actor, index, sender)
            reads.watching = True
            await _post(actor, history, sender)
            reads.watching = False
            assert len(actor.state.communication.all_messages()) == history + 1
    assert faults == []
    return reads.messages, reads.stored_entries


@pytest.mark.parametrize(
    "sender",
    [context_endpoint_id(_OWNER), dashboard_endpoint_id(_OWNER)],
    ids=["own", "person"],
)
async def test_a_post_reads_the_same_messages_at_any_history_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sender: EndpointId
) -> None:
    # The cross-check rebuilds every carried index to compare: it is the
    # whole-history oracle, not the commit.
    monkeypatch.delenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, raising=False)
    short_messages, short_entries = await _reads_of_one_post(
        tmp_path, monkeypatch, 60, sender
    )
    long_messages, long_entries = await _reads_of_one_post(
        tmp_path, monkeypatch, 198, sender
    )
    # Both lengths are multiples of three, so each last post is plain.
    assert long_messages == short_messages
    # Fewer reads than the shorter history holds: none is per Message.
    assert sum(long_messages.values()) < 60
    assert long_entries == short_entries == 1
