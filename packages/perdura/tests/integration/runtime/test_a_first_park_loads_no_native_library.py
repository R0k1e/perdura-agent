"""A park loads pyarrow and numpy only for a value that needs them.

The Host runs in a fresh spawned process, because ``sys.modules`` is
process-wide and this test process may already hold either library; each
sandbox is a fresh process of its own and reports from a later Step.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import sys
import traceback
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import run_outcome
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.package_cache import LocalDistributionWheels, install_wheels_and_wait_turn
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import create_agent_context

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_NATIVE_LIBRARIES = ("pyarrow", "numpy")

_WAKE_ON_A_TIMER = (
    "subscription = await events.subscribe(events.source.timer.after(1.0))"
)

_TURNS = (
    code_tool_turn(
        "Bind a string and a Handle, then wait.",
        f'note = "idle with a string and a Handle"\n{_WAKE_ON_A_TIMER}',
    ),
    "Waiting for the timer.",
    code_tool_turn(
        "Read what this sandbox loaded.",
        f"import sys\n{{name: name in sys.modules for name in {_NATIVE_LIBRARIES!r}}}",
    ),
    "Reported the imported modules.",
)
_FRAME_TURNS = (
    execute_python_turn(
        "Bind a DataFrame, then wait.",
        'import pandas\nframe = pandas.DataFrame({"a": [1, 2, 3]})\n'
        f"{_WAKE_ON_A_TIMER}",
    ),
    "Waiting for the timer.",
    execute_python_turn("Read the DataFrame back.", 'frame["a"].tolist()'),
    "Read the frame.",
)


def _host_reports(store_root: str, connection: Connection) -> None:
    async def run() -> dict[str, object]:
        async with open_lane_host(Path(store_root)) as host:
            created = await create_agent_context(host.sdk, "wait on a Handle")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=created.context_id,
                predicate=lambda snapshot: any(
                    note.text == "Reported the imported modules."
                    for note in snapshot.code_runs.notes
                ),
                what="the timer-woken inference to report native libraries",
            )
            assert [
                record.fire_count
                for record in state.events.subscriptions
                if record.fire_count
            ] == [1]
            parked = run_outcome(state)
            host_after_first_park = {
                name: name in sys.modules for name in _NATIVE_LIBRARIES
            }
        return {
            "outcome": "reported",
            "sandbox_after_first_park": parked.output,
            "host_after_first_park": host_after_first_park,
        }

    try:
        connection.send_bytes(json.dumps(asyncio.run(run())).encode("utf-8"))
    except BaseException:
        connection.send_bytes(
            json.dumps(
                {"outcome": "failed", "traceback": traceback.format_exc()}
            ).encode("utf-8")
        )
        raise
    finally:
        connection.close()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="This local no-frame turn interpolates only the fixed native-module name table into sys.modules observations; real installed-frame coverage is CI-owned.",
)
@pytest.mark.anyio
async def test_a_park_without_a_frame_loads_no_native_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, _TURNS) as inference:
        context = multiprocessing.get_context("spawn")
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(target=_host_reports, args=(str(store_root), sending))
        process.start()
        sending.close()
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS * 3):
                payload = await anyio.to_thread.run_sync(
                    receiving.recv_bytes, abandon_on_cancel=True
                )
        finally:
            await anyio.to_thread.run_sync(process.join, 30)
            if process.is_alive():
                process.kill()
            receiving.close()
        requests = inference.request_count

    reports = json.loads(payload)
    assert reports["outcome"] == "reported", reports.get("traceback")
    nothing_loaded = dict.fromkeys(_NATIVE_LIBRARIES, False)
    assert reports["sandbox_after_first_park"] == nothing_loaded
    assert reports["host_after_first_park"] == nothing_loaded
    assert requests == len(_TURNS)


@pytest.mark.environment_install
@pytest.mark.anyio
async def test_an_installed_frame_survives_its_park(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    local_distribution_wheels: LocalDistributionWheels,
) -> None:
    turns = (
        install_wheels_and_wait_turn(local_distribution_wheels.closure("pandas")),
        *_FRAME_TURNS,
    )
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with open_lane_host(store_root) as host:
            created = await create_agent_context(host.sdk, "wait with a DataFrame")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=created.context_id,
                predicate=lambda snapshot: any(
                    note.text == "Read the frame." for note in snapshot.code_runs.notes
                ),
                what="the timer-woken inference to read the frame",
            )
        assert inference.request_count == len(turns)

    assert run_outcome(state).output == [1, 2, 3]


pytestmark = pytest.mark.contract_family("runtime.host")
