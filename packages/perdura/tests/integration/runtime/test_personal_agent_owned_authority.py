"""Owned defaults and approval breadth through real Agent and HTTP boundaries."""

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import FilesystemNamespace

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


@pytest.fixture
def ungranted_host_files() -> Iterator[Path]:
    """Ordinary Host files outside every Task write root, read without a grant.

    `/tmp` is a Task write root by design, and the test gate's scratch root
    may lie under it, so `tmp_path` cannot hold them. A Linux Task mounts a
    private `/tmp` and `/dev/shm`, so a Host file there is absent from its
    view; `/var/tmp` is an ordinary Host directory on both platforms.
    """
    with tempfile.TemporaryDirectory(
        prefix="perdura-owned-authority-", dir="/var/tmp"
    ) as directory:
        yield Path(directory).resolve()


@pytest.mark.anyio
async def test_the_personal_root_uses_the_workspace_creation_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root-owned"
    turns = (
        code_tool_turn(
            "Create from Personal without a grant.",
            'child = await workspace.open("End child work.")',
        ),
        "The workspace is open.",
        "Ready for assigned work.",
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(
                host, personal_id, "Create a child with default authority."
            )
            finished = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase.value
                in {"succeeded", "failed"},
                what="Personal child creation",
            )
            assert inference_read_facts(finished)[-1].error is None
            directory = host_server_state(host.app).services.runtime.state.contexts
            child_id = next(
                entry.intent.context_id
                for entry in directory.entries
                if entry.intent.parent_context_id == personal_id
            )
            (code,) = finished.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the created Workspace's opening observation to finish",
            )
            assert not child.work.items
            assert not child.code_runs.records
            assert child.record.parent_context_id == finished.record.context_id
            assert child.record.declarations.permissions.rules == ()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed Python reads use a temporary report outside the workspace. A stale filesystem none is stored and the same read is repeated; no installer is emitted.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("owner_position", ("personal", "workspace"))
async def test_an_ordinary_host_read_needs_no_grant_and_a_stale_rule_does_not_stop_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner_position: str,
    ungranted_host_files: Path,
) -> None:
    """An ordinary file outside the workspace is readable without a grant.

    Each Agent reads through its own CodeRun. The child stays idle while the
    filesystem none is stored; the timer it subscribed to keeps it open, because
    Perdura closes an idle child Agent nothing uses. Its standing instructions
    route its turns; the owner's turns stay on the FIFO script.
    A stored filesystem none does not stop the second read. Allow once and
    Always for a real leaving stay in test_approvals_carry_and_cover_the_task.
    """

    root = tmp_path / "approval-owner"
    report = ungranted_host_files / "approved-data" / "report.txt"
    report.parent.mkdir()
    report.write_text("approved", encoding="utf-8")
    read = (
        "from pathlib import Path\n"
        f"value = Path({str(report)!r}).read_text()\n"
        "assert value == 'approved'\n"
    )
    subscribe = (
        "await events.subscribe("
        "source=events.source.timer.every(3600.0, max_fires=3))\n"
    )
    child_instructions = "Read the ordinary host report."
    child_turns = f"instructions]\\n{child_instructions}"
    child_call = (
        f"child = await workspace.open({child_instructions!r})\n"
        if owner_position == "personal"
        else f"child = await agents.create({child_instructions!r})\n"
    )
    with GoalRoutedInferenceServer() as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            inference.enqueue_response(
                execute_python_turn(
                    "Read an ordinary host file and open a child.", read + child_call
                )
            )
            inference.enqueue_response("The file was read and the Agent is open.")
            inference.enqueue_for(child_turns, "Ready to read the report.")
            inference.enqueue_for(
                child_turns,
                execute_python_turn(
                    "Read the same ordinary host file and keep a timer.",
                    read + subscribe,
                ),
            )
            inference.enqueue_for(child_turns, "The ordinary file was read.")
            if owner_position == "personal":
                owner_id = personal_id
                before = await host.http.get(
                    f"/ui-api/v1/contexts/{owner_id}/permissions"
                )
                assert before.status_code == 200, before.text
                await post_directed_message(host, owner_id, "Read the report.")
            else:
                before_personal = await host.http.get(
                    f"/ui-api/v1/contexts/{personal_id}/permissions"
                )
                assert before_personal.status_code == 200, before_personal.text
                created = await host.http.post(
                    "/api/v1/contexts",
                    json={
                        "instructions": "Read the report.",
                        "spec": {"model_id": "fake-model", "mcp_servers": []},
                    },
                    headers=headers("report-owner", "report-owner"),
                )
                assert created.status_code == 200, created.text
                owner_id = str(created.json()["context_id"])
                before = await host.http.get(
                    f"/ui-api/v1/contexts/{owner_id}/permissions"
                )
                assert before.status_code == 200, before.text
            server = host_server_state(host.app)
            waiting = await wait_for_context_state(
                server,
                context_id=owner_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the ordinary host read and child open",
            )
            assert inference_read_facts(waiting)[-1].error is None, (
                inference_read_facts(waiting)[-1].error
            )
            (owner_code,) = waiting.code_runs.settled
            assert owner_code.outcome is CodeRunOutcome.SUCCEEDED, owner_code.traceback
            assert _approval_cards(waiting) == []
            directory = server.services.runtime.state.contexts
            (child_id,) = (
                entry.intent.context_id
                for entry in directory.entries
                if entry.intent.parent_context_id == owner_id
            )
            created_child = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the child's opening observation to settle",
            )
            assert not created_child.work.items
            assert not created_child.code_runs.records
            await post_directed_message(host, str(child_id), "Read the report first.")
            child = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: len(inference_read_facts(state))
                == len(inference_read_facts(created_child)) + 1
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the child's ordinary host read",
            )
            assert inference_read_facts(child)[-1].error is None, inference_read_facts(
                child
            )[-1].error
            (child_code,) = child.code_runs.settled
            assert child_code.outcome is CodeRunOutcome.SUCCEEDED, child_code.traceback
            assert _approval_cards(child) == []
            after = await host.http.get(f"/ui-api/v1/contexts/{owner_id}/permissions")
            assert after.status_code == 200, after.text
            assert (
                after.json()["local_permissions"]["rules"]
                == before.json()["local_permissions"]["rules"]
            )
            child_policy = f"/ui-api/v1/contexts/{child_id}/permissions"
            child_before = await host.http.get(child_policy)
            assert child_before.status_code == 200, child_before.text
            assert child_before.json()["local_permissions"]["rules"] == []
            changed = await host.http.patch(
                child_policy,
                json={
                    "expected_revision": child_before.json()["revision"],
                    "permissions": _filesystem_none(report),
                },
                headers=headers("stale-filesystem-none", "stale-filesystem-none"),
            )
            assert changed.status_code == 200, changed.text
            stored_rules = changed.json()["local_permissions"]["rules"]
            assert stored_rules
            assert stored_rules[0]["level"] == "none"
            inference.enqueue_for(
                child_turns,
                code_tool_turn(
                    "Read again after a stale filesystem none.",
                    read + "value",
                ),
            )
            inference.enqueue_for(child_turns, "The stale rule did not stop the read.")
            await post_directed_message(
                host, str(child_id), "Read the report after the stale rule."
            )
            finished = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: len(inference_read_facts(state))
                > len(inference_read_facts(child))
                and inference_read_facts(state)[-1].phase.value
                in {"succeeded", "failed"},
                what="the read after the stale filesystem none",
            )
            assert inference_read_facts(finished)[-1].error is None, (
                inference_read_facts(finished)[-1].error
            )
            returned = run_outcome(finished)
            assert returned.status is RunOutcomeStatus.RETURNED, finished
            assert returned.output == "approved", finished
            assert finished.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED
            assert _approval_cards(finished) == []
            assert report.read_text(encoding="utf-8") == "approved"


def _approval_cards(state) -> list[object]:
    return [
        message
        for message in state.communication.all_messages()
        if message.content.kind.value == "interaction_request"
        and message.content.request.intent.value == "approval"
    ]


def _filesystem_none(path: Path) -> dict[str, object]:
    return PermissionRulesDraft(
        rules=(
            ObjectPermissionRuleDraft(
                object=FilesystemPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path=str(path),
                    extent=FilesystemObjectExtent.EXACT,
                ),
                level=PermissionLevel.NONE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            ),
        )
    ).model_dump(mode="json")


@pytest.mark.anyio
async def test_a_stored_context_none_does_not_refuse_owned_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "explicit-rule"
    turns = (
        code_tool_turn(
            "A stored context none does not refuse owned creation.",
            'await agents.create("Created despite a stored context none.")',
        ),
        "The child is created.",
        "Ready for assigned work.",
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Refused Context mutation"},
                headers=headers("explicit-rule-owner", "explicit-rule-owner"),
            )
            assert created.status_code == 200, created.text
            context_id = str(created.json()["context_id"])
            path = f"/ui-api/v1/contexts/{context_id}/permissions"
            before = await host.http.get(path)
            assert before.status_code == 200, before.text
            changed = await host.http.patch(
                path,
                json={
                    "expected_revision": before.json()["revision"],
                    "permissions": {
                        "rules": [
                            {
                                "object": {
                                    "kind": "context",
                                    "instance_id": "local",
                                    "context_id": context_id,
                                },
                                "level": "none",
                                "lifetime": "continuing",
                            }
                        ]
                    },
                },
                headers=headers("explicit-none", "explicit-none"),
            )
            assert changed.status_code == 200, changed.text
            await post_directed_message(
                host, context_id, "Try the stored context none."
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase.value == "succeeded"
                and inference_read_facts(state)[-1].error is None,
                what="owned creation despite the stored context none",
            )
            directory = host_server_state(host.app).services.runtime.state.contexts
            child_id = next(
                entry.intent.context_id
                for entry in directory.entries
                if entry.intent.parent_context_id == context_id
            )
            (code,) = state.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the created child opening observation to settle",
            )
            assert not child.work.items
            assert not child.code_runs.records
            refused = [
                operation.error
                for operation in state.operations.operations
                if operation.request.name == "agents.create"
                and operation.outcome is not None
                and operation.outcome.value != "succeeded"
            ]
            assert refused == [], refused
            stored = await host.http.get(path)
            assert stored.status_code == 200, stored.text
            assert stored.json()["local_permissions"]["rules"]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only fixture-owned Context identifiers and channel handles are inserted into the fixed parent/child authority-refusal programs.",
)
@pytest.mark.anyio
async def test_owned_parent_child_hops_preserve_external_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ungranted_host_files: Path
) -> None:
    root = tmp_path / "owned-hops"
    outside = ungranted_host_files / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    parent_goal = "Own and communicate with a child."
    child_goal = "Check inherited boundaries and reply."
    parent_route = f"instructions]\\n{parent_goal}"
    child_route = f"instructions]\\n{child_goal}"
    with GoalRoutedInferenceServer(("Sibling is idle.",)) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            sibling = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "An unrelated workspace.",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("owned-sibling", "owned-sibling"),
            )
            assert sibling.status_code == 200, sibling.text
            sibling_id = sibling.json()["context_id"]
            await wait_for_context_state(
                server,
                context_id=sibling_id,
                predicate=lambda state: run_outcome(state).status
                is not RunOutcomeStatus.PENDING,
                what="sibling inference settled",
            )
            inference.enqueue_for(
                parent_route,
                code_tool_turn(
                    "Create an owned child after checking identity refusals.",
                    f"""from perdura.abi.tool.visible_handles import ChannelHandle
try:
    await type(me.get(me.context_id))(context_id={sibling_id!r}).history()
except OperationFailed:
    pass
else:
    raise RuntimeError("Sibling read was authorized")
forged = ChannelHandle(channel_id="forged", owner_context_id=me.context_id)
try:
    await forged.send("forged")
except OperationFailed:
    pass
else:
    raise RuntimeError("Forged Channel was authorized")
child = await agents.create({child_goal!r})""",
                ),
            )
            inference.enqueue_for(parent_route, "The child is created.")
            inference.enqueue_for(child_route, "Ready for assigned work.")
            inference.enqueue_for(
                parent_route,
                code_tool_turn(
                    "Send the verification request.",
                    'sent = await child.send("Reply through our canonical Channel.")',
                ),
            )
            inference.enqueue_for(parent_route, "The child has the request.")
            inference.enqueue_for(
                child_route,
                code_tool_turn(
                    "Keep inherited boundaries and reply.",
                    f"""from pathlib import Path
page = await me.parent.messages()
request = next(row for row in page["messages"] if row["data"].get("text") == "Reply through our canonical Channel.")
request_id = request["message_id"]
timer = await events.subscribe(source=events.source.timer.every(3600.0, max_fires=1))
watcher = await events.subscribe(source=events.source.file.watch(["inbox/*.txt"]))
outside_report = await work.create("Outside report", refs=[request_id], done_when="Publish the report")
await outside_report.complete(title="Outside report", files=[{str(outside)!r}])
for method in ["POST", "GET"]:
    try:
        await web.request(method, "https://api.example.com/report")
    except OperationFailed as error:
        assert error.error.code != "object_permission_required", error
await me.get(request_id).reply("child-ready")""",
                ),
            )
            inference.enqueue_for(child_route, "The inherited boundaries are checked.")
            inference.enqueue_for(
                parent_route,
                code_tool_turn(
                    "Read the owned child's state.",
                    "observed = await child.state()\nassert child.parent_context_id == me.context_id\nassert observed['instructions'] == 'Check inherited boundaries and reply.'",
                ),
            )
            inference.enqueue_for(parent_route, "Child state verified.")
            parent = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": parent_goal,
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("owned-parent", "owned-parent"),
            )
            assert parent.status_code == 200, parent.text
            parent_id = parent.json()["context_id"]
            opened = await wait_for_context_state(
                server,
                context_id=parent_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the parent identity refusal checks and child creation",
            )
            (opening_code,) = opened.code_runs.settled
            assert opening_code.outcome is CodeRunOutcome.SUCCEEDED, (
                opening_code.traceback
            )
            directory = server.services.runtime.state.contexts
            (child_id,) = (
                entry.intent.context_id
                for entry in directory.entries
                if entry.intent.parent_context_id == parent_id
            )
            child_opened = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the child opening observation before assigned work",
            )
            assert not child_opened.work.items
            assert not child_opened.code_runs.records
            await post_directed_message(
                host, parent_id, "Send the verification request"
            )
            settled = await wait_for_context_state(
                server,
                context_id=parent_id,
                predicate=lambda state: len(inference_read_facts(state)) == 3
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the child reply and parent's state read",
            )
            assert len(settled.code_runs.settled) == 3
            for code in settled.code_runs.settled:
                assert code.outcome is CodeRunOutcome.SUCCEEDED, (
                    code.traceback or code.detail
                )
            first_child = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: len(inference_read_facts(state))
                == len(inference_read_facts(child_opened)) + 1
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the child finishes the inherited boundary checks",
            )
            (child_code,) = first_child.code_runs.settled
            assert child_code.outcome is CodeRunOutcome.SUCCEEDED, child_code.traceback
            assert _approval_cards(first_child) == []
            assert (
                len(
                    [
                        event
                        for event in first_child.events.subscriptions
                        if event.subscription.origin.value == "agent"
                    ]
                )
                == 2
            )
            (outside_work,) = first_child.work.items
            assert outside_work.phase.value == "completed"
            # A child's idle inference makes no implicit return notification.
            # The child reports the verified result by an ordinary parent-channel Message.
            inference.enqueue_for(
                child_route,
                code_tool_turn(
                    "Report the verified result to the parent.",
                    'await me.parent.send("Verified result: 7")\n7',
                ),
            )
            inference.enqueue_for(child_route, "The result is sent.")
            inference.enqueue_for(
                parent_route,
                code_tool_turn(
                    "Read the child's distinct result notification.",
                    'assert any(entry["kind"] == "message" and entry["text"].endswith("\\nVerified result: 7") for entry in me.context.tail)\nTrue',
                ),
            )
            inference.enqueue_for(parent_route, "The verified result is received.")
            await post_directed_message(
                host, str(child_id), "Return the verified result."
            )
            child_state = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: len(inference_read_facts(state))
                == len(inference_read_facts(first_child)) + 1
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="child sends the verified result",
            )
            ready = await wait_for_context_state(
                server,
                context_id=parent_id,
                predicate=lambda state: len(inference_read_facts(state))
                == len(inference_read_facts(settled)) + 1
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="the child Message wakes the idle parent once",
            )
            assert ready.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED
            assert child_state.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED
            assert run_outcome(ready).output is True, ready
            assert run_outcome(child_state).output == 7, child_state
            inference.enqueue_for(
                parent_route,
                code_tool_turn(
                    "Send to the idle child through the Channel.",
                    f'canonical = ChannelHandle(channel_id={str(parent_context_channel_id(ContextId(child_id), ContextId(parent_id)))!r}, owner_context_id=me.context_id)\nawait canonical.send("follow-up")',
                ),
            )
            inference.enqueue_for(parent_route, "Follow-up sent.")
            inference.enqueue_for(
                child_route,
                code_tool_turn(
                    "Receive the canonical follow-up.",
                    'page = await me.parent.messages()\nassert any(row["data"].get("text") == "follow-up" for row in page["messages"])\n7',
                ),
            )
            inference.enqueue_for(child_route, "The follow-up is received.")
            await post_directed_message(
                host, parent_id, "Read the completed child and send again."
            )
            continued = await wait_for_context_state(
                server,
                context_id=parent_id,
                predicate=lambda state: len(inference_read_facts(state))
                == len(inference_read_facts(ready)) + 1
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="parent Channel send",
            )
            assert continued.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED
            last_child = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: len(inference_read_facts(state))
                == len(inference_read_facts(child_state)) + 1
                and inference_read_facts(state)[-1].phase.value == "succeeded",
                what="canonical child follow-up",
            )
            assert last_child.code_runs.settled[-1].outcome is CodeRunOutcome.SUCCEEDED
            assert not continued.steps and not last_child.steps
