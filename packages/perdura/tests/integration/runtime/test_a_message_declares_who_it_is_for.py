"""A Context Message reaches the native Context its declaration addresses."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.active_inference import admit_active_inference
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_message_registry
from helpers.native_external_runs import native_external_runs
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    WakeNever,
)
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.context.work.commands import (
    CREATE_WORK,
)
from perdura.kernel.context.work.messages import (
    WORK_CREATED,
)
from perdura.kernel.context.work.models import (
    CreateWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    WorkItemId,
)

_WORK_ITEM_ID = WorkItemId("context-message-audience")
_RUNTIME_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:context-message-audience"),
)


def _command(name, data, *, command_id: str) -> Command:
    return Command(command_id=CommandId(command_id), name=name, data=data)


def _delivery_ids(state) -> frozenset[MessageId]:
    """The inputs a native Context holds for its own Inference."""

    return frozenset(item.message_id for item in state.conversation_inputs)


def _wake_ids(state) -> frozenset[MessageId]:
    return frozenset(
        item.message_id
        for item in state.conversation_inputs
        if context_input_wakes(state, item.message_id, context_message_registry())
    )


def _create_work_item(context_id: ContextId) -> tuple[Command, MessageId]:
    command_id = "context-audience-create-work"
    message_id = derive_message_id(CommandId(command_id), 0)
    return (
        _command(
            CREATE_WORK,
            CreateWorkItem(
                initial_refs=(),
                work_item_id=_WORK_ITEM_ID,
                context_id=context_id,
                goal="Prove the Context broadcast audience",
                origin=WorkItemOrigin.RUNTIME,
                message_id=message_id,
                occurred_at=OccurredAt(20.0),
            ),
            command_id=command_id,
        ),
        message_id,
    )


async def _read_by_name(opened, context_id: ContextId, name):
    return await opened.contexts.read_by_name(
        context_id, name, after=LogPosition(0), limit=1000
    )


@pytest.mark.anyio
async def test_a_context_broadcast_fact_reaches_only_its_context_without_waking(
    tmp_path: Path,
) -> None:
    """A Work change is committed for its Context; a native Inference reads Work
    from state, so the change is neither input nor a wake for any Context."""

    async with native_external_runs(tmp_path) as opened:
        context_id, _ = await admit_active_inference(opened)
        bystander_context_id, _ = await admit_active_inference(
            opened, key="context-audience-bystander"
        )
        actor_before = _delivery_ids(opened.contexts.resident_state(context_id))
        bystander_before = _delivery_ids(
            opened.contexts.resident_state(bystander_context_id)
        )
        actor_wake_before = _wake_ids(opened.contexts.resident_state(context_id))
        bystander_wake_before = _wake_ids(
            opened.contexts.resident_state(bystander_context_id)
        )

        create, work_created_id = _create_work_item(context_id)
        await opened.commands.submit(context_id, create, deadline=actor_test_deadline())
        changes = await _read_by_name(opened, context_id, CONTEXT_CHANGED)
        (change_id,) = (
            message.meta.id
            for _, _, message in changes
            if message.meta.caused_by == work_created_id
        )

        actor_state = opened.contexts.resident_state(context_id)
        bystander_state = opened.contexts.resident_state(bystander_context_id)
        actor_after = _delivery_ids(actor_state)
        bystander_after = _delivery_ids(bystander_state)
        actor_wake_after = _wake_ids(actor_state)
        bystander_wake_after = _wake_ids(bystander_state)
        declaration = context_message_registry().resolve_visibility(CONTEXT_CHANGED)
        definitions = context_message_registry()

    assert isinstance(declaration.audience, ContextBroadcastAudience)
    assert isinstance(declaration.wake, WakeNever)
    assert definitions.has_presentation(WORK_CREATED) is False
    assert change_id not in actor_after
    assert actor_after == actor_before
    assert bystander_after == bystander_before
    assert actor_wake_after == actor_wake_before
    assert bystander_wake_after == bystander_wake_before


@pytest.mark.anyio
async def test_context_lifecycle_facts_are_state_not_inference_input(
    tmp_path: Path,
) -> None:
    """The opening is canonical state and never an Inference input."""

    async with native_external_runs(tmp_path) as opened:
        context_id, _ = await admit_active_inference(opened)
        definitions = context_message_registry()
        context_opened = await _read_by_name(opened, context_id, CONTEXT_OPENED)
        state = opened.contexts.resident_state(context_id)
        delivered_ids = _delivery_ids(state)

    assert len(context_opened) == 1
    assert definitions.has_presentation(CONTEXT_OPENED) is False
    assert context_opened[0][2].meta.id not in delivered_ids
    assert not state.runs


pytestmark = pytest.mark.contract_family("runtime.messaging")
