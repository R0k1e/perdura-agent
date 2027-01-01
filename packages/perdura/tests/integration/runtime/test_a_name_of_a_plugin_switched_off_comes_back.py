"""What an Agent keeps of a Plugin in its namespace outlives the Plugin."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import (
    parked,
    wait_for_context_state,
    wait_for_parked,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from returns.result import Success

pytestmark = pytest.mark.anyio

_KEEPS = """
fetch = web.request
sources = ["https://example.com/a", web.request, "https://example.com/b"]
def load(url, by=web.request):
    return url, by
count = 41
await me.dashboard.send("kept")
"""
_LOOKS = """
import json as _json
def _seen(read):
    try:
        return repr(read())[:300]
    except BaseException as error:
        return f"{type(error).__name__}: {error}"
await me.dashboard.send("saw: " + _json.dumps({
    "count": _seen(lambda: count),
    "fetch": _seen(lambda: repr(fetch)),
    "sources": _seen(lambda: [s for s in sources if isinstance(s, str)]),
    "load": _seen(lambda: load("u")[0]),
    "called": _seen(lambda: fetch("https://example.com/a")),
}))
"""


def _turn(title: str, code: str) -> object:
    return execute_python_turn(title, code + return_expression())


async def _switch(host: LaneHost, context_id: ContextId, decision: str) -> None:
    path = f"/ui-api/v1/contexts/{context_id}/plugins"
    view = (await host.http.get(path)).json()
    body = {"expected_revision": view["revision"], "decision": decision}
    answered = await host.http.patch(
        f"{path}/tool-web/binding",
        json=body,
        headers=headers(decision, f"switch-{decision}"),
    )
    assert answered.status_code == 200, answered.text


async def _ask(host: LaneHost, context_id: ContextId, text: str) -> ContextView:
    server = host_server_state(host.app)
    before = len(
        (await view_context(server.services.runtime, context_id)).code_run_ends
    )
    await post_directed_message(host, str(context_id), text)
    return await wait_for_context_state(
        server,
        context_id=str(context_id),
        predicate=lambda state: len(state.code_run_ends) > before and parked(state),
        what=text,
    )


async def test_a_name_of_a_plugin_switched_off_comes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turns = (_turn("Keep.", _KEEPS), *(_turn(f"Look {n}.", _LOOKS) for n in range(3)))
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Keep a function.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("keep"),
            )
            assert isinstance(created, Success), created
            context_id = ContextId(created.unwrap().context_id)
            await wait_for_parked(
                host_server_state(host.app), context_id=str(context_id)
            )
            await _switch(host, context_id, "disable")
        seen = []
        for decision in (None, None, "release", None):
            async with open_lane_host(root) as host:
                if decision is not None:
                    await _switch(host, context_id, decision)
                    continue
                view = await _ask(host, context_id, f"Look {len(seen)}")
                said = [
                    message.content.text
                    for message in view.messages
                    if isinstance(message.content, TextMessageContent)
                    and message.content.text.startswith("saw: ")
                ]
                seen.append(
                    (
                        json.loads(said[-1].removeprefix("saw: ")),
                        view.code_run_ends[-1].context_notes,
                    )
                )

    (off, told), (still_off, told_again), (back, told_back) = seen
    sources = "['https://example.com/a', 'https://example.com/b']"
    for names in (off, still_off):
        assert names["count"] == "41"
        assert names["sources"] == sources
        assert names["load"] == "'u'"
        assert "web.request, not available now" in names["fetch"]
        assert names["called"].startswith(
            "RuntimeError: web.request is not available now."
        )
    assert told == (
        "web.request is not available now. It was saved in fetch, load, sources. "
        "The names are restored, and using web.request raises an error until it "
        "is available again.",
    )
    assert (told_again, told_back) == ((), ())
    assert back["sources"] == sources and back["load"] == "'u'"
    assert "not available" not in back["fetch"] + back["called"]
