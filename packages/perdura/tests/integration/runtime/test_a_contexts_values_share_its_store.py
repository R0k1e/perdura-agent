"""A Context's Python values and long text live in its one content-addressed store.

On a real Host a CodeRun leaves a large variable, a value and a long text
body; they are in the store, indexed, and readable after two restarts. A
Context upgraded from before values were content-addressed adopts its old
value directory on first open, to the same result whichever step a kill
interrupts, and a later open adopts nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from hashlib import sha256
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import perdura.infra.runtime.value_adoption as value_adoption
import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
    wait_for_context_state,
)
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
    context_store_root,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
    LegacyValue,
    legacy_values_root,
)
from perdura.infra.runtime.sandbox.python_value import materialize_python_value
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.rows import VALUE
from perdura.kernel.context.value_commands import ADOPT_VALUES
from perdura.kernel.context.value_index import StoredValue, ValueKind
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.python_value import (
    PYTHON_VALUE_FORMAT_ID,
    PYTHON_VALUE_FORMAT_REVISION,
    PythonValueCorrupt,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.command_registry import CommandFingerprint
from perdura.kernel.messaging.row_commands import CommittedCommand
from perdura.kernel.messaging.rows import RowStore, Transaction
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, LogPosition, OccurredAt

pytestmark = pytest.mark.anyio

_LONG_TEXT = "L" * 40_000

_KEEP = (
    "big_value = {'rows': list(range(60000))}\n"
    "sent = await me.dashboard.send(text='L' * 40000)\n"
    "report = {'sent': repr(sent)}\n" + written_report_return()
)
_READ = (
    "agent = me.get(me.context_id)\n"
    "mail = await agent.search('LLLLLLLL', plane='messages', limit=1)\n"
    "kept = await me.history(refs=[mail[0]['message_id']])\n"
    "report = {'rows': len(big_value['rows']), 'kept': kept}\n"
    + written_report_return()
)

_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "persisted"
    / "released_step_work_1"
    / "three_steps"
)


def _stored(store_root: Path, context_id: ContextId) -> dict[str, bytes]:
    root = context_resources_root(store_root, context_id) / "sha256"
    return {path.name: path.read_bytes() for path in sorted(root.glob("*/*"))}


async def test_values_and_long_text_survive_two_restarts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (code_tool_turn("Keep values.", _KEEP), code_tool_turn("Read.", _READ))
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Keep values")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda current: len(current.code_run_ends) == 1
                and parked(current),
                what="the keeping CodeRun to settle",
            )
            context_id = ContextId(context)
            state = await view_context(
                host_server_state(host.app).services.runtime, context_id
            )
        stored = _stored(tmp_path, context_id)
        text_digest = sha256(_LONG_TEXT.encode()).hexdigest()
        assert stored[text_digest] == _LONG_TEXT.encode()
        kinds = {entry.kind for entry in state.values if isinstance(entry, StoredValue)}
        assert kinds == {ValueKind.LONG_TEXT, ValueKind.PYTHON_VALUE}
        assert all(entry.digest in stored for entry in state.values)
        assert not legacy_values_root(context_store_root(tmp_path, context_id)).exists()

        async with open_lane_host(tmp_path):
            pass
        async with open_lane_host(tmp_path) as host:
            await post_directed_message(host, context, "Read them back")
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda current: len(current.code_run_ends) == 2
                and parked(current),
                what="the reading CodeRun to settle",
            )
            assert all(
                item.outcome is CodeRunOutcome.SUCCEEDED
                for item in settled.code_run_ends
            ), [(item.outcome, item.detail) for item in settled.code_run_ends]
            report = await read_written_json_object(
                tmp_path, context_id, context="values read back"
            )
    assert report["rows"] == 60000
    assert _LONG_TEXT in json.dumps(report["kept"])
    values = FilesystemPythonValueRepository(context_store_root(tmp_path, context_id))
    for entry in state.values:
        if isinstance(entry, StoredValue) and entry.kind is ValueKind.LONG_TEXT:
            assert values.read_text(entry.ref) == _LONG_TEXT


def _legacy_value(context_root: Path, name: str, payload: bytes, encoding: str) -> str:
    python_value_id = sha256(name.encode()).hexdigest()
    directory = legacy_values_root(context_root) / python_value_id
    directory.mkdir(parents=True)
    (directory / "value-graph.cloudpickle").write_bytes(payload)
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "format_id": PYTHON_VALUE_FORMAT_ID,
                "format_revision": PYTHON_VALUE_FORMAT_REVISION,
                "python_value_id": python_value_id,
                "encoding": encoding,
                "byte_size": len(payload),
                "checksum": sha256(payload).hexdigest(),
                "producer": {"kind": "code_run", "producer_id": name},
                "slot": "code_return_value",
                "created_at": 1.0,
            }
        )
    )
    return python_value_id


def _prepare_upgraded_store(root: Path) -> tuple[ContextId, dict[str, bytes]]:
    identity = json.loads((_FIXTURE / "identities.json").read_text())
    shutil.copytree(_FIXTURE / "instance", root)
    context_id = ContextId(identity["context_id"])
    owner = context_store_root(root, context_id)
    for name in ("workspace", "shared", "resources"):
        (owner / name).mkdir(exist_ok=True)
    graph = dump_namespace({"kept": ["before", 1]})
    text = ("old long text " * 4000).encode()
    values = {
        _legacy_value(owner, "graph", graph, "cloudpickle_value_graph"): graph,
        _legacy_value(owner, "text", text, "utf8_text"): text,
    }
    # An interrupted write of the old layout never published.
    (legacy_values_root(owner) / ".staging-unpublished").mkdir()
    return context_id, values


async def test_the_values_a_release_kept_outlive_the_next_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the released Steps, calls and creations wrote is all still read."""

    released = _FIXTURE.parent / "delegated"
    shutil.copytree(released / "instance", tmp_path, dirs_exist_ok=True)
    context_id = ContextId(
        json.loads((released / "identities.json").read_text())["personal_id"]
    )
    owner = context_store_root(tmp_path, context_id)
    values = {
        path.parent.name: path.read_bytes()
        for path in legacy_values_root(owner).glob("*/value-graph.cloudpickle")
    }
    assert values

    turns = (code_tool_turn("Wait for more.", PARK_PROGRAM),)
    async with (
        scripted_inference(tmp_path, monkeypatch, turns),
        open_lane_host(tmp_path) as host,
    ):
        await converse(host, str(context_id), "Go on")

    repository = FilesystemPythonValueRepository(owner)
    for python_value_id, payload in values.items():
        reference = PythonValueRef(python_value_id=PythonValueId(python_value_id))
        assert repository.read(reference).payload == payload


async def test_the_first_bytes_put_after_a_restart_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Context asked nothing yet is given a file before any other request."""

    turns = (code_tool_turn("Wait for more.", PARK_PROGRAM),)
    async with (
        scripted_inference(tmp_path, monkeypatch, turns),
        open_lane_host(tmp_path) as host,
    ):
        context_id = ContextId(await personal_context_id(host))
        await converse(host, str(context_id), "Say something")
    abandoned = ContentAddressedResourceStore(
        context_resources_root(tmp_path, context_id)
    ).put(b"put for a fact that was never committed")
    (left,) = context_resources_root(tmp_path, context_id).glob(
        f"sha256/*/{abandoned.digest}"
    )
    os.utime(left, (1.0, 1.0))

    async with open_lane_host(tmp_path) as host:
        runtime = host_server_state(host.app).services.runtime
        await runtime.contexts.now(context_id)
        resources = runtime.context_resource_service(context_id)
        resource_id = await resources.register(
            idempotency_key=IdempotencyKey("first-bytes"),
            data=b"the first bytes",
            media_type="text/plain",
            occurred_at=OccurredAt(1.0),
        )
        assert await resources.read(resource_id) == b"the first bytes"
        assert str(abandoned.digest) not in _stored(tmp_path, context_id)


def _adoptions(database: Path) -> int:
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        return int(
            db.execute(
                "SELECT count(*) FROM message_log WHERE name = 'value.adopted'"
            ).fetchone()[0]
        )


def _index(database: Path) -> tuple[str, ...]:
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        return tuple(
            key
            for (key,) in db.execute(
                "SELECT key FROM object WHERE kind = ? ORDER BY key", (VALUE.name,)
            )
        )


def _adopting_host(root: Path, connection: Connection, cut: str) -> None:
    context_id = ContextId(
        json.loads((_FIXTURE / "identities.json").read_text())["context_id"]
    )
    with pytest.MonkeyPatch.context() as monkeypatch:
        if cut == "stored":
            original_put = value_adoption.store_legacy_values

            def put(context_root: Path, values: tuple[LegacyValue, ...]) -> None:
                original_put(context_root, values)
                hold_host_at_cut(connection, b"stored")

            monkeypatch.setattr(value_adoption, "store_legacy_values", put)
        else:

            def remove(context_root: Path) -> None:
                hold_host_at_cut(connection, b"indexed")

            monkeypatch.setattr(value_adoption, "remove_legacy_values", remove)

        async def run() -> None:
            app = create_test_http_app(root)
            async with app.router.lifespan_context(app):
                await host_server_state(app).services.runtime.require_owner(context_id)
                raise AssertionError("The Host never reached its adoption cut")

        asyncio.run(run())


@pytest.mark.parametrize("cut", ["stored", "indexed"])
async def test_old_values_are_adopted_once_whatever_a_kill_interrupts(
    tmp_path: Path, cut: str
) -> None:
    root = tmp_path / "instance"
    context_id, values = _prepare_upgraded_store(root)
    owner = context_store_root(root, context_id)
    database = context_store_path(root, context_id)

    assert (await kill_host_at_cut(_adopting_host, root, cut)).decode() == cut
    assert legacy_values_root(owner).is_dir()
    assert set(values) <= {path.name for path in legacy_values_root(owner).iterdir()}
    assert _adoptions(database) == (0 if cut == "stored" else 1)
    await _adopts_each_value_once(root, context_id, values)


@pytest.mark.parametrize("recorded", [False, True])
async def test_a_host_stopped_inside_the_adoption_ends_and_loses_no_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    root = tmp_path / "instance"
    context_id, values = _prepare_upgraded_store(root)
    execute = SQLiteMessageLog.execute
    inside = anyio.Event()

    async def cut_off[TxT: Transaction](
        log: SQLiteMessageLog,
        command: Command,
        fingerprint: CommandFingerprint,
        run: Callable[[RowStore, LogPosition], TxT],
    ) -> CommittedCommand[TxT]:
        if command.name != ADOPT_VALUES:
            return await execute(log, command, fingerprint, run)
        if recorded:
            await execute(log, command, fingerprint, run)
        inside.set()
        await anyio.sleep_forever()

    with monkeypatch.context() as stopping:
        stopping.setattr(SQLiteMessageLog, "execute", cut_off)
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app), anyio.create_task_group() as opens:
            runtime = host_server_state(app).services.runtime
            opens.start_soon(runtime.require_owner, context_id)
            await inside.wait()
            opens.cancel_scope.cancel()

    assert _adoptions(context_store_path(root, context_id)) == int(recorded)
    assert set(values) <= {
        path.name
        for path in legacy_values_root(context_store_root(root, context_id)).iterdir()
    }
    await _adopts_each_value_once(root, context_id, values)


async def _adopts_each_value_once(
    root: Path, context_id: ContextId, values: dict[str, bytes]
) -> None:
    owner = context_store_root(root, context_id)
    database = context_store_path(root, context_id)
    for _ in range(2):
        await _open_once(root, context_id)
        assert not legacy_values_root(owner).exists()
        assert _adoptions(database) == 1

    stored = _stored(root, context_id)
    index = _index(database)
    repository = FilesystemPythonValueRepository(owner)
    for python_value_id, payload in values.items():
        digest = sha256(payload).hexdigest()
        assert stored[digest] == payload
        assert any(python_value_id in key and digest in key for key in index)
        # A reference recorded before values carried their digest.
        reference = PythonValueRef(python_value_id=PythonValueId(python_value_id))
        assert repository.fingerprint(reference) == digest
    graph_id = next(
        identity for identity, payload in values.items() if payload.startswith(b"\x80")
    )
    assert materialize_python_value(
        repository.read(PythonValueRef(python_value_id=PythonValueId(graph_id)))
    ) == {"kept": ["before", 1]}


async def test_a_value_that_does_not_read_stays_beside_the_adopted_ones(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    context_id, values = _prepare_upgraded_store(root)
    owner = context_store_root(root, context_id)
    sound, unread = values
    damaged = _legacy_value(owner, "damaged", b"as written", "utf8_text")
    payload = legacy_values_root(owner) / damaged / "value-graph.cloudpickle"
    payload.write_bytes(b"not so now")
    manifest = legacy_values_root(owner) / unread / "manifest.json"
    readable = manifest.rename(tmp_path / "manifest.json")
    # Opening a link to itself fails, though something is there.
    manifest.symlink_to(manifest)
    repository = FilesystemPythonValueRepository(owner)

    await _open_once(root, context_id)

    for python_value_id in (unread, damaged):
        with pytest.raises(PythonValueCorrupt, match=python_value_id):
            repository.read(
                PythonValueRef(python_value_id=PythonValueId(python_value_id))
            )
    reference = PythonValueRef(python_value_id=PythonValueId(sound))
    assert repository.read(reference).payload == values[sound]

    manifest.unlink()
    readable.rename(manifest)
    await _open_once(root, context_id)

    reference = PythonValueRef(python_value_id=PythonValueId(unread))
    assert repository.read(reference).payload == values[unread]
    assert payload.read_bytes() == b"not so now"


async def _open_once(root: Path, context_id: ContextId) -> None:
    app = create_test_http_app(root)
    async with app.router.lifespan_context(app):
        await host_server_state(app).services.runtime.require_owner(context_id)
