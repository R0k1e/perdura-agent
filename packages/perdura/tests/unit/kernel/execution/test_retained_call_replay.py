"""A retained Step replays its call (a-retained-step-replays-its-call).

The renderer matrix behind RTC-001..RTC-004, RTC-006, RTC-007 and RTC-010..012:
which retained turns replay their call, what a call result states, where it
travels, and what the size readers count. Every answered rendering is compared
with the base path's rendering of the same Steps.
"""

from __future__ import annotations

import json

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.recorded_prompt_histories import capture_definition
from perdura.abi.execution.canonical_code import (
    ReturnConstruct,
    ReturnConstructKind,
    ReturnNotTaken,
    ReturnNotTakenReason,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
    MediaRefBlock,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall, UsageMetrics
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import DurableCommunicationMessageProjection
from perdura.kernel.execution.agent_call_result import (
    answered_call_result,
    call_result_step,
    separate_call_outputs,
)
from perdura.kernel.execution.agent_observation_rendering import (
    CallResult,
    render_call_result,
)
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
    AgentProviderMessage,
    AgentProviderRole,
    render_agent_prompt,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
)
from perdura.kernel.execution.prompt_composition import (
    provider_message_breakdown,
    provider_messages_text,
)
from perdura.kernel.execution.return_not_taken import (
    return_not_taken_sentence,
    return_not_taken_summary,
)
from perdura.kernel.execution.step_report import StepReport, StepReportOutcome
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.transcript import render_generation_turn
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import ValidationError

_STEP_TWO_CODE = (
    "bal = get_account_balance_bank_api(user_id='user_123', "
    "account_type='checking')\nprint(bal)"
)


def _run() -> RunRecord:
    return long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]


def _context(message_id: str) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(base_instructions=("Do the work.",)),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=LONG_CONTEXT_ID,
                goal="Preserve the recorded call and result",
            ),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=AgentVisibleMessageMeta(
                    message_id=MessageId(message_id),
                    name=parse_message_name("communication.message_posted"),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test:replay"),
                    ),
                    authority=MessageAuthority.RUNTIME,
                    at="1970-01-01T00:00:01+00:00",
                ),
                data=DurableCommunicationMessageProjection(
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT, text=message_id
                    ),
                    attachments=(),
                    parent_preview=None,
                ),
                guide=("read",),
            ),
        ),
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def _code(index: int) -> str:
    return _STEP_TWO_CODE if index == 2 else f"print('step-{index}')"


def _call_completion(index: int, *, text: str | None = None) -> ModelCompletion:
    return ModelCompletion(
        content=f"Intent of step {index}." if text is None else text,
        finish_reason="tool_calls",
        usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        tool_calls=(
            ModelToolCall(
                call_id=f"call-{index}",
                name="execute_python",
                arguments={"code": _code(index)},
            ),
        ),
    )


def _reply_completion(index: int) -> ModelCompletion:
    return ModelCompletion(
        content=f"Reply of step {index}.",
        finish_reason="stop",
        usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
    )


def _observation(index: int) -> str:
    """A plain observation Step `index` recorded: Step `index - 1`'s stdout."""

    return f"[Observations] Step={index}\n\n[stdout]\nstep-{index - 1}-out"


def _report(index: int, *, text: str = "") -> StepReport:
    return StepReport(
        context_id=LONG_CONTEXT_ID,
        run_id=RunId("run-0"),
        step_id=StepId(f"step-{index}"),
        index=StepSeq(index),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.COMPLETED,
        text_output=text,
    )


def _call_result(index: int) -> CallResult:
    """Step `index`'s call result: it printed `step-<index>-out`."""

    return CallResult(
        step_index=StepSeq(index),
        outcome=StepReportOutcome.COMPLETED,
        report=_report(index, text=f"step-{index}-out"),
    )


def _result_text(index: int) -> str:
    """What Step `index` recorded when it observed Step `index - 1`'s result."""

    return render_call_result(_call_result(index - 1)).text


def _turn(
    index: int,
    completion: ModelCompletion | None = None,
    *,
    answered: bool = True,
) -> AgentGenerationTurn:
    return AgentGenerationTurn(
        step_id=StepId(f"step-{index}"),
        step_index=StepSeq(index),
        mailbox_content=f'[{{"text":"mailbox-{index}"}}]',
        observations_content=_result_text(index) if answered else _observation(index),
        observation_is_call_result=answered,
        completion=_call_completion(index) if completion is None else completion,
        definition=capture_definition(
            context=_context("recorded"),
            run=_run(),
            namespace=_namespace(),
            run_started_at=OccurredAt(2.0),
        ),
    )


def _policy(*, replay: bool) -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=16,
        code_context_keep_steps=0,
        replay_retained_calls=replay,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
    )


def _snapshot(
    turns: tuple[AgentGenerationTurn, ...],
    *,
    current: int,
    call_result: CallResult | None = None,
    replay: bool = True,
) -> AgentPromptSnapshot:
    run = _run()
    assert run.started_at is not None
    rendered = render_agent_prompt(
        context=_context(f"mailbox-{current}"),
        run=run,
        run_started_at=run.started_at,
        step_index=StepSeq(current),
        prior_turns=turns,
        window_policy=_policy(replay=replay),
        namespace=_namespace(),
        call_result=call_result,
    )
    if call_result is not None:
        return rendered
    return rendered.model_copy(update={"observations_content": _observation(current)})


def _without_observation(turn: AgentGenerationTurn) -> AgentGenerationTurn:
    return turn.model_copy(
        update={"observations_content": "", "observation_is_call_result": False}
    )


def _roles(messages: tuple[AgentProviderMessage, ...]) -> list[str]:
    return [message.role.value for message in messages]


def test_each_adjacent_retained_call_is_replayed_before_its_result() -> None:
    """RTC-001/RTC-002: the through-case at Step 3 with Steps 0-2 retained."""

    turns = (_turn(0, answered=False), _turn(1), _turn(2))
    messages = _snapshot(
        turns, current=3, call_result=_call_result(2)
    ).provider_messages
    # The same Steps with each moved result left out, rendered through the
    # base path: every user message after a replayed call must equal it.
    base = (
        _snapshot(
            (turns[0], *(_without_observation(turn) for turn in turns[1:])),
            current=3,
            replay=False,
        )
        .model_copy(update={"observations_content": ""})
        .provider_messages
    )

    assert _roles(messages) == [
        "system",
        *("user", "assistant", "tool") * 3,
        "user",
    ]
    for step in range(3):
        call, result = messages[2 + 3 * step], messages[3 + 3 * step]
        assert call.content == f"Intent of step {step}."
        assert call.tool_calls == _call_completion(step).tool_calls
        assert result.tool_call_id == f"call-{step}"
        assert result.content == _result_text(step + 1)
    assert messages[8].tool_calls[0].arguments == {"code": _STEP_TWO_CODE}
    # The window's first user message keeps the observation its producing
    # Step (outside the window) recorded; every later one carries none.
    assert messages[1] == base[1]
    assert [messages[4], messages[7], messages[10]] == [base[3], base[5], base[7]]


def test_a_call_is_replayed_only_when_its_successor_recorded_its_result() -> None:
    """RTC-003: a reply without a call, a gap in the Steps, and the Step right
    before a gap all render exactly as the base path renders them."""

    turns = (
        _turn(0, answered=False),
        _turn(1, _reply_completion(1)),
        _turn(2, answered=False),
        _turn(4, answered=False),
    )
    messages = _snapshot(turns, current=6).provider_messages
    base = _snapshot(
        (turns[0], _without_observation(turns[1]), *turns[2:]), current=6
    ).provider_messages

    assert _roles(messages) == [
        "system",
        "user",
        "assistant",
        "tool",
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
        "assistant",
        "user",
    ]
    # Step 0's call answers Step 1's recorded result; Step 1 replied without
    # a call, so Step 2 kept its own observation; Steps 2 and 4 each precede
    # a gap.
    assert messages[3].content == _result_text(1)
    assert messages[4:] == base[3:]


def test_a_successor_recorded_without_the_result_form_answers_nothing() -> None:
    """RTC-004 / the Step's own recorded switch decides: Steps recorded as
    plain observations render as the base path renders them, whatever the
    current Step's switch says."""

    turns = (_turn(0, answered=False), _turn(1, answered=False))

    on = _snapshot(turns, current=2, replay=True).provider_messages
    off = _snapshot(turns, current=2, replay=False).provider_messages

    assert on == off
    assert _roles(on) == ["system", "user", "assistant", "user", "assistant", "user"]


def test_a_call_without_text_is_replayed_and_skipped_without_its_result() -> None:
    """A forced call carries no text: answered, it is an assistant message
    with the call alone; unanswered, the turn is skipped as the base path
    does."""

    turns = (_turn(0, _call_completion(0, text=""), answered=False),)
    messages = _snapshot(
        turns, current=1, call_result=_call_result(0)
    ).provider_messages
    base = _snapshot(turns, current=1, replay=False).provider_messages

    assert _roles(messages) == ["system", "user", "assistant", "tool", "user"]
    assert messages[2].content == ""
    assert messages[2].tool_calls[0].call_id == "call-0"
    assert _roles(base) == ["system", "user", "assistant", "user"]


@pytest.mark.parametrize(
    "missing", ["observation_is_call_result", "replay_retained_calls"]
)
def test_current_snapshot_requires_its_explicit_replay_annotations(
    missing: str,
) -> None:
    turns = (_turn(0, answered=False), _turn(1, answered=False))
    switched_off = _snapshot(turns, current=2, replay=False)
    payload = switched_off.model_dump(mode="json")
    restored = AgentPromptSnapshot.model_validate(payload)
    assert restored.provider_messages == switched_off.provider_messages

    if missing == "observation_is_call_result":
        payload.pop(missing)
    else:
        payload["window_policy"].pop(missing)
    with pytest.raises(ValidationError, match=missing):
        AgentPromptSnapshot.model_validate(payload)


def test_the_retained_tail_boundary_ends_on_a_silent_steps_result() -> None:
    """RTC-006/RTC-012: a Step that printed nothing still states its outcome,
    so its result is a non-empty boundary right before the current user
    message."""

    silent = CallResult(step_index=StepSeq(1), outcome=StepReportOutcome.COMPLETED)
    snapshot = _snapshot(
        (_turn(0, answered=False), _turn(1)), current=2, call_result=silent
    )
    messages = snapshot.provider_messages

    prefix = agent_prompt_cache_prefix(snapshot)

    assert messages[-2].content == "[Result] Step=1\noutcome: completed"
    assert prefix is not None
    boundary = prefix.directive.retained_tail
    assert boundary is not None
    assert boundary.message_index == len(messages) - 2
    assert messages[boundary.message_index].role is AgentProviderRole.TOOL
    assert boundary.content_characters == len(messages[-2].content)


def test_size_readers_count_the_replayed_code_and_the_call_results() -> None:
    """RTC-007: a 2,000-character call is in what the size readers measure,
    and call results are their own share of the breakdown."""

    long_code = "x = 1\n" * 333 + "yy"
    completion = ModelCompletion(
        content="Intent.",
        finish_reason="tool_calls",
        usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        tool_calls=(
            ModelToolCall(
                call_id="call-0",
                name="execute_python",
                arguments={"code": long_code},
            ),
        ),
    )
    turn = _turn(0, completion, answered=False)
    call_text = json.dumps({"code": long_code}, ensure_ascii=False)
    on = _snapshot((turn,), current=1, call_result=_call_result(0))
    off = _snapshot((turn,), current=1, replay=False)

    assert len(long_code) == 2_000
    assert len(render_generation_turn(turn, replays_calls=True)) == len(
        render_generation_turn(turn, replays_calls=False)
    ) + len("\n") + len(call_text)
    assert call_text in provider_messages_text(on)
    breakdown = provider_message_breakdown(on)
    assert breakdown.retained_assistant == len("Intent.\n") + len(call_text)
    assert breakdown.retained_tool == len(_result_text(1))
    assert breakdown.total == len(provider_messages_text(on))
    assert provider_message_breakdown(off).retained_tool == 0


def _show(text: str, media: tuple[MediaRefBlock, ...]) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(f"show-{text}"),
            name=parse_message_name("observation.show"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:replay"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"text": text, "offset": 0, "limit": 100, "total": len(text)},
        guide=(),
        media=media,
    )


def test_a_call_result_states_its_sections_in_one_fixed_order() -> None:
    """RTC-010: outcome; failed line and error; stdout; each show with its
    media; Handles now reachable; unshown structured inputs; park note; then
    the report's own guide."""

    image = MediaRefBlock(
        resource_id="resource:shown",
        path="/workdir/chart.png",
        filename="chart.png",
        media_type="image/png",
        sha256="a" * 64,
        source_path="/workdir/chart.png",
    )
    report = StepReport(
        context_id=LONG_CONTEXT_ID,
        run_id=RunId("run-0"),
        step_id=StepId("step-4"),
        index=StepSeq(4),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.FAILED,
        error=StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(
                summary="Line 3: x[9]\nIndexError: list index out of range"
            ),
            agent_sentence="Line 3: x[9]\nIndexError: list index out of range",
            location="agent_code:3",
        ),
        text_output="partial\n",
        handles_now_reachable=("FileHandle",),
        unshown_structured_inputs=("data/rows.csv",),
        unread_at_park=2,
    )
    rendering = render_call_result(
        CallResult(
            step_index=StepSeq(4),
            outcome=StepReportOutcome.FAILED,
            report=report,
            report_guide=("Fix the index before retrying.",),
            shows=(_show("chart drawn", (image,)),),
        )
    )

    assert rendering.text.split("\n") == [
        "[Result] Step=4",
        "outcome: failed",
        "failed line: 3",
        "error: Line 3: x[9]",
        "IndexError: list index out of range",
        "",
        "[stdout]",
        "partial",
        "",
        "",
        "[show] offset 0-11 of 11",
        "chart drawn",
        "",
        "handles now reachable: FileHandle",
        "unshown structured inputs: data/rows.csv",
        "unread at park: 2",
        "# guide",
        "Fix the index before retrying.",
    ]
    assert [segment.media for segment in rendering.items] == [(), (), (image,), ()]


def test_a_return_that_was_not_taken_reads_as_partial() -> None:
    """The replayed lead says the prefix stands. The stored outcome stays failed."""

    not_taken = ReturnNotTaken(
        reason=ReturnNotTakenReason.NAME_FROM_THIS_STEP,
        constructs=(ReturnConstruct(kind=ReturnConstructKind.NAME, name="rows"),),
    )
    sentence = return_not_taken_sentence(
        line=6, not_taken=not_taken, value_row_minted=False
    )
    report = StepReport(
        context_id=LONG_CONTEXT_ID,
        run_id=RunId("run-0"),
        step_id=StepId("step-4"),
        index=StepSeq(4),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.FAILED,
        error=StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(
                summary=return_not_taken_summary(
                    6, ReturnNotTakenReason.NAME_FROM_THIS_STEP
                )
            ),
            agent_sentence=sentence,
            location="agent_code:6",
            expected=True,
            return_not_taken=True,
        ),
    )
    rendering = render_call_result(
        CallResult(
            step_index=StepSeq(4),
            outcome=StepReportOutcome.FAILED,
            report=report,
        )
    )

    assert rendering.text.startswith(
        "[Result] Step=4\n"
        "outcome: partial\n"
        "at line: 6\n"
        "error: Return not taken at line 6:"
    )
    assert sentence in rendering.text
    assert report.outcome is StepReportOutcome.FAILED
    failed_line_label = "failed line:"
    assert failed_line_label not in rendering.text


def test_an_expected_failure_that_is_not_a_missed_return_still_reads_as_failed() -> (
    None
):
    """The partial lead is the return-not-taken prefix, not every expected error."""

    sentence = (
        'wait() needs a started WorkItem; "ship the report" is already completed.'
    )
    report = StepReport(
        context_id=LONG_CONTEXT_ID,
        run_id=RunId("run-0"),
        step_id=StepId("step-4"),
        index=StepSeq(4),
        mode=StepMode.NORMAL,
        outcome=StepReportOutcome.FAILED,
        error=StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary=sentence),
            agent_sentence=sentence,
            location="agent_code:2",
            expected=True,
        ),
    )
    rendering = render_call_result(
        CallResult(
            step_index=StepSeq(4),
            outcome=StepReportOutcome.FAILED,
            report=report,
        )
    )

    assert rendering.text.startswith(
        f"[Result] Step=4\noutcome: failed\nfailed line: 2\nerror: {sentence}"
    )
    assert report.outcome is StepReportOutcome.FAILED


def test_the_form_applies_after_a_retained_call_right_before_this_step() -> None:
    turns = (_turn(0, answered=False), _turn(1, _reply_completion(1)), _turn(3))

    assert call_result_step(
        _policy(replay=True), prior_turns=turns[:1], step_index=StepSeq(1)
    ) == StepSeq(0)
    assert (
        call_result_step(
            _policy(replay=False), prior_turns=turns[:1], step_index=StepSeq(1)
        )
        is None
    )
    # The newest turn replied without a call, or is not the previous Step.
    assert (
        call_result_step(
            _policy(replay=True), prior_turns=turns[:2], step_index=StepSeq(2)
        )
        is None
    )
    assert (
        call_result_step(_policy(replay=True), prior_turns=turns, step_index=StepSeq(5))
        is None
    )


def test_a_calls_outputs_leave_the_mailbox_and_are_refused_there() -> None:
    """RTC-011: the answered call's report item and its shows are not Mailbox
    items; a result handed with a show still in the Mailbox is refused."""

    arrival = _context("mailbox-1").visible_messages[0]
    report_item = arrival.model_copy(
        update={
            "meta": arrival.meta.model_copy(
                update={
                    "message_id": MessageId("report-0"),
                    "name": parse_message_name("step.report"),
                }
            )
        }
    )
    shown = _show("chart drawn", ())

    mailbox, report, shows = separate_call_outputs(
        (report_item, arrival, shown), report_message_id=MessageId("report-0")
    )

    assert (mailbox, report, shows) == ((arrival,), report_item, (shown,))
    with pytest.raises(ValueError, match="show"):
        answered_call_result(
            _call_result(0),
            retained_turns=(_turn(0, answered=False),),
            step_index=StepSeq(1),
            mailbox=(arrival, shown),
        )
    with pytest.raises(ValueError, match="newest retained"):
        answered_call_result(
            _call_result(1),
            retained_turns=(_turn(0, answered=False),),
            step_index=StepSeq(1),
            mailbox=(arrival,),
        )
