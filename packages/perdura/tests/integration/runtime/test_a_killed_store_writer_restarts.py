"""SIGKILL cannot turn an unpublished SQLite file into an Instance refusal."""

from __future__ import annotations

import asyncio
import json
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
from helpers.context_definitions import context_message_registry
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import execute_python_turn
from helpers.recorded_run import run_and_record
from helpers.sqlite_transaction import sqlite_transaction
from helpers.tool_sandbox_lane_support import network_endpoint_rule
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.execution.file_write_capture import FILE_WRITE_OP_OPEN_WRITE
from perdura.abi.execution.syscall import OperationOutcome, StepOperationOrigin
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.permission import PermissionRulesDraft
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.instance.upgrade_snapshot import (
    restore_upgrade_snapshot,
    take_upgrade_snapshot,
)
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.runtime.sandbox import process_ipc
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context import reduced_message
from perdura.kernel.context.metadata_commands import CHANGE_CONTEXT_METADATA
from perdura.kernel.context.scheduling.messages import SCHEDULE_REGISTERED
from perdura.kernel.execution.execution_identity import derive_run_idle_message_id
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.execution.step_write_receipt import STEP_WRITE_RECEIPT
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.resource.models import canonical_resource_locator
from perdura.kernel.run.messages import RUN_IDLE, STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.run.step_storage import StoredStepExit
from perdura.kernel.syscall.messages import SyscallSucceeded
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
)
from perdura.sdk._generated.models import NetworkNamespace
from pydantic import BaseModel, ConfigDict

pytestmark = pytest.mark.contract_family("runtime.storage")

_CREATE = {"name": "crash creation"}
_HEADERS = {"Idempotency-Key": "crash-context-create"}
_CAPTURE_STEP = execute_python_turn(
    "Record a file append and read its exact version.",
    r"""from pathlib import Path
marker = Path(me.workspace) / "capture-crash-marker.txt"
with marker.open("a", encoding="utf-8") as stream:
    stream.write("one effect\n")
assert marker.read_text(encoding="utf-8")
return True""",
)


def _web_request_step(origin: WireRecordingOrigin):
    return execute_python_turn(
        "Read one large body from the local origin.",
        f"got = await web.request('GET', {origin.url('/large')!r})\n"
        "response = await got.get()\n"
        "assert response['status_code'] == 200\n"
        "return True",
    )


_RECEIPT_STEP = execute_python_turn(
    "Append once and park after reporting it.",
    r"""from pathlib import Path
marker = Path(me.workspace) / "capture-crash-marker.txt"
with marker.open("a", encoding="utf-8") as stream:
    stream.write("one effect\n")
print(marker.name)
await suspend(timeout=3600)""",
)
_EXIT_PROJECTION_CUTS = {
    "before-report": (STEP_REPORT, False),
    "before-write-receipt": (STEP_WRITE_RECEIPT, False),
    "after-write-receipt": (STEP_WRITE_RECEIPT, True),
    "after-deadline": (SCHEDULE_REGISTERED, True),
}


_REPLY_PROBE_TEXT = "A sandbox reply crash keeps this one effect."
_REPLY_STEP = execute_python_turn(
    "Post one message and then return.",
    f"await me.dashboard.send(text={_REPLY_PROBE_TEXT!r})\nreturn True",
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
) -> tuple[int, int, tuple[tuple[int, str, str], ...], int]:
    with sqlite_transaction(path) as database:
        high_water = database.execute("SELECT MAX(seq) FROM message_log").fetchone()[0]
        position = database.execute("SELECT position FROM actor_state_root").fetchone()[
            0
        ]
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
    return high_water, position, messages, edits


def _capture_exit_writer(root: Path, connection: Connection, cut: str) -> None:
    commit = aiosqlite.Connection.commit

    async def commit_at_cut(database):
        if not await database.execute_fetchall(
            "SELECT 1 FROM sqlite_schema WHERE name = 'message_log'"
        ):
            await commit(database)
            return
        rows = await database.execute_fetchall(
            "SELECT data_json FROM message_log "
            "WHERE name = 'step.exit_recorded' ORDER BY seq DESC LIMIT 1"
        )
        if rows and cut == "before-commit":
            hold_host_at_cut(connection, rows[0][0])
        await commit(database)
        if rows and cut == "after-commit":
            hold_host_at_cut(connection, rows[0][0])

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            await run_and_record(
                root, monkeypatch, (_CAPTURE_STEP,), task="record an atomic capture"
            )
        raise AssertionError("Step exit missed the transaction cut")

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["before-commit", "after-commit"])
async def test_a_killed_step_exit_keeps_captures_and_settlement_atomic(
    tmp_path: Path, cut: str
) -> None:
    root = tmp_path / "instance"
    frame = await kill_host_at_cut(_capture_exit_writer, root, cut)
    exited = StoredStepExit.model_validate_json(decode_payload_bytes(frame))
    assert exited.captured_files is not None
    [capture] = exited.captured_files.writes
    assert capture.op_name == FILE_WRITE_OP_OPEN_WRITE
    assert len(exited.captured_files.reads) == 1
    [marker] = list(root.rglob("capture-crash-marker.txt"))
    assert marker.read_text(encoding="utf-8") == "one effect\n"

    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        state = await wait_for_context_state(
            host_server_state(reopened),
            context_id=exited.context_id,
            predicate=lambda state: state.step(exited.step_id).terminal is not None,
            what="the recorded or recovered Step to settle",
            run_id=exited.run_id,
        )
        # A Context reopened with its Step settled loads its history when asked.
        state = await host_server_state(reopened).services.runtime.snapshot(
            ContextId(exited.context_id)
        )
        assert tuple(step.step_id for step in state.steps) == (exited.step_id,)
        operation = state.operations.get(capture.operation_id)
        if cut == "before-commit":
            assert operation is None
            assert state.step(exited.step_id).terminal != exited.terminal
        else:
            assert operation is not None
            assert operation.outcome is OperationOutcome.SUCCEEDED
            assert (
                operation.terminal_message_id
                == state.step(exited.step_id).terminal_message_id
            )
            assert (
                state.operations.require(
                    exited.captured_files.reads[0].operation_id
                ).outcome
                is OperationOutcome.SUCCEEDED
            )
    assert marker.read_text(encoding="utf-8") == "one effect\n"


def _compound_exit_writer(root: Path, connection: Connection, cut: str) -> None:
    project = reduced_message.project_run_inbox
    commit = aiosqlite.Connection.commit
    exited: StepExitRecorded | None = None

    def hold() -> None:
        assert exited is not None
        hold_host_at_cut(connection, exited.model_dump_json().encode())

    def project_at_cut(context, **observation):
        nonlocal exited
        message = observation["message"]
        if message.meta.name == STEP_EXIT_RECORDED:
            assert isinstance(message.data, StepExitRecorded)
            exited = message.data
        projection = _EXIT_PROJECTION_CUTS.get(cut)
        if exited is not None and projection == (message.meta.name, False):
            hold()
        inbox = project(context, **observation)
        if exited is not None and projection == (message.meta.name, True):
            hold()
        return inbox

    async def commit_at_cut(database):
        if exited is not None and cut == "before-commit":
            hold()
        await commit(database)
        if exited is not None and cut == "after-commit":
            hold()

    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(reduced_message, "project_run_inbox", project_at_cut)
            patch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            await run_and_record(
                root, patch, (_RECEIPT_STEP,), task="park after a write"
            )
        raise AssertionError("Compound exit missed the transaction cut")

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cut", [*_EXIT_PROJECTION_CUTS, "before-commit", "after-commit"]
)
async def test_a_killed_compound_exit_keeps_both_receipts_and_one_file_effect(
    tmp_path: Path, cut: str
) -> None:
    root = tmp_path / "instance"
    exited = StepExitRecorded.model_validate_json(
        await kill_host_at_cut(_compound_exit_writer, root, cut)
    )

    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        state = await wait_for_context_state(
            host_server_state(reopened),
            context_id=exited.context_id,
            predicate=lambda state: state.step(exited.step_id).terminal is not None,
            what="the Step to settle after restart",
            run_id=exited.run_id,
        )
        # A Context reopened with its Step settled loads its history when asked.
        state = await host_server_state(reopened).services.runtime.snapshot(
            ContextId(exited.context_id)
        )
        assert tuple(step.step_id for step in state.steps) == (exited.step_id,)
        step = state.step(exited.step_id)
        deliveries = {
            frame.meta.name: frame
            for frame in state.inbox.frames
            if frame.meta.caused_by == step.terminal_message_id
        }
        if cut == "after-commit":
            assert step.terminal == exited.terminal
            assert (
                deliveries[STEP_REPORT].message_id
                != deliveries[STEP_WRITE_RECEIPT].message_id
            )
            assert step.terminal_message_id is not None
            await _assert_reopened_step_observations(
                root,
                exited.context_id,
                step.terminal_message_id,
                deliveries[STEP_REPORT].message_id,
                deliveries[STEP_WRITE_RECEIPT].message_id,
            )

        else:
            assert step.terminal != exited.terminal
            assert STEP_REPORT not in deliveries
            assert STEP_WRITE_RECEIPT not in deliveries
    [marker] = list(root.rglob("capture-crash-marker.txt"))
    assert marker.read_text(encoding="utf-8") == "one effect\n"


async def _assert_reopened_step_observations(
    root: Path,
    owner: ContextId,
    exit_id: MessageId,
    report_id: MessageId,
    receipt_id: MessageId,
) -> None:
    log = await sqlite_adapter.SQLiteMessageLog.open_read_only(
        context_store_path(root, owner),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(owner),
        definitions=context_message_registry(),
        validate_history=False,
    )
    try:
        idle_id = derive_run_idle_message_id(exit_id)
        located = await log.get_many((exit_id, report_id, receipt_id, idle_id))
        assert located[report_id][2].meta.name == STEP_REPORT
        assert located[receipt_id][2].meta.name == STEP_WRITE_RECEIPT
        exit_position = located[exit_id][0]
        for name, identity in (
            (STEP_REPORT, report_id),
            (STEP_WRITE_RECEIPT, receipt_id),
        ):
            assert await log.read_named_before_time(
                name,
                high_water=exit_position,
                before=None,
                limit=10,
            ) == (located[identity],)
            assert (
                await log.read_named_before_time(
                    name,
                    high_water=LogPosition(exit_position - 1),
                    before=None,
                    limit=10,
                )
                == ()
            )
        idle = located[idle_id]
        assert idle[0] >= exit_position
        [named_idle] = await log.read_by_name(
            RUN_IDLE, after=LogPosition(idle[0] - 1), limit=1
        )
        assert named_idle == idle
        tail = await log.read_run_stream_after(LogPosition(idle[0] - 1), limit=1)
        assert tail[-1] == idle
    finally:
        await log.close()


def _reply_operation(root: Path, operation_id: str) -> NativeOperationRecord | None:
    for path in root.glob("contexts/*/domain.db"):
        with sqlite_transaction(path) as database:
            row = database.execute(
                "SELECT payload_json FROM actor_state_record "
                "WHERE partition = 'context.operation' AND record_key = ?",
                (operation_id,),
            ).fetchone()
        if row is not None:
            return NativeOperationRecord.model_validate_json(
                unpack_record_payload(row[0])
            )
    return None


def _reply_writer(root: Path, connection: Connection, cut: str) -> None:
    send = process_ipc.send

    async def send_at_cut(process, message, *, deadline):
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
            await send(process, message, deadline=deadline)
            hold_host_at_cut(connection, evidence)
        else:
            await send(process, message, deadline=deadline)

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
    assert original.run_id is not None
    assert isinstance(original.origin, StepOperationOrigin)
    step_id = original.origin.step_id
    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        state = await wait_for_context_state(
            host_server_state(reopened),
            context_id=original.context_id,
            predicate=lambda state: state.step(step_id).terminal is not None,
            what="the Step interrupted around the reply send to settle",
            run_id=original.run_id,
        )
        # A Context reopened with its Step settled loads its history when asked.
        state = await host_server_state(reopened).services.runtime.snapshot(
            ContextId(original.context_id)
        )
        assert tuple(step.step_id for step in state.steps) == (step_id,)
        assert state.operations.require(original.operation_id) == original
        assert (
            sum(
                _REPLY_PROBE_TEXT in message.model_dump_json()
                for message in state.communication.messages
            )
            == 1
        )
    assert _reply_operation(root, str(original.operation_id)) == original


def _committed_transaction_prefix(
    evidence: _TransactionCut,
) -> tuple[int, int, tuple[tuple[int, str, str], ...], int]:
    receipt = evidence.receipt
    assert receipt.first_position == evidence.previous_position + 1
    return (
        receipt.last_position,
        receipt.last_position,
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


def _result_body_writer(root: Path, connection: Connection, cut: str) -> None:
    publish = sqlite_adapter.publish_result_body
    commit = aiosqlite.Connection.commit
    published: SyscallSucceeded | None = None

    def publish_at_cut(store, fact: SyscallSucceeded) -> None:
        nonlocal published
        if fact.value_ref is not None and published is None:
            if cut == "before-publish":
                hold_host_at_cut(connection, fact.model_dump_json().encode())
            publish(store, fact)
            if cut == "after-publish":
                hold_host_at_cut(connection, fact.model_dump_json().encode())
            published = fact
        else:
            publish(store, fact)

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
            monkeypatch.setattr(sqlite_adapter, "publish_result_body", publish_at_cut)
            monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            with WireRecordingOrigin() as origin:
                await run_and_record(
                    root,
                    monkeypatch,
                    (_web_request_step(origin),),
                    task="settle a durable result body",
                    permissions=PermissionRulesDraft(
                        rules=[
                            network_endpoint_rule(
                                instance_id=str(LOCAL_INSTANCE_ID),
                                namespace=NetworkNamespace.TASK,
                                host=origin.host,
                                port=origin.port,
                            )
                        ]
                    ),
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
    proposed = SyscallSucceeded.model_validate_json(
        await kill_host_at_cut(_result_body_writer, root, cut)
    )
    reference = proposed.value_ref
    assert reference is not None
    interrupted = _reply_operation(root, str(proposed.operation_id))
    assert interrupted is not None
    assert interrupted.run_id is not None
    assert isinstance(interrupted.origin, StepOperationOrigin)
    step_id = interrupted.origin.step_id
    body = context_resources_root(
        root, interrupted.context_id
    ) / canonical_resource_locator(reference.blob.sha256)
    assert body.exists() == (cut != "before-publish")
    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        state = await wait_for_context_state(
            host_server_state(reopened),
            context_id=interrupted.context_id,
            predicate=lambda state: state.step(step_id).terminal is not None,
            what="the interrupted Step and operation to settle",
            run_id=interrupted.run_id,
        )
        # A Context reopened with its Step settled loads its history when asked.
        state = await host_server_state(reopened).services.runtime.snapshot(
            ContextId(interrupted.context_id)
        )
        assert tuple(step.step_id for step in state.steps) == (step_id,)
        settled = state.operations.require(proposed.operation_id)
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
                predicate=lambda state: state.step(step_id).terminal is not None,
                what="the restored Step to open",
                run_id=interrupted.run_id,
            )
            # A Context reopened with its Step settled loads its history when asked.
            snapshot_state = await host_server_state(
                restored
            ).services.runtime.snapshot(ContextId(interrupted.context_id))
            assert snapshot_state.operations.require(proposed.operation_id) == settled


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
        else (evidence.previous_position, evidence.previous_position, (), 0)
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
