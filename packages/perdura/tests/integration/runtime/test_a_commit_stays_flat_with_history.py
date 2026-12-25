"""A Message commit costs the same in a short and in a long history."""

from __future__ import annotations

import statistics
import tomllib
from pathlib import Path
from time import perf_counter

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import AGENT, CONVERSATION, CONVERSATION_ROWS, post
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.primitive.identities import MessageId, OccurredAt

pytestmark = pytest.mark.contract_family("runtime.storage")

SHORT = 100
LONG = 10_000
SAMPLES = 200
TEXT = TextMessageContent(
    kind=MessageContentKind.TEXT,
    text="A message of ordinary length about the work at hand. " * 4,
)


def _earlier(count: int) -> tuple[PostedCommunicationMessage, ...]:
    return tuple(
        PostedCommunicationMessage(
            message_id=MessageId(f"earlier-{index}"),
            channel_id=CONVERSATION,
            sender_endpoint_id=AGENT,
            content=TEXT,
            attachments=(),
            reply_to=None,
            occurred_at=OccurredAt(10 + index),
            origin=None,
        )
        for index in range(count)
    )


async def _median_commit_ms(root: Path, count: int) -> float:
    root.mkdir()
    store = await open_context_store(
        root / "context.db",
        *CONVERSATION_ROWS,
        *_earlier(count),
        context_id=CONTEXT,
    )
    elapsed: list[float] = []
    try:
        for index in range(SAMPLES):
            command = post(
                f"posted-{index}",
                sender=AGENT,
                at=1_000_000 + index,
                content=TEXT,
            )
            start = perf_counter()
            await store.run(
                MESSAGE_COMMANDS, POST_MESSAGE, command, command_id=f"post-{index}"
            )
            elapsed.append((perf_counter() - start) * 1000)
    finally:
        await store.log.close()
    # The first commit warms the store; the rest is the steady cost of a post.
    return statistics.median(elapsed[1:])


@pytest.mark.performance
@pytest.mark.anyio
async def test_a_post_costs_the_same_in_a_long_history(tmp_path: Path) -> None:
    short = await _median_commit_ms(tmp_path / "short", SHORT)
    long = await _median_commit_ms(tmp_path / "long", LONG)
    with (
        Path(__file__).resolve().parents[5]
        / "tools/perdura_development/config/budgets.toml"
    ).open("rb") as stream:
        budget = tomllib.load(stream)["held_commit"]
    limit = short * budget["long_to_short_ratio"] + budget["allowance_ms"]
    print(f"held_commit short_ms={short:.3f} long_ms={long:.3f} limit_ms={limit:.3f}")
    if long > limit:
        raise AssertionError(
            "location=test_a_commit_stays_flat_with_history cause=a post into "
            f"{LONG} Messages took {long:.3f} ms against {short:.3f} ms into "
            f"{SHORT}; limit={limit:.3f} ms"
        )
