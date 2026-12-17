"""Completion work is isolated by Context and Operation identity."""

import asyncio

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.plugins.tool.handle_completion_tasks import HandleCompletionTasks
from perdura.primitive.identities import ContextId, OperationId, RunId


@pytest.mark.asyncio
async def test_same_operation_text_in_other_contexts_has_independent_completion():
    completions = HandleCompletionTasks()
    finished: set[str] = set()
    ready = asyncio.Event()

    async def complete(owner: str) -> None:
        finished.add(owner)
        if len(finished) == 2:
            ready.set()

    operation_id = OperationId("same")
    completions.schedule(
        operation_id,
        lambda: complete("one"),
        context_id=ContextId("one"),
        run_id=RunId("run"),
    )
    completions.schedule(
        operation_id,
        lambda: complete("duplicate"),
        context_id=ContextId("one"),
        run_id=RunId("run"),
    )
    completions.schedule(
        operation_id,
        lambda: complete("two"),
        context_id=ContextId("two"),
        run_id=RunId("run"),
    )
    await asyncio.wait_for(ready.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS)
    assert finished == {"one", "two"}
    await completions.shutdown()


@pytest.mark.asyncio
async def test_context_release_stops_its_work_and_suppresses_late_completion():
    completions = HandleCompletionTasks()
    closed: list[str] = []
    context_id = ContextId("owner")

    async def close_one() -> None:
        closed.append("one")

    async def close_two() -> None:
        closed.append("two")

    completions.register_context_work(
        OperationId("first"),
        context_id=context_id,
        run_id=RunId("one"),
        close=close_one,
    )
    completions.register_context_work(
        OperationId("second"),
        context_id=context_id,
        run_id=RunId("two"),
        close=close_two,
    )
    assert closed == []
    await completions.release_context(context_id)
    assert closed == ["one", "two"]

    async def late() -> None:
        raise AssertionError("A released Context cannot create a completion")

    completions.schedule(
        OperationId("late"), late, context_id=context_id, run_id=RunId("one")
    )
    await completions.shutdown()
