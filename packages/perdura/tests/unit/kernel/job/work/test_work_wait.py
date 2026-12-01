from __future__ import annotations

import pytest
from helpers.work_item_grounding import grounding_refs
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    agent_visible_gist,
)
from perdura.abi.notice.message_visibility import AgentVisibleWaitBinding
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.scheduling.models import (
    ScheduleId,
    SchedulePhase,
    ScheduleState,
)
from perdura.kernel.context.scheduling.reducer import reduce_schedule_registered
from perdura.kernel.context.work.decisions import (
    decide_create_work_item,
    decide_start_work_item,
)
from perdura.kernel.context.work.models import (
    CreateWorkItem,
    FireWorkDeadline,
    RegisterWorkWait,
    ResolveWorkWait,
    StartWorkItem,
    WorkItemId,
    WorkPhase,
    WorkResolutionMessage,
    WorkState,
    WorkWaitResolutionEntry,
    WorkWaitResolved,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.context.work.reducer import (
    reduce_wait_registered,
    reduce_wait_resolved,
    reduce_work_created,
    reduce_work_started,
)
from perdura.kernel.context.work.reply_refusal import decide_refuse_wait
from perdura.kernel.context.work.state import WorkTransitionError
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageMatch,
    MessageWorkWait,
    WorkWaitWakeReason,
    evaluate_message_match,
    message_matches,
)
from perdura.kernel.context.work.wait_decisions import (
    decide_fire_deadline,
    decide_register_wait,
    decide_resolve_wait,
)
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict, ValidationError


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


def _message(
    message_id: str,
    *,
    reply_to: str | None = None,
    value: int = 1,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("test.value"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:work"),
            ),
            at=OccurredAt(1.0),
            reply_to=MessageId(reply_to) if reply_to is not None else None,
        ),
        data=_Payload(value=value),
    )


def _agent_visible(meta: MessageMeta, data: object) -> JsonObject | None:
    """The `{meta, gist}` a Run's mailbox item carries for one candidate.

    `evaluate_message_match` is pure over whatever view it is given: which
    Messages a Run is shown, and how a payload is projected, are the
    presentation registry's questions and are proved end to end in
    tests/unit/kernel/context/work/test_work_wait_and_match.py. This states the
    same two members through the same models the mailbox item reads --
    `AgentVisibleMessageMeta` as `item.meta` dumps it, and `agent_visible_gist`
    -- for the fixture Messages in this module.
    """

    visible = AgentVisibleMessage.model_validate(
        {
            "meta": {
                "message_id": meta.id,
                "name": meta.name,
                "source": meta.source,
                "authority": MessageAuthority.RUNTIME,
                "at": render_iso_timestamp(float(meta.at), timezone_name=None),
                "reply_to": meta.reply_to,
                "caused_by": meta.caused_by,
            },
            "data": (
                data.model_dump(mode="json") if isinstance(data, BaseModel) else data
            ),
        }
    )
    return {
        "meta": visible.meta.model_dump(mode="json"),
        "gist": agent_visible_gist(visible.data),
    }


def _never_shown(meta: MessageMeta, data: object) -> JsonObject | None:
    """The view a Message with no registered presentation produces."""

    del meta, data
    return None


def _views(run_id: RunId) -> AgentVisibleWaitBinding:
    del run_id
    return _agent_visible


def _active_state() -> WorkState:
    created = decide_create_work_item(
        CreateWorkItem(
            work_item_id=WorkItemId("work-1"),
            context_id=ContextId("context-1"),
            goal="goal",
            initial_refs=grounding_refs(),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("created"),
            occurred_at=OccurredAt(1.0),
        ),
        WorkState(),
    )
    ready = reduce_work_created(WorkState(), created)
    return reduce_work_started(
        ready,
        decide_start_work_item(
            StartWorkItem(
                work_item_id=WorkItemId("work-1"),
                message_id=MessageId("started"),
                occurred_at=OccurredAt(2.0),
            ),
            ready,
        ),
    )


def _resolution(message: Message) -> WorkResolutionMessage:
    return WorkResolutionMessage(
        meta=message.meta,
        data=message.data.model_dump(mode="json"),
    )


def test_reply_wait_matches_only_exact_reply_parent() -> None:
    state = _active_state()
    decision = decide_register_wait(
        RegisterWorkWait(
            run_id=RunId("run-1"),
            work_item_id=WorkItemId("work-1"),
            wait=MessageWorkWait(
                matches=(MessageMatch(reply_to=MessageId("question")),)
            ),
            message_id=MessageId("registration"),
            occurred_at=OccurredAt(3.0),
        ),
        state,
        ScheduleState(),
    )
    waiting = reduce_wait_registered(
        state,
        decision.work_wait_registered,
        registration_id=MessageId("registration"),
    )

    with pytest.raises(WorkTransitionError, match="owner mismatch"):
        reduce_wait_resolved(
            waiting,
            WorkWaitResolved(
                work_item_id=WorkItemId("another-work"),
                registration_id=MessageId("registration"),
                resolution_ids=(MessageId("answer"),),
            ),
        )
    with pytest.raises(WorkTransitionError, match="owner mismatch"):
        decide_resolve_wait(
            ResolveWorkWait(
                work_item_id=WorkItemId("another-work"),
                registration_id=MessageId("registration"),
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=MessageId("answer"),
                        resolution_message=_resolution(
                            _message("answer", reply_to="question")
                        ),
                        resolution_position=2,
                    ),
                ),
                registration_position=1,
                message_id=MessageId("mismatched-owner-resolution"),
                occurred_at=OccurredAt(4.0),
            ),
            waiting,
            ScheduleState(),
            views=_views,
        )

    with pytest.raises(WorkTransitionError, match="does not satisfy"):
        decide_resolve_wait(
            ResolveWorkWait(
                work_item_id=WorkItemId("work-1"),
                registration_id=MessageId("registration"),
                resolutions=(
                    WorkWaitResolutionEntry(
                        resolution_id=MessageId("wrong"),
                        resolution_message=_resolution(
                            _message("wrong", reply_to="another")
                        ),
                        resolution_position=2,
                    ),
                ),
                registration_position=1,
                message_id=MessageId("wrong-resolution"),
                occurred_at=OccurredAt(4.0),
            ),
            waiting,
            ScheduleState(),
            views=_views,
        )
    resolved = decide_resolve_wait(
        ResolveWorkWait(
            work_item_id=WorkItemId("work-1"),
            registration_id=MessageId("registration"),
            resolutions=(
                WorkWaitResolutionEntry(
                    resolution_id=MessageId("answer"),
                    resolution_message=_resolution(
                        _message("answer", reply_to="question")
                    ),
                    resolution_position=2,
                ),
            ),
            registration_position=1,
            message_id=MessageId("resolved"),
            occurred_at=OccurredAt(4.0),
        ),
        waiting,
        ScheduleState(),
        views=_views,
    )
    assert (
        reduce_wait_resolved(waiting, resolved.work_wait_resolved)
        .require(WorkItemId("work-1"))
        .phase
        is WorkPhase.ACTIVE
    )


def test_wake_reason_catalog_includes_refused() -> None:
    assert {member.value for member in WorkWaitWakeReason} == {
        "handle_ready",
        "matching_message",
        "timeout",
        "refused",
    }


def test_decide_refuse_wait_settles_as_refused_without_matching() -> None:
    state = _active_state()
    outbound = MessageId("question")
    decision = decide_register_wait(
        RegisterWorkWait(
            run_id=RunId("run-1"),
            work_item_id=WorkItemId("work-1"),
            wait=MessageWorkWait(matches=(MessageMatch(reply_to=outbound),)),
            message_id=MessageId("registration"),
            occurred_at=OccurredAt(3.0),
        ),
        state,
        ScheduleState(),
    )
    waiting = reduce_wait_registered(
        state,
        decision.work_wait_registered,
        registration_id=MessageId("registration"),
    )
    refusal_id = MessageId("reply-refused")

    refused = decide_refuse_wait(
        work_item_id=WorkItemId("work-1"),
        registration_id=MessageId("registration"),
        refusal_message_id=refusal_id,
        outbound_message_id=outbound,
        state=waiting,
        schedules=ScheduleState(),
    )

    assert refused.work_wait_resolved.wake_reason is WorkWaitWakeReason.REFUSED
    assert refused.work_wait_resolved.resolution_ids == (refusal_id,)
    assert refused.schedule_cancelled is None
    settled = reduce_wait_resolved(waiting, refused.work_wait_resolved)
    assert settled.require(WorkItemId("work-1")).active_wait is None


def test_decide_refuse_wait_does_not_call_message_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _active_state()
    outbound = MessageId("question")
    decision = decide_register_wait(
        RegisterWorkWait(
            run_id=RunId("run-1"),
            work_item_id=WorkItemId("work-1"),
            wait=MessageWorkWait(matches=(MessageMatch(reply_to=outbound),)),
            message_id=MessageId("registration"),
            occurred_at=OccurredAt(3.0),
        ),
        state,
        ScheduleState(),
    )
    waiting = reduce_wait_registered(
        state,
        decision.work_wait_registered,
        registration_id=MessageId("registration"),
    )

    def _forbidden(*args: object, **kwargs: object) -> bool:
        del args, kwargs
        raise AssertionError("decide_refuse_wait must not call message_matches")

    monkeypatch.setattr(
        "perdura.kernel.context.work.wait_decisions.message_matches",
        _forbidden,
    )
    monkeypatch.setattr(
        "perdura.kernel.context.work.wait.message_matches",
        _forbidden,
    )

    refused = decide_refuse_wait(
        work_item_id=WorkItemId("work-1"),
        registration_id=MessageId("registration"),
        refusal_message_id=MessageId("reply-refused"),
        outbound_message_id=outbound,
        state=waiting,
        schedules=ScheduleState(),
    )

    assert refused.work_wait_resolved.wake_reason is WorkWaitWakeReason.REFUSED


def test_message_match_allows_any_message_and_conjoins_constraints() -> None:
    any_message = MessageMatch()
    assert message_matches(any_message, _message("anything"), view=_agent_visible)

    match = MessageMatch(
        reply_to=MessageId("question"),
        cel_condition=CelCondition(
            expression=(
                'message.meta.name == "test.value" && '
                'message.meta.source.kind == "runtime" && '
                "message.gist.value == 1"
            )
        ),
    )
    assert message_matches(
        match,
        _message("answer", reply_to="question"),
        view=_agent_visible,
    )
    assert not message_matches(
        match,
        _message("wrong-reply", reply_to="another"),
        view=_agent_visible,
    )
    assert not message_matches(
        match,
        _message("wrong-payload", reply_to="question", value=2),
        view=_agent_visible,
    )


def test_message_condition_reads_the_agent_visible_message() -> None:
    """WAIT-VIEW-001: every member a condition may read is a member the

    mailbox item carries. `message_id` is the visible meta's name for the
    identity, `at` is the rendered timestamp string, and the payload is
    reached through `gist`.
    """

    match = MessageMatch(
        cel_condition=CelCondition(
            expression=(
                'message.meta.message_id == "matching" && '
                'message.meta.name == "test.value" && '
                "message.meta.reply_to == null && "
                "message.meta.caused_by == null && "
                'message.meta.at == "1970-01-01T00:00:01+00:00" && '
                "message.gist.value >= 2"
            )
        ),
    )

    assert message_matches(match, _message("matching", value=2), view=_agent_visible)
    assert not message_matches(
        match,
        _message("matching", value=1),
        view=_agent_visible,
    )

    incompatible = _message("matching").model_copy(
        update={"data": {"value": "not-an-integer"}}
    )
    evaluated = evaluate_message_match(match, incompatible, view=_agent_visible)
    assert evaluated.matched is False
    assert evaluated.condition_failure is not None
    assert evaluated.condition_failure.reason.value == "evaluation_failed"


def test_a_message_the_run_was_not_shown_matches_no_condition() -> None:
    """WAIT-VIEW-003: a candidate with no Agent-visible view is a non-match

    and not an evaluation failure, so nothing is reported about it. The
    Agent was never shown the Message, so no wait of that Agent's can be
    waiting on it.
    """

    match = MessageMatch(
        cel_condition=CelCondition(expression='message.meta.name == "test.value"'),
    )

    shown = evaluate_message_match(match, _message("shown"), view=_agent_visible)
    assert shown.matched is True

    unshown = evaluate_message_match(match, _message("unshown"), view=_never_shown)
    assert unshown.matched is False
    assert unshown.condition_failure is None


def test_a_fixed_scope_work_item_record_is_refused_by_the_native_codec() -> None:
    """A Task-owned store cannot be decoded as native Context/Run state."""

    fixed_scope_record = {
        "work_item_id": "work-legacy",
        "task_id": "task-legacy",
        "goal": "await a reply written before native Context ownership",
        "phase": "active",
        "refs": [],
        "active_wait": {
            "registration_id": "registration-legacy",
            "registration_position": None,
            "wait": {
                "kind": "message",
                "matches": [
                    {
                        "reply_to": None,
                        "condition": {
                            "expression": 'message.meta.name == "handle.ready"'
                        },
                        "awaited_identity": None,
                    }
                ],
                "deadline_at": None,
            },
        },
        "origin": "agent",
    }

    with pytest.raises(ValidationError):
        WorkItemRecord.model_validate(fixed_scope_record)


def test_deadline_registration_fire_and_resolution_are_atomic_domain_batches() -> None:
    state = _active_state()
    registration = decide_register_wait(
        RegisterWorkWait(
            run_id=RunId("run-1"),
            work_item_id=WorkItemId("work-1"),
            wait=DeadlineWorkWait(due_at=10.0),
            deadline_schedule_id=ScheduleId("deadline"),
            message_id=MessageId("registration"),
            occurred_at=OccurredAt(3.0),
            schedule_message_id=MessageId("schedule-registered"),
        ),
        state,
        ScheduleState(),
    )
    assert registration.schedule_registered is not None
    schedules = reduce_schedule_registered(
        ScheduleState(), registration.schedule_registered
    )
    waiting = reduce_wait_registered(
        state,
        registration.work_wait_registered,
        registration_id=MessageId("registration"),
    )

    fired = decide_fire_deadline(
        FireWorkDeadline(
            work_item_id=WorkItemId("work-1"),
            registration_id=MessageId("registration"),
            schedule_id=ScheduleId("deadline"),
            schedule_message_id=MessageId("schedule-fired"),
            work_message_id=MessageId("wait-resolved"),
            fired_at=10.0,
        ),
        waiting,
        schedules,
    )

    assert fired.schedule_fired.schedule_id == ScheduleId("deadline")
    assert fired.work_wait_resolved.resolution_ids == (MessageId("schedule-fired"),)
    assert schedules.require(ScheduleId("deadline")).phase is SchedulePhase.PENDING


def _handle_ready_message(message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=HANDLE_READY,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:work"),
            ),
            at=OccurredAt(1.0),
        ),
        data=_Payload(value=1),
    )


def test_an_unconstrained_message_wait_is_refused_at_registration() -> None:
    """MBX-012 (message_inventory.toml): a `wait_for_message` with neither

    `reply_to` nor `cel_condition` is refused at registration, naming both
    constraints -- the candidate pool is every Message this Run settles
    after registration, including its own tool results and Step reports, so
    an unconstrained wait was resolved by the registering call's own receipt
    in a real run (WK-29).
    """

    state = _active_state()

    with pytest.raises(WorkTransitionError) as error_info:
        decide_register_wait(
            RegisterWorkWait(
                run_id=RunId("run-1"),
                work_item_id=WorkItemId("work-1"),
                wait=MessageWorkWait(matches=(MessageMatch(),)),
                message_id=MessageId("registration"),
                occurred_at=OccurredAt(3.0),
            ),
            state,
            ScheduleState(),
        )

    message = str(error_info.value)
    assert "reply_to" in message
    assert "cel_condition" in message
    assert "tool results" in message


def test_a_condition_only_wait_still_registers_and_matches_handle_ready() -> None:
    """The narrowed rule refuses only the fully unconstrained form: a

    `cel_condition` alone still registers, and the unchanged `message_matches`
    still resolves it against this Run's own `handle.ready` fact when the
    cel_condition names it (message_inventory.toml's declared gap: a loosely
    conditioned wait that any of the Run's own receipts satisfies still
    resolves on its own receipt -- only the unconstrained form is refused).
    """

    state = _active_state()
    match = MessageMatch(
        cel_condition=CelCondition(expression='message.meta.name == "handle.ready"')
    )

    decision = decide_register_wait(
        RegisterWorkWait(
            run_id=RunId("run-1"),
            work_item_id=WorkItemId("work-1"),
            wait=MessageWorkWait(matches=(match,)),
            message_id=MessageId("registration"),
            occurred_at=OccurredAt(3.0),
        ),
        state,
        ScheduleState(),
    )

    assert decision.work_wait_registered.wait == MessageWorkWait(matches=(match,))
    assert (
        message_matches(
            match,
            _handle_ready_message("op-1-ready"),
            view=_agent_visible,
        )
        is True
    )
