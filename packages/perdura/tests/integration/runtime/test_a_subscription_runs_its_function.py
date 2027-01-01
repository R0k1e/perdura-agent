"""A subscription's action is an async function that runs as a CodeRun.

A real Host runs a Workspace on the CodeRun path; the model's turns are
scripted. The Workspace subscribes a timer, and the test fires the timer by
command. A function action runs as a subscription CodeRun whose success stays
quiet and whose failure wakes the model once; a subscription without an
action wakes the model with the event itself.
"""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.native_inference_inputs import native_current_inputs
from helpers.person_at_the_host import Person
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.execution.syscall import OperationAuthorizationState, OperationOutcome
from perdura.abi.plugin.events import FIRE_EVENT_TIMER, FireEventTimer
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.sandbox.shell import PersistentShell
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.permissions import current_allow_once
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import CommandId, ContextId, MessageId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

_TALLY = """async def tally(event):
    if event["fire_ordinal"] == 2:
        raise ValueError("the second tick has no ledger")
    return event["fire_ordinal"] * 10

await events.subscribe(
    events.source.timer.every(3600.0, max_fires=2),
    tally,
    name="Hourly tally",
)"""

_WAKE = """await events.subscribe(
    events.source.timer.every(3600.0, max_fires=1),
    name="Hourly check-in",
)"""


async def _open_workspace(host, key: str) -> tuple[ContextHostRuntime, ContextId]:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Keep the hourly ledger",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    runtime = host_server_state(host.app).services.runtime
    assert isinstance(runtime, ContextHostRuntime)
    return runtime, ContextId(str(created.unwrap().context_id))


async def _subscribed(host, context: ContextId) -> ContextView:
    opened = await wait_for_context_state(
        host_server_state(host.app),
        context_id=str(context),
        predicate=lambda state: bool(state.code_run_ends) and parked(state),
        what="the Workspace to subscribe its timer",
    )
    (registration,) = opened.code_run_ends
    assert registration.outcome is CodeRunOutcome.SUCCEEDED, (
        registration.detail,
        registration.traceback,
    )
    assert opened.waiting_timers
    return opened


async def _fire(
    runtime: ContextHostRuntime, context: ContextId, ordinal: int, *, name: str | None
) -> None:
    timers = (await view_context(runtime, context)).waiting_timers
    [timer] = [item for item in timers if item.subscription.name == name]
    assert timer.due_at is not None
    await runtime.commands.submit(
        context,
        Command(
            command_id=CommandId(f"fire-tick-{ordinal}"),
            name=FIRE_EVENT_TIMER,
            data=FireEventTimer(
                schedule_id=timer.schedule_id,
                fired_at=timer.due_at,
                event_message_id=MessageId(f"tick-{ordinal}-fired"),
            ),
        ),
        deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
    )


def _subscription_runs(state: ContextView, opened: ContextView):
    """The CodeRuns settled after the Workspace subscribed."""

    return state.code_run_ends[len(opened.code_run_ends) :]


async def _firings(host, context: ContextId) -> list[dict[str, object]]:
    response = await host.http.get(f"/ui-api/v1/contexts/{context}/events/activity")
    assert response.status_code == 200, response.text
    return response.json()


async def _requests_settle(inference: QueuedInferenceServer) -> int:
    assert await anyio.to_thread.run_sync(
        inference.all_scripted_responses_sent.wait,
        RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    await anyio.sleep(1)
    return inference.request_count


def _outside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    outside = home / ".ssh" / "report"
    outside.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    return outside


def _waiting_or_ended(view: ContextView) -> bool:
    return len(view.code_run_ends) > 1 or any(
        call.authorization is not None
        and call.authorization.state is OperationAuthorizationState.AWAITING
        for call in view.open_operations
    )


@pytest.mark.anyio
async def test_cancelling_one_firing_releases_all_four_access_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ExitStack() as stack:
        origins = [stack.enter_context(WireRecordingOrigin()) for _ in range(4)]
        urls = [origin.url("/get") for origin in origins]
        program = f"""import asyncio
async def check(event):
    return await asyncio.gather(*(web.request('GET', url) for url in {urls!r}))

await events.subscribe(events.source.timer.every(3600), check, name="Ledger", notify="never")"""
        async with (
            scripted_inference(
                tmp_path,
                monkeypatch,
                (execute_python_turn("Check", program), "Ready.", "Noted."),
            ),
            open_lane_host(tmp_path) as host,
        ):
            runtime, context = await _open_workspace(host, "four-accesses")
            opened = await _subscribed(host, context)
            response = await host.http.patch(
                "/ui-api/v1/settings/instance",
                headers=headers("network-off", "network-off"),
                json={"execution": {"network": False}},
            )
            assert response.status_code == 200, response.text
            await _fire(runtime, context, 1, name="Ledger")
            person = Person(host)
            cards = await person.asked(str(context), 4)
            waiting = await view_context(runtime, context)
            assert len(waiting.open_operations) == 4
            assert {
                identity
                for op in waiting.open_operations
                if op.authorization is not None
                for identity in op.authorization.request_message_ids
            } == {card["message_id"] for card in cards}
            (timer,) = waiting.waiting_timers
            await person.change(
                "POST",
                f"/ui-api/v1/contexts/{context}/events/{timer.subscription.subscription_id}/cancel",
            )
            ended = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=lambda view: not view.open_code_runs
                and not view.open_operations,
                what="all four access waits to end",
            )
            assert len(_subscription_runs(ended, opened)) == 1
            assert not await person.cards(str(context))
            assert all(
                ended.operation(operation.operation_id).outcome
                is not OperationOutcome.SUCCEEDED
                for operation in waiting.open_operations
            )
            assert not any(origin.requests_for("/get") for origin in origins)


@pytest.mark.anyio
@pytest.mark.parametrize("decision", ["approve", "deny", "cancel"])
async def test_a_firing_waits_for_the_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    outside = _outside(tmp_path, monkeypatch)
    outside.write_text("ledger")
    program = f"""async def check(event):
    try:
        return open({str(outside)!r}).read()
    except PermissionError:
        return "refused"

await events.subscribe(events.source.timer.every(60), check, name="Ledger", notify="never")"""
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (execute_python_turn("Check", program), "Ready.", "Noted.", "Noted."),
        ),
        open_lane_host(root) as host,
    ):
        runtime, context = await _open_workspace(host, "late-answer")
        opened = await _subscribed(host, context)
        person = Person(host)
        server = host_server_state(host.app)
        await _fire(runtime, context, 1, name="Ledger")
        first = await wait_for_context_state(
            server,
            context_id=str(context),
            predicate=_waiting_or_ended,
            what="the first call to wait or finish",
        )
        [card] = await person.asked(str(context))
        assert not _subscription_runs(first, opened)
        [call] = first.open_operations
        assert call.authorization is not None
        assert call.authorization.request_message_ids == (card["message_id"],)
        if decision != "cancel":
            for ordinal in range(2, 5):
                await _fire(runtime, context, ordinal, name="Ledger")
        waiting = await view_context(runtime, context)
        assert not _subscription_runs(waiting, opened)
        assert [item["message_id"] for item in await person.cards(str(context))] == [
            card["message_id"]
        ]
        [subscription] = waiting.waiting_timers
        assert subscription.hold is None
        if decision == "cancel":
            await person.change(
                "POST",
                f"/ui-api/v1/contexts/{context}/events/{subscription.subscription.subscription_id}/cancel",
            )
            ended = await wait_for_context_state(
                server,
                context_id=str(context),
                predicate=lambda view: not view.open_code_runs
                and not view.open_operations,
                what="the cancelled subscription to release its wait",
            )
            assert not await person.cards(str(context))
            assert (
                ended.operation(call.operation_id).outcome
                is not OperationOutcome.SUCCEEDED
            )
            return
        await person.approve(str(context), card, decision=decision)
        ended = await wait_for_context_state(
            server,
            context_id=str(context),
            predicate=lambda view: len(_subscription_runs(view, opened)) >= 2
            and not view.open_code_runs,
            what="the original and next firing to finish",
        )
        expected = "ledger" if decision == "approve" else "refused"
        assert all(
            run.value_excerpt == repr(expected)
            for run in _subscription_runs(ended, opened)
        )
        assert ended.operation(call.operation_id).outcome is (
            OperationOutcome.SUCCEEDED
            if decision == "approve"
            else OperationOutcome.FAILED
        )
        assert not await person.cards(str(context))
        assert ended.waiting_timers[0].hold is None


@pytest.mark.anyio
async def test_the_wait_survives_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = _outside(tmp_path, monkeypatch)
    program = f"""async def check(event):
    from pathlib import Path
    Path({str(outside)!r}).mkdir()

await events.subscribe(events.source.timer.every(3600), check, name="Ledger", notify="never")"""
    root = tmp_path / "instance"
    async with scripted_inference(
        root,
        monkeypatch,
        (execute_python_turn("Check", program), "Ready.", "Noted.", "Noted.", "Noted."),
    ):
        async with open_lane_host(root) as host:
            runtime, context = await _open_workspace(host, "restart-wait")
            await _subscribed(host, context)
            await _fire(runtime, context, 1, name="Ledger")
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=_waiting_or_ended,
                what="the directory call to wait or finish",
            )
            [card] = await Person(host).asked(str(context))
            assert not outside.exists()
        async with open_lane_host(root) as restarted:
            person = Person(restarted)
            assert [
                item["message_id"] for item in await person.cards(str(context))
            ] == [card["message_id"]]
            assert not outside.exists()
            [call] = waiting.open_operations
            assert (
                await view_context(
                    host_server_state(restarted.app).services.runtime, context
                )
            ).operation(call.operation_id).outcome is None
            await person.approve(str(context), card)
            ended = await wait_for_context_state(
                host_server_state(restarted.app),
                context_id=str(context),
                predicate=lambda view: view.operation(call.operation_id).outcome
                is not None,
                what="the original directory call to finish",
            )
            assert (
                ended.operation(call.operation_id).outcome is OperationOutcome.SUCCEEDED
            )
            assert outside.is_dir()
            assert not await person.cards(str(context))


def _refused_shell(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> tuple[list[str], list[bool]]:
    command = ["bash", "-c", "echo x >> /ledger/report; exit 0"]
    spawn = PersistentShell.spawn_with_env
    writes: list[bool] = []

    async def run(shell, argv, timeout, **kwargs):
        if list(argv) == command:
            allowed = any(
                item.target == "/ledger/report" for item in current_allow_once()
            )
            writes.append(allowed)
            argv = (
                ("true",)
                if allowed
                else (
                    "bash",
                    "-c",
                    f"echo 'bash: /ledger/report: Permission denied' >&2; exit {status}",
                )
            )
        return await spawn(shell, argv, timeout, **kwargs)

    monkeypatch.setattr(PersistentShell, "spawn_with_env", run)
    return command, writes


@pytest.mark.anyio
@pytest.mark.parametrize("decision", ["approve", "deny", "other-error"])
async def test_a_shell_refusal_counts_only_after_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    command, writes = _refused_shell(monkeypatch, 1)
    program = f"""async def check(event):
    try:
        await shell.spawn({command!r})
    except Exception:
        if {decision == "other-error"!r}:
            raise ValueError("the ledger is inconsistent")
        raise

await events.subscribe(events.source.timer.every(60), check, name="Ledger", notify="never")"""
    async with (
        scripted_inference(
            tmp_path,
            monkeypatch,
            (
                execute_python_turn("Check", program),
                "Ready.",
                "Noted.",
                "Noted.",
                "Noted.",
            ),
        ),
        open_lane_host(tmp_path) as host,
    ):
        runtime, context = await _open_workspace(host, "refused-write")
        opened = await _subscribed(host, context)
        person = Person(host)

        async def fire(ordinal: int) -> ContextView:
            await _fire(runtime, context, ordinal, name="Ledger")
            return await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=lambda view: len(_subscription_runs(view, opened)) == ordinal,
                what="the shell command to end",
            )

        for ordinal in range(1, 5):
            state = await fire(ordinal)
            end = _subscription_runs(state, opened)[-1]
            assert end.outcome is CodeRunOutcome.FAILED, end.detail
            response = await host.http.get(f"/ui-api/v1/contexts/{context}/events")
            (event,) = [row for row in response.json() if row["origin"] == "agent"]
            totals = event["command_summary"]
            assert (totals["attempts"], totals["skipped"], totals["status"]) == (
                ordinal,
                0,
                "failed",
            )
            if decision == "other-error":
                assert end.progress_limited == (ordinal == 3)
                if ordinal == 3:
                    return
            else:
                assert end.progress is None
                assert not end.progress_limited
        assert writes == [False] * 4
        [card] = await person.asked(str(context))
        await person.approve(str(context), card, decision=decision)
        if decision == "approve":
            state = await fire(5)
            assert (
                _subscription_runs(state, opened)[-1].outcome
                is CodeRunOutcome.SUCCEEDED
            )
            assert writes[-1]
        else:
            for ordinal in range(5, 8):
                state = await fire(ordinal)
                assert _subscription_runs(state, opened)[-1].progress_limited == (
                    ordinal == 7
                )
            assert not writes[-1]
        assert not await person.cards(str(context))


@pytest.mark.anyio
@pytest.mark.parametrize("access", ["shell", "file", "network"])
async def test_a_subscription_asks_once_for_its_own_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    outside = _outside(tmp_path, monkeypatch)
    outside.write_text("ledger")
    command, writes = _refused_shell(monkeypatch, 0)
    with WireRecordingOrigin() as origin:
        call = {
            "shell": f"await shell.spawn({command!r})",
            "file": f"open({str(outside)!r}).read()",
            "network": f"await web.request('GET', {origin.url('/get')!r})",
        }[access]
        program = f"""async def check(event):
    return {call}

await events.subscribe(events.source.timer.every(3600), check, name="Ledger", notify="never")
await events.subscribe(events.source.timer.every(14400), check, name="Other", notify="never")"""
        async with (
            scripted_inference(
                tmp_path / "instance",
                monkeypatch,
                (execute_python_turn("Check", program), "Ready.", "Noted.", "Noted."),
            ),
            open_lane_host(tmp_path / "instance") as host,
        ):
            runtime, context = await _open_workspace(host, "access-ledger")
            opened = await _subscribed(host, context)
            if access == "network":
                response = await host.http.patch(
                    "/ui-api/v1/settings/instance",
                    headers=headers("network-off", "network-off"),
                    json={"execution": {"network": False}},
                )
                assert response.status_code == 200, response.text
            person = Person(host)
            await _fire(runtime, context, 1, name="Ledger")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=lambda view: bool(_subscription_runs(view, opened))
                or any(
                    isinstance(message.content, InteractionRequestContent)
                    for message in view.messages
                ),
                what="the first firing to ask or end",
            )
            cards = [
                message.content
                for message in state.messages
                if isinstance(message.content, InteractionRequestContent)
            ]
            assert len(cards) == 1
            [card] = await person.asked(str(context))
            assert "Ledger" in str(card)
            await person.approve(str(context), card)
            assert cards[0].subscription_id == next(
                record.subscription.subscription_id
                for record in opened.subscriptions
                if record.subscription.name == "Ledger"
            ), cards[0]
            for ordinal in (1, 2):
                if ordinal == 2:
                    await _fire(runtime, context, ordinal, name="Ledger")
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(context),
                    predicate=lambda view, expected=ordinal: len(
                        _subscription_runs(view, opened)
                    )
                    == expected
                    or len(
                        [
                            m
                            for m in view.messages
                            if isinstance(m.content, InteractionRequestContent)
                        ]
                    )
                    > 1,
                    what="the approved firing to end without another card",
                )
                assert not await person.cards(str(context))
                assert (
                    _subscription_runs(state, opened)[-1].outcome
                    is CodeRunOutcome.SUCCEEDED
                ), state.code_run_ends[-1].detail
            if access == "shell":
                assert writes == [False, True]
            if access == "file":
                assert state.code_run_ends[-1].value_excerpt == repr("ledger")
            if access == "network":
                assert len(origin.requests_for("/get")) == 2
            await _fire(runtime, context, 3, name="Other")
            [other] = await person.asked(str(context))
            assert "Other" in str(other)
            await person.approve(str(context), other, decision="deny")


@pytest.mark.anyio
async def test_three_failed_firings_pause_a_new_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = """async def check(event):
    raise ValueError("No ledger")

await events.subscribe(events.source.timer.every(3600), check, notify="never")"""
    async with (
        scripted_inference(
            tmp_path, monkeypatch, (execute_python_turn("Check", program), "Ready.")
        ),
        open_lane_host(tmp_path) as host,
    ):
        runtime, context = await _open_workspace(host, "check-ledger")
        opened = await _subscribed(host, context)
        for ordinal in range(1, 4):
            await _fire(runtime, context, ordinal, name=None)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=lambda view, expected=ordinal: len(
                    _subscription_runs(view, opened)
                )
                == expected,
                what="the check to fail",
            )
            assert (
                _subscription_runs(state, opened)[-1].outcome is CodeRunOutcome.FAILED
            )
            response = await host.http.get(f"/ui-api/v1/contexts/{context}/events")
            [row] = [item for item in response.json() if item["origin"] == "agent"]
            assert row["status"] == ("paused" if ordinal == 3 else "active")


@pytest.mark.anyio
async def test_a_function_action_runs_quietly_and_its_failure_wakes_the_model_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn("Subscribe the hourly tally.", _TALLY),
            "The tally is subscribed.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            runtime, context = await _open_workspace(host, "hourly-tally")
            opened = await _subscribed(host, context)
            requests = await _requests_settle(inference)

            await _fire(runtime, context, 1, name="Hourly tally")
            first = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=lambda state: len(_subscription_runs(state, opened)) == 1,
                what="the first tick's subscription CodeRun to settle",
            )
            (succeeded,) = _subscription_runs(first, opened)
            assert succeeded.outcome is CodeRunOutcome.SUCCEEDED, succeeded.traceback
            assert succeeded.value_excerpt == "10"
            await anyio.sleep(1)
            assert inference.request_count == requests
            (firing,) = await _firings(host, context)
            assert firing["outcome"] == "succeeded"
            assert firing["execution"]["kind"] == "code"

            inference.enqueue_response("The second tick failed; I will look.")
            await _fire(runtime, context, 2, name="Hourly tally")
            second = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context),
                predicate=lambda state: len(_subscription_runs(state, opened)) == 2,
                what="the second tick's subscription CodeRun to settle",
            )
            failed = _subscription_runs(second, opened)[-1]
            assert failed.outcome is CodeRunOutcome.FAILED
            assert await _requests_settle(inference) == requests + 1
            assert "the second tick has no ledger" in str(
                inference.received_payloads[-1]["messages"]
            )
            settled = native_current_inputs(inference)[-1]
            assert settled["outcome"] == "failed"
            assert settled["subscription_ended"] is True
            assert [item["outcome"] for item in await _firings(host, context)] == [
                "failed",
                "succeeded",
            ]


@pytest.mark.anyio
async def test_a_subscription_without_an_action_wakes_the_model_with_the_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            execute_python_turn("Subscribe the hourly check-in.", _WAKE),
            "The check-in is subscribed.",
        ),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            runtime, context = await _open_workspace(host, "hourly-check-in")
            opened = await _subscribed(host, context)
            requests = await _requests_settle(inference)

            inference.enqueue_response("The hour passed.")
            await _fire(runtime, context, 1, name="Hourly check-in")
            assert await _requests_settle(inference) == requests + 1
            woken = str(inference.received_payloads[-1]["messages"])
            assert '"fire_ordinal": 1' in woken
            assert '"subscription_ended": true' in woken
            assert not _subscription_runs(await view_context(runtime, context), opened)
            (firing,) = await _firings(host, context)
            assert firing["execution"]["kind"] == "wake"
