"""A recorded call acts only in its phase, for its owner, while its source lives."""

from collections.abc import Callable
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import code_call, running_code
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.json import JsonObject
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.context_call_questions import (
    EXECUTING,
    UNSETTLED,
    authorizing_call,
    finished_im_setup,
    im_setup_profile_name,
    live_call,
    live_im_setup,
)
from perdura.kernel.context.code_run_state import CodeGoalRevision
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    OPERATION,
    ContextTransaction,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_CALLER = ContextCaller(
    context_id=CONTEXT, run_id=None, operation_id=OperationId("call-a")
)


async def _store(
    tmp_path: Path, phase: OperationPhase = OperationPhase.EXECUTING
) -> ContextStore:
    return await open_context_store(
        tmp_path / "domain.db",
        *running_code("a"),
        code_call("a", "communication.channel.send", {}, phase=phase),
    )


async def _denied(store: ContextStore, question, match: str) -> None:
    with pytest.raises(ContextAccessDenied, match=match):
        await store.read(question)


async def test_an_effect_waits_for_its_barrier(tmp_path: Path) -> None:
    store = await _store(tmp_path, OperationPhase.REQUEST_COMMITTED)
    prepared = await store.read(lambda rows: live_call(rows, _CALLER, UNSETTLED))
    assert prepared.operation_id == _CALLER.operation_id
    await _denied(
        store, lambda rows: live_call(rows, _CALLER, EXECUTING), "is not executing"
    )
    await store.step(
        lambda tx: tx.put(
            prepared.model_copy(update={"phase": OperationPhase.EXECUTING})
        )
    )
    assert await store.read(lambda rows: live_call(rows, _CALLER, EXECUTING))
    await store.log.close()


async def test_a_call_belongs_to_who_made_it(tmp_path: Path) -> None:
    store = await _store(tmp_path)
    for other in (
        {"operation_id": OperationId("absent")},
        {"context_id": ContextId("context-2")},
        {"run_id": RunId("run")},
    ):
        caller = _CALLER.model_copy(update=other)
        await _denied(
            store,
            lambda rows, caller=caller: live_call(rows, caller, EXECUTING),
            "does not own its recorded operation",
        )
        await _denied(
            store,
            lambda rows, caller=caller: authorizing_call(
                rows, caller, asks_for_a_decision=False
            ),
            "requires its unsettled operation",
        )
    await store.log.close()


def _code_ended(tx: ContextTransaction) -> None:
    tx.delete(tx.get(CODE_RUN, "run-a"), tx.get(CODE_RUN_CLAIM, "claim-a"))


def _code_cancelled(tx: ContextTransaction) -> None:
    code = tx.get(CODE_RUN, "run-a")
    assert code is not None
    tx.put(code.model_copy(update={"cancel_reason": "stop"}))


@pytest.mark.parametrize(
    ("name", "ends"),
    [
        ("code ended", _code_ended),
        ("code cancelled", _code_cancelled),
        ("instructions changed", lambda tx: tx.put(CodeGoalRevision(value=1))),
        (
            "closed",
            lambda tx: tx.put(
                tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
            ),
        ),
        (
            "paused",
            lambda tx: tx.put(tx.context.model_copy(update={"paused": True})),
        ),
    ],
)
async def test_a_call_without_a_live_source_reaches_nothing(
    tmp_path: Path, name: str, ends: Callable[[ContextTransaction], None]
) -> None:
    store = await _store(tmp_path)
    await store.step(ends)
    for question in (
        lambda rows: live_call(rows, _CALLER, EXECUTING),
        lambda rows: live_call(rows, _CALLER, UNSETTLED),
        lambda rows: authorizing_call(rows, _CALLER, asks_for_a_decision=True),
    ):
        await _denied(store, question, "no live originating operation")
    await store.log.close()


def _setup_call(
    name: str, operation: str, tool: str, arguments: JsonObject, **fields: object
) -> NativeOperationRecord:
    call = code_call("a", operation, arguments)
    return call.model_copy(
        update={
            "operation_id": OperationId(name),
            "request_message_id": MessageId(f"{name}:requested"),
            "request": call.request.model_copy(update={"tool_name": tool}),
            **fields,
        }
    )


async def test_only_its_own_setup_goes_on(tmp_path: Path) -> None:
    tool = "comms.slack.setup.begin"
    begin = _setup_call("begin", "im.setup.begin", tool, {"scope": "context"})
    arguments: JsonObject = {
        "kind": "im_setup_lifecycle",
        "session_id": "session",
        "source_operation_id": "begin",
        "name": "work",
    }
    lifecycle = _setup_call("lifecycle", "im.setup.lifecycle", tool, arguments)
    store = await open_context_store(
        tmp_path / "domain.db", *running_code("a"), begin, lifecycle
    )
    identity = OperationId("lifecycle")

    def setup(session: str = "session"):
        return lambda rows: live_im_setup(rows, CONTEXT, identity, session)

    def finished(rows):
        return finished_im_setup(rows, CONTEXT, identity, "session")

    executing, began = await store.read(setup())
    assert (executing.operation_id, began.operation_id) == (identity, "begin")
    assert await store.read(finished) is None
    await _denied(store, setup("another"), "exact executing lifecycle")
    outside = begin.model_copy(
        update={
            "request": begin.request.model_copy(update={"arguments": {"scope": "all"}})
        }
    )
    await store.step(lambda tx: tx.put(outside))
    await _denied(store, setup(), "cannot write outside its own Context")
    renamed = begin.model_copy(
        update={"request": begin.request.model_copy(update={"tool_name": "web.fetch"})}
    )
    await store.step(lambda tx: tx.put(renamed))
    await _denied(store, setup(), "does not match its provider Tool")
    await store.step(lambda tx: tx.delete(tx.get(OPERATION, "begin")))
    await _denied(store, setup(), "does not match its source operation")

    done = NativeOperationRecord.model_validate(
        lifecycle.model_dump()
        | {
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId("ended"),
            "terminal_at": OccurredAt(3.0),
            "result": {"value": {}},
        }
    )
    await store.step(lambda tx: tx.put(done))
    ended = await store.read(finished)
    assert ended is not None
    assert im_setup_profile_name(ended) == "work"
    await _denied(store, setup(), "exact executing lifecycle")
    await store.log.close()
