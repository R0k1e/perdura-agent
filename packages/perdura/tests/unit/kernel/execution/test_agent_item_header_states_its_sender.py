"""The Mailbox header of an `agent` item states who sent it.

`agent` is the authority of a Context's own receipt and of every other Context's
message, so it alone does not say whose words an item holds. The header adds
`sender=`: `me.context` for the reader's own, otherwise its current binding or a readable source label.
Every other authority names one source and states no sender.
"""

from __future__ import annotations

from helpers.runtime_context import runtime_context
from perdura.kernel.execution.runtime_context import StepParentBinding
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    RunId,
    StepId,
)


def test_a_context_without_parent_records_its_existing_shape() -> None:
    """A root Context omits `parent`; a child records its Channel identity."""

    context_id = ContextId("context-child")
    recorded = runtime_context(
        context_id=context_id,
        run_id=RunId("run-child"),
        step_id=StepId("step-child"),
    )
    context = recorded.decode()
    with_parent = type(recorded).record(
        context.model_copy(
            update={
                "parent": StepParentBinding(
                    channel_id=ChannelId("channel:shared"),
                    owner_context_id=context_id,
                )
            }
        )
    )

    assert context.parent is None
    assert type(recorded).record(context).data == recorded.data
    assert with_parent.decode().parent == StepParentBinding(
        channel_id=ChannelId("channel:shared"),
        owner_context_id=context_id,
    )
