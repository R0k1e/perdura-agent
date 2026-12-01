"""Canonical Work wait shapes and pure Message-matching logic.

Owns both halves of the same concept: what a Work wait looks like
(``WorkWaitKind``, ``DeadlineWorkWait``, ``MessageMatch``, ``MessageWorkWait``,
``WorkWait``) and how a ``MessageWorkWait`` decides whether one candidate
Message satisfies it. ``kernel/job/work/models.py`` imports ``WorkWait`` and
its variants from here for ``WorkItemRecord``/``WorkWaitRegistration`` and the
Work commands that carry a wait.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum, unique
from typing import TYPE_CHECKING, Annotated, Literal, Protocol

from perdura.abi.execution.done_when import (
    CelCondition,
    CelConditionFailure,
    evaluate_condition,
)
from perdura.abi.execution.run_owned_operations import WorkWaitKind
from perdura.abi.execution.syscall import OperationOutcome, OperationState
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_visibility import AgentVisibleWaitBinding
from perdura.abi.tool.handle_ready import HandlePublicIdentity
from perdura.kernel.context.scheduling.names import SCHEDULE_CANCELLED
from perdura.kernel.context.work.runtime_message import WORK_WAIT_RESOLVED, message
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.primitive.identities import LogPosition, MessageId, OccurredAt, OperationId
from pydantic import BaseModel, ConfigDict, Field, model_validator
from returns.result import Failure

if TYPE_CHECKING:
    from perdura.kernel.context.scheduling.models import (
        ScheduleCancelled,
        ScheduleState,
    )
    from perdura.kernel.context.work.models import WorkWaitResolved
    from perdura.kernel.context.work.records import WorkState


_EVENT_FIRED = parse_message_name("event.fired")
_EVENT_TIMER_MISSED = parse_message_name("event.timer_missed")
# A subscription wait is met by its next firing or by its owner being told
# that firings passed unfired while the Host was stopped or the machine slept.
_SUBSCRIPTION_FACTS = (
    f'(message.meta.name == "{_EVENT_FIRED}" || '
    f'message.meta.name == "{_EVENT_TIMER_MISSED}") && '
)


@unique
class WorkWaitWakeReason(StrEnum):
    """Why a wait woke the Task: structured so the Agent does not parse prose."""

    HANDLE_READY = "handle_ready"
    MATCHING_MESSAGE = "matching_message"
    TIMEOUT = "timeout"
    REFUSED = "refused"


class DeadlineWorkWait(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WorkWaitKind.DEADLINE] = WorkWaitKind.DEADLINE
    due_at: OccurredAt


class MessageMatch(BaseModel):
    """One deterministic conjunction of optional Message constraints.

    With neither constraint present, the match accepts any eligible Message
    after the wait registration position.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    reply_to: MessageId | None = None
    cel_condition: CelCondition | None = None
    # Which Handle this one match names, when it names one. It travels
    # inside the match it describes rather than in a tuple parallel to
    # `MessageWorkWait.matches`, because an index-paired identity is a
    # convention an edit can break silently. It is descriptive, never a
    # constraint, and matching never reads it.
    awaited_identity: HandlePublicIdentity | None = None


def match_is_identity_addressed(match: MessageMatch) -> bool:
    """Whether this match names one reply and no condition.

    That reply is consumed by existence, including a message committed at or
    before the wait was registered. A condition, including one conjoined with
    ``reply_to``, stays positional.
    """

    return match.reply_to is not None and match.cel_condition is None


class MessageWorkWait(BaseModel):
    """One wait over one or more Messages, satisfied only when every match is.

    `matches` is conjunctive and each element is satisfied by at most one
    Message, so a wait covering N awaited Handles is one registration rather
    than N. A single-Message wait is the
    length-1 case of exactly this shape, not a separate path.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WorkWaitKind.MESSAGE] = WorkWaitKind.MESSAGE
    matches: tuple[MessageMatch, ...] = Field(min_length=1)
    # Optional bounded-wait deadline. When set, the
    # kernel also registers the same SCHEDULE_REGISTERED fact DeadlineWorkWait
    # uses, scoped to this wait -- one Schedule for the whole wait, never one
    # per match. Firing that schedule wakes the Task with a timeout notice
    # (WorkWaitDeadlineNoticed) but never resolves this wait -- `matches` above
    # remains the only thing that can do that. This is one wait with two ways
    # to resolve, not a third WorkWait kind.
    deadline_at: OccurredAt | None = None


class OperationWorkWait(BaseModel):
    """A wait over terminal outcomes of an ordered batch of Operations.

    Operation identity is the durable Handle identity.  Unlike a Message wait,
    this subscription is satisfied from the Job's OperationState, so an
    operation that settled before registration cannot be lost between the
    Handle readiness delivery and the Work registration.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WorkWaitKind.OPERATION] = WorkWaitKind.OPERATION
    operation_ids: tuple[OperationId, ...] = Field(min_length=1)
    deadline_at: OccurredAt | None = None

    @model_validator(mode="after")
    def _require_distinct_operations(self) -> OperationWorkWait:
        if len(self.operation_ids) != len(frozenset(self.operation_ids)):
            raise ValueError(
                "OperationWorkWait requires distinct OperationIds; "
                f"operation_ids={self.operation_ids!r}"
            )
        return self


WorkWait = Annotated[
    DeadlineWorkWait | MessageWorkWait | OperationWorkWait,
    Field(discriminator="kind"),
]


class MessageCarrier(Protocol):
    @property
    def meta(self) -> MessageMeta: ...

    @property
    def data(self) -> object: ...


def wait_message_is_eligible(
    message: MessageCarrier,
    *,
    position: LogPosition,
    registration_position: LogPosition,
    match: MessageMatch | None = None,
) -> bool:
    """Validate position; a supplied match restricts addressed historical facts.

    A command without its registered match can validate only the historical
    fact's kind. The owning decision supplies the match and validates its
    identity and visible condition before accepting the assignment.
    """
    if position > registration_position:
        return True
    if message.meta.name == HANDLE_READY and (
        match is None or match.awaited_identity is not None
    ):
        return True
    if message.meta.reply_to is None:
        return False
    return match is None or (
        match_is_identity_addressed(match)
        and match.reply_to is not None
        and message.meta.reply_to == match.reply_to
    )


@dataclass(frozen=True)
class MessageMatchResult:
    """One deterministic match outcome with an optional normalized CEL failure."""

    matched: bool
    condition_failure: CelConditionFailure | None = None


def awaited_handle_match(
    operation_id: OperationId,
    identity: HandlePublicIdentity | None = None,
) -> MessageMatch:
    """The one match one awaited Handle's readiness — and only it — satisfies.

    The Operation is the completion's identity: one Handle can be submitted more
    than once, and only the Operation separates those readiness facts from each
    other.
    """

    return MessageMatch(
        cel_condition=CelCondition(
            expression=(
                f'message.meta.name == "{HANDLE_READY}" && '
                "message.gist.operation_id == "
                f"{json.dumps(str(operation_id), ensure_ascii=True)}"
            )
        ),
        awaited_identity=identity,
    )


def awaited_handle_wait(
    awaited: tuple[tuple[OperationId, HandlePublicIdentity | None], ...],
    *,
    deadline_at: OccurredAt | None = None,
) -> MessageWorkWait:
    """The Message wait every one of these awaited Handles must satisfy.

    One match per awaited Operation, in the order the caller supplied them,
    which is the order the Agent wrote. Because matches are conjunctive and the
    assignment is injective, N distinct Operations resolve this wait exactly
    once, when the last of them lands. An optional ``deadline_at`` bounds how
    long the wait may sit before the Task is woken with a timeout notice;
    it never changes what this wait matches or resolves against, and there is
    one deadline for the wait rather than one per Handle.
    """

    if not awaited:
        raise ValueError(
            "work.wait.awaited_handle_wait: a wait must name at least one "
            "awaited Handle"
        )
    return MessageWorkWait(
        matches=tuple(
            awaited_handle_match(operation_id, identity)
            for operation_id, identity in awaited
        ),
        deadline_at=deadline_at,
    )


def subscription_handle_match(
    subscription_id: str,
    identity: HandlePublicIdentity | None = None,
) -> MessageMatch:
    """Match the next delivered fact for one durable Event subscription."""

    encoded_id = json.dumps(str(subscription_id), ensure_ascii=True)
    return MessageMatch(
        cel_condition=CelCondition(
            expression=(
                f"{_SUBSCRIPTION_FACTS}message.gist.subscription_id == {encoded_id}"
            )
        ),
        awaited_identity=identity,
    )


def awaited_subscription_id(match: MessageMatch) -> str | None:
    """The Event subscription a match awaits, read back from its own expression."""

    condition = match.cel_condition
    if condition is None:
        return None
    prefix = f"{_SUBSCRIPTION_FACTS}message.gist.subscription_id == "
    if not condition.expression.startswith(prefix):
        return None
    try:
        identity = json.loads(condition.expression.removeprefix(prefix))
    except ValueError:
        return None
    return identity if isinstance(identity, str) else None


def subscription_handle_wait(
    awaited: tuple[tuple[str, HandlePublicIdentity | None], ...],
    *,
    deadline_at: OccurredAt | None = None,
) -> MessageWorkWait:
    """The Message wait every one of these subscriptions must satisfy."""

    return MessageWorkWait(
        matches=tuple(
            subscription_handle_match(subscription_id, identity)
            for subscription_id, identity in awaited
        ),
        deadline_at=deadline_at,
    )


def operation_handle_wait(
    operation_ids: tuple[OperationId, ...],
    *,
    deadline_at: OccurredAt | None = None,
) -> OperationWorkWait:
    """Build the OperationState-backed wait used by ``wait``."""

    return OperationWorkWait(operation_ids=operation_ids, deadline_at=deadline_at)


def operation_wait_satisfaction(
    wait: OperationWorkWait,
    operations: OperationState,
) -> WaitSatisfaction:
    """Classify an Operation wait from the current terminal ledger."""

    records = tuple(operations.get(operation_id) for operation_id in wait.operation_ids)
    if any(record is None for record in records):
        raise ValueError(
            "work.wait.operation_wait_satisfaction: every OperationId must be "
            f"known to OperationState; operation_ids={wait.operation_ids!r}"
        )
    if all(record.outcome is not None for record in records if record is not None):
        return WaitSatisfaction.SATISFIED
    return WaitSatisfaction.SATISFIABLE


def evaluate_message_match(
    match: MessageMatch,
    message: MessageCarrier,
    *,
    view: AgentVisibleWaitBinding,
) -> MessageMatchResult:
    """Conjoin every present exact constraint and one optional CEL condition.

    A `cel_condition` is evaluated over the Agent-visible message `view`
    produces -- `{meta, gist}`, what this Task's own mailbox item returns --
    and over nothing else (WAIT-VIEW-001). A candidate the Task was never
    shown yields no binding and matches no condition; that is a non-match,
    not an evaluation failure, so nothing is reported about it. `reply_to`
    reads canonical Message identity and needs no view.
    """

    if match.reply_to is not None and message.meta.reply_to != match.reply_to:
        return MessageMatchResult(matched=False)
    if match.cel_condition is None:
        return MessageMatchResult(matched=True)
    binding = view(message.meta, message.data)
    if binding is None:
        return MessageMatchResult(matched=False)
    evaluated = evaluate_condition(match.cel_condition, {"message": binding})
    if isinstance(evaluated, Failure):
        return MessageMatchResult(
            matched=False,
            condition_failure=evaluated.failure(),
        )
    return MessageMatchResult(matched=evaluated.unwrap())


def message_matches(
    match: MessageMatch,
    message: MessageCarrier,
    *,
    view: AgentVisibleWaitBinding,
) -> bool:
    """Return whether every declared constraint matches one candidate Message."""

    return evaluate_message_match(match, message, view=view).matched


@dataclass(frozen=True)
class WaitMatchConditionFailure[CandidateT]:
    """One candidate whose CEL condition could not be evaluated.

    Carries the normalized boundary failure rather than a rendered string:
    the Agent-visible item this becomes (`work.wait.condition_failed`) states
    the closed `ConditionRejection` and the detail separately, while the
    telemetry observer still reads the one developer line through ``error``.
    """

    candidate: CandidateT
    expression: str
    failure: CelConditionFailure

    @property
    def error(self) -> str:
        """The one developer line the telemetry observer records."""

        return f"reason={self.failure.reason.value} detail={self.failure.detail}"


@dataclass(frozen=True)
class WaitAssignment[CandidateT]:
    """The injective assignment of a wait's matches to candidate Messages.

    ``assigned`` is one candidate per match, in match-declaration order, and is
    ``None`` unless every match was assigned: a wait is satisfied by all of its
    matches or by none of them.
    """

    assigned: tuple[CandidateT, ...] | None
    condition_failures: tuple[WaitMatchConditionFailure[CandidateT], ...]


def assign_wait_matches[CandidateT: MessageCarrier](
    matches: tuple[MessageMatch, ...],
    candidates: Sequence[CandidateT],
    *,
    view: AgentVisibleWaitBinding,
    eligible: Callable[[MessageMatch, CandidateT], bool] | None = None,
) -> WaitAssignment[CandidateT]:
    """Assign each match the earliest candidate no earlier match already took.

    Greedy in declaration order over ``candidates``, which the caller supplies
    in log-position order. Both orders are fixed by committed history, so the
    same history always produces the same assignment on replay. ``eligible``
    defaults to every candidate. The message planner uses it so an
    identity-addressed match may take a reply at or before registration while
    a condition match may not.

    Injective by construction: a candidate assigned to one match is not offered
    to a later one. Without that, one arrival could satisfy several matches at
    once, and a wait on three replies to the same Message would resolve on the
    first reply.

    Greedy, not maximum bipartite matching. For the shape this exists to serve
    -- N matches on N distinct Operations, mutually exclusive -- the two
    coincide; for overlapping matches greedy can fail where a perfect matching
    would succeed, which is accepted rather than
    solved with machinery no caller needs.
    """

    taken: set[int] = set()
    assigned: list[CandidateT] = []
    failures: list[WaitMatchConditionFailure[CandidateT]] = []
    for match in matches:
        chosen: CandidateT | None = None
        for index, candidate in enumerate(candidates):
            if index in taken:
                continue
            if eligible is not None and not eligible(match, candidate):
                continue
            evaluated = evaluate_message_match(match, candidate, view=view)
            if evaluated.condition_failure is not None:
                cel_condition = match.cel_condition
                if cel_condition is None:
                    raise ValueError(
                        "work.wait.assign_wait_matches: a condition failure "
                        "requires one persisted condition expression"
                    )
                failures.append(
                    WaitMatchConditionFailure(
                        candidate=candidate,
                        expression=cel_condition.expression,
                        failure=evaluated.condition_failure,
                    )
                )
                continue
            if evaluated.matched:
                chosen = candidate
                taken.add(index)
                break
        if chosen is None:
            return WaitAssignment(assigned=None, condition_failures=tuple(failures))
        assigned.append(chosen)
    return WaitAssignment(assigned=tuple(assigned), condition_failures=tuple(failures))


@unique
class WaitSatisfaction(StrEnum):
    """What a wait's committed candidates say about its future.

    Three-valued because two of the values must wake a Task and one must not:
    a wait still going is the only case worth staying asleep for. A
    conjunctive wait one of whose matches can never be satisfied is finished,
    not pending, and telling the Agent at the deadline instead of at the
    failure is the whole cost this design exists to remove.
    """

    SATISFIED = "satisfied"
    SATISFIABLE = "satisfiable"
    UNSATISFIABLE = "unsatisfiable"


def classify_wait_satisfaction[CandidateT: MessageCarrier](
    matches: tuple[MessageMatch, ...],
    candidates: Sequence[CandidateT],
    *,
    view: AgentVisibleWaitBinding,
) -> WaitSatisfaction:
    """Classify a wait against the candidates committed so far.

    ``UNSATISFIABLE`` is reported only on positive evidence: some match is
    satisfied by a `handle.ready` that reports a non-successful outcome, so
    that match's awaited Handle is terminal and will never produce a
    successful readiness fact. A match that has simply not been satisfied yet
    is ``SATISFIABLE``; absence of a Message is never evidence that it will
    not arrive, which is what ``deadline_at`` is for.
    """

    if assign_wait_matches(matches, candidates, view=view).assigned is not None:
        return WaitSatisfaction.SATISFIED
    for match in matches:
        for candidate in candidates:
            if not _reports_unsuccessful_handle(candidate):
                continue
            if message_matches(match, candidate, view=view):
                return WaitSatisfaction.UNSATISFIABLE
    return WaitSatisfaction.SATISFIABLE


def _reports_unsuccessful_handle(message: MessageCarrier) -> bool:
    """Whether one candidate is a `handle.ready` that did not succeed.

    Reads the payload whether it arrives as the canonical model or as the
    decoded JSON object a durable inbox frame holds, because the two callers
    -- the wake decision and the admission planner -- hold different ones.
    """

    if message.meta.name != HANDLE_READY:
        return False
    data = message.data
    status = (
        getattr(data, "status", None)
        if isinstance(data, BaseModel)
        else data.get("status")
        if isinstance(data, dict)
        else None
    )
    if status is None:
        raise ValueError(
            "work.wait._reports_unsuccessful_handle: a handle.ready candidate "
            f"carries no status; message_id={str(message.meta.id)!r}"
        )
    return str(getattr(status, "value", status)) != OperationOutcome.SUCCEEDED.value


@dataclass(frozen=True)
class DeadlineWaitReason:
    """A deadline-only wait reached its due time."""

    resolved: WorkWaitResolved
    message_id: MessageId
    occurred_at: OccurredAt
    caused_by: MessageId


@dataclass(frozen=True)
class OperationEndWaitReason:
    """An operation wait's named operations are terminal."""

    resolved: WorkWaitResolved
    message_id: MessageId
    occurred_at: OccurredAt
    caused_by: MessageId
    schedule_cancelled: ScheduleCancelled | None = None
    deadline_cancel_message_id: MessageId | None = None


@dataclass(frozen=True)
class MessageMatchWaitReason:
    """A message wait matched, or its reply was refused."""

    resolved: WorkWaitResolved
    message_id: MessageId
    occurred_at: OccurredAt
    caused_by: MessageId
    schedule_cancelled: ScheduleCancelled | None = None
    deadline_cancel_message_id: MessageId | None = None


type WaitSettlementReason = (
    DeadlineWaitReason | OperationEndWaitReason | MessageMatchWaitReason
)


def settle_wait(
    work: WorkState,
    schedules: ScheduleState,
    reason: WaitSettlementReason,
) -> tuple[Message, ...]:
    """Build the resolution messages for one wait the caller already decided.

    ``work.wait.resolved`` and the deadline cancellation that accompanies a
    resolution are constructed here. A deadline reason settles a deadline
    wait, an operation-end reason settles an operation wait, and a message
    reason settles a message wait.
    """

    item = work.require(reason.resolved.work_item_id)
    registration = item.active_wait
    if (
        registration is None
        or registration.registration_id != reason.resolved.registration_id
    ):
        raise ValueError(
            "work.wait.settle_wait: the reason does not name the active wait; "
            f"work_item_id={reason.resolved.work_item_id!r} "
            f"registration_id={reason.resolved.registration_id!r}"
        )
    wait = registration.wait
    if isinstance(reason, DeadlineWaitReason):
        if not isinstance(wait, DeadlineWorkWait):
            raise ValueError(
                "work.wait.settle_wait: a deadline reason settles only a deadline wait; "
                f"work_item_id={item.work_item_id!r}"
            )
        if reason.resolved.wake_reason is not WorkWaitWakeReason.TIMEOUT:
            raise ValueError(
                "work.wait.settle_wait: a deadline reason wakes only on timeout; "
                f"wake_reason={reason.resolved.wake_reason!r}"
            )
    elif isinstance(reason, OperationEndWaitReason):
        if not isinstance(wait, OperationWorkWait):
            raise ValueError(
                "work.wait.settle_wait: an operation-end reason settles only an "
                f"operation wait; work_item_id={item.work_item_id!r}"
            )
    elif not isinstance(wait, MessageWorkWait):
        raise ValueError(
            "work.wait.settle_wait: a message reason settles only a message wait; "
            f"work_item_id={item.work_item_id!r}"
        )
    resolved_message = message(
        WORK_WAIT_RESOLVED,
        reason.message_id,
        reason.occurred_at,
        reason.resolved,
        caused_by=reason.caused_by,
    )
    if isinstance(reason, DeadlineWaitReason):
        return (resolved_message,)
    if reason.schedule_cancelled is None:
        if reason.deadline_cancel_message_id is not None:
            raise ValueError(
                "work.wait.settle_wait: unexpected deadline cancellation MessageId"
            )
        return (resolved_message,)
    if reason.deadline_cancel_message_id is None:
        raise ValueError(
            "work.wait.settle_wait: pending deadline requires a stable "
            "deadline cancellation MessageId"
        )
    return (
        resolved_message,
        message(
            SCHEDULE_CANCELLED,
            reason.deadline_cancel_message_id,
            reason.occurred_at,
            reason.schedule_cancelled,
        ),
    )


__all__ = [
    "DeadlineWaitReason",
    "DeadlineWorkWait",
    "MessageCarrier",
    "MessageMatch",
    "MessageMatchResult",
    "MessageMatchWaitReason",
    "MessageWorkWait",
    "OperationEndWaitReason",
    "OperationWorkWait",
    "WaitAssignment",
    "WaitMatchConditionFailure",
    "WaitSatisfaction",
    "WorkWait",
    "WorkWaitKind",
    "WorkWaitWakeReason",
    "assign_wait_matches",
    "awaited_handle_match",
    "awaited_handle_wait",
    "awaited_subscription_id",
    "classify_wait_satisfaction",
    "evaluate_message_match",
    "match_is_identity_addressed",
    "message_matches",
    "operation_handle_wait",
    "operation_wait_satisfaction",
    "settle_wait",
]
