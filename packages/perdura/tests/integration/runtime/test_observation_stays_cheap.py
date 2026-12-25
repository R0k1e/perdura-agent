"""An hour of observing a busy Instance costs little processor time."""

from __future__ import annotations

import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import process_time

import pytest
from helpers.observed_instance import observe_100_contexts_for_an_hour

pytestmark = pytest.mark.contract_family("runtime.storage")


@pytest.mark.performance
@pytest.mark.anyio
async def test_an_hour_of_observing_100_contexts_costs_little_cpu(
    tmp_path: Path,
) -> None:
    # Every thread and any instrumentation of the process count as well, so
    # this is a figure of a machine that does nothing else. The work itself is
    # judged beside the sampler's own tests.
    spent = 0.0

    @contextmanager
    def observing() -> Iterator[None]:
        nonlocal spent
        started = process_time()
        yield
        spent += process_time() - started

    await observe_100_contexts_for_an_hour(tmp_path, observing)
    with (
        Path(__file__).resolve().parents[5]
        / "tools/perdura_development/config/budgets.toml"
    ).open("rb") as stream:
        limit = tomllib.load(stream)["host_observation"]["cpu_seconds_per_hour"]
    print(f"host_observation cpu_s={spent:.3f} limit_s={limit:.3f}")
    if spent > limit:
        raise AssertionError(
            "location=test_observation_stays_cheap cause=an hour of observing "
            f"100 Contexts took {spent:.3f} s of CPU; limit={limit:.3f} s"
        )
