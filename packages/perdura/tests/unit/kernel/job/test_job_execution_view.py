"""Dashboard execution views identify each Context-owned Inference directly."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import SOURCE
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.app.inference_views import inference_detail, inference_list
from perdura.contracts.dashboard.inferences import (
    DashboardInferenceListView,
    DashboardInferencePhase,
)
from perdura.kernel.context.code_run_definitions import (
    END_INFERENCE,
    EndInference,
    InferenceEnded,
)
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferencePhase,
    inference_public_id,
)
from perdura.kernel.context.inference_admission import (
    TERMINATE_INFERENCE,
    TerminateInference,
)
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import MessageId, OccurredAt, RunId


async def _succeeds(context: LivedContext, admission: InferenceAdmission) -> None:
    revision = await context.read(goal_revision)
    await context.happens(
        END_INFERENCE,
        EndInference(
            ended=InferenceEnded(
                context_id=admission.context_id,
                inference_id=admission.origin.operation_id,
                goal_revision=revision,
                inference_origin=admission.origin,
                provider_completion=ModelCompletion(
                    content="Done.",
                    usage=UsageMetrics(input_tokens=3, output_tokens=1, total_tokens=4),
                    finish_reason="stop",
                ).model_dump(mode="json"),
                inference_turn=0,
                requested_at=OccurredAt(context.time),
            ),
            message_id=MessageId("ended"),
            occurred_at=OccurredAt(context.time + 1.0),
            source=SOURCE,
        ),
    )


async def _fails(context: LivedContext, admission: InferenceAdmission) -> None:
    await context.happens(
        TERMINATE_INFERENCE,
        TerminateInference(
            context_id=admission.context_id,
            inference_id=admission.origin.operation_id,
            phase=InferencePhase.FAILED,
            failure=RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="execution failed"),
                agent_sentence="execution failed",
                exit_code=7,
            ),
            message_id=MessageId("failed"),
            occurred_at=OccurredAt(context.time + 1.0),
            source=SOURCE,
        ),
    )


async def _listed(context: LivedContext) -> DashboardInferenceListView:
    return await context.read(
        lambda rows: inference_list(
            rows, redact=lambda text: text, observed_at=OccurredAt(100)
        )
    )


@pytest.mark.anyio
async def test_context_without_runs_has_an_empty_run_list_not_a_pending_job(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")

    view = await _listed(context)

    assert view.context_id == context.store.context_id
    assert view.items == ()
    await context.close()


@pytest.mark.anyio
async def test_run_list_keeps_each_execution_outcome_and_its_own_timeline(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    first = await context.answers(await context.hears("First"))
    await _succeeds(context, first)
    second = await context.answers(await context.hears("Second"))
    await _fails(context, second)
    succeeded_id = inference_public_id(first.origin)
    failed_id = inference_public_id(second.origin)

    view = await _listed(context)

    assert tuple(item.inference_id for item in view.items) == (failed_id, succeeded_id)
    by_id = {item.inference_id: item for item in view.items}
    succeeded, failed = by_id[succeeded_id], by_id[failed_id]
    assert (succeeded.context_id, succeeded.phase) == (
        context.store.context_id,
        DashboardInferencePhase.SUCCEEDED,
    )
    assert failed.phase is DashboardInferencePhase.FAILED
    assert succeeded.settled_at is not None and failed.settled_at is not None
    assert first.admitted_at <= succeeded.settled_at < second.admitted_at
    assert second.admitted_at <= failed.settled_at
    assert (succeeded.admitted_at, failed.admitted_at) == (
        first.admitted_at,
        second.admitted_at,
    )

    detail = await context.read(
        lambda rows: inference_detail(
            rows,
            inference_id=succeeded_id,
            redact=lambda text: text,
            observed_at=OccurredAt(100),
        )
    )
    assert detail.inference == succeeded
    assert detail.context_id == context.store.context_id
    await context.close()


@pytest.mark.anyio
async def test_unknown_run_is_not_selected_from_another_run_in_the_same_context(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    await context.answers(await context.hears("Present"))

    with pytest.raises(LookupError, match="Inference does not exist"):
        await context.read(
            lambda rows: inference_detail(
                rows,
                inference_id=RunId("absent"),
                redact=lambda text: text,
                observed_at=OccurredAt(100),
            )
        )
    await context.close()
