"""A Message commit costs the same in a short and in a long history."""

from __future__ import annotations

import statistics
import tomllib
from pathlib import Path
from time import perf_counter

import pytest
from helpers.aging_context import open_aging_context
from helpers.long_history import agent_post, maintained_history
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.primitive.identities import MessageId

pytestmark = pytest.mark.contract_family("runtime.storage")

SHORT = 100
LONG = 10_000
SAMPLES = 200


async def _median_commit_ms(root: Path, count: int) -> float:
    async with open_aging_context(root, initial_state=maintained_history(count)):
        pass
    elapsed: list[float] = []
    async with open_aging_context(root, reopen=True) as context:
        for index in range(SAMPLES):
            start = perf_counter()
            await context.ask(
                f"post-{index}",
                POST_MESSAGE,
                agent_post(MessageId(f"posted-{index}"), index),
            )
            elapsed.append((perf_counter() - start) * 1000)
    # The first commit loads the history partitions; the rest is the steady
    # cost of a post.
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
