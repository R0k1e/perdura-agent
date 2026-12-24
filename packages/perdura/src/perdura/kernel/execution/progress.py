"""Shared progress rules for Step and CodeRun execution."""

from __future__ import annotations

import json
from collections.abc import Container

from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.tool.effect import ToolEffect
from perdura.kernel.execution.captured_write_messages import captured_file_changes
from perdura.kernel.execution.models import StepProgress, text_sha256
from perdura.kernel.execution.step_observation import code_observation_digest


def execution_progress(
    *,
    new_input: bool,
    state_changed: bool,
    observation_digest: str,
    earlier: tuple[StepProgress | None, ...],
) -> StepProgress:
    """One execution's progress verdict from its facts and earlier verdicts.

    `earlier` is newest first. The window is every earlier execution back to,
    and including, the latest one that brought new input or changed state; an
    execution with no recorded verdict bounds it.
    """

    window: list[str] = []
    for recorded in earlier:
        if recorded is None:
            break
        window.append(recorded.observation_digest)
        if recorded.new_input or recorded.state_changed:
            break
    return classify_progress(
        new_input=new_input,
        state_changed=state_changed,
        observation_digest=observation_digest,
        seen=window,
        previous=earlier[0] if earlier else None,
    )


def classify_progress(
    *,
    new_input: bool,
    state_changed: bool,
    observation_digest: str,
    seen: Container[str],
    previous: StepProgress | None,
) -> StepProgress:
    """Classify an execution with the one shared StepProgress rule."""

    made_progress = new_input or state_changed or observation_digest not in seen
    return StepProgress(
        observation_digest=observation_digest,
        new_input=new_input,
        state_changed=state_changed,
        streak=0 if made_progress else (1 if previous is None else previous.streak + 1),
    )


def code_run_observation_digest(
    *,
    code: str,
    outcome: str,
    failed: bool,
    exception_type: str | None,
    failed_line: int | None,
    printed: str,
    value_excerpt: str | None,
    inputs_digest: str | None,
    operations: tuple[OperationRecord, ...],
) -> str:
    """Digest what one CodeRun observed, judged like a Step's observation.

    `inputs_digest` is None when the inputs are no part of the comparison.
    """

    requests = [
        {"name": str(operation.request.name), "arguments": operation.request.arguments}
        for operation in operations
    ]
    observation: dict[str, object] = {
        "outcome": outcome,
        "code": code_observation_digest(code),
        "inputs": inputs_digest,
        "requests": requests,
    }
    if failed:
        observation["failure"] = [exception_type, failed_line]
    else:
        observation["printed"] = text_sha256(printed)
        observation["value"] = value_excerpt
    return text_sha256(json.dumps(observation, sort_keys=True, default=str))


def code_run_state_changed(
    *, succeeded: bool, namespace_written: bool, operations: tuple[OperationRecord, ...]
) -> bool:
    """A successful write Operation, or names assigned by a completed CodeRun."""

    return (
        (succeeded and namespace_written)
        or captured_file_changes(operations)
        or any(
            operation.outcome is OperationOutcome.SUCCEEDED
            and operation.request.tool_effect is ToolEffect.MUTATE
            for operation in operations
        )
    )


__all__ = [
    "classify_progress",
    "code_run_observation_digest",
    "code_run_state_changed",
    "execution_progress",
]
