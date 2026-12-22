"""Python I/O grounds byte versions across Steps and restored executions."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.conversation_runs import converse, run_steps
from helpers.execution_path import native_execution
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_field,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.files")

_SAME_STEP = execute_python_turn(
    "Reading and editing byte versions.",
    """import posix
from pathlib import Path

report = {}
for name, original in [("crlf", b"one\\r\\ntwo\\r\\n"), ("binary", b"\\xff\\xfe\\x00")]:
    path = Path(me.workspace) / (name + ".bin")
    descriptor = posix.open(str(path), posix.O_WRONLY | posix.O_CREAT | posix.O_TRUNC, 0o600)
    posix.write(descriptor, original)
    posix.close(descriptor)
    observed = path.read_bytes()
    alias = Path(me.workspace) / (name + "-alias.bin")
    alias.symlink_to(path)
    alias.write_bytes(b"second")
    second = path.read_bytes()
    descriptor = posix.open(str(path), posix.O_WRONLY | posix.O_TRUNC)
    posix.write(descriptor, original)
    posix.close(descriptor)
    path.write_bytes(b"third")
    third = path.read_bytes()
    protected = Path(me.workspace) / (name + "-protected.bin")
    descriptor = posix.open(str(protected), posix.O_WRONLY | posix.O_CREAT | posix.O_TRUNC, 0o600)
    posix.write(descriptor, original)
    posix.close(descriptor)
    known = protected.read_bytes()
    descriptor = posix.open(str(protected), posix.O_WRONLY | posix.O_TRUNC)
    posix.write(descriptor, b"unknown external version")
    posix.close(descriptor)
    refusal = None
    try:
        protected.write_bytes(b"must not overwrite")
    except PermissionError as error:
        refusal = type(error).__name__
    report[name] = { "observed": observed.hex(), "second": second.hex(), "third": third.hex(), "refusal": refusal, "retained": protected.read_bytes().hex()}
"""
    + written_report_return(),
)


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The queued probe writes and reads fixed binary fixtures, checks an outside byte version change, and writes a JSON observation; it launches no process or dependency acquisition.",
)
async def test_python_read_then_edit_keeps_known_versions_and_refuses_unknown_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "same-step"
    async with scripted_agent_host(
        store_root=store_root, monkeypatch=monkeypatch, responses=(_SAME_STEP,)
    ) as (client, _inference):
        completed = await execute_agent_program(client, "edit observed byte versions")
        report = await read_written_json_object(
            store_root,
            ContextId(completed.context_id),
            context="byte version report",
        )
    for name, original in (("crlf", b"one\r\ntwo\r\n"), ("binary", b"\xff\xfe\x00")):
        row = json_field(report, name, context="byte version result")
        assert row["observed"] == original.hex()
        assert row["second"] == b"second".hex()
        assert row["third"] == b"third".hex()
        assert row["refusal"] == "PermissionError"
        assert row["retained"] == b"unknown external version".hex()


_FIRST_EXECUTION = execute_python_turn(
    "Observing an existing byte version.",
    """import posix
from pathlib import Path

for name, original in [("crlf", b"before\\r\\n"), ("binary", b"\\xff\\x00")]:
    path = Path(me.workspace) / (name + ".bin")
    descriptor = posix.open(str(path), posix.O_WRONLY | posix.O_CREAT | posix.O_TRUNC, 0o600)
    posix.write(descriptor, original)
    posix.close(descriptor)
    observed = path.read_bytes()
(Path(me.workspace) / "created.bin").write_bytes(b"created without a read")
"""
    + return_expression("True"),
)

_LATER_EXECUTION = execute_python_turn(
    "Editing the versions observed before residency ended.",
    """from pathlib import Path

report = {}
for name in ("crlf", "binary", "created"):
    path = Path(me.workspace) / (name + ".bin")
    path.write_bytes(b"after restore\\r\\n")
    report[name] = path.read_bytes().hex()
"""
    + written_report_return(),
)


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The queued probes read and overwrite fixed fixture files across recovered residency and report the resulting bytes; they launch no process or dependency acquisition.",
)
async def test_python_read_grounds_a_later_execution_after_residency_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "restored"
    async with scripted_agent_host(
        store_root=store_root, monkeypatch=monkeypatch, responses=(_FIRST_EXECUTION,)
    ) as (client, _inference):
        first = await execute_agent_program(client, "observe versions for later work")
    context_id = ContextId(first.context_id)
    async with (
        scripted_inference(store_root, monkeypatch, (_LATER_EXECUTION,)),
        open_lane_host(store_root) as host,
    ):
        resumed_run = await converse(
            host, first.context_id, "Continue by editing the observed files."
        )
        resumed_steps = await run_steps(host, first.context_id, resumed_run)
        assert [step.status for step in resumed_steps] == ["succeeded"]
        completed = await wait_for_context_completion(
            host.sdk, SDKContextId(first.context_id)
        )
        assert isinstance(completed, Success), completed
        assert completed.unwrap().error is None
        report = await read_written_json_object(
            store_root,
            context_id,
            context="restored byte version report",
            step_index=None if native_execution() else 1,
        )
    assert report["crlf"] == b"after restore\r\n".hex()
    assert report["binary"] == b"after restore\r\n".hex()
    assert report["created"] == b"after restore\r\n".hex()


_SHOW_ALIAS = execute_python_turn(
    "Observing one file through an alias.",
    """import posix
from pathlib import Path

observed = Path(me.workspace) / "observed.txt"
unobserved = Path(me.workspace) / "unobserved.txt"
for path in (observed, unobserved):
    descriptor = posix.open(str(path), posix.O_WRONLY | posix.O_CREAT | posix.O_TRUNC, 0o600)
    posix.write(descriptor, b"identical bytes")
    posix.close(descriptor)
alias = Path(me.workspace) / "alias.txt"
alias.symlink_to(observed)
await show(path=str(alias))""",
)

_RETARGET_ALIAS = execute_python_turn(
    "Checking that an observation stays with its original file.",
    """import posix
from pathlib import Path

observed = Path(me.workspace) / "observed.txt"
unobserved = Path(me.workspace) / "unobserved.txt"
alias = Path(me.workspace) / "alias.txt"
posix.unlink(str(alias))
posix.symlink(str(unobserved), str(alias))
refusal = None
try:
    alias.write_bytes(b"must not overwrite")
except PermissionError as error:
    refusal = type(error).__name__
observed.write_bytes(b"observed edit")
report = {"refusal": refusal, "unobserved": unobserved.read_bytes().hex(), "observed": observed.read_bytes().hex()}
"""
    + written_report_return(),
)


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The queued probes create fixed files and a symlink, call show, retarget the symlink, and report the write refusal; they launch no process or dependency acquisition.",
)
async def test_show_alias_retarget_does_not_transfer_a_canonical_byte_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "show-alias"
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_SHOW_ALIAS, _RETARGET_ALIAS),
    ) as (client, _inference):
        completed = await execute_agent_program(
            client,
            "edit only the file observed",
            permissions=owned_context_permissions(),
        )
        report = await read_written_json_object(
            store_root,
            ContextId(completed.context_id),
            context="show alias byte identity",
            step_index=1,
        )
    assert report["refusal"] == "PermissionError"
    assert report["unobserved"] == b"identical bytes".hex()
    assert report["observed"] == b"observed edit".hex()
