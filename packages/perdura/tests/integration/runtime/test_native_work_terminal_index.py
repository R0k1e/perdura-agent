"""Native waits observe the exact committed terminal even after a WorkItem reopens."""

from __future__ import annotations

import sqlite3
from contextvars import ContextVar
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    permitted_personal_context,
    personal_context_id,
    post_directed_message,
)
from helpers.first_version_store import remove_work_terminal_projection
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.bootstrap.context_code_residency import ContextCodeEffects
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


def _work_waits(state: ContextState):
    return tuple(
        operation
        for operation in state.operations.operations
        if operation.request.name == "work.await_completion"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed literal CodeRun scripts create Work, write two versions of a test-owned file, and read committed result values; they start no external process or install.",
)
async def test_wait_takes_first_terminal_after_request_even_when_owner_reopens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    entered = anyio.Event()
    release = anyio.Event()
    observing = ContextVar("observing_work_terminal", default=False)
    execute = ContextCodeEffects.execute
    read_after = ContextSupervisor.read_after
    get_message = ContextSupervisor.get_message

    async def delayed_observation(self, request, **kwargs):
        if request.name != "work.await_completion":
            return await execute(self, request, **kwargs)
        entered.set()
        await release.wait()
        token = observing.set(True)
        try:
            return await execute(self, request, **kwargs)
        finally:
            observing.reset(token)

    async def no_raw_page(self, *args, **kwargs):
        assert not observing.get(), "Native Work wait must not page raw history"
        return await read_after(self, *args, **kwargs)

    async def no_raw_message(self, *args, **kwargs):
        assert not observing.get(), (
            "Native Work wait must not read a raw request or terminal Message"
        )
        return await get_message(self, *args, **kwargs)

    monkeypatch.setattr(ContextCodeEffects, "execute", delayed_observation)
    monkeypatch.setattr(ContextSupervisor, "read_after", no_raw_page)
    monkeypatch.setattr(ContextSupervisor, "get_message", no_raw_message)
    create = code_tool_turn(
        "Open durable Work.",
        "item = await work.create('Publish two versions', done_when='The versions are delivered.')\n"
        + return_expression(),
    )
    wait = code_tool_turn(
        "Wait for the first completion.",
        "observed = await item\n" + return_expression("observed"),
        background=True,
        notify="never",
    )
    complete = code_tool_turn(
        "Complete, reopen, and complete again.",
        "await item.start()\n"
        "path = me.agentdir / 'version.txt'\n"
        "path.write_text('first')\n"
        "await item.complete(result='first', files=[str(path)], title='First')\n"
        "await item.start()\n"
        "path.write_text('second')\n"
        "await item.complete(result='second', files=[str(path)], title='Second')\n"
        + return_expression(),
    )
    current = code_tool_turn(
        "Wait for the already completed item after restart.",
        "current_result = await item\n" + return_expression("current_result"),
    )
    async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
        async with open_lane_host(tmp_path) as host:
            owner = await permitted_personal_context(host)
            server = host_server_state(host.app)
            inference.answer_when(
                r"\"kind\": \"work.idle_reminded\"",
                "The WorkItem is ready for the controlled wait.",
            )
            inference.answer_when("create-terminal-race", create)
            await post_directed_message(host, owner, "create-terminal-race")
            created = await wait_for_context_state(
                server,
                context_id=owner,
                predicate=lambda state: len(state.code_runs.settled) == 1,
                what="the WorkItem creation to settle",
            )
            assert created.code_runs.settled[0].outcome is CodeRunOutcome.SUCCEEDED
            (item,) = created.work.items
            inference.answer_when("await-terminal-race", wait)
            await post_directed_message(host, owner, "await-terminal-race")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await entered.wait()
            waiting = await wait_for_context_state(
                server,
                context_id=owner,
                predicate=lambda state: any(
                    operation.phase is OperationPhase.EXECUTING
                    for operation in _work_waits(state)
                ),
                what="the first wait request to commit before observation",
            )
            (operation,) = _work_waits(waiting)
            assert operation.request_position is not None
            inference.answer_when("complete-terminal-race", complete)
            await post_directed_message(host, owner, "complete-terminal-race")
            completed = await wait_for_context_state(
                server,
                context_id=owner,
                predicate=lambda state: len(
                    state.results.work_completions(item.work_item_id)
                )
                == 2,
                what="both immutable Work publications to commit before the waiter observes",
            )
            current_item = completed.work.require(item.work_item_id)
            assert current_item.phase is WorkPhase.COMPLETED
            assert (
                current_item.returned is not None
                and current_item.returned.value == "second"
            )
            first_publication, second_publication = completed.results.work_completions(
                item.work_item_id
            )
            release.set()
            settled = await wait_for_context_state(
                server,
                context_id=owner,
                predicate=lambda state: len(state.code_runs.settled) == 3,
                what="the waiter and completing CodeRun to settle",
            )
            (observed,) = _work_waits(settled)
            assert observed.outcome is OperationOutcome.SUCCEEDED
            assert observed.request_position == operation.request_position
            assert observed.result is not None
            result = observed.result.value
            assert isinstance(result, dict)
            assert result["returned"] == {"value": "first"}
            assert result["terminal_message_id"] != str(
                current_item.terminal_message_id
            )
            first_result = result["result"]
            assert isinstance(first_result, dict)
            assert first_result["attachments"] == [
                f"result:{ref.version_id}" for ref in first_publication.refs
            ]
            assert first_publication.refs != second_publication.refs
        database = context_store_path(tmp_path, ContextId(owner))
        with sqlite3.connect(database) as connection:
            remove_work_terminal_projection(connection)
            connection.execute("PRAGMA user_version = 6")
        async with open_lane_host(tmp_path) as restarted:
            server = host_server_state(restarted.app)
            assert await personal_context_id(restarted) == owner
            retained = await server.services.runtime.contexts.read_current_operation(
                ContextId(owner), observed.operation_id
            )
            assert retained.request_position == observed.request_position
            inference.answer_when("current-terminal-race", current)
            await post_directed_message(restarted, owner, "current-terminal-race")
            observed_again = await wait_for_context_state(
                server,
                context_id=owner,
                predicate=lambda state: len(state.code_runs.settled) == 4,
                what="the already-terminal wait after Host restart",
            )
            (latest,) = (
                candidate
                for candidate in _work_waits(observed_again)
                if candidate.operation_id != observed.operation_id
            )
            assert (
                latest.outcome is OperationOutcome.SUCCEEDED
                and latest.result is not None
            )
            result = latest.result.value
            assert isinstance(result, dict)
            assert result["returned"] == {"value": "second"}
            assert result["terminal_message_id"] == str(
                current_item.terminal_message_id
            )
            latest_result = result["result"]
            assert isinstance(latest_result, dict)
            assert latest_result["attachments"] == [
                f"result:{ref.version_id}" for ref in second_publication.refs
            ]
