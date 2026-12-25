"""Native waits observe the exact committed terminal even after a WorkItem reopens."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    permitted_personal_context,
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    NATIVE_REPORT_RETURN_MARKER,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.app.context_delegation import ContextDelegations
from perdura.infra.coderun.code_residency import ContextCodeEffects
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio


def _work_waits(state: ContextView):
    return tuple(
        operation
        for operation in state.operations
        if operation.request.name == "work.await_completion"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed literal CodeRun scripts create Work, write two versions of a test-owned file, and read committed result values; they start no external process or install.",
)
async def test_wait_takes_first_terminal_after_request_even_when_owner_reopens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = anyio.Event()
    release = anyio.Event()
    observing = ContextVar("observing_work_terminal", default=False)
    carry_out = ContextCodeEffects.__call__
    read_after = ContextSupervisor.read_after
    get_message = ContextSupervisor.get_message

    class HeldStart:
        """The recorded start of a call, which then waits for the release."""

        def __init__(self, entry) -> None:
            self._entry = entry

        async def start(self, *args) -> None:
            await self._entry.start(*args)
            entered.set()
            await release.wait()
            observing.set(True)

    async def delayed_observation(self, request, *, entry, **kwargs):
        if request.name != "work.await_completion":
            return await carry_out(self, request, entry=entry, **kwargs)
        token = observing.set(False)
        try:
            return await carry_out(self, request, entry=HeldStart(entry), **kwargs)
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

    monkeypatch.setattr(ContextCodeEffects, "__call__", delayed_observation)
    monkeypatch.setattr(ContextSupervisor, "read_after", no_raw_page)
    monkeypatch.setattr(ContextSupervisor, "get_message", no_raw_message)
    create = execute_python_turn(
        "Open durable Work.",
        "item = await work.create('Publish two versions', done_when='The versions are delivered.')\n"
        + return_expression(),
    )
    wait = code_tool_turn(
        "Wait for the first completion.",
        f"observed = await item\nobserved  # {NATIVE_REPORT_RETURN_MARKER}",
        background=True,
        notify="never",
    )
    complete = execute_python_turn(
        "Complete, reopen, and complete again.",
        "path = me.agentdir / 'version.txt'\n"
        "path.write_text('first')\n"
        "await item.complete(result='first', files=[str(path)], title='First')\n"
        "await item.reopen()\n"
        "path.write_text('second')\n"
        "await item.complete(result='second', files=[str(path)], title='Second')\n"
        + return_expression(),
    )
    current = execute_python_turn(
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
                predicate=lambda state: len(state.code_run_ends) == 1,
                what="the WorkItem creation to settle",
            )
            assert created.code_run_ends[0].outcome is CodeRunOutcome.SUCCEEDED
            (item,) = created.work_items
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
                predicate=lambda state: len(state.publications_of(item.work_item_id))
                == 2,
                what="both immutable Work publications to commit before the waiter observes",
            )
            current_item = completed.work_item(item.work_item_id)
            assert current_item.phase is WorkPhase.COMPLETED
            newest_end = completed.ends_of(item.work_item_id)[-1]
            assert (
                newest_end.returned is not None
                and newest_end.returned.value == "second"
            )
            first_publication, second_publication = completed.publications_of(
                item.work_item_id
            )
            release.set()
            settled = await wait_for_context_state(
                server,
                context_id=owner,
                predicate=lambda state: len(state.code_run_ends) == 3,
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
        async with open_lane_host(tmp_path) as restarted:
            server = host_server_state(restarted.app)
            assert await personal_context_id(restarted) == owner
            retained = await server.services.runtime.contexts.read(
                ContextId(owner),
                lambda rows: rows.get(OPERATION, str(observed.operation_id)),
            )
            assert retained is not None
            assert retained.request_position == observed.request_position
            inference.answer_when("current-terminal-race", current)
            await post_directed_message(restarted, owner, "current-terminal-race")
            observed_again = await wait_for_context_state(
                server,
                context_id=owner,
                predicate=lambda state: len(state.code_run_ends) == 4,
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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed native program delegates real Work to a known Workspace and commits its result; the fixture removes an index row in its test-owned store.",
)
async def test_delegation_refuses_a_missing_committed_owner_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observing = ContextVar("observe_damaged_work_terminal", default=False)
    reconcile = ContextDelegations.reconcile_held

    async def held_reconcile(self: ContextDelegations, context_id: ContextId) -> None:
        # Let the real Work terminal commit before the first delegation
        # reconciliation. Only our explicit dispatcher call observes the damage.
        if observing.get():
            await reconcile(self, context_id)

    monkeypatch.setattr(ContextDelegations, "reconcile_held", held_reconcile)
    with DelegatedWorkInference(
        *(["Ready."] * 6),
        tasks={"damaged-terminal": "await item.complete(result='committed')\n'done'"},
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            workspace = ContextId(await permitted_workspace_context(host))
            personal = ContextId(await personal_context_id(host))
            server = host_server_state(host.app)
            runtime = server.services.runtime
            assert isinstance(runtime, ContextHostRuntime)
            inference.answer_when(
                "delegate-before-damage",
                code_tool_turn(
                    "Delegate durable work.",
                    f"delegated = await me.get({str(workspace)!r}).delegate('damaged-' + 'terminal')\n"
                    "delegated.work_item_id",
                ),
            )
            await post_directed_message(host, str(personal), "delegate-before-damage")
            completed = await wait_for_context_state(
                server,
                context_id=str(workspace),
                predicate=lambda state: any(
                    item.phase.is_terminal for item in state.work_items
                ),
                what="the actual delegated WorkItem terminal to commit",
            )
            (item,) = completed.work_items
            assert item.phase is WorkPhase.COMPLETED
            assert item.terminal_message_id is not None
            (end,) = completed.ends_of(item.work_item_id)
            assert end.returned is not None and end.returned.value == "committed"
            delegator = await view_context(runtime, personal)
            (record,) = delegator.delegations
            assert record.work_item_id == item.work_item_id
            assert record.outcome is None

            database = context_store_path(tmp_path, workspace)

            def damage() -> list[tuple[object, ...]]:
                with closing(sqlite3.connect(database)) as connection, connection:
                    facts = connection.execute(
                        "SELECT message_id, data_json FROM message_log "
                        "WHERE message_id = ?",
                        (item.terminal_message_id,),
                    ).fetchall()
                    assert len(facts) == 1
                    # The row goes as a store removes one: with its lookups.
                    connection.execute(
                        "DELETE FROM object_lookup WHERE number IN (SELECT number "
                        "FROM object WHERE kind = 'work_terminal' AND key = ?)",
                        (item.terminal_message_id,),
                    )
                    deleted = connection.execute(
                        "DELETE FROM object WHERE kind = 'work_terminal' AND key = ?",
                        (item.terminal_message_id,),
                    )
                    assert deleted.rowcount == 1
                    return facts

            # Off the event loop: the Host may still have a commit to finish.
            facts = await anyio.to_thread.run_sync(damage)

            token = observing.set(True)
            try:
                with pytest.raises(
                    ValueError,
                    match="Current delegated WorkItem has no committed owner terminal",
                ):
                    await runtime.conversations.dispatch_pending_context_conversation(
                        personal
                    )
            finally:
                observing.reset(token)

            assert (
                await view_context(runtime, personal)
            ).delegations == delegator.delegations
            assert (await view_context(runtime, workspace)).work_item(
                item.work_item_id
            ) == item
            with closing(sqlite3.connect(database)) as connection:
                assert (
                    connection.execute(
                        "SELECT number FROM object "
                        "WHERE kind = 'work_terminal' AND key = ?",
                        (item.terminal_message_id,),
                    ).fetchone()
                    is None
                )
                assert (
                    connection.execute(
                        "SELECT message_id, data_json FROM message_log WHERE message_id = ?",
                        (item.terminal_message_id,),
                    ).fetchall()
                    == facts
                )
