"""Actual HTTP admission and Actor/SQLite Step ownership without a model or Host."""

from contextlib import asynccontextmanager

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.commands import StartRun, StartStep
from perdura.kernel.run.definitions import START_RUN, START_STEP
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    StepId,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import fixture_delivery_policy
from helpers.native_external_runs import native_external_runs


@asynccontextmanager
async def native_active_run(
    root,
    *,
    delivery_policies=fixture_delivery_policy,
    builtin_plugins: tuple[str, ...] = (),
):
    async with native_external_runs(
        root, delivery_policies=delivery_policies, builtin_plugins=builtin_plugins
    ) as opened:
        context_id, run_id, step_id = await admit_active_run(opened)
        yield (opened, context_id, run_id, step_id)


async def create_native_context(opened, *, key="native-active-source"):
    response = await opened.client.post(
        "/api/v1/contexts",
        headers={"Idempotency-Key": key},
        json={
            "instructions": "Exercise native communication",
            "spec": {
                "model_id": "model",
                "mcp_servers": [],
                "plugins": list(opened.builtin_plugin_sources),
                "sandbox": "workspace-write",
            },
        },
    )
    assert response.status_code == 200, response.text
    return ContextId(response.json()["context_id"])


async def admit_active_run(opened, *, key="native-active-source"):
    context_id = await create_native_context(opened, key=key)
    await opened.conversation.dispatch_pending_context_conversation(context_id)
    state = await opened.contexts.snapshot(context_id)
    (run,) = state.runs
    run_id = run.invocation.run_id
    step_id = await start_native_run(opened, context_id, run_id)
    return (context_id, run_id, step_id)


async def start_native_run(opened, context_id, run_id, *, started_at=4):
    step_id = StepId(f"{run_id}:active-step")
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:native-active-run"),
    )
    start_id = CommandId(f"{run_id}:start")
    await opened.commands.submit(
        context_id,
        Command(
            command_id=start_id,
            name=START_RUN,
            data=StartRun(
                context_id=context_id,
                run_id=run_id,
                message_id=MessageId(f"{run_id}:started"),
                occurred_at=OccurredAt(started_at),
                source=source,
                opening_facts=RunOpeningFacts(),
                opening_brief_message_ids=opening_brief_message_ids(start_id),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    state = await opened.contexts.snapshot(context_id)
    run = state.run(run_id)
    lane = pending_lane_from(
        opened.contexts.artifacts_for(context_id).message_definitions
    )
    await opened.commands.submit(
        context_id,
        Command(
            command_id=CommandId(f"{run_id}:step-start"),
            name=START_STEP,
            data=StartStep(
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                seq=state.next_step_seq(),
                attempt=run.attempt,
                inbox_message_ids=pending_inbox_ids_for_mode(
                    state, run, StepMode.NORMAL, lane
                ),
                wake_message_ids=next_step_wake_message_ids(
                    state,
                    run,
                    lane,
                    opened.contexts.artifacts_for(context_id).message_definitions,
                ),
                message_id=MessageId(f"{run_id}:step-started"),
                occurred_at=OccurredAt(started_at + 1),
                source=source,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    return step_id
