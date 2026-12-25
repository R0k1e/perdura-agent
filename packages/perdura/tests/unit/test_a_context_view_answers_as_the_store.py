"""The view the Host tests read holds one position and answers as the store did."""

from pathlib import Path
from typing import Any

import pytest
from helpers.context_store import CONTEXT
from helpers.context_view import ContextView
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CONTEXT_KINDS, OPERATION
from perdura.kernel.messaging.rows import RowKind, RowPage
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    ResourceId,
    ScheduleId,
    WorkItemId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


def _found(rows: ContextRows, kind: RowKind[Any]) -> object:
    """Every answer a kind gives: whole, by key, by lookup, and by page."""

    held = rows.all(kind)
    named = {value for row in held for value in kind.lookup_values(row)}
    return (
        held,
        [rows.get(kind, *kind.identity(row)) for row in held],
        [rows.number(kind, *kind.identity(row)) for row in held],
        {(name, value): rows.where(kind, name, value) for name, value in named},
        rows.page(kind, RowPage(limit=1, newest_first=True)),
        [
            rows.page(kind, RowPage(after=number, limit=1))
            for number, _row in rows.page(kind, RowPage())
        ],
        [
            rows.page(kind, RowPage(before=number, newest_first=True))
            for number, _row in rows.page(kind, RowPage())
        ],
    )


async def _worked(tmp_path: Path) -> LivedContext:
    context = await open_lived_context(tmp_path / "domain.db")
    first = await context.answers(await context.hears("Count the files."))
    claim = await context.runs("counting", first, code="len(files)")
    await context.returns(await context.calls(claim, "files.list", {}), ["a", "b"])
    await context.ends(claim, value_excerpt="2")
    await context.concludes(first, "Two.", turn=1)
    second = await context.answers(await context.hears("Count them again."))
    running = await context.runs("again", second, code="len(files)")
    await context.calls(running, "files.list", {})
    return context


async def _view(context: LivedContext) -> ContextView:
    return await context.read(CONTEXT, ContextView.of)


async def test_a_copy_finds_what_the_store_finds(tmp_path: Path) -> None:
    context = await _worked(tmp_path)
    view = await _view(context)

    def everything(rows: ContextRows) -> dict[str, object]:
        return {kind.name: _found(rows, kind) for kind in CONTEXT_KINDS}

    assert view.ask(everything) == await context.read(CONTEXT, everything)
    assert view.ask(lambda rows: rows.position) == view.position
    await context.close()


async def test_a_view_says_how_far_the_work_is(tmp_path: Path) -> None:
    context = await _worked(tmp_path)
    view = await _view(context)

    ended, running = view.inferences
    assert view.active_inference == running
    assert view.status is ContextExecutionStatus.WORKING
    assert [fact.phase for fact in view.inference_facts] == [
        RunPhase.SUCCEEDED,
        view.latest_phase,
    ]
    assert view.inferences_reading(ended.origin.input_message_id) == (ended,)
    (counted, counting) = view.code_runs
    address = InferenceAddress(str(ended.origin.operation_id))
    assert view.inference_at(address) == ended
    assert view.code_runs_of(address) == (counted,)
    assert [item.claim.code_run_id for item in view.code_run_ends] == [
        counted.code_run_id
    ]
    (open_code,) = view.open_code_runs
    (claim,) = view.running_code
    assert open_code.code_run_id == claim.code_run_id == counting.code_run_id
    assert view.running_code_run(claim.claim_id) == open_code
    assert view.waiting_code_runs == ()
    (listed, listing) = view.operations
    assert view.open_operations == (listing,)
    assert view.operations_of(claim.claim_id) == (listing,)
    assert view.find_operation(listed.operation_id) == listed
    assert view.inference_needing_attention is None
    assert view.request_waiting_on_the_person is None
    assert "Count them again." in view.recorded_text()
    await context.close()


async def test_what_a_test_read_does_not_change(tmp_path: Path) -> None:
    context = await _worked(tmp_path)
    before = await _view(context)
    assert await _view(context) == before
    await context.hears("One more thing.")
    after = await _view(context)

    assert (len(before.messages), len(after.messages)) == (2, 3)
    assert before != after
    assert before.position < after.position
    assert before.ask(lambda rows: rows.all(OPERATION)) == after.operations
    await context.close()


async def test_only_what_exists_is_named(tmp_path: Path) -> None:
    context = await _worked(tmp_path)
    view = await _view(context)
    assert view.find_message(view.messages[0].message_id) == view.messages[0]
    assert view.find_input(view.inputs[0].message_id) == view.inputs[0]
    with pytest.raises(LookupError):
        view.input(MessageId("nobody"))
    with pytest.raises(LookupError):
        view.work_item(WorkItemId("nobody"))
    with pytest.raises(LookupError):
        view.schedule(ScheduleId("nobody"))
    with pytest.raises(LookupError):
        view.resource(ResourceId("nobody"))
    with pytest.raises(KeyError):
        await context.read(ContextId("another"), ContextView.of)
    await context.close()
