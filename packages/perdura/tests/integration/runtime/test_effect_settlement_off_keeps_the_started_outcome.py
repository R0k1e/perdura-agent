"""effect_settlement off withdraws uncertainty without inventing an outcome.

Public startup records the switch. Public recovery settles a started lost
terminal, a known not-dispatched operation, and an already settled success.
A second start does not execute again. The temp Host's prompt states the
uncertainty only while the switch is on.
"""

from __future__ import annotations

import json
import shutil
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.config_service import (
    TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS,
)
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.native_active_run import native_active_run
from helpers.native_run_execution import build_native_execution_supervisor
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
    SyscallResult,
    operation_outcome_certainty,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneVariable,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    MessageGuideContribution,
    MessagePresentation,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.tool.handle_ready import HandleReady, ShellInvocationIdentity
from perdura.app.ablation_surfaces import (
    EFFECT_SETTLEMENT_SURFACE,
    projects_recorded_effect_uncertainty,
    resolved_interrupted_operation_recovery,
    withdrawn_tool_modules,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
    FinalRuntimeBootstrapConfig,
)
from perdura.app.message_history import (
    MAX_HISTORY_PAGE_SIZE,
    MessageHistoryApplicationService,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)
from perdura.kernel.ablation import AblationPolicy, ResearchSubAblation
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.presentation_catalog import HANDLE_READY_VISIBILITY
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_observation_rendering import (
    CallResult,
    render_call_result,
)
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
)
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    render_variables_section,
)
from perdura.kernel.execution.agent_prompt_segments import (
    ContextPrefix,
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.models import StepError
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.step_interruption import (
    EFFECT_UNCERTAINTY_CLAUSE,
    InterruptedInboxDisposition,
    StepFailureOrigin,
)
from perdura.kernel.execution.step_prompt_record import derive_step_prompt_record
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    STEP_REPORT_VISIBILITY,
    StepReport,
    StepReportOutcome,
    step_report_message_definition,
)
from perdura.kernel.execution.step_report_transform import (
    StepReportPresentation,
    step_report_guide_contribution,
)
from perdura.kernel.instance.run_manifest import RUN_MANIFEST_RECORDED_NAME
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HandleReadyPresentation,
    handle_ready_guide,
    handle_ready_message_definition,
)
from perdura.kernel.run.interrupted_step_recovery import (
    RUNTIME_INTERRUPTED_BEFORE_EXECUTION,
    RUNTIME_INTERRUPTED_DURING_EXECUTION,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    RecordSyscallSuccess,
)
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    digest_retained_input,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    FIRST_SANDBOX_OPERATION_ORDINAL,
    derive_operation_id,
)
from returns.result import Success
from support.rendered_item import render_one_item

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:effect-settlement"),
)
_KEPT_NAME = "kept_name"


def _policy(*, project: bool) -> AblationPolicy:
    if project:
        return AblationPolicy()
    return AblationPolicy(
        research=ResearchSubAblation(
            effect_settlement=False,
            reason="measure the Agent-visible uncertainty projection",
        )
    )


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Resolve Mise tool paths before the probe's HOME is empty."""

    python_path = Path(sys.executable)
    uv = shutil.which("uv")
    assert python_path.is_file()
    assert uv is not None
    uv_path = Path(uv)
    assert uv_path.is_file()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    return {"python": python_path, "uv": uv_path}


@dataclass
class _CountingFactory:
    activations: list[object] = field(default_factory=list)

    @asynccontextmanager
    async def __call__(self, *, activation, filesystem):
        del filesystem
        self.activations.append(activation)
        raise AssertionError("a recovered effect must not open a runtime")
        yield


def _operation_id(step_id: StepId, ordinal: int) -> OperationId:
    return OperationId(
        derive_operation_id(step_id=str(step_id), operation_ordinal=ordinal)
    )


def _syscall_request(
    *,
    operation_id: OperationId,
    owner: ContextId,
    run_id: RunId,
    step_id: StepId,
    name: str,
    at: float,
) -> Command:
    return Command(
        command_id=CommandId(f"request-{operation_id}"),
        name=RECORD_SYSCALL_REQUEST,
        data=RecordSyscallRequest(
            host_handle_source_operation_id=None,
            operation_id=operation_id,
            context_id=owner,
            run_id=run_id,
            origin=StepOperationOrigin(step_id=step_id),
            request=SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            message_id=MessageId(f"requested-{operation_id}"),
            occurred_at=OccurredAt(at),
            deadline_at=OccurredAt(at + 30),
        ),
    )


def _started(operation_id: OperationId, at: float) -> Command:
    return Command(
        command_id=CommandId(f"started-{operation_id}"),
        name=RECORD_SYSCALL_EXECUTION_STARTED,
        data=RecordSyscallExecutionStarted(
            operation_id=operation_id,
            message_id=MessageId(f"started-message-{operation_id}"),
            occurred_at=OccurredAt(at),
        ),
    )


def _succeeded(
    operation_id: OperationId, at: float, value: dict[str, object]
) -> Command:
    return Command(
        command_id=CommandId(f"success-{operation_id}"),
        name=RECORD_SYSCALL_SUCCESS,
        data=RecordSyscallSuccess(
            operation_id=operation_id,
            result=SyscallResult(value=value),
            message_id=MessageId(f"succeeded-{operation_id}"),
            occurred_at=OccurredAt(at),
        ),
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    variable = AgentDataPlaneVariable(
        public_path=_KEPT_NAME,
        value_type="int",
        bounded_value_excerpt="1",
        estimated_bytes=1,
    )
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(variable,),
        variable_memory_total_bytes=1,
        read_public_paths=(_KEPT_NAME,),
    )


def _prompt(step_id: StepId, step_index: StepSeq, inbox: tuple[MessageId, ...]):
    namespace = _namespace()
    body = render_variables_section(namespace)
    section = AgentDataPlaneSection(
        kind=AgentDataPlaneSectionKind.VARIABLES,
        title="Variables",
        body=body,
        placement=SectionPlacement.STATE,
    )
    sections = (section,)
    snapshot = AgentPromptSnapshot(
        context_prefix=ContextPrefix(),
        current_state=CurrentState(
            step_index=step_index,
            form=StateSegmentForm.FULL,
            sections=sections,
            full_sections=sections,
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=step_index,
        namespace_observation=namespace,
        current_visible_messages=(),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content="Execute the admitted request.",
        retained_turns=(),
        current_mailbox_content="Admitted request",
        current_inbox_message_ids=inbox,
        timezone_policy=TimezonePolicy(),
    )
    return snapshot, derive_step_prompt_record(snapshot, step_id=step_id)


def _docs(policy: AblationPolicy):
    registry = PluginRegistry(
        withdrawn_tool_modules=withdrawn_tool_modules(policy, chromium_ready=True)
    )
    return registry.build_tool_docs_snapshot()


def _message(name, payload, message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=_SOURCE,
            at=OccurredAt(12),
        ),
        data=payload,
    )


def _render_report(error: StepError, policy: AblationPolicy) -> str:
    report = StepReport(
        context_id=ContextId("context-under-test"),
        run_id=RunId("run-under-test"),
        step_id=StepId("step-under-test"),
        index=StepSeq(0),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.FAILED,
        error=error,
    )
    return render_one_item(
        definition=step_report_message_definition(lambda state, _message: state),
        presentation=MessagePresentation(projector=StepReportPresentation()),
        visibility=STEP_REPORT_VISIBILITY,
        message=_message(STEP_REPORT, report, "step-report"),
        context=AgentViewContext(
            timezone_policy=TimezonePolicy(),
            tool_docs_snapshot=_docs(policy),
        ),
        guide_contributions=((step_report_guide_contribution(), "core.run"),),
    )


def _render_handle(
    *,
    operation_id: OperationId,
    status: OperationOutcome,
    error_summary: str | None,
    policy: AblationPolicy,
) -> tuple[dict[str, object], tuple[str, ...], str]:
    ready = HandleReady(
        operation_id=operation_id,
        context_id=ContextId("context-under-test"),
        owner_run_id=RunId("run-under-test"),
        identity=ShellInvocationIdentity(
            invocation_id="invocation-1",
            session_id="session-1",
            command=("printf", "kept"),
        ),
        operation="shell.invocation",
        status=status,
        error_summary=error_summary,
    )
    message = _message(HANDLE_READY, ready, "handle-ready")
    context = AgentViewContext(
        timezone_policy=TimezonePolicy(),
        tool_docs_snapshot=_docs(policy),
    )
    projected = HandleReadyPresentation()(message, context)
    rendered = render_one_item(
        definition=handle_ready_message_definition(lambda state, _message: state),
        presentation=MessagePresentation(projector=HandleReadyPresentation()),
        visibility=HANDLE_READY_VISIBILITY,
        message=message,
        context=context,
        guide_contributions=(
            (
                MessageGuideContribution(
                    target=HANDLE_READY,
                    contributor_id="readiness",
                    contributor=handle_ready_guide,
                    injection_rule="Describe exceptional outcomes.",
                ),
                "core",
            ),
        ),
    )
    return projected.data, handle_ready_guide(message, context), rendered


async def _recover(root: Path, *, project: bool) -> tuple[ContextState, StepId, dict]:
    policy = _policy(project=project)
    factory = _CountingFactory()

    async def complete(run):
        del run

    async with native_active_run(root) as (opened, owner, run_id, step_id):
        state = await opened.contexts.snapshot(owner)
        step = state.step(step_id)
        decision_id = _operation_id(step_id, DECISION_OPERATION_ORDINAL)
        started_id = _operation_id(step_id, FIRST_SANDBOX_OPERATION_ORDINAL)
        waiting_id = _operation_id(step_id, FIRST_SANDBOX_OPERATION_ORDINAL + 1)
        settled_id = _operation_id(step_id, FIRST_SANDBOX_OPERATION_ORDINAL + 2)
        snapshot, prompt = _prompt(step_id, step.seq, step.inbox_message_ids)
        commands = [
            Command(
                command_id=CommandId(f"decision-{step_id}"),
                name=RECORD_STEP_DECISION_REQUEST,
                data=RecordStepDecisionRequest(
                    operation_id=decision_id,
                    context_id=owner,
                    run_id=run_id,
                    origin=StepOperationOrigin(step_id=step_id),
                    request=SyscallRequest(
                        name=MODEL_INFER_SYSCALL,
                        result_authority=MessageAuthority.RUNTIME,
                        arguments={},
                    ),
                    retained_input_sha256=digest_retained_input(
                        snapshot.model_dump(mode="json")
                    ),
                    prompt=prompt,
                    message_id=MessageId(f"decision-requested-{step_id}"),
                    occurred_at=OccurredAt(6),
                    deadline_at=OccurredAt(30),
                ),
            ),
            _started(decision_id, 6.5),
            _succeeded(decision_id, 7, {"ok": True}),
            _syscall_request(
                operation_id=started_id,
                owner=owner,
                run_id=run_id,
                step_id=step_id,
                name="file.write",
                at=8,
            ),
            _started(started_id, 8.5),
            _syscall_request(
                operation_id=waiting_id,
                owner=owner,
                run_id=run_id,
                step_id=step_id,
                name="file.read",
                at=8.6,
            ),
            _syscall_request(
                operation_id=settled_id,
                owner=owner,
                run_id=run_id,
                step_id=step_id,
                name="file.write",
                at=8.7,
            ),
            _started(settled_id, 8.8),
            _succeeded(settled_id, 8.9, {"written": True}),
        ]
        for command in commands:
            await opened.commands.submit(owner, command, deadline=actor_test_deadline())
        async with build_native_execution_supervisor(
            opened.contexts,
            root,
            factory,
            complete,
            owner=owner,
            operation_recovery=resolved_interrupted_operation_recovery(policy),
            project_effect_uncertainty=projects_recorded_effect_uncertainty(policy),
        ) as execution:
            await execution.start(owner)
        first = await opened.contexts.snapshot(owner)
        async with build_native_execution_supervisor(
            opened.contexts,
            root,
            factory,
            complete,
            owner=owner,
            operation_recovery=resolved_interrupted_operation_recovery(policy),
            project_effect_uncertainty=projects_recorded_effect_uncertainty(policy),
        ) as execution:
            await execution.start(owner)
        second = await opened.contexts.snapshot(owner)
    ids = {
        "started": started_id,
        "waiting": waiting_id,
        "settled": settled_id,
    }
    assert factory.activations == []
    assert second.operations.get(started_id) == first.operations.get(started_id)
    assert second.operations.get(waiting_id) == first.operations.get(waiting_id)
    assert second.operations.get(settled_id) == first.operations.get(settled_id)
    return first, step_id, ids


def _assert_recovered(state: ContextState, step_id: StepId, ids: dict) -> StepError:
    started = state.operations.require(ids["started"])
    waiting = state.operations.require(ids["waiting"])
    settled = state.operations.require(ids["settled"])
    assert started.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert (
        operation_outcome_certainty(started.phase, started.outcome)
        is OperationOutcomeCertainty.MAY_HAVE_RUN
    )
    assert started.error is not None
    assert started.error.code == RUNTIME_INTERRUPTED_DURING_EXECUTION
    assert waiting.outcome is OperationOutcome.CANCELLED
    assert (
        operation_outcome_certainty(waiting.phase, waiting.outcome)
        is OperationOutcomeCertainty.NOT_STARTED
    )
    assert waiting.error is not None
    assert waiting.error.code == RUNTIME_INTERRUPTED_BEFORE_EXECUTION
    assert settled.outcome is OperationOutcome.SUCCEEDED
    assert (
        operation_outcome_certainty(settled.phase, settled.outcome)
        is OperationOutcomeCertainty.TERMINAL_RESULT
    )
    assert settled.succeeded_result == SyscallResult(value={"written": True})
    terminal = state.step(step_id).terminal
    assert terminal is not None and terminal.error is not None
    assert terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED
    assert terminal.interruption is not None
    assert terminal.interruption.execution.code_began is True
    assert terminal.interruption.execution.outcome_unknown_operation_ids == (
        ids["started"],
    )
    assert (
        terminal.interruption.inbox_disposition
        is InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN
    )
    recorded = state.step_prompts.get(step_id)
    assert recorded is not None
    segment = recorded.turn.state_segment
    assert segment is not None
    assert segment.namespace_observation.read_public_paths == (_KEPT_NAME,)
    assert _KEPT_NAME in segment.rendered_text
    return terminal.error


@pytest.mark.anyio
async def test_started_lost_terminals_keep_their_outcome_on_and_off(
    tmp_path: Path, isolated_home: dict[str, Path]
) -> None:
    del isolated_home
    on_root = tmp_path / "on"
    off_root = tmp_path / "off"
    on_root.mkdir()
    off_root.mkdir()
    on_state, on_step, on_ids = await _recover(on_root, project=True)
    off_state, off_step, off_ids = await _recover(off_root, project=False)
    on_error = _assert_recovered(on_state, on_step, on_ids)
    off_error = _assert_recovered(off_state, off_step, off_ids)
    assert EFFECT_UNCERTAINTY_CLAUSE in on_error.developer.summary
    assert off_error.developer.summary == on_error.developer.summary
    assert EFFECT_UNCERTAINTY_CLAUSE in on_error.agent_sentence
    assert EFFECT_UNCERTAINTY_CLAUSE not in off_error.agent_sentence
    assert on_error.agent_sentence == (
        f"{off_error.agent_sentence}; {EFFECT_UNCERTAINTY_CLAUSE}"
    )
    on_segment = on_state.step_prompts.get(on_step).turn.state_segment
    off_segment = off_state.step_prompts.get(off_step).turn.state_segment
    assert on_segment is not None and off_segment is not None
    assert (
        on_segment.namespace_observation.read_public_paths
        == off_segment.namespace_observation.read_public_paths
    )
    assert on_segment.rendered_text == off_segment.rendered_text
    on_call = render_call_result(
        CallResult(
            step_index=StepSeq(0),
            outcome=StepReportOutcome.FAILED,
            report=StepReport(
                context_id=ContextId("context-under-test"),
                run_id=RunId("run-under-test"),
                step_id=on_step,
                index=StepSeq(0),
                mode=StepMode.NORMAL,
                outcome=StepReportOutcome.FAILED,
                error=on_error,
            ),
        )
    ).text
    off_call = render_call_result(
        CallResult(
            step_index=StepSeq(0),
            outcome=StepReportOutcome.FAILED,
            report=StepReport(
                context_id=ContextId("context-under-test"),
                run_id=RunId("run-under-test"),
                step_id=off_step,
                index=StepSeq(0),
                mode=StepMode.NORMAL,
                outcome=StepReportOutcome.FAILED,
                error=off_error,
            ),
        )
    ).text
    assert EFFECT_UNCERTAINTY_CLAUSE in on_call
    assert EFFECT_UNCERTAINTY_CLAUSE not in off_call
    assert off_call in on_call
    on_report = _render_report(on_error, _policy(project=True))
    off_report = _render_report(off_error, _policy(project=False))
    assert EFFECT_UNCERTAINTY_CLAUSE in on_report
    assert EFFECT_UNCERTAINTY_CLAUSE not in off_report
    assert (_KEPT_NAME in on_report) == (_KEPT_NAME in off_report)
    started = on_state.operations.require(on_ids["started"])
    assert started.error is not None
    on_data, on_guide, on_handle = _render_handle(
        operation_id=on_ids["started"],
        status=started.outcome,
        error_summary=started.error.developer.summary,
        policy=_policy(project=True),
    )
    off_data, off_guide, off_handle = _render_handle(
        operation_id=off_ids["started"],
        status=off_state.operations.require(off_ids["started"]).outcome,
        error_summary=started.error.developer.summary,
        policy=_policy(project=False),
    )
    assert on_data["status"] == OperationOutcome.OUTCOME_UNKNOWN.value
    assert on_data["operation_id"] == str(on_ids["started"])
    assert "status" not in off_data
    assert "error_sentence" not in off_data
    assert off_data["operation_id"] == str(off_ids["started"])
    assert on_guide
    assert off_guide == ()
    assert OperationOutcome.OUTCOME_UNKNOWN.value in on_handle
    assert OperationOutcome.OUTCOME_UNKNOWN.value not in off_handle
    assert str(on_ids["started"]) in on_handle
    assert str(off_ids["started"]) in off_handle
    assert EFFECT_SETTLEMENT_SURFACE in _docs(_policy(project=False)).withdrawn_modules
    assert (
        EFFECT_SETTLEMENT_SURFACE not in _docs(_policy(project=True)).withdrawn_modules
    )


def _bootstrap(policy: AblationPolicy) -> FinalBootstrapConfig:
    return FinalBootstrapConfig(
        runtime=FinalRuntimeBootstrapConfig(
            step_execution=StepExecutionConfig(
                runtime_operation_timeout_seconds=(
                    TEST_RUNTIME_OPERATION_TIMEOUT_SECONDS
                )
            ),
            ablation=policy,
        ),
    )


async def _manifests(history: MessageHistoryApplicationService):
    result = await history.instance(
        BoundaryCallContext(
            request_id=RequestId("effect-settlement-manifest"),
            principal_id=PrincipalId("local:operator"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            trace_context=BoundaryTraceContext(),
        ),
        after=LogPosition(0),
        limit=MAX_HISTORY_PAGE_SIZE,
    )
    assert isinstance(result, Success), result
    page = result.unwrap()
    return tuple(
        dict(record.data)
        for record in page.records
        if record.message_name == str(RUN_MANIFEST_RECORDED_NAME)
        if isinstance(record.data, dict)
    )


@pytest.mark.anyio
async def test_a_temp_host_records_effect_settlement_without_a_second_outcome(
    tmp_path: Path, isolated_home: dict[str, Path]
) -> None:
    del isolated_home
    factory = DefaultApplicationServicesFactory(
        plugin_package_roots=plugin_package_root_store_for_tests()
    )
    async with factory.open(
        config=_bootstrap(_policy(project=True)),
        store_root=tmp_path / "host-on",
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        (on_manifest,) = await _manifests(services.history)
    async with factory.open(
        config=_bootstrap(_policy(project=False)),
        store_root=tmp_path / "host-off",
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ) as services:
        (off_manifest,) = await _manifests(services.history)

    assert on_manifest["effect_settlement"] is True
    assert off_manifest["effect_settlement"] is False
    assert off_manifest["research_reason"]
    recorded = json.dumps(off_manifest)
    assert "outcome_unknown" not in recorded
    assert "cancelled" not in recorded
