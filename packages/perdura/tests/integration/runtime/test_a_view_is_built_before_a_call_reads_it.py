"""A call that starts while a person stores a secret reads the view it selects.

A stored secret selects another Plugin view of its Context, and the call looks
that view up as it is dispatched. The test holds back every other builder, so
the call is the first to need the view.
"""

from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path

import anyio
import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    BoundVfsSyscallExecutor,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_WAITING_CALL = "communication.interaction_get"
_TAKE_A_SECRET = """given = await me.dashboard.request_secret(
    "Key of the door", body="It opens the archive.", fields=["DOOR_KEY"]
)
await me.dashboard.send("Given " + ", ".join(given["secret_refs"]))"""


async def test_a_call_builds_the_view_a_stored_secret_selects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatching: ContextVar[bool] = ContextVar("dispatching", default=False)
    reached, stored, dispatched = anyio.Event(), anyio.Event(), anyio.Event()
    built_by_the_call: list[bool] = []
    execute = BoundVfsSyscallExecutor.execute
    dispatch = VFSDispatcher.dispatch
    ensure = ContextPluginRuntime.ensure

    async def held_call(self, request, **options):
        if request.name != _WAITING_CALL or reached.is_set():
            return await execute(self, request, **options)
        reached.set()
        await stored.wait()
        token = dispatching.set(True)
        try:
            return await execute(self, request, **options)
        finally:
            dispatching.reset(token)
            dispatched.set()

    async def noted_dispatch(self, request, *arguments, **options):
        if dispatching.get():
            dispatched.set()
        return await dispatch(self, request, *arguments, **options)

    async def held_ensure(self, configuration):
        missing = self.materialized_runtime(configuration) is None
        if missing and reached.is_set() and not dispatched.is_set():
            # Asked for the new view: the secret is committed.
            stored.set()
            if dispatching.get():
                built_by_the_call.append(True)
            else:
                await dispatched.wait()
        await ensure(self, configuration)

    monkeypatch.setattr(BoundVfsSyscallExecutor, "execute", held_call)
    monkeypatch.setattr(VFSDispatcher, "dispatch", noted_dispatch)
    monkeypatch.setattr(ContextPluginRuntime, "ensure", held_ensure)

    store = tmp_path / "instance"
    with AgentScript() as script:
        await configure_local_provider(store, script.port, monkeypatch)
        async with open_lane_host(store) as host:
            person = Person(host)
            context = await person.personal()
            script.when("Ask for the key", _TAKE_A_SECRET)
            await person.write(context, "Ask for the key")
            [card] = await person.asked(context)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await reached.wait()
            await person.change(
                "POST",
                f"/ui-api/v1/contexts/{context}/channels/messages/respond-secret",
                {
                    "channel_id": card["channel"],
                    "reply_to_message_id": card["message_id"],
                    "scope": "context",
                    "answers": [{"field_key": "DOOR_KEY", "value": "violet-7731"}],
                },
            )
            stored.set()
            assert "DOOR_KEY" in await person.told(context, "Given ")
            await person.rests(context)
    assert built_by_the_call == [True]
