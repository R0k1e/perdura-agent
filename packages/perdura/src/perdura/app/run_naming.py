"""Name a conversation Run, and the Context its first Run starts, once.

After a conversation Run's admission commits, the Context observer asks this
use case to name it. Only these Runs are named: a Run the person's own message
triggered, a Run a workspace's message triggered, and the Context's first Run,
which also proposes a title for a
Context that has none. A Run a timer, an event, a wake, a suspend deadline or
an Agent's own message started gets no naming inference: a wake-heavy task would
otherwise pay one model call per wake for a label, and every surface shows
such a Run by its trigger excerpt (`run_display_name`). One tool-less
inference with the Run's own driver and configuration proposes the labels. It
runs beside the Run, never inside a Step, so no Step waits for it. A failed,
refused, empty or over-long answer records nothing and is not retried; each
Run is attempted at most once per process, and a Run admitted before this
process started is not attempted. Names are display metadata: nothing the
Agent reads changes when one lands.

Labels are written in the language of the person's request. A Run the
person's message triggered uses that message. A first Run the person did not
trigger uses the request that opened its workspace: for a Context
another Run opened, the person's last messages that Run had received when it
opened it; otherwise the person's last messages in the Context, else its
instructions.
The person's words only show the language; what is labeled is the Run's own
request and the workspace instructions.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

import anyio
from anyio.abc import TaskGroup
from loguru import logger
from perdura.abi.context import ContextTitleSource
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.run_name import RUN_NAME_MAX_CHARS, RunNameSource
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider import LLMMessage, ModelCompletion, ProviderError
from perdura.abi.plugin.provider_stream_liveness import ProviderRequestStopped
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_command_admission import (
    ContextCommandActorPort,
    ContextCommandAdmission,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    PostedCommunicationMessage,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.reducer import CommunicationTransitionError
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.display_title import CONTEXT_TITLE_MAX_CHARS
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.run.display_name import run_trigger_excerpt
from perdura.kernel.run.models import RunNameRecord, RunRecord
from perdura.kernel.run.naming_commands import RECORD_RUN_NAME, RecordRunName
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
)
from perdura.primitive.text import clip_cell
from returns.result import Failure, Result

# The naming prompt states the trigger and the instructions, each bounded, so a long
# message costs no more than a short one beyond this.
_PROMPT_INPUT_CHARS = 2_000

_INSTRUCTIONS = (
    "You name a conversation so a person can find it in a list. Answer with "
    'one JSON object and nothing else. Its "name" is a short label of at most '
    "six words for the request below."
)
_TITLE_INSTRUCTION = (
    'Also give "title": a short label of at most six words for the Context '
    "whose instructions are stated below."
)
_REQUEST_LANGUAGE = "Write each label in the language of the request."
_SAMPLE_LANGUAGE = (
    'Write each label in the language of the message under "Language sample" '
    "that this request serves; those messages only show the language and are "
    "not labeled."
)
# One Run may serve several of the person's requests and open a workspace for
# each, and nothing records which message an opening was for, so the naming
# inference is shown the person's last few messages and matches the one the
# request serves. Each only shows its language, so a sentence of it is enough.
_LANGUAGE_SAMPLE_MESSAGES = 3
_LANGUAGE_SAMPLE_CHARS = 200
# A Context opened by a Run of a Context that another Run opened is followed
# back this many openers at most; the lineage is finite, this bounds the reads.
_OPENER_DEPTH = 8

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-run-naming"),
)


class RunNamingInferencePort(Protocol):
    async def complete(
        self,
        run: RunRecord,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, ProviderError]: ...


class RunNaming:
    def __init__(
        self,
        *,
        contexts: ContextCommandActorPort,
        directory: Callable[[], ContextDirectory],
        commands: ContextCommandAdmission,
        coordinator: ContextAdmissionCoordinator,
        inference: RunNamingInferencePort,
        clock: Callable[[], OccurredAt],
        deadline: Callable[[], LocalDeadline],
        started_at: OccurredAt,
        read_run: Callable[[ContextId, RunId], Awaitable[RunRecord]] | None = None,
    ) -> None:
        self._contexts = contexts
        self._read_run = read_run
        self._directory = directory
        self._commands = commands
        self._coordinator = coordinator
        self._inference = inference
        self._clock = clock
        self._deadline = deadline
        self._started_at = started_at
        self._attempted: set[tuple[ContextId, RunId]] = set()
        self._in_flight: dict[ContextId, int] = {}

    def in_flight(self, context_id: ContextId) -> bool:
        """Whether a naming of one of this Context's Runs is still under way."""

        return self._in_flight.get(context_id, 0) > 0

    async def name_new_runs(self, context_id: ContextId, task_group: TaskGroup) -> None:
        """Start naming every conversation Run this process has not attempted."""

        state = await self._contexts.current(context_id)
        for run in state.runs:
            key = (context_id, run.invocation.run_id)
            if (
                key in self._attempted
                or state.recorded_name(run.invocation.run_id) is not None
                or run.admitted_at is None
                or float(run.admitted_at) < float(self._started_at)
                or not _is_named(state, run)
            ):
                continue
            self._attempted.add(key)
            task_group.start_soon(self._name, context_id, run.invocation.run_id)

    async def _name(self, context_id: ContextId, run_id: RunId) -> None:
        self._in_flight[context_id] = self._in_flight.get(context_id, 0) + 1
        try:
            await self._name_once(context_id, run_id)
        except anyio.get_cancelled_exc_class():
            raise
        except ProviderRequestStopped:
            # The Host is stopping: nothing is recorded, and nothing failed.
            logger.info(
                "[run-naming] host stop ended the naming request; "
                "context_id={} run_id={}",
                context_id,
                run_id,
            )
        except Exception as error:
            logger.opt(exception=error).warning(
                "[run-naming] nothing recorded; context_id={} run_id={}",
                context_id,
                run_id,
            )
        finally:
            remaining = self._in_flight.get(context_id, 1) - 1
            if remaining:
                self._in_flight[context_id] = remaining
            else:
                self._in_flight.pop(context_id, None)

    async def _name_once(self, context_id: ContextId, run_id: RunId) -> None:
        state = await self._contexts.snapshot(context_id)
        run = state.run(run_id)
        wants_title = state.record.title is None and state.runs[0] is run
        if self._read_run is not None:
            # It may have ended and left its configuration stored meanwhile.
            run = await self._read_run(context_id, run_id)
        completion = await self._inference.complete(
            run,
            _naming_messages(
                trigger_text=run_trigger_excerpt(state, run) or "Resume pending work",
                context_instructions=state.record.instructions if wants_title else None,
                language_sample=await self._language_sample(state, run),
            ),
            deadline=self._deadline(),
        )
        if isinstance(completion, Failure):
            logger.info(
                "[run-naming] inference failed; context_id={} run_id={} error={}",
                context_id,
                run_id,
                completion.failure(),
            )
            return
        answer = completion.unwrap()
        name, title = _parse_answer(answer.content, wants_title=wants_title)
        model_id = run.effective_model_id
        if name is None or model_id is None:
            return
        # The title lands before the Run name, so whoever sees the Run named
        # also sees the Context titled the same inference proposed.
        if title is not None:
            await self._record_title(context_id, run_id, title)
        await self._submit(
            context_id,
            _run_name_command(
                context_id,
                run_id,
                RunNameRecord(
                    name=name,
                    source=RunNameSource.AUTO,
                    model_id=model_id,
                    usage=answer.usage,
                ),
                occurred_at=self._clock(),
            ),
        )

    async def _persons_words(
        self,
        state: ContextState,
        *,
        before: OccurredAt | None = None,
        depth: int = 0,
    ) -> tuple[PostedCommunicationMessage, ...]:
        """The person's messages behind work they did not trigger directly.

        For a Context another Run opened, the person's last messages that Run
        had received when it opened this one; else the person's last messages
        here (up to `before`, when this Context is the opener being followed).
        """

        if before is not None:
            received = _last_from_the_person(state, before=before)
            if received:
                return received
        entry = self._directory().entry(state.record.context_id)
        opener_id, _, operation_id = (
            (None, None, None)
            if entry is None
            else entry.intent.source_operation_identity
        )
        if opener_id is not None and operation_id is not None and depth < _OPENER_DEPTH:
            opener = await self._contexts.snapshot(opener_id)
            operation = opener.operations.get(operation_id)
            if operation is not None:
                return await self._persons_words(
                    opener, before=operation.requested_at, depth=depth + 1
                )
        return _last_from_the_person(state, before=before)

    async def _language_sample(self, state: ContextState, run: RunRecord) -> str | None:
        """What shows the language of the labels, when the request does not.

        None when the person's own message triggered the Run: its request is
        in their words. Otherwise the person's messages behind the work, or,
        when the person wrote nothing, the instructions: a workspace a person
        opened states its instructions in their words.
        """

        trigger = _trigger_message(state, run)
        if trigger is not None and _from_the_person(state, trigger):
            return None
        words = await self._persons_words(state)
        if not words:
            return None
        return "\n".join(
            "- "
            + clip_cell(
                " ".join(
                    message_preview_text(
                        message, communication=state.communication
                    ).split()
                ),
                _LANGUAGE_SAMPLE_CHARS,
            )
            for message in words
        )

    async def _record_title(
        self, context_id: ContextId, run_id: RunId, title: str
    ) -> None:
        current = await self._contexts.snapshot(context_id)
        if current.record.title is not None:
            return
        command_id = CommandId(
            derive_intent_digest("context-auto-title", str(context_id), str(run_id))
        )
        await self._submit(
            context_id,
            Command(
                command_id=command_id,
                name=CHANGE_CONTEXT_METADATA,
                data=ChangeContextMetadata(
                    context_id=context_id,
                    expected_revision=current.record.revision,
                    title=title,
                    title_source=ContextTitleSource.AUTO,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self._clock(),
                    source=_SOURCE,
                ),
            ),
        )

    async def _submit(self, context_id: ContextId, command: Command) -> None:
        try:
            await self._commands.submit(context_id, command, deadline=self._deadline())
        except ContextCommandRefused as refused:
            # A name of any source already landed: the automatic one is moot.
            logger.info(
                "[run-naming] {} refused; context_id={} reason={}",
                command.name,
                context_id,
                refused,
            )


def _run_name_command(
    context_id: ContextId,
    run_id: RunId,
    record: RunNameRecord,
    *,
    occurred_at: OccurredAt,
) -> Command:
    command_id = CommandId(
        derive_intent_digest("run-auto-name", str(context_id), str(run_id))
    )
    return Command(
        command_id=command_id,
        name=RECORD_RUN_NAME,
        data=RecordRunName(
            context_id=context_id,
            run_id=run_id,
            record=record,
            message_id=derive_message_id(command_id, 0),
            occurred_at=occurred_at,
            source=_SOURCE,
        ),
    )


def _is_named(state: ContextState, run: RunRecord) -> bool:
    """Whether this Run gets a naming inference: the person's own request,
    or the Context's first Run."""

    if state.runs[0] is run:
        return True
    trigger = _trigger_message(state, run)
    return trigger is not None and (
        _from_the_person(state, trigger) or _from_a_workspace(state, trigger)
    )


def _from_a_workspace(state: ContextState, message: PostedCommunicationMessage) -> bool:
    """Whether another Context of this Host sent the Message, as a delivered job does."""

    try:
        endpoint = state.communication.endpoint(message.sender_endpoint_id)
    except CommunicationTransitionError:
        return False
    descriptor = endpoint.endpoint.descriptor
    return (
        isinstance(descriptor, ContextEndpointDescriptor)
        and descriptor.context_id != state.record.context_id
    )


def _trigger_message(
    state: ContextState, run: RunRecord
) -> PostedCommunicationMessage | None:
    origin = run.invocation.communication_origin
    if origin is None:
        return None
    return next(
        (
            message
            for message in state.communication.messages
            if message.message_id == origin.message_id
        ),
        None,
    )


def _from_the_person(state: ContextState, message: PostedCommunicationMessage) -> bool:
    try:
        endpoint = state.communication.endpoint(message.sender_endpoint_id)
    except CommunicationTransitionError:
        return False
    return (
        resolve_endpoint_authority(endpoint.endpoint.descriptor)
        is MessageAuthority.USER
    )


def _last_from_the_person(
    state: ContextState, *, before: OccurredAt | None
) -> tuple[PostedCommunicationMessage, ...]:
    written = [
        message
        for message in state.communication.messages
        if (before is None or float(message.occurred_at) <= float(before))
        and _from_the_person(state, message)
    ]
    return tuple(written[-_LANGUAGE_SAMPLE_MESSAGES:])


def _naming_messages(
    *,
    trigger_text: str,
    context_instructions: str | None,
    language_sample: str | None,
) -> list[LLMMessage]:
    labels = (
        _INSTRUCTIONS
        if context_instructions is None
        else f"{_INSTRUCTIONS} {_TITLE_INSTRUCTION}"
    )
    language = _REQUEST_LANGUAGE if language_sample is None else _SAMPLE_LANGUAGE
    instructions = f"{labels} {language}"
    request = f"Request:\n{clip_cell(trigger_text, _PROMPT_INPUT_CHARS)}"
    if context_instructions is not None and context_instructions != trigger_text:
        request += (
            "\n\nContext instructions:\n"
            f"{clip_cell(context_instructions, _PROMPT_INPUT_CHARS)}"
        )
    if language_sample is not None and language_sample not in {
        trigger_text,
        context_instructions,
    }:
        request += f"\n\nLanguage sample:\n{language_sample}"
    return [
        LLMMessage(role="system", content=instructions),
        LLMMessage(role="user", content=request),
    ]


def _parse_answer(content: str, *, wants_title: bool) -> tuple[str | None, str | None]:
    """The proposed name and title, each None unless present and in bounds."""

    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        answer = json.loads(text)
    except ValueError:
        return None, None
    if not isinstance(answer, dict):
        return None, None
    name = _bounded(answer.get("name"), RUN_NAME_MAX_CHARS)
    title = (
        _bounded(answer.get("title"), CONTEXT_TITLE_MAX_CHARS) if wants_title else None
    )
    return name, title


def _bounded(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    if not normalized or len(normalized) > limit:
        return None
    return normalized


__all__ = ["RunNaming", "RunNamingInferencePort"]
