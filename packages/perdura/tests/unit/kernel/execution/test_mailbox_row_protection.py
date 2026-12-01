"""Mailbox admission protection is a declared property of a row.

PROTECT-001..005. The tier a row declares decides admission only: every row's
gist is bounded by the one Mailbox item bound. These tests exercise
the real rendering boundary, `render_mailbox`, with hand-built
`AgentVisibleMessage` rows shaped like the real projections, and state what a
reader of the Step's mailbox observes: which rows are present and which are
omitted. None of them asserts a size measured on one run.
"""

from __future__ import annotations

import re

import pytest
from helpers.agent_context import empty_agent_data_plane
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDefinition,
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
from perdura.kernel.context.change import CONTEXT_CHANGED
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
from perdura.primitive.identities import MessageId, RuntimeComponentId, StepSeq

_TOOL_RESULT = parse_message_name("plugin.tool-fixture.tool_result")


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
            component_id=RuntimeComponentId("test:mailbox-row-protection"),
        ),
        authority=authority,
        at="1970-01-01T00:00:01+00:00",
    )


def _tool_result(
    message_id: str,
    *,
    tool: str = "web.request",
    gist: object = "ok",
    error: str | None = None,
    guide: tuple[str, ...] = (),
) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=_meta(message_id, _TOOL_RESULT),
        data={"tool": tool, "gist": gist, "error": error},
        guide=guide,
    )


def _step_report(message_id: str, *, outcome: str) -> AgentVisibleMessage:
    data: dict[str, object] = {"step_index": 3, "outcome": outcome}
    if outcome == "failed":
        data["error_sentence"] = "the block raised"
    return AgentVisibleMessage(meta=_meta(message_id, STEP_REPORT), data=data)


def _posted(
    message_id: str,
    authority: MessageAuthority,
    *,
    text: str = "please do the thing",
    guide: tuple[str, ...] = (),
) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=_meta(message_id, MESSAGE_POSTED, authority),
        data={"content": text, "attachments": [], "parent_preview": None},
        guide=guide,
    )


def _ordinary(message_id: str, size: int = 12_000) -> AgentVisibleMessage:
    # A large ordinary row: enough of them fill the section.
    return _posted(message_id, MessageAuthority.EXTERNAL, text="o" * size)


def _render(*messages: AgentVisibleMessage) -> str:
    return _rendering(*messages).text


def _rendering(*messages: AgentVisibleMessage) -> MailboxRendering:
    context = AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",)
        ),
        data_plane=empty_agent_data_plane(),
        visible_messages=messages,
    )
    return render_mailbox(context, step_index=StepSeq(0))


def _storm(count: int = 64) -> tuple[AgentVisibleMessage, ...]:
    return tuple(_ordinary(f"storm-{index}") for index in range(count))


def _present(rendered: str, index: int) -> bool:
    return re.search(rf"^me\.mailbox\[0\]\[{index}\]$", rendered, re.M) is not None


# --- the declared set (PROTECT-002, PROTECT-005) -----------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (_tool_result("a", guide=("call x",)), MailboxRowProtection.CONTROL),
        (_tool_result("b", error="refused"), MailboxRowProtection.CONTROL),
        (_step_report("c", outcome="failed"), MailboxRowProtection.CONTROL),
        (
            _posted("d", MessageAuthority.USER),
            MailboxRowProtection.CONTROL,
        ),
        (
            _posted("e", MessageAuthority.EXTERNAL, guide=("reply",)),
            MailboxRowProtection.CONTROL,
        ),
        (
            _tool_result("f", tool="mcp.list", gist=[{"name": "t"}]),
            MailboxRowProtection.ORDINARY,
        ),
        (_tool_result("g"), MailboxRowProtection.ORDINARY),
        (_step_report("h", outcome="completed"), MailboxRowProtection.ORDINARY),
        (
            AgentVisibleMessage(
                meta=_meta("i", CONTEXT_CHANGED),
                data={"lines": [{"change": "work"}]},
            ),
            MailboxRowProtection.ORDINARY,
        ),
        (
            _posted("j", MessageAuthority.EXTERNAL),
            MailboxRowProtection.ORDINARY,
        ),
        (
            _posted("k", MessageAuthority.AGENT),
            MailboxRowProtection.ORDINARY,
        ),
        (
            _posted("l", MessageAuthority.RUNTIME),
            MailboxRowProtection.ORDINARY,
        ),
    ],
)
def test_the_declared_protection_set_is_exactly_the_specified_one(
    message: AgentVisibleMessage, expected: MailboxRowProtection
) -> None:
    assert mailbox_row_protection(message) is expected


def test_only_the_user_authority_of_the_posted_name_is_protected_by_authority() -> None:
    """The USER clause is keyed on the name as well as the authority."""

    other_name = AgentVisibleMessage(
        meta=_meta("n", _TOOL_RESULT, MessageAuthority.USER),
        data={"tool": "web.request", "gist": "ok", "error": None},
    )

    assert mailbox_row_protection(other_name) is MailboxRowProtection.ORDINARY


# --- rendering: protection survives an overflowing Step -----------------------


def test_a_failure_fact_stays_present_without_a_guide() -> None:
    rows = (*_storm(), _step_report("failed", outcome="failed"))

    rendering = _rendering(*rows)

    assert _present(rendering.text, len(rows) - 1)
    assert rendering.omitted > 0
    assert len(rendering.text) <= 48_000


def test_an_errored_tool_result_stays_present_without_a_guide() -> None:
    rows = (*_storm(), _tool_result("err", error="the call was refused"))

    rendered = _render(*rows)

    assert _present(rendered, len(rows) - 1)


def test_a_user_instruction_survives_an_overflowing_step() -> None:
    instruction = "please book the 9am flight"
    rows = (
        *_storm(),
        _posted("user", MessageAuthority.USER, text=instruction),
    )

    rendering = _rendering(*rows)

    assert instruction in rendering.text
    assert rendering.omitted > 0


@pytest.mark.parametrize(
    "authority",
    [
        MessageAuthority.EXTERNAL,
        MessageAuthority.AGENT,
        MessageAuthority.RUNTIME,
    ],
)
def test_another_authoritys_guide_less_message_is_an_ordinary_row(
    authority: MessageAuthority,
) -> None:
    # As large as a storm row, so no leftover room admits it out of turn.
    text = "a message that is not the user's own " * 400
    rows = (*_storm(), _posted("other", authority, text=text))

    assert text[:74] not in _render(*rows)


def _descriptors(count: int) -> list[dict[str, object]]:
    return [
        {
            "name": f"tool_{index}",
            "description": "d" * 200,
            "input_schema": {"type": "object", "properties": {"q": {"type": "str"}}},
            "output_schema": {"type": "object"},
            "structured_result_hint": f"hint {index}",
        }
        for index in range(count)
    ]


def _gist_line(rendered: str, index: int) -> str:
    lines = rendered.splitlines()
    start = lines.index(f"me.mailbox[0][{index}]")
    return next(line for line in lines[start:] if line.startswith("gist"))


def test_mcp_list_is_folded_like_every_tool_result() -> None:
    """mcp.list's value is bounded by the same rule as any tool's value."""

    descriptors = _descriptors(40)

    listed = _gist_line(
        _render(_tool_result("m", tool="mcp.list", gist=descriptors)), 0
    )
    other = _gist_line(
        _render(_tool_result("m", tool="web.request", gist=descriptors)), 0
    )

    assert listed == other
    assert len(listed) < len(python_literal(descriptors))


# --- tier order as a property --------------------------------------------------


_TIERS = st.sampled_from(("control", "ordinary"))


def _row(index: int, tier: str) -> AgentVisibleMessage:
    if tier == "control":
        return _tool_result(f"r-{index}", gist="c" * 3_000, guide=("call x",))
    return _tool_result(f"r-{index}", gist="o" * 9_000)


@settings(max_examples=60, deadline=None)
@given(tiers=st.lists(_TIERS, min_size=1, max_size=14))
def test_every_control_row_is_present_whatever_the_lower_tiers_hold(
    tiers: list[str],
) -> None:
    rows = tuple(_row(index, tier) for index, tier in enumerate(tiers))

    rendered = _render(*rows)

    control = [index for index, tier in enumerate(tiers) if tier == "control"]
    assert all(_present(rendered, index) for index in control)
    assert len(rendered) <= 48_000
