"""A Host starts with work of the last one, and a row that work needs is damaged.

A real Host stops, or is killed, while a turn is queued or its code runs. Rows of
the Context are damaged before the next Host starts and repaired while it runs.
"""

from __future__ import annotations

import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.damaged_rows import damaged_rows
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.provider_stream_liveness import wait_for_provider_stop
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.bootstrap.context_inference import ContextCodeInferenceExecutor
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    CONFIGURATION,
    CONFIGURATION_PART,
    OPERATION,
    PLUGIN_BINDING,
    SECTION_ENTRY,
    SECTIONS,
    SETTINGS,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_WAITS = code_tool_turn(
    "Waiting.",
    """session = await shell.new_session()
job = session.spawn(["sleep", "600"])
await job""",
    title="Wait",
)


@pytest.fixture
def stated(monkeypatch: pytest.MonkeyPatch) -> list[RuntimeDiagnosticDraft]:
    """Every error the Host states."""

    errors: list[RuntimeDiagnosticDraft] = []
    publish = BindableRuntimeDiagnosticSink.publish

    def capture(
        sink: BindableRuntimeDiagnosticSink, diagnostic: RuntimeDiagnosticDraft
    ) -> None:
        if diagnostic.severity is RuntimeDiagnosticSeverity.ERROR:
            errors.append(diagnostic)
        publish(sink, diagnostic)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", capture)
    return errors


async def _stop_with_a_queued_turn(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    chosen: Callable[[LaneHost], Awaitable[str]] = permitted_workspace_context,
) -> str:
    """Stop a Host that admitted a turn and has not begun it."""

    held = anyio.Event()

    async def hold(*_args: object, **_options: object) -> None:
        held.set()
        await wait_for_provider_stop(float("inf"))
        raise RuntimeError("The Host stops")

    with monkeypatch.context() as patched:
        async with open_lane_host(root) as host:
            context = await chosen(host)
            await converse(host, context, "Hello")
            patched.setattr(ContextCodeInferenceExecutor, "__call__", hold)
            await post_directed_message(host, context, "Are you there?")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await held.wait()
    return context


async def _kill_while_code_runs(root: Path, inference: QueuedInferenceServer) -> str:
    """Leave the files of a Host as they are while the code of an Agent runs."""

    inference.answer_when("Wait for it", _WAITS)
    killed = root.with_name("killed")
    async with open_lane_host(root) as host:
        context = await permitted_workspace_context(host)
        await converse(host, context, "Hello")
        await post_directed_message(host, context, "Wait for it")
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=context,
            predicate=lambda state: bool(state.running_code and state.open_operations),
            what="the code to run",
        )
        await anyio.to_thread.run_sync(
            lambda: shutil.copytree(
                root, killed, ignore=shutil.ignore_patterns("*.sock", "*.lock")
            )
        )
    shutil.rmtree(root)
    killed.rename(root)
    return context


async def _waits_and_goes_on(
    root: Path,
    context: str,
    kind: str,
    inference: QueuedInferenceServer,
    stated: list[RuntimeDiagnosticDraft],
    *,
    until: anyio.Event | None = None,
    beside: Callable[[LaneHost], Awaitable[str]] | None = personal_context_id,
) -> None:
    """The Context ``beside`` it works meanwhile, unless every Agent needs the row."""

    asked = inference.request_count
    stated.clear()
    damage = damaged_rows(root, context, kind)
    await damage.__aenter__()
    async with open_lane_host(root) as host:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not stated:
                await anyio.sleep(0.05)
            if until is not None:
                await until.wait()
        shown = await host.http.get(f"/ui-api/v1/contexts/{context}/state")
        assert shown.status_code == 200, shown.text
        queued = await _phases(host, context)
        assert queued == [InferencePhase.SUCCEEDED, InferencePhase.QUEUED]
        assert inference.request_count == asked
        if beside is not None:
            await converse(host, await beside(host), "And you?")

        await damage.__aexit__(None, None, None)
        await post_directed_message(host, context, "Readable again?")
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=context,
            predicate=lambda state: (
                state.active_inference is None
                and not state.open_inputs
                and not state.open_code_runs
            ),
            what="everything that waited to be answered",
        )
        assert set(await _phases(host, context)) == {InferencePhase.SUCCEEDED}
    (error,) = stated
    assert error.context_id == context
    assert f"a stored record it needs is damaged ({kind} " in error.summary


async def _phases(host: LaneHost, context: str) -> list[InferencePhase]:
    runtime = host_server_state(host.app).services.runtime
    view = await view_context(runtime, context)
    return [item.lifecycle.phase for item in view.inferences if item.lifecycle]


@pytest.mark.parametrize(
    "kind",
    [CONFIGURATION, CONFIGURATION_PART, SETTINGS],
    ids=lambda kind: kind.name,
)
async def test_a_queued_turn_waits_until_the_row_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stated: list[RuntimeDiagnosticDraft],
    kind,
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 8) as inference:
        context = await _stop_with_a_queued_turn(root, monkeypatch)
        await _waits_and_goes_on(root, context, kind.name, inference, stated)


async def test_a_waiting_turn_of_personal_blocks_no_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stated: list[RuntimeDiagnosticDraft],
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 8) as inference:
        context = await _stop_with_a_queued_turn(root, monkeypatch, personal_context_id)
        await _waits_and_goes_on(
            root,
            context,
            CONFIGURATION.name,
            inference,
            stated,
            beside=permitted_workspace_context,
        )


async def test_a_damaged_plugin_binding_closes_no_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stated: list[RuntimeDiagnosticDraft],
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 8) as inference:
        context = await _stop_with_a_queued_turn(root, monkeypatch, personal_context_id)
        await _waits_and_goes_on(
            root, context, PLUGIN_BINDING.name, inference, stated, beside=None
        )


async def test_a_turn_whose_end_cannot_be_recorded_waits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stated: list[RuntimeDiagnosticDraft],
) -> None:
    root = tmp_path / "instance"
    refused = anyio.Event()
    waits = ContextConversationDispatcher.cannot_answer

    def cannot_answer(
        dispatcher: ContextConversationDispatcher,
        context_id: ContextId,
        error: ContextRuntimeUnavailableError,
    ) -> None:
        waits(dispatcher, context_id, error)
        refused.set()

    async with scripted_inference(root, monkeypatch, ["Noted."] * 8) as inference:
        context = await _stop_with_a_queued_turn(root, monkeypatch)
        monkeypatch.setattr(
            ContextConversationDispatcher, "cannot_answer", cannot_answer
        )
        await _waits_and_goes_on(
            root, context, SECTIONS.name, inference, stated, until=refused
        )


@pytest.mark.parametrize(
    "kind",
    [CODE_RUN_CLAIM, CODE_RUN, CODE_RUN_RECORD, OPERATION],
    ids=lambda kind: kind.name,
)
async def test_what_a_killed_host_left_running_is_settled_once_the_row_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stated: list[RuntimeDiagnosticDraft],
    kind,
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 8) as inference:
        context = await _kill_while_code_runs(root, inference)
        await _waits_and_goes_on(root, context, kind.name, inference, stated)


async def test_a_damaged_section_ends_neither_schedules_nor_file_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stated: list[RuntimeDiagnosticDraft],
) -> None:
    """The turn fails with the reason, and the next message takes its input along."""

    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 8) as inference:
        context = await _stop_with_a_queued_turn(root, monkeypatch)
        stated.clear()
        async with damaged_rows(root, context, SECTION_ENTRY.name):
            async with open_lane_host(root) as host:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not stated:
                        await anyio.sleep(0.05)
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda state: state.active_inference is None,
                    what="the turn to end",
                )
                assert await _phases(host, context) == [
                    InferencePhase.SUCCEEDED,
                    InferencePhase.FAILED,
                ]
        (error,) = stated
        assert f"({SECTION_ENTRY.name} " in error.summary
        async with open_lane_host(root) as host:
            await converse(host, context, "Readable again?")
            assert "Are you there?" in str(inference.received_payloads[-1])
