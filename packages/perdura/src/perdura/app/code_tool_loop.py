"""The code tool's window: wait for a CodeRun's result inline, or let it run on.

An inference that calls the code tool waits for the CodeRun the way a shell
waits for a command: up to a window, 30 seconds unless the call says
otherwise. A result that arrives inside the window is the tool result, and the
settlement says it was claimed inline, so it never wakes the model again. A
CodeRun still running when the window ends moves to the background and keeps
running; its settlement later reaches the model through the Inbox. New input
that would wake the Agent ends the window early the same way, so the model
can answer it while the code runs.
"""

from __future__ import annotations

import json
import math
from typing import Protocol

import anyio
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderRequestStopped,
    provider_stop_marked,
    wait_for_provider_stop,
)
from perdura.app.code_run_submission import CodeSubmissionReceipt, CodeSubmissionWriter
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.kernel.context.code_run_definitions import (
    RELEASE_CODE_RUN,
    CodeRunReleased,
    ReleaseCodeRun,
)
from perdura.kernel.context.code_run_shown import code_run_shown, shown_delivery
from perdura.kernel.context.code_run_state import (
    CodeRunNameCollision,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunShown,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.waiting_input import inputs_waiting_for_code_window
from perdura.kernel.execution.agent_provider_message import (
    AgentProviderMessage,
    AgentProviderRole,
    required_reasoning,
)
from perdura.kernel.execution.inference_prompt import MEDIA_CHARS
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("code-tool-window"),
)


async def _receive_until_stop(subscription: ContextLogAdvanceSubscription) -> None:
    """Wait for the next commit, or end the inference with its Host."""

    failures: list[Exception] = []

    async def receive(scope: anyio.CancelScope) -> None:
        try:
            await subscription.receive()
        except Exception as error:
            failures.append(error)
        scope.cancel()

    async with anyio.create_task_group() as group:
        group.start_soon(receive, group.cancel_scope)
        await wait_for_provider_stop(math.inf)
        group.cancel_scope.cancel()
    if failures:
        raise failures[0]
    if provider_stop_marked():
        raise ProviderRequestStopped("The Host stopped while the code ran")


class CodeRunStateAccess(Protocol):
    async def current(self, context_id: ContextId) -> ContextState: ...

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...
    def message_definitions(
        self, context_id: ContextId
    ) -> EffectiveMessageDefinitionRegistry: ...


async def await_code_result(
    access: CodeRunStateAccess,
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    receipt: CodeSubmissionReceipt,
    occurred_at: OccurredAt,
    admission_deadline: LocalDeadline,
) -> CodeRunSettlement | None:
    """The settlement this inference claims inline, or None once it runs on.

    The window ends at its wait, or earlier when input that would wake the
    Agent arrives: the code runs on untouched either way.

    Replaying a turn reads the same answer from the log: a settlement claimed
    inline, or a release that already moved the CodeRun to the background.

    Raises:
        ProviderRequestStopped: the Host stops. Its stop interrupts the code,
            and the next start goes on with this inference.
    """

    if not receipt.awaited_inline:
        return None
    code_run_id = receipt.code_run_id
    subscription = access.subscribe(context_id)
    try:
        with anyio.move_on_after(receipt.wait_seconds):
            while True:
                state = await access.current(context_id)
                settled = state.code_runs.settlement(code_run_id)
                if settled is not None:
                    return settled if settled.claimed_inline else None
                submission = state.code_runs.submission(code_run_id)
                if submission is None or not submission.awaited_inline:
                    return None
                waiting = inputs_waiting_for_code_window(
                    state, access.message_definitions(context_id), code_run_id
                )
                if waiting:
                    logger.info(
                        "New input ends a code window; context_id={} "
                        "code_run_id={} inputs={}",
                        context_id,
                        code_run_id,
                        [
                            f"{item}:{state.inbox.frame(item).meta.name}"
                            if state.inbox.has_frame(item)
                            else str(item)
                            for item in waiting
                        ],
                    )
                    break
                await _receive_until_stop(subscription)
    finally:
        with anyio.CancelScope(shield=True):
            await subscription.aclose()
    command_id = derive_downstream_command_id(
        MessageId(str(code_run_id)), RELEASE_CODE_RUN
    )
    try:
        await writer.submit(
            context_id,
            Command(
                command_id=command_id,
                name=RELEASE_CODE_RUN,
                data=ReleaseCodeRun(
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=occurred_at,
                    source=_SOURCE,
                    release=CodeRunReleased(
                        code_run_id=code_run_id, context_id=context_id
                    ),
                ),
            ),
            deadline=admission_deadline,
        )
    except ContextCommandRefused:
        # The CodeRun settled while the release was on its way: the
        # settlement then names this inference as its reader.
        settled = (await access.current(context_id)).code_runs.settlement(code_run_id)
        if settled is None:
            raise
        return settled if settled.claimed_inline else None
    return None


async def settled_code_run_shown(
    access: CodeRunStateAccess, context_id: ContextId, settlement: CodeRunSettlement
) -> tuple[CodeRunShown, ...]:
    """What the code of a CodeRun settled inline showed, for its tool result."""

    return code_run_shown(await access.current(context_id), settlement)


async def inputs_waiting(
    access: CodeRunStateAccess, context_id: ContextId, receipt: CodeSubmissionReceipt
) -> tuple[MessageId, ...]:
    """The inputs that would wake the Agent and wait for its next inference."""

    return inputs_waiting_for_code_window(
        await access.current(context_id),
        access.message_definitions(context_id),
        receipt.code_run_id,
    )


async def code_run_name_collisions(
    access: CodeRunStateAccess, context_id: ContextId, receipt: CodeSubmissionReceipt
) -> tuple[CodeRunNameCollision, ...]:
    """Top-level names this CodeRun shares with one running when it was admitted."""

    state = await access.current(context_id)
    submission = state.code_runs.submission(receipt.code_run_id)
    return () if submission is None else submission.name_collisions


def _collision_notice(
    collisions: tuple[CodeRunNameCollision, ...],
) -> dict[str, object]:
    if not collisions:
        return {}
    return {
        "name_collisions": [
            {"name": item.name, "code_run_id": str(item.code_run_id)}
            for item in collisions
        ],
        "name_collision_note": (
            "A CodeRun that was running when this one started assigns the same "
            "top-level names; both share one namespace, so the last write wins."
        ),
    }


def _waiting_notice(waiting: tuple[MessageId, ...]) -> dict[str, object]:
    if not waiting:
        return {}
    return {
        "inputs_waiting": [str(item) for item in waiting],
        "inputs_waiting_note": (
            "New input arrived while you waited, so the wait ended early. End "
            "this turn to read and answer it; the code keeps running."
        ),
    }


def _unrun_calls_notice(calls_not_run: int) -> dict[str, object]:
    if not calls_not_run:
        return {}
    return {
        "calls_not_run": calls_not_run,
        "calls_not_run_note": (
            "Only the first call of an answer runs. Make the others again, one "
            "per answer."
        ),
    }


def answer_messages(
    completion: ModelCompletion, result: str | tuple[JsonObject, ...]
) -> tuple[AgentProviderMessage, ...]:
    """One answer and what it is told: its call's result, or the next message.

    An answer whose call could not be read has no call to answer, and one that
    also holds no text is not replayed: providers refuse an empty message.
    """

    call = completion.tool_calls[:1]
    told = AgentProviderMessage(
        role=AgentProviderRole.TOOL if call else AgentProviderRole.USER,
        content=result,
        tool_call_id=call[0].call_id if call else None,
    )
    if not call and not completion.content.strip():
        return (told,)
    return (
        AgentProviderMessage(
            role=AgentProviderRole.ASSISTANT,
            content=completion.content,
            reasoning_continuity=required_reasoning(completion, replay_call=bool(call)),
            tool_calls=call,
        ),
        told,
    )


def render_rejected_answer(problem: str, *, closed: bool) -> str:
    """What the model is told about an answer that could not run."""

    body: dict[str, object] = {"outcome": "not run", "error": problem}
    if closed:
        body["note"] = (
            "Several consecutive answers made no progress; the code tool is "
            "unavailable for the rest of this turn."
        )
    return json.dumps(body, ensure_ascii=False)


def render_code_tool_result(
    receipt: CodeSubmissionReceipt,
    settlement: CodeRunSettlement | None,
    collisions: tuple[CodeRunNameCollision, ...] = (),
    calls_not_run: int = 0,
    shown: tuple[CodeRunShown, ...] = (),
    skill_update: str = "",
    waiting: tuple[MessageId, ...] = (),
) -> str | tuple[JsonObject, ...]:
    """The code tool's result: the outcome, or that it runs on.

    The images and PDF pages the code showed follow the outcome's text, so
    the model sees them in the result of the call that showed them.
    """

    if settlement is None:
        return json.dumps(
            {
                "code_run_id": str(receipt.code_run_id),
                "status": "running in the background",
                "note": (
                    "The CodeRun keeps running; its result arrives as a new "
                    "input when it ends. Nothing was interrupted."
                ),
                **_waiting_notice(waiting),
                **_collision_notice(collisions),
                **_unrun_calls_notice(calls_not_run),
            },
            ensure_ascii=False,
        )
    body: dict[str, object] = {
        "code_run_id": str(receipt.code_run_id),
        "outcome": settlement.outcome.value,
        **_collision_notice(collisions),
        **_unrun_calls_notice(calls_not_run),
    }
    if skill_update:
        body["instructions"] = skill_update
    if settlement.value_excerpt is not None:
        body["value"] = settlement.value_excerpt
    if settlement.stdout_tail:
        body["stdout"] = settlement.stdout_tail
    if settlement.stderr_tail:
        body["stderr"] = settlement.stderr_tail
    if settlement.traceback:
        body["traceback"] = settlement.traceback
    elif settlement.detail and settlement.outcome is not CodeRunOutcome.SUCCEEDED:
        body["detail"] = settlement.detail
    if settlement.decision is not None:
        body["needs_decision"] = settlement.decision.reason
    if settlement.context_notes:
        body["context"] = list(settlement.context_notes)
    if settlement.stopped_at is not None:
        body["stopped_at"] = settlement.stopped_at.model_dump(
            mode="json", exclude_none=True
        )
    if settlement.operations:
        body["operations"] = [
            {
                "name": str(item.name),
                "outcome": None if item.outcome is None else item.outcome.value,
                "certainty": item.certainty.value,
                **({"waits_for_approval": True} if item.waits_for_approval else {}),
            }
            for item in settlement.operations
        ]
    # At most a limit of images; the request that carries this result decides
    # whether they fit, and an inference that ran full hands them on.
    delivery = shown_delivery(shown, media_chars=MEDIA_CHARS)
    if shown:
        body["shown"] = delivery.view()
    if settlement.progress_limited:
        body["note"] = (
            "Several consecutive CodeRuns made no progress; the code tool is "
            "unavailable for the rest of this turn."
        )
    text = json.dumps(body, ensure_ascii=False)
    media = delivery.media
    if not media:
        return text
    return (
        {"type": AgentContentBlockKind.TEXT.value, "text": text},
        *(block.model_dump(mode="json") for block in media),
    )


__all__ = [
    "CodeRunStateAccess",
    "answer_messages",
    "await_code_result",
    "code_run_name_collisions",
    "inputs_waiting",
    "render_code_tool_result",
    "render_rejected_answer",
    "settled_code_run_shown",
]
