"""The one name every surface shows for a Run.

A name is a label for people, never prompt input. A recorded name -- a
person's rename, or the one the Run's naming inference proposed -- comes
first; else the name the Run's caller gave it; else, for a conversation Run
no caller named, an excerpt of the Message it answers.

An Inference that goes on for one that ran full is shown as that one: a
person asked for one thing, whatever number of Inferences it took.

An Inference the end of a CodeRun opened is shown by that CodeRun's title: one
task's parallel CodeRuns open several, and each answers another result.

Any other Run with no text of its own -- Try again, a resume, a recovery or a wake
without an action text -- is shown by the request it serves: in a workspace,
the workspace instructions; in the Personal Context, whose instructions
direct its Agent rather than state a request, the nearest earlier Run that has its own text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
)
from perdura.kernel.context.inference_parts import inference_parts
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    INFERENCE,
    MESSAGE,
    context_of,
)
from perdura.kernel.execution.agent_projection import message_preview
from perdura.kernel.inbox.claims import sound_input
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.run.name_record import RunNameRecord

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
    first_part: ContextInferenceOrigin | None = None


def _own_text(rows: RowReader, admission: InferenceAdmission) -> str | None:
    """What this Inference itself was asked, or None when nothing said it."""

    origin = admission.communication_origin
    if origin is not None:
        trigger = rows.get(MESSAGE, str(origin.message_id))
        return (
            None
            if trigger is None
            else _without_host_paths(message_preview(rows, trigger))
        )
    entry = sound_input(rows, admission.origin.input_message_id)
    payload = None if entry is None else entry.body
    action = payload.get("action") if isinstance(payload, dict) else None
    text = action.get("text") if isinstance(action, dict) else None
    return text if isinstance(text, str) else None


def _answered_code_run_title(
    rows: RowReader, admission: InferenceAdmission
) -> str | None:
    """The title of the CodeRun whose end opened this Inference.

    The CodeRun's record names the settlement that ended it, which stays
    when that input has settled.
    """

    entry = sound_input(rows, admission.origin.input_message_id)
    settled = admission.origin.input_message_id if entry is None else entry.message_id
    ended = rows.where(CODE_RUN_RECORD, "settled", str(settled))
    return ended[-1].title if ended else None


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


class InferenceDisplays:
    """The names of the Inferences one question shows.

    An Inference that follows an earlier one looks back for it, and those it
    passed need not look again.
    """

    def __init__(self, rows: RowReader) -> None:
        self._rows = rows
        context = context_of(rows)
        self._instructions = context.instructions
        self._personal = context.layer is AgentRole.PERSONAL
        self._served: dict[int, RunDisplay | None] = {}

    def of(self, admission: InferenceAdmission) -> RunDisplay:
        # A retry or resume inherits an input, even one that records a full
        # context. It starts a new chain while keeping the work's name.
        display_for = admission
        first = None
        follows_full = admission.continued_from is None and not admission.maintenance
        parts = inference_parts(self._rows, admission.origin)
        next(parts)
        for part in parts:
            earlier = self._rows.sound_row(INFERENCE, str(part.operation_id))
            if earlier is None:
                break
            if follows_full:
                first = part
                follows_full = earlier.continued_from is None
            if display_for.name is None:
                display_for = earlier
            elif not follows_full:
                break
        display = self._of_one(display_for)
        return display if first is None else replace(display, first_part=first)

    def _of_one(self, admission: InferenceAdmission) -> RunDisplay:
        own = _own_text(self._rows, admission)
        if own is not None:
            display = _display(self._instructions, admission.name, own, None)
        elif admission.communication_origin is not None:
            display = _display(self._instructions, admission.name, None, None)
        elif self._personal:
            earlier = self._earlier(admission)
            display = _display(
                self._instructions,
                admission.name,
                None if earlier is None else earlier.excerpt,
                None if earlier is None else earlier.name,
            )
        else:
            display = _display(
                self._instructions, admission.name, self._instructions or None, None
            )
        if admission.name is None:
            title = _answered_code_run_title(self._rows, admission)
            if title is not None:
                return replace(display, name=title)
        return display

    def _earlier(self, admission: InferenceAdmission) -> RunDisplay | None:
        """The nearest earlier Inference that has a text of its own."""

        before = self._rows.number(INFERENCE, str(admission.origin.operation_id))
        passed: list[int] = []
        found: RunDisplay | None = None
        while before is not None:
            if before in self._served:
                found = self._served[before]
                break
            passed.append(before)
            page = self._rows.sound(
                INFERENCE, RowPage(before=before, limit=1, newest_first=True)
            )
            if not page:
                break
            before, earlier = page[0]
            own = _own_text(self._rows, earlier)
            if own is not None:
                found = _display(self._instructions, earlier.name, own, None)
                break
        self._served.update(dict.fromkeys(passed, found))
        return found


def inference_display(rows: RowReader, admission: InferenceAdmission) -> RunDisplay:
    return InferenceDisplays(rows).of(admission)


__all__ = ["InferenceDisplays", "RunDisplay", "inference_display"]
