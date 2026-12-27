"""An archived workspace becomes closed whatever its Agent's execution failed at.

Either a turn fails while the close ends it, or the execution failed for good
before the person archived the workspace.
"""

from __future__ import annotations

from functools import partialmethod
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticCode
from perdura.bootstrap.context_inference_facts import ContextInferenceFacts
from perdura.infra.inbox.scheduler import ContextLanes, ContextScheduler
from perdura.infra.runtime.context_observer_supervisor import ObserverRestartPolicy
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.telemetry.runtime_diagnostics import (
    RuntimeDiagnosticFileReader,
    resolve_runtime_diagnostic_file_path,
)
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.inference_admission import TerminateInference
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio


async def _workspace(host: LaneHost) -> ContextId:
    await personal_context_id(host)
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": "Habits"},
        headers=headers("create", "create"),
    )
    assert created.status_code == 200, created.text
    return ContextId(created.json()["context_id"])


async def _archive(host: LaneHost, workspace: ContextId) -> None:
    lifecycle = await host.http.get(f"/api/v1/workspaces/{workspace}/lifecycle")
    archived = await host.http.post(
        f"/api/v1/workspaces/{workspace}:archive",
        json={"expected_revision": lifecycle.json()["revision"]},
        headers=headers("archive", "archive"),
    )
    assert archived.status_code == 200, archived.text


async def _cancelled_with_its_workspace(host: LaneHost, workspace: ContextId) -> None:
    """The workspace closes, and the person's archive is what ended its turn."""

    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=workspace,
        predicate=lambda view: view.record.lifecycle is ContextLifecycle.CLOSED,
        what="the archived workspace closed",
    )
    (turn,) = state.inferences
    assert turn.lifecycle is not None
    assert turn.lifecycle.phase is InferencePhase.CANCELLED


def _execution_failures(root: Path, workspace: ContextId) -> int:
    store = RuntimeDiagnosticFileReader(resolve_runtime_diagnostic_file_path(root))
    return sum(
        record.code is RuntimeDiagnosticCode.CONTEXT_EXECUTION_FAILED
        for record in store.list_records(context_id=workspace)
    )


def _has_no_prompt(monkeypatch: pytest.MonkeyPatch, workspace: ContextId) -> None:
    gather = ContextInferenceFacts.__call__

    async def fails(self, context_id, *arguments, **options):
        if context_id == workspace:
            raise RuntimeError("the turn has no prompt")
        return await gather(self, context_id, *arguments, **options)

    monkeypatch.setattr(ContextInferenceFacts, "__call__", fails)


def _says_that_a_turn_failed(command: Command) -> bool:
    return (
        isinstance(command.data, TerminateInference)
        and command.data.phase is InferencePhase.FAILED
    )


async def test_a_close_that_ends_a_failing_turn_first_is_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The close ends the turn after the lane saw it fail and before it says so."""

    root = tmp_path / "instance"
    async with (
        scripted_inference(root, monkeypatch, ()),
        open_lane_host(root) as host,
    ):
        workspace = await _workspace(host)
        lanes_stop = anyio.Event()
        archived = False
        submit = ContextSupervisor.submit
        stop = ContextLanes.stop

        async def says_so_after_the_close(self, context_id, command, **options):
            nonlocal archived
            if context_id != workspace or not _says_that_a_turn_failed(command):
                return await submit(self, context_id, command, **options)
            # The refusal is on its way before the lane sees the turn ended.
            with anyio.CancelScope(shield=True):
                if not archived:
                    archived = True
                    await _archive(host, workspace)
                    await lanes_stop.wait()
                return await submit(self, context_id, command, **options)

        async def told(self, **options):
            if self.context_id == workspace:
                lanes_stop.set()
            await stop(self, **options)

        _has_no_prompt(monkeypatch, workspace)
        monkeypatch.setattr(ContextSupervisor, "submit", says_so_after_the_close)
        monkeypatch.setattr(ContextLanes, "stop", told)
        await post_directed_message(host, workspace, "Build me a habit tracker.")
        await _cancelled_with_its_workspace(host, workspace)
        assert archived
    assert _execution_failures(root, workspace) == 0


async def test_a_workspace_whose_execution_failed_for_good_is_archived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    monkeypatch.setattr(
        ContextScheduler,
        "__init__",
        partialmethod(
            ContextScheduler.__init__,
            restart_policy=ObserverRestartPolicy(
                attempts=0, first_delay_seconds=0.01, stable_seconds=300.0
            ),
        ),
    )
    async with (
        scripted_inference(root, monkeypatch, ()),
        open_lane_host(root) as host,
    ):
        workspace = await _workspace(host)
        submit = ContextSupervisor.submit

        async def cannot_say_so(self, context_id, command, **options):
            if context_id == workspace and _says_that_a_turn_failed(command):
                raise RuntimeError("the failure of the turn cannot be recorded")
            return await submit(self, context_id, command, **options)

        _has_no_prompt(monkeypatch, workspace)
        monkeypatch.setattr(ContextSupervisor, "submit", cannot_say_so)
        await post_directed_message(host, workspace, "Build me a habit tracker.")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not _execution_failures(root, workspace):
                await anyio.sleep(0.05)
        await _archive(host, workspace)
        await _cancelled_with_its_workspace(host, workspace)
    assert _execution_failures(root, workspace) == 1
