"""An Inference whose stored row is damaged stops nothing, and loses no message.

A real Host runs a Workspace; the model's turns are scripted. The row of one
Inference is damaged while the Host runs or between two Hosts: after the
Inference ended, or while the model still worked on its answer.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import AsyncExitStack
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    converse,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.damaged_rows import damaged_rows
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import (
    LaneHost,
    headers,
    open_lane_host,
    open_served_lane_host,
)
from helpers.queued_inference import (
    ProviderRefusal,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.rows import INFERENCE, INPUT
from perdura.primitive.identities import ContextId, MessageId

pytestmark = pytest.mark.anyio

_LOGS = "from pathlib import Path\nwith Path('log').open('a') as log: log.write('x')"
_REPLIES = """page = await me.dashboard.messages(limit=20)
request = next(row for row in page["messages"]
               if row["data"].get("text") == "Log it")
await me.get(request["message_id"]).reply("It is logged")"""
_LOST = "an earlier inference {} was lost"


class _Holds(QueuedInferenceServer):
    """Holds the first request its marked answers leave, until it is released."""

    def __init__(self) -> None:
        super().__init__(["Noted."] * 30)
        self.armed = False
        self.held = threading.Event()
        self.released = threading.Event()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        answer = super()._answer_outside_the_script(request)
        if answer is None and self.armed and "Log it" in json.dumps(request.payload):
            self.armed = False
            self.held.set()
            self.released.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return answer

    def asked_with(self, text: str) -> list[str]:
        return [
            asked
            for payload in self.received_payloads
            if text in (asked := json.dumps(payload))
        ]


@pytest.fixture
def warned() -> Iterator[list[str]]:
    said: list[str] = []
    sink = logger.add(said.append, level="WARNING", format="{message}")
    yield said
    logger.remove(sink)


async def _state(host: LaneHost, context_id: str, reached, what: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=reached,
        what=what,
    )


async def _rests(host: LaneHost, context_id: str) -> None:
    """Wait until the Context has committed nothing for a while."""

    subscription = host_server_state(host.app).services.runtime.subscribe(
        ContextId(context_id)
    )
    try:
        quiet = False
        while not quiet:
            # product-budget: a busy machine makes the case milder, never fail
            with anyio.move_on_after(1.0) as waited:
                await subscription.receive()
            quiet = waited.cancelled_caught
    finally:
        await subscription.aclose()


async def _named_on_the_pages(host: LaneHost, context_id: str, key: str) -> None:
    """Every page answers; the list of inferences and the attention page name it."""

    base = f"/ui-api/v1/contexts/{context_id}"
    for path in ("summary", "state", "receipts", "activity?filter=all", "code-runs"):
        page = await host.http.get(f"{base}/{path}")
        assert page.status_code == 200, (path, page.text)
    listed = await host.http.get(f"{base}/inferences")
    assert listed.status_code == 200, listed.text
    assert listed.json()["unreadable"] == [{"kind": INFERENCE.name, "key": key}]
    assert listed.json()["items"]
    detail = await host.http.get(f"{base}/inferences/{key}")
    assert detail.status_code == 503, detail.text
    assert key in detail.text
    page = await host.http.get(
        "/ui-api/v1/diagnostics/attention", params={"context_id": context_id}
    )
    assert page.status_code == 200, page.text
    waits = [group for group in page.json() if group["kind"] == "input_waits"]
    assert [group["subject"] for group in waits] == [key]


def _named_once_in_the_log(warned: list[str], key: str) -> None:
    assert len([said for said in warned if "is lost" in said and key in said]) == 1


def _reads(state: ContextView, message_id: str) -> bool:
    """Whether an Inference that reads took this message and ended well."""

    return any(
        admission.lifecycle is not None
        and admission.lifecycle.phase is InferencePhase.SUCCEEDED
        for admission in state.inferences_reading(MessageId(message_id))
    )


@pytest.mark.parametrize("restarted", [False, True], ids=("running", "restarted"))
async def test_an_ended_inference_that_is_damaged_stops_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warned: list[str], restarted: bool
) -> None:
    async with AsyncExitStack() as damage:
        inference = damage.enter_context(_Holds())
        await configure_local_provider(tmp_path, inference.port, monkeypatch)

        async def damaged(key: str) -> None:
            await damage.enter_async_context(
                damaged_rows(tmp_path, workspace, INFERENCE.name, keys=(key,))
            )

        async def goes_on(host: LaneHost, key: str) -> None:
            await converse(host, workspace, "Still there?")
            await _named_on_the_pages(host, workspace, key)
            (asked,) = inference.asked_with(_LOST.format(key))
            assert asked.count(_LOST.format(key)) == 1
            await converse(host, workspace, "And now?")
            _named_once_in_the_log(warned, key)

        async with open_lane_host(tmp_path) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            state = await _state(host, workspace, lambda _: True, "the Context")
            key = str(state.inferences[-1].origin.operation_id)
            if not restarted:
                await damaged(key)
                await goes_on(host, key)
        if restarted:
            await damaged(key)
            async with open_served_lane_host(tmp_path) as host:
                await goes_on(host, key)


@pytest.mark.parametrize("restarted", [False, True], ids=("running", "restarted"))
@pytest.mark.parametrize("did", ["nothing", "code", "reply"])
async def test_what_a_lost_inference_left_is_answered_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    warned: list[str],
    restarted: bool,
    did: str,
) -> None:
    async with AsyncExitStack() as damage:
        inference = damage.enter_context(_Holds())
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            if did != "nothing":
                code = _LOGS if did == "code" else f"{_LOGS}\n{_REPLIES}"
                inference.answer_when("Log it", code_tool_turn("Logging.", code))
            inference.armed = True
            message = await post_directed_message(host, workspace, "Log it")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.held.is_set():
                    await anyio.sleep(0.05)
            state = await _state(
                host, workspace, lambda state: not state.open_code_runs, "the code"
            )
            assert state.active_inference is not None
            key = str(state.active_inference.origin.operation_id)
            ran = [str(run.code_run_id) for run in state.code_runs]

            async def ends(host: LaneHost) -> None:
                if did == "reply":
                    await converse(host, workspace, "Anything else?")
                    state = await _state(host, workspace, lambda _: True, "the Context")
                    assert not state.inferences_reading(MessageId(message))
                    held = state.ask(lambda rows: rows.get(INPUT, message))
                    assert held is not None
                    assert held.ended
                else:
                    await _state(
                        host,
                        workspace,
                        lambda state: _reads(state, message),
                        "the message to be answered again",
                    )
                told = inference.asked_with(_LOST.format(key))
                assert told
                assert ("it ran no code" in told[0]) is (did == "nothing")
                for code_run_id in ran:
                    assert f"{code_run_id} (succeeded)" in told[0]
                state = await _state(host, workspace, lambda _: True, "the Context")
                assert len(state.code_runs) == len(ran)
                await _named_on_the_pages(host, workspace, key)
                _named_once_in_the_log(warned, key)

            if not restarted:
                # Nothing is left to commit that would start the next Inference.
                await _rests(host, workspace)
                await damage.enter_async_context(
                    damaged_rows(tmp_path, workspace, INFERENCE.name, keys=(key,))
                )
                inference.released.set()
                await ends(host)
        inference.released.set()
        if restarted:
            await damage.enter_async_context(
                damaged_rows(tmp_path, workspace, INFERENCE.name, keys=(key,))
            )
            async with open_served_lane_host(tmp_path) as host:
                await ends(host)


async def test_failed_work_whose_row_is_damaged_is_not_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = ProviderRefusal(400, {"error": {"message": "refused"}})
    async with AsyncExitStack() as damage:
        inference = damage.enter_context(_Holds())
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            inference.answer_when("Log it", refused)
            await converse(host, workspace, "Log it")
            state = await _state(host, workspace, lambda _: True, "the Context")
            key = str(state.inferences[-1].origin.operation_id)
            await damage.enter_async_context(
                damaged_rows(tmp_path, workspace, INFERENCE.name, keys=(key,))
            )
            now = await host.http.get(f"/api/v1/contexts/{workspace}/state")
            again = await host.http.post(
                f"/ui-api/v1/contexts/{workspace}:retry",
                json={"expected_revision": now.json()["control_revision"]},
                headers=headers("again", "again"),
            )
            assert again.status_code == 409, again.text
            assert "Write a new message instead" in again.text
            await converse(host, workspace, "Go on")
            assert inference.asked_with(_LOST.format(key))


async def test_a_paused_inference_whose_row_is_damaged_is_answered_after_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with AsyncExitStack() as damage:
        inference = damage.enter_context(_Holds())
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:

            async def controls(action: str) -> None:
                now = await host.http.get(f"/api/v1/contexts/{workspace}/state")
                done = await host.http.post(
                    f"/api/v1/contexts/{workspace}:{action}",
                    json={"expected_revision": now.json()["control_revision"]},
                    headers=headers(action, action),
                )
                assert done.is_success, done.text

            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            inference.armed = True
            message = await post_directed_message(host, workspace, "Log it")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not inference.held.is_set():
                    await anyio.sleep(0.05)
            await controls("pause")
            inference.released.set()
            state = await _state(
                host, workspace, lambda state: state.active_inference is None, "a pause"
            )
            key = str(state.inferences[-1].origin.operation_id)
            await damage.enter_async_context(
                damaged_rows(tmp_path, workspace, INFERENCE.name, keys=(key,))
            )
            await controls("resume")
            await _state(
                host,
                workspace,
                lambda state: _reads(state, message),
                "the message to be answered after the resume",
            )


_LOGS_WHEN_TOLD = f"""import asyncio
from pathlib import Path
Path('started').touch()
while not Path('finish').exists():
    await asyncio.sleep(0.05)
{_LOGS}"""


async def test_code_a_lost_inference_left_running_ends_and_its_end_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody knows what its request was allowed, so its end starts no work."""

    async with AsyncExitStack() as damage:
        inference = damage.enter_context(_Holds())
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            workspace = await permitted_workspace_context(host)
            await converse(host, workspace, "Hello")
            inference.answer_when(
                "Log it", code_tool_turn("Logging.", _LOGS_WHEN_TOLD, wait=120.0)
            )
            message = await post_directed_message(host, workspace, "Log it")
            state = await _state(
                host, workspace, lambda state: bool(state.running_code), "the code"
            )
            files = context_workspace_root(tmp_path, ContextId(workspace))
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not (files / "started").exists():
                    await anyio.sleep(0.02)
            assert state.active_inference is not None
            key = str(state.active_inference.origin.operation_id)
            (ran,) = state.code_runs
            await damage.enter_async_context(
                damaged_rows(tmp_path, workspace, INFERENCE.name, keys=(key,))
            )
            await converse(host, workspace, "Still there?")
            await _state(
                host, workspace, lambda state: _reads(state, message), "both answered"
            )
            (told, *_) = inference.asked_with(_LOST.format(key))
            assert f"{ran.code_run_id} (no recorded end)" in told
            (files / "finish").touch()
            state = await _state(
                host, workspace, lambda state: not state.open_code_runs, "the code"
            )
            (end,) = state.code_run_ends
            assert end.outcome is CodeRunOutcome.SUCCEEDED, end.traceback
            await converse(host, workspace, "And now?")
            assert inference.asked_with(f"starts no work: inference {key}")
            await _named_on_the_pages(host, workspace, key)
