"""Public-boundary tests for unified show pages and observations."""

from __future__ import annotations

import perdura.kernel.execution.agent_observation_rendering as observation_rendering
import pytest
from perdura.abi.notice.agent_context import AgentContext
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.plugin.file_shown import FILE_SHOWN, FileShownFact
from perdura.abi.plugin.observation_shown import OBSERVATION_SHOWN, ObservationShownFact
from perdura.kernel.execution.agent_observation_rendering import render_observations
from perdura.kernel.execution.observation_show_transform import (
    ObservationShownPresentation,
    observation_shown_guide,
)
from perdura.plugins.builtin.file.shown_message import (
    FileShownPresentation,
    file_shown_guide,
)
from perdura.primitive.identities import MessageId, RuntimeComponentId, StepSeq
from perdura.primitive.text import (
    OBSERVATION_TEXT_CHAR_LIMIT,
    SHOW_LABEL_RESERVE_CHARS,
    SHOW_TEXT_WINDOW_CHARS,
    RecoveryKind,
    page_text,
    read_omission,
)


@pytest.mark.parametrize("field", ["source_path", "resource_id", "resource_path"])
@pytest.mark.parametrize("invalid", [None, ""])
def test_a_committed_file_show_requires_resource_provenance(
    field: str, invalid: str | None
) -> None:
    payload = {
        "path": "/w/report.png",
        "filename": "report.png",
        "media_type": "image/png",
        "sha256": "0" * 64,
        "page": 1,
        "page_count": 1,
        "source_path": "/w/report.png",
        "resource_id": "resource:shown",
        "resource_path": "/resources/report.png",
    }
    if invalid is None:
        payload.pop(field)
    else:
        payload[field] = invalid
    with pytest.raises(ValueError, match=field):
        FileShownFact.model_validate(payload)


def _message(name: str, data: dict[str, object]) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(f"message-{name}-{len(data)}"),
            name=parse_message_name(name),
            at="2026-09-21T00:00:00+00:00",
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test"),
            ),
            authority=MessageAuthority.RUNTIME,
        ),
        data=data,
    )


def _stdout(text: str) -> AgentVisibleMessage:
    return _message("step.report", {"text": text})


def _file_show(
    *,
    path: str,
    text: str,
    offset: int,
    limit: int,
    total: int,
    next_offset: int | None = None,
) -> AgentVisibleMessage:
    return _message(
        "plugin.tool-file.shown",
        {
            "shown": f"{path.rsplit('/', 1)[-1]} (text/plain)",
            "path": path,
            "text": text,
            "offset": offset,
            "limit": limit,
            "total": total,
            "truncated": next_offset is not None,
            "next_offset": next_offset,
        },
    )


def _value_show(
    text: str,
    *,
    offset: int,
    limit: int,
    total: int,
    next_offset: int | None = None,
) -> AgentVisibleMessage:
    return _message(
        "observation.show",
        {
            "text": text,
            "offset": offset,
            "limit": limit,
            "total": total,
            "truncated": next_offset is not None,
            "next_offset": next_offset,
            "source_name": "value",
        },
    )


def _render(*messages: AgentVisibleMessage, step: int = 3) -> str:
    context = AgentContext.model_construct(visible_messages=messages)
    return render_observations(context, step_index=StepSeq(step)).text


def _blocks(text: str) -> tuple[str, ...]:
    return tuple(block for block in text.split("\n\n") if block)


class TestOneConstantBoundsObservationText:
    def test_the_observation_section_reads_the_same_constant(self) -> None:
        assert (
            observation_rendering.OBSERVATION_TEXT_CHAR_LIMIT
            == OBSERVATION_TEXT_CHAR_LIMIT
        )

    def test_the_show_page_budget_is_derived_from_it(self) -> None:
        assert (
            SHOW_TEXT_WINDOW_CHARS
            == OBSERVATION_TEXT_CHAR_LIMIT - SHOW_LABEL_RESERVE_CHARS
        )
        assert SHOW_TEXT_WINDOW_CHARS > 0


class TestShowsDisplayInOrderWholeOrNotAtAll:
    def test_the_displayed_blocks_are_an_ordered_prefix_of_the_shows(self) -> None:
        text = _render(
            _stdout("s" * 1_000),
            _file_show(
                path="/w/a.log",
                text="A" * 20_000,
                offset=0,
                limit=20_000,
                total=30_000,
                next_offset=20_000,
            ),
            _file_show(
                path="/w/b.log",
                text="B" * 20_000,
                offset=0,
                limit=20_000,
                total=30_000,
                next_offset=20_000,
            ),
            _file_show(
                path="/w/c.log",
                text="C" * 5_000,
                offset=0,
                limit=5_000,
                total=5_000,
            ),
        )

        blocks = _blocks(text)
        assert blocks[1].startswith("[stdout]")
        assert blocks[2].startswith("[show] a.log offset 0-20000 of 30000\nAAA")
        assert "A" * 20_000 in blocks[2]
        omitted_b = read_omission(blocks[3])
        assert omitted_b is not None
        assert omitted_b.count == 20_000
        assert omitted_b.recovery is RecoveryKind.NEXT
        assert omitted_b.target == (
            "await show(path='/w/b.log', offset=0, limit=20000)"
        )
        omitted_c = read_omission(blocks[4])
        assert omitted_c is not None
        assert omitted_c.count == 5_000
        assert omitted_c.recovery is RecoveryKind.NEXT
        assert omitted_c.target == ("await show(path='/w/c.log', offset=0, limit=5000)")

    def test_no_displayed_block_is_a_head_cut_or_an_equal_share(self) -> None:
        bodies = ("A" * 20_000, "B" * 20_000, "C" * 5_000)
        text = _render(
            *(
                _file_show(
                    path=f"/w/{name}.log",
                    text=body,
                    offset=0,
                    limit=len(body),
                    total=len(body) + 10_000,
                    next_offset=len(body),
                )
                for name, body in zip("abc", bodies, strict=True)
            )
        )

        displayed = tuple(body for body in bodies if body in text)
        assert displayed == (bodies[0],)
        for body in bodies[1:]:
            assert body[:256] not in text

    def test_a_value_page_keeps_its_place_in_the_order(self) -> None:
        text = _render(
            _file_show(
                path="/w/a.log",
                text="first window",
                offset=0,
                limit=12,
                total=12,
            ),
            _value_show("value window", offset=0, limit=12, total=12),
            _file_show(
                path="/w/b.log",
                text="second window",
                offset=0,
                limit=13,
                total=13,
            ),
        )

        blocks = _blocks(text)
        assert blocks[1] == "[show] a.log offset 0-12 of 12\nfirst window"
        assert blocks[2] == "[show] offset 0-12 of 12\nvalue window"
        assert blocks[3] == "[show] b.log offset 0-13 of 13\nsecond window"


class TestEveryBlockNamesItsFileAndTheNextCall:
    def test_a_page_that_ends_early_states_the_rest_and_the_call(self) -> None:
        text = _render(
            _file_show(
                path="/w/big.log",
                text="window body",
                offset=0,
                limit=11,
                total=5_200,
                next_offset=11,
            )
        )

        block = _blocks(text)[1]
        assert block.startswith("[show] big.log offset 0-11 of 5200\nwindow body\n")
        trailer = read_omission(block.splitlines()[-1])
        assert trailer is not None
        assert trailer.count == 5_189
        assert trailer.recovery is RecoveryKind.NEXT
        assert trailer.target == ("await show(path='/w/big.log', offset=11, limit=11)")

    def test_a_page_that_holds_the_whole_file_has_no_trailer(self) -> None:
        text = _render(
            _file_show(
                path="/w/notes.txt",
                text="whole file",
                offset=0,
                limit=10,
                total=10,
            )
        )

        assert _blocks(text)[1] == "[show] notes.txt offset 0-10 of 10\nwhole file"

    def test_a_value_page_names_the_same_explicit_continuation(self) -> None:
        text = _render(
            _value_show(
                "body",
                offset=201,
                limit=4,
                total=5_200,
                next_offset=205,
            )
        )

        assert "[show] offset 201-205 of 5200" in text
        assert "await show(value, offset=205, limit=4)" in text


class TestTheLabelMatchesTheResultOfTheSameCall:
    def test_the_block_states_the_character_page_the_call_returned(self) -> None:
        source = "\n".join(f"line {index} " + "x" * 40 for index in range(1, 90_001))
        page = page_text(source)
        fact = FileShownFact(
            source_path="/w/big.log",
            resource_id="resource:shown",
            resource_path="/w/big.log",
            path="/w/big.log",
            filename="big.log",
            media_type="text/plain",
            sha256="0" * 64,
            page=1,
            page_count=1,
            text=page.text,
            offset=page.offset,
            limit=page.limit,
            total=page.total,
            truncated=page.truncated,
            next_offset=page.next_offset,
        )
        projection = FileShownPresentation()(
            Message.model_construct(
                meta=MessageMeta.model_construct(name=parse_message_name(FILE_SHOWN)),
                data=fact,
            ),
            AgentViewContext(),
        )
        text = _render(_message(str(FILE_SHOWN), dict(projection.data)))

        block = _blocks(text)[1]
        end = page.offset + len(page.text)
        assert block.startswith(f"[show] big.log offset 0-{end} of {page.total}\n")
        assert page.text in text
        trailer = read_omission(text.splitlines()[-1])
        assert trailer is not None
        assert page.next_offset is not None
        assert trailer.count == page.total - page.next_offset
        assert trailer.recovery is RecoveryKind.NEXT
        assert trailer.target == (
            f"await show(path='/w/big.log', offset={page.next_offset}, "
            f"limit={page.limit})"
        )
        assert page.truncated is True

    def test_the_page_and_observation_are_contiguous_without_a_marker(self) -> None:
        source = "0123456789" * 4
        page = page_text(source, offset=7, limit=13)
        text = _render(
            _value_show(
                page.text,
                offset=page.offset,
                limit=page.limit,
                total=page.total,
                next_offset=page.next_offset,
            )
        )

        assert page.text in text
        assert all(read_omission(line) is None for line in page.text.splitlines())
        trailer = read_omission(_blocks(text)[1].splitlines()[-1])
        assert trailer is not None
        assert trailer.recovery is RecoveryKind.NEXT


class TestTheReserveHoldsTheLongestFraming:
    def test_the_longest_framing_fits_the_reserve(self) -> None:
        path = "/" + "d" * 200 + "/" + "n" * 200 + ".log"
        rendered = _render(
            _file_show(
                path=path,
                text="",
                offset=999_999,
                limit=1_000_000,
                total=9_999_999,
                next_offset=1_000_000,
            ),
            step=999_999,
        )
        assert len(rendered) <= SHOW_LABEL_RESERVE_CHARS


@pytest.mark.parametrize("truncated", [True, False])
def test_each_show_guide_is_present_only_for_a_truncated_page(truncated: bool) -> None:
    source = "one\ntwo\nthird"
    page = page_text(source, limit=6 if truncated else len(source))
    file_fact = FileShownFact(
        source_path="/w/a.txt",
        resource_id="resource:shown",
        resource_path="/w/a.txt",
        path="/w/a.txt",
        filename="a.txt",
        media_type="text/plain",
        sha256="0" * 64,
        page=1,
        page_count=1,
        text=page.text,
        offset=page.offset,
        limit=page.limit,
        total=page.total,
        truncated=page.truncated,
        next_offset=page.next_offset,
    )
    value_fact = ObservationShownFact(
        text=page.text,
        offset=page.offset,
        limit=page.limit,
        total=page.total,
        truncated=page.truncated,
        next_offset=page.next_offset,
    )
    for name, fact, contributor in (
        (FILE_SHOWN, file_fact, file_shown_guide),
        (OBSERVATION_SHOWN, value_fact, observation_shown_guide),
    ):
        message = Message.model_construct(
            meta=MessageMeta.model_construct(name=name), data=fact
        )
        assert len(contributor(message, AgentViewContext())) == int(truncated)


def test_an_observation_keeps_its_shown_messages_guide() -> None:
    supplied = "the continuation contributed by this fixture"
    message = _file_show(
        path="/w/paged.txt", text="one\n", offset=0, limit=6, total=13, next_offset=4
    ).model_copy(update={"guide": (supplied,)})
    rendered = _render(message)
    assert rendered.splitlines().count(supplied) == 1
    assert "one\n" in rendered


def test_a_value_show_projects_only_the_recorded_character_range() -> None:
    source = "one\ntwo\nthird"
    fact = ObservationShownFact(
        text=source, offset=4, limit=6, total=len(source), truncated=True, next_offset=8
    )
    message = Message.model_construct(
        meta=MessageMeta.model_construct(name=OBSERVATION_SHOWN), data=fact
    )
    projection = ObservationShownPresentation()(message, AgentViewContext())
    assert projection.data["text"] == source[4:8]
