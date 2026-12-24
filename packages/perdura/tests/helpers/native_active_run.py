"""Actual HTTP admission and an active native Inference with its claimed CodeRun.

No model or Host runs: the Context Actor commits the Inference admission the
conversation dispatch makes, then the CodeRun that Inference submits and the
claim that starts it.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    SUBMIT_CODE_RUN,
    ClaimCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunSubmission,
    InferenceAdmission,
    code_run_id_forms,
)
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    RuntimeComponentId,
)

from helpers.active_code_run import create_native_context as create_native_context
from helpers.active_inference import admit_active_inference
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import fixture_delivery_policy
from helpers.context_view import view_context
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.python_values import encoded_python_value

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:native-active-run"),
)


@asynccontextmanager
async def native_active_run(
    root: Path,
    *,
    delivery_policies=fixture_delivery_policy,
    builtin_plugins: tuple[str, ...] = (),
) -> AsyncIterator[
    tuple[NativeExternalRuns, ContextId, InferenceAdmission, CodeRunClaim]
]:
    async with native_external_runs(
        root, delivery_policies=delivery_policies, builtin_plugins=builtin_plugins
    ) as opened:
        context_id, admission, claim = await admit_active_run(opened)
        yield (opened, context_id, admission, claim)


async def admit_active_run(
    opened: NativeExternalRuns, *, key: str = "native-active-source"
) -> tuple[ContextId, InferenceAdmission, CodeRunClaim]:
    context_id, admission = await admit_active_inference(opened, key=key)
    claim = await start_native_code(opened, context_id, admission)
    return (context_id, admission, claim)


async def start_native_code(
    opened: NativeExternalRuns,
    context_id: ContextId,
    admission: InferenceAdmission,
    *,
    started_at: float = 4,
    label: str = "active-code",
) -> CodeRunClaim:
    """Commit the CodeRun an active Inference submits and the claim that runs it."""

    state = await view_context(opened.contexts, context_id)
    submit_id = CommandId(f"{admission.origin.operation_id}:{label}:submit")
    code_run_id, _ = code_run_id_forms(submit_id)
    submission = CodeRunSubmission(
        code_run_id=code_run_id,
        context_id=context_id,
        canonical_code="pass",
        inputs=CodeRuntimePreparation(args=encoded_python_value({})),
        goal_revision=state.goal_revision,
        inference_origin=admission.origin,
        inference_turn=0,
    )
    await opened.commands.submit(
        context_id,
        Command(
            command_id=submit_id,
            name=SUBMIT_CODE_RUN,
            data=SubmitCodeRun(
                message_id=derive_message_id(submit_id, 0),
                occurred_at=OccurredAt(started_at),
                source=_SOURCE,
                submission=submission,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    claim_id = CommandId(f"{admission.origin.operation_id}:{label}:claim")
    claim = CodeRunClaim(
        code_run_id=submission.code_run_id,
        context_id=context_id,
        claim_id=derive_message_id(claim_id, 0),
        goal_revision=submission.goal_revision,
    )
    await opened.commands.submit(
        context_id,
        Command(
            command_id=claim_id,
            name=CLAIM_CODE_RUN,
            data=ClaimCodeRun(
                message_id=claim.claim_id,
                occurred_at=OccurredAt(started_at + 1),
                source=_SOURCE,
                claim=claim,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    return claim
