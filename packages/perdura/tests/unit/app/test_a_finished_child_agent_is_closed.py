"""Perdura closes a child Agent once it, and all below it, are done with."""

from dataclasses import replace
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION_ROWS,
    agent_endpoint,
    channel_rows,
    endpoint_row,
    post,
)
from helpers.several_contexts import (
    PERSONAL,
    ContextStores,
    RestJudge,
    directory_entry,
    instance_of,
)
from helpers.work_rows import queued_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.app.reclaimed_workspace_reopening import (
    reclaim_close_command_id,
    was_reclaimed,
)
from perdura.app.resting_contexts import ContextRest
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.context_sections import (
    ContextEntry,
    ContextSegment,
    StoredContextEntry,
)
from perdura.kernel.context.delegation_records import (
    DelegationOutcome,
    DelegationRecord,
)
from perdura.kernel.context.lifecycle_commands import close_open_revision
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PluginName,
    WorkItemId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.recovery")]

_BELOW = ContextId("context-2")
_SHARED = ChannelId("shared")


def _ended(phase: InferencePhase = InferencePhase.SUCCEEDED) -> InferenceAdmission:
    return queued_inference(
        "one",
        lifecycle=InferenceLifecycle(
            phase=phase,
            terminal_message_id=MessageId("one-ended"),
            settled_at=OccurredAt(5.0),
        ),
    )


def _delegation(outcome: DelegationOutcome | None) -> DelegationRecord:
    return DelegationRecord(
        delegation_id=MessageId("delegated"),
        receiver_context_id=CONTEXT,
        work_item_id=WorkItemId("task"),
        request_message_id=MessageId("asked"),
        task="Do it",
        sent_at=OccurredAt(1.0),
        outcome=outcome,
    )


_DELIVERED = DelegationOutcome(
    terminal_message_id=MessageId("done"), phase=WorkPhase.COMPLETED
)


def _host(contexts: ContextStores, *below: ContextId) -> RestJudge:
    return RestJudge(
        contexts,
        instance_of(
            directory_entry(PERSONAL, None),
            directory_entry(CONTEXT, PERSONAL, AgentRole.CHILD),
            *(directory_entry(each, CONTEXT, AgentRole.CHILD) for each in below),
        ),
    )


async def _closes(host: RestJudge) -> bool:
    return await host(CONTEXT) is ContextRest.CLOSES


async def test_a_finished_child_closes_once_its_parent_has_the_end(
    tmp_path: Path,
) -> None:
    contexts = ContextStores()
    await contexts.open(tmp_path, CONTEXT, *CONVERSATION_ROWS, _ended())
    host = _host(contexts)
    # Its parent cannot be read, so nobody knows whether it waits.
    assert not await _closes(host)
    await contexts.open(tmp_path, PERSONAL, _delegation(None))
    assert not await _closes(host)
    await contexts.stores[PERSONAL].step(lambda tx: tx.put(_delegation(_DELIVERED)))
    host.owned = (PluginName("application"),)
    assert not await _closes(host)
    host.owned = ()
    assert host.closed == []
    assert await _closes(host)
    (close,) = host.closed
    assert close.command_id == reclaim_close_command_id(CONTEXT, 0)
    await contexts.close()


async def test_a_child_that_owes_a_message_stays_until_it_is_handed_over(
    tmp_path: Path,
) -> None:
    contexts = ContextStores()
    shared = (
        *CONVERSATION_ROWS,
        endpoint_row(agent_endpoint(PERSONAL)),
        *channel_rows(_SHARED, AGENT, context_endpoint_id(PERSONAL)),
    )
    await contexts.open(tmp_path, CONTEXT, *shared, _ended())
    await contexts.open(tmp_path, PERSONAL, *shared)
    host = _host(contexts)
    for context_id, closes in ((CONTEXT, False), (PERSONAL, True)):
        await contexts.stores[context_id].run(
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            post("reply", sender=AGENT, channel_id=_SHARED),
            command_id="post-reply",
        )
        assert await _closes(host) is closes
    await contexts.close()


async def test_due_maintenance_keeps_an_owner_but_does_not_delay_the_close(
    tmp_path: Path,
) -> None:
    contexts = ContextStores()
    tail = StoredContextEntry(
        segment=ContextSegment.TAIL,
        order=0,
        entry=ContextEntry(id="note", kind="note", text="x" * 100, version=1),
    )
    await contexts.open(tmp_path, CONTEXT, *CONVERSATION_ROWS, _ended(), tail)
    await contexts.open(tmp_path, PERSONAL, _delegation(None))
    host = _host(contexts)
    assert await host(CONTEXT) is ContextRest.BUSY
    await contexts.stores[PERSONAL].step(lambda tx: tx.put(_delegation(_DELIVERED)))
    assert await _closes(host)
    await contexts.close()


async def test_a_finished_child_the_person_must_still_see_only_rests(
    tmp_path: Path,
) -> None:
    contexts = ContextStores()
    await contexts.open(tmp_path, PERSONAL)
    await contexts.open(tmp_path, CONTEXT, *CONVERSATION_ROWS, _ended())
    await contexts.stores[CONTEXT].run(
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("unseen", sender=AGENT),
        command_id="post-unseen",
    )
    assert await _host(contexts)(CONTEXT) is ContextRest.RESTS
    await contexts.close()


async def test_only_its_own_close_lets_a_message_open_a_child_again() -> None:
    record = ContextRecord(
        context_id=CONTEXT,
        parent_context_id=PERSONAL,
        layer=AgentRole.CHILD,
        instructions="",
        lifecycle=ContextLifecycle.CLOSED,
        revision=5,
    )
    opened = close_open_revision(record)
    assert opened is not None
    own = reclaim_close_command_id(CONTEXT, opened)

    async def receipt(_owner: ContextId, command_id: CommandId) -> object:
        return object() if command_id == own else None

    async def nothing(_owner: ContextId, _command_id: CommandId) -> None:
        return None

    now = ContextNow(position=LogPosition(1), record=record)
    assert await was_reclaimed(now, receipt)
    # A person's archive has another identity, or was put on top of it.
    assert not await was_reclaimed(now, nothing)
    assert not await was_reclaimed(replace(now, reclaim_archived=True), receipt)


async def test_one_that_only_holds_agents_closes_when_they_ended_well(
    tmp_path: Path,
) -> None:
    contexts = ContextStores()
    await contexts.open(tmp_path, PERSONAL)
    await contexts.open(tmp_path, CONTEXT, *CONVERSATION_ROWS)
    # Alone it was only just made: its worker is still to come.
    assert not await _closes(_host(contexts))
    host = _host(contexts, _BELOW)
    # One below that cannot be read keeps it.
    assert not await _closes(host)
    await contexts.open(
        tmp_path, _BELOW, *CONVERSATION_ROWS, _ended(InferencePhase.CANCELLED)
    )
    assert not await _closes(host)
    await contexts.stores[_BELOW].step(lambda tx: tx.put(_ended()))
    assert await _closes(host)
    await contexts.close()
