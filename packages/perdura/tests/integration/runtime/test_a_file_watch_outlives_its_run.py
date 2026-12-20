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
    execute_python_turn,
    scripted_inference,
)
from perdura.bootstrap import application_host
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.plugins")]

_WATCH = """from pathlib import Path
(Path(me.workspace) / "inbox").mkdir(exist_ok=True)
await events.subscribe(source=events.source.file.watch(["inbox/*.txt"]))
return"""
_EDITED = frozenset({"claude-code-provider", "litellm", "weixin"})


def _fires(state: ContextState) -> int:
    return sum(
        record.fire_count
        for record in state.events.subscriptions
        if str(record.subscription.origin) == "agent"
    )


def _is_idle(state: ContextState) -> bool:
    return bool(state.runs) and all(run.settled_at is not None for run in state.runs)


@pytest.mark.parametrize("asynchronous", [False, True], ids=["step", "native"])
async def test_a_watch_fires_after_its_run_and_a_release_with_other_builtins(
    asynchronous: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", raising=False)
    shipped = canonical_builtin_plugin_packages()
    edited = builtins_with_edited_source(tmp_path / "old", shipped, _EDITED)
    monkeypatch.setattr(
        application_host, "shipped_builtin_plugin_packages", lambda: edited
    )
    store = tmp_path / "instance"
    done = execute_python_turn("Done.", "return")
    async with scripted_inference(
        store, monkeypatch, (execute_python_turn("Watch.", _WATCH), done, done, done)
    ) as inference:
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
            await wait_for_context_state(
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
        monkeypatch.setattr(
            application_host, "shipped_builtin_plugin_packages", lambda: shipped
        )
        if asynchronous:
            monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
            inference.enqueue_response("Read.")
        async with open_lane_host(store) as host:
            (inbox / "order.txt").write_text("new")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: _fires(state) == 1 and _is_idle(state),
                what="the new file to reach the Agent",
            )
