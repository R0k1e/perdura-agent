"""Native Python writes compare the file's bytes with the Context's observations."""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    permitted_personal_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_DENY_UNKNOWN = """from pathlib import Path
path = Path(me.workspace) / 'existing.txt'
try:
    path.write_bytes(b'blind')
except PermissionError as error:
    assert 'Write refused before any change' in str(error), str(error)
else:
    raise AssertionError('Unobserved bytes were writable')
"""

_CREATE = """from pathlib import Path
(Path(me.workspace) / 'new.txt').write_bytes(b'created')
"""

_READ_WRITE = """from pathlib import Path
path = Path(me.workspace) / 'existing.txt'
assert path.read_bytes() == b'initial'
path.write_bytes(b'observed')
"""

_WRITE_KNOWN = """from pathlib import Path
(Path(me.workspace) / 'existing.txt').write_bytes(b'updated')
"""


async def _run_code(
    host: LaneHost, owner: str, request: str, note: str, count: int
) -> CodeRunSettlement:
    await post_directed_message(host, owner, request)
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=owner,
        predicate=lambda snapshot: len(snapshot.code_runs.settled) == count
        and any(record.text == note for record in snapshot.code_runs.notes),
        what=f"the CodeRun for {request!r} and its answer to settle",
    )
    return state.code_runs.settled[-1]


def _assert_succeeded(settled: CodeRunSettlement) -> None:
    assert settled.outcome is CodeRunOutcome.SUCCEEDED, (
        settled.detail,
        settled.traceback,
    )


async def test_native_python_refuses_an_unread_existing_file_without_mutating_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    turns = (
        code_tool_turn("Create a new file.", _CREATE),
        "Created.",
        code_tool_turn("Attempt the unobserved overwrite.", _DENY_UNKNOWN),
        "Checked unknown bytes.",
        code_tool_turn("Read the file and edit the version read.", _READ_WRITE),
        "Edited.",
        code_tool_turn("Edit the version we wrote.", _WRITE_KNOWN),
        "Updated.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            owner = await permitted_personal_context(host)
            workspace = context_workspace_root(tmp_path, ContextId(owner))
            existing = workspace / "existing.txt"
            existing.write_bytes(b"initial")
            _assert_succeeded(await _run_code(host, owner, "Create", "Created.", 1))
            assert (workspace / "new.txt").read_bytes() == b"created"
            checked = await _run_code(
                host, owner, "Check unknown", "Checked unknown bytes.", 2
            )
            assert existing.read_bytes() == b"initial"
            _assert_succeeded(checked)
            _assert_succeeded(await _run_code(host, owner, "Edit", "Edited.", 3))
            assert existing.read_bytes() == b"observed"
            _assert_succeeded(await _run_code(host, owner, "Update", "Updated.", 4))
            assert existing.read_bytes() == b"updated"


async def test_native_python_keeps_known_byte_versions_across_host_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    turns = (
        code_tool_turn("Read the file and edit the version read.", _READ_WRITE),
        "Edited.",
        code_tool_turn("Edit the older known version.", _WRITE_KNOWN),
        "Updated.",
        code_tool_turn("Attempt an unobserved overwrite.", _DENY_UNKNOWN),
        "Checked unknown bytes.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            owner = await permitted_personal_context(host)
            workspace = context_workspace_root(tmp_path, ContextId(owner))
            existing = workspace / "existing.txt"
            existing.write_bytes(b"initial")
            _assert_succeeded(await _run_code(host, owner, "Edit", "Edited.", 1))
            assert existing.read_bytes() == b"observed"
        # An earlier known version remains known. Replace the resident process
        # and restore those exact bytes without letting the Agent read them.
        existing.write_bytes(b"initial")
        async with open_lane_host(tmp_path) as host:
            _assert_succeeded(await _run_code(host, owner, "Update", "Updated.", 2))
            assert existing.read_bytes() == b"updated"
            existing.write_bytes(b"new external content")
            checked = await _run_code(
                host, owner, "Check unknown", "Checked unknown bytes.", 3
            )
            assert existing.read_bytes() == b"new external content"
            _assert_succeeded(checked)
