"""The code tool's window: wait for a CodeRun's result inline, or let it run on.

An inference that calls the code tool waits for the CodeRun the way a shell
waits for a command: up to a window, 30 seconds unless the call says
otherwise. A result that arrives inside the window is the tool result, and the
settlement says it was claimed inline, so it never wakes the model again. A
CodeRun still running when the window ends moves to the background and keeps
running; its settlement later reaches the model through the Inbox. A message
that would wake the Agent ends the window early the same way, so the model
can answer it while the code runs.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Protocol

import anyio
from loguru import logger
from perdura.abi.json import JsonObject
from perdura.abi.notice.message_transform import AgentContentBlockKind
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderRequestStopped,
    provider_stop_marked,
    wait_for_provider_stop,
)
from perdura.app.code_run_submission import CodeSubmissionReceipt
from perdura.app.code_windows import CodeWindows
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.kernel.context.code_run_shown import (
    ShownPages,
    code_run_shown,
    shown_delivery,
)
from perdura.kernel.context.code_run_state import (
    ENDED_WITH_ITS_CODE,
    CodeRunId,
    CodeRunNameCollision,
    CodeRunOutcome,
    CodeRunSettlement,
)
from perdura.kernel.context.context_tail import settlement_extra_detail, tool_gists
from perdura.kernel.context.open_code import open_code_run
from perdura.kernel.context.reads import ContextReads
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT
from perdura.kernel.execution.agent_provider_message import (
    AgentProviderMessage,
    AgentProviderRole,
    required_reasoning,
)
from perdura.kernel.execution.models import StepProgress
from perdura.kernel.execution.workspace_changes import render_workspace_changes
from perdura.kernel.inbox.waiting_rows import messages_ending_code_window
from perdura.primitive.identities import ContextId, MessageId, OperationId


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


class CodeRunReads(ContextReads, Protocol):
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...


async def await_code_result(
    access: CodeRunReads,
    windows: CodeWindows,
    *,
    context_id: ContextId,
    inference_id: OperationId,
    turn: int,
    receipt: CodeSubmissionReceipt,
) -> CodeRunSettlement | None:
    """The settlement this inference claims inline, or None once it runs on.

    The window ends at its wait, or earlier when input that would wake the
    Agent arrives; closing it waits for a settlement deciding meanwhile, so one
    read afterwards tells whether the result came inside the window. The code
    runs on untouched either way, and nothing is recorded for the window.

    Replaying a turn reads the answer its settlement recorded, that of code the
    Host's stop interrupted included.

    Raises:
        ProviderRequestStopped: the Host stops. The window stays open: the stop
            interrupts the code, and the next start goes on with this inference.
    """

    code_run_id = receipt.code_run_id
    if receipt.wait_seconds > 0:
        await _wait_in_window(access, context_id, code_run_id, receipt.wait_seconds)
    await windows.close(context_id, inference_id, turn)
    settled = await _settlement(access, context_id, code_run_id)
    return settled if settled is not None and settled.claimed_inline else None


async def _settlement(
    access: CodeRunReads, context_id: ContextId, code_run_id: CodeRunId
) -> CodeRunSettlement | None:
    return await access.read(
        context_id, lambda rows: rows.get(CODE_RUN_SETTLEMENT, str(code_run_id))
    )


async def _wait_in_window(
    access: CodeRunReads,
    context_id: ContextId,
    code_run_id: CodeRunId,
    wait_seconds: float,
) -> None:
    subscription = access.subscribe(context_id)
    try:
        with anyio.move_on_after(wait_seconds):
            while True:
                settled, waiting = await access.read(
                    context_id,
                    lambda rows: (
                        rows.get(CODE_RUN_SETTLEMENT, str(code_run_id)) is not None,
                        messages_ending_code_window(rows, code_run_id),
                    ),
                )
                if settled:
                    return
                if waiting:
                    logger.info(
                        "A message ends a code window; context_id={} "
                        "code_run_id={} inputs={}",
                        context_id,
                        code_run_id,
                        [str(item) for item in waiting],
                    )
                    return
                await _receive_until_stop(subscription)
    finally:
        with anyio.CancelScope(shield=True):
            await subscription.aclose()


async def settled_outside_window(
    access: CodeRunReads, context_id: ContextId, receipt: CodeSubmissionReceipt
) -> CodeRunSettlement | None:
    """The settlement of a CodeRun that ended after its window closed.

    A replayed turn finds the code it waited for already settled when the
    Host stopped; the call then reports that end, not code still running.
    """

    settled = await _settlement(access, context_id, receipt.code_run_id)
    return None if settled is None or settled.claimed_inline else settled


@dataclass(frozen=True)
class CodeObservations:
    shown: tuple[ShownPages, ...] = ()
    gists: tuple[JsonObject, ...] = ()


_EMPTY_OBSERVATIONS = CodeObservations()


async def settled_code_observations(
    access: CodeRunReads, context_id: ContextId, settlement: CodeRunSettlement
) -> CodeObservations:
    return await access.read(
        context_id,
        lambda rows: CodeObservations(
            code_run_shown(rows, settlement), tool_gists(rows, settlement)
        ),
    )


async def messages_waiting(
    access: CodeRunReads, context_id: ContextId, receipt: CodeSubmissionReceipt
) -> tuple[MessageId, ...]:
    """Messages from someone else that wait for the Agent's next inference."""

    return await access.read(
        context_id, lambda rows: messages_ending_code_window(rows, receipt.code_run_id)
    )


async def code_run_name_collisions(
    access: CodeRunReads, context_id: ContextId, receipt: CodeSubmissionReceipt
) -> tuple[CodeRunNameCollision, ...]:
    """Top-level names this CodeRun shares with one running when it was admitted.

    None are told once it has ended.
    """

    submission = await access.read(
        context_id, lambda rows: open_code_run(rows, receipt.code_run_id)
    )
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
        "messages_waiting": [str(item) for item in waiting],
        "messages_waiting_note": (
            "A message arrived while you waited, so the wait ended early; the "
            "code keeps running. Answer without a code call to end this "
            "inference, and the next one reads the message."
        ),
    }


def _not_cancelled_notice(receipt: CodeSubmissionReceipt) -> dict[str, object]:
    if not receipt.not_cancelled:
        return {}
    return {
        "not_cancelled": [str(item) for item in receipt.not_cancelled],
        "not_cancelled_note": "These were not running CodeRuns of yours.",
    }


def _unrun_calls_notice(calls_not_run: int) -> dict[str, object]:
    if not calls_not_run:
        return {}
    return {
        "calls_not_run": calls_not_run,
        "calls_not_run_note": (
            "Only the first call of an answer ran; the others did not."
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


_LAST_ONE_NOTE = (
    "Several consecutive answers made no progress. One more like them switches "
    "code off until your next inference: change what you do, wait for an "
    "event, or end this one."
)


def one_before_the_limit(progress: StepProgress | None, limit: int) -> bool:
    """Whether one more answer without progress switches code off."""

    return progress is not None and 0 < progress.streak == limit - 1


def render_rejected_answer(
    problem: str, *, closed: bool, last_one: bool = False
) -> str:
    """What the model is told about an answer that could not run."""

    body: dict[str, object] = {"outcome": "not run", "error": problem}
    if closed:
        body["note"] = (
            "Several consecutive answers made no progress, so code is off "
            "until your next inference. End this one with a note of where you "
            "stopped."
        )
    elif last_one:
        body["note"] = _LAST_ONE_NOTE
    return json.dumps(body, ensure_ascii=False)


def render_code_tool_result(
    receipt: CodeSubmissionReceipt,
    settlement: CodeRunSettlement | None,
    collisions: tuple[CodeRunNameCollision, ...] = (),
    calls_not_run: int = 0,
    observations: CodeObservations = _EMPTY_OBSERVATIONS,
    skill_update: str = "",
    waiting: tuple[MessageId, ...] = (),
    ended: CodeRunSettlement | None = None,
    last_one: bool = False,
) -> str | tuple[JsonObject, ...]:
    """The code tool's result: the outcome, or that it runs on.

    The images and PDF pages the code showed follow the outcome's text, so
    the model sees them in the result of the call that showed them. Code
    that already ended outside the window is reported as ended: its
    settlement is a new input that carries the rest.
    """

    if settlement is None and ended is not None:
        body_ended: dict[str, object] = {
            "code_run_id": str(receipt.code_run_id),
            "status": f"ended: {ended.outcome.value}",
            "note": (
                "The CodeRun ended outside this wait; its settlement is a new "
                "input that tells its full result."
            ),
            **_collision_notice(collisions),
            **_unrun_calls_notice(calls_not_run),
            **_not_cancelled_notice(receipt),
        }
        if ended.detail and ended.outcome is not CodeRunOutcome.SUCCEEDED:
            body_ended["detail"] = ended.detail
        return json.dumps(body_ended, ensure_ascii=False)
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
                **_not_cancelled_notice(receipt),
            },
            ensure_ascii=False,
        )
    body: dict[str, object] = {
        "code_run_id": str(receipt.code_run_id),
        "outcome": settlement.outcome.value,
        **_collision_notice(collisions),
        **_unrun_calls_notice(calls_not_run),
        **_not_cancelled_notice(receipt),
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
    if (extra := settlement_extra_detail(settlement)) is not None:
        body["detail"] = extra
    if settlement.decision is not None:
        body["needs_decision"] = settlement.decision.reason
    if settlement.workspace_changes is not None:
        body["changed_while_this_code_ran"] = render_workspace_changes(
            settlement.workspace_changes
        )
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
                **({"reason": ENDED_WITH_ITS_CODE} if item.ended_with_its_code else {}),
            }
            for item in settlement.operations
        ]
    # At most a limit of images; the request that carries this result decides
    # whether they fit, and an inference that ran full hands them on.
    if observations.gists:
        body["gists"] = observations.gists
    delivery = shown_delivery(observations.shown)
    if observations.shown:
        body["shown"] = delivery.view()
    if settlement.progress_limited:
        body["note"] = (
            "Several consecutive CodeRuns made no progress, so code is off "
            "until your next inference. End this one with a note of where you "
            "stopped."
        )
    elif last_one:
        body["note"] = _LAST_ONE_NOTE
    text = json.dumps(body, ensure_ascii=False)
    media = delivery.media
    if not media:
        return text
    return (
        {"type": AgentContentBlockKind.TEXT.value, "text": text},
        *(block.model_dump(mode="json") for block in media),
    )


__all__ = [
    "CodeRunReads",
    "answer_messages",
    "await_code_result",
    "code_run_name_collisions",
    "messages_waiting",
    "render_code_tool_result",
    "render_rejected_answer",
    "settled_code_observations",
    "settled_outside_window",
]
