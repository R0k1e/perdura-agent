"""Code the Host claimed but had not begun when it stopped ends with that stop.

Each case holds the Host between a ready sandbox and the first message to it,
and stops the Host there. The code never ran. The next start says so to the
Agent, for code an inference still awaits, for background code, and for what a
subscription runs, whose failures alone reach the Agent.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import (
    code_tool_turn,
    configure_local_provider,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.infra.inbox.scheduler import (
    CodeRunRuntimeFactory,
    ContextLanes,
    ExecuteCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    CodeRunSubmission,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.now import ContextNow

pytestmark = pytest.mark.anyio

_NOT_BEGUN = "The Host stopped before this code started"
_SAYS = "print('it ran')"
_SUBSCRIBE = """async def look(event):
    print('it ran')

await events.subscribe(
    source=events.source.timer.every(1), action=look, name="door"
)
await me.dashboard.send("Watching.")"""


class _Held:
    """Keeps claimed code from beginning until the Host stops its lanes.

    `first` holds the code that opens the process, else the one after it.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, first: bool) -> None:
        self.ready = anyio.Event()
        begin = ContextLanes.__init__

        async def hold() -> None:
            self.ready.set()
            await anyio.sleep_forever()

        async def held_current(_state: ContextNow) -> bool:
            await hold()
            return True

        def held(
            lanes: ContextLanes,
            *,
            code_runtime_factory: CodeRunRuntimeFactory,
            **options: Any,  # noqa: ANN401 - passed on unread to the lanes
        ) -> None:
            @asynccontextmanager
            async def opened(
                first_submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
            ) -> AsyncIterator[ExecuteCodeRun]:
                async with code_runtime_factory(
                    first_submission, file_policy=file_policy
                ) as execute:
                    if first:
                        await hold()
                    # Asked of later code once it is claimed and before it is sent.
                    monkeypatch.setattr(execute, "is_current", held_current)
                    yield execute

            begin(lanes, code_runtime_factory=opened, **options)

        monkeypatch.setattr(ContextLanes, "__init__", held)


@pytest.mark.parametrize("awaited", [True, False])
async def test_the_agent_reads_that_its_code_never_began(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, awaited: bool
) -> None:
    root = tmp_path / "instance"
    first = [code_tool_turn("Say it.", _SAYS, background=not awaited)]
    async with scripted_inference(
        root, monkeypatch, (*first, *(() if awaited else ("It runs.",)))
    ):
        with monkeypatch.context() as patched:
            held = _Held(patched, first=True)
            async with open_lane_host(root) as host:
                context = await personal_context_id(host)
                await post_directed_message(host, context, "Say it")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await held.ready.wait()
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda state: awaited or state.active_inference is None,
                    what="the inference to end or to wait for its code",
                )
    async with scripted_inference(root, monkeypatch, ("It never ran.",)) as inference:
        async with open_lane_host(root) as host:
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: inference.unserved_turns == 0
                and state.active_inference is None,
                what="the Agent to answer after the restart",
            )
            _assert_never_began(state)
            assert _NOT_BEGUN in json.dumps(inference.received_payloads[-1])


async def test_the_agent_reads_that_what_a_subscription_runs_never_began(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    # One failure would pause the subscription: the stop counts as none.
    write_runtime_overlay(root, {"execution": {"max_code_runs_without_progress": 1}})
    with AgentScript() as script:
        await configure_local_provider(root, script.port, monkeypatch)
        script.when("Watch the door", _SUBSCRIBE)
        with monkeypatch.context() as patched:
            held = _Held(patched, first=False)
            async with open_lane_host(root) as host:
                person = Person(host)
                context = await person.workspace("Archive")
                await person.write(context, "Watch the door")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await held.ready.wait()
        async with open_lane_host(root) as host:

            async def read() -> bool | None:
                return _NOT_BEGUN in script.asked() or None

            await Person(host).until(read, "the Agent to read of the firing")
            _assert_never_began(
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda _: True,
                    what="the Context",
                )
            )


def _assert_never_began(state: ContextView) -> None:
    (stopped,) = [
        end
        for end in state.code_run_ends
        if end.outcome is not CodeRunOutcome.SUCCEEDED
    ]
    assert stopped.outcome is CodeRunOutcome.INTERRUPTED
    assert stopped.detail.startswith(_NOT_BEGUN)
    assert stopped.stopped_by_host
    assert not stopped.progress_limited
    assert stopped.stdout_tail == ""
