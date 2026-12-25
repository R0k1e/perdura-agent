"""A Host start opens only the Workspaces that have something to do.

A first Host leaves five idle Workspaces, one of which has completed a task of
Personal, one with a timer and one with a task it has not finished. The next
start opens the last two. Reading opens none of the others: not the list
Personal's Agent sees, a page of the Dashboard, its settings or an event
stream. A message, a settings change and a delegation do.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import call_context, headers, open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from helpers.resident_contexts import (
    ObservedResidency,
    answer,
    resident,
    returned,
    until,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.context.rows import (
    DELEGATION,
    WORK_ITEM,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import ContextId, PrincipalId
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_IDLE = ("read", "told", "configured", "watched", "tasked")
_BUSY = ("timed", "working")
_OPEN = (
    "\n".join(
        f"{name}_ws = await workspace.open('Keep {name}')" for name in (*_IDLE, *_BUSY)
    )
    + "\nstarted = await working_ws.delegate('long-' + 'task')"
    + "\nended = await told_ws.delegate('early-' + 'task')"
)


async def test_each_source_reaches_a_workspace_a_host_start_left_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    residency = ObservedResidency(monkeypatch)
    with DelegatedWorkInference(
        execute_python_turn("Open them.", _OPEN),
        *("Noted.",) * 40,
        tasks={
            "long-task": "await item.update(progress='half ' + 'done')",
            "early-task": "await item.complete(result='done')",
            "short-task": "await item.complete(result='done')",
        },
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.answer_when(
            "start-the-timer",
            execute_python_turn(
                "Subscribe.",
                "ticks = await events.subscribe(source=events.source.timer.every(3600.0))",
            ),
        )
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            personal = ContextId(await personal_context_id(host))
            await answer(host, personal, "Open my ledgers")
            ids = {
                str(entry.intent.instructions).removeprefix("Keep "): (
                    entry.intent.context_id
                )
                for entry in server.services.runtime.state.contexts.entries
                if entry.intent.context_id != personal
            }
            assert set(ids) == {*_IDLE, *_BUSY}
            await answer(host, ids["timed"], "start-the-timer")
            await until(
                host,
                ids["working"],
                lambda rows: any(item.progress for item in rows.all(WORK_ITEM)),
                "the start of the long task",
            )
            await until(
                host,
                personal,
                lambda rows: any(item.outcome for item in rows.all(DELEGATION)),
                "the end of the early task",
            )
            for context_id in (*ids.values(), personal):
                await until(host, context_id, returned, "rest")

        residency.next_host()
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)

            def closed() -> set[str]:
                return {name for name in ids if not resident(host, ids[name])}

            await residency.started()
            assert closed() == set(_IDLE)
            # Its inference reads the list of its Workspaces.
            await answer(host, personal, "Still there?")
            settings = f"/ui-api/v1/contexts/{ids['configured']}/settings"
            for page in (
                "/ui-api/v1/contexts",
                f"/ui-api/v1/contexts/{ids['read']}",
                settings,
            ):
                read = await host.http.get(page)
                assert read.status_code == 200, read.text
            stream = await server.services.channels.open_projection_stream(
                context_id=ids["watched"],
                after_cursor=None,
                call_context=call_context("watch-idle").model_copy(
                    update={"principal_id": PrincipalId("operator")}
                ),
            )
            assert isinstance(stream, Success), stream
            events = stream.unwrap()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await anext(events)
                assert closed() == set(_IDLE)
                # The stream that was open hears the commit that opens it.
                await answer(host, ids["watched"], "Move on")
                await anext(events)
            await events.aclose()
            assert closed() == {"read", "told", "configured", "tasked"}

            await answer(host, ids["told"], "Hello")
            assert closed() == {"read", "configured", "tasked"}

            revision = (
                await server.services.runtime.current(ids["configured"])
            ).record.revision
            changed = await host.http.patch(
                f"/ui-api/v1/contexts/{ids['configured']}",
                json={"expected_revision": revision, "title": "Renamed"},
                headers=headers("rename", "rename"),
            )
            assert changed.status_code == 200, changed.text
            renamed = await server.services.runtime.current(ids["configured"])
            assert renamed.record.title == "Renamed"

            inference.answer_when(
                "hand-it-over",
                execute_python_turn(
                    "Delegate.",
                    f"assert me.get({str(ids['tasked'])!r}).state\n"
                    "short = await tasked_ws.delegate('short-' + 'task')",
                ),
            )
            await post_directed_message(host, str(personal), "hand-it-over")
            await until(
                host,
                personal,
                lambda rows: any(
                    item.receiver_context_id == ids["tasked"]
                    and item.outcome is not None
                    and item.outcome.phase is WorkPhase.COMPLETED
                    for item in rows.all(DELEGATION)
                ),
                "the end of the short task",
            )
            # Nothing ever reached the one that was only read.
            assert "read" in closed()
