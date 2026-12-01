"""INBOX-COST-003: the Run inbox decides its invariants from one change.

Each case installs one changed inbox through the public replaced-node
validator the domain-command boundary runs, once with the suite-wide
cross-check (which also runs the full validator and rebuilds the inbox index)
and once without it, and states what the full validator states about the
same inbox: a valid change is installed, and every invariant it could break
is refused.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
)
from perdura.primitive.identity_span import CROSS_CHECK_INCREMENTAL_STATE_ENV

_RUN = RunId("task-inbox")
_OTHER_RUN = RunId("task-inbox-other")
_NAME = parse_message_name("plugin.shell.tool_result")


def _frame(index: int) -> RunInboxFrame:
    message_id = MessageId(f"message-{index}")
    return RunInboxFrame(
        message_id=message_id,
        schema_version=SchemaVersion(1),
        meta=MessageMeta(
            id=message_id,
            name=_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("inbox-test"),
            ),
            at=OccurredAt(float(index)),
        ),
        payload={"operation_id": f"operation-{index}"},
    )


def _delivery(
    index: int,
    *,
    run_id: RunId = _RUN,
    position: int | None = None,
    phase: RunInboxDeliveryPhase = RunInboxDeliveryPhase.CONSUMED,
) -> RunInboxDelivery:
    return RunInboxDelivery(
        run_id=run_id,
        message_id=MessageId(f"message-{index}"),
        position=LogPosition(index + 1 if position is None else position),
        phase=phase,
    )


def _inbox(size: int) -> RunInboxState:
    return RunInboxState(
        frames=tuple(_frame(index) for index in range(size)),
        deliveries=tuple(_delivery(index) for index in range(size)),
    )


def _install(previous: RunInboxState, candidate: RunInboxState) -> RunInboxState:
    return revalidate_replaced_nodes(
        candidate,
        previous=previous,
        model_type=RunInboxState,
        location="test_task_inbox_admits_a_change",
    )


def _appended(
    previous: RunInboxState,
    frames: tuple[RunInboxFrame, ...],
    deliveries: tuple[RunInboxDelivery, ...],
) -> RunInboxState:
    return RunInboxState.model_construct(
        frames=(*previous.frames, *frames),
        deliveries=(*previous.deliveries, *deliveries),
    )


_REFUSED: dict[str, Callable[[RunInboxState], RunInboxState]] = {
    "a frame arrives twice": lambda inbox: _appended(
        inbox, (_frame(3),), (_delivery(3, run_id=_OTHER_RUN, position=40),)
    ),
    "a Run is given one Message twice": lambda inbox: _appended(
        inbox, (), (_delivery(3, position=40),)
    ),
    "a delivery arrives without its frame": lambda inbox: _appended(
        inbox, (), (_delivery(90, position=40),)
    ),
    "a delivery arrives before the log position it follows": lambda inbox: (
        _appended(inbox, (_frame(90),), (_delivery(90, position=2),))
    ),
}


_RETAINED_FRAMES: dict[str, Callable[[RunInboxState], RunInboxState]] = {
    "a frame arrives without a delivery": lambda inbox: _appended(
        inbox, (_frame(90),), ()
    ),
    "a delivery leaves its frame behind": lambda inbox: (
        RunInboxState.model_construct(
            frames=inbox.frames, deliveries=inbox.deliveries[:-1]
        )
    ),
}


@pytest.fixture(params=[True, False], ids=["cross-checked", "incremental"])
def _cross_check(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if request.param:
        monkeypatch.setenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, "1")
    else:
        monkeypatch.delenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, raising=False)


@pytest.mark.usefixtures("_cross_check")
@pytest.mark.parametrize("case", sorted(_REFUSED))
def test_a_change_the_full_validator_refuses_is_refused(case: str) -> None:
    previous = _inbox(8)
    candidate = _REFUSED[case](previous)

    with pytest.raises(ValueError):
        RunInboxState(frames=candidate.frames, deliveries=candidate.deliveries)
    with pytest.raises(ValueError):
        _install(previous, candidate)


@pytest.mark.usefixtures("_cross_check")
@pytest.mark.parametrize("case", sorted(_RETAINED_FRAMES))
def test_a_frame_without_a_run_delivery_is_retained(case: str) -> None:
    previous = _inbox(8)
    candidate = _RETAINED_FRAMES[case](previous)
    rebuilt = RunInboxState(frames=candidate.frames, deliveries=candidate.deliveries)

    installed = _install(previous, candidate)

    assert installed == rebuilt
    assert installed.frames == candidate.frames
    assert installed.deliveries == candidate.deliveries


@pytest.mark.usefixtures("_cross_check")
def test_a_valid_change_is_installed_and_answers_like_a_rebuilt_inbox() -> None:
    previous = _inbox(8)
    arrived = previous.received(
        _frame(8),
        (
            _delivery(8, phase=RunInboxDeliveryPhase.PENDING, position=20),
            _delivery(
                8,
                run_id=_OTHER_RUN,
                phase=RunInboxDeliveryPhase.PENDING,
                position=20,
            ),
        ),
    )
    installed = _install(previous, arrived)
    step_id = StepId("step-reading")
    reserved = installed.with_deliveries_replaced(
        {
            len(installed.deliveries) - 2: installed.deliveries[-2].model_copy(
                update={
                    "phase": RunInboxDeliveryPhase.RESERVED,
                    "reserved_by_step_id": step_id,
                }
            )
        }
    )
    settled = _install(installed, reserved)
    rebuilt = RunInboxState(frames=settled.frames, deliveries=settled.deliveries)

    assert settled == rebuilt
    for inbox in (settled, rebuilt):
        assert inbox.pending(_RUN) == ()
        assert [delivery.run_id for delivery in inbox.pending(_OTHER_RUN)] == [
            _OTHER_RUN
        ]
        assert [
            delivery.message_id
            for _position, delivery in inbox.reserved_positions(step_id)
        ] == [MessageId("message-8")]
        assert inbox.frame(MessageId("message-8")) == _frame(8)
        assert inbox.frames_naming_operation("operation-8") == (_frame(8),)
        assert [
            delivery.message_id
            for delivery in inbox.deliveries_after(_RUN, LogPosition(7))
        ] == [MessageId("message-7"), MessageId("message-8")]
