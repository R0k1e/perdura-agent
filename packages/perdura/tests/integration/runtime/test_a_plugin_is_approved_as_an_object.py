"""One canonical binding decision covers a frozen install-and-enable intent.

Missing authority holds the original call before its effects. Answering lets
that call continue. An approval for the task covers later versions only in that
Context's goal; another Context still asks.
"""

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.plugins")

_NAME, _VERSION, _LATER = "ledger", "0.1.0", "0.2.0"
_REFUSED = """except OperationFailure as failure:
    assert failure.error.code == "object_permission_required", failure
    assert failure.error.details["pending_approvals"], failure
else:
    raise AssertionError("The missing canonical permission did not refuse its call")
None"""


async def _held(host: LaneHost, context_id: str) -> ContextState:
    def held(snapshot: ContextState) -> bool:
        assert not snapshot.code_runs.settled, snapshot.code_runs.settled
        return len(snapshot.code_runs.running) == 1 and any(
            message.content.kind.value == "interaction_request"
            for message in snapshot.communication.all_messages()
        )

    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=held,
        what="the explicit Plugin call held its CodeRun for the approval",
    )


async def _settled(
    host: LaneHost, context_id: str, inference: QueuedInferenceServer
) -> ContextState:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: inference.unserved_turns == 0 and parked(snapshot),
        what="the approved Plugin work completed its goal",
    )
    assert run_outcome(state).status is RunOutcomeStatus.RETURNED, run_outcome(state)
    assert all(
        settled.outcome is CodeRunOutcome.SUCCEEDED
        for settled in state.code_runs.settled
    ), state.code_runs.settled
    return state


async def _workspace(host: LaneHost, goal: str, key: str) -> str:
    created = await host.http.post(
        "/api/v1/contexts",
        headers=headers(key, key),
        json={
            "instructions": goal,
            "spec": {
                "model_id": SCRIPTED_MODEL_ID,
                "mcp_servers": [],
            },
        },
    )
    assert created.status_code == 200, created.text
    return str(created.json()["context_id"])


async def _approvals(host: LaneHost, context_id: str) -> list[dict[str, object]]:
    history = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/channels/{operator_channel_id(ContextId(context_id))}/messages"
    )
    assert history.status_code == 200, history.text
    return [
        row
        for row in history.json()["messages"]
        if row["data"].get("kind") == "interaction_request"
        and row["data"]["request"]["intent"] == "approval"
    ]


def _requirements(card):
    return [
        requirement
        for permission in card["data"]["request"]["permissions"]
        for requirement in permission["requirements"]
    ]


async def _answer(host, context_id, card, key):
    response = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/messages/respond",
        json={
            "channel_id": str(operator_channel_id(ContextId(context_id))),
            "reply_to_message_id": card["message_id"],
            "response": {"intent": "approval", "decision": "for_task"},
        },
        headers=headers(key, key),
    )
    assert response.status_code == 200, response.text


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The Agent turns use the prepared sandbox to scaffold temporary dependency-free ledger source, admit its canonical bytes to the Catalog, and enable exact Context bindings. The later draft changes only its version; no turn acquires an interpreter, runs a package manager, or installs environment dependencies.",
)
async def test_binding_approval_continues_the_same_install_and_covers_only_its_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "plugin-object"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            inference.enqueue_response(
                execute_python_turn(
                    "Draft the ledger package and observe its missing binding permission before installation.",
                    f"""from pathlib import Path
draft = await workspace.plugins.dev.new({_NAME!r}, {_VERSION!r})
(Path(me.agentdir) / "draft-path.txt").write_text(draft["path"], encoding="utf-8")
installed = await workspace.plugins.install(draft["path"])
assert installed["name"] == {_NAME!r}""",
                )
            )
            books = await _workspace(host, "Make me a small bookkeeping app.", "books")
            first = await _held(host, books)
            [binding_card] = await _approvals(host, books)
            [binding_requirement] = _requirements(binding_card)
            assert binding_requirement == {
                "object": {
                    "kind": "plugin_binding",
                    "instance_id": str(LOCAL_INSTANCE_ID),
                    "context_id": books,
                    "package_name": _NAME,
                },
                "level": "read_write",
            }
            [permission] = binding_card["data"]["request"]["permissions"]
            facts = permission["plugin"]
            assert (facts["action"], facts["version"], facts["source"]) == (
                "install",
                _VERSION,
                "workspace",
            )
            assert facts["display_name"] == "Ledger"
            assert facts["description"]
            assert facts["content_digest"]
            failed_installs = [
                operation
                for operation in first.operations.operations
                if str(operation.request.name) == PluginOperation.INSTALL.value
            ]
            assert len(failed_installs) == 1
            assert failed_installs[0].error is None
            assert first.code_runs.running
            catalog = await host.http.get("/ui-api/v1/plugins/catalog")
            assert catalog.status_code == 200, catalog.text
            assert all(
                package["name"] != _NAME for package in catalog.json()["packages"]
            )

            inference.enqueue_response(
                execute_python_turn(
                    "Explicitly install and enable the approved package, then reuse its binding authority for a later version.",
                    f"""from pathlib import Path
import json
path = (Path(me.agentdir) / "draft-path.txt").read_text(encoding="utf-8")
installed = await workspace.plugins.install(path)
assert (installed["name"], installed["version"]) == ({_NAME!r}, {_VERSION!r}), installed
plugins = (await me.capabilities())["plugins"]
assert [(item["name"], item["version"]) for item in plugins if item["name"] == {_NAME!r}] == [({_NAME!r}, {_VERSION!r})], plugins
again = await workspace.plugins.install(path)
assert again["status"] == "already_installed", again
later = Path(me.agentdir) / "ledger-next"
for source in Path(path).rglob("*"):
    if source.is_file():
        target = later / source.relative_to(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        content = source.read_bytes()
        if source.name == "plugin.json" and source.parent == Path(path):
            manifest = json.loads(content)
            manifest["version"] = {_LATER!r}
            content = json.dumps(manifest).encode()
        target.write_bytes(content)
upgraded = await workspace.plugins.install(str(later))
assert upgraded["version"] == {_LATER!r}, upgraded
plugins = (await me.capabilities())["plugins"]
assert [(item["name"], item["version"]) for item in plugins if item["name"] == {_NAME!r}] == [({_NAME!r}, {_LATER!r})], plugins""",
                )
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Finish the completed scenario stage.",
                    "True  # perdura-test: report returned",
                )
            )
            await _answer(host, books, binding_card, "approve-binding")
            await _settled(host, books, inference)
            assert len(await _approvals(host, books)) == 1

            inference.enqueue_response(
                execute_python_turn(
                    "Request a binding in a different Context.",
                    f"""await workspace.plugins.enable({_NAME!r}, {_LATER!r})
True  # perdura-test: report returned""",
                )
            )
            travel = await _workspace(host, "Track travel spending.", "travel")
            await _held(host, travel)
            [elsewhere] = await _approvals(host, travel)
            [requirement] = _requirements(elsewhere)
            assert requirement["object"] == {
                "kind": "plugin_binding",
                "instance_id": str(LOCAL_INSTANCE_ID),
                "context_id": travel,
                "package_name": _NAME,
            }
