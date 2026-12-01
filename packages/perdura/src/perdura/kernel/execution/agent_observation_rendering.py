"""Bounded stdout and ``show`` observations for one Agent Step.

The same sections render two forms: the plain observation a Step reads in its
user message, and, when the Step's call is replayed, that call's result --
the Step's report and its own shows.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Self

from perdura.abi.notice.agent_context import AgentContext
from perdura.abi.notice.message_transform import AgentVisibleMessage, MediaRefBlock
from perdura.kernel.execution.agent_prompt_media import (
    PromptContentSegment,
    content_segment_media,
)
from perdura.kernel.execution.agent_prompt_rendering import render_guide_lines
from perdura.kernel.execution.return_not_taken import is_return_not_taken
from perdura.kernel.execution.step_report import (
    UNSHOWN_STRUCTURED_INPUT_LIMIT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.execution.step_report_transform import step_report_projection
from perdura.kernel.execution.step_sentences import AgentSentence
from perdura.primitive.identities import StepSeq
from perdura.primitive.text import (
    OBSERVATION_TEXT_CHAR_LIMIT,
    clip_list,
    next_call,
    omission_comment,
)
from pydantic import BaseModel, ConfigDict, model_validator

_FILE_SHOWN = "plugin.tool-file.shown"
_OBSERVATION_SHOWN = "observation.show"
_STEP_REPORT = "step.report"
_SHOW_LABEL = "[show]"
_MEDIA_BODY = "# media attached"


class ObservationRendering(BaseModel):
    """One Step's stdout/show projection, separate from mailbox facts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    items: tuple[PromptContentSegment, ...] = ()

    @property
    def media(self) -> tuple[MediaRefBlock, ...]:
        return content_segment_media(self.items)


class _ShowEntry(BaseModel):
    """One show of this Step, with everything the section may state about it.

    Both forms are built before anything is displayed, because which one an
    entry takes depends only on what the entries before it already used.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str
    body: str
    trailer: str
    not_shown: str
    guide: tuple[str, ...] = ()
    # The medium a call result shows beside its label; the plain observation
    # form leaves it with its Mailbox item.
    media: tuple[MediaRefBlock, ...] = ()


def _paged_show_entry(
    data: Mapping[str, object],
    *,
    label_prefix: str,
    continuation: str,
    not_shown_continuation: str,
) -> _ShowEntry:
    """Build one complete text page and its explicit continuation."""

    body = data.get("text")
    offset = data.get("offset")
    limit = data.get("limit")
    total = data.get("total")
    next_offset = data.get("next_offset")
    if (
        not isinstance(body, str)
        or not isinstance(offset, int)
        or not isinstance(limit, int)
        or not isinstance(total, int)
        or (next_offset is not None and not isinstance(next_offset, int))
    ):
        return _bare_show_entry(body if isinstance(body, str) else "")
    end = offset + len(body)
    label = f"{label_prefix} offset {offset}-{end} of {total}"
    trailer = (
        ""
        if next_offset is None
        else omission_comment(
            total - next_offset,
            "characters",
            next_call(continuation.format(next_offset=next_offset, limit=limit)),
        )
    )
    return _ShowEntry(
        label=label,
        body=body,
        trailer=trailer,
        not_shown=omission_comment(
            len(body),
            "characters",
            next_call(not_shown_continuation.format(offset=offset, limit=limit)),
        ),
    )


def _text_show_entry(data: Mapping[str, object]) -> _ShowEntry:
    """One shown text page, labelled with its file and character range."""

    path = data.get("path")
    if not isinstance(path, str):
        text = data.get("text")
        return _bare_show_entry(text if isinstance(text, str) else "")
    filename = PurePosixPath(path).name or path
    return _paged_show_entry(
        data,
        label_prefix=f"{_SHOW_LABEL} {filename}",
        continuation=f"await show(path={path!r}, offset={{next_offset}}, limit={{limit}})",
        not_shown_continuation=f"await show(path={path!r}, offset={{offset}}, limit={{limit}})",
    )


def _value_show_entry(data: Mapping[str, object]) -> _ShowEntry:
    """One shown value page with the same coordinates as a file page."""

    source = data.get("source_name")
    name = (
        source
        if isinstance(source, str) and source.isidentifier()
        else "<the original value>"
    )
    return _paged_show_entry(
        data,
        label_prefix=_SHOW_LABEL,
        continuation=f"await show({name}, offset={{next_offset}}, limit={{limit}})",
        not_shown_continuation=f"await show({name}, offset={{offset}}, limit={{limit}})",
    )


def _bare_show_entry(body: str) -> _ShowEntry:
    """An attached medium without a lossless text page."""

    shown = body or _MEDIA_BODY
    return _ShowEntry(
        label=_SHOW_LABEL,
        body=shown,
        trailer="",
        not_shown=shown,
    )


def _show_entry(message: AgentVisibleMessage) -> _ShowEntry | None:
    """One show message as its entry, or None for any other message."""

    name = str(message.meta.name)
    if name == _FILE_SHOWN:
        return _text_show_entry(dict(message.data))
    if name == _OBSERVATION_SHOWN:
        data = dict(message.data)
        if isinstance(data.get("text"), str) and isinstance(data.get("offset"), int):
            return _value_show_entry(data)
        raise ValueError("observation.show requires its recorded text page")
    return None


def _collect(
    messages: tuple[AgentVisibleMessage, ...],
) -> tuple[tuple[str, ...], tuple[_ShowEntry, ...]]:
    """Read this Step's stdout parts and its shows, in call order."""

    stdout_parts: list[str] = []
    entries: list[_ShowEntry] = []
    for message in messages:
        if str(message.meta.name) == _STEP_REPORT:
            value = message.data.get("text")
            if isinstance(value, str) and value:
                stdout_parts.append(value)
            continue
        entry = _show_entry(message)
        if entry is not None:
            entries.append(entry.model_copy(update={"guide": message.guide}))
    return tuple(stdout_parts), tuple(entries)


def _stdout_block(stdout_parts: tuple[str, ...], *, section_header: str) -> str:
    """Stdout as it was recorded.

    Each part is the display ``fold_text`` folded once when the Step's output
    was recorded, so it is emitted as it stands.
    """

    body = "\n".join(stdout_parts)
    return f"{section_header}\n\n[stdout]\n{body}"


def _render_sections(
    stdout_parts: tuple[str, ...],
    entries: tuple[_ShowEntry, ...],
    *,
    section_header: str,
    lead: tuple[str, ...] = (),
    tail: tuple[str, ...] = (),
) -> ObservationRendering:
    """The one section layout both observation forms render.

    A show is displayed whole while it fits in what the section has left. The
    first one that does not fit, and every show after it, is listed under its
    own label with the call that reads it -- so what the model reads is an
    ordered prefix of what its code showed, and nothing displayed is a cut of
    a window that was already made to fit. ``lead`` states what precedes the
    stdout (a call result's outcome and failure) and ``tail`` what follows the
    shows; both are empty for the plain observation form.
    """

    lines: list[str] = []
    items: list[PromptContentSegment] = []
    used = 0

    def _emit(pending: tuple[str, ...], media: tuple[MediaRefBlock, ...] = ()) -> None:
        nonlocal used
        used += sum(len(line) + 1 for line in pending) - (0 if lines else 1)
        lines.extend(pending)
        items.append(
            PromptContentSegment(text="\n".join(pending).strip("\n"), media=media)
        )

    if lead:
        _emit((section_header, *lead))
    if stdout_parts:
        block = tuple(
            _stdout_block(stdout_parts, section_header=section_header).split("\n")
        )
        # The header line opens the section only when nothing preceded it.
        _emit(block[1:] if lines else block)

    room_left = True
    for entry in entries:
        frame = ("",) if lines else (section_header, "")
        displayed = (
            *frame,
            entry.label,
            *entry.body.split("\n"),
            *((entry.trailer,) if entry.trailer else ()),
            *render_guide_lines(entry.guide),
        )
        if room_left:
            leading = 0 if lines else 1
            length = used + sum(len(line) + 1 for line in displayed) - leading
            if length <= OBSERVATION_TEXT_CHAR_LIMIT:
                _emit(displayed, entry.media)
                continue
            room_left = False
        _emit((*frame, entry.not_shown))

    if tail:
        _emit(("", *tail) if lines else (section_header, *tail))
    return ObservationRendering(text="\n".join(lines), items=tuple(items))


def render_observations(
    context: AgentContext,
    *,
    step_index: StepSeq,
) -> ObservationRendering:
    """Render one stdout block and this Step's shows in call order."""

    stdout_parts, entries = _collect(context.visible_messages)
    return _render_sections(
        stdout_parts,
        entries,
        section_header=f"[Observations] Step={int(step_index)}",
    )


class CallResult(BaseModel):
    """What one Step's replayed execute_python call produced.

    The Step's committed report, when it minted one (a silent completed Step
    mints none), the guide its Mailbox item would have carried, and the Step's
    own ``show()`` outputs with their media. ``outcome`` is the Step's own
    terminal, so a Step with no report still states how it ended.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_index: StepSeq
    outcome: StepReportOutcome
    report: StepReport | None = None
    completion_notice: AgentSentence | None = None
    report_guide: tuple[str, ...] = ()
    shows: tuple[AgentVisibleMessage, ...] = ()

    @model_validator(mode="after")
    def _require_this_steps_facts(self) -> Self:
        report = self.report
        if report is not None and (
            report.outcome is not self.outcome or report.index != self.step_index
        ):
            raise ValueError(
                "CallResult: the report must be this Step's own; "
                f"step_index={int(self.step_index)} outcome={self.outcome.value!r} "
                f"report_index={int(report.index)} "
                f"report_outcome={report.outcome.value!r}"
            )
        if any(_show_entry(message) is None for message in self.shows):
            raise ValueError(
                "CallResult.shows holds only show() outputs; "
                f"names={[str(message.meta.name) for message in self.shows]!r}"
            )
        return self


def is_call_output_show(message: AgentVisibleMessage) -> bool:
    """Whether one Mailbox message is a show() output of the Step's own code."""

    return _show_entry(message) is not None


def render_call_result(call_result: CallResult) -> ObservationRendering:
    """The one rendering of a Step's call result (RTC-010).

    In order: the outcome; on failure, the failed line and the error sentence
    (which carries any retry-ceiling warning); stdout; each show with its
    media; Handles now reachable; unshown structured inputs; the park note;
    then the guide the report carries. A section appears only when it has
    content, and the outcome always does. A return that was not taken is the
    one exception to ``failed line``: that lead is ``outcome: partial`` and
    ``at line``.
    """

    report = call_result.report
    projection = None if report is None else step_report_projection(report)
    error = None if report is None else report.error
    if error is not None and is_return_not_taken(error):
        lead = ["outcome: partial"]
        if projection is not None and projection.failed_line is not None:
            lead.append(f"at line: {projection.failed_line}")
    else:
        lead = [f"outcome: {call_result.outcome.value}"]
        if projection is not None and projection.failed_line is not None:
            lead.append(f"failed line: {projection.failed_line}")
    if projection is not None and projection.error_sentence:
        lead.append(f"error: {projection.error_sentence}")
    stdout = () if report is None or not report.text_output else (report.text_output,)
    tail: list[str] = []
    notice = call_result.completion_notice or (
        None if report is None else report.completion_notice
    )
    if notice is not None:
        tail.append(notice)
    if report is not None and report.handles_now_reachable:
        tail.append(f"handles now reachable: {', '.join(report.handles_now_reachable)}")
    if report is not None and report.unshown_structured_inputs:
        tail.append(
            "unshown structured inputs: "
            + clip_list(
                report.unshown_structured_inputs, UNSHOWN_STRUCTURED_INPUT_LIMIT
            )
        )
    if report is not None and report.parked_on_not_ready_handle is not None:
        handle = report.parked_on_not_ready_handle
        tail.append(f"parked on: {handle.handle_type}")
    if report is not None and report.parked_for_approval:
        tail.append("ended waiting for approval")
    if report is not None and report.unread_at_park:
        tail.append(f"unread at park: {report.unread_at_park}")
    tail.extend(render_guide_lines(call_result.report_guide))
    entries = tuple(
        entry.model_copy(update={"media": message.media})
        for message in call_result.shows
        for entry in (_show_entry(message),)
        if entry is not None
    )
    return _render_sections(
        stdout,
        entries,
        section_header=f"[Result] Step={int(call_result.step_index)}",
        lead=tuple(lead),
        tail=tuple(tail),
    )


__all__ = [
    "CallResult",
    "ObservationRendering",
    "is_call_output_show",
    "render_call_result",
    "render_observations",
]
