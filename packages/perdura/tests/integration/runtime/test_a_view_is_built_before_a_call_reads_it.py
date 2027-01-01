"""A call that starts while a person stores a secret reads the view it selects.

A stored secret selects another Plugin view of its Context, and the call looks
that view up to find its driver. The test holds back every other builder, so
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
from perdura.infra.coderun.code_residency import ContextCodeEffects
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.runtime.context_residency import ContextResidencyCoordinator
from perdura.infra.runtime.gateway.im_adapter_coordinator import (
    ScopedIMRuntimeSupervisor,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher

pytestmark = pytest.mark.anyio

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
    execute = ContextCodeEffects.__call__
    dispatch = VFSDispatcher.dispatch
    ensure = ContextPluginRuntime.ensure
    reconcile = ContextResidencyCoordinator.reconcile
    open_transports = ScopedIMRuntimeSupervisor.open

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

    async def noted_ensure(self, configuration):
        missing = self.materialized_runtime(configuration) is None
        if missing and reached.is_set() and not dispatched.is_set():
            built_by_the_call.append(dispatching.get())
        await ensure(self, configuration)

    # The residency builds under the admission hold, which the call needs too.
    # It is kept from taking that, in a new pass and in one already under way.
    async def held_reconcile(self, due):
        if reached.is_set():
            await dispatched.wait()
        await reconcile(self, due)

    async def held_open(self, **options):
        if reached.is_set():
            await dispatched.wait()
        await open_transports(self, **options)

    monkeypatch.setattr(ContextCodeEffects, "__call__", held_call)
    monkeypatch.setattr(VFSDispatcher, "dispatch", noted_dispatch)
    monkeypatch.setattr(ContextPluginRuntime, "ensure", noted_ensure)
    monkeypatch.setattr(ContextResidencyCoordinator, "reconcile", held_reconcile)
    monkeypatch.setattr(ScopedIMRuntimeSupervisor, "open", held_open)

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
