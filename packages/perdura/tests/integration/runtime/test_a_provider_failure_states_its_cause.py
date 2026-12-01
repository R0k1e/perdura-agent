"""A failed model request states its category and the provider's own words.

The scripted provider refuses a request with a status and a JSON error body,
as a provider's API does. The Step's committed failure states that body to
the Agent as the masked full text; a context overflow says it is one
and the Context continues; the completion report keeps the failure class
sentence while committed provider evidence retains its full stated cause.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRefusal,
    execute_python_turn,
    written_report_return,
)
from helpers.recorded_run import RecordedRun, run_and_record
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.plugin.provider import ProviderErrorCategory, ProviderErrorCode
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepTerminalKind,
)
from perdura.sdk import ContextExecutionStatus

pytestmark = [
    pytest.mark.xdist_group("provider-failure-states-its-cause"),
    pytest.mark.contract_family("runtime.provider"),
]

_REFUSED_MESSAGE = (
    f"Unsupported parameter: 'reasoning' for key {SCRIPTED_PROVIDER_API_KEY}. "
    + "x" * 5_000
)
_REFUSAL = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": _REFUSED_MESSAGE,
            "type": "invalid_request_error",
            "param": "reasoning",
            "code": "unsupported_parameter",
        }
    },
)
_OVERFLOW_MESSAGE = (
    "This model's maximum context length is 200000 tokens. However, your "
    "messages resulted in 231456 tokens."
)
_OVERFLOW = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": _OVERFLOW_MESSAGE,
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
        }
    },
)


def _refused_inference(run: RecordedRun, code: ProviderErrorCode) -> OperationRecord:
    (refused,) = (
        operation
        for operation in run.operations()
        if operation.error is not None and operation.error.code == code.value
    )
    return refused


def _stated_upstream(operation: OperationRecord) -> dict[str, object]:
    assert operation.error is not None
    details = operation.error.details
    assert isinstance(details, dict)
    stated = details["upstream_error"]
    assert isinstance(stated, dict)
    return stated


@pytest.mark.anyio
async def test_a_refused_request_states_the_providers_error_and_keeps_the_run_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_REFUSAL,),
        task="ask a provider that refuses the request",
    )

    assert run.result.execution_status is ContextExecutionStatus.FAILED
    refused = _refused_inference(run, ProviderErrorCode.INVALID_CONFIGURATION)
    stated = _stated_upstream(refused)
    expected_message = _REFUSED_MESSAGE.replace(
        SCRIPTED_PROVIDER_API_KEY, CREDENTIAL_MASK
    )
    assert stated["message"] == expected_message
    assert len(expected_message) > 2_000
    assert stated["status"] == _REFUSAL.status
    assert refused.error is not None
    assert str(stated["message"]) in refused.error.agent_sentence
    assert ProviderErrorCode.INVALID_CONFIGURATION.value in refused.error.agent_sentence

    (step,) = run.steps()
    assert step.terminal is not None
    assert step.terminal.kind is StepTerminalKind.ERROR
    run_error = run.state.run(run.run_id).error
    assert run_error is not None
    assert run_error.agent_sentence == refused.error.agent_sentence
    # The Run's message is the class sentence the Task's summary holds; the
    # provider's words are stated beside it, to the Agent and a parent only.
    assert run.result.execution_error is not None
    assert (
        run.result.execution_error.message
        == run_error.developer.summary
        == refused.error.developer.summary
    )
    assert run_error.agent_sentence != run_error.developer.summary
    assert (
        run.result.execution_error.provider_code
        == ProviderErrorCode.INVALID_CONFIGURATION.value
    )
    assert (
        run.result.execution_error.provider_category
        == ProviderErrorCategory.CONFIGURATION.value
    )


_PRINT = execute_python_turn("Printing one line.", 'print("a line of progress")')

_CONTINUE_AFTER_OVERFLOW = execute_python_turn(
    "Continue after the refused request.",
    'report = {"continued": True}\n' + written_report_return(),
)


@pytest.mark.anyio
async def test_an_overflow_states_its_cause_and_lets_the_context_continue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed provider request is recoverable in the same Context."""

    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_PRINT, _OVERFLOW, _CONTINUE_AFTER_OVERFLOW),
        task="continue after a provider context overflow",
        capture_report=True,
    )

    assert run.result.execution_status is ContextExecutionStatus.IDLE, (
        run.result.execution_error
    )

    assert run.written_report == {"continued": True}

    # A context overflow says it is one and the Task continues.
    overflow = _refused_inference(run, ProviderErrorCode.CONTEXT_OVERFLOW)
    # The client wraps a refusal it classifies in its own exception names.
    assert _OVERFLOW_MESSAGE in str(_stated_upstream(overflow)["message"]), "overflow"
    (overflowed,) = (
        step
        for step in run.steps()
        if step.terminal is not None and step.terminal.error is not None
    )
    assert overflowed.terminal is not None
    assert overflowed.terminal.kind is StepTerminalKind.FAILED, "overflow"
    error = overflowed.terminal.error
    assert error is not None
    assert error.category is ErrorCategory.RESOURCE_EXHAUSTED, "overflow"
    assert error.expected is True, "overflow"
    assert error.model_failure is not None
    assert error.model_failure.code is ProviderErrorCode.CONTEXT_OVERFLOW
    # The refused request made no call, so there is none to replay: the next
    # Step reads the failure as the Step's report in its Mailbox.
    following = await run.step_context(
        run.steps()[run.steps().index(overflowed) + 1].step_id
    )
    assert following.mailbox_items is not None
    reports = [
        item.message.data
        for item in following.mailbox_items
        if str(item.message.meta.name) == "step.report"
    ]
    assert [report.get("error_sentence") for report in reports] == [
        error.agent_sentence
    ], ("overflow", [sorted(report) for report in reports])
