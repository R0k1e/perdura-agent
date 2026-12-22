"""A handed-over result keeps immutable bytes outside its workspace directory."""

from pathlib import Path

import pytest
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    opening_work_reference,
    return_expression,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("public.api")


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script writes local result fixtures, settles a WorkItem and posts Dashboard attachments; it launches no process or dependency installation.",
)
async def test_a_private_file_is_delivered_and_survives_source_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    body = "# Downloads inventory\n\nNo old large files.\n"
    program = (
        'report = me.agentdir / "report.md"\n'
        f"report.write_text({body!r})\n"
        'item = await work.create("Inventory downloads", refs=[opening_request], '
        'done_when="The inventory is handed over")\n'
        f'report.with_name("second.md").write_text({body!r})\n'
        'report.with_name("subdir").mkdir()\n'
        "await item.start()\n"
        'first = await item.complete(title="Downloads inventory", files=[report, report.with_name("second.md")])\n'
        'report.write_text("Revised inventory.")\n'
        "await item.start()\n"
        'second = await item.complete(title="Downloads inventory", files=[report])\n'
        'await me.dashboard.send("The original inventory.", files=first["result"]["attachments"])\n'
        'await me.dashboard.send("Inventory revised.", files=second["result"]["attachments"])\n'
        'await me.dashboard.send("A draft.", files=[report])\n'
        + return_expression("True")
    )
    async with scripted_inference(
        instance,
        monkeypatch,
        (
            execute_python_turn(
                "Hand over the inventory.", program, opening_reference=True
            ),
        ),
    ):
        async with open_lane_host(instance) as host:
            completed = await execute_agent_program(host.sdk, "Inventory downloads")
            owner = completed.context_id
            state = await host.read(read_test_context_state, ContextId(owner))
            (item,) = state.work.items
            opening = opening_work_reference(state)
            assert tuple(ref.message_id for ref in item.refs) == (opening,)
            results = await host.http.get(f"/ui-api/v1/contexts/{owner}/results")
            assert results.status_code == 200, results.text
            delivered = results.json()["items"]
            assert [(item["title"], item["version"]) for item in delivered] == [
                ("Downloads inventory", 2),
                ("Downloads inventory", 1),
            ]
            channel = operator_channel_id(ContextId(owner))
            messages = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/channels/{channel}/messages"
            )
            assert messages.status_code == 200, messages.text
            attachments = {
                message["data"]["text"]: message["attachments"]
                for message in messages.json()["messages"]
                if message["attachments"]
            }
            first_files = attachments["The original inventory."]
            assert [file["name"] for file in first_files] == ["report.md", "second.md"]
            (current_file,) = attachments["Inventory revised."]
            assert (
                current_file["resource_id"]
                == delivered[0]["resources"][0]["resource_id"]
            )
            (draft_file,) = attachments["A draft."]
            assert draft_file["name"] == "report.md"
            current = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/results/{delivered[0]['result_id']}"
            )
            assert current.status_code == 200, current.text
            first = current.json()["versions"][0]
            details = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/results/{first['result_id']}"
            )
            assert details.status_code == 200, details.text
            pinned = details.json()["submission"]
            assert [version["version"] for version in details.json()["versions"]] == [
                1,
                2,
            ]
            assert pinned["version"] == 1
            marked = await host.http.post(
                f"/ui-api/v1/contexts/{owner}/seen",
                json={"kind": "result", "subject": first["result_id"], "version": 1},
                headers={"Idempotency-Key": "open-inventory-original"},
            )
            assert marked.status_code == 200, marked.text
            latest = await host.http.get(f"/ui-api/v1/contexts/{owner}/results")
            assert latest.json()["items"][0]["unseen"] is True
            attention = await host.http.get("/ui-api/v1/attention")
            assert attention.status_code == 200, attention.text
            assert delivered[0]["result_id"] in {
                entry["result_id"] for entry in attention.json()["submissions"]
            }
            resource = pinned["resources"][0]
            assert resource["resource_id"] == first_files[0]["resource_id"]
            assert resource["location"]["root"] == "agent"
            original = context_shared_root(instance, ContextId(owner)) / "report.md"
            original.unlink()
            retained = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/resources/{resource['resource_id']}"
            )
            assert retained.status_code == 200, retained.text
            assert retained.text == body
            activity = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/activity", params={"filter": "results"}
            )
            assert activity.status_code == 200, activity.text
            assert [row["version"] for row in activity.json()["items"]] == [2, 1, 1]
