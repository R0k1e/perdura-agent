"""The first Step's brief states a bound MCP Handle's rows in their own item.

Asserted on the statements the brief carries -- which rows, in which item,
each beginning with its quoted tool name -- never on the sentence that
introduces them.
"""

from __future__ import annotations

from perdura.abi.json import JsonObject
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
from perdura.abi.plugin.mcp_tool_row import McpToolRow, mcp_call_signature
from perdura.kernel.execution.agent_prompt_mailbox_fold import mailbox_gist_characters
from perdura.kernel.execution.opening_bound_mcp import (
    BOUND_MCP_CONTRIBUTOR_ID,
    BoundMcpHandle,
    FailedMcpServer,
    with_bound_mcp_handles,
)
from perdura.kernel.execution.opening_brief import (
    MCP_CONTRIBUTOR_ID,
    MCP_TOOLS_CONTRIBUTOR_ID,
    RUN_OPENING_BRIEF,
    WORKDIR_CONTRIBUTOR_ID,
)
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
    RunOpeningBriefStatements,
)
from perdura.primitive.identities import MessageId, RuntimeComponentId
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT


def _visible(name: str, data: JsonObject, message_id: str) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=parse_message_name(name),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:brief"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=data,
    )


def _item(
    contributor_id: str,
    message_id: str,
    *,
    subjects: tuple[str, ...] = (),
) -> AgentVisibleMessage:
    return _visible(
        str(RUN_OPENING_BRIEF),
        RunOpeningBriefStatements(
            statements=(
                RunOpeningBriefStatement(
                    contributor_id=contributor_id,
                    statement="Nothing.",
                    subjects=subjects,
                ),
            )
        ).model_dump(mode="json"),
        message_id,
    )


def _brief() -> AgentVisibleMessage:
    return _item(WORKDIR_CONTRIBUTOR_ID, "brief")


def _mcp_item(*, subjects: tuple[str, ...] = ("maze",)) -> AgentVisibleMessage:
    return _item(MCP_CONTRIBUTOR_ID, "brief-mcp", subjects=subjects)


def _tools_item() -> AgentVisibleMessage:
    return _item(MCP_TOOLS_CONTRIBUTOR_ID, "brief-mcp-tools")


_PARAMETERS = "key: str, depth?: int"


def _row(
    name: str,
    *,
    description: str = "Look it up.",
    structured: str | None = None,
) -> McpToolRow:
    return McpToolRow(
        name=name,
        description=description,
        signature=mcp_call_signature(name, _PARAMETERS),
        structured=structured,
        annotations=None,
    )


def _handle(*rows: McpToolRow, public_name: str = "mcp_maze") -> BoundMcpHandle:
    return BoundMcpHandle(public_name=public_name, server_name="maze", rows=rows)


def _statements(message: AgentVisibleMessage) -> tuple[RunOpeningBriefStatement, ...]:
    return RunOpeningBriefStatements.model_validate(message.data).statements


def _quoted_name(row: McpToolRow) -> str:
    return repr(row.name)


def _ids(messages: tuple[AgentVisibleMessage, ...]) -> tuple[MessageId, ...]:
    return tuple(message.meta.message_id for message in messages)


def test_a_bound_handle_states_its_rows_in_the_reserved_item() -> None:
    """MCP-TOOLS-ITEM-002: the rows replace the reserved statement, in place."""

    rows = (_row("get_flight"), _row("get_weather"))
    other = _visible("communication.message_posted", {"text": "hi"}, "other")
    mailbox = (other, _brief(), _mcp_item(), _tools_item())

    rendered = with_bound_mcp_handles(mailbox, (_handle(*rows),))

    assert _ids(rendered) == _ids(mailbox)
    assert rendered[:3] == mailbox[:3]
    assert rendered[3].meta == mailbox[3].meta
    (stated,) = _statements(rendered[3])
    assert stated.contributor_id == BOUND_MCP_CONTRIBUTOR_ID
    assert len(stated.subjects) == len(rows)
    for subject, row in zip(stated.subjects, rows, strict=True):
        assert subject.startswith(_quoted_name(row))
    assert stated.subjects_not_listed == 0


def test_a_brief_that_listed_no_server_states_the_handle_in_its_last_item() -> None:
    """MCP-TOOLS-ITEM-004: no item was reserved, so none is added."""

    mailbox = (_item("declared-inputs", "brief-inputs"), _brief())

    rendered = with_bound_mcp_handles(mailbox, (_handle(_row("get_flight")),))

    assert _ids(rendered) == _ids(mailbox)
    assert rendered[0] == mailbox[0]
    statements = _statements(rendered[1])
    assert statements[:-1] == _statements(_brief())
    assert statements[-1].contributor_id == BOUND_MCP_CONTRIBUTOR_ID


def test_a_row_is_the_arguments_of_one_call() -> None:
    """MCP-TOOLS-ITEM-005: the quoted name, then the parameters."""

    row = _row("get_flight")

    rendered = with_bound_mcp_handles((_tools_item(),), (_handle(row),))

    (stated,) = _statements(rendered[0])
    (subject,) = stated.subjects
    assert subject.startswith(f"{_quoted_name(row)}, {_PARAMETERS}")
    assert len(subject) < len(row.signature) + len(row.description)


def test_a_row_states_its_output_schema_after_its_description() -> None:
    """MCP-TOOLS-ITEM-008: a row with an output schema carries it, last."""

    schema = "dict[price: float, currency?: str]"
    with_schema = _row("get_price", structured=schema)
    without = _row("get_price")

    rendered = with_bound_mcp_handles(
        (_tools_item(),),
        (
            _handle(with_schema, public_name="mcp_a"),
            _handle(without, public_name="mcp_b"),
        ),
    )

    stated_with, stated_without = _statements(rendered[0])
    (subject_with,) = stated_with.subjects
    (subject_without,) = stated_without.subjects
    assert subject_with.startswith(subject_without)
    assert subject_with.endswith(schema)
    assert len(subject_with) > len(subject_without) + len(schema)


def test_a_row_without_the_call_form_is_stated_by_its_quoted_name() -> None:
    row = _row("get_flight", description="").model_copy(
        update={"signature": "get_flight(key)"}
    )

    rendered = with_bound_mcp_handles((_tools_item(),), (_handle(row),))

    (stated,) = _statements(rendered[0])
    assert stated.subjects == (_quoted_name(row),)


def test_the_statement_names_its_own_handle() -> None:
    """MCP-TOOLS-ITEM-005: how to call is said with the Handle's own name."""

    row = _row("get_flight")

    by_name = {
        public_name: _statements(
            with_bound_mcp_handles(
                (_tools_item(),), (_handle(row, public_name=public_name),)
            )[0]
        )[0]
        for public_name in ("mcp_maze", "mcp_other")
    }

    assert by_name["mcp_maze"].subjects == by_name["mcp_other"].subjects
    assert by_name["mcp_maze"].statement != by_name["mcp_other"].statement


def test_fourteen_tools_are_all_listed_beside_a_full_server_listing() -> None:
    """MCP-TOOLS-ITEM-006: the server listing takes nothing from the rows."""

    rows = tuple(_row(f"tool_{index}", description="d" * 200) for index in range(14))
    servers = _mcp_item(
        subjects=tuple(f"server-{index}: {'s' * 150}" for index in range(22))
    )
    workspace = _item(
        WORKDIR_CONTRIBUTOR_ID,
        "brief",
        subjects=tuple(f"dir/{'p' * 150}-{index}" for index in range(24)),
    )
    mailbox = (workspace, servers, _tools_item())

    rendered = with_bound_mcp_handles(mailbox, (_handle(*rows),))

    assert rendered[:2] == mailbox[:2]
    (stated,) = _statements(rendered[2])
    assert stated.subjects_not_listed == 0
    assert [
        subject.startswith(_quoted_name(row))
        for subject, row in zip(stated.subjects, rows, strict=True)
    ] == [True] * 14
    assert mailbox_gist_characters(rendered[2].data) <= MAILBOX_ITEM_TEXT_CHAR_LIMIT


def test_rows_over_the_bound_leave_from_the_end_and_are_counted() -> None:
    """MCP-TOOLS-ITEM-006: a listed tool is a whole row; the rest are counted."""

    rows = tuple(
        _row(f"tool_{index:04d}", description="d" * 200) for index in range(600)
    )

    rendered = with_bound_mcp_handles((_mcp_item(), _tools_item()), (_handle(*rows),))

    (stated,) = _statements(rendered[1])
    assert mailbox_gist_characters(rendered[1].data) <= MAILBOX_ITEM_TEXT_CHAR_LIMIT
    assert 0 < len(stated.subjects) < len(rows)
    for subject, row in zip(stated.subjects, rows, strict=False):
        assert subject.startswith(f"{_quoted_name(row)}, {_PARAMETERS}")
    assert len(stated.subjects) + stated.subjects_not_listed == len(rows)


def test_two_handles_share_the_item_and_the_heavier_loses_rows_first() -> None:
    """MCP-TOOLS-ITEM-006: one item, one bound, for every bound Handle."""

    heavy = tuple(
        _row(f"heavy_{index:03d}", description="d" * 200) for index in range(60)
    )
    light = (_row("light_0"), _row("light_1"))

    rendered = with_bound_mcp_handles(
        (_tools_item(),),
        (
            _handle(*heavy, public_name="mcp_heavy"),
            _handle(*light, public_name="mcp_light"),
        ),
    )

    stated_heavy, stated_light = _statements(rendered[0])
    assert mailbox_gist_characters(rendered[0].data) <= MAILBOX_ITEM_TEXT_CHAR_LIMIT
    assert {stated_heavy.contributor_id, stated_light.contributor_id} == {
        BOUND_MCP_CONTRIBUTOR_ID
    }
    assert len(stated_light.subjects) == len(light)
    assert stated_light.subjects_not_listed == 0
    assert stated_heavy.subjects_not_listed > 0
    assert len(stated_heavy.subjects) + stated_heavy.subjects_not_listed == len(heavy)


def test_no_bound_handle_leaves_the_mailbox_as_it_was() -> None:
    """MCP-TOOLS-ITEM-003: the reserved item shows what the admission committed."""

    mailbox = (_brief(), _mcp_item(), _tools_item())

    assert with_bound_mcp_handles(mailbox, ()) == mailbox


def test_a_mailbox_with_no_brief_is_returned_unchanged() -> None:
    mailbox = (_visible("communication.message_posted", {"text": "hi"}, "other"),)

    assert with_bound_mcp_handles(mailbox, (_handle(),)) == mailbox


def test_a_failed_eager_server_is_named_in_the_reserved_item() -> None:
    """An eager server that did not connect is a subject of the brief, beside the rows."""

    rows = (_row("get_flight"),)
    mailbox = (_brief(), _mcp_item(), _tools_item())
    failed = (FailedMcpServer(server_name="ledger", reason="TimeoutError: down"),)

    rendered = with_bound_mcp_handles(mailbox, (_handle(*rows),), failed)

    assert _ids(rendered) == _ids(mailbox)
    bound, failure = _statements(rendered[2])
    assert bound.contributor_id == BOUND_MCP_CONTRIBUTOR_ID
    assert failure.contributor_id == BOUND_MCP_CONTRIBUTOR_ID
    assert len(failure.subjects) == 1
    assert failure.subjects[0].startswith(repr("ledger"))


def test_a_failed_eager_server_alone_still_reaches_the_brief() -> None:
    """With no Handle bound at all, the failure is still stated."""

    mailbox = (_brief(), _mcp_item(), _tools_item())
    failed = (FailedMcpServer(server_name="ledger", reason="TimeoutError: down"),)

    rendered = with_bound_mcp_handles(mailbox, (), failed)

    (failure,) = _statements(rendered[2])
    assert failure.subjects[0].startswith(repr("ledger"))
