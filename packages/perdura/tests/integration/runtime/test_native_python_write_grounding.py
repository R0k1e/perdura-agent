"""Native Python writes compare the file's bytes with the Context's observations."""

import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    permitted_personal_context,
    post_directed_message,
)
from helpers.first_version_store import (
    remove_grounded_write_projection,
    remove_pending_event_projection,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.infra.persistence.context.layout import (
    context_store_path,
    context_workspace_root,
)
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.message_log import CURRENT_MESSAGE_LOG_GENERATION
from perdura.infra.persistence.message_log.schema import read_store_generation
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

_SHOW_ALIAS = """from pathlib import Path
await show(path=str(Path(me.workspace) / 'alias.txt'))
"""

_WRITE_SHOWN = """from pathlib import Path
try:
    (Path(me.workspace) / 'alias.txt').write_bytes(b'blind')
except PermissionError as error:
    assert 'Write refused before any change' in str(error), str(error)
else:
    raise AssertionError('The observation moved with the alias')
(Path(me.workspace) / 'shown.txt').write_bytes(b'shown edit')
"""

_READ_WRITE_BINARY = """from pathlib import Path
path = Path(me.workspace) / 'existing.txt'
assert path.read_bytes() == bytes([255, 0, 254])
path.write_bytes(b'observed')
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
        code_tool_turn("Observe the file through its alias.", _SHOW_ALIAS),
        "Shown.",
        code_tool_turn("Edit only the file observed.", _WRITE_SHOWN),
        "Checked alias.",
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
            shown = workspace / "shown.txt"
            unshown = workspace / "unshown.txt"
            alias = workspace / "alias.txt"
            shown.write_bytes(b"same contents")
            unshown.write_bytes(b"same contents")
            alias.symlink_to(shown)
            _assert_succeeded(
                await _run_code(host, owner, "Observe alias", "Shown.", 5)
            )
            alias.unlink()
            alias.symlink_to(unshown)
            checked = await _run_code(host, owner, "Check alias", "Checked alias.", 6)
            assert unshown.read_bytes() == b"same contents"
            assert shown.read_bytes() == b"shown edit"
            _assert_succeeded(checked)


def _as_revision_four(database: Path) -> None:
    """Revision four held the same Operations but no derived version partition."""
    with closing(sqlite3.connect(database)) as connection, connection:
        remove_pending_event_projection(connection)
        remove_grounded_write_projection(connection)
        connection.execute("PRAGMA user_version = 4")
    assert read_store_generation(database) == 4


@pytest.mark.parametrize("upgrade_from_v4", [False, True], ids=["restart", "upgrade"])
async def test_native_python_keeps_known_byte_versions_across_host_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upgrade_from_v4: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    turns = (
        code_tool_turn("Read the file and edit the version read.", _READ_WRITE_BINARY),
        "Edited.",
        code_tool_turn("Edit the last version we wrote.", _WRITE_KNOWN),
        "Updated.",
        code_tool_turn("Edit the older known version.", _WRITE_KNOWN),
        "Older edited.",
        code_tool_turn("Attempt an unobserved overwrite.", _DENY_UNKNOWN),
        "Checked unknown bytes.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            owner = await permitted_personal_context(host)
            workspace = context_workspace_root(tmp_path, ContextId(owner))
            existing = workspace / "existing.txt"
            existing.write_bytes(bytes([255, 0, 254]))
            _assert_succeeded(await _run_code(host, owner, "Edit", "Edited.", 1))
            assert existing.read_bytes() == b"observed"
        database = context_store_path(tmp_path, ContextId(owner))
        instance_database = instance_message_log_path(tmp_path)
        if upgrade_from_v4:
            _as_revision_four(database)
            with closing(sqlite3.connect(instance_database)) as connection, connection:
                connection.execute("PRAGMA user_version = 4")
        async with open_lane_host(tmp_path) as host:
            assert read_store_generation(database) == CURRENT_MESSAGE_LOG_GENERATION
            assert (
                read_store_generation(instance_database)
                == CURRENT_MESSAGE_LOG_GENERATION
            )
            await host_server_state(host.app).services.runtime.current(ContextId(owner))
            restored = await wait_for_context_state(
                host_server_state(host.app),
                context_id=owner,
                predicate=lambda state: len(state.code_runs.settled) == 1,
                what="the committed CodeRun to survive store admission",
            )
            versions = {
                (version.path, version.sha256)
                for version in restored.grounded_write_versions
            }
            assert {
                (str(existing.resolve()), sha256(content).hexdigest())
                for content in (bytes([255, 0, 254]), b"observed")
            } <= versions
            _assert_succeeded(await _run_code(host, owner, "Update", "Updated.", 2))
            assert existing.read_bytes() == b"updated"
            # Restore an earlier known binary version without reading it first.
            existing.write_bytes(bytes([255, 0, 254]))
            _assert_succeeded(
                await _run_code(host, owner, "Edit older", "Older edited.", 3)
            )
            assert existing.read_bytes() == b"updated"
            existing.write_bytes(b"new external content")
            checked = await _run_code(
                host, owner, "Check unknown", "Checked unknown bytes.", 4
            )
            assert existing.read_bytes() == b"new external content"
            _assert_succeeded(checked)
