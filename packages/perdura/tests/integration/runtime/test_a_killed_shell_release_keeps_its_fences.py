"""A direct shell invocation cannot release argv before its durable start."""

from __future__ import annotations

import asyncio
import json
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.tool.handle_ready import HandleReady
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.kernel.context import reduced_message
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.syscall.messages import (
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
)
from perdura.primitive.identities import ContextId, OperationId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from pydantic import BaseModel, ConfigDict
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_MARKER = "shell-release-marker.txt"
_PROGRAM = execute_python_turn(
    "Write a file with an ordinary shell invocation.",
    f"""session = await shell.new_session()
job = session.spawn(["bash", "-c", "echo executed >> {_MARKER}"])
await suspend()""",
)


class _Cut(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    operation_id: OperationId


def _shell_at_cut(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch:
            commit = aiosqlite.Connection.commit
            project = reduced_message.project_run_inbox

            def before_readiness(context, **observation):
                notice = observation["message"]
                ready = notice.data
                if (
                    cut == "before-readiness"
                    and notice.meta.name == HANDLE_READY
                    and isinstance(ready, HandleReady)
                    and ready.operation == "shell.invocation"
                ):
                    proof = _Cut(
                        context_id=ready.context_id, operation_id=ready.operation_id
                    )
                    hold_host_at_cut(connection, proof.model_dump_json().encode())
                return project(context, **observation)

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
                    elif payload["request"]["name"] == "shell.invocation":
                        invocations.append((payload["context_id"], operation_id))
                await commit(database)
                for context_id, operation_id in invocations:
                    if (
                        cut == "before-readiness"
                        or (cut == "start" and operation_id not in started)
                        or (cut == "terminal" and operation_id not in terminals)
                    ):
                        continue
                    proof = _Cut(
                        context_id=ContextId(context_id), operation_id=operation_id
                    )
                    hold_host_at_cut(connection, proof.model_dump_json().encode())

            async with scripted_inference(root, patch, (_PROGRAM,)):
                async with open_lane_host(root) as host:
                    patch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
                    patch.setattr(
                        reduced_message, "project_run_inbox", before_readiness
                    )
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


@pytest.mark.parametrize("cut", ["request", "start"])
async def test_the_shell_release_fence_survives_host_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    root = tmp_path / "instance"
    evidence = _Cut.model_validate_json(
        await kill_host_at_cut(_shell_at_cut, root, cut)
    )
    marker = context_workspace_root(root, evidence.context_id) / _MARKER
    assert not marker.exists()

    def recovered(snapshot: ContextState) -> bool:
        # The interrupted Step is its Run's latest, so its Operations are
        # current state, which the restarted Context opens with.
        invocation = snapshot.current_operations.get(evidence.operation_id)
        return invocation is not None and invocation.phase is OperationPhase.SETTLED

    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=evidence.context_id,
                predicate=recovered,
                what="the interrupted shell invocation to settle",
            )
            snapshot = await host_server_state(host.app).services.runtime.snapshot(
                evidence.context_id
            )
            (invocation,) = (
                record
                for record in snapshot.operations.operations
                if record.request.name == "shell.invocation"
            )
            assert invocation.operation_id == evidence.operation_id
            assert invocation.outcome is (
                OperationOutcome.OUTCOME_UNKNOWN
                if cut == "start"
                else OperationOutcome.CANCELLED
            )
            assert not marker.exists()
            assert len(snapshot.steps) == 1
        assert inference.request_count == 0


@pytest.mark.parametrize("cut", ["before-readiness", "terminal"])
async def test_a_shell_effect_is_not_repeated_across_terminal_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    root = tmp_path / "instance"
    evidence = _Cut.model_validate_json(
        await kill_host_at_cut(_shell_at_cut, root, cut)
    )
    marker = context_workspace_root(root, evidence.context_id) / _MARKER
    assert marker.read_text(encoding="utf-8").splitlines() == ["executed"]

    def recovered(snapshot: ContextState) -> bool:
        # The interrupted Step is its Run's latest, so its Operations are
        # current state, which the restarted Context opens with.
        operation = snapshot.current_operations.get(evidence.operation_id)
        return operation is not None and operation.phase is OperationPhase.SETTLED

    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as host:
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=evidence.context_id,
                predicate=recovered,
                what="the shell's terminal evidence to be available",
            )
            snapshot = await host_server_state(host.app).services.runtime.snapshot(
                evidence.context_id
            )
            operation = snapshot.operations.require(evidence.operation_id)
            assert operation.outcome is (
                OperationOutcome.OUTCOME_UNKNOWN
                if cut == "before-readiness"
                else OperationOutcome.SUCCEEDED
            )
            notices = tuple(
                frame
                for frame in snapshot.inbox.frames_named(HANDLE_READY)
                if isinstance(frame.payload, dict)
                and frame.payload.get("operation_id") == evidence.operation_id
            )
            if cut == "terminal":
                [notice] = notices
                assert notice.meta.caused_by == operation.terminal_message_id
            else:
                assert all(
                    isinstance(frame.payload, dict)
                    and frame.payload.get("status") != OperationOutcome.SUCCEEDED
                    for frame in notices
                )
    assert marker.read_text(encoding="utf-8").splitlines() == ["executed"]
