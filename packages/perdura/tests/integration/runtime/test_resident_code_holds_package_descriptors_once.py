"""Resident CodeRun processes bound the Host's descriptors on each package.

Every resident CodeRun process pins the package roots and locks it may read.
The Host's descriptors on the package store do not grow with the number of
Contexts beyond the processes that stay resident, and go when these end.
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import anyio
import psutil
import pytest
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.kernel.config import ResidencyConfig
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = pytest.mark.anyio

_CONTEXTS = 20
# On Linux the source that outlives a code process holds each package file by an
# anchor and its route of its own: 7 descriptors on a lock with 2 processes and
# 35 with the 16 that stay resident.
_OWN_DESCRIPTORS = 2 if sys.platform == "linux" else 0


def _code_ran(state: ContextView) -> bool:
    """Its code settled; the process that ran it stays resident until idle."""

    return (
        len(state.code_runs) == 1
        and state.code_runs[0].settled_message_id is not None
        and state.active_inference is None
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


def _loaded_package_locks(held: Counter[str]) -> Counter[str]:
    """One lock for each package whose modules this process has loaded.

    The first use of a package loads them, and the process keeps that lock
    until it ends.
    """

    return Counter(
        path
        for path in set(held)
        if path.endswith(".lock") and PLUGIN_MODULE_LOADER.owns_file(path)
    )


async def _close_context(host: LaneHost, context_id: ContextId) -> None:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=str(context_id),
        predicate=lambda _: True,
        what="the Context revision",
    )
    archived = await host.sdk.workspaces.archive(
        SdkContextId(str(context_id)),
        PublicWorkspaceArchiveRequest(expected_revision=state.record.revision),
        wait_for_archived=True,
        idempotency_key=IdempotencyKey(f"archive-{context_id}"),
    )
    assert isinstance(archived, Success), archived


async def test_package_descriptors_are_bounded_by_the_resident_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packages = plugin_package_root_store_for_tests().root
    turns = (code_tool_turn("Start the job.", "started = True"), "The job ran.")
    async with scripted_inference(
        tmp_path / "instance", monkeypatch, turns * _CONTEXTS
    ):
        async with open_lane_host(tmp_path / "instance") as host:
            idle = _package_files(packages)
            loaded_before = _loaded_package_locks(idle)
            opened = [
                await _open_context_that_ran_code(host, index) for index in range(2)
            ]
            held_by_two = _package_files(packages)
            opened += [
                await _open_context_that_ran_code(host, index)
                for index in range(2, _CONTEXTS)
            ]
            held_by_twenty = _package_files(packages)
            for context_id in opened:
                await _close_context(host, context_id)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while (left := _package_files(packages) - idle) and (
                    left - (_loaded_package_locks(left) - loaded_before)
                ):
                    await anyio.sleep(0.05)
    # The resident processes do hold the packages they may read...
    assert held_by_two - idle
    # ...but the Contexts after them add no more than the resident ones hold.
    more_processes = ResidencyConfig().max_resident_tasks - 2
    added = held_by_twenty - held_by_two
    assert max(added.values(), default=0) <= _OWN_DESCRIPTORS * more_processes, added
