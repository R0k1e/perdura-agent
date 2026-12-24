"""A Channel says of each Message which Inferences it waited beside or was read by."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.channel_runtime import facts_after, said
from helpers.context_store import CONTEXT
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.app.channel_changes import changed_messages
from perdura.app.channel_views import message_views
from perdura.kernel.communication.channel_rows import message_row
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.rows import INFERENCE, INPUT
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.inbox.models import RunDelivery
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import LogPosition, MessageId, RunId

pytestmark = pytest.mark.contract_family("runtime.context")

_CHANNEL = operator_channel_id(CONTEXT)
_FAILURE = RunFailure(
    category=ErrorCategory.EXECUTION_FAILED,
    developer=DeveloperDiagnostic(summary="provider refused"),
    agent_sentence="provider refused",
    exit_code=1,
)


@asynccontextmanager
async def _opened(tmp_path: Path) -> AsyncIterator[LivedContext]:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        yield context
    finally:
        await context.close()


async def _reached(
    context: LivedContext, *names: str
) -> list[list[tuple[object, ...]]]:
    """Inference, phase, reader and failure of each delivery of these Messages."""

    views = await context.store.read(
        lambda rows: message_views(
            rows, tuple(message_row(rows, MessageId(name)) for name in names)
        )
    )
    return [
        [
            (
                item.inference_id,
                item.phase.value,
                item.read_by_inference_id,
                item.inference_failed,
            )
            for item in view.inference_inbox_deliveries
        ]
        for view in views
    ]


async def test_a_message_waits_beside_the_running_inference_until_the_next_takes_it(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as context:
        running = await context.answers(await context.hears("first"))
        a = running.origin.operation_id
        await context.hears("second")

        assert await _reached(context, "first", "second") == [
            [(a, "consumed", a, False)],
            [(a, "pending", None, False)],
        ]

        await context.concludes(running)
        b = (await context.answers(MessageId("second"))).origin.operation_id
        assert await _reached(context, "first", "second") == [
            [(a, "consumed", a, False)],
            [(a, "consumed", b, False), (b, "consumed", b, False)],
        ]


async def test_a_message_handed_on_after_a_failure_names_both_inferences(
    tmp_path: Path,
) -> None:
    async with _opened(tmp_path) as context:
        failed = await context.answers(await context.hears("first"))
        a = failed.origin.operation_id
        await context.fails(failed, _FAILURE)
        next_one = await context.answers(await context.hears("second"))
        b = next_one.origin.operation_id
        assert next_one.additional_input_ids == (MessageId("first"),)

        assert await _reached(context, "first", "second") == [
            [(a, "consumed", a, True), (b, "consumed", b, False)],
            [(b, "consumed", b, False)],
        ]


async def test_a_page_shows_each_message_as_it_is_shown_alone(tmp_path: Path) -> None:
    async with _opened(tmp_path) as context:
        expected = {}
        ahead = await context.hears("0")
        for turn in range(1, 26):
            running = await context.answers(ahead)
            inference = running.origin.operation_id
            expected.setdefault(str(ahead), []).append(
                (inference, "consumed", inference, False)
            )
            ahead = await context.hears(str(turn))
            reader = f"answers-{turn}"
            expected[str(ahead)] = [(inference, "consumed", reader, False)]
            await context.concludes(running)
        expected[str(ahead)] = [(inference, "pending", None, False)]
        quiet = await context.hears("quiet")
        expected[str(quiet)] = []

        names = tuple(expected)
        assert await _reached(context, *names) == list(expected.values())
        for name in names:
            assert await _reached(context, name) == [expected[name]]


@pytest.mark.parametrize("phase", list(RunInboxDeliveryPhase))
async def test_a_released_run_keeps_how_far_its_delivery_went(
    tmp_path: Path, phase: RunInboxDeliveryPhase
) -> None:
    async with _opened(tmp_path) as context:
        running = await context.answers(await context.hears("first"))
        await context.fails(running, _FAILURE)
        # As a release before native execution left them: one Run, one delivery.
        await context.store.step(
            lambda tx: tx.put(
                held.model_copy(
                    update={
                        "origin": held.origin.model_copy(
                            update={"run_id": RunId("run-0")}
                        )
                    }
                )
                if (held := tx.get(INFERENCE, running.origin.operation_id))
                else running,
                *(
                    entry.model_copy(
                        update={
                            "claimed_by": None,
                            "run_deliveries": (
                                RunDelivery(run_id=RunId("run-0"), phase=phase),
                            ),
                        }
                    )
                    for entry in tx.where(INPUT, "source", "first")
                ),
            )
        )

        assert await _reached(context, "first") == [
            [
                (
                    "run-0",
                    phase.value,
                    "run-0" if phase is RunInboxDeliveryPhase.CONSUMED else None,
                    True,
                )
            ]
        ]


async def test_a_fact_changes_only_the_messages_it_concerns(tmp_path: Path) -> None:
    async def changed_since(position: LogPosition) -> list[tuple[str, list[str]]]:
        facts = await facts_after(context, position)
        return [
            (
                str(fact.meta.name),
                [
                    message.message_id
                    for message in await context.store.read(
                        lambda rows, fact=fact: changed_messages(rows, _CHANNEL, fact)
                    )
                ],
            )
            for fact in facts
        ]

    async def position() -> LogPosition:
        return await context.store.read(lambda rows: rows.position)

    async with _opened(tmp_path) as context:
        first = await context.hears("first")
        await context.hears("unconcerned")
        before = await position()
        running = await context.answers(first)
        ((_name, admitted),) = await changed_since(before)
        assert admitted == ["first"]

        before = await position()
        await context.fails(running, _FAILURE)
        assert ["first"] in [changed for _name, changed in await changed_since(before)]

        before = await position()
        await said(context, "answer", reply_to=first)
        await said(context, "answer to the answer", reply_to="answer")
        assert [
            changed for _name, changed in await changed_since(before) if changed
        ] == [
            ["answer", "first"],
            ["answer to the answer", "first"],
        ]
