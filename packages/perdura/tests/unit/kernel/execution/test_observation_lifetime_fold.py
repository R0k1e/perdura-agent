"""An observation body is rendered once and never changed while its turn is retained.

Stdout/`show` produced in Step N cannot appear on Step N (the code has not
run yet). They are rendered in full on the first Step that can see them and
every later request that retains that turn carries the same bytes, whatever
the body's size (OBS-001, an-observation-is-never-rewritten). A snapshot
recorded at contract version 16 or earlier still folds to a ledger pointer from
Step N+2, so its Full Context is what the Provider received (OBS-003).
"""

from __future__ import annotations

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.recorded_prompt_histories import capture_definition
from perdura.abi.notice.agent_context import (
    AgentCapability,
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
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.transform import DurableCommunicationMessageProjection
from perdura.kernel.execution.agent_observation_rendering import render_observations
from perdura.kernel.execution.agent_prompt import (
    AgentGenerationTurn,
    AgentPromptSnapshot,
    AgentProviderRole,
    render_agent_prompt,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    MessageId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

_STDOUT_FROM_STEP_N = "printed-stdout-from-step-0"
_SHOW_FROM_STEP_N = "shown-article-from-step-0"
_MAILBOX_FROM_STEP_N = "mailbox-from-step-0"
_COMPLETION_FROM_STEP_N = "assistant-from-step-0"
_OBSERVATIONS_FROM_STEP_N = (
    "[Observations] Step=0\n"
    "\n"
    "[stdout]\n"
    f"{_STDOUT_FROM_STEP_N}\n"
    "\n"
    "[show]\n"
    f"{_SHOW_FROM_STEP_N}"
)
_FOLD_POINTER_FOR_STEP_N = (
    "# [Observations @ Step 0] folded\n"
    "# read: me.mailbox[0][i]  or  await me.context.search(...)"
)
_FOLD_GUIDE_FOR_STEP_N = (
    "# guide\n"
    "This observation body is shown in full on this Step only; "
    "the next Step replaces it with a pointer. "
    "Read it later with me.mailbox[0][i] or await me.context.search(...)."
)


def _run() -> RunRecord:
    return long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]


def _context(message_id: str) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Do the work.",),
            capabilities=(
                AgentCapability(kind="module", name="context", description="Context."),
            ),
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=LONG_CONTEXT_ID,
                instructions="Preserve the recorded observations",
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
                        component_id=RuntimeComponentId("test:observation-lifetime"),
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


def _policy() -> AgentPromptWindowPolicy:
    return AgentPromptWindowPolicy(
        observation_window=8,
        code_context_keep_steps=0,
        retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
        replay_retained_calls=False,
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def _completion(content: str) -> ModelCompletion:
    return ModelCompletion(
        content=content,
        usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
        finish_reason="stop",
    )


def _step_n_turn(
    observations_content: str = _OBSERVATIONS_FROM_STEP_N,
) -> AgentGenerationTurn:
    run = _run()
    assert run.started_at is not None
    return AgentGenerationTurn(
        step_id=StepId("step-0"),
        step_index=StepSeq(0),
        mailbox_content=_MAILBOX_FROM_STEP_N,
        observations_content=observations_content,
        completion=_completion(_COMPLETION_FROM_STEP_N),
        definition=capture_definition(
            context=_context("recorded"),
            run=run,
            namespace=_namespace(),
            run_started_at=run.started_at,
        ),
    )


def _render(
    step_index: int, prior_turns: tuple[AgentGenerationTurn, ...]
) -> AgentPromptSnapshot:
    run = _run()
    assert run.started_at is not None
    return render_agent_prompt(
        context=_context(f"message-{step_index}"),
        run=run,
        run_started_at=run.started_at,
        step_index=StepSeq(step_index),
        prior_turns=prior_turns,
        window_policy=_policy(),
        namespace=_namespace(),
    )


def _user_text(snapshot: AgentPromptSnapshot, *, turn_offset: int) -> str:
    users = tuple(
        message.content
        for message in snapshot.provider_messages
        if message.role is AgentProviderRole.USER
    )
    content = users[turn_offset]
    if not isinstance(content, str):
        raise AssertionError(f"expected plain text user content; got {content!r}")
    return content


def _reports(*messages: AgentVisibleMessage) -> AgentContext:
    return _context("observation-render").model_copy(
        update={"visible_messages": messages}
    )


def _observation_message(name: str, data: dict[str, object]) -> AgentVisibleMessage:
    base = _context("observation-render").visible_messages[0]
    return base.model_copy(
        update={
            "meta": base.meta.model_copy(update={"name": parse_message_name(name)}),
            "data": data,
        }
    )


def test_a_first_showing_preserves_its_body_and_supplied_guide() -> None:
    """OBS-002: preserve the body and the message's supplied guide."""

    rendered = render_observations(
        _reports(
            _observation_message("step.report", {"text": "printed-now"}),
            _observation_message(
                "observation.show",
                {
                    "text": "shown-now",
                    "offset": 0,
                    "limit": 9,
                    "total": 9,
                    "truncated": False,
                    "next_offset": None,
                },
            ),
        ),
        step_index=StepSeq(4),
    )

    assert rendered.text == (
        "[Observations] Step=4\n\n[stdout]\nprinted-now\n\n"
        "[show] offset 0-9 of 9\nshown-now\n# guide\nread"
    )
    assert tuple(item.text for item in rendered.items) == (
        "[Observations] Step=4\n\n[stdout]\nprinted-now",
        "[show] offset 0-9 of 9\nshown-now\n# guide\nread",
    )


@pytest.mark.parametrize("body_chars", [30, 3_000])
def test_a_retained_body_is_byte_identical_on_every_retained_step(
    body_chars: int,
) -> None:
    """OBS-001: Steps 1 through 6 all retain Step 0's turn, and its message is
    the same bytes on each of them -- a short body no differently from a long
    one, because no size condition selects what is rewritten."""

    body = f"printed-{body_chars}".ljust(body_chars, "x")
    prior = _step_n_turn(f"[Observations] Step=0\n\n[stdout]\n{body}")

    rendered = tuple(
        _user_text(_render(step, (prior,)), turn_offset=0) for step in range(1, 7)
    )

    assert set(rendered) == {rendered[0]}
    assert body in rendered[0]
    assert _MAILBOX_FROM_STEP_N in rendered[0]
