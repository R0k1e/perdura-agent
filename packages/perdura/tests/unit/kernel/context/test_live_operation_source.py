"""A call may ask and act only while the source its own origin names is live.

Code proves it with its claim. Each condition is broken alone: the Context's
own Commands build the call, and one stored row is then changed.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.infra.runtime.execution.pre_effect_authorization import resume_allowed
from perdura.kernel.context.call_source import require_live_call
from perdura.kernel.context.code_run_state import (
    CodeGoalRevision,
    CodeRunClaim,
    CodeRunOutcome,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    GOAL_REVISION,
    INFERENCE,
    OPERATION,
    context_of,
    context_record,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RequestId,
)

pytestmark = pytest.mark.anyio

_Break = Callable[["_Asking"], Awaitable[None]]


class _Asking:
    """One call of running code, which an Inference submitted."""

    def __init__(
        self, context: LivedContext, claim: CodeRunClaim, call: NativeOperationRecord
    ) -> None:
        self.context, self.claim, self.call = context, claim, call

    async def epoch(self) -> int:
        record = await self.context.store.read(context_record)
        return record.permission_goal_epoch

    async def is_live(
        self, goal_epoch: int, *, require_interactive: bool = True
    ) -> bool:
        identity = str(self.call.operation_id)
        try:
            await self.context.store.read(
                lambda rows: require_live_call(
                    rows,
                    rows.get(OPERATION, identity),
                    goal_epoch=goal_epoch,
                    require_interactive=require_interactive,
                )
            )
        except ContextCommandRefused:
            return False
        return True

    async def continues(self) -> bool:
        identity = str(self.call.operation_id)

        def question(rows) -> bool:
            operation = rows.get(OPERATION, identity)
            assert operation is not None
            return resume_allowed(rows, operation)

        return await self.context.store.read(question)


@pytest.fixture
async def asking(tmp_path: Path) -> AsyncIterator[_Asking]:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        inference = await context.answers(await context.hears("Send it"))
        claim = await context.runs("code", inference)
        call = await context.calls(
            claim,
            "communication.channel.send",
            {},
            phase=OperationPhase.REQUEST_COMMITTED,
        )
        yield _Asking(context, claim, call)
    finally:
        await context.close()


def _record(**change: object) -> _Break:
    async def broken(asking: _Asking) -> None:
        await asking.context.store.step(
            lambda tx: tx.put(context_of(tx).model_copy(update=change))
        )

    return broken


def _call(**change: object) -> _Break:
    async def broken(asking: _Asking) -> None:
        def write(tx) -> None:
            operation = tx.get(OPERATION, str(asking.call.operation_id))
            tx.put(operation.model_copy(update=change))

        await asking.context.store.step(write)

    return broken


async def _settled(asking: _Asking) -> None:
    await asking.context.breaks(asking.call, OperationOutcome.CANCELLED)


async def _not_running(asking: _Asking) -> None:
    await asking.context.store.step(
        lambda tx: tx.delete(tx.get(CODE_RUN_CLAIM, str(asking.claim.claim_id)))
    )


async def _revised(asking: _Asking) -> None:
    await asking.context.store.step(
        lambda tx: tx.put(CodeGoalRevision(value=1))
        if tx.get(GOAL_REVISION, "singleton") is None
        else tx.put(tx.get(GOAL_REVISION, "singleton").model_copy(update={"value": 1}))
    )


async def _cancel_requested(asking: _Asking) -> None:
    def write(tx) -> None:
        record = tx.get(CODE_RUN_RECORD, str(asking.claim.code_run_id))
        tx.put(record.model_copy(update={"cancel_reason": "Stop it"}))

    await asking.context.store.step(write)


async def _not_interactive(asking: _Asking) -> None:
    def write(tx) -> None:
        (admission,) = tx.all(INFERENCE)
        tx.put(
            admission.model_copy(
                update={"interaction_mode": RunInteractionMode.NON_INTERACTIVE}
            )
        )

    await asking.context.store.step(write)


async def test_a_running_source_can_ask(asking: _Asking) -> None:
    assert await asking.is_live(await asking.epoch())


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(_record(lifecycle=ContextLifecycle.CLOSED), id="closed"),
        pytest.param(_record(opened_message_id=None), id="not-opened"),
        pytest.param(_record(paused=True), id="paused"),
        pytest.param(_record(permission_goal_epoch=7), id="another-goal"),
        pytest.param(_settled, id="settled"),
        pytest.param(_call(context_id=ContextId("another")), id="another-context"),
        pytest.param(_not_running, id="not-running"),
        pytest.param(_revised, id="revised"),
        pytest.param(_cancel_requested, id="cancel-requested"),
        pytest.param(
            _call(origin=CodeRunOperationOrigin(claim_message_id=MessageId("another"))),
            id="another-claim",
        ),
    ],
)
async def test_each_broken_condition_refuses_the_call(
    asking: _Asking, broken: _Break
) -> None:
    epoch = await asking.epoch()
    await broken(asking)
    assert not await asking.is_live(epoch)


async def test_a_request_that_forbids_questions_only_stops_the_asking(
    asking: _Asking,
) -> None:
    epoch = await asking.epoch()
    await _not_interactive(asking)
    assert not await asking.is_live(epoch)
    assert await asking.is_live(epoch, require_interactive=False)


@pytest.mark.parametrize(
    ("phase", "handle", "live"),
    [
        (OperationPhase.EXECUTING, True, True),
        (OperationPhase.REQUEST_COMMITTED, True, False),
        (OperationPhase.EXECUTING, False, False),
    ],
)
async def test_only_the_work_of_a_handle_outlives_its_code(
    asking: _Asking, phase: OperationPhase, handle: bool, live: bool
) -> None:
    epoch = await asking.epoch()
    await _not_running(asking)
    await _call(
        phase=phase,
        host_handle_source_operation_id=OperationId("started-by") if handle else None,
    )(asking)
    assert await asking.is_live(epoch) is live


async def _after_its_code(
    asking: _Asking,
    outcome: CodeRunOutcome = CodeRunOutcome.CANCELLED,
    beside: tuple[str, OperationPhase] | None = None,
) -> None:
    """The same call, waiting for an approval, once its code has settled.

    `beside` is another call the code made, left where that phase says.
    """

    await asking.context.asks(asking.call, MessageId("card"))
    if beside is not None:
        name, phase = beside
        await asking.context.calls(asking.claim, name, {}, phase=phase)
    await asking.context.ends(asking.claim, outcome=outcome)


@pytest.mark.parametrize(
    "outcome",
    [
        CodeRunOutcome.SUCCEEDED,
        CodeRunOutcome.FAILED,
        CodeRunOutcome.CANCELLED,
        CodeRunOutcome.INTERRUPTED,
    ],
)
async def test_a_waiting_call_outlives_its_code_but_asks_no_more(
    asking: _Asking, outcome: CodeRunOutcome
) -> None:
    epoch = await asking.epoch()
    await _after_its_code(asking, outcome)
    assert await asking.continues()
    assert await asking.is_live(epoch, require_interactive=False)
    assert not await asking.is_live(epoch)


async def _unknown_code(asking: _Asking) -> None:
    await asking.context.store.step(
        lambda tx: tx.delete(tx.get(CODE_RUN_SETTLEMENT, str(asking.claim.code_run_id)))
    )


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(_record(lifecycle=ContextLifecycle.CLOSING), id="closing"),
        pytest.param(_record(paused=True), id="paused"),
        pytest.param(_record(permission_goal_epoch=7), id="another-goal"),
        pytest.param(
            _record(control_revision=1, last_cancel_revision=1), id="cancelled"
        ),
        pytest.param(_revised, id="revised"),
        pytest.param(_unknown_code, id="unknown-code"),
        pytest.param(_call(authorization=None), id="never-asked"),
    ],
)
async def test_a_stopped_context_ends_the_call_its_code_left(
    asking: _Asking, broken: _Break
) -> None:
    await _after_its_code(asking)
    assert await asking.continues()
    await broken(asking)
    assert not await asking.continues()


@pytest.mark.parametrize("restarted", [False, True])
async def test_no_later_control_revives_a_cancelled_call(
    asking: _Asking, tmp_path: Path, restarted: bool
) -> None:
    """The Host may not have ended the call yet when its late approval comes."""

    await _after_its_code(asking)
    await asking.context.cancels()
    await asking.context.pauses()
    await asking.context.resumes()
    if restarted:
        asking.context = await asking.context.reopened(tmp_path / "domain.db")
    assert not await asking.continues()


async def test_cancelled_code_asks_for_nothing_more(asking: _Asking) -> None:
    """Its process may not have heard of the cancel yet."""

    await asking.context.cancels()
    with pytest.raises(ContextCommandRefused):
        await asking.context.calls(
            asking.claim,
            "web.download",
            {},
            phase=OperationPhase.REQUEST_COMMITTED,
        )


async def test_a_call_made_after_a_cancel_waits_on(asking: _Asking) -> None:
    await asking.context.cancels()
    inference = await asking.context.answers(await asking.context.hears("Send another"))
    asking.claim = await asking.context.runs("later-code", inference)
    asking.call = await asking.context.calls(
        asking.claim,
        "communication.channel.send",
        {},
        phase=OperationPhase.REQUEST_COMMITTED,
    )
    await _after_its_code(asking)
    assert await asking.continues()


@pytest.mark.parametrize(
    ("outcome", "name", "phase", "continues"),
    [
        (CodeRunOutcome.INTERRUPTED, "web.fetch", OperationPhase.EXECUTING, False),
        (
            CodeRunOutcome.INTERRUPTED,
            "web.fetch",
            OperationPhase.REQUEST_COMMITTED,
            True,
        ),
        (
            CodeRunOutcome.INTERRUPTED,
            min(WAIT_ONLY_SYSCALLS),
            OperationPhase.EXECUTING,
            True,
        ),
        (CodeRunOutcome.FAILED, "web.fetch", OperationPhase.EXECUTING, True),
    ],
    ids=["unknown-effect", "unstarted-effect", "only-a-wait", "not-interrupted"],
)
async def test_an_unknown_effect_of_interrupted_code_ends_its_other_calls(
    asking: _Asking,
    outcome: CodeRunOutcome,
    name: str,
    phase: OperationPhase,
    continues: bool,
) -> None:
    await _after_its_code(asking, outcome, (name, phase))
    assert await asking.continues() is continues


async def test_an_origin_without_an_execution_cannot_be_asked(
    asking: _Asking,
) -> None:
    epoch = await asking.epoch()
    context_id = asking.context.store.context_id
    await _call(
        origin=AppPortOperationOrigin(
            context_id=context_id,
            declaring_context_id=context_id,
            name=PluginName("app"),
            version=PluginVersion("1.0.0"),
            content_digest=PluginContentDigest("0" * 64),
            activation_message_id=MessageId("code-claim"),
            port_name="port",
            call_id=RequestId("request"),
        )
    )(asking)
    assert not await asking.is_live(epoch)
