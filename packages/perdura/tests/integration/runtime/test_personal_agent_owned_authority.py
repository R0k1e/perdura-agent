"""Owned defaults and approval breadth through real Agent and HTTP boundaries."""

import json
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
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
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextGoalStatus, FilesystemNamespace
from perdura.sdk import ContextId as RemoteContextId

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
        execute_python_turn(
            "Create from Personal without a grant.",
            'child = await workspace.open("End child work.")\nawait suspend()',
        ),
        execute_python_turn("End child work.", "return"),
        execute_python_turn(
            "Observe the child's completion and end Personal's work.",
            "await child.result()\nreturn",
        ),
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
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase.value in {"succeeded", "failed"},
                what="Personal child creation",
            )
            assert finished.runs[-1].error is None
            directory = host_server_state(host.app).services.runtime.state.contexts
            child_id = next(
                entry.intent.context_id
                for entry in directory.entries
                if entry.intent.parent_context_id == personal_id
            )
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase.value in {"succeeded", "failed"},
                what="Personal child work",
            )
            assert child.runs[-1].error is None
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

    The child stays parked until the filesystem none is stored, because a
    returned Context closes and will not accept that patch. The child's
    turns are routed by its rendered ``me.goal`` line. The owner's turns
    stay on the FIFO script, so neither side can take the other's answer.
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
    child_goal = "Read the ordinary host report."
    child_turns = json.dumps(f'me.goal = "{child_goal}"')[1:-1]
    child_call = (
        f"child = await workspace.open({child_goal!r})\n"
        if owner_position == "personal"
        else f"child = await agents.create({child_goal!r}, returns=str)\n"
    )
    child_end = "return value\n" if owner_position == "workspace" else "return\n"
    owner_end = "return\n" if owner_position == "personal" else "return True\n"
    with GoalRoutedInferenceServer() as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            inference.enqueue_response(
                execute_python_turn(
                    "Read an ordinary host file and open a child.",
                    read + child_call + "await suspend()\n",
                )
            )
            # The child's return wakes the parked owner. That wake is not a
            # new grant and must not consume the child's script.
            inference.enqueue_response(
                execute_python_turn("The child finished.", owner_end)
            )
            inference.enqueue_for(
                child_turns,
                execute_python_turn(
                    "Read the same ordinary host file and stay open.",
                    read + "await suspend()\n",
                ),
            )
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
                        "goal": "Read the report.",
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
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase.value in {"waiting", "succeeded"},
                what="the ordinary host read and child open",
            )
            assert waiting.runs[-1].error is None, waiting.runs[-1].error
            assert _approval_cards(waiting) == []
            directory = server.services.runtime.state.contexts
            (child_id,) = (
                entry.intent.context_id
                for entry in directory.entries
                if entry.intent.parent_context_id == owner_id
            )
            child = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase.value == "waiting"
                and state.record.goal_outcome is None,
                what="the child's parked ordinary host read",
            )
            assert child.runs[-1].error is None, child.runs[-1].error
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
                execute_python_turn(
                    "Read again after a stale filesystem none.",
                    read + child_end,
                ),
            )
            await post_directed_message(
                host, str(child_id), "Read the report after the stale rule."
            )
            finished = await wait_for_context_state(
                server,
                context_id=child_id,
                predicate=lambda state: len(state.runs) > len(child.runs)
                and state.runs[-1].phase.value in {"succeeded", "failed"},
                what="the read after the stale filesystem none",
            )
            assert finished.runs[-1].error is None, finished.runs[-1].error
            result = await host.sdk.contexts.result(RemoteContextId(str(child_id)))
            if owner_position == "personal":
                assert result.unwrap().output is None, finished
            else:
                assert result.unwrap().output == "approved", finished
            assert report.read_text(encoding="utf-8") == "approved"


def _approval_cards(state) -> list[object]:
    return [
        message
        for message in state.communication.messages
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
    # The created child starts its own Run. Its turn is second on the FIFO
    # script, after the owner consumes the create.
    turns = (
        execute_python_turn(
            "A stored context none does not refuse owned creation.",
            'await agents.create("Created despite a stored context none.")\nreturn',
        ),
        execute_python_turn("The created child settles.", "return"),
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
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase.value == "succeeded"
                and state.runs[-1].error is None,
                what="owned creation despite the stored context none",
            )
            directory = host_server_state(host.app).services.runtime.state.contexts
            child_id = next(
                entry.intent.context_id
                for entry in directory.entries
                if entry.intent.parent_context_id == context_id
            )
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: state.record.goal_outcome is not None
                and bool(state.runs)
                and state.runs[-1].error is None,
                what="the child created despite the stored context none",
            )
            assert child.runs[-1].error is None, child.runs[-1].error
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
    with GoalRoutedInferenceServer(
        (execute_python_turn("Settle a sibling.", "return True"),)
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            sibling = await host.http.post(
                "/api/v1/contexts",
                json={
                    "goal": "An unrelated workspace.",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("owned-sibling", "owned-sibling"),
            )
            assert sibling.status_code == 200, sibling.text
            sibling_id = sibling.json()["context_id"]
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=sibling_id,
                predicate=lambda state: state.record.goal_outcome is not None,
                what="sibling result",
            )
            inference.enqueue_for(
                "Own and communicate with a child.",
                execute_python_turn(
                    "Create and message an owned child.",
                    f"""from perdura.abi.tool.visible_handles import ChannelHandle
try:
    await type(me.context)(context_id={sibling_id!r}).history()
except OperationFailed:
    pass
else:
    raise RuntimeError("Sibling read was authorized")
forged = ChannelHandle(channel_id="forged", owner_context_id=me.context.context_id)
try:
    await forged.send("forged")
except OperationFailed:
    pass
else:
    raise RuntimeError("Forged Channel was authorized")
child = await agents.create("Check inherited boundaries and reply.", returns=int)
sent = await child.send("Reply through our canonical Channel.")
await suspend()""",
                ),
            )
            inference.enqueue_for(
                "Check inherited boundaries and reply.",
                execute_python_turn(
                    "Keep inherited boundaries and reply.",
                    f"""from pathlib import Path
timer = await events.subscribe(source=events.source.timer.every(3600.0, max_fires=1), action=events.action.msg(text="own timer"))
watcher = await events.subscribe(source=events.source.file.watch(["inbox/*.txt"]), action=events.action.msg(text="own files"))
outside_report = await work.create("Outside report", refs=[me.context], done_when="Publish the report")
await outside_report.start()
await outside_report.complete(title="Outside report", files=[{str(outside)!r}])
for method in ["POST", "GET"]:
    try:
        await web.request(method, "https://api.example.com/report")
    except OperationFailed as error:
        assert error.error.code != "object_permission_required", error
request = next(item for item in me.mailbox[me.step] if item.meta["name"] == "communication.message_posted")
await request.reply("child-ready")
await suspend()""",
                ),
            )
            # Completing the ordinary outside report wakes this goal once.
            # That wake is not a new model decision and must stay parked.
            inference.enqueue_for(
                "Check inherited boundaries and reply.",
                execute_python_turn(
                    "Park after the ordinary outside report completes.",
                    "await suspend()",
                ),
            )
            inference.enqueue_for(
                "Own and communicate with a child.",
                execute_python_turn(
                    "Read the owned child's state.",
                    "observed = await child.state()\nassert child.parent_context_id == me.context.context_id\nassert observed['goal'] == 'Check inherited boundaries and reply.'",
                ),
            )
            inference.enqueue_for(
                "Own and communicate with a child.",
                execute_python_turn(
                    "Wait for the verified child result.", "await suspend()"
                ),
            )
            parent = await host.http.post(
                "/api/v1/contexts",
                json={
                    "goal": "Own and communicate with a child.",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("owned-parent", "owned-parent"),
            )
            assert parent.status_code == 200, parent.text
            parent_id = parent.json()["context_id"]
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: (
                    len(state.runs) >= 2
                    and state.runs[-1].phase.value == "waiting"
                    and state.record.goal_outcome is None
                )
                or any(run.phase.value == "failed" for run in state.runs)
                or any(
                    step.terminal is not None and step.terminal.error is not None
                    for step in state.steps
                ),
                what="the child's reply and the parent's state read",
            )
            assert all(
                step.terminal is not None and step.terminal.error is None
                for step in settled.steps
            ), settled.steps
            directory = host_server_state(host.app).services.runtime.state.contexts
            child_id = next(
                entry.intent.context_id
                for entry in directory.entries
                if entry.intent.parent_context_id == parent_id
            )
            # Release the child's return after its reply parked the pending parent.
            # Runtime notices do not reopen a goal the parent already returned.
            inference.enqueue_for(
                "Check inherited boundaries and reply.",
                execute_python_turn("Finish the child's verified goal.", "return 7"),
            )
            inference.enqueue_for(
                "Own and communicate with a child.",
                execute_python_turn("The child's handle is ready.", "return True"),
            )
            await post_directed_message(
                host, str(child_id), "Return the verified result."
            )
            child_state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: state.record.goal_outcome is not None,
                what="child goal result",
            )
            ready = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: len(state.runs) > len(settled.runs)
                and state.runs[-1].phase.value in {"succeeded", "failed"},
                what="the child Handle's distinct wake of the parked parent",
            )
            assert ready.runs[-1].error is None, ready.runs[-1].error
            assert all(
                step.terminal is not None and step.terminal.error is None
                for step in ready.steps
            ), ready.steps
            result = await host.sdk.contexts.result(RemoteContextId(parent_id))
            assert result.unwrap().status is ContextGoalStatus.RETURNED, (
                [(run.phase, run.error) for run in ready.runs],
                [(step.seq, step.terminal) for step in ready.steps],
            )
            assert result.unwrap().output is True, ready
            child_result = await host.sdk.contexts.result(RemoteContextId(child_id))
            assert child_result.unwrap().output == 7, child_state
            inference.enqueue_for(
                "Own and communicate with a child.",
                execute_python_turn(
                    "Read the child result and send through the Channel.",
                    f'assert await child.result() == 7\ncanonical = ChannelHandle(channel_id={str(parent_context_channel_id(ContextId(child_id), ContextId(parent_id)))!r}, owner_context_id=me.context.context_id)\nawait canonical.send("follow-up")',
                ),
            )
            inference.enqueue_for(
                "Check inherited boundaries and reply.",
                execute_python_turn("Receive the canonical follow-up.", "return 7"),
            )
            inference.enqueue_for(
                "Own and communicate with a child.",
                execute_python_turn(
                    "Finish the canonical Channel follow-up.", "return True"
                ),
            )
            await post_directed_message(
                host, parent_id, "Read the completed child and send again."
            )
            continued = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: len(state.runs) > len(ready.runs)
                and state.runs[-1].phase.value in {"succeeded", "failed"},
                what="parent result read and Channel send",
            )
            assert len(continued.runs) == len(ready.runs) + 1
            assert continued.runs[-1].error is None, continued.runs[-1].error
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: len(state.runs) > len(child_state.runs)
                and state.runs[-1].phase.value == "succeeded",
                what="canonical child follow-up",
            )
