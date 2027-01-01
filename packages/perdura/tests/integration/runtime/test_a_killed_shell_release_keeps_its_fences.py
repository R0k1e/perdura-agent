"""A direct shell invocation cannot release argv before its durable start."""

from __future__ import annotations

import asyncio
import json
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.syscall import OperationOutcome
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.syscall.messages import (
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
)
from perdura.primitive.identities import ContextId, OperationId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from pydantic import BaseModel, ConfigDict
from returns.result import Success

pytestmark = pytest.mark.anyio

_MARKER = "shell-release-marker.txt"
_PROGRAM = execute_python_turn(
    "Write a file with an ordinary shell invocation.",
    f"""session = await shell.new_session()
job = session.spawn(["bash", "-c", "echo executed >> {_MARKER}"])
None""",
)

# The reply that ends the inference once the code started the command.
_STARTED = "The command is started."
# The reply to the settlement that tells the model the Host stopped its code.
_TOLD_OF_THE_STOP = "The Host stopped while the command was being written."


def _told_of_the_stop(snapshot: ContextView) -> bool:
    """The interrupted CodeRun settled and the inference it woke ended."""

    return any(
        item.outcome is CodeRunOutcome.INTERRUPTED for item in snapshot.code_run_ends
    ) and any(note.text == _TOLD_OF_THE_STOP for note in snapshot.notes)


class _Cut(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    operation_id: OperationId


def _shell_at_cut(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch:
            commit = aiosqlite.Connection.commit

            async def commit_at_cut(database):
                rows = await database.execute_fetchall(
                    "SELECT name, data_json FROM message_log WHERE name IN (?, ?, ?)",
                    (SYSCALL_REQUESTED, SYSCALL_EXECUTION_STARTED, SYSCALL_SUCCEEDED),
                )
                started = set()
                invocations = []
                terminals = set()
                for name, frame in rows:
                    payload = json.loads(decode_payload_bytes(frame))
                    operation_id = payload["operation_id"]
                    if name == SYSCALL_EXECUTION_STARTED:
                        started.add(operation_id)
                    elif name == SYSCALL_SUCCEEDED:
                        terminals.add(operation_id)
                    elif payload["name"] == "shell.spawn":
                        # The fact names the row that holds the call.
                        ((stored,),) = await database.execute_fetchall(
                            "SELECT body FROM object WHERE kind = ? AND key = ?",
                            (OPERATION.name, operation_id),
                        )
                        call = json.loads(unpack_record_payload(stored))
                        invocations.append((call["context_id"], operation_id))
                await commit(database)
                for context_id, operation_id in invocations:
                    if (cut == "start" and operation_id not in started) or (
                        cut == "terminal" and operation_id not in terminals
                    ):
                        continue
                    proof = _Cut(
                        context_id=ContextId(context_id), operation_id=operation_id
                    )
                    hold_host_at_cut(connection, proof.model_dump_json().encode())

            async with scripted_inference(root, patch, (_PROGRAM, _STARTED)):
                async with open_lane_host(root) as host:
                    patch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
                    accepted = await host.sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Write the shell marker file in the workspace",
                            spec=ContextCreateSpec(
                                model_id="fake-model", mcp_servers=()
                            ),
                        ),
                        idempotency_key=IdempotencyKey("shell-release-fences"),
                    )
                    assert isinstance(accepted, Success), accepted
                    await anyio.sleep_forever()

    asyncio.run(run())


async def test_the_shell_release_fence_survives_host_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    evidence = _Cut.model_validate_json(
        await kill_host_at_cut(_shell_at_cut, root, "start")
    )
    marker = context_workspace_root(root, evidence.context_id) / _MARKER
    assert not marker.exists()

    async with scripted_inference(root, monkeypatch, (_TOLD_OF_THE_STOP,)) as inference:
        async with open_lane_host(root) as host:
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=evidence.context_id,
                predicate=_told_of_the_stop,
                what="the interrupted shell invocation to settle",
            )
            snapshot = await view_context(
                host_server_state(host.app).services.runtime, evidence.context_id
            )
            (invocation,) = (
                record
                for record in snapshot.operations
                if record.request.name == "shell.spawn"
            )
            assert invocation.operation_id == evidence.operation_id
            assert invocation.outcome is OperationOutcome.OUTCOME_UNKNOWN
            assert not marker.exists()
            assert len(snapshot.code_runs) == 1
        # The model is told once that the Host stopped while its code ran.
        assert inference.request_count == 1


async def test_a_shell_effect_is_not_repeated_after_its_terminal_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    evidence = _Cut.model_validate_json(
        await kill_host_at_cut(_shell_at_cut, root, "terminal")
    )
    marker = context_workspace_root(root, evidence.context_id) / _MARKER
    assert marker.read_text(encoding="utf-8").splitlines() == ["executed"]

    async with scripted_inference(root, monkeypatch, (_TOLD_OF_THE_STOP,)):
        async with open_lane_host(root) as host:
            # Only a recovery that is over can no longer repeat the command.
            snapshot = await wait_for_context_state(
                host_server_state(host.app),
                context_id=evidence.context_id,
                predicate=_told_of_the_stop,
                what="the interrupted code to settle after its command ended",
            )
            operation = snapshot.operation(evidence.operation_id)
            assert operation.outcome is OperationOutcome.SUCCEEDED
    assert marker.read_text(encoding="utf-8").splitlines() == ["executed"]
