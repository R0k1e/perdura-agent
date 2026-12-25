"""Settled native code stays settled while the Context's inference is cleaned up."""

from pathlib import Path

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_view import view_context
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.native_run_execution import build_native_scheduler
from helpers.python_values import encoded_python_value
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.app.code_run_submission import record_inference_end
from perdura.kernel.context.code_run_definitions import SubmitCodeRun
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceExecution,
    InferencePhase,
)
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    RuntimeComponentId,
)

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test.native-shutdown"),
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]


async def _submit_code(
    opened: NativeExternalRuns, owner: ContextId, identity: str
) -> CodeRunId:
    code_run_id = CodeRunId(identity)
    await opened.commands.submit(
        owner,
        Command(
            command_id=CommandId(f"submit-{identity}"),
            name=SUBMIT_CODE_RUN,
            data=SubmitCodeRun(
                message_id=MessageId(f"submitted-{identity}"),
                occurred_at=opened.instance.command_time(),
                source=_SOURCE,
                submission=CodeRunSubmission(
                    code_run_id=code_run_id,
                    context_id=owner,
                    canonical_code="42",
                    inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                ),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    return code_run_id


async def test_completed_inference_housekeeping_cannot_redispatch_settled_code(
    tmp_path: Path,
) -> None:
    second_started = anyio.Event()
    release_second = anyio.Event()
    housekeeping = anyio.Event()
    release_housekeeping = anyio.Event()
    executions: list[CodeRunId] = []

    async def execute(
        submission: CodeRunSubmission, claim: CodeRunClaim
    ) -> CodeRunSettlement:
        executions.append(claim.code_run_id)
        if submission.code_run_id == "second":
            second_started.set()
            await release_second.wait()
        return CodeRunSettlement(
            claim=claim, outcome=CodeRunOutcome.SUCCEEDED, value_excerpt="42"
        )

    async with native_external_runs(tmp_path) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": "housekeeping-owner"},
            json={
                "instructions": "Keep settled code settled",
                "spec": {"model_id": "model", "mcp_servers": []},
            },
        )
        assert response.status_code == 200, response.text
        owner = ContextId(response.json()["context_id"])
        await opened.conversation.dispatch_pending_context_conversation(owner)
        (initial,) = (await view_context(opened.contexts, owner)).inferences
        assert initial.lifecycle is not None
        assert initial.lifecycle.phase is InferencePhase.QUEUED
        subscription = opened.contexts.subscribe(owner)

        async def wait_settled(identity: CodeRunId) -> None:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while True:
                    state = await view_context(opened.contexts, owner)
                    settlement = state.code_run_end(identity)
                    if settlement is not None:
                        assert settlement.outcome is CodeRunOutcome.SUCCEEDED
                        return
                    await subscription.receive()

        async def end_inference(
            context_id: ContextId, execution: InferenceExecution
        ) -> None:
            # The inference's housekeeping holds while its code is submitted
            # and settles; it then ends the inference.
            origin = execution.admission.origin
            if origin == initial.origin and not housekeeping.is_set():
                housekeeping.set()
                await release_housekeeping.wait()
            await record_inference_end(
                opened.contexts,
                context_id=owner,
                inference_id=origin.operation_id,
                goal_revision=(
                    await view_context(opened.contexts, context_id)
                ).goal_revision,
                completion=ModelCompletion(usage=UsageMetrics(), finish_reason="stop"),
                inference_origin=origin,
                occurred_at=opened.instance.command_time(),
                admission_deadline=actor_test_deadline(),
            )

        try:
            async with build_native_scheduler(
                opened.contexts,
                tmp_path,
                owner=owner,
                execute_code=execute,
                execute_inference=end_inference,
            ) as supervisor:
                try:
                    await supervisor.start(owner)
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await housekeeping.wait()
                    first = await _submit_code(opened, owner, "first")
                    await wait_settled(first)
                    second = await _submit_code(opened, owner, "second")
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await second_started.wait()
                    state = await view_context(opened.contexts, owner)
                    await opened.commands.submit(
                        owner,
                        Command(
                            command_id=CommandId("wake-housekeeping"),
                            name=CHANGE_CONTEXT_METADATA,
                            data=ChangeContextMetadata(
                                context_id=owner,
                                expected_revision=state.record.revision,
                                title="Observe while code runs",
                                message_id=MessageId("housekeeping-observation"),
                                occurred_at=opened.instance.command_time(),
                                source=_SOURCE,
                            ),
                        ),
                        deadline=actor_test_deadline(),
                    )
                    release_second.set()
                    await wait_settled(second)
                    release_housekeeping.set()
                    await supervisor.stop(owner)
                    await supervisor.start(owner)
                    third = await _submit_code(opened, owner, "third")
                    await wait_settled(third)
                    state = await view_context(opened.contexts, owner)
                    (ended,) = state.inferences
                    assert ended.origin == initial.origin
                    assert ended.lifecycle is not None
                    assert ended.lifecycle.phase is InferencePhase.SUCCEEDED
                    assert executions == [first, second, third]
                    assert tuple(
                        item.claim.code_run_id for item in state.code_run_ends
                    ) == (first, second, third)
                    assert not state.open_code_runs
                finally:
                    release_second.set()
                    release_housekeeping.set()
        finally:
            await subscription.aclose()
