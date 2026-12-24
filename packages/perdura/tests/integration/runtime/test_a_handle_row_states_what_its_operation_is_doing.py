"""A Handle's row states what its Operation is doing, through a real Agent run.

One Context starts a command that settles at once and one that outlives several
CodeRuns, does other work, reads one result and unbinds its name. The Handle
rows of the current state each later inference is sent, and the ``state()``
values its code read, are compared with the Operation records: a bound Handle
is listed, a running row says it runs, a settled row says how it ended, a row
states whether its result was read, ``state()`` agrees with the row, and an
unbound name has no row.

The same Context then holds two more commands in a list before it finishes,
and a second test reads that the list is stated once, as a list.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import converse
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_field,
    observed_once,
    read_written_json_object,
)
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.primitive.identities import ContextId, OperationId

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

pytestmark = [
    pytest.mark.xdist_group("handle-row-states-its-operation"),
    pytest.mark.contract_family("runtime.handles"),
]

_OBSERVATION_KEY = "handle-row-operation"

_SLOW_TIMEOUT_SECONDS = 120

# The slow command blocks in a real bash read on this fifo. The test opens the
# write end only after the parked Step's handle row has been recorded.
_SLOW_RELEASE_NAME = "slow-release"

# quick_job settles at once. slow_job stays pending through the CodeRuns that
# follow, then the test releases it just before the waiting program runs.
_START_PROGRAM = execute_python_turn(
    "Start one quick and one slow shell command.",
    f"""from pathlib import Path
session = await shell.new_session()
release = str(Path(me.workspace) / {_SLOW_RELEASE_NAME!r})
quick_job = await session.spawn(["bash", "-c", "printf quick"]).handle()
slow_job = await session.spawn(
    [
        "bash",
        "-c",
        'mkfifo "$1" && read -r _ < "$1" && printf slow',
        "slow-hold",
        release,
    ],
    timeout={_SLOW_TIMEOUT_SECONDS},
).handle()
probes = {{
    "quick_operation_id": str(quick_job.operation_id),
    "slow_operation_id": str(slow_job.operation_id),
}}
None""",
)


def _untouched(label: int) -> ExecutePythonTurn:
    return execute_python_turn(
        "Do work that touches no Handle.",
        f"untouched = {label}",
    )


def _probe(key: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Read the local state of both Handles.",
        f"""probes[{key!r}] = {{
    "quick": await quick_job.state(),
    "slow": await slow_job.state(),
}}""",
    )


# The test opens the fifo just before this program; the code then waits,
# without reading the result, until the slow command's Operation has ended.
_WAIT_FOR_SLOW_PROGRAM = execute_python_turn(
    "Wait until the slow command has ended, without reading it.",
    """import asyncio
while (await slow_job.state())["outcome"] is None:
    await asyncio.sleep(0.05)""",
)

_READ_QUICK_PROGRAM = execute_python_turn(
    "Read the quick command's result and keep its name.",
    """probes["quick_value"] = await quick_job""",
)

_UNBIND_QUICK_PROGRAM = execute_python_turn(
    "Unbind the finished Handle.",
    """del quick_job""",
)

# The short command read last keeps the CodeRun open until the two listed
# commands have settled, so the next request states their endings.
_START_A_LIST_PROGRAM = execute_python_turn(
    "Start two shell commands and hold them in a list.",
    """batch = [
    await session.spawn(["bash", "-c", "printf a"]).handle(),
    await session.spawn(["bash", "-c", "printf b"]).handle(),
]
probes["held"] = {"commands": len(batch)}
settle_job = await session.spawn(["bash", "-c", "sleep 0.5"]).handle()
probes["list_operation_ids"] = [
    str(job.operation_id) for job in (*batch, settle_job)
]
await settle_job""",
)

_FINISH_PROGRAM = execute_python_turn(
    "Close the session and report what the code read.",
    """await session.close()
"""
    + written_report_return("probes"),
)

# Current state is sent when an inference starts, so each program runs in an
# inference of its own, started by a message; the rows each label keeps are
# the ones that inference was sent before its program ran.
_PROGRAMS: tuple[tuple[str, ExecutePythonTurn], ...] = (
    ("untouched-1", _untouched(1)),
    ("probe-a", _probe("a")),
    ("untouched-2", _untouched(2)),
    ("probe-b", _probe("b")),
    ("wait", _WAIT_FOR_SLOW_PROGRAM),
    ("untouched-3", _untouched(3)),
    ("probe-c", _probe("c")),
    ("read-quick", _READ_QUICK_PROGRAM),
    ("untouched-4", _untouched(4)),
    ("unbind-quick", _UNBIND_QUICK_PROGRAM),
    ("untouched-5", _untouched(5)),
    ("start-a-list", _START_A_LIST_PROGRAM),
    ("untouched-6", _untouched(6)),
    ("finish", _FINISH_PROGRAM),
)
_LABELS = tuple(label for label, _ in _PROGRAMS)


def _labels(first: str, last: str) -> tuple[str, ...]:
    return _LABELS[_LABELS.index(first) : _LABELS.index(last) + 1]


def _release_slow_command(store_root: Path, context_id: ContextId) -> None:
    """Open the slow command's fifo; the Operation then ends on its own."""

    path = context_workspace_root(store_root, context_id) / _SLOW_RELEASE_NAME
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as error:
        raise AssertionError(
            f"slow command is not waiting on its release fifo: {error.strerror}"
        ) from error
    try:
        os.write(descriptor, b"release\n")
    finally:
        os.close(descriptor)


_ENTRY_ID = re.compile(r"^\[[^\]\n]+\] ", flags=re.MULTILINE)


def _current_state(payload: object) -> str:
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


def _opening_request(payloads: Sequence[object], request: str) -> object:
    """The first request the inference *request* started was sent."""

    for payload in payloads:
        if request in json.dumps(payload):
            return payload
    raise AssertionError(
        f"no inference request carried {request!r}; "
        f"{len(payloads)} requests followed it: "
        + " | ".join(json.dumps(payload)[-300:] for payload in payloads)
    )


def _rows(payload: object) -> dict[str, dict[str, str]]:
    """Each Handle row of one request's current state, by public name."""

    rows: dict[str, dict[str, str]] = {}
    for line in _current_state(payload).splitlines():
        declaration, separator, state = line.partition("  # ")
        name, colon, kind = declaration.partition(": ")
        if not separator or not colon or not kind.endswith("Handle"):
            continue
        fields = dict(field.split("=", 1) for field in state.split() if "=" in field)
        rows[name] = {"type": kind, **fields}
    return rows


def _list_rows(payload: object) -> tuple[str, ...]:
    return tuple(
        line
        for line in _current_state(payload).splitlines()
        if line.startswith("batch")
    )


async def _follow_the_handles(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    store_root = root / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    rows: JsonObject = {}
    list_rows: JsonObject = {}
    async with (
        scripted_inference(
            store_root,
            monkeypatch,
            (_START_PROGRAM, "Both commands are started."),
        ) as inference,
        open_lane_host(store_root) as host,
    ):
        run = await execute_agent_program(
            host.sdk,
            "follow two shell commands",
            permissions=_OWNED_CONTEXT_PERMISSIONS,
        )
        context_id = ContextId(str(run.context_id))
        for label, program in _PROGRAMS:
            # Loading a script clears what the server received before it.
            inference.load(
                (program,) if program is _FINISH_PROGRAM else (program, "Done.")
            )
            request = f"Run the {label} program."
            async with anyio.create_task_group() as group:
                group.start_soon(converse, host, str(context_id), request)
                if label == "wait":
                    # The slow command ends only after the request that
                    # starts the waiting code has stated it running.
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        while not inference.received_payloads:
                            await anyio.sleep(0.05)
                    _release_slow_command(host.store_root, context_id)
            opening = _opening_request(inference.received_payloads, request)
            rows[label] = _rows(opening)
            list_rows[label] = list(_list_rows(opening))
        probes = await host.read(
            read_written_json_object, context_id, context="handle row run output"
        )
        state = await host.read(read_test_context_state, context_id)
        records: JsonObject = {
            name: state.operations.require(
                OperationId(str(probes[f"{name}_operation_id"]))
            )
            .public_record()
            .model_dump(mode="json")
            for name in ("quick", "slow")
        }
    return {
        "rows": rows,
        "list_rows": list_rows,
        "probes": probes,
        "records": records,
    }


async def _observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[
    dict[str, dict[str, dict[str, str]]],
    dict[str, list[str]],
    JsonObject,
    dict[str, OperationRecord],
]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _follow_the_handles(attempt_root, monkeypatch),
    )
    rows = observation["rows"]
    list_rows = observation["list_rows"]
    probes = observation["probes"]
    records = observation["records"]
    assert isinstance(rows, dict)
    assert isinstance(list_rows, dict)
    assert isinstance(probes, dict)
    assert isinstance(records, dict)
    by_label: dict[str, dict[str, dict[str, str]]] = {}
    for label, label_rows in rows.items():
        assert isinstance(label_rows, dict)
        by_label[label] = {
            str(name): {str(key): str(value) for key, value in row.items()}
            for name, row in label_rows.items()
            if isinstance(row, dict)
        }
    list_by_label: dict[str, list[str]] = {}
    for label, label_rows in list_rows.items():
        assert isinstance(label_rows, list)
        list_by_label[label] = [str(row) for row in label_rows]
    return (
        by_label,
        list_by_label,
        probes,
        {
            name: OperationRecord.model_validate(record)
            for name, record in records.items()
        },
    )


@pytest.mark.anyio
async def test_a_handle_row_follows_its_operation_through_a_run(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows, _list_rows_by_label, probes, records = await _observation(
        module_temp_root, monkeypatch
    )
    assert records["quick"].outcome is OperationOutcome.SUCCEEDED
    assert records["slow"].outcome is OperationOutcome.SUCCEEDED
    assert records["quick"].deadline_at is None
    assert records["slow"].deadline_at is not None

    # A bound Handle is listed while its name is bound, through its ending and
    # through the read of its result; an unbound name has no row.
    for label in _labels("untouched-1", "unbind-quick"):
        assert {"quick_job", "slow_job"} <= set(rows[label]), (label, rows[label])
    for label in _labels("untouched-5", "finish"):
        assert "quick_job" not in rows[label], (label, rows[label])
        assert "slow_job" in rows[label], (label, rows[label])

    # The slow command runs until the waiting program saw it end, and every
    # later row states how it ended; its result is never read.
    for label in _labels("untouched-1", "wait"):
        assert rows[label]["slow_job"]["status"] == "running", (label, rows[label])
    for label in _labels("untouched-3", "finish"):
        assert rows[label]["slow_job"]["status"] == "succeeded", (label, rows[label])
    # A settled result nobody awaited says so; a running one has no result.
    for label in _labels("untouched-1", "wait"):
        assert "result" not in rows[label]["slow_job"], (label, rows[label])
    for label in _labels("untouched-3", "finish"):
        assert rows[label]["slow_job"]["result"] == "unread", (label, rows[label])

    # The quick command has ended in every row; its row says it was read once
    # the code read its result.
    read_after = _labels("untouched-4", "unbind-quick")
    for label in _labels("untouched-1", "unbind-quick"):
        quick = rows[label]["quick_job"]
        assert quick["status"] == "succeeded", (label, quick)
        assert quick.get("result") == (None if label in read_after else "unread"), (
            label,
            quick,
        )

    # state() in a program's code returns what that inference's row states.
    for key in ("a", "b", "c"):
        probe = json_field(probes, key, context="handle row probes")
        for name, public_path in (("quick", "quick_job"), ("slow", "slow_job")):
            reported = json_field(probe, name, context=f"handle row probes.{key}")
            row = rows[f"probe-{key}"][public_path]
            # A present reference is not stated in the row.
            assert reported["reference"] == row.get("reference", "present"), (
                key,
                name,
            )
            unread = row["status"] != "running" and not reported["read"]
            assert (row.get("result") == "unread") is unread, (key, name)

    assert probes["quick_value"] is not None


@pytest.mark.anyio
async def test_a_list_of_handles_is_stated_once_for_the_list(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HRO-FLAT-CONTAINER-IS-ONE-TALLY through a real Agent run."""

    rows, list_rows, probes, _records = await _observation(
        module_temp_root, monkeypatch
    )
    assert json_field(probes, "held", context="handle row probes") == {"commands": 2}

    # The list has one row and no element has one of its own.
    stated = list_rows["untouched-6"]
    assert len(stated) == 1, stated
    assert stated[0].startswith("batch:"), stated
    assert not any(name.startswith("batch[") for name in rows["untouched-6"])
