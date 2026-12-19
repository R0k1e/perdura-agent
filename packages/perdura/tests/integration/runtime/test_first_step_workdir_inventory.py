"""First Step mailbox names paths that were already waiting in me.workspace.

Driven through the public Run boundary and the recorded Dashboard mailbox.
The listing is one statement of the opening message: a Host observation of
pre-existing files, not a write receipt, and not a catalog Skill scan.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from helpers.context_completion import RunOutcome, wait_for_context_completion
from helpers.host_state import host_server_state
from helpers.http_app import (
    read_test_context_state,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
)
from helpers.tool_sandbox_lane_support import (
    json_object,
)
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.json import JsonObject
from perdura.contracts.dashboard.steps import (
    DashboardStepFullContextView,
)
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.opening_brief import RUN_OPENING_BRIEF
from perdura.kernel.execution.step_write_receipt import STEP_WRITE_RECEIPT
from perdura.primitive.identities import ContextId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

_MINIMAL_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20

_INSPECT_PROGRAM = execute_python_turn(
    "Observing the files that were already waiting.",
    """opening = next(
    item
    for item in me.mailbox[me.step]
    if item.meta["name"] == "run.opening_brief"
    and item.gist["statements"][0]["contributor_id"] == "workdir"
)
payload = opening.gist
assert isinstance(payload, dict)
workdir = next(
    statement
    for statement in payload["statements"]
    if statement["contributor_id"] == "workdir"
)
listed = list(workdir["subjects"])
cited = await work.create(
    "Inspect the files that were already waiting.",
    refs=[opening],
    done_when=["the files that were already waiting were inspected"],
)
await cited.start()""",
)

_WRITE_PROGRAM = execute_python_turn(
    "Writing one file this Run owns.",
    """from pathlib import Path

(Path(me.workspace) / "out").mkdir(exist_ok=True)
(Path(me.workspace) / "out" / "digest.md").write_text("# Digest\\n", encoding="utf-8")""",
)

_CANCEL_PROGRAM = execute_python_turn(
    "Closing the commitment this scenario opened.",
    """await cited.cancel()
return True""",
)

_WRITE_FIRST_MEMORY_PROGRAM = execute_python_turn(
    "Record a first memory concept after receiving the initial inventory.",
    """first_note = await wiki.write(
    "first-inventory.md", "insight", "First workspace inventory",
    "The first workspace inventory precedes its first memory concept.",
    description="Use when checking this fixture's initial workspace inventory",
)""",
)

_RETURN_PROGRAM = execute_python_turn("Finish after the memory write.", "return True")


async def _execute(
    client: Client,
    task: str,
) -> RunOutcome:
    spec = ContextCreateSpec(
        model_id=SCRIPTED_MODEL_ID,
        mcp_servers=[],
    )
    result = await client.contexts.create(
        ContextCreateRequest(instructions=task, spec=spec),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    completed = await wait_for_context_completion(
        client, SDKContextId(result.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    run = completed.unwrap()
    if run.error is not None:
        raise AssertionError(
            f"location=first-step-workdir-inventory task={task!r} "
            f"outcome={context_execution_status(run.state).value!r} error={run.error!r}"
        )
    return run


async def _step_context(
    store_root: Path, run: RunOutcome, step_index: int
) -> DashboardStepFullContextView:
    context_id = ContextId(run.context_id)
    steps = await read_test_context_steps(store_root, context_id)
    return await read_test_context_step_context(
        store_root, context_id, steps[step_index].step_id
    )


async def _memory_file_facts(
    store_root: Path, run: RunOutcome, app: FastAPI
) -> tuple[bool, bool, JsonObject]:
    runtime = host_server_state(app).services.runtime
    state = await read_test_context_state(store_root, ContextId(run.context_id))
    first = min(state.steps, key=lambda step: step.seq)
    assert first.terminal is not None
    assert first.terminal.kind is StepTerminalKind.COMPLETED, first.terminal
    writes = tuple(
        operation
        for operation in state.operations.operations
        if operation.request.name == "memory.write_entry"
    )
    assert len(writes) == 1
    write = writes[0]
    assert write.outcome is OperationOutcome.SUCCEEDED, write.public_record()
    directories = ContextDirectories(
        instance_root=store_root, directory=lambda: runtime.state.contexts
    )
    root = directories.memory(ContextId(run.context_id))
    evidence = json_object(
        {
            "root": str(root),
            "lineage": [
                str(node.context_id)
                for node in state.run(first.run_id).configuration.lineage
            ],
            "memory_write": write.public_record().model_dump(mode="json"),
        },
        context="actual memory operation and construction owner",
    )
    return root.is_dir(), (root / "first-inventory.md").is_file(), evidence


def _opening_item(context: DashboardStepFullContextView):
    assert context.mailbox_items is not None
    items = [
        item
        for item in context.mailbox_items
        if str(item.message.meta.name) == str(RUN_OPENING_BRIEF)
        and [statement["contributor_id"] for statement in _opening_statements(item)]
        == ["workdir"]
    ]
    assert len(items) == 1, tuple(
        str(item.message.meta.name) for item in context.mailbox_items
    )
    return items[0]


def _opening_statements(item) -> tuple[JsonObject, ...]:
    statements = item.message.data["statements"]
    assert isinstance(statements, list)
    return tuple(
        json_object(statement, context="workdir opening statement")
        for statement in statements
    )


def _workdir_statement_payload(item):
    statements = _opening_statements(item)
    return next(
        statement
        for statement in statements
        if statement["contributor_id"] == "workdir"
    )


def _workdir_subjects(item) -> list[str]:
    return list(_workdir_statement_payload(item)["subjects"])


def _workdir_statement(item) -> str:
    return str(_workdir_statement_payload(item)["statement"])


@pytest.mark.asyncio(loop_scope="session")
async def test_fresh_workspace_inventory_precedes_the_first_memory_write(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_WRITE_FIRST_MEMORY_PROGRAM, _RETURN_PROGRAM))
    run = await _execute(host.sdk, "observe an empty workdir")
    context = await host.read(_step_context, run, 0)
    item = _opening_item(context)
    assert str(item.message.meta.name) == str(RUN_OPENING_BRIEF)
    assert _workdir_subjects(item) == []
    directory_exists, concept_exists, evidence = await host.read(
        _memory_file_facts, run, host.app
    )
    assert (directory_exists, concept_exists) == (True, True), evidence
    assert _workdir_statement(item)
    receipts = [
        mailbox_item
        for mailbox_item in context.mailbox_items or ()
        if str(mailbox_item.message.meta.name) == str(STEP_WRITE_RECEIPT)
    ]
    assert receipts == []


pytestmark = pytest.mark.contract_family("runtime.namespace")
