"""What code shows is a fact of its Context and stays with the code that showed it."""

from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.plugin.file_shown import FileShownFact
from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunShown
from perdura.kernel.context.rows import CODE_RUN_RECORD, INPUT
from perdura.kernel.execution.file_shown_messages import (
    SHOW_FILE_SHOWN,
    PublishFileShown,
)
from perdura.kernel.execution.observation_shown_messages import (
    SHOW_OBSERVATION,
    PublishObservationShown,
)
from perdura.primitive.identities import MessageId, OccurredAt, OperationId, ResourceId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


async def _shows_a_value(
    context: LivedContext, call: OperationId, text: str, name: str
) -> None:
    await context.happens(
        SHOW_OBSERVATION,
        PublishObservationShown(
            fact=ObservationShownFact(
                operation_id=call,
                source_name=name,
                text=text,
                offset=0,
                limit=3,
                total=len(text),
                truncated=True,
                next_offset=3,
            ),
            message_id=MessageId(f"{name}:shown"),
            occurred_at=OccurredAt(context.time),
        ),
    )


async def _shown(context: LivedContext, code_run: str) -> tuple[CodeRunShown, ...]:
    record = await context.store.read(
        lambda rows: rows.get(CODE_RUN_RECORD, CodeRunId(code_run))
    )
    assert record is not None
    return record.shown


async def test_running_code_keeps_what_it_showed_in_order(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    inference = await context.answers(await context.hears("Show me the page."))
    claim = await context.runs("showing", inference)
    call = (await context.calls(claim, "file.show", {})).operation_id
    heard = await context.store.read(lambda rows: len(rows.all(INPUT)))

    await _shows_a_value(context, call, "abcdef", "letters")
    await context.happens(
        SHOW_FILE_SHOWN,
        PublishFileShown(
            fact=FileShownFact(
                operation_id=call,
                path="page.png",
                filename="page.png",
                media_type="image/png",
                sha256="0" * 64,
                source_path="page.png",
                resource_id=ResourceId("shown-page"),
                resource_path="/resources/shown-page",
                page=1,
                page_count=1,
            ),
            message_id=MessageId("page:shown"),
            occurred_at=OccurredAt(context.time),
        ),
    )

    value, page = await _shown(context, "showing")
    assert (value.shown, value.text, value.next_offset) == ("letters", "abc", 3)
    assert (page.shown, page.path) == ("page.png (image/png)", "page.png")
    assert page.media is not None and page.media.resource_id == "shown-page"
    # The code's own result brings it to the model; it is no input by itself.
    assert await context.store.read(lambda rows: len(rows.all(INPUT))) == heard
    await context.close()


async def test_code_that_ended_keeps_only_what_it_showed_before(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    inference = await context.answers(await context.hears("Show me."))
    claim = await context.runs("showing", inference)
    call = (await context.calls(claim, "show", {})).operation_id
    await _shows_a_value(context, call, "abcdef", "early")
    await context.ends(claim)

    await _shows_a_value(context, call, "ghijkl", "late")

    assert [item.shown for item in await _shown(context, "showing")] == ["early"]
    await context.close()
