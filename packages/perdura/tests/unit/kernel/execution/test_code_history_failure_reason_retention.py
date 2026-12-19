"""A failed Run Step's reason survives eviction from the retained window."""

from __future__ import annotations

from helpers.long_context_history import long_context
from helpers.runtime_context import runtime_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.kernel.execution.agent_prompt import render_agent_prompt
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_state import (
    advance_code_history_window,
    render_code_history,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepFailureOrigin,
    StepTerminal,
    StepTerminalKind,
)
from perdura.primitive.identities import OccurredAt, StepSeq

_FAILED_STEP_SUMMARY = "ValueError: tag must not be blank"
_FAILED_STEP_LOCATION = "line 7"
_FAILED_STEP_CODE = (
    "rows = _pending_rows\n"
    'tagged = [r for r in rows if r["tags"]]\n'
    'await ops_channel.send(text="writing")\n'
    "seen = set()\n"
    "for row in tagged:\n"
    '    seen.add(row["path"])\n'
    '    await wiki.write(path=row["path"], tags=row["tags"], title=row["t"])\n'
    'await ops_channel.send(text="done")'
)


def _run_fixture():
    fixture = long_context(
        runs=1,
        steps_per_run=3,
        messages_per_run=0,
    )
    run = fixture.state.runs[0]
    steps = fixture.state.steps
    failed = steps[1]
    assert failed.execution is not None
    failed_execution = failed.execution.model_copy(
        update={
            "runtime_context": runtime_context(
                context_id=failed.context_id,
                run_id=failed.run_id,
                step_id=failed.step_id,
                step_index=int(failed.seq),
            ),
            "canonical_code": _FAILED_STEP_CODE,
            "execution_result": None,
        }
    )
    steps = (
        steps[0],
        failed.model_copy(
            update={
                "execution": failed_execution,
                "terminal": StepTerminal(
                    kind=StepTerminalKind.FAILED,
                    output=None,
                    error=StepError(
                        category=ErrorCategory.EXECUTION_FAILED,
                        developer=DeveloperDiagnostic(summary=_FAILED_STEP_SUMMARY),
                        agent_sentence=_FAILED_STEP_SUMMARY,
                        location=_FAILED_STEP_LOCATION,
                    ),
                    failure_origin=StepFailureOrigin.LIVE,
                ),
            }
        ),
        steps[2],
    )
    return fixture.state.record, run, steps


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def test_a_failed_steps_reason_survives_eviction_from_the_retained_window() -> None:
    record, run, steps = _run_fixture()
    history = advance_code_history_window(
        CodeHistoryState(),
        current_step_index=StepSeq(3),
        retained_turn_window=RetainedTurnWindow.bounded(1),
        steps=steps,
    )
    rendered = render_code_history(history)
    assert rendered is not None
    snapshot = render_agent_prompt(
        run_started_at=run.started_at or OccurredAt(100.0),
        context=AgentContext(
            definition=AgentDefinition(
                base_instructions=("Follow the committed context.",),
            ),
            data_plane=AgentDataPlane(
                context=AgentDataPlaneContext(
                    context_id=record.context_id,
                    instructions=record.instructions,
                ),
                skills=(),
                code_history=rendered,
                timezone_policy=TimezonePolicy(),
            ),
            visible_messages=(),
        ),
        run=run,
        step_index=StepSeq(3),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=1,
            code_context_keep_steps=1,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )
    text_contents: list[str] = []
    for message in snapshot.provider_messages:
        assert isinstance(message.content, str), (
            "test_code_history_failure_reason_retention: expected plain-text "
            f"provider message content; role={message.role!r} "
            f"content_type={type(message.content).__name__!r}"
        )
        text_contents.append(message.content)
    assembled_prompt = "\n".join(text_contents)

    assert _FAILED_STEP_SUMMARY in assembled_prompt, (
        "Code History dropped the failed Step's reason once it left the "
        f"retained window; assembled_prompt={assembled_prompt!r}"
    )
