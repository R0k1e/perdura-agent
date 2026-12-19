"""Every Mailbox item is bounded the same way, and a Step's output is cut once.

These tests go through the real
rendering boundary, `render_mailbox` and `render_observations`, with rows
shaped like the real projections, and state what a reader of the Step
observes: how many characters of a gist are shown, which rows carry the line
that names where the whole gist is, and which rows a full section keeps.
The expected fold is taken from the one fold function, so no test states the
wording of a marker or of a guide line.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.json import JsonValue
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.infra.runtime.execution.step_text_output import (
    folded_stdout_agent_place,
)
from perdura.kernel.execution.agent_observation_rendering import render_observations
from perdura.kernel.execution.agent_prompt_mailbox_protection import (
    MailboxRowProtection,
    mailbox_row_protection,
)
from perdura.kernel.execution.agent_prompt_namespace_rendering import python_literal
from perdura.kernel.execution.agent_prompt_rendering import (
    MailboxRendering,
    render_mailbox,
)
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.primitive.identities import MessageId, RuntimeComponentId, StepSeq
from perdura.primitive.text import (
    MAILBOX_ITEM_TEXT_CHAR_LIMIT,
    OBSERVATION_TEXT_CHAR_LIMIT,
    Keep,
    RecoveryKind,
    fold_text,
    read_omission,
    whole_at,
)

_TOOL_RESULT = parse_message_name("plugin.tool-fixture.tool_result")
_STEP = 7
_SECTION_CHAR_LIMIT = 48_000
_HALF = MAILBOX_ITEM_TEXT_CHAR_LIMIT // 2


def _meta(
    message_id: str,
    name: MessageName,
    authority: MessageAuthority = MessageAuthority.RUNTIME,
) -> AgentVisibleMessageMeta:
    return AgentVisibleMessageMeta(
        message_id=MessageId(message_id),
        name=name,
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:one-mailbox-bound"),
        ),
        authority=authority,
        at="1970-01-01T00:00:01+00:00",
    )


@dataclass(frozen=True)
class _Row:
    """One message and the gist the Agent reads at its coordinate."""

    message: AgentVisibleMessage
    gist: JsonValue

    @property
    def gist_text(self) -> str:
        """The characters the bound counts: a string, or a value's literal."""

        return self.gist if isinstance(self.gist, str) else python_literal(self.gist)


def _tool_string(body: str, message_id: str = "m") -> _Row:
    return _Row(
        AgentVisibleMessage(
            meta=_meta(message_id, _TOOL_RESULT),
            data={"tool": "PageHandle.aria_snapshot", "gist": body, "error": None},
        ),
        body,
    )


def _tool_structured(body: str, message_id: str = "m") -> _Row:
    gist: JsonValue = {"exit_code": 0, "stdout": body}
    return _Row(
        AgentVisibleMessage(
            meta=_meta(message_id, _TOOL_RESULT),
            data={"tool": "ShellInvocationHandle.get", "gist": gist, "error": None},
        ),
        gist,
    )


def _delivered_readiness(body: str, message_id: str = "m") -> _Row:
    data: JsonValue = {
        "operation_id": "handle:shell:job-1:invocation-1",
        "status": "succeeded",
        "handle_type": "ShellInvocationHandle",
        "result": {"exit_code": 0, "stdout": body},
        "call": "ShellSessionHandle.spawn",
        "step": 6,
        "line": 3,
    }
    return _Row(
        AgentVisibleMessage(meta=_meta(message_id, HANDLE_READY), data=data), data
    )


def _posted(body: str, authority: MessageAuthority, message_id: str) -> _Row:
    data: JsonValue = {"content": body}
    return _Row(
        AgentVisibleMessage(
            meta=_meta(message_id, MESSAGE_POSTED, authority), data=data
        ),
        data,
    )


def _ordinary(body: str, message_id: str = "m") -> _Row:
    return _posted(body, MessageAuthority.EXTERNAL, message_id)


def _user_message(body: str, message_id: str = "m") -> _Row:
    return _posted(body, MessageAuthority.USER, message_id)


def _failed_report(body: str, message_id: str = "m") -> _Row:
    data: JsonValue = {"step_index": 3, "outcome": "failed", "error_sentence": body}
    return _Row(
        AgentVisibleMessage(meta=_meta(message_id, STEP_REPORT), data=data), data
    )


def _guided_tool(body: str, message_id: str = "m") -> _Row:
    row = _tool_string(body, message_id)
    return _Row(row.message.model_copy(update={"guide": ("call x next",)}), body)


_KINDS = {
    "tool result, string": _tool_string,
    "tool result, structured": _tool_structured,
    "delivered readiness": _delivered_readiness,
    "ordinary row": _ordinary,
    "user message": _user_message,
    "failed report": _failed_report,
    "tool result with a guide": _guided_tool,
}


def _render(*rows: _Row) -> MailboxRendering:
    context = AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",)
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(context_id="context-1", instructions="Goal"),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=tuple(row.message for row in rows),
    )
    return render_mailbox(context, step_index=StepSeq(_STEP))


def _coordinate(index: int) -> str:
    return f"me.mailbox[{_STEP}][{index}]"


def _row_lines(rendered: str, index: int) -> list[str]:
    lines = rendered.splitlines()
    start = lines.index(_coordinate(index))
    row: list[str] = []
    for line in lines[start:]:
        if not line:
            break
        row.append(line)
    return row


def _present(rendered: str, index: int) -> bool:
    return _coordinate(index) in rendered.splitlines()


@dataclass(frozen=True)
class _Shown:
    """What one rendered row shows of its gist."""

    label: str
    value: object
    whole_value_lines: list[str]


def _shown(rendered: str, index: int) -> _Shown:
    row = _row_lines(rendered, index)
    gist_line = next(line for line in row if line.startswith("gist"))
    label, _, literal = gist_line.partition(" = ")
    return _Shown(
        label=label,
        value=ast.literal_eval(literal),
        whole_value_lines=[
            line for line in row if f"{_coordinate(index)}.gist" in line
        ],
    )


def _one_fold(text: str, index: int = 0) -> str:
    folded = fold_text(
        text,
        limit=MAILBOX_ITEM_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=whole_at(f"{_coordinate(index)}.gist"),
    ).text
    return "\n".join(line for line in folded.split("\n") if read_omission(line) is None)


def _sized(kind: str, characters: int) -> _Row:
    """A row of ``kind`` whose gist text is exactly ``characters`` long."""

    build = _KINDS[kind]
    overhead = len(build("").gist_text)
    row = build("a" * (characters - overhead))
    assert len(row.gist_text) == characters
    return row


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_a_gist_over_the_bound_shows_its_two_halves_and_one_line(kind: str) -> None:
    """ONE-BOUND-001/002: the same fold, and the one line, for every kind."""

    body = " ".join(f"entry-{index:05d}" for index in range(2_000))
    row = _KINDS[kind](body)
    text = row.gist_text

    shown = _shown(_render(row).text, 0)

    assert shown.value == _one_fold(text)
    assert isinstance(shown.value, str)
    assert shown.value[:_HALF] == text[:_HALF]
    assert shown.value[-_HALF:] == text[-_HALF:]
    assert len(shown.whole_value_lines) == 1


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_the_bound_is_the_same_number_for_every_kind(kind: str) -> None:
    """ONE-BOUND-001/003: 4,096 is whole and unmarked; one more is folded."""

    at_the_bound = _sized(kind, MAILBOX_ITEM_TEXT_CHAR_LIMIT)
    one_over = _sized(kind, MAILBOX_ITEM_TEXT_CHAR_LIMIT + 1)

    whole = _shown(_render(at_the_bound).text, 0)
    folded = _shown(_render(one_over).text, 0)

    assert whole.value == at_the_bound.gist
    assert whole.whole_value_lines == []
    assert folded.value == _one_fold(one_over.gist_text)
    assert len(folded.whole_value_lines) == 1
    assert whole.label != folded.label


def test_a_delivered_shell_result_under_the_bound_is_shown_whole() -> None:
    """The motivating case: a 3,697-character result the Agent parked for."""

    output = "\n".join(f"test_case_{index:03d} ... ok" for index in range(400))[:3_697]
    row = _delivered_readiness(output)

    shown = _shown(_render(row).text, 0)

    assert shown.value == row.gist
    assert shown.whole_value_lines == []


def test_a_row_is_bounded_alike_alone_and_in_a_crowded_step() -> None:
    """ONE-BOUND-004: a row's bound does not depend on how many rows share it."""

    body = "b" * 6_000
    alone = _row_lines(_render(_ordinary(body)).text, 0)
    crowded = _row_lines(
        _render(_ordinary(body), *(_ordinary("x", f"f-{i}") for i in range(5))).text,
        0,
    )

    assert alone == crowded


_GIST_CHARACTERS = st.characters(
    blacklist_categories=("Cs", "Cc"),
) | st.just("\n")
_GISTS = st.recursive(
    st.booleans()
    | st.integers()
    | st.text(_GIST_CHARACTERS, min_size=1, max_size=6_000),
    lambda children: st.lists(children, min_size=1, max_size=5)
    | st.dictionaries(
        st.text(_GIST_CHARACTERS, min_size=1, max_size=8),
        children,
        min_size=1,
        max_size=5,
    ),
    max_leaves=10,
)


@settings(max_examples=120, deadline=None)
@given(gist=_GISTS, as_tool_result=st.booleans(), guided=st.booleans())
def test_any_gist_is_shown_whole_or_as_exactly_the_bound(
    gist: JsonValue, as_tool_result: bool, guided: bool
) -> None:
    """ONE-BOUND-001..003 as a property over arbitrary gists and tiers."""

    if as_tool_result:
        message = AgentVisibleMessage(
            meta=_meta("m", _TOOL_RESULT),
            data={"tool": "any.tool", "gist": gist, "error": None},
        )
        row = _Row(message, gist)
    else:
        data: JsonValue = {"content": gist}
        row = _Row(
            AgentVisibleMessage(
                meta=_meta("m", MESSAGE_POSTED, MessageAuthority.EXTERNAL), data=data
            ),
            data,
        )
    if guided:
        row = _Row(row.message.model_copy(update={"guide": ("call x",)}), row.gist)
    text = row.gist_text

    shown = _shown(_render(row).text, 0)

    if len(text) <= MAILBOX_ITEM_TEXT_CHAR_LIMIT:
        assert shown.value == row.gist
        assert shown.whole_value_lines == []
    else:
        assert isinstance(shown.value, str)
        assert shown.value == _one_fold(text)
        kept = shown.value[:_HALF] + shown.value[-_HALF:]
        assert kept == text[:_HALF] + text[-_HALF:]
        assert len(shown.whole_value_lines) == 1


# --- the section budget still decides which rows are kept ---------------------


def test_a_full_section_keeps_control_rows_and_omits_by_coordinate() -> None:
    """ONE-BOUND-005: tiers decide admission only, and omission names coordinates."""

    storm = tuple(_ordinary("o" * 12_000, f"storm-{i}") for i in range(64))
    control = (
        _failed_report("the block raised", "failed"),
        _user_message("please book the 9am flight", "user"),
    )
    rows = (*storm, *control)
    assert all(
        mailbox_row_protection(row.message) is MailboxRowProtection.CONTROL
        for row in control
    )

    rendering = _render(*rows)

    present = [index for index in range(len(rows)) if _present(rendering.text, index)]
    assert len(rows) - 2 in present
    assert len(rows) - 1 in present
    assert rendering.omitted == len(rows) - len(present)
    assert rendering.omitted > 0
    assert len(rendering.text) <= _SECTION_CHAR_LIMIT
    omission_line = rendering.text.splitlines()[-1]
    first_omitted = next(i for i in range(len(rows)) if i not in present)
    omission = read_omission(omission_line)
    assert omission is not None
    assert omission.count == rendering.omitted
    assert omission.things == "mailbox items"
    assert omission.recovery is RecoveryKind.PLACE
    assert omission.target is not None
    assert _coordinate(first_omitted) in omission.target


def test_a_control_row_is_bounded_like_an_ordinary_one() -> None:
    """ONE-BOUND-005: the tier a row declares does not change its bound."""

    body = "c" * 9_000
    ordinary = _shown(_render(_ordinary(body)).text, 0)
    control = _shown(_render(_user_message(body)).text, 0)

    assert control.value == ordinary.value
    assert len(control.whole_value_lines) == len(ordinary.whole_value_lines) == 1


# --- a Step's output is cut once ------------------------------------------------


def _report_with_output(display: str) -> AgentContext:
    return AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",)
        ),
        data_plane=AgentDataPlane(
            context=AgentDataPlaneContext(context_id="context-1", instructions="Goal"),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        visible_messages=(
            AgentVisibleMessage(
                meta=_meta("report", STEP_REPORT), data={"text": display}
            ),
        ),
    )


def test_stdout_over_its_bound_carries_the_one_fold_and_no_second_cut() -> None:
    """ONE-CUT-001: the recorded display reaches the observation as it stands."""

    printed = "\n".join(f"line {index:06d}" for index in range(8_000))
    assert len(printed) > OBSERVATION_TEXT_CHAR_LIMIT
    recorded = fold_text(
        printed,
        limit=OBSERVATION_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=whole_at(folded_stdout_agent_place(_STEP)),
    )
    half = OBSERVATION_TEXT_CHAR_LIMIT // 2
    marker = recorded.text[half:-half]

    rendered = render_observations(
        _report_with_output(recorded.text), step_index=StepSeq(_STEP)
    ).text

    assert recorded.text in rendered
    assert rendered.count(marker) == 1
    assert rendered.endswith(printed[-half:])


def test_stdout_within_its_bound_is_whole() -> None:
    printed = "p" * OBSERVATION_TEXT_CHAR_LIMIT
    recorded = fold_text(
        printed,
        limit=OBSERVATION_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=whole_at(folded_stdout_agent_place(_STEP)),
    )

    rendered = render_observations(
        _report_with_output(recorded.text), step_index=StepSeq(_STEP)
    ).text

    assert rendered.endswith(printed)
