"""A subscription keeps firing after its Context's instructions are revised.

A real Host runs a Workspace on the CodeRun path with scripted model turns. The
code subscribes its own channel and a timer, each with an action; the operator
then revises the instructions. A later message and a later timer firing still
run their actions.
"""

from __future__ import annotations

from pathlib import Path
from time import time

import anyio
import pytest
from helpers.conversation_runs import permitted_workspace_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.events import MessageEventSource, TimerEverySource
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.context.code_run_state import CodeRunOrigin, CodeRunOutcome
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed events.subscribe program; it runs no shell command.",
)
def _subscribe_program():
    return code_tool_turn(
        "Filing mail and ticking.",
        """async def file_mail(event):
    return event["text"]

async def tick(event):
    return "tick"

await events.subscribe(
    events.source.messages(channel=me.dashboard.channel_id), file_mail
)
await events.subscribe(events.source.timer.every(2, max_fires=30), tick)""",
    )


def _action_runs(state: ContextState, source: type) -> list[int]:
    """The instructions revision of each succeeded action run of one source."""

    subscriptions = {
        record.subscription.subscription_id
        for record in state.events.subscriptions
        if isinstance(record.subscription.source, source)
    }
    succeeded = {
        item.claim.code_run_id: item.claim.goal_revision
        for item in state.code_runs.settled
        if item.outcome is CodeRunOutcome.SUCCEEDED
    }
    return [
        succeeded[record.code_run_id]
        for record in state.code_runs.records
        if record.origin is CodeRunOrigin.SUBSCRIPTION
        and record.code_run_id in succeeded
        and record.subscription_id in subscriptions
    ]


async def test_message_and_timer_subscriptions_fire_after_a_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (_subscribe_program(), "Subscribed.", *("Noted.",) * 4)
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            owner = ContextId(context)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "File my mail")
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.events.subscriptions) >= 2
                and any(note.text == "Subscribed." for note in state.code_runs.notes),
                what="the two subscriptions",
            )
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            previous = runtime.resident_state(owner)
            revised = previous.code_runs.goal_revision.value + 1
            await runtime.commands.submit(
                owner,
                Command(
                    command_id=CommandId("revise-mail-instructions"),
                    name=CHANGE_CONTEXT_METADATA,
                    data=ChangeContextMetadata(
                        context_id=owner,
                        expected_revision=previous.record.revision,
                        instructions="File only invoices.",
                        message_id=MessageId("mail-instructions-revised"),
                        occurred_at=OccurredAt(time()),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("test"),
                        ),
                    ),
                ),
                deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            )
            await post_directed_message(host, context, "An invoice from the supplier")
            fired = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: revised
                in _action_runs(state, MessageEventSource)
                and revised in _action_runs(state, TimerEverySource),
                what="both actions to run under the revised instructions",
            )
            assert fired.code_runs.goal_revision.value == revised
            await anyio.sleep(0.1)
            assert any(
                "File only invoices." in str(payload["messages"])
                for payload in inference.received_payloads
            )
