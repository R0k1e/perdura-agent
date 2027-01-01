"""Server tests for paged execution observability, totals, and live namespace reads."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path

import pytest
from anyio import to_thread
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from helpers.context_store import CONTEXT, SOURCE
from helpers.conversation_rows import CHAT
from helpers.histories_on_rows import DashboardReads, open_released
from helpers.lived_context import LivedContext, open_lived_context
from helpers.long_context_reads import call_context
from helpers.python_values import encoded_python_value
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneBufferOverLimitOmission,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneUnserializableOmission,
    AgentDataPlaneVariable,
    CheckpointOmissionKind,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.observability import (
    ObservedInferencePhase,
    ObservedInferenceTurnStatus,
    StoreBytesView,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionOrigin,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.abi.plugin.provider import (
    CostBasis,
    ModelCompletion,
    ProviderModelMetadata,
)
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.plugin.security import OpaqueSecretRef
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.abi.tool.handle_status import (
    ReferenceState,
    ResultState,
    SessionState,
)
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.api.http.dashboard.observability import router as observability_router
from perdura.api.http.deps import get_application_services
from perdura.app.code_run_queries import CodeRunQueries
from perdura.app.code_run_views import namespace_view
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.infra.diagnostics.inference_usage import build_usage_view
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    new_post,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunStatus,
)
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    END_INFERENCE,
    SETTLE_CODE_RUN,
    ClaimCodeRun,
    EndInference,
    InferenceEnded,
    SettleCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    ContextInferenceOrigin,
    InferenceTurnRecord,
    NamespaceView,
    NamespaceWriter,
    inference_public_id,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
    event_action_id,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_ARCHIVE
from perdura.kernel.context.work.records import (
    WorkClock,
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.delivery.models import (
    DeliveryError,
    OutboundDelivery,
    ProviderReceipt,
)
from perdura.kernel.execution.handle_authorities import CONTEXT_HANDLE_TYPE
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
)
from perdura.kernel.execution.handle_state_refresh import (
    DurableControlStateSource,
    FirstAnswerHandleStateSource,
    OperationRecordStateSource,
    refresh_handle_observations,
)
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.observation_render import build_value_excerpt
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
    SecretName,
    StepId,
    WorkItemId,
)

pytestmark = pytest.mark.anyio


class _StoreReads:
    def __init__(self, path: Path, *, prices: ModelPrices | None = None) -> None:
        self.path = path
        self._prices = ModelPrices() if prices is None else prices

    def context_ids(self) -> tuple[ContextId, ...]:
        return (CONTEXT,)

    async def model_prices(self) -> ModelPrices:
        return self._prices

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        if context_id != CONTEXT:
            raise LookupError("Unknown Context")
        return await to_thread.run_sync(
            read_context_rows, self.path, context_id, question
        )

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        del context_id
        empty = StoreBytesView(bytes=0, sampled_at="2026-12-25T00:00:00Z")
        return empty, empty, 1

    async def inference_diagnostics(
        self,
        *,
        context_id: ContextId,
        inference_ids: tuple[InferenceAddress, ...],
        native_inferences: tuple[ContextInferenceOrigin, ...] = (),
    ) -> Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]:
        del context_id, inference_ids, native_inferences
        return {}


async def _submit_turn(
    context: LivedContext,
    inference,
    *,
    name: str,
    turn: int,
    usage: UsageMetrics | None,
    requested_at: float | None,
    submitted_at: float,
    started_at: float | None,
    settled_at: float | None,
    outcome: CodeRunOutcome = CodeRunOutcome.SUCCEEDED,
    title: str | None = None,
) -> CodeRunClaim:
    revision = await context.store.read(goal_revision)
    submission = CodeRunSubmission.model_validate(
        {
            "code_run_id": CodeRunId(name),
            "context_id": context.store.context_id,
            "canonical_code": "pass",
            "inputs": CodeRuntimePreparation(args=encoded_python_value({})),
            "goal_revision": revision,
            "inference_origin": inference.origin,
            "inference_turn": turn,
            "title": title,
        }
    )
    completion = ModelCompletion(
        content="",
        usage=usage or UsageMetrics(),
        finish_reason="tool_calls",
    ).model_dump(mode="json")
    await context.happens(
        SUBMIT_CODE_RUN,
        SubmitCodeRun(
            submission=submission,
            provider_completion=completion,
            requested_at=None if requested_at is None else OccurredAt(requested_at),
            message_id=MessageId(f"{name}:submitted"),
            occurred_at=OccurredAt(submitted_at),
            source=SOURCE,
        ),
    )
    claim = CodeRunClaim(
        code_run_id=submission.code_run_id,
        context_id=submission.context_id,
        claim_id=MessageId(f"{name}:claimed"),
        goal_revision=revision,
    )
    if started_at is not None:
        await context.happens(
            CLAIM_CODE_RUN,
            ClaimCodeRun(
                claim=claim,
                message_id=claim.claim_id,
                occurred_at=OccurredAt(started_at),
                source=SOURCE,
            ),
        )
    if settled_at is not None:
        await context.happens(
            SETTLE_CODE_RUN,
            SettleCodeRun(
                settlement=CodeRunSettlement(
                    claim=claim,
                    outcome=outcome,
                    detail="boom" if outcome is CodeRunOutcome.FAILED else "",
                ),
                awaited=True,
                message_id=MessageId(f"{name}:settled"),
                occurred_at=OccurredAt(settled_at),
                source=SOURCE,
            ),
        )
    return claim


async def test_execution_observability_distinguishes_unknown_cached_failed_cancelled_and_running(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    context = await open_lived_context(path)
    try:
        # 1. Execution with cached turn, unknown-usage/timing turn, failed code run, and final text turn.
        first = await context.answers(
            await context.hears("cached-and-unknown"), inference_id="inf-mixed"
        )
        await _submit_turn(
            context,
            first,
            name="r_cached000001",
            turn=0,
            usage=UsageMetrics(
                input_tokens=1_000,
                cached_input_tokens=600,
                cache_write_input_tokens=100,
                output_tokens=200,
                total_cost=0.05,
                cost_basis=CostBasis.PRICE_TABLE,
            ),
            requested_at=10.0,
            submitted_at=10.4,
            started_at=10.5,
            settled_at=11.0,
            title="Fetch data",
        )
        await _submit_turn(
            context,
            first,
            name="r_unknown00002",
            turn=1,
            usage=None,
            requested_at=None,
            submitted_at=12.0,
            started_at=12.0,
            settled_at=12.25,
            outcome=CodeRunOutcome.FAILED,
            title="Parse table",
        )
        await context.happens(
            END_INFERENCE,
            EndInference(
                ended=InferenceEnded(
                    context_id=CONTEXT,
                    inference_id=first.origin.operation_id,
                    goal_revision=await context.store.read(goal_revision),
                    inference_origin=first.origin,
                    provider_completion=ModelCompletion(
                        content="Finished",
                        usage=UsageMetrics(
                            input_tokens=1_200,
                            cached_input_tokens=900,
                            output_tokens=100,
                            total_cost=0.03,
                            cost_basis=CostBasis.PRICE_TABLE,
                        ),
                        finish_reason="stop",
                    ).model_dump(mode="json"),
                    inference_turn=2,
                    requested_at=OccurredAt(13.0),
                ),
                message_id=MessageId("inf-mixed:ended"),
                occurred_at=OccurredAt(13.2),
                source=SOURCE,
            ),
        )

        # 2. Cancelled execution with no completed turns.
        cancelled = await context.answers(
            await context.hears("cancel-me"), inference_id="inf-cancelled"
        )
        await context.stops()

        # 3. Failed execution with no completed turns.
        failed = await context.answers(
            await context.hears("fail-me"), inference_id="inf-failed"
        )
        await context.fails(
            failed,
            RunFailure(
                category=ErrorCategory.EXECUTION_FAILED,
                developer=DeveloperDiagnostic(summary="Upstream refused request."),
                exit_code=1,
                agent_sentence="Request failed.",
            ),
        )

        # 4. Running execution with one active unsettled code run.
        running = await context.answers(
            await context.hears("still-running"), inference_id="inf-running"
        )
        await _submit_turn(
            context,
            running,
            name="r_running00001",
            turn=0,
            usage=UsageMetrics(
                input_tokens=400,
                cached_input_tokens=0,
                output_tokens=50,
                total_cost=0.01,
                cost_basis=CostBasis.PRICE_TABLE,
            ),
            requested_at=40.0,
            submitted_at=40.3,
            started_at=40.4,
            settled_at=None,
            title="Long compute",
        )
    finally:
        await context.close()

    prices = ModelPrices(
        by_id={
            "priced": ProviderModelMetadata(
                model_id="priced",
                model_name="priced",
                provider="openai",
                input_price_per_1m=10.0,
                output_price_per_1m=20.0,
            )
        }
    )
    reads = _StoreReads(path, prices=prices)
    provider = ObservabilityQueryProvider(reads)

    mixed_id = inference_public_id(first.origin)
    mixed_view = await provider.inference_series(CONTEXT, mixed_id)
    usage_view = await build_usage_view(
        reads,
        lambda model_id: ("openai", model_id),
        prices=prices,
        context_id=CONTEXT,
        inference_id=mixed_id,
    )

    # Server totals match UsageView identically, including partial measured cost when a turn is unmeasured.
    assert (
        mixed_view.summary.usage.input_tokens
        == usage_view.summary.total_input_tokens
        == 2_200
    )
    assert (
        mixed_view.summary.usage.cached_input_tokens
        == usage_view.summary.total_cached_input_tokens
        == 1_500
    )
    assert (
        mixed_view.summary.usage.output_tokens
        == usage_view.summary.total_output_tokens
        == 300
    )
    assert (
        mixed_view.summary.usage.cost_basis
        is usage_view.summary.cost_basis
        is CostBasis.NONE
    )
    assert mixed_view.summary.usage.measured_cost == usage_view.summary.measured_cost
    assert mixed_view.summary.usage.measured_cost.total_cost == pytest.approx(0.08)
    assert (
        mixed_view.summary.model_ms == 600
    )  # 400ms + 200ms (turn 1 has unknown model_ms)
    assert mixed_view.summary.code_ms == 750  # 500ms + 250ms
    assert mixed_view.summary.compute_ms == 1_350

    assert mixed_view.total_turns == 3
    t0, t1, t2 = mixed_view.turns
    assert (
        t0.status,
        t0.input_tokens,
        t0.cached_input_tokens,
        t0.output_tokens,
        t0.model_ms,
        t0.code_ms,
    ) == (
        ObservedInferenceTurnStatus.SUCCEEDED,
        1_000,
        600,
        200,
        400,
        500,
    )
    # Unknown usage and unknown model_ms stay None, never 0.
    assert t1.status is ObservedInferenceTurnStatus.FAILED
    assert t1.input_tokens is None
    assert t1.cached_input_tokens is None
    assert t1.output_tokens is None
    assert t1.model_ms is None
    assert t1.code_ms == 250
    assert t2.status is ObservedInferenceTurnStatus.SUCCEEDED
    assert (
        t2.input_tokens,
        t2.cached_input_tokens,
        t2.output_tokens,
        t2.model_ms,
        t2.code_ms,
    ) == (
        1_200,
        900,
        100,
        200,
        None,
    )

    cancelled_view = await provider.inference_series(
        CONTEXT, inference_public_id(cancelled.origin)
    )
    assert cancelled_view.summary.status is ObservedInferencePhase.CANCELLED
    assert len(cancelled_view.turns) == 1
    assert cancelled_view.turns[0].status is ObservedInferenceTurnStatus.CANCELLED
    assert cancelled_view.turns[0].input_tokens is None
    assert cancelled_view.turns[0].model_ms is None

    failed_view = await provider.inference_series(
        CONTEXT, inference_public_id(failed.origin)
    )
    assert failed_view.summary.status is ObservedInferencePhase.FAILED
    assert len(failed_view.turns) == 1
    assert failed_view.turns[0].status is ObservedInferenceTurnStatus.FAILED
    assert failed_view.turns[0].error == "Upstream refused request."

    running_view = await provider.inference_series(
        CONTEXT, inference_public_id(running.origin)
    )
    assert len(running_view.turns) == 1
    assert running_view.turns[0].status is ObservedInferenceTurnStatus.RUNNING
    assert running_view.turns[0].code_ms is None
    assert running_view.turns[0].model_ms == 300

    context_view = await provider.context_summary(CONTEXT)
    assert context_view.inference_count == 4
    assert context_view.model_ms == 900
    assert context_view.code_ms == 750


async def test_long_execution_pages_2000_turns_with_full_server_totals(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    context = await open_lived_context(path)
    try:
        admission = await context.answers(
            await context.hears("long-execution"), inference_id="inf-long-2000"
        )
        inference_op = admission.origin.operation_id

        def seed_turns(tx) -> None:
            tx.put(
                *(
                    InferenceTurnRecord(
                        seq=index,
                        message_id=MessageId(f"turn-msg-{index}"),
                        inference_id=inference_op,
                        turn=index,
                        requested_at=OccurredAt(1_000.0 + index * 2.0),
                        completed_at=OccurredAt(1_000.0 + index * 2.0 + 0.1),
                        model_id="long-model",
                        finish_reason="tool_calls",
                        usages=(
                            UsageMetrics(
                                input_tokens=100 + index,
                                cached_input_tokens=50,
                                output_tokens=10,
                                total_cost=0.001,
                                cost_basis=CostBasis.PRICE_TABLE,
                            ),
                        ),
                    )
                    for index in range(1_999)
                )
            )

        await context.store.step(seed_turns)
        await context.happens(
            END_INFERENCE,
            EndInference(
                ended=InferenceEnded(
                    context_id=CONTEXT,
                    inference_id=inference_op,
                    goal_revision=await context.store.read(goal_revision),
                    inference_origin=admission.origin,
                    provider_completion=ModelCompletion(
                        content="Done.",
                        usage=UsageMetrics(
                            input_tokens=100 + 1_999,
                            cached_input_tokens=50,
                            output_tokens=10,
                            total_cost=0.001,
                            cost_basis=CostBasis.PRICE_TABLE,
                        ),
                        finish_reason="stop",
                    ).model_dump(mode="json"),
                    inference_turn=1_999,
                    requested_at=OccurredAt(1_000.0 + 1_999 * 2.0),
                ),
                message_id=MessageId("long:end"),
                occurred_at=OccurredAt(1_000.0 + 1_999 * 2.0 + 0.1),
                source=SOURCE,
            ),
        )
    finally:
        await context.close()

    reads = _StoreReads(path)

    class Services:
        diagnostics = DiagnosticsQueries(ObservabilityQueryProvider(reads))

    app = FastAPI()
    app.include_router(observability_router)
    app.dependency_overrides[get_application_services] = Services

    @app.middleware("http")
    async def identity(request: Request, call_next):
        request.state.principal_id = "local:operator"
        request.state.capabilities = frozenset()
        return await call_next(request)

    inf_id = str(inference_public_id(admission.origin))
    expected_input = sum(100 + i for i in range(2_000))
    with TestClient(app, headers={"X-Request-ID": "long-obs"}) as client:
        first_page = client.get(
            f"/ui-api/v1/contexts/{CONTEXT}/inferences/{inf_id}/observability",
            params={"limit": 200},
        )
        assert first_page.status_code == 200, first_page.text
        body1 = first_page.json()
        assert body1["total_turns"] == 2_000
        assert len(body1["turns"]) == 200
        assert body1["turns"][0]["turn"] == 0
        assert body1["turns"][-1]["turn"] == 199
        assert body1["next_after"] == 199
        # Totals cover all 2,000 turns regardless of page size.
        assert body1["summary"]["usage"]["input_tokens"] == expected_input
        assert body1["summary"]["usage"]["cached_input_tokens"] == 50 * 2_000
        assert body1["summary"]["usage"]["output_tokens"] == 10 * 2_000
        assert body1["summary"]["model_ms"] == 100 * 2_000

        second_page = client.get(
            f"/ui-api/v1/contexts/{CONTEXT}/inferences/{inf_id}/observability",
            params={"after": 199, "limit": 200},
        )
        assert second_page.status_code == 200
        body2 = second_page.json()
        assert body2["summary"] is None
        assert body2["diagnostics"] == []
        assert len(body2["turns"]) == 200
        assert body2["turns"][0]["turn"] == 200
        assert body2["turns"][-1]["turn"] == 399
        assert body2["next_after"] == 399

        last_page = client.get(
            f"/ui-api/v1/contexts/{CONTEXT}/inferences/{inf_id}/observability",
            params={"after": 1_799, "limit": 200},
        )
        assert last_page.status_code == 200
        body_last = last_page.json()
        assert body_last["summary"] is None
        assert len(body_last["turns"]) == 200
        assert body_last["turns"][0]["turn"] == 1_800
        assert body_last["turns"][-1]["turn"] == 1_999
        assert body_last["next_after"] is None


async def test_namespace_view_reports_saved_unsaved_oversized_secret_and_live_handles(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    context = await open_lived_context(path)
    try:
        inference = await context.answers(await context.hears("inspect-namespace"))
        claim = await context.runs("r_ns0000000001", inference, title="Prepare state")
        open_call = await context.calls(
            claim, "shell.run", {"command": "sleep 60"}, phase=OperationPhase.EXECUTING
        )
        done_call = await context.calls(
            claim,
            "web.request",
            {"url": "https://example.test"},
            phase=OperationPhase.EXECUTING,
        )
        await context.returns(done_call, {"status": 200})

        work_id = WorkItemId("w_ledger000001")
        work_created_at = OccurredAt(250.0)
        secret_ref = OpaqueSecretRef(name=SecretName("api_token"))
        secret_excerpt = build_value_excerpt(secret_ref, 120)
        assert "top-secret" not in secret_excerpt

        observation = AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(
                AgentDataPlaneHandleObservation(
                    public_path="me.context",
                    handle_type="AgentHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="agent",
                        identity={"context_id": str(CONTEXT)},
                        reference=ReferenceState.PRESENT,
                        summary="present",
                    ),
                ),
                AgentDataPlaneHandleObservation(
                    public_path="proc",
                    handle_type="ShellHandle",
                    lifecycle_kind=HandleLifecycleKind.RESOURCE,
                    state=HandleStateResult(
                        kind="shell",
                        identity={"operation_id": str(open_call.operation_id)},
                        details={"command": "sleep 60"},
                        reference=ReferenceState.PRESENT,
                        session=SessionState.OPEN,
                        result=ResultState.PENDING,
                        summary="present session=open result=pending",
                    ),
                ),
                AgentDataPlaneHandleObservation(
                    public_path="req",
                    handle_type="WebRequestHandle",
                    lifecycle_kind=HandleLifecycleKind.RESOURCE,
                    state=HandleStateResult(
                        kind="web_request",
                        identity={"operation_id": str(done_call.operation_id)},
                        details={"url": "https://example.test"},
                        reference=ReferenceState.PRESENT,
                        result=ResultState.PENDING,
                        summary="present result=pending",
                    ),
                ),
                AgentDataPlaneHandleObservation(
                    public_path="item",
                    handle_type="WorkItemHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="work_item",
                        identity={"work_item_id": str(work_id)},
                        reference=ReferenceState.PRESENT,
                        summary="present",
                    ),
                ),
            ),
            variables=(
                AgentDataPlaneVariable(
                    public_path="count",
                    value_type="int",
                    bounded_value_excerpt="42",
                    estimated_bytes=28,
                    last_changed_step_id=StepId(str(claim.claim_id)),
                ),
                AgentDataPlaneVariable(
                    public_path="big_table",
                    value_type="bytes",
                    bounded_value_excerpt="b'...'",
                    estimated_bytes=2_500_000,
                    last_changed_step_id=StepId(str(claim.claim_id)),
                    checkpoint_omission=AgentDataPlaneBufferOverLimitOmission(
                        kind=CheckpointOmissionKind.BUFFER_OVER_OBJECT_LIMIT,
                        buffer_bytes=2_500_000,
                        limit_bytes=1_000_000,
                    ),
                ),
                AgentDataPlaneVariable(
                    public_path="live_lock",
                    value_type="lock",
                    bounded_value_excerpt="<unlocked _thread.lock>",
                    estimated_bytes=64,
                    last_changed_step_id=StepId(str(claim.claim_id)),
                    checkpoint_omission=AgentDataPlaneUnserializableOmission(
                        kind=CheckpointOmissionKind.UNSERIALIZABLE,
                        error="TypeError: cannot pickle '_thread.lock' object",
                    ),
                ),
                AgentDataPlaneVariable(
                    public_path="token_ref",
                    value_type="OpaqueSecretRef",
                    bounded_value_excerpt=secret_excerpt,
                    estimated_bytes=48,
                    last_changed_step_id=StepId(str(claim.claim_id)),
                ),
            ),
            variable_memory_total_bytes=2_500_140,
        )

        def seed_namespace_and_work(tx) -> None:
            tx.put(
                WorkItemRecord(
                    work_item_id=work_id,
                    context_id=CONTEXT,
                    goal="Reconcile Q4 ledger",
                    phase=WorkPhase.ACTIVE,
                    clock=WorkClock(
                        created_at=work_created_at,
                        updated_at=work_created_at,
                        events=(work_created_at,),
                    ),
                ),
                NamespaceView(
                    claim_id=claim.claim_id,
                    observation=observation.model_dump(mode="json"),
                    writers=(
                        NamespaceWriter(
                            claim_id=claim.claim_id,
                            code_run_id=claim.code_run_id,
                            title="Prepare state",
                        ),
                    ),
                ),
            )

        await context.store.step(seed_namespace_and_work)
        await context.ends(claim)
    finally:
        await context.close()

    view = read_context_rows(
        path,
        CONTEXT,
        lambda rows: namespace_view(rows, OccurredAt(500.0)),
    )
    assert view.total_bytes == 2_500_140
    by_var = {item.name: item for item in view.variables}
    assert by_var["count"].saved is True
    assert by_var["count"].oversized is False
    assert by_var["count"].excerpt == "42"
    assert by_var["big_table"].saved is False
    assert by_var["big_table"].oversized is True
    assert (
        by_var["big_table"].unsaved_kind
        is CheckpointOmissionKind.BUFFER_OVER_OBJECT_LIMIT
    )
    assert (
        by_var["big_table"].unsaved_buffer_bytes,
        by_var["big_table"].unsaved_limit_bytes,
    ) == (
        2_500_000,
        1_000_000,
    )
    assert by_var["live_lock"].saved is False
    assert by_var["live_lock"].unsaved_kind is CheckpointOmissionKind.UNSERIALIZABLE
    assert "cannot pickle" in (by_var["live_lock"].unsaved_detail or "")
    assert by_var["token_ref"].excerpt == secret_excerpt

    # me.context is omitted just like the Agent's own [Handles] section.
    by_handle = {item.name: item for item in view.handles}
    assert "me.context" not in by_handle
    assert by_handle["proc"].open is True
    assert by_handle["proc"].reference is ReferenceState.PRESENT
    assert by_handle["proc"].session is SessionState.OPEN
    assert by_handle["proc"].result is ResultState.PENDING
    assert by_handle["proc"].since == open_call.requested_at

    # Settled operation handle is refreshed live from OPERATION row, not stale sandbox snapshot.
    assert by_handle["req"].open is False
    assert by_handle["req"].result is ResultState.COMPLETED
    assert by_handle["req"].operation_outcome is OperationOutcome.SUCCEEDED
    assert by_handle["req"].since == done_call.requested_at

    assert by_handle["item"].open is True
    assert by_handle["item"].since == work_created_at
    assert by_handle["item"].details.get("goal") == "Reconcile Q4 ledger"


def _send_record(
    message_id: MessageId,
    *,
    recipient: str,
    outcome: OperationOutcome,
) -> NativeOperationRecord:
    operation_id = OperationId(f"send-{message_id}-{recipient}")
    error = DeliveryError(
        category=DeliveryErrorCategory.PROVIDER_REJECTION,
        detail="chat is closed",
    )
    return NativeOperationRecord(
        operation_id=operation_id,
        context_id=CONTEXT,
        run_id=None,
        origin=MessageOperationOrigin(message_id=message_id),
        request=SyscallRequest(
            name=SyscallName("message.deliver"),
            arguments={},
            result_authority=MessageAuthority.RUNTIME,
        ),
        request_message_id=MessageId(f"{operation_id}:req"),
        requested_at=OccurredAt(10.0),
        deadline_at=None,
        phase=OperationPhase.SETTLED,
        outcome=outcome,
        result=SyscallResult(
            value=ProviderReceipt(receipt_id=f"rcpt-{recipient}").model_dump(
                mode="json"
            )
        )
        if outcome is OperationOutcome.SUCCEEDED
        else None,
        error=SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("delivery_failed"),
            developer=DeveloperDiagnostic(summary=error.detail),
            agent_sentence="The Message was not sent.",
            details=error.model_dump(mode="json"),
        )
        if outcome is OperationOutcome.FAILED
        else None,
        terminal_message_id=MessageId(f"{operation_id}:set"),
        terminal_at=OccurredAt(11.0),
        host_handle_source_operation_id=None,
        delivery=OutboundDelivery(
            endpoint_id=CHAT,
            provider_target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider="slack",
                chat_id=recipient,
                profile_id=None,
                profile_owner=None,
                binding=HostControlDeliveryBinding(),
            ),
        ),
    )


async def test_namespace_handle_states_match_kernel_authorities_for_every_kind(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    context = await open_lived_context(path)
    try:
        inference = await context.answers(await context.hears("check-handles"))
        claim = await context.runs("r_hp0000000001", inference, title="Check handles")
        open_op = await context.calls(
            claim, "shell.run", {"command": "sleep 60"}, phase=OperationPhase.EXECUTING
        )
        done_op = await context.calls(
            claim,
            "web.request",
            {"url": "https://example.test"},
            phase=OperationPhase.EXECUTING,
        )
        await context.returns(done_op, {"status": 200})

        channel = operator_channel_id(CONTEXT)
        sender = context_endpoint_id(CONTEXT)
        text_msg_id = MessageId("msg-plain-text")
        card_answered_and_failed = MessageId("card-answered-and-failed")
        card_delivered_and_failed = MessageId("card-delivered-and-failed")
        card_all_failed = MessageId("card-all-failed")

        async def post(
            msg_id: MessageId,
            content,
            *,
            sender_id=sender,
            reply_to: MessageId | None = None,
            at: float,
        ) -> None:
            await context.happens(
                POST_MESSAGE,
                new_post(
                    msg_id,
                    channel_id=channel,
                    sender=sender_id,
                    says=content,
                    at=OccurredAt(at),
                    reply_to=reply_to,
                ),
            )

        await post(
            text_msg_id,
            TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
            at=20.0,
        )
        for card_id, at in (
            (card_answered_and_failed, 30.0),
            (card_delivered_and_failed, 40.0),
            (card_all_failed, 50.0),
        ):
            await post(
                card_id,
                InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=CONTEXT,
                    run_id=None,
                    request=ConfirmationRequest(
                        intent=InteractionIntent.CONFIRMATION,
                        title="Confirm",
                        body="Proceed?",
                    ),
                ),
                at=at,
            )
        await post(
            MessageId("card-answered-reply"),
            InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ConfirmationResponse(
                    intent=InteractionIntent.CONFIRMATION, confirmed=True
                ),
            ),
            sender_id=dashboard_endpoint_id(CONTEXT),
            reply_to=card_answered_and_failed,
            at=35.0,
        )

        work_id = WorkItemId("w_parity000001")
        sub_id = SubscriptionId("sub_parity0001")
        sub_reg_msg = MessageId("msg-sub-registered")

        observation = AgentDataPlaneNamespaceObservation(
            functions=(),
            variables=(),
            variable_memory_total_bytes=0,
            handles=(
                AgentDataPlaneHandleObservation(
                    public_path="op_running",
                    handle_type="ShellHandle",
                    lifecycle_kind=HandleLifecycleKind.RESOURCE,
                    state=HandleStateResult(
                        kind="shell",
                        identity={"operation_id": str(open_op.operation_id)},
                        reference=ReferenceState.PRESENT,
                        session=SessionState.OPEN,
                        result=ResultState.PENDING,
                        summary="present session=open result=pending",
                    ),
                ),
                AgentDataPlaneHandleObservation(
                    public_path="op_done",
                    handle_type="WebRequestHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="web_request",
                        identity={"operation_id": str(done_op.operation_id)},
                        reference=ReferenceState.PRESENT,
                        result=ResultState.PENDING,
                        summary="present result=pending",
                    ),
                ),
                AgentDataPlaneHandleObservation(
                    public_path="work_active",
                    handle_type="WorkItemHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="work_item",
                        identity={"work_item_id": str(work_id)},
                        reference=ReferenceState.PRESENT,
                        summary="present",
                    ),
                ),
                AgentDataPlaneHandleObservation(
                    public_path="work_gone",
                    handle_type="WorkItemHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="work_item",
                        identity={"work_item_id": "w_missing00001"},
                        reference=ReferenceState.PRESENT,
                        summary="present",
                    ),
                ),
                AgentDataPlaneHandleObservation(
                    public_path="watch",
                    handle_type="EventSubscriptionHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="event_subscription",
                        identity={"subscription_id": str(sub_id)},
                        reference=ReferenceState.PRESENT,
                        summary="present",
                    ),
                ),
                AgentDataPlaneHandleObservation(
                    public_path="msg_plain",
                    handle_type="CommunicationMessageHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="communication_message",
                        identity={"message_id": str(text_msg_id)},
                        reference=ReferenceState.PRESENT,
                        summary="present",
                    ),
                ),
                # A CommunicationMessageHandle pointing at a card follows its own Handle type,
                # not InteractionRequestHandle's result rule.
                AgentDataPlaneHandleObservation(
                    public_path="msg_as_card",
                    handle_type="CommunicationMessageHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="communication_message",
                        identity={"message_id": str(card_answered_and_failed)},
                        reference=ReferenceState.PRESENT,
                        summary="present",
                    ),
                ),
                # Card with one answered response and one failed delivery -> completed.
                AgentDataPlaneHandleObservation(
                    public_path="card_answered_failed",
                    handle_type="ConfirmationRequestHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="confirmation_request",
                        identity={"message_id": str(card_answered_and_failed)},
                        reference=ReferenceState.PRESENT,
                        result=ResultState.PENDING,
                        summary="present result=pending",
                    ),
                ),
                # Card with one delivered and one failed delivery (unanswered) -> still pending.
                AgentDataPlaneHandleObservation(
                    public_path="card_delivered_failed",
                    handle_type="ConfirmationRequestHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="confirmation_request",
                        identity={"message_id": str(card_delivered_and_failed)},
                        reference=ReferenceState.PRESENT,
                        result=ResultState.PENDING,
                        summary="present result=pending",
                    ),
                ),
                # Card whose deliveries all failed without response -> completed.
                AgentDataPlaneHandleObservation(
                    public_path="card_all_failed",
                    handle_type="ConfirmationRequestHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="confirmation_request",
                        identity={"message_id": str(card_all_failed)},
                        reference=ReferenceState.PRESENT,
                        result=ResultState.PENDING,
                        summary="present result=pending",
                    ),
                ),
                # Wrong request Handle type for a confirmation card -> gone.
                AgentDataPlaneHandleObservation(
                    public_path="card_wrong_intent",
                    handle_type="ApprovalRequestHandle",
                    lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
                    state=HandleStateResult(
                        kind="approval_request",
                        identity={"message_id": str(card_delivered_and_failed)},
                        reference=ReferenceState.PRESENT,
                        result=ResultState.PENDING,
                        summary="present result=pending",
                    ),
                ),
            ),
        )

        tick = EventFunctionAction(name="tick", code="async def tick(event):\n    pass")

        def seed_rows(tx) -> None:
            tx.put(
                tick,
                WorkItemRecord(
                    work_item_id=work_id,
                    context_id=CONTEXT,
                    goal="Verify handle parity",
                    phase=WorkPhase.ACTIVE,
                    clock=WorkClock(
                        created_at=OccurredAt(100.0),
                        updated_at=OccurredAt(100.0),
                        events=(OccurredAt(100.0),),
                    ),
                ),
                EventSubscriptionRecord(
                    subscription=HeldSubscription(
                        subscription_id=sub_id,
                        owner_context_id=CONTEXT,
                        source=TimerEverySource(seconds=60.0),
                        filesystem_source=None,
                        action=event_action_id(tick),
                        origin=EventSubscriptionOrigin.AGENT,
                    ),
                    registered_message_id=sub_reg_msg,
                    registered_at=OccurredAt(150.0),
                ),
                # Card A: answered + failed delivery
                _send_record(
                    card_answered_and_failed,
                    recipient="chat-ok",
                    outcome=OperationOutcome.SUCCEEDED,
                ),
                _send_record(
                    card_answered_and_failed,
                    recipient="chat-fail",
                    outcome=OperationOutcome.FAILED,
                ),
                # Card B: delivered + failed delivery, unanswered
                _send_record(
                    card_delivered_and_failed,
                    recipient="chat-ok",
                    outcome=OperationOutcome.SUCCEEDED,
                ),
                _send_record(
                    card_delivered_and_failed,
                    recipient="chat-fail",
                    outcome=OperationOutcome.FAILED,
                ),
                # Card C: all deliveries failed, unanswered
                _send_record(
                    card_all_failed,
                    recipient="chat-fail-1",
                    outcome=OperationOutcome.FAILED,
                ),
                _send_record(
                    card_all_failed,
                    recipient="chat-fail-2",
                    outcome=OperationOutcome.FAILED,
                ),
                NamespaceView(
                    claim_id=claim.claim_id,
                    observation=observation.model_dump(mode="json"),
                    writers=(
                        NamespaceWriter(
                            claim_id=claim.claim_id,
                            code_run_id=claim.code_run_id,
                            title="Check handles",
                        ),
                    ),
                ),
            )

        await context.store.step(seed_rows)

        # Refresh through the live kernel authorities (same path as handles_as_now).
        authorities = context_state_durable_control_authorities(
            context, CONTEXT, messages=context
        )
        del authorities[CONTEXT_HANDLE_TYPE]
        kernel_refreshed = await refresh_handle_observations(
            observation,
            FirstAnswerHandleStateSource(
                sources=(
                    OperationRecordStateSource(context, CONTEXT),
                    DurableControlStateSource(authorities=authorities),
                )
            ),
            step_started_at=OccurredAt(600.0),
            holding_run_id=None,
        )
    finally:
        await context.close()

    dashboard_view = read_context_rows(
        path,
        CONTEXT,
        lambda rows: namespace_view(
            rows,
            OccurredAt(600.0),
        ),
    )

    kernel_by_name = {
        item.public_path: item.state for item in kernel_refreshed.observation.handles
    }
    dash_by_name = {item.name: item for item in dashboard_view.handles}
    assert set(dash_by_name) == set(kernel_by_name)

    for name, expected in kernel_by_name.items():
        actual = dash_by_name[name]
        assert actual.reference is expected.reference, name
        assert actual.session is expected.session, name
        assert actual.result is expected.result, name
        assert actual.states == expected.summary, name

    assert dash_by_name["card_answered_failed"].result is ResultState.COMPLETED
    assert dash_by_name["card_answered_failed"].open is False
    assert dash_by_name["card_delivered_failed"].result is ResultState.PENDING
    assert dash_by_name["card_delivered_failed"].open is True
    assert dash_by_name["card_all_failed"].result is ResultState.COMPLETED
    assert dash_by_name["card_all_failed"].open is False
    assert dash_by_name["card_wrong_intent"].reference is ReferenceState.GONE
    assert dash_by_name["msg_as_card"].result is None
    assert dash_by_name["watch"].since == OccurredAt(150.0)


async def test_released_steps_show_changes_and_their_own_namespace(
    tmp_path: Path,
) -> None:
    released = await open_released("two_steps", tmp_path)
    try:
        (store,) = released.stores.values()
        pages = CodeRunQueries(DashboardReads(store), clock=lambda: OccurredAt(9.0))
        context = store.context_id
        call = call_context()
        first, second = (await pages.list_code_runs(call, context)).unwrap().items
        detail = (await pages.detail(call, context, first.code_run_id)).unwrap()
        later = (await pages.detail(call, context, second.code_run_id)).unwrap()
        namespace = await pages.namespace(call, context, code_run_id=second.code_run_id)
        assert detail.namespace_changes is not None
        (change,) = detail.namespace_changes.variables
        assert (change.name, change.kind, change.previous, change.current) == (
            "total",
            "added",
            None,
            "42",
        )
        assert later.namespace_changes is not None
        assert later.namespace_changes.variables == ()
        (total,) = namespace.unwrap().variables
        assert total.name == "total"
        assert total.excerpt == "42"
        assert total.written_by is not None
        assert total.written_by.code_run_id == first.code_run_id
    finally:
        await released.close()


@pytest.mark.parametrize("which", ["separated", "foreign", "missing"])
async def test_archived_step_reads_only_its_own_request(
    tmp_path: Path, which: str
) -> None:
    released = await open_released("two_steps", tmp_path)
    try:
        (store,) = released.stores.values()
        pages = CodeRunQueries(DashboardReads(store), clock=lambda: OccurredAt(9.0))
        context = store.context_id
        call = call_context()
        first, second = (await pages.list_code_runs(call, context)).unwrap().items
        archive, other = await store.read(
            lambda rows: (
                rows.get(CODE_RUN_ARCHIVE, first.code_run_id),
                rows.get(CODE_RUN_ARCHIVE, second.code_run_id),
            )
        )
        assert archive is not None and other is not None
        assert archive.request_message_id and other.request_message_id
        if which == "separated":
            # Put the preceding subscription fact between the Step and its request.
            with closing(sqlite3.connect(store.log.path)) as log:
                (start,) = log.execute(
                    "SELECT seq FROM message_log WHERE name = 'step.started' ORDER BY seq LIMIT 1"
                ).fetchone()
                log.execute(
                    "UPDATE message_log SET seq = -seq WHERE seq IN (?, ?)",
                    (start - 1, start),
                )
                log.execute(
                    "UPDATE message_log SET seq = ? WHERE seq = ?", (start - 1, -start)
                )
                log.execute(
                    "UPDATE message_log SET seq = ? WHERE seq = ?", (start, 1 - start)
                )
                log.commit()
        else:
            identity = other.request_message_id if which == "foreign" else None
            await store.step(
                lambda tx: tx.put(
                    archive.model_copy(update={"request_message_id": identity})
                )
            )
        detail = (await pages.detail(call, context, first.code_run_id)).unwrap()
        prompt = (await pages.prompt(call, context, first.code_run_id)).unwrap()
        namespace = (
            await pages.namespace(call, context, code_run_id=first.code_run_id)
        ).unwrap()
        if which == "separated":
            assert detail.namespace_changes is not None
            assert [item.name for item in detail.namespace_changes.variables] == [
                "total"
            ]
            assert prompt.messages
            assert [item.name for item in namespace.variables] == ["total"]
        else:
            assert detail.namespace_changes is None
            assert prompt.messages is None
            assert namespace.left_by is None and not namespace.variables
    finally:
        await released.close()


async def test_released_archived_code_run_without_execution_ms_shows_unknown_code_time(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    context = await open_lived_context(path)
    try:
        admission = await context.answers(
            await context.hears("released-unmeasured"), inference_id="inf-released"
        )
        claim = await _submit_turn(
            context,
            admission,
            name="r_rel000000001",
            turn=0,
            usage=UsageMetrics(
                input_tokens=500,
                cached_input_tokens=100,
                output_tokens=50,
                total_cost=0.01,
                cost_basis=CostBasis.PRICE_TABLE,
            ),
            requested_at=10.0,
            submitted_at=10.4,
            started_at=10.5,
            settled_at=11.0,
            title="Released step",
        )
        await context.store.step(
            lambda tx: tx.put(
                ArchivedCodeRun(
                    code_run_id=str(claim.code_run_id),
                    status=ArchivedCodeRunStatus.SUCCEEDED,
                    execution_ms=None,
                )
            )
        )
        await context.happens(
            END_INFERENCE,
            EndInference(
                ended=InferenceEnded(
                    context_id=CONTEXT,
                    inference_id=admission.origin.operation_id,
                    goal_revision=await context.store.read(goal_revision),
                    inference_origin=admission.origin,
                    provider_completion=ModelCompletion(
                        content="Done.",
                        usage=UsageMetrics(
                            input_tokens=600,
                            cached_input_tokens=200,
                            output_tokens=20,
                            total_cost=0.01,
                            cost_basis=CostBasis.PRICE_TABLE,
                        ),
                        finish_reason="stop",
                    ).model_dump(mode="json"),
                    inference_turn=1,
                    requested_at=OccurredAt(12.0),
                ),
                message_id=MessageId("inf-released:ended"),
                occurred_at=OccurredAt(12.3),
                source=SOURCE,
            ),
        )
    finally:
        await context.close()

    provider = ObservabilityQueryProvider(_StoreReads(path))
    inf_id = inference_public_id(admission.origin)
    run_view = await provider.inference_series(CONTEXT, inf_id)
    ctx_view = await provider.context_summary(CONTEXT)

    # Even though started_at and settled_at are present, the released archive recorded
    # no execution_ms so code_ms stays unknown (None), matching app/code_run_facts.code_ms.
    assert run_view.turns[0].code_ms is None
    assert run_view.summary is not None
    assert run_view.summary.code_ms is None
    assert run_view.summary.model_ms == 700
    assert ctx_view.code_ms is None
    assert ctx_view.inferences[0].code_ms is None
