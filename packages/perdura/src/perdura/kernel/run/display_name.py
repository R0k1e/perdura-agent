"""The one name every surface shows for a Run.

A name is a label for people, never prompt input. A recorded name -- a
person's rename, or the one the Run's naming inference proposed -- comes
first; else the name the Run's caller gave it; else, for a conversation Run
no caller named, an excerpt of the Message it answers.

An Inference the end of a CodeRun opened is shown by that CodeRun's title: one
task's parallel CodeRuns open several, and each answers another result.

Any other Run with no text of its own -- Try again, a resume, a recovery or a wake
without an action text -- is shown by the request it serves: in a workspace,
the workspace instructions; in the Personal Context, whose instructions
direct its Agent rather than state a request, the nearest earlier Run that has its own text.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace

from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import CodeRunId, InferenceAdmission
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.run.models import RunNameRecord, RunRecord
from perdura.primitive.identities import MessageId

# An absolute path of at least two segments; a Message another Context sent
# often cites the file it wrote by its place on the Host.
_ABSOLUTE_PATH = re.compile(r"(?<![\w:/.~-])/(?:[^\s/\"'<>()\[\]`]+/)+")


def _without_host_paths(text: str) -> str:
    """The text with each absolute path reduced to its last segment."""

    return _ABSOLUTE_PATH.sub("", text)


@dataclass(frozen=True, slots=True)
class RunDisplay:
    name: str
    excerpt: str | None
    recorded: RunNameRecord | None


def _own_text(state: ContextState, run: RunRecord) -> str | None:
    """The Message a Run answers, or the action text that woke it."""

    return _input_text(
        state, run.invocation.wake_message_id, run.invocation.communication_origin
    )


def _input_text(
    state: ContextState,
    wake_id: MessageId | None,
    origin: RunCommunicationOrigin | None,
) -> str | None:
    if origin is None:
        if wake_id is None or not state.inbox.has_frame(wake_id):
            return None
        payload = state.inbox.frame(wake_id).payload
        if isinstance(payload, dict):
            action = payload.get("action")
            if isinstance(action, dict) and isinstance(action.get("text"), str):
                return action["text"]
        return None
    trigger = message_by_id(state.communication, origin.message_id)
    return (
        None
        if trigger is None
        else _without_host_paths(
            message_preview_text(trigger, communication=state.communication)
        )
    )


def _answered_code_run_title(
    state: ContextState, wake_id: MessageId | None
) -> str | None:
    """The title of the CodeRun whose end opened this Inference."""

    if wake_id is None or not state.inbox.has_frame(wake_id):
        return None
    payload = state.inbox.frame(wake_id).payload
    claim = payload.get("claim") if isinstance(payload, dict) else None
    code_run_id = claim.get("code_run_id") if isinstance(claim, dict) else None
    if not isinstance(code_run_id, str):
        return None
    record = state.code_runs.record(CodeRunId(code_run_id))
    return None if record is None else record.title


def _named_by_its_code_run(
    state: ContextState, run: RunRecord, display: RunDisplay
) -> RunDisplay:
    if display.recorded is not None:
        return display
    title = _answered_code_run_title(state, run.invocation.wake_message_id)
    return display if title is None else replace(display, name=title)


def _follows_earlier_run(state: ContextState, run: RunRecord, own: str | None) -> bool:
    return (
        own is None
        and run.invocation.communication_origin is None
        and state.record.layer is AgentRole.PERSONAL
    )


def _request(
    state: ContextState, run: RunRecord
) -> tuple[str | None, RunRecord | None]:
    own = _own_text(state, run)
    if own is not None or run.invocation.communication_origin is not None:
        return own, None
    if state.record.layer is not AgentRole.PERSONAL:
        return state.record.instructions or None, None
    run_id = run.invocation.run_id
    position = (
        len(state.runs) - 1
        if state.runs and state.runs[-1].invocation.run_id == run_id
        else state.run_position(run_id)
    )
    if position is None:
        raise ValueError(f"Run is absent: {run_id}")
    for index in range(position - 1, -1, -1):
        candidate = state.runs[index]
        if (text := _own_text(state, candidate)) is not None:
            return text, candidate
    return None, None


def _display(
    instructions: str,
    recorded: RunNameRecord | None,
    excerpt: str | None,
    followed_name: str | None,
) -> RunDisplay:
    name = (
        recorded.name
        if recorded is not None
        else followed_name
        if followed_name is not None
        else excerpt
        if excerpt is not None
        else instructions
    )
    return RunDisplay(name=name, excerpt=excerpt, recorded=recorded)


def _single_display(
    state: ContextState, run: RunRecord, recorded: RunNameRecord | None
) -> RunDisplay:
    """Read a single Run's display facts, visiting earlier Runs only as needed."""

    excerpt, followed = _request(state, run)
    followed_record = (
        None if followed is None else state.recorded_name(followed.invocation.run_id)
    )
    return _named_by_its_code_run(
        state,
        run,
        _display(
            state.record.instructions,
            recorded,
            excerpt,
            None if followed_record is None else followed_record.name,
        ),
    )


def run_display(state: ContextState, run: RunRecord) -> RunDisplay:
    return _single_display(state, run, state.recorded_name(run.invocation.run_id))


def run_displays(state: ContextState) -> Iterator[tuple[RunRecord, RunDisplay]]:
    """Read Run displays in admission order, sharing the preceding request."""

    recorded_names = {entry.run_id: entry.record for entry in state.run_names}
    earlier: RunDisplay | None = None
    for run in state.runs:
        run_id = run.invocation.run_id
        own = _own_text(state, run)
        follows = _follows_earlier_run(state, run, own)
        followed = earlier if follows else None
        excerpt = own
        if followed is not None:
            excerpt = followed.excerpt
        elif (
            own is None and run.invocation.communication_origin is None and not follows
        ):
            excerpt = state.record.instructions or None
        display = _display(
            state.record.instructions,
            recorded_names.get(run_id),
            excerpt,
            None if followed is None else followed.name,
        )
        if own is not None:
            earlier = display
        yield run, _named_by_its_code_run(state, run, display)


def inference_displays(
    state: ContextState,
) -> Iterator[tuple[InferenceAdmission, RunDisplay]]:
    earlier: RunDisplay | None = None
    for admission in state.code_runs.admissions:
        if admission.lifecycle is None:
            continue
        origin = admission.communication_origin
        own = _input_text(
            state, state.inbox_id(admission.origin.input_message_id), origin
        )
        recorded = (
            None
            if admission.origin.run_id is None
            else state.recorded_name(admission.origin.run_id)
        )
        follows = (
            own is None and origin is None and state.record.layer is AgentRole.PERSONAL
        )
        excerpt = earlier.excerpt if follows and earlier is not None else own
        if excerpt is None and not follows and origin is None:
            excerpt = state.record.instructions or None
        display = _display(
            state.record.instructions,
            recorded,
            excerpt,
            earlier.name if follows and earlier is not None else None,
        )
        if own is not None:
            earlier = display
        title = _answered_code_run_title(
            state, state.inbox_id(admission.origin.input_message_id)
        )
        if recorded is None and title is not None:
            display = replace(display, name=title)
        yield admission, display


def run_trigger_excerpt(state: ContextState, run: RunRecord) -> str | None:
    """An excerpt of the request a Run serves, if it has one."""

    excerpt, _ = _request(state, run)
    return excerpt


def run_display_name(state: ContextState, run: RunRecord) -> str:
    recorded = state.recorded_name(run.invocation.run_id)
    if recorded is not None:
        return recorded.name
    return _single_display(state, run, recorded).name


__all__ = [
    "RunDisplay",
    "inference_displays",
    "run_display",
    "run_display_name",
    "run_displays",
    "run_trigger_excerpt",
]
