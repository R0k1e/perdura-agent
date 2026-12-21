"""Context inference admission through HTTP and the Context Actor."""

from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.commands import StartRun
from perdura.kernel.run.definitions import START_RUN
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
)

from helpers.active_code_run import create_native_context
from helpers.actor_deadline import actor_test_deadline
from helpers.native_external_runs import NativeExternalRuns


async def start_inference_run(
    opened: NativeExternalRuns,
    context_id: ContextId,
    run_id: RunId,
    *,
    source: RuntimeMessageSource,
    started_at: float = 4,
) -> None:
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


async def admit_active_inference(
    opened: NativeExternalRuns, *, key: str = "active-inference-source"
) -> tuple[ContextId, RunId]:
    context_id = await create_native_context(opened, key=key)
    await opened.conversation.dispatch_pending_context_conversation(context_id)
    state = await opened.contexts.snapshot(context_id)
    (run,) = state.runs
    run_id = run.invocation.run_id
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:active-inference"),
    )
    await start_inference_run(opened, context_id, run_id, source=source)
    return context_id, run_id
