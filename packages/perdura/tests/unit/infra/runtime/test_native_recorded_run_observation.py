"""RecordedRun reads real committed and recovered SQLite Step references.

This component admits and settles native commands directly. It starts no model,
Python runtime or product Host, and does not replace Host death/recovery tests.
"""

from helpers.actor_deadline import actor_test_deadline
from helpers.native_external_runs import native_external_runs
from helpers.queued_inference import QueuedInferenceServer
from helpers.recorded_run import RecordedRun
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.context_completion import goal_family
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.execution.execution_identity import (
    derive_step_exit_command_id,
    derive_step_terminal_message_id,
)
from perdura.kernel.execution.models import StepOutput, StepTerminal, StepTerminalKind
from perdura.kernel.execution.opening_brief import opening_brief_message_ids
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.commands import RecordStepExit, RunReturn, StartRun, StartStep
from perdura.kernel.run.definitions import RECORD_STEP_EXIT, START_RUN, START_STEP
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    ModelId,
    OccurredAt,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.sdk import ContextCompletionReport


async def test_native_recorded_run_retains_exact_step_and_attempt_after_sqlite_recovery(
    tmp_path,
):
    request = ContextCreateRequest(
        goal="Record one Step",
        spec=ContextCreateSpec(model_id=ModelId("model"), mcp_servers=()),
    )
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:recorded-run"),
    )
    step_id = StepId("opaque-native-step")
    started_message_id = MessageId("opaque-step-started")
    async with native_external_runs(tmp_path) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "recorded-native"},
            json=request.model_dump(mode="json"),
        )
        assert response.status_code == 200, response.text
        context_id = ContextId(response.json()["context_id"])
        await opened.conversation.dispatch_pending_context_conversation(context_id)
        admitted = await opened.contexts.snapshot(context_id)
        (run,) = admitted.runs
        run_id = run.invocation.run_id
        start_id = CommandId("native-start")
        await opened.commands.submit(
            context_id,
            Command(
                command_id=start_id,
                name=START_RUN,
                data=StartRun(
                    context_id=context_id,
                    run_id=run_id,
                    opening_facts=RunOpeningFacts(),
                    opening_brief_message_ids=opening_brief_message_ids(start_id),
                    message_id=MessageId("run-started"),
                    occurred_at=OccurredAt(4),
                    source=source,
                ),
            ),
            deadline=actor_test_deadline(),
        )
        running = await opened.contexts.snapshot(context_id)
        invocation = running.run(run_id)
        assert invocation.attempt is not None
        lane = pending_lane_from(
            opened.contexts.artifacts_for(context_id).message_definitions
        )
        await opened.commands.submit(
            context_id,
            Command(
                command_id=CommandId("native-step"),
                name=START_STEP,
                data=StartStep(
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                    seq=StepSeq(0),
                    attempt=invocation.attempt,
                    inbox_message_ids=pending_inbox_ids_for_mode(
                        running, invocation, StepMode.NORMAL, lane
                    ),
                    wake_message_ids=next_step_wake_message_ids(
                        running,
                        invocation,
                        lane,
                        opened.contexts.artifacts_for(context_id).message_definitions,
                    ),
                    message_id=started_message_id,
                    occurred_at=OccurredAt(5),
                    source=source,
                ),
            ),
            deadline=actor_test_deadline(),
        )
        value = FilesystemPythonValueRepository(
            context_store_root(tmp_path, context_id)
        ).write(
            True,
            producer=PythonValueProducer(
                kind=PythonValueProducerKind.CONTEXT,
                producer_id=PythonValueProducerId(str(context_id)),
            ),
            slot=PythonValueSlot.CONTEXT_RETURN_VALUE,
            created_at=OccurredAt(6),
        )
        exit_command = Command(
            command_id=derive_step_exit_command_id(started_message_id),
            name=RECORD_STEP_EXIT,
            data=RecordStepExit(
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                attempt=invocation.attempt,
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=value, value_excerpt="True"),
                    error=None,
                ),
                transition=RunReturn(value=value),
                message_id=derive_step_terminal_message_id(started_message_id),
                occurred_at=OccurredAt(6),
                source=source,
            ),
        )
        receipt = await opened.commands.submit(
            context_id, exit_command, deadline=actor_test_deadline()
        )
        assert (
            await opened.commands.submit(
                context_id,
                exit_command,
                deadline=actor_test_deadline(),
            )
            == receipt
        )
        committed = await opened.contexts.snapshot(context_id)
        result_response = await opened.client.get(
            f"/api/v1/contexts/{context_id}/completion"
        )
        assert result_response.status_code == 200, result_response.text
        result = ContextCompletionReport.model_validate(result_response.json())
    async with native_external_runs(tmp_path, recover=True) as reopened:
        recovered = await reopened.contexts.snapshot(context_id)
        assert recovered == committed
        with QueuedInferenceServer(()) as inference:
            recorded = RecordedRun(
                store_root=tmp_path,
                result=result,
                state=recovered,
                execution=goal_family((recovered,), context_id),
                inference=inference,
                step_contexts=(),
            )
            (step,) = recorded.steps()
            assert (
                recorded.context_id,
                recorded.run_id,
                step.context_id,
                step.run_id,
                step.step_id,
            ) == (context_id, run_id, context_id, run_id, step_id)
            assert step.attempt == recovered.run(run_id).attempt == invocation.attempt
            assert step.terminal_message_id == derive_step_terminal_message_id(
                started_message_id
            )
            assert inference.request_count == 0
