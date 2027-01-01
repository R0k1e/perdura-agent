"""However much a Context has open, a prompt holds the message it answers."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.conversation_rows import post
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.code_run_state import InferenceAdmission, InferenceExecution
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.context_sections import ContextEntry
from perdura.kernel.context.work.commands import CREATE_WORK
from perdura.kernel.context.work.models import CreateWorkItem
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.execution.entry_room import entries_within
from perdura.kernel.execution.inference_prompt import (
    RenderedInference,
    render_inference_prompt,
)
from perdura.primitive.identities import MessageId, OccurredAt, WorkItemId

pytestmark = pytest.mark.anyio

# The room a model with 128,000 tokens and one with 32,000 has.
_WIDE, _NARROW = 353_280, 88_320
_ASKED = "What did I ask you last?"


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    lived = await open_lived_context(tmp_path / "context.db")
    try:
        yield lived
    finally:
        await lived.close()


async def _opens(context: LivedContext, count: int, chars: int, first: int = 0) -> None:
    for number in range(first, first + count):
        await context.happens(
            CREATE_WORK,
            CreateWorkItem(
                work_item_id=WorkItemId(f"w_{number}"),
                context_id=context.store.context_id,
                goal=f"Goal {number} ".ljust(chars, "g"),
                initial_refs=(),
                origin=WorkItemOrigin.AGENT,
                message_id=MessageId(f"opens-{number}"),
                occurred_at=OccurredAt(context.time),
            ),
        )


async def _prompt(
    context: LivedContext,
    admission: InferenceAdmission,
    budget: int | None,
    *,
    maintenance: bool = False,
) -> RenderedInference:
    return await context.store.read(
        lambda rows: render_inference_prompt(
            rows,
            InferenceExecution(
                admission=admission,
                configuration=kept_configuration(rows, admission.configuration_ref),
            ),
            admission.origin,
            budget_chars=budget,
            window_chars=budget,
            maintenance=maintenance,
        )
    )


def _text(rendered: RenderedInference) -> str:
    segments = rendered.snapshot.context_segments
    assert segments is not None
    return "\n\n".join(
        (
            rendered.snapshot.static_prompt_content,
            segments.agent,
            segments.standing,
            segments.history,
            *map(str, segments.tail),
            segments.volatile,
        )
    )


def _state(text: str) -> str:
    return text.split("[Current state]\n", 1)[1].split("\n\n[", 1)[0]


def _shown(text: str) -> dict[str, str]:
    return {
        entry.split("]", 1)[0]: entry.rstrip()
        for entry in _state(text).split("\n[")
        if entry.lstrip("[").startswith("work:")
    }


@pytest.mark.parametrize("budget", [_WIDE, _NARROW])
@pytest.mark.parametrize("count", [60, 300, 1000])
async def test_the_message_stands_beside_many_long_work_items(
    context: LivedContext, count: int, budget: int
) -> None:
    await _opens(context, count, 40_000)
    asked = await context.answers(await context.hears(_ASKED))
    text = _text(await _prompt(context, asked, budget))
    assert _ASKED in text
    assert len(text) <= budget
    assert len(_state(text)) <= budget // 2
    if count == 60:
        assert len(_shown(text)) == count
    else:
        left_out = count - len(_shown(text))
        assert left_out > 0
        assert f"# {left_out} entries ({left_out} work_item) omitted; " in text
        assert f"[work:w_{count - 1}]" in text


async def test_what_waits_for_the_agent_stays_before_other_open_facts(
    context: LivedContext,
) -> None:
    unread = [await context.hears(f"Unread {number}") for number in range(20)]
    await _opens(context, 1000, 1_000)
    asked = await context.answers(await context.hears(_ASKED))
    text = _text(await _prompt(context, asked, _NARROW))
    state = text.split("[Waiting]\n", 1)[1]
    assert all(f"[inbox:{message}]" in state for message in unread)
    assert "omitted" in text


async def test_a_message_longer_than_the_prompt_is_shown_shortened(
    context: LivedContext,
) -> None:
    long = f"{_ASKED} ".ljust(150_000, "m")
    message = MessageId("long")
    written = post(
        long,
        sender=dashboard_endpoint_id(context.store.context_id),
        at=context.time,
        message_id=message,
        channel_id=operator_channel_id(context.store.context_id),
    )
    await context.happens(POST_MESSAGE, written)
    asked = await context.answers(message)
    bounded = await _prompt(context, asked, _NARROW)
    assert (
        bounded.sending.whole_chars
        < (await _prompt(context, asked, None)).sending.whole_chars
    )
    text = _text(bounded)
    assert _ASKED in text and len(text) <= _NARROW
    assert f"await me.history(refs=[{str(message)!r}])" in text


async def test_maintenance_shows_a_page_of_the_tail_beside_many_work_items(
    context: LivedContext,
) -> None:
    await _opens(context, 300, 40_000)
    await context.hears(_ASKED)
    message = await context.hears("Tidy up")
    text = _text(
        await _prompt(
            context, await context.maintains(message), _NARROW, maintenance=True
        )
    )
    assert _ASKED in text and len(text) <= _NARROW


async def test_one_more_work_item_rewrites_no_other(context: LivedContext) -> None:
    rewritten = 0
    await _opens(context, 20, 40_000)
    asked = await context.answers(await context.hears(_ASKED))
    before = _shown(_text(await _prompt(context, asked, _WIDE)))
    for number in range(20, 40):
        await _opens(context, 1, 40_000, first=number)
        after = _shown(_text(await _prompt(context, asked, _WIDE)))
        rewritten += any(after[name] != entry for name, entry in before.items())
        before = after
    # From 20 items to 40 the size of a share is halved once.
    assert rewritten <= 1


async def test_a_prompt_with_room_for_everything_is_laid_out_as_without_a_limit(
    context: LivedContext,
) -> None:
    await context.hears("Unread")
    await _opens(context, 10, 200)
    asked = await context.answers(await context.hears(_ASKED))
    assert _text(await _prompt(context, asked, _WIDE)) == _text(
        await _prompt(context, asked, None)
    )


def test_a_long_entry_keeps_what_it_says_first_and_last() -> None:
    entry = ContextEntry(
        id="work:w_1", kind="work_item", text=f"Goal{'g' * 9_000}waiting for: Ada"
    )
    [shown] = entries_within((entry,), 5_000, place="me.context.state")
    assert shown.text.startswith("Goal") and shown.text.endswith("waiting for: Ada")
    assert "me.context.state" in shown.text
