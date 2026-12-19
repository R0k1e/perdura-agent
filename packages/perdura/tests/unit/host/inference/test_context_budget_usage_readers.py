"""Behavior of the token-budget readers TOKEN-RATIO-001/002 add to kernel.execution.usage."""

from __future__ import annotations

from helpers.conversation_state import conversation_of
from helpers.long_context_history import long_context
from helpers.mock_provider import execute_python_completion
from helpers.step_prompts import step_prompt_state
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.provider import ProviderErrorCode, UsageMetrics
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.usage import (
    BOOTSTRAP_CHARACTERS_PER_TOKEN,
    characters_per_token_ratio,
    most_recent_measured_input_tokens,
    most_recent_step_context_overflow,
)
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)

_CONTEXT_ID = ContextId("long-context")
_RECORDED_PROMPTS: dict[StepId, AgentPromptSnapshot] = {}

_RUN_ID = RunId("run-0")
_MODEL_ID = "provider/model"


_BASE = long_context(runs=1, steps_per_run=1, messages_per_run=0).state


def _snapshot(*, static_prompt: str) -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_visible_messages=(),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=1,
        static_prompt_content=static_prompt,
        context_prefix=ContextPrefix(
            sections=(
                {
                    "kind": "context",
                    "title": "Context",
                    "body": "instructions",
                    "placement": "definition",
                },
            ),
        ),
        retained_turns=(),
        current_mailbox_content="mailbox",
        current_inbox_message_ids=(),
        timezone_policy={},
    )


def _step(index: int) -> StepProjection:
    return StepProjection(
        step_id=StepId(f"step-{index}"),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        seq=StepSeq(index),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId(f"step-{index}-started"),
        started_at=OccurredAt(float(index + 1)),
        inbox_message_ids=(),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=StepOutput(value=None), error=None
        ),
        terminal_message_id=MessageId(f"step-{index}:completed"),
        terminal_at=OccurredAt(1.0),
    )


def _decision_operation(
    index: int,
    *,
    model_id: str | None = _MODEL_ID,
    input_tokens: int | None = 100,
    static_prompt: str = "static prompt text",
    outcome: OperationOutcome = OperationOutcome.SUCCEEDED,
    error_code: str = "transport_failed",
    operation_id: str | None = None,
) -> NativeOperationRecord:
    completion = execute_python_completion(
        "Recording usage.",
        "value = 1",
        usage=UsageMetrics(input_tokens=input_tokens),
    )
    # One commit writes the compact operation and the Step's own prompt
    # record together, so a fixture that records a decision records both.
    _RECORDED_PROMPTS[StepId(f"step-{index}")] = _snapshot(static_prompt=static_prompt)
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(operation_id)
        if operation_id is not None
        else OperationId(
            derive_operation_id(
                step_id=f"step-{index}",
                operation_ordinal=DECISION_OPERATION_ORDINAL,
            )
        ),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        origin=StepOperationOrigin(step_id=StepId(f"step-{index}")),
        request=SyscallRequest(
            name=MODEL_INFER_SYSCALL,
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "driver": {"kind": "llm", "model_id": model_id, "description": ""},
            },
        ),
        request_message_id=MessageId(f"decision-{index}-requested"),
        deadline_at=OccurredAt(30.0),
        requested_at=OccurredAt(1.0),
        phase=OperationPhase.SETTLED,
        outcome=outcome,
        terminal_message_id=MessageId(f"decision-{index}-terminal"),
        terminal_at=OccurredAt(2.0),
        result=(
            SyscallResult(value=completion.model_dump(mode="json"))
            if outcome is OperationOutcome.SUCCEEDED
            else None
        ),
        error=(
            None
            if outcome is OperationOutcome.SUCCEEDED
            else SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode(error_code),
                developer=DeveloperDiagnostic(summary="inference failed"),
                agent_sentence="inference failed",
                details=None,
            )
        ),
    )


def _state(
    *, steps: tuple[StepProjection, ...], operations: tuple[NativeOperationRecord, ...]
) -> ContextState:
    return ContextState(
        record=_BASE.record,
        communication=_BASE.communication,
        runs=(
            _BASE.runs[0].model_copy(
                update={"step_ids": tuple(step.step_id for step in steps)}
            ),
        ),
        operations=NativeOperationState(operations=operations),
        steps=steps,
        conversation=conversation_of(steps),
        step_prompts=step_prompt_state(
            *(
                (operation.origin.step_id, _RECORDED_PROMPTS[operation.origin.step_id])
                for operation in operations
                if isinstance(operation.origin, StepOperationOrigin)
                and operation.origin.step_id in _RECORDED_PROMPTS
            )
        ),
    )


def test_most_recent_measured_input_tokens_reads_the_latest_reporting_step() -> None:
    state = _state(
        steps=(_step(0), _step(1), _step(2)),
        operations=(
            _decision_operation(0, input_tokens=50),
            _decision_operation(1, input_tokens=None),
            _decision_operation(2, input_tokens=131_000),
        ),
    )

    assert most_recent_measured_input_tokens(state, _MODEL_ID) == 131_000


def test_most_recent_measured_input_tokens_skips_back_to_the_last_reporting_step() -> (
    None
):
    """A provider that stopped reporting usage does not make the decision see
    zero: the last Step that did report one is still read (TOKEN-RATIO-002)."""
    state = _state(
        steps=(_step(0), _step(1)),
        operations=(
            _decision_operation(0, input_tokens=50),
            _decision_operation(1, input_tokens=None),
        ),
    )

    assert most_recent_measured_input_tokens(state, _MODEL_ID) == 50


def test_most_recent_measured_input_tokens_is_none_with_no_recorded_usage() -> None:
    state = _state(
        steps=(_step(0),), operations=(_decision_operation(0, input_tokens=None),)
    )

    assert most_recent_measured_input_tokens(state, _MODEL_ID) is None


def test_a_measured_input_is_no_anchor_for_another_model() -> None:
    """After a model change the conversation's newest measurement belongs to the
    earlier model, so the new model has no measured anchor yet."""
    state = _state(
        steps=(_step(0), _step(1)),
        operations=(
            _decision_operation(0, input_tokens=50),
            _decision_operation(1, model_id="other/model", input_tokens=9_000),
        ),
    )

    assert most_recent_measured_input_tokens(state, "other/model") == 9_000
    assert most_recent_measured_input_tokens(state, _MODEL_ID) is None


def test_most_recent_measured_input_tokens_is_none_for_a_conversation_with_no_steps() -> (
    None
):
    state = _state(steps=(), operations=())

    assert most_recent_measured_input_tokens(state, _MODEL_ID) is None


def test_most_recent_step_context_overflow_reads_the_latest_steps_failure() -> None:
    state = _state(
        steps=(_step(0), _step(1)),
        operations=(
            _decision_operation(0, outcome=OperationOutcome.SUCCEEDED),
            _decision_operation(
                1,
                outcome=OperationOutcome.FAILED,
                error_code=ProviderErrorCode.CONTEXT_OVERFLOW.value,
            ),
        ),
    )

    assert most_recent_step_context_overflow(state) is True


def test_most_recent_step_context_overflow_is_false_for_a_different_failure() -> None:
    state = _state(
        steps=(_step(0),),
        operations=(
            _decision_operation(
                0,
                outcome=OperationOutcome.FAILED,
                error_code="transport_failed",
            ),
        ),
    )

    assert most_recent_step_context_overflow(state) is False


def test_most_recent_step_context_overflow_is_false_when_a_later_step_succeeded() -> (
    None
):
    """Only the latest Step's own failure counts, not an earlier one's."""
    state = _state(
        steps=(_step(0), _step(1)),
        operations=(
            _decision_operation(
                0,
                outcome=OperationOutcome.FAILED,
                error_code=ProviderErrorCode.CONTEXT_OVERFLOW.value,
            ),
            _decision_operation(1, outcome=OperationOutcome.SUCCEEDED),
        ),
    )

    assert most_recent_step_context_overflow(state) is False


def test_ratio_falls_back_to_the_bootstrap_constant_with_no_recorded_pair() -> None:
    state = _state(steps=(), operations=())

    ratio = characters_per_token_ratio(state, _CONTEXT_ID, model_id=_MODEL_ID)

    assert ratio.is_bootstrap is True
    assert ratio.value == BOOTSTRAP_CHARACTERS_PER_TOKEN


def test_ratio_is_computed_from_recorded_characters_and_tokens() -> None:
    state = _state(
        steps=(_step(0),),
        operations=(_decision_operation(0, input_tokens=10, static_prompt="x" * 100),),
    )

    ratio = characters_per_token_ratio(state, _CONTEXT_ID, model_id=_MODEL_ID)

    assert ratio.is_bootstrap is False
    assert ratio.value > 0


def test_ratio_folds_in_request_order_not_in_operation_identity_order() -> None:
    """COST-COMMIT-009: the running ratio follows the Context's own chronology.

    The two inferences below are requested in one order and carry identities
    that sort in the opposite one. Folding an exponential moving average in
    identity order would weight the older prompt as if it were the newer, so
    the two orders give two different values and the reader has to state
    which one it means. It means the order the requests committed in, which
    is the order `NativeOperationState` holds them in.
    """

    first_requested = _decision_operation(
        0,
        operation_id="zzzz-requested-first",
        input_tokens=10,
        static_prompt="x" * 100,
    )
    second_requested = _decision_operation(
        1,
        operation_id="aaaa-requested-second",
        input_tokens=10,
        static_prompt="x" * 1_000,
    )
    chronological = _state(
        steps=(_step(0), _step(1)),
        operations=(first_requested, second_requested),
    )
    reversed_order = _state(
        steps=(_step(0), _step(1)),
        operations=(second_requested, first_requested),
    )

    third_requested = _decision_operation(
        2,
        operation_id="mmmm-requested-third",
        input_tokens=10,
        static_prompt="x" * 100,
    )
    with_a_third = _state(
        steps=(_step(0), _step(1), _step(2)),
        operations=(first_requested, second_requested, third_requested),
    )

    folded = characters_per_token_ratio(chronological, _CONTEXT_ID, model_id=_MODEL_ID)
    other_order = characters_per_token_ratio(
        reversed_order, _CONTEXT_ID, model_id=_MODEL_ID
    )
    after_a_third = characters_per_token_ratio(
        with_a_third, _CONTEXT_ID, model_id=_MODEL_ID
    )
    short_prompt_alone = characters_per_token_ratio(
        _state(steps=(_step(0),), operations=(first_requested,)),
        _CONTEXT_ID,
        model_id=_MODEL_ID,
    )

    assert folded.value != other_order.value
    # Folding one more pair moves the running value toward that pair, so the
    # pair folded last is the one recorded last -- the tuple's own order.
    assert abs(after_a_third.value - short_prompt_alone.value) < abs(
        folded.value - short_prompt_alone.value
    )


def test_ratio_only_folds_pairs_from_the_deciding_model() -> None:
    state = _state(
        steps=(_step(0), _step(1)),
        operations=(
            _decision_operation(0, model_id=_MODEL_ID, input_tokens=10),
            _decision_operation(1, model_id="other/model", input_tokens=10_000),
        ),
    )

    ratio = characters_per_token_ratio(state, _CONTEXT_ID, model_id=_MODEL_ID)

    # Only step-0's pair (the requested model) contributes; step-1's very
    # different (chars, tokens) pair belongs to a different model and must not
    # move this ratio.
    other_model_ratio = characters_per_token_ratio(
        state, _CONTEXT_ID, model_id="other/model"
    )
    assert ratio.value != other_model_ratio.value
