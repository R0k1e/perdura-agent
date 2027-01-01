"""An archived workspace becomes closed although a step of its close fails first."""

from __future__ import annotations

from itertools import pairwise
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticCode
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.infra.runtime import context_residency
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.telemetry.runtime_diagnostics import (
    RuntimeDiagnosticFileReader,
    resolve_runtime_diagnostic_file_path,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_DELAY_SECONDS = 0.5
# More than the visits that the commits of the archive itself cause.
_FAILURES = 6


@pytest.mark.parametrize(
    ("owner", "step"),
    [
        (ContextCloseCompletion, "begin_settlement"),
        (RuntimeDriverRegistry, "release_context"),
        (ContextCloseCompletion, "finalize"),
    ],
)
async def test_a_failing_close_is_finished_on_a_host_where_nothing_else_happens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: type, step: str
) -> None:
    attempts: list[float] = []
    real = getattr(owner, step)

    async def fails_at_first(self, *arguments, **options):
        attempts.append(anyio.current_time())
        if len(attempts) <= _FAILURES:
            raise TimeoutError("this step did not answer")
        return await real(self, *arguments, **options)

    monkeypatch.setattr(context_residency, "TRY_AGAIN_SECONDS", _DELAY_SECONDS)
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ("Built.",)):
        async with open_lane_host(root) as host:
            await personal_context_id(host)
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Habits"},
                headers=headers("create", "create"),
            )
            assert created.status_code == 200, created.text
            workspace_id = created.json()["context_id"]
            # It worked, so its drivers have something to release.
            await converse(host, workspace_id, "Build me a habit tracker.")
            lifecycle = await host.http.get(
                f"/api/v1/workspaces/{workspace_id}/lifecycle"
            )
            monkeypatch.setattr(owner, step, fails_at_first)
            archived = await host.http.post(
                f"/api/v1/workspaces/{workspace_id}:archive",
                json={"expected_revision": lifecycle.json()["revision"]},
                headers=headers("archive", "archive"),
            )
            assert archived.status_code == 200, archived.text

            await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace_id,
                predicate=lambda view: view.record.lifecycle is ContextLifecycle.CLOSED,
                what="the archived workspace closed",
            )
            assert len(attempts) > _FAILURES
            # The commits of the archive end, and from then on only the delay
            # brings the next attempt.
            assert (
                max(later - earlier for earlier, later in pairwise(attempts))
                >= _DELAY_SECONDS
            )
    store = RuntimeDiagnosticFileReader(resolve_runtime_diagnostic_file_path(root))
    recorded = [
        record
        for record in store.list_records(context_id=ContextId(workspace_id))
        if record.code is RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED
    ]
    assert len(recorded) == 1, recorded
