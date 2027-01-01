"""One package command is one Operation: run at most once, ended exactly once.

The installer is replaced at the Host's package command port and lists
nothing, so no package is installed. The Agent's code, the Host, its store and
the process that is killed are real.
"""

from __future__ import annotations

import asyncio
import sqlite3
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import pytest
from helpers.context_view import ContextView, view_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.queued_inference import execute_python_turn
from helpers.recorded_run import run_and_record
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.package_runtime import PreparedPackageExecution
from perdura.abi.tool.results import ShellResult
from perdura.infra.persistence.message_log.record_payload import unpack_record_payload
from perdura.infra.runtime.effects.running import EffectRow
from perdura.infra.runtime.sandbox.shell_runtime_ports import ManagedPackageCommands
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import OperationEnd

pytestmark = pytest.mark.anyio

_LIST = "runtime.package.list.start"


def _count_commands(
    monkeypatch: pytest.MonkeyPatch, counter: Path, *, held: bool = False
) -> None:
    async def answer(
        self: ManagedPackageCommands,
        prepared: PreparedPackageExecution,
        ctx: StepKernelCtx,
        *,
        operation_id: str,
    ) -> ShellResult:
        del self, prepared, ctx, operation_id
        with counter.open("a") as entered:
            entered.write("x")
        if held:
            await asyncio.Event().wait()
        return ShellResult(stdout="[]", stderr="", exit_code=0)

    monkeypatch.setattr(ManagedPackageCommands, "__call__", answer)


async def test_a_package_command_leaves_one_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = tmp_path / "entered"
    _count_commands(monkeypatch, counter)
    code = """
listed = me.packages.list()
assert (await listed)['stdout'] == '[]'
assert (await listed.cancel())['status'] == 'already_ended'
True  # perdura-test: report returned
"""
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (execute_python_turn("List the packages.", code),),
        task="list packages",
    )
    commands = [
        operation
        for operation in run.state.operations
        if "package" in str(operation.request.name)
        and operation.request.name != "runtime.package.cancel"
    ]
    assert [(item.request.name, item.outcome) for item in commands] == [
        (_LIST, OperationOutcome.SUCCEEDED)
    ]
    assert counter.read_text() == "x"


async def test_a_command_that_ended_is_not_told_as_failed_when_its_result_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = tmp_path / "entered"
    _count_commands(monkeypatch, counter)
    end = EffectRow.end

    async def refuse_the_result(self: EffectRow, ended: OperationEnd) -> None:
        call = self.unrecorded
        if (
            ended.outcome is OperationOutcome.SUCCEEDED
            and call is not None
            and call.request.request.name == _LIST
        ):
            raise RuntimeError("the store is full")
        await end(self, ended)

    monkeypatch.setattr(EffectRow, "end", refuse_the_result)
    code = """
try:
    await me.packages.list()
    raise AssertionError('no result was recorded')
except OperationOutcomeUnknown as error:
    assert 'may or may not have taken effect' in str(error), str(error)
    assert 'did not complete' not in str(error), str(error)
True  # perdura-test: report returned
"""
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (execute_python_turn("List the packages.", code),),
        task="list packages",
    )
    (command,) = (
        operation
        for operation in run.state.operations
        if operation.request.name == _LIST
    )
    assert command.outcome is OperationOutcome.OUTCOME_UNKNOWN
    assert counter.read_text() == "x"


async def test_an_agent_cancels_a_running_package_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counter = tmp_path / "entered"
    _count_commands(monkeypatch, counter, held=True)
    code = """
listed = me.packages.list()
assert (await listed.cancel())['status'] == 'cancelled'
try:
    await listed
    raise AssertionError('the command was cancelled')
except OperationCancelled as error:
    assert 'me.packages.list() was cancelled.' in str(error), str(error)
True  # perdura-test: report returned
"""
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (execute_python_turn("Cancel the listing.", code),),
        task="cancel a package command",
    )
    (command,) = (
        operation
        for operation in run.state.operations
        if operation.request.name == _LIST
    )
    assert command.outcome is OperationOutcome.CANCELLED


def _killed_around_a_commit(root: Path, connection: Connection, cut: str) -> None:
    """Hold the Host before or after the commit that starts or ends the command."""

    side, stage = cut.split(" ")
    commit = aiosqlite.Connection.commit
    wanted = OperationPhase.EXECUTING if stage == "start" else OperationPhase.SETTLED

    async def commit_at_cut(database: aiosqlite.Connection) -> None:
        try:
            rows = await database.execute_fetchall(
                "SELECT body FROM object WHERE kind = 'operation'"
            )
        except sqlite3.OperationalError:
            rows = []
        records = (
            NativeOperationRecord.model_validate_json(unpack_record_payload(row[0]))
            for row in rows
        )
        record = next((item for item in records if item.request.name == _LIST), None)
        reached = record is not None and record.phase is wanted
        if reached and side == "before":
            hold_host_at_cut(connection, record.model_dump_json().encode())
        await commit(database)
        if reached:
            hold_host_at_cut(connection, record.model_dump_json().encode())

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            _count_commands(monkeypatch, root.parent / "entered")
            monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            await run_and_record(
                root,
                monkeypatch,
                (
                    execute_python_turn(
                        "List the packages.",
                        "await me.packages.list()\n"
                        "True  # perdura-test: report returned",
                    ),
                ),
                task="list packages",
            )
        raise AssertionError(f"The command missed its cut: {cut}")

    asyncio.run(run())


@pytest.mark.parametrize(
    ("cut", "entered", "outcome"),
    [
        ("before start", "", None),
        ("after start", "", OperationOutcome.OUTCOME_UNKNOWN),
        ("before end", "x", OperationOutcome.OUTCOME_UNKNOWN),
        ("after end", "x", OperationOutcome.SUCCEEDED),
    ],
)
async def test_a_killed_host_never_runs_a_package_command_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
    entered: str,
    outcome: OperationOutcome | None,
) -> None:
    root = tmp_path / "instance"
    counter = tmp_path / "entered"
    counter.touch()
    killed = NativeOperationRecord.model_validate_json(
        await kill_host_at_cut(_killed_around_a_commit, root, cut)
    )
    assert counter.read_text() == entered

    _count_commands(monkeypatch, counter)
    reopened = create_test_http_app(root)
    async with reopened.router.lifespan_context(reopened):
        server = host_server_state(reopened)

        def settled(state: ContextView) -> bool:
            return not state.running_code and not state.open_operations

        await wait_for_context_state(
            server,
            context_id=killed.context_id,
            predicate=settled,
            what="the interrupted package command to settle",
        )
        state = await view_context(server.services.runtime, killed.context_id)
    found = state.find_operation(killed.operation_id)
    assert (None if found is None else found.outcome) == outcome
    assert counter.read_text() == entered
