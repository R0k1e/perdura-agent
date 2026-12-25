"""SIGKILL cannot turn an unpublished SQLite file into an Instance refusal."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import httpx
import perdura.infra.persistence.message_log.generation_materialization as materialization
import perdura.infra.persistence.message_log.generation_upgrade as generation_upgrade
import perdura.infra.persistence.message_log.schema as schema
import perdura.infra.persistence.message_log.sqlite as sqlite_adapter
import pytest
from helpers.context_view import ContextView, view_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import execute_python_turn
from helpers.recorded_run import run_and_record
from helpers.sqlite_transaction import sqlite_transaction
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    SyscallResult,
)
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_upgrade_snapshot_staging_root,
)
from perdura.infra.persistence.instance.upgrade_snapshot import (
    restore_upgrade_snapshot,
    take_upgrade_snapshot,
)
from perdura.infra.persistence.message_log import object_rows
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.infra.persistence.message_log.released_upgrade import (
    namespace_owner as released_namespace_owner,
)
from perdura.infra.runtime.sandbox import process_ipc
from perdura.kernel.context.metadata_commands import CHANGE_CONTEXT_METADATA
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.operation.result_storage import ResultValueRef
from perdura.kernel.resource.models import canonical_resource_locator
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OperationId,
)
from pydantic import BaseModel, ConfigDict

_CREATE = {"name": "crash creation"}
_HEADERS = {"Idempotency-Key": "crash-context-create"}


def _web_request_step(origin: WireRecordingOrigin):
    return execute_python_turn(
        "Read one large body from the local origin.",
        f"got = await web.request('GET', {origin.url('/large')!r})\n"
        "response = await got.get()\n"
        "assert response['status_code'] == 200\n"
        "True  # perdura-test: report returned",
    )


_REPLY_PROBE_TEXT = "A sandbox reply crash keeps this one effect."
_REPLY_STEP = execute_python_turn(
    "Post one message and then return.",
    f"await me.dashboard.send(text={_REPLY_PROBE_TEXT!r})\nTrue  # perdura-test: report returned",
)


class _TransactionCut(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    previous_position: int
    command_id: CommandId
    fingerprint: CommandFingerprint
    receipt: AppendReceipt


def _test_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    source = schema.CURRENT_MESSAGE_LOG_GENERATION
    target = source + 1

    def upgrade(connection: sqlite3.Connection) -> None:
        connection.execute(f"PRAGMA user_version = {target}")

    monkeypatch.setattr(generation_upgrade, "CURRENT_MESSAGE_LOG_GENERATION", target)
    chain = generation_upgrade.build_generation_migrator_chain(
        (
            generation_upgrade.GenerationMigrator(
                from_generation=source, to_generation=target, upgrade=upgrade
            ),
        ),
        baseline=source,
        current=target,
    )
    monkeypatch.setattr(
        generation_upgrade,
        "build_generation_migrator_chain",
        lambda *args, **kwargs: chain,
    )
    monkeypatch.setattr(schema, "CURRENT_MESSAGE_LOG_GENERATION", target)
    monkeypatch.setattr(sqlite_adapter, "CURRENT_MESSAGE_LOG_GENERATION", target)
    _target_structure(monkeypatch, target)


def _store_writer(root: Path, connection: Connection, cut: str) -> None:
    armed = False
    with pytest.MonkeyPatch.context() as monkeypatch:
        if cut == "creation":
            original = sqlite_adapter.publish_owned_reservation

            def publish(
                temporary: Path, target: Path, identity: tuple[int, int]
            ) -> None:
                if armed and target.parent.parent.name == "contexts":
                    hold_host_at_cut(
                        connection, str(temporary.relative_to(root)).encode()
                    )
                original(temporary, target, identity)

            monkeypatch.setattr(sqlite_adapter, "publish_owned_reservation", publish)
        else:
            _test_upgrade(monkeypatch)
            original_apply = materialization.apply_generation_plan

            def apply(target: Path, plan: generation_upgrade.UpgradePlan) -> None:
                original_apply(target, plan)
                if target.parent.parent.name == "contexts":
                    hold_host_at_cut(connection, str(target.relative_to(root)).encode())

            monkeypatch.setattr(materialization, "apply_generation_plan", apply)

        async def run() -> None:
            nonlocal armed
            app = create_test_http_app(root)
            async with app.router.lifespan_context(app):
                armed = True
                async with httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://perdura.test",
                ) as http:
                    response = await http.post(
                        "/ui-api/v1/contexts", json=_CREATE, headers=_HEADERS
                    )
                    raise AssertionError(f"Writer never reached cut: {response.text}")

        asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["creation", "upgrade"])
async def test_a_killed_store_writer_reopens_the_same_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    root = tmp_path / "instance"
    if cut == "upgrade":
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            pass
    residue = root / (await kill_host_at_cut(_store_writer, root, cut)).decode()
    assert residue.is_file()
    if cut == "upgrade":
        _test_upgrade(monkeypatch)
    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(reopened)}"},
            transport=httpx.ASGITransport(app=reopened),
            base_url="http://perdura.test",
        ) as http:
            response = await http.post(
                "/ui-api/v1/contexts", json=_CREATE, headers=_HEADERS
            )
            assert response.status_code == 200, response.text
            context_id = response.json()["context_id"]
            read = await http.get(f"/api/v1/workspaces/{context_id}/lifecycle")
            assert read.status_code == 200, read.text
            repeated = await http.post(
                "/ui-api/v1/contexts", json=_CREATE, headers=_HEADERS
            )
            assert repeated.status_code == 200, repeated.text
            assert repeated.json()["context_id"] == context_id
    assert not residue.exists()


def _transaction_writer(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
                transport=httpx.ASGITransport(app=app),
                base_url="http://perdura.test",
            ) as http:
                created = await http.post(
                    "/ui-api/v1/contexts", json=_CREATE, headers=_HEADERS
                )
                assert created.status_code == 200, created.text
                context_id = created.json()["context_id"]
                path = context_store_path(root, ContextId(context_id))
                with sqlite_transaction(path) as database:
                    high_water = database.execute(
                        "SELECT MAX(seq) FROM message_log"
                    ).fetchone()[0]
                patch = {"expected_revision": 0, "title": "committed edit"}

                def hold_transaction(
                    command_id: CommandId,
                    fingerprint: CommandFingerprint,
                    receipt: AppendReceipt,
                ) -> None:
                    hold_host_at_cut(
                        connection,
                        _TransactionCut(
                            context_id=ContextId(context_id),
                            previous_position=high_water,
                            command_id=command_id,
                            fingerprint=fingerprint,
                            receipt=receipt,
                        )
                        .model_dump_json()
                        .encode(),
                    )

                with pytest.MonkeyPatch.context() as monkeypatch:
                    commit = aiosqlite.Connection.commit

                    async def commit_at_cut(database):
                        rows = await database.execute_fetchall(
                            "SELECT seq, message_id, command_id, command_fingerprint "
                            "FROM message_log WHERE command_id = "
                            "(SELECT command_id FROM message_log "
                            "WHERE command_name = ? ORDER BY seq DESC LIMIT 1) "
                            "ORDER BY seq",
                            (str(CHANGE_CONTEXT_METADATA),),
                        )
                        if rows:
                            receipt = AppendReceipt(
                                first_position=LogPosition(rows[0][0]),
                                last_position=LogPosition(rows[-1][0]),
                                message_ids=tuple(MessageId(row[1]) for row in rows),
                            )
                            command_id = CommandId(rows[0][2])
                            fingerprint = CommandFingerprint(rows[0][3])
                            if cut == "before-commit":
                                hold_transaction(command_id, fingerprint, receipt)
                        await commit(database)
                        if rows and cut != "before-commit":
                            hold_transaction(command_id, fingerprint, receipt)

                    monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
                    response = await http.patch(
                        f"/ui-api/v1/contexts/{context_id}",
                        json=patch,
                        headers={"Idempotency-Key": "crash-metadata-edit"},
                    )
                    raise AssertionError(f"Transaction missed cut: {response.text}")

    asyncio.run(run())


def _transaction_prefix(
    path: Path, evidence: _TransactionCut
) -> tuple[int, bool, tuple[tuple[int, str, str], ...], int]:
    """The facts of the store, and whether its rows are as the last Command left them."""

    with sqlite_transaction(path) as database:
        high_water = database.execute("SELECT MAX(seq) FROM message_log").fetchone()[0]
        rows_follow = database.execute(
            "SELECT (SELECT MAX(changed) FROM object) = MIN(seq) FROM message_log "
            "WHERE command_id = "
            "(SELECT command_id FROM message_log ORDER BY seq DESC LIMIT 1)"
        ).fetchone()[0]
        messages = tuple(
            database.execute(
                "SELECT seq, message_id, command_fingerprint FROM message_log WHERE command_id = ? ORDER BY seq",
                (evidence.command_id,),
            ).fetchall()
        )
        edits = database.execute(
            "SELECT COUNT(DISTINCT command_id) FROM message_log WHERE command_name = ?",
            (CHANGE_CONTEXT_METADATA,),
        ).fetchone()[0]
    return high_water, bool(rows_follow), messages, edits


def _code_run_settled(state: ContextView, claim_id: MessageId) -> bool:
    return any(item.claim.claim_id == claim_id for item in state.code_run_ends)


def _reply_operation(root: Path, operation_id: str) -> NativeOperationRecord | None:
    for path in root.glob("contexts/*/domain.db"):
        with sqlite_transaction(path) as database:
            operation = RowReader(SQLiteRows(database, LogPosition(0))).get(
                OPERATION, operation_id
            )
        if operation is not None:
            return operation
    return None


def _reply_writer(root: Path, connection: Connection, cut: str) -> None:
    send = process_ipc.send

    async def send_at_cut(process, message):
        operation = (
            _reply_operation(root, str(message["operation_id"]))
            if message["type"] == "syscall_result"
            else None
        )
        if (
            operation is not None
            and operation.request.name == "communication.channel.send"
        ):
            evidence = operation.model_dump_json().encode()
            if cut == "before-send":
                hold_host_at_cut(connection, evidence)
            await send(process, message)
            hold_host_at_cut(connection, evidence)
        else:
            await send(process, message)

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(process_ipc, "send", send_at_cut)
            await run_and_record(
                root,
                monkeypatch,
                (_REPLY_STEP,),
                task="keep a settled reply across loss",
            )
        raise AssertionError("Sandbox reply missed the send cut")

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["before-send", "after-send"])
async def test_a_killed_reply_send_keeps_the_outcome_and_effect(
    tmp_path: Path, cut: str
) -> None:
    root = tmp_path / "instance"
    original = NativeOperationRecord.model_validate_json(
        await kill_host_at_cut(_reply_writer, root, cut)
    )
    assert original.outcome is OperationOutcome.SUCCEEDED
    assert isinstance(original.origin, CodeRunOperationOrigin)
    claim_id = original.origin.claim_message_id
    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        state = await wait_for_context_state(
            host_server_state(reopened),
            context_id=original.context_id,
            predicate=lambda state: _code_run_settled(state, claim_id),
            what="the CodeRun interrupted around the reply send to settle",
        )
        # A Context reopened with its CodeRun settled loads its history when asked.
        state = await view_context(
            host_server_state(reopened).services.runtime, ContextId(original.context_id)
        )
        assert state.operation(original.operation_id) == original
        assert (
            sum(
                _REPLY_PROBE_TEXT in message.model_dump_json()
                for message in state.messages
            )
            == 1
        )
    assert _reply_operation(root, str(original.operation_id)) == original


def _committed_transaction_prefix(
    evidence: _TransactionCut,
) -> tuple[int, bool, tuple[tuple[int, str, str], ...], int]:
    receipt = evidence.receipt
    assert receipt.first_position == evidence.previous_position + 1
    return (
        receipt.last_position,
        True,
        tuple(
            (position, message_id, evidence.fingerprint)
            for position, message_id in zip(
                range(receipt.first_position, receipt.last_position + 1),
                receipt.message_ids,
                strict=True,
            )
        ),
        1,
    )


class _SettledCall(BaseModel):
    """What the row of a call with a large result says of it."""

    operation_id: OperationId
    result: SyscallResult
    value_ref: ResultValueRef


def _result_body_writer(root: Path, connection: Connection, cut: str) -> None:
    store_body = object_rows.stored_body
    commit = aiosqlite.Connection.commit
    published: _SettledCall | None = None

    def store_at_cut(body: str, *, database: Path) -> str:
        """The row of a call is written before its fact, and its body with it."""

        nonlocal published
        settled = json.loads(body) if published is None else {}
        if settled.get("value_ref") is None:
            return store_body(body, database=database)
        fact = _SettledCall.model_validate(
            {name: settled[name] for name in ("operation_id", "result", "value_ref")}
        )
        if cut == "before-publish":
            hold_host_at_cut(connection, fact.model_dump_json().encode())
        stored = store_body(body, database=database)
        if cut == "after-publish":
            hold_host_at_cut(connection, fact.model_dump_json().encode())
        published = fact
        return stored

    async def commit_at_cut(database):
        if published is not None and await database.execute_fetchall(
            "SELECT 1 FROM sqlite_schema WHERE name = 'message_log'"
        ):
            settled = await database.execute_fetchall(
                "SELECT data_json FROM message_log WHERE name = 'syscall.succeeded'"
            )
            if any(
                json.loads(decode_payload_bytes(row[0]))["operation_id"]
                == published.operation_id
                for row in settled
            ):
                evidence = published.model_dump_json().encode()
                if cut == "before-commit":
                    hold_host_at_cut(connection, evidence)
                await commit(database)
                hold_host_at_cut(connection, evidence)
        await commit(database)

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(object_rows, "stored_body", store_at_cut)
            monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            with WireRecordingOrigin() as origin:
                await run_and_record(
                    root,
                    monkeypatch,
                    (_web_request_step(origin),),
                    task="settle a durable result body",
                )
        raise AssertionError("Syscall settlement missed the result body cut")

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cut", ["before-publish", "after-publish", "before-commit", "after-commit"]
)
async def test_a_killed_syscall_result_keeps_only_committed_resource_bytes(
    tmp_path: Path, cut: str
) -> None:
    root = tmp_path / "instance"
    proposed = _SettledCall.model_validate_json(
        await kill_host_at_cut(_result_body_writer, root, cut)
    )
    reference = proposed.value_ref
    interrupted = _reply_operation(root, str(proposed.operation_id))
    assert interrupted is not None
    assert isinstance(interrupted.origin, CodeRunOperationOrigin)
    claim_id = interrupted.origin.claim_message_id
    body = context_resources_root(
        root, interrupted.context_id
    ) / canonical_resource_locator(reference.blob.sha256)
    assert body.exists() == (cut != "before-publish")
    if body.exists():
        # The next Host starts more than a day later.
        os.utime(body, (1.0, 1.0))
    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        state = await wait_for_context_state(
            host_server_state(reopened),
            context_id=interrupted.context_id,
            predicate=lambda state: _code_run_settled(state, claim_id),
            what="the interrupted CodeRun and operation to settle",
        )
        # A Context reopened with its CodeRun settled loads its history when asked.
        state = await view_context(
            host_server_state(reopened).services.runtime,
            ContextId(interrupted.context_id),
        )
        settled = state.operation(proposed.operation_id)
        if cut == "after-commit":
            assert settled.succeeded_result == proposed.result
            assert body.read_bytes() == reference.checked_body(proposed.result.value)
        else:
            assert settled.outcome is OperationOutcome.OUTCOME_UNKNOWN
            assert not body.exists()
    if cut == "after-commit":
        snapshot = await take_upgrade_snapshot(root, return_revision="test-revision")
        assert (
            context_store_path(root, interrupted.context_id).relative_to(root)
            in snapshot.stores
        )
        assert body.relative_to(root) not in snapshot.stores
        assert restore_upgrade_snapshot(root) == snapshot
        restored = create_test_http_app(root)
        async with restored.router.lifespan_context(restored):
            snapshot_state = await wait_for_context_state(
                host_server_state(restored),
                context_id=interrupted.context_id,
                predicate=lambda state: _code_run_settled(state, claim_id),
                what="the restored CodeRun to open",
            )
            # A Context reopened with its CodeRun settled loads its history when asked.
            snapshot_state = await view_context(
                host_server_state(restored).services.runtime,
                ContextId(interrupted.context_id),
            )
            assert snapshot_state.operation(proposed.operation_id) == settled


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["before-commit", "after-commit"])
async def test_a_killed_transaction_keeps_one_atomic_command_prefix(
    tmp_path: Path, cut: str
) -> None:
    root = tmp_path / "instance"
    evidence = _TransactionCut.model_validate_json(
        await kill_host_at_cut(_transaction_writer, root, cut)
    )
    context_text = str(evidence.context_id)
    path = context_store_path(root, ContextId(context_text))
    committed = _committed_transaction_prefix(evidence)
    expected = (
        committed
        if cut == "after-commit"
        else (evidence.previous_position, True, (), 0)
    )
    assert _transaction_prefix(path, evidence) == expected
    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(reopened)}"},
            transport=httpx.ASGITransport(app=reopened),
            base_url="http://perdura.test",
        ) as http:
            response = await http.get(f"/ui-api/v1/contexts/{context_text}")
            assert response.status_code == 200, response.text
            snapshot = response.json()
            assert snapshot["title"] == (
                "committed edit" if cut == "after-commit" else _CREATE["name"]
            )
            patch = {"expected_revision": 0, "title": "committed edit"}
            for _ in range(2):
                edited = await http.patch(
                    f"/ui-api/v1/contexts/{context_text}",
                    json=patch,
                    headers={"Idempotency-Key": "crash-metadata-edit"},
                )
                assert edited.status_code == 200, edited.text
                assert edited.json()["revision"] == 1
                assert _transaction_prefix(path, evidence) == committed
    assert _transaction_prefix(path, evidence) == committed


@pytest.mark.anyio
async def test_a_killed_committed_wal_survives_a_generation_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The killed store is the current generation. The future adjacent step is
    # installed by _test_upgrade; historical generations are not migrated here.
    source_generation = schema.CURRENT_MESSAGE_LOG_GENERATION
    root = tmp_path / "instance"
    evidence = _TransactionCut.model_validate_json(
        await kill_host_at_cut(_transaction_writer, root, "after-commit")
    )
    context_text = str(evidence.context_id)
    path = context_store_path(root, ContextId(context_text))
    wal = path.with_name(f"{path.name}-wal")
    assert wal.is_file()
    assert wal.stat().st_size > 32
    residue = root / (await kill_host_at_cut(_store_writer, root, "upgrade")).decode()
    assert residue.is_file()
    _test_upgrade(monkeypatch)
    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(reopened)}"},
            transport=httpx.ASGITransport(app=reopened),
            base_url="http://perdura.test",
        ) as http:
            response = await http.get(f"/ui-api/v1/contexts/{context_text}")
            assert response.status_code == 200, response.text
            snapshot = response.json()
            assert snapshot["title"] == "committed edit"
            assert snapshot["revision"] == 1
            committed = _transaction_prefix(path, evidence)
            assert committed == _committed_transaction_prefix(evidence)
            for _ in range(2):
                replayed = await http.patch(
                    f"/ui-api/v1/contexts/{context_text}",
                    json={"expected_revision": 0, "title": "committed edit"},
                    headers={"Idempotency-Key": "crash-metadata-edit"},
                )
                assert replayed.status_code == 200, replayed.text
                assert replayed.json()["revision"] == snapshot["revision"]
                assert replayed.json()["title"] == snapshot["title"]
                assert _transaction_prefix(path, evidence) == committed
        with sqlite_transaction(path) as database:
            generation = database.execute("PRAGMA user_version").fetchone()[0]
        assert generation == source_generation + 1
        assert generation == schema.CURRENT_MESSAGE_LOG_GENERATION
        assert _transaction_prefix(path, evidence) == committed
    assert not residue.exists()


def _target_structure(monkeypatch: pytest.MonkeyPatch, target: int) -> None:
    tables = schema.generation_tables

    def resolve(generation: int) -> tuple[str, ...]:
        if generation == target:
            return schema.CURRENT_EXPECTED_TABLES
        return tables(generation)

    monkeypatch.setattr(schema, "generation_tables", resolve)


_RELEASED_NAMESPACE_KINDS = (
    Path(__file__).parents[2]
    / "fixtures/persisted/released_step_work_1/namespace_kinds"
)


def _namespace_staging_writer(root: Path, connection: Connection, cut: str) -> None:
    del cut
    with pytest.MonkeyPatch.context() as monkeypatch:
        original_publish = released_namespace_owner.publish_staged

        def publish_at_cut(staging: Path, target: Path, *, mode) -> None:
            hold_host_at_cut(connection, str(staging.relative_to(root)).encode())
            original_publish(staging, target, mode=mode)

        monkeypatch.setattr(released_namespace_owner, "publish_staged", publish_at_cut)

        async def run() -> None:
            app = create_test_http_app(root)
            async with app.router.lifespan_context(app):
                raise AssertionError("Upgrade never reached namespace staging cut")

        asyncio.run(run())


@pytest.mark.anyio
async def test_a_killed_released_upgrade_reclaims_namespace_and_snapshot_staging(
    tmp_path: Path,
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED_NAMESPACE_KINDS / "instance", root)
    for context_dir in (root / "contexts").iterdir():
        for name in ("workspace", "shared", "resources"):
            (context_dir / name).mkdir(exist_ok=True)
    staging = (
        root
        / (
            await kill_host_at_cut(_namespace_staging_writer, root, "namespace-staging")
        ).decode()
    )
    # Also simulate an abandoned upgrade-snapshot staging directory left by a
    # killed `take_upgrade_snapshot`.
    snapshot_partial = instance_upgrade_snapshot_staging_root(root)
    snapshot_partial.mkdir(parents=True)
    (snapshot_partial / "incomplete").write_bytes(b"partial")
    assert staging.is_dir()
    assert snapshot_partial.is_dir()

    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(reopened)}"},
            transport=httpx.ASGITransport(app=reopened),
            base_url="http://perdura.test",
        ) as http:
            personal = await http.get("/ui-api/v1/personal-context")
            assert personal.status_code == 200, personal.text
            workspaces = await http.get("/ui-api/v1/workspaces")
            assert workspaces.status_code == 200, workspaces.text
            assert all(
                item["availability"] == "available"
                for item in workspaces.json()["items"]
            )

    assert not staging.exists()
    assert not snapshot_partial.exists()
    assert not list(root.glob("contexts/*/namespace/.*.staging-*"))
    assert not list(root.glob("contexts/*/.domain.db.*.provisioning*"))
