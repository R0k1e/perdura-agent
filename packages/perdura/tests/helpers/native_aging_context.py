"""Age a real Context writer with Inference and CodeRun command records."""

from dataclasses import dataclass

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.provider import (
    CostBasis,
    ModelCompletion,
    ModelToolCall,
    UsageMetrics,
)
from perdura.app.code_run_submission import record_inference_end, submit_model_code
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    SETTLE_CODE_RUN,
    ClaimCodeRun,
    SettleCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    ContextInferenceOrigin,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import CommandId, ContextId, RunId

from helpers.aging_context import CONTEXT_ID, SOURCE, AgingContext


@dataclass(frozen=True)
class _Writer:
    context: AgingContext

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        assert context_id == CONTEXT_ID
        return await self.context.actor.ref.ask(command, deadline=deadline)


async def native_code_wake(
    context: AgingContext,
    label: str,
    *,
    settings: ExecutionSettings | None = None,
) -> RunId:
    """Admit a timer's inference, run one code tool and end its inference."""
    fired, _ = await context.fire(label)
    run_id, _ = await context.admit(label, fired, settings=settings)
    run = context.state.run(run_id)
    origin = ContextInferenceOrigin(
        run_id=run_id,
        operation_id=run.invocation.operation_id,
        input_message_id=fired,
    )
    writer = _Writer(context)
    goal_revision = context.state.code_runs.goal_revision.value
    requested_at = context.tick()
    submitted = await submit_model_code(
        writer,
        context_id=CONTEXT_ID,
        inference_id=origin.operation_id,
        inference_origin=origin,
        goal_revision=goal_revision,
        completion=ModelCompletion(
            finish_reason="tool_calls",
            tool_calls=(
                ModelToolCall(
                    name="code",
                    call_id=f"{label}-call",
                    arguments={"code": "42"},
                ),
            ),
            usage=UsageMetrics(
                input_tokens=11,
                output_tokens=3,
                total_tokens=14,
                total_cost=0.01,
                cost_basis=CostBasis.PRICE_TABLE,
            ),
        ),
        requested_at=requested_at,
        occurred_at=context.tick(),
        admission_deadline=create_local_deadline(60),
        turn=0,
    )
    command_id = CommandId(f"{label}-code-claim")
    claim = CodeRunClaim(
        code_run_id=submitted.code_run_id,
        context_id=CONTEXT_ID,
        claim_id=derive_message_id(command_id, 0),
        goal_revision=goal_revision,
    )
    await context.ask(
        str(command_id),
        CLAIM_CODE_RUN,
        ClaimCodeRun(
            message_id=claim.claim_id,
            occurred_at=context.tick(),
            source=SOURCE,
            claim=claim,
        ),
    )
    command_id = CommandId(f"{label}-code-settle")
    await context.ask(
        str(command_id),
        SETTLE_CODE_RUN,
        SettleCodeRun(
            message_id=derive_message_id(command_id, 0),
            occurred_at=context.tick(),
            source=SOURCE,
            settlement=CodeRunSettlement(
                claim=claim,
                outcome=CodeRunOutcome.SUCCEEDED,
                value_excerpt="42",
            ),
        ),
    )
    requested_at = context.tick()
    await record_inference_end(
        writer,
        context_id=CONTEXT_ID,
        inference_id=origin.operation_id,
        inference_origin=origin,
        goal_revision=goal_revision,
        completion=ModelCompletion(
            finish_reason="stop",
            content="Done.",
            usage=UsageMetrics(input_tokens=5, total_tokens=6, output_tokens=1),
        ),
        requested_at=requested_at,
        occurred_at=context.tick(),
        admission_deadline=create_local_deadline(60),
        turn=1,
    )
    return run_id
