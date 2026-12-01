"""When a Step's observation is its predecessor's call result, and what that
result holds.

The directive builder decides the form for one Step (`call_result_step`) and
separates the call's own outputs from the Mailbox (`separate_call_outputs`);
`render_agent_prompt` checks the result it is handed against the same rule
(`answered_call_result`) before rendering it. The rule is stated once here.
"""

from __future__ import annotations

from perdura.abi.notice.agent_context import AgentPromptWindowPolicy
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.kernel.execution.agent_observation_rendering import (
    CallResult,
    is_call_output_show,
)
from perdura.kernel.execution.agent_prompt_segments import AgentGenerationTurn
from perdura.kernel.execution.agent_provider_message import call_precedes
from perdura.primitive.identities import MessageId, StepSeq


def call_result_step(
    window_policy: AgentPromptWindowPolicy,
    *,
    prior_turns: tuple[AgentGenerationTurn, ...],
    step_index: StepSeq,
) -> StepSeq | None:
    """The Step whose call this Step's observation answers, or None.

    Only with retained calls replayed, and only when the newest retained turn
    made a call and is the Step right before this one: that call's result is
    then what this Step observes.
    """

    if not window_policy.replay_retained_calls:
        return None
    retained = window_policy.retained_turn_window().retain(prior_turns)
    if not retained:
        return None
    newest = retained[-1]
    if not call_precedes(
        newest.completion,
        step_index=newest.step_index,
        next_step_index=step_index,
    ):
        return None
    return newest.step_index


def separate_call_outputs(
    messages: tuple[AgentVisibleMessage, ...],
    *,
    report_message_id: MessageId,
) -> tuple[
    tuple[AgentVisibleMessage, ...],
    AgentVisibleMessage | None,
    tuple[AgentVisibleMessage, ...],
]:
    """Split one Step's visible messages into its Mailbox, the answered call's
    report item, and that call's show() outputs, each in inbox order."""

    report = next(
        (
            message
            for message in messages
            if message.meta.message_id == report_message_id
        ),
        None,
    )
    shows = tuple(message for message in messages if is_call_output_show(message))
    mailbox = tuple(
        message
        for message in messages
        if message.meta.message_id != report_message_id
        and not is_call_output_show(message)
    )
    return mailbox, report, shows


def answered_call_result(
    call_result: CallResult,
    *,
    retained_turns: tuple[AgentGenerationTurn, ...],
    step_index: StepSeq,
    mailbox: tuple[AgentVisibleMessage, ...],
) -> CallResult:
    """The call result, once it is known to answer the newest retained call.

    Refuses a result for any other Step, and a Mailbox still holding a show()
    output, which would state the call's output twice.
    """

    newest = retained_turns[-1] if retained_turns else None
    if newest is None or newest.step_index != call_result.step_index:
        raise ValueError(
            "render_agent_prompt: a call result answers the newest retained "
            f"turn; call_result_step={int(call_result.step_index)} "
            f"newest={None if newest is None else int(newest.step_index)}"
        )
    if not call_precedes(
        newest.completion,
        step_index=newest.step_index,
        next_step_index=step_index,
    ):
        raise ValueError(
            "render_agent_prompt: a call result needs the newest retained turn "
            "to have made a call right before this Step; "
            f"step_index={int(step_index)}"
        )
    if any(is_call_output_show(message) for message in mailbox):
        raise ValueError(
            "render_agent_prompt: a call's show() outputs belong to its result, "
            "not to the Mailbox"
        )
    return call_result


__all__ = [
    "answered_call_result",
    "call_result_step",
    "separate_call_outputs",
]
