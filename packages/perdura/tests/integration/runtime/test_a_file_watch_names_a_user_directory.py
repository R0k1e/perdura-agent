"""A file subscription watches a directory the user named outside the workspace.

An ordinary home directory is readable, so registering the watch stores no
filesystem rule and raises no approval card. The Agent names the directory
through a symbolic link; the subscription records where the link resolved,
before that registration is kept. A file moved into the directory while the
Host is down wakes the Agent when the Host is opened again, and a file created
there afterwards wakes it once more.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import FileEventSource
from perdura.contracts.dashboard.context_permissions import (
    DashboardContextPermissionsView,
)
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed file-watch subscription; the user-directory pattern is repr-quoted data and no process or installer is emitted.",
)
def _subscribe_and_park(pattern: str) -> tuple[object, ...]:
    return (
        code_tool_turn(
            "Watching the exports directory.",
            "exports = await events.subscribe(\n"
            f"    source=events.source.file.watch([{pattern!r}], changes=['created']),\n"
            ")",
        ),
        "Watching the exports directory.",
    )


_WAKE_REPORT_AND_RETURN = (
    "An export arrived; waiting for the next one.",
    code_tool_turn(
        "Another export arrived.",
        "(row,) = [r for r in await events.list_subscriptions() "
        "if r['origin'] == 'agent']\n"
        "report = {'directory': row['source']['directory'], "
        "'paths': row['source']['paths'], 'fire_count': row['fire_count']}\n"
        "report",
    ),
    "The export counts are recorded.",
)


def _subscription(snapshot: ContextState) -> FileEventSource | None:
    return next(
        (
            record.subscription.source
            for record in snapshot.events.subscriptions
            if isinstance(record.subscription.source, FileEventSource)
            and record.subscription.source.directory is not None
        ),
        None,
    )


def _fires(snapshot: ContextState) -> int:
    return next(
        (
            record.fire_count
            for record in snapshot.events.subscriptions
            if isinstance(record.subscription.source, FileEventSource)
            and record.subscription.source.directory is not None
        ),
        0,
    )


def _latest(snapshot: ContextState) -> InferenceAdmission:
    return max(snapshot.code_runs.admissions, key=lambda item: float(item.admitted_at))


def _parked(snapshot: ContextState) -> bool:
    return parked(snapshot) and inference_read_facts(snapshot)[-1].phase is (
        RunPhase.SUCCEEDED
    )


async def _settled(host: LaneHost, context_id: str) -> object:
    completed = await wait_for_store_completion(
        host.store_root, SDKContextIdentity(context_id)
    )
    assert isinstance(completed, Success), completed
    return completed.unwrap()


async def test_a_watched_user_directory_wakes_its_agent_across_a_host_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    home = tmp_path / "home"
    real = home / "volumes" / "inbox" / "exports"
    real.mkdir(parents=True)
    link = tmp_path / "linked-inbox"
    link.symlink_to(home / "volumes" / "inbox", target_is_directory=True)
    root = tmp_path / "instance"

    async with (
        scripted_inference(
            root, monkeypatch, _subscribe_and_park(f"{link}/exports/*.csv")
        ) as inference,
        open_lane_host(root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Analyse the export when it arrives",
                spec=ContextCreateSpec(
                    model_id="fake-model",
                    mcp_servers=(),
                ),
            ),
            idempotency_key=IdempotencyKey("user-directory-watch"),
        )
        assert isinstance(created, Success), created
        context_id = str(created.unwrap().context_id)
        state = host_server_state(host.app)
        registered = await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda snapshot: _parked(snapshot)
            and _subscription(snapshot) is not None,
            what="the Context to park on its directory subscription",
        )
        source = _subscription(registered)
        assert source is not None
        assert source.directory == str(real.resolve())
        assert source.paths == ("*.csv",)
        assert _fires(registered) == 0

    staged = tmp_path / "staged.csv"
    staged.write_text("id,total\n1,10\n", encoding="utf-8")
    os.rename(staged, real / "moved-in.csv")

    async with (
        scripted_inference(root, monkeypatch, _WAKE_REPORT_AND_RETURN) as inference,
        open_lane_host(root) as host,
    ):
        state = host_server_state(host.app)
        first_wake = await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda snapshot: _fires(snapshot) == 1
            and inference.unserved_turns == 2
            and _parked(snapshot),
            what="the file moved in while down to wake the Agent and park it again",
        )
        first_fire = next(
            record.last_fired_message_id
            for record in first_wake.events.subscriptions
            if isinstance(record.subscription.source, FileEventSource)
            and record.subscription.source.directory == str(real.resolve())
        )
        assert first_fire is not None
        assert _latest(first_wake).origin.input_message_id == first_fire
        (real / "created.csv").write_text("id,total\n2,20\n", encoding="utf-8")
        await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda snapshot: _fires(snapshot) == 2,
            what="the file created while the Host runs to fire the watch again",
        )
        second_wake = await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda snapshot: inference.unserved_turns == 0
            and parked(snapshot),
            what="the second wake's inference to finish",
        )
        second_fire = next(
            record.last_fired_message_id
            for record in second_wake.events.subscriptions
            if isinstance(record.subscription.source, FileEventSource)
            and record.subscription.source.directory == str(real.resolve())
        )
        assert second_fire is not None and second_fire != first_fire
        assert _latest(second_wake).origin.input_message_id == second_fire
        run = await _settled(host, context_id)
        attention = await host.http.get("/ui-api/v1/attention")
        permissions = await host.http.get(
            f"/ui-api/v1/contexts/{context_id}/permissions"
        )

    assert run.status is RunOutcomeStatus.RETURNED, run.error
    assert run.output == {
        "directory": str(real.resolve()),
        "paths": ["*.csv"],
        "fire_count": 2,
    }
    assert attention.status_code == 200, attention.text
    assert attention.json()["pending_requests"] == []
    assert permissions.status_code == 200, permissions.text
    # A filesystem rule is not watch authority. The resolved path above is
    # what the subscription recorded.
    held = DashboardContextPermissionsView.model_validate(
        permissions.json()
    ).local_permissions
    assert held.rules == ()
