"""A parent can read the immutable files its child published and forward them."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
    read_written_json_object,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("a-parent-fetches-what-its-child-delivered"),
]

_RESULT_BODY = "# Report\n\nThe delivered result bytes.\n"
_ATTACHMENT_BODY = "# Note\n\nThe delivered attachment bytes.\n"

_PARENT_DELEGATES = execute_python_turn(
    "Delegating the delivery to a child and waiting for it.",
    """child = await agents.create("Deliver the report and the note.")
item = await work.create("Read what the child delivered", refs=[me.mailbox[0][0]], done_when="the deliveries were read")
await item.start()
await item.wait(child)
await suspend()""",
)

_CHILD_DELIVERS = execute_python_turn(
    "Delivering a result and an attachment, then changing both files.",
    f"""report = me.agentdir / "report.md"
note = me.agentdir / "note.md"
report.write_text({_RESULT_BODY!r})
note.write_text({_ATTACHMENT_BODY!r})
work_item = await work.create("Write the report", refs=[me.context], done_when="The report is handed over")
await work_item.start()
completed = await work_item.complete(title="Report", files=[report])
await me.dashboard.send("The report is attached.", files=completed["result"]["attachments"])
await me.dashboard.send("The note is attached.", files=[note])
report.write_text("changed after delivery\\n")
await me.dashboard.send("The report was revised.", files=[report])
await me.dashboard.send("The current report is attached.", files=[report])
report.unlink()
note.unlink()
try:
    await me.context.deliveries()
    own_deliveries = "listed"
except Exception as error:
    own_deliveries = type(error).__name__
child_report = {{"own_deliveries": own_deliveries}}
"""
    + written_report_return("child_report", return_value=None),
)


_PARENT_READS = execute_python_turn(
    "Listing, copying and forwarding what the child delivered.",
    """import hashlib
from pathlib import Path

rows = await child.deliveries()
copies = {}
for row in rows:
    written = await child.fetch(row, to=Path(me.workspace) / "fetched" / row["name"])
    copies[row["name"]] = {
        "name": row["name"],
        "id": row["id"],
        "size": row["size"],
        "media_type": row["media_type"],
        "path": str(written),
        "text": Path(written).read_text(),
    }
second = await child.fetch(rows[0]["id"])
forwarded = await me.dashboard.send("Forwarding the report.", files=[copies["report.md"]["path"]])
folder = Path(me.agentdir).parents[1] / hashlib.sha256(str(child.context_id).encode()).hexdigest() / "shared" / "report.md"
try:
    folder.read_text()
    direct = "readable"
except Exception as error:
    direct = type(error).__name__
await item.cancel()
report = {
    "listed": [(row["name"], row["kind"]) for row in rows],
    "copies": copies,
    "second_path": str(second),
    "forwarded": bool(forwarded.message_id),
    "direct_read": direct,
    "child_context_id": str(child.context_id),
}
"""
    + written_report_return(),
)


@pytest.mark.anyio
async def test_a_parent_copies_what_its_child_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    turns = (
        OBSERVE_INPUT_PROGRAM,
        _PARENT_DELEGATES,
        _CHILD_DELIVERS,
        _PARENT_READS,
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            created = await create_agent_context(
                host.sdk, "Hand work to a child and read what it delivers"
            )
            parent_id = ContextId(created.context_id)
            done = await wait_for_context_completion(
                host.sdk, SdkContextId(created.context_id)
            )
            assert done.unwrap().execution_error is None
            report = await read_written_json_object(
                store_root, parent_id, context="the parent's delivery reading"
            )
            child_report = await read_written_json_object(
                store_root,
                ContextId(report["child_context_id"]),
                context="the child asking for its own deliveries",
            )

    assert report["listed"] == [["report.md", "result"]]
    (copy,) = report["copies"].values()
    assert copy["text"] == _RESULT_BODY
    assert copy["size"] == len(_RESULT_BODY.encode())
    assert copy["media_type"].startswith("text/")
    assert copy["path"].endswith("/fetched/report.md")
    assert report["second_path"] != copy["path"]
    assert Path(report["second_path"]).read_text() == _RESULT_BODY
    assert Path(copy["path"]).read_text() == _RESULT_BODY
    assert report["forwarded"] is True
    assert report["direct_read"] == "PermissionError"
    assert child_report["own_deliveries"] == "OperationFailed"
