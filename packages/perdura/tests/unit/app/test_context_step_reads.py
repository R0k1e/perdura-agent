"""Native Step pages read their bounded answer instead of rewalking history."""

from collections.abc import Mapping
from dataclasses import dataclass, field

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from perdura.abi.notice.message import Message
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_step_queries import ContextStepQueries
from perdura.app.handle_contract_port import HandleContractReadPort
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    RequestId,
    RunId,
    SchemaVersion,
)
from returns.result import Success


@dataclass
class _Reads:
    state: ContextState
    log: Mapping[MessageId, Message]
    snapshots: int = 0
    queries: list[tuple[MessageId, ...]] = field(default_factory=list)

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        del call
        if context_id != self.state.record.context_id:
            raise LookupError("Wrong Context")
        self.snapshots += 1
        return self.state

    def _positioned(self, message_id: MessageId) -> PositionedMessage:
        return (
            LogPosition(tuple(self.log).index(message_id) + 1),
            SchemaVersion(1),
            self.log[message_id],
        )

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> Message:
        del call
        if context_id != self.state.record.context_id:
            raise LookupError("Wrong Context")
        return self.log[message_id]

    async def messages(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        message_ids: tuple[MessageId, ...],
    ) -> Mapping[MessageId, PositionedMessage]:
        del call
        if context_id != self.state.record.context_id:
            raise LookupError("Wrong Context")
        self.queries.append(message_ids)
        return {
            identity: self._positioned(identity)
            for identity in message_ids
            if identity in self.log
        }

    async def handle_contracts(
        self, call: BoundaryCallContext, run: RunRecord
    ) -> HandleContractReadPort:
        raise AssertionError("A Step summary does not request Handle contracts")

    async def memory_root(
        self, call: BoundaryCallContext, run: RunRecord
    ) -> str | None:
        raise AssertionError("A Step summary does not request memory configuration")


def _call() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("bounded-step-read"),
        principal_id="local:operator",
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("steps", (12, 40))
async def test_step_page_batches_the_wakes_it_renders(steps: int):
    fixture = long_context(
        runs=1,
        steps_per_run=steps,
        messages_per_run=13,
    )
    state = fixture.state.model_copy(
        update={
            "steps": tuple(
                step.model_copy(
                    update={
                        "wake_message_ids": tuple(
                            identity
                            for identity in step.wake_message_ids
                            if identity in fixture.log
                        )
                    }
                )
                for step in fixture.state.steps
            )
        }
    )
    reads = _Reads(state, fixture.log)
    result = await ContextStepQueries(reads).list_steps(
        _call(), LONG_CONTEXT_ID, RunId("run-0"), limit=5
    )
    assert isinstance(result, Success)
    page = result.unwrap()
    assert tuple(item.step_id for item in page.items) == state.runs[0].step_ids[:5]
    assert reads.snapshots == 1
    assert len(reads.queries) <= 2
    expected = {
        identity for step in state.steps[:5] for identity in step.wake_message_ids
    }
    assert set(identity for query in reads.queries for identity in query) == expected


@pytest.mark.anyio
async def test_empty_step_page_does_not_query_history():
    fixture = long_context(
        runs=1,
        steps_per_run=2,
        messages_per_run=0,
    )
    reads = _Reads(fixture.state, fixture.log)
    result = await ContextStepQueries(reads).list_steps(
        _call(),
        LONG_CONTEXT_ID,
        RunId("run-0"),
        after=fixture.state.runs[0].step_ids[-1],
    )
    assert isinstance(result, Success)
    assert result.unwrap().items == ()
    assert reads.queries == []


@pytest.mark.anyio
async def test_step_page_reads_shared_direct_causes_in_one_second_batch():
    fixture = long_context(
        runs=1,
        steps_per_run=6,
        messages_per_run=13,
    )
    state = fixture.state.model_copy(
        update={
            "steps": tuple(
                step.model_copy(
                    update={
                        "wake_message_ids": tuple(
                            identity
                            for identity in step.wake_message_ids
                            if identity in fixture.log
                        )
                    }
                )
                for step in fixture.state.steps
            )
        }
    )
    cause_id = MessageId("run-0:message-0")
    caused = {MessageId("run-0:message-1"), MessageId("run-0:message-2")}
    log = {
        identity: message.model_copy(
            update={"meta": message.meta.model_copy(update={"caused_by": cause_id})}
        )
        if identity in caused
        else message
        for identity, message in fixture.log.items()
    }
    reads = _Reads(state, log)
    result = await ContextStepQueries(reads).list_steps(
        _call(), LONG_CONTEXT_ID, RunId("run-0"), limit=5
    )
    assert isinstance(result, Success)
    assert len(result.unwrap().items) == 5
    assert len(reads.queries) == 2
    assert reads.queries[1] == (cause_id,)


@pytest.mark.anyio
async def test_workspace_step_page_crosses_runs_in_conversation_order():
    fixture = long_context(runs=2, steps_per_run=3, messages_per_run=0)
    state = fixture.state.model_copy(
        update={
            "steps": tuple(
                step.model_copy(update={"wake_message_ids": ()})
                for step in fixture.state.steps
            )
        }
    )
    queries = ContextStepQueries(_Reads(state, fixture.log))
    ordered = sorted(state.steps, key=lambda step: int(step.seq))

    around = await queries.list_context_steps(
        _call(), LONG_CONTEXT_ID, after_seq=int(ordered[1].seq), limit=3
    )
    assert isinstance(around, Success)
    page = around.unwrap()
    assert tuple(item.step_id for item in page.items) == tuple(
        step.step_id for step in ordered[2:5]
    )
    assert {item.run_id for item in page.items} == {
        ordered[2].run_id,
        ordered[3].run_id,
    }
    assert page.total == int(ordered[-1].seq) + 1
    assert page.next_after_seq == int(ordered[4].seq)

    last = await queries.list_context_steps(
        _call(), LONG_CONTEXT_ID, after_seq=int(ordered[3].seq)
    )
    assert isinstance(last, Success)
    assert last.unwrap().next_after_seq is None
