"""web.download authority, plugin disablement, and goal-change survival on a slow origin.

Each test runs a real Host and real sandbox CodeRuns against a local
``StreamingOrigin`` that holds its response body after the first block until
released. Existing tests in ``test_work_outlives_the_code_that_started_it.py``
already pin code failure, code cancellation, process replacement, and Host
stop; these tests pin Web Plugin disablement (both in-flight survival and the
exact refusal words for a new call), network grant revocation, and instruction
changes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin, block_payload
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.host_ports import PreparedEffect
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.primitive.identities import ContextId, OperationId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_BLOCK_COUNT = 2
_BLOCK_SIZE = 65536
_TOTAL_SIZE = _BLOCK_COUNT * _BLOCK_SIZE
_DISABLED_REFUSAL = "Web download is outside the current tool availability"


async def _wait_state(
    host: LaneHost,
    context_id: str,
    predicate: Callable[[ContextView], bool],
    what: str,
) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=predicate,
        what=what,
    )


async def _wait_settled(
    host: LaneHost, context_id: str, count: int
) -> tuple[ContextView, CodeRunSettlement]:
    state = await _wait_state(
        host,
        context_id,
        lambda current: len(current.code_run_ends) >= count
        and not current.open_code_runs
        and all(fact.phase in SETTLED_PHASES for fact in current.inference_facts),
        f"CodeRun {count} to settle",
    )
    return state, state.code_run_ends[count - 1]


async def _create_workspace(host: LaneHost, instructions: str, key: str) -> str:
    created = await host.http.post(
        "/api/v1/contexts",
        headers=headers(key, key),
        json={
            "instructions": instructions,
            "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
        },
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


def _executing_download_id(state: ContextView) -> OperationId:
    matches = [
        op.operation_id
        for op in state.operations
        if str(op.request.name) == "web.download"
        and op.phase is OperationPhase.EXECUTING
    ]
    assert len(matches) == 1, matches
    return matches[0]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Interpolates a local loopback StreamingOrigin fixture URL into a fixed web.download call.",
)
def _start_download_code(url: str) -> str:
    return f"download = await web.download({url!r}).handle()\ntype(download).__name__"


def _download_files(root: Path, context_id: str) -> list[Path]:
    downloads_dir = context_shared_root(root, ContextId(context_id)) / "downloads"
    if not downloads_dir.exists():
        return []
    return sorted(path for path in downloads_dir.rglob("*") if path.is_file())


@asynccontextmanager
async def _pause_on_channel_send(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[anyio.Event, anyio.Event]]:
    paused = anyio.Event()
    release = anyio.Event()
    fired = False
    original_invoke = PreparedEffect.invoke

    async def gated_invoke(self: PreparedEffect, ctx: StepKernelCtx) -> object:
        nonlocal fired
        if not fired and str(ctx.request.name) == "communication.channel.send":
            fired = True
            paused.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await release.wait()
        return await original_invoke(self, ctx)

    monkeypatch.setattr(PreparedEffect, "invoke", gated_invoke)
    try:
        yield paused, release
    finally:
        release.set()


async def test_download_goes_on_when_web_plugin_is_disabled_and_new_download_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "download-disable-plugin"
    with StreamingOrigin() as origin:
        gated_url = origin.url(f"/gated?count={_BLOCK_COUNT}&size={_BLOCK_SIZE}")
        second_url = origin.url("/hello")
        code = (
            f"download = await web.download({gated_url!r}).handle()\n"
            "await me.dashboard.send('download-started')\n"
            "try:\n"
            f"    await web.download({second_url!r})\n"
            "    second = ('ok', '')\n"
            "except BaseException as exc:\n"
            "    second = (type(exc).__name__, str(exc))\n"
            "second"
        )
        async with (
            scripted_inference(
                root,
                monkeypatch,
                (
                    code_tool_turn(
                        "Start download, sync, then attempt a second download.", code
                    ),
                    "Done.",
                ),
            ),
            open_lane_host(root) as host,
            _pause_on_channel_send(monkeypatch) as (paused, release_send),
        ):
            context_id = await _create_workspace(
                host, "Download a file from the local origin.", "dl-disable-ws"
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await paused.wait()
                await anyio.to_thread.run_sync(
                    origin.first_block_written.wait,
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
            state = await _wait_state(
                host,
                context_id,
                lambda view: any(
                    str(op.request.name) == "web.download"
                    and op.phase is OperationPhase.EXECUTING
                    for op in view.operations
                ),
                "in-flight download operation to appear",
            )
            download_op_id = _executing_download_id(state)

            plugins_resp = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/plugins"
            )
            assert plugins_resp.status_code == 200, plugins_resp.text
            disabled = await host.http.patch(
                f"/ui-api/v1/contexts/{context_id}/plugins/tool-web/binding",
                json={
                    "expected_revision": plugins_resp.json()["revision"],
                    "decision": "disable",
                },
                headers={"Idempotency-Key": "disable-tool-web"},
            )
            assert disabled.status_code == 200, disabled.text

            origin.release.set()
            settled = await _wait_state(
                host,
                context_id,
                lambda view: view.operation(download_op_id).phase
                is OperationPhase.SETTLED,
                "in-flight download to succeed after tool-web is disabled",
            )
            assert (
                settled.operation(download_op_id).outcome is OperationOutcome.SUCCEEDED
            )
            files = _download_files(root, context_id)
            assert len(files) == 1, files
            assert files[0].read_bytes() == block_payload(_TOTAL_SIZE)

            release_send.set()
            after, first = await _wait_settled(host, context_id, 1)
            assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
            excerpt = first.value_excerpt or ""
            assert _DISABLED_REFUSAL in excerpt, excerpt
            assert "('ok'" not in excerpt, excerpt
            failed_new = [
                op
                for op in after.operations
                if str(op.request.name) == "web.download"
                and op.operation_id != download_op_id
                and op.outcome is OperationOutcome.FAILED
            ]
            assert failed_new
            assert _download_files(root, context_id) == files


async def test_download_stops_and_leaves_no_file_when_network_grant_is_revoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "download-revoke-network"
    with StreamingOrigin() as origin:
        gated_url = origin.url(f"/gated?count={_BLOCK_COUNT}&size={_BLOCK_SIZE}")
        async with (
            scripted_inference(
                root,
                monkeypatch,
                (
                    code_tool_turn(
                        "Start slow download.", _start_download_code(gated_url)
                    ),
                    "Started.",
                ),
            ),
            open_lane_host(root) as host,
        ):
            context_id = await _create_workspace(
                host, "Download a file from the local origin.", "dl-revoke-ws"
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await anyio.to_thread.run_sync(
                    origin.first_block_written.wait,
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
            state, first = await _wait_settled(host, context_id, 1)
            assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
            download_op_id = _executing_download_id(state)

            revoked = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"network": False, "approval": "never"}},
                headers={"Idempotency-Key": "revoke-network-for-download"},
            )
            assert revoked.status_code == 200, revoked.text
            origin.release.set()

            settled = await _wait_state(
                host,
                context_id,
                lambda view: view.operation(download_op_id).phase
                is OperationPhase.SETTLED,
                "download to fail after network grant is revoked",
            )
            assert settled.operation(download_op_id).outcome is OperationOutcome.FAILED
            assert _download_files(root, context_id) == []


async def test_download_goes_on_when_context_instructions_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "download-goal-change"
    with StreamingOrigin() as origin:
        gated_url = origin.url(f"/gated?count={_BLOCK_COUNT}&size={_BLOCK_SIZE}")
        async with (
            scripted_inference(
                root,
                monkeypatch,
                (
                    code_tool_turn(
                        "Start slow download.", _start_download_code(gated_url)
                    ),
                    "Started.",
                ),
            ) as inference,
            open_lane_host(root) as host,
        ):
            # An Agent that had ended is told of its new instructions.
            inference.answer_when("instructions_revision", "The download goes on.")
            context_id = await _create_workspace(
                host, "Initial workspace instructions.", "dl-goal-ws"
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await anyio.to_thread.run_sync(
                    origin.first_block_written.wait,
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
            state, first = await _wait_settled(host, context_id, 1)
            assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
            download_op_id = _executing_download_id(state)

            ctx_path = f"/ui-api/v1/contexts/{context_id}"
            current = await host.http.get(ctx_path)
            assert current.status_code == 200, current.text
            updated = await host.http.patch(
                ctx_path,
                json={
                    "expected_revision": current.json()["revision"],
                    "instructions": "Updated workspace instructions while download runs.",
                },
                headers={"Idempotency-Key": "update-instructions-during-download"},
            )
            assert updated.status_code == 200, updated.text

            origin.release.set()
            settled = await _wait_state(
                host,
                context_id,
                lambda view: view.operation(download_op_id).phase
                is OperationPhase.SETTLED,
                "download to succeed after Context instructions change",
            )
            assert (
                settled.operation(download_op_id).outcome is OperationOutcome.SUCCEEDED
            )
            files = _download_files(root, context_id)
            assert len(files) == 1, files
            assert files[0].read_bytes() == block_payload(_TOTAL_SIZE)
