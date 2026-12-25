"""Actual HTTP Context admission and CodeRun claims through the Context Actor."""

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

from helpers.actor_deadline import actor_test_deadline
from helpers.context_view import view_context
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.python_values import encoded_python_value

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:active-code-run"),
)


async def create_native_context(
    opened: NativeExternalRuns, *, key: str = "native-active-source"
) -> ContextId:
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


async def admit_active_code(
    opened: NativeExternalRuns, *, key: str = "active-code-source"
) -> tuple[ContextId, CodeRunClaim]:
    """Commit the same submission and claim a running code program requires."""
    context_id = await create_native_context(opened, key=key)
    state = await view_context(opened.contexts, context_id)
    submit_id = CommandId(f"{context_id}:submit-code")
    code_run_id, _ = code_run_id_forms(submit_id)
    submission = CodeRunSubmission(
        code_run_id=code_run_id,
        context_id=context_id,
        canonical_code="pass",
        inputs=CodeRuntimePreparation(args=encoded_python_value({})),
        goal_revision=state.goal_revision,
    )
    await opened.commands.submit(
        context_id,
        Command(
            command_id=submit_id,
            name=SUBMIT_CODE_RUN,
            data=SubmitCodeRun(
                message_id=derive_message_id(submit_id, 0),
                occurred_at=OccurredAt(4),
                source=_SOURCE,
                submission=submission,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    claim_id = CommandId(f"{context_id}:claim-code")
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
                occurred_at=OccurredAt(5),
                source=_SOURCE,
                claim=claim,
            ),
        ),
        deadline=actor_test_deadline(),
    )
    return context_id, claim


@asynccontextmanager
async def active_code_run(
    root: Path,
) -> AsyncIterator[tuple[NativeExternalRuns, ContextId, CodeRunClaim]]:
    async with native_external_runs(root) as opened:
        context_id, claim = await admit_active_code(opened)
        yield opened, context_id, claim
