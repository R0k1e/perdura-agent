"""WAIT-VIEW-008 and WAIT-VIEW-009 through a real Agent run.

The Handle remains bound across CodeRuns, with a fixed state row in the
current state each later inference reads, and its Operation is the one the
Agent holds.
"""

from __future__ import annotations

import re

import pytest
from helpers.conversation_runs import converse
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    read_written_json_object,
)
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.primitive.identities import OperationId

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

_ENTRY_ID = re.compile(r"^\[[^\]\n]+\] ", flags=re.MULTILINE)


def _current_state(payload: object) -> str:
    """The current state section of one Provider request."""

    assert isinstance(payload, dict)
    texts: list[str] = []
    for message in payload["messages"]:
        content = message["content"]
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(
                str(part["text"])
                for part in content
                if isinstance(part, dict) and "text" in part
            )
    sections = [
        text.partition("[Current state]\n")[2]
        for text in texts
        if "[Current state]\n" in text
    ]
    section = sections[-1].split("\n\n[", 1)[0] if sections else ""
    # A one-line entry leads with its id; the row follows it.
    return _ENTRY_ID.sub("", section)


pytestmark = [
    pytest.mark.xdist_group("handle-operation-id"),
    pytest.mark.contract_family("runtime.handles"),
]

# slow_job is still pending when the first inference ends, so the inference the
# next message starts reads a current-state row for it; that inference's code
# awaits it. The sleep only has to outlast the first inference's reply, not to
# be a guess about how long the command takes.
_START_PROGRAM = execute_python_turn(
    "Start one quick and one slow shell command.",
    """session = await shell.new_session()
quick_job = session.spawn(["bash", "-c", "printf quick"])
slow_job = session.spawn(["bash", "-c", "sleep 5; printf slow"])
slow_operation_id = str((await slow_job.handle()).operation_id)
None""",
)

_FINISH_PROGRAM = execute_python_turn(
    "The slow command is ready; report the id the Agent holds.",
    """await slow_job
await session.close()
observation_report = {
    "held_operation_id": str(slow_job.operation_id),
    "start_operation_id": slow_operation_id,
}
"""
    + written_report_return("observation_report"),
)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_handles_id_is_the_same_in_agent_code_its_row_and_its_ready_item(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_START_PROGRAM, "Both commands are started."))
    run = await execute_agent_program(
        host.sdk,
        "exercise the handle operation id",
        permissions=_OWNED_CONTEXT_PERMISSIONS,
    )
    # Current state is sent when an inference starts: the next message starts
    # one while slow_job is bound.
    lane_inference.load((_FINISH_PROGRAM,))
    await converse(host, str(run.context_id), "Report the slow command's id.")

    report = await host.read(
        read_written_json_object,
        run.context_id,
        context="handle operation id run output",
    )
    operation_id = str(report["held_operation_id"])
    assert operation_id
    assert report["start_operation_id"] == operation_id

    slow_rows = tuple(
        row
        for payload in lane_inference.received_payloads
        for row in _current_state(payload).splitlines()
        if row.startswith("slow_job:")
    )
    assert slow_rows
    for row in slow_rows:
        declaration, state = row.split("  # ", 1)
        assert declaration == "slow_job: ShellInvocationHandle"
        fields = dict(field.split("=", 1) for field in state.split() if "=" in field)
        assert fields["status"] in {"running", "succeeded"}
        # Its result is never awaited, and a present reference goes unstated.
        assert fields.get("result") == (
            "unread" if fields["status"] == "succeeded" else None
        )
        assert "reference" not in fields

    state = await host.read(read_test_context_state, run.context_id)
    held = state.operations.require(OperationId(operation_id))
    assert str(held.request.name) == "shell.invocation"
