"""Resident CodeRun processes share the Host's hold on each package.

Every resident CodeRun process pins the package roots and locks it may read,
but the Host's descriptors on the package store do not grow with the number of
Contexts that keep a process.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import psutil
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.state import ContextState
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.sandbox")]

_CONTEXTS = 20


def _code_ran(state: ContextState) -> bool:
    """Its code settled; the process that ran it stays resident until idle."""

    return (
        len(state.code_runs.records) == 1
        and state.code_runs.records[0].settled_message_id is not None
        and state.code_runs.active_inference() is None
    )


async def _open_context_that_ran_code(host: LaneHost, index: int) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Start the job.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(f"running-{index}"),
    )
    assert isinstance(created, Success), created
    context_id = ContextId(created.unwrap().context_id)
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=str(context_id),
        predicate=_code_ran,
        what="its code to run in a resident process",
    )
    return context_id


def _package_files(root: Path) -> Counter[str]:
    """The descriptors this process holds under the package store, by path."""

    packages = str(root.resolve())
    return Counter(
        item.path
        for item in psutil.Process().open_files()
        if item.path.startswith(packages)
    )


async def test_package_descriptors_stay_flat_in_contexts_running_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packages = plugin_package_root_store_for_tests().root
    turns = (code_tool_turn("Start the job.", "started = True"), "The job ran.")
    async with scripted_inference(
        tmp_path / "instance", monkeypatch, turns * _CONTEXTS
    ):
        async with open_lane_host(tmp_path / "instance") as host:
            idle = _package_files(packages)
            for index in range(2):
                await _open_context_that_ran_code(host, index)
            held_by_two = _package_files(packages)
            for index in range(2, _CONTEXTS):
                await _open_context_that_ran_code(host, index)
            held_by_twenty = _package_files(packages)
    # The resident processes do hold the packages they may read...
    assert held_by_two - idle
    # ...but eighteen more of them add no descriptor.
    assert held_by_twenty == held_by_two, held_by_twenty - held_by_two
