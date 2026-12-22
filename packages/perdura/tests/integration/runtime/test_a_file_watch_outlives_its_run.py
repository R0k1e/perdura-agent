"""A file watch belongs to its Agent: it outlives its Run and the next release."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.builtin_plugins import builtins_with_edited_source
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from perdura.bootstrap import application_host
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]

_WATCH = """from pathlib import Path
(Path(me.workspace) / "inbox").mkdir(exist_ok=True)
await events.subscribe(source=events.source.file.watch(["inbox/*.txt"]))"""
_EDITED = frozenset({"claude-code-provider", "litellm", "weixin"})


def _watch(state: ContextState) -> EventSubscriptionRecord:
    (watch,) = (
        record
        for record in state.events.subscriptions
        if str(record.subscription.origin) == "agent"
    )
    return watch


def _is_idle(state: ContextState) -> bool:
    return bool(state.runs) and all(run.settled_at is not None for run in state.runs)


@pytest.mark.parametrize(
    "legacy_registration", [False, True], ids=["native", "legacy-upgrade"]
)
async def test_a_watch_fires_after_its_run_and_a_release_with_other_builtins(
    legacy_registration: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if legacy_registration:
        # Keep this historical record writer until P7-7 provides the stored
        # legacy fixture. The reopened Host always takes the native path.
        monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
        turns = (execute_python_turn("Watch.", _WATCH + "\nreturn"),)
    else:
        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        turns = (code_tool_turn("Watch.", _WATCH), "Watching.")
    shipped = canonical_builtin_plugin_packages()
    edited = builtins_with_edited_source(tmp_path / "old", shipped, _EDITED)
    monkeypatch.setattr(
        application_host, "shipped_builtin_plugin_packages", lambda: edited
    )
    store = tmp_path / "instance"
    async with scripted_inference(store, monkeypatch, turns) as inference:
        async with open_lane_host(store) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Watch the inbox",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("inbox"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            inbox = context_workspace_root(store, ContextId(context_id)) / "inbox"
            registered = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: inbox.is_dir()
                and any(
                    str(record.subscription.origin) == "agent"
                    for record in state.events.subscriptions
                )
                and _is_idle(state),
                what="the Agent to watch its inbox",
            )
            before = _watch(registered)
            assert before.fire_count == 0
        monkeypatch.setattr(
            application_host, "shipped_builtin_plugin_packages", lambda: shipped
        )
        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        inference.load(("Read.",))
        async with open_lane_host(store) as host:
            (inbox / "order.txt").write_text("new")
            woke = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: _watch(state).fire_count == 1
                and inference.unserved_turns == 0
                and _is_idle(state),
                what="the new file to reach the Agent",
            )
            after = _watch(woke)
            assert (
                after.subscription.subscription_id
                == before.subscription.subscription_id
            )
            assert after.subscription.source == before.subscription.source
            assert after.last_fired_message_id is not None
            assert (
                woke.runs[-1].invocation.wake_message_id == after.last_fired_message_id
            )
            assert inference.request_count == 1
