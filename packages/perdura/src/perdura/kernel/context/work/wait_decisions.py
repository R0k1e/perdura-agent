"""Pure WorkItem wait/deadline decisions: register, settle, fire.

Owns the lifecycle of one active ``WorkWait`` end to end -- registering it
(optionally alongside a ``ScheduleState`` deadline, replacing whatever the
WorkItem already held), settling it against an arriving ``Message`` or
terminal ``OperationState``, and firing its deadline when the Schedule
reaches it first -- plus the private helpers only that lifecycle needs
(``_retract_held_wait``, ``_deadline_due_at``, ``pending_work_deadline``). This is a distinct seam from
the rest of ``decisions.py``'s WorkItem-phase decisions (create/start/revise/
complete/cancel/ref/dependency): those decide what a WorkItem's own FSM
allows next, while this module decides what one already-registered wait's
own state allows next, cutting across a Schedule authority
(``kernel/job/scheduling``) that the phase decisions never touch directly.

``pending_work_deadline`` is the one symbol this module's own callers still need,
so they import it back -- the same private-cross-module pattern
``kernel/job/permissions/definitions.py`` uses for ``command_decision``'s
``_authorize``/``_decide``. It answers one question ("does this WorkItem hold
a pending deadline Schedule?"), and the three places that ask it are the
three that must agree with this module's own answer: ``decisions.py``'s
``decide_cancel_work_item`` (a cancelled WorkItem cancels its own pending
deadline too), and the two sites that construct a wait-releasing Command and
must decide there whether to carry a stable cancellation MessageId --
``step_admission``'s resolution planner and the Task-owned operation
executor's ``resolve``/``withdraw`` branches.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.syscall import OperationState
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    FireSchedule,
    RegisterSchedule,
    ScheduleCancelled,
    ScheduleCancelReason,
    ScheduleFired,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleRegistered,
    ScheduleState,
    WorkDeadlineTarget,
)
from perdura.kernel.context.scheduling.reducer import (
    decide_cancel_schedule,
    decide_fire_schedule,
    decide_register_schedule,
)
from perdura.kernel.context.work.models import (
    FireWorkDeadline,
    RegisterWorkWait,
    ResolveWorkWait,
    WithdrawWorkWait,
    WorkItemRecord,
    WorkState,
    WorkWaitDeadlineNoticed,
    WorkWaitRegistered,
    WorkWaitResolved,
    WorkWaitWithdrawn,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.context.work.refusal_sentences import (
    UNCONSTRAINED_WAIT_SENTENCE,
    phase_refusal_sentence,
    unresolvable_operation_sentence,
)
from perdura.kernel.context.work.state import (
    WorkRefusal,
    WorkTransitionError,
    item_for_registration,
)
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageWorkWait,
    OperationWorkWait,
    WorkWaitWakeReason,
    message_matches,
    wait_message_is_eligible,
)
from perdura.kernel.run.wait_message_view import RunWaitMessageViews
from perdura.primitive.identities import OccurredAt


@dataclass(frozen=True)
class RegisterWaitDecision:
    work_wait_registered: WorkWaitRegistered
    schedule_registered: ScheduleRegistered | None
    work_wait_resolved: WorkWaitResolved | None = None
    # The wait this registration replaces, retracted in the same batch, with
    # the cancellation of its own pending deadline Schedule when it had one.
    # Both are absent when the WorkItem held no wait.
    replaced: WorkWaitWithdrawn | None = None
    replaced_schedule_cancelled: ScheduleCancelled | None = None


@dataclass(frozen=True)
class ResolveWaitDecision:
    work_wait_resolved: WorkWaitResolved
    schedule_cancelled: ScheduleCancelled | None


@dataclass(frozen=True)
class WithdrawWaitDecision:
    work_wait_withdrawn: WorkWaitWithdrawn
    schedule_cancelled: ScheduleCancelled | None


@dataclass(frozen=True)
class FireDeadlineDecision:
    schedule_fired: ScheduleFired
    # Exactly one of these two is set. A DeadlineWorkWait's schedule firing
    # resolves the wait outright (wait_until's existing, unchanged contract).
    # A MessageWorkWait's deadline firing never resolves anything -- it only
    # produces a notice, leaving the wait's message subscription registered
    # exactly as before.
    work_wait_resolved: WorkWaitResolved | None
    work_wait_deadline_noticed: WorkWaitDeadlineNoticed | None


def _retract_held_wait(
    item: WorkItemRecord,
    schedules: ScheduleState,
) -> WithdrawWaitDecision:
    """Retract the wait this WorkItem holds and release what it held.

    The one authority for what retracting a wait costs: the withdrawal fact,
    plus the cancellation of the pending deadline Schedule the wait armed, so
    that Schedule cannot fire against a registration that no longer exists.
    ``decide_withdraw_wait`` reaches it through an Agent's own withdrawal and
    ``decide_register_wait`` through a replacing registration; neither states
    the release itself.
    """

    active_wait = item.active_wait
    if active_wait is None:
        raise WorkTransitionError(
            "work.wait_decisions._retract_held_wait: the WorkItem holds no "
            f"wait to retract; work_item_id={item.work_item_id!r}"
        )
    schedule = pending_work_deadline(item, schedules)
    schedule_cancelled = None
    if schedule is not None:
        schedule_cancelled = decide_cancel_schedule(
            CancelSchedule(
                schedule_id=schedule.schedule_id,
                reason=ScheduleCancelReason.REQUESTED,
            ),
            schedules,
        )
    return WithdrawWaitDecision(
        work_wait_withdrawn=WorkWaitWithdrawn(
            work_item_id=item.work_item_id,
            registration_id=active_wait.registration_id,
        ),
        schedule_cancelled=schedule_cancelled,
    )


def _require_constrained_message_wait(wait: MessageWorkWait) -> None:
    """Refuse a Message wait any of whose matches names neither constraint.

    MBX-012/message_inventory.toml: the candidate pool ``wait_candidate_deliveries``
    draws from is every delivery this Task settles after registration --
    including this Task's own tool results and Step reports, which settle
    before any reply or observation the Agent is actually waiting for. A
    match with neither ``reply_to`` nor ``cel_condition`` accepts the first such
    delivery, so an unconstrained ``wait_for_message()`` was resolved by the
    registering call's own receipt in a real run (WK-29). A wait with several
    matches is refused
    the moment any one of them is this unconstrained -- one under-constrained
    match is enough to let the whole conjunction resolve on the wrong
    delivery, since ``decide_resolve_wait`` requires every match satisfied
    but does not require any particular one to be the reason a candidate
    delivery was inspected at all.

    This is a registration-time check only: ``wait_candidate_deliveries`` and
    ``message_matches`` are unchanged, so a constrained wait -- one whose
    ``cel_condition`` names ``handle.ready`` -- still matches this Task's own
    Operation facts exactly as before.
    """

    unconstrained = tuple(
        index
        for index, match in enumerate(wait.matches)
        if match.reply_to is None and match.cel_condition is None
    )
    if not unconstrained:
        return
    raise WorkRefusal(
        "decide_register_wait: a Message wait with neither reply_to nor "
        "cel_condition is refused. The candidate pool wait_for_message matches "
        "against is every Message this Task settles after registration, "
        "including this Task's own tool results and Step reports -- an "
        "unconstrained wait can resolve on that receipt instead of on "
        "whatever it was meant to wait for. Name reply_to for an "
        "interaction response, or cel_condition for anything else; "
        f"unconstrained_match_indexes={unconstrained!r}",
        agent_sentence=UNCONSTRAINED_WAIT_SENTENCE,
    )


def _deadline_due_at(
    wait: DeadlineWorkWait | MessageWorkWait | OperationWorkWait,
) -> OccurredAt | None:
    """The absolute deadline a wait carries, regardless of which kind it is.

    A DeadlineWorkWait's ``due_at`` is always its deadline; a MessageWorkWait
    or OperationWorkWait only has one when its optional bounded-wait
    ``deadline_at`` is set.
    """

    if isinstance(wait, DeadlineWorkWait):
        return wait.due_at
    return wait.deadline_at


def decide_register_wait(
    command: RegisterWorkWait,
    state: WorkState,
    schedules: ScheduleState,
    operations: OperationState | None = None,
) -> RegisterWaitDecision:
    item = state.require(command.work_item_id)
    if item.phase is not WorkPhase.ACTIVE:
        raise WorkRefusal(
            "decide_register_wait: only an ACTIVE WorkItem may register a wait; "
            f"work_item_id={item.work_item_id!r} phase={item.phase.value!r}; "
            "start the WorkItem before waiting",
            agent_sentence=phase_refusal_sentence("wait", item.goal, item.phase),
            phase=item.phase,
            trigger="wait",
            allowed_triggers=("start",) if item.phase is WorkPhase.READY else (),
        )
    # A WorkItem holds at most one wait, and this registration is the one it
    # holds from here on: the wait it held is retracted in the same decision,
    # so the reader of the resulting batch sees the old wait or the new one
    # and never two.
    retracted = (
        None if item.active_wait is None else _retract_held_wait(item, schedules)
    )
    if isinstance(command.wait, MessageWorkWait):
        _require_constrained_message_wait(command.wait)
    if isinstance(command.wait, OperationWorkWait):
        if operations is None:
            raise WorkTransitionError(
                "decide_register_wait: Operation waits require the Job OperationState"
            )
        records = tuple(
            operations.get(operation_id) for operation_id in command.wait.operation_ids
        )
        missing = tuple(
            operation_id
            for operation_id, record in zip(
                command.wait.operation_ids, records, strict=True
            )
            if record is None
        )
        if missing:
            raise WorkRefusal(
                "decide_register_wait: awaited OperationId is unknown; "
                f"work_item_id={item.work_item_id!r} missing={missing!r}",
                agent_sentence=unresolvable_operation_sentence(
                    item.goal, foreign=False
                ),
            )
        foreign = tuple(
            operation.operation_id
            for operation in records
            if operation is not None and operation.context_id != item.context_id
        )
        if foreign:
            raise WorkRefusal(
                "decide_register_wait: awaited Operation belongs to another Context; "
                f"work_item_id={item.work_item_id!r} foreign={foreign!r}",
                agent_sentence=unresolvable_operation_sentence(item.goal, foreign=True),
            )
        # Registration is deliberately only a subscription write. Clearing a
        # wait whose Operations are already terminal would let an
        # immediately-following suspend() observe no registration. The exit of
        # the Step that registered it settles that wait through the same
        # planner Step admission uses.
    schedule_registered = None
    due_at = _deadline_due_at(command.wait)
    if due_at is not None:
        schedule_id = command.deadline_schedule_id
        if schedule_id is None:
            raise WorkTransitionError("deadline schedule id is required")
        schedule_registered = decide_register_schedule(
            RegisterSchedule(
                schedule_id=schedule_id,
                purpose=SchedulePurpose.WORK_DEADLINE,
                due_at=due_at,
                target=WorkDeadlineTarget(
                    registration_id=command.message_id,
                    work_item_id=command.work_item_id,
                ),
            ),
            schedules,
        )
    return RegisterWaitDecision(
        work_wait_registered=WorkWaitRegistered(
            run_id=command.run_id,
            work_item_id=command.work_item_id,
            wait=command.wait,
        ),
        schedule_registered=schedule_registered,
        work_wait_resolved=None,
        replaced=None if retracted is None else retracted.work_wait_withdrawn,
        replaced_schedule_cancelled=(
            None if retracted is None else retracted.schedule_cancelled
        ),
    )


def decide_resolve_wait(
    command: ResolveWorkWait,
    state: WorkState,
    schedules: ScheduleState,
    *,
    views: RunWaitMessageViews,
) -> ResolveWaitDecision:
    item = item_for_registration(state, command.registration_id)
    if item.work_item_id != command.work_item_id:
        raise WorkTransitionError(
            "decide_resolve_wait: registration owner mismatch; "
            f"registration_id={command.registration_id!r} "
            f"expected_work_item_id={item.work_item_id!r} "
            f"actual_work_item_id={command.work_item_id!r}"
        )
    if item.phase is not WorkPhase.ACTIVE:
        raise WorkTransitionError(
            "decide_resolve_wait: WorkItem is not active; "
            f"work_item_id={item.work_item_id!r} phase={item.phase.value!r}",
            phase=item.phase,
            trigger="resolve",
        )
    wait = item.active_wait
    if wait is None:
        raise WorkTransitionError("unresolved wait is missing")
    if not isinstance(wait.wait, MessageWorkWait):
        raise WorkTransitionError("resolution Message does not satisfy Work wait")
    # The command must carry the whole satisfying assignment, in the wait's own
    # match-declaration order, and each entry must satisfy the match it claims.
    # Re-running the assignment here would let a caller submit any covering set
    # and have the kernel find an order for it; checking the claimed pairing
    # keeps the caller responsible for what it asserts.
    if len(command.resolutions) != len(wait.wait.matches):
        raise WorkTransitionError(
            "decide_resolve_wait: a resolution covers every match of the wait; "
            f"matches={len(wait.wait.matches)} "
            f"resolutions={len(command.resolutions)}"
        )
    # Re-read over the same Agent-visible binding the planner matched on, for
    # the wait's own Task, so a wake and its resolution can never disagree
    # about what the condition saw (WAIT-VIEW-001).
    view = views(wait.run_id)
    for match, entry in zip(wait.wait.matches, command.resolutions, strict=True):
        if not message_matches(match, entry.resolution_message, view=view):
            raise WorkTransitionError("resolution Message does not satisfy Work wait")
        if not wait_message_is_eligible(
            entry.resolution_message,
            position=entry.resolution_position,
            registration_position=command.registration_position,
            match=match,
        ):
            raise WorkTransitionError(
                "decide_resolve_wait: a resolution at or before registration is "
                "only an addressed reply or Handle readiness; "
                f"registration_position={command.registration_position!r} "
                f"resolution_position={entry.resolution_position!r}"
            )
    schedule = pending_work_deadline(item, schedules)
    schedule_cancelled = None
    if schedule is not None:
        schedule_cancelled = decide_cancel_schedule(
            CancelSchedule(
                schedule_id=schedule.schedule_id,
                reason=ScheduleCancelReason.REQUESTED,
            ),
            schedules,
        )
    return ResolveWaitDecision(
        work_wait_resolved=WorkWaitResolved(
            work_item_id=item.work_item_id,
            registration_id=command.registration_id,
            resolution_ids=command.resolution_ids,
            wake_reason=WorkWaitWakeReason.MATCHING_MESSAGE,
        ),
        schedule_cancelled=schedule_cancelled,
    )


def decide_resolve_operation_wait(
    *,
    work_item_id,
    registration_id,
    resolution_ids,
    message_id,
    occurred_at,
    state: WorkState,
    schedules: ScheduleState,
    operations: OperationState,
) -> ResolveWaitDecision:
    """Settle an Operation wait from the Job-owned terminal ledger.

    This is intentionally not an Agent-facing command. The batch that makes the
    last awaited Operation terminal and Step admission call the same pure
    decision, so a terminal outcome observed before and after registration has
    one validation path.
    """

    item = item_for_registration(state, registration_id)
    if item.work_item_id != work_item_id:
        raise WorkTransitionError(
            "decide_resolve_operation_wait: registration owner mismatch"
        )
    if item.phase is not WorkPhase.ACTIVE or item.active_wait is None:
        raise WorkTransitionError(
            "decide_resolve_operation_wait: WorkItem is not actively subscribed; "
            f"work_item_id={work_item_id!r} phase={item.phase.value!r}"
        )
    wait = item.active_wait.wait
    if not isinstance(wait, OperationWorkWait):
        raise WorkTransitionError(
            "decide_resolve_operation_wait: active wait is not an Operation wait"
        )
    expected = wait.operation_ids
    if tuple(resolution_ids) != expected:
        raise WorkTransitionError(
            "decide_resolve_operation_wait: resolution order must equal the "
            f"registered OperationIds; expected={expected!r} actual={tuple(resolution_ids)!r}"
        )
    records = tuple(operations.get(operation_id) for operation_id in expected)
    if any(record is None or record.outcome is None for record in records):
        raise WorkTransitionError(
            "decide_resolve_operation_wait: an awaited Operation is not terminal; "
            f"operation_ids={expected!r}"
        )
    schedule = pending_work_deadline(item, schedules)
    schedule_cancelled = None
    if schedule is not None:
        schedule_cancelled = decide_cancel_schedule(
            CancelSchedule(
                schedule_id=schedule.schedule_id,
                reason=ScheduleCancelReason.REQUESTED,
            ),
            schedules,
        )
    return ResolveWaitDecision(
        work_wait_resolved=WorkWaitResolved(
            work_item_id=item.work_item_id,
            registration_id=registration_id,
            resolution_ids=tuple(
                record.terminal_message_id
                for record in records
                if record is not None and record.terminal_message_id is not None
            ),
            wake_reason=WorkWaitWakeReason.HANDLE_READY,
        ),
        schedule_cancelled=schedule_cancelled,
    )


def decide_withdraw_wait(
    command: WithdrawWorkWait,
    state: WorkState,
    schedules: ScheduleState,
) -> WithdrawWaitDecision:
    """Retract a WorkItem's own wait without asserting the awaited condition.

    Deliberately asks less than ``decide_resolve_wait``: there is no
    resolution Message to identify, settle, or match, because withdrawal
    claims nothing about the world. What it must still do is release what the
    wait held, so a `DeadlineWorkWait`'s pending Schedule cannot fire later
    against a registration that no longer exists -- ``_retract_held_wait``,
    the same release a replacing registration performs.
    """
    item = item_for_registration(state, command.registration_id)
    if item.work_item_id != command.work_item_id:
        raise WorkTransitionError(
            "decide_withdraw_wait: registration owner mismatch; "
            f"registration_id={command.registration_id!r} "
            f"expected_work_item_id={item.work_item_id!r} "
            f"actual_work_item_id={command.work_item_id!r}"
        )
    if item.phase is not WorkPhase.ACTIVE:
        raise WorkRefusal(
            "decide_withdraw_wait: WorkItem is not active; "
            f"work_item_id={item.work_item_id!r} phase={item.phase.value!r}",
            agent_sentence=phase_refusal_sentence("withdraw", item.goal, item.phase),
            phase=item.phase,
            trigger="withdraw",
        )
    return _retract_held_wait(item, schedules)


def decide_fire_deadline(
    command: FireWorkDeadline,
    state: WorkState,
    schedules: ScheduleState,
) -> FireDeadlineDecision:
    item = item_for_registration(state, command.registration_id)
    if item.work_item_id != command.work_item_id:
        raise WorkTransitionError(
            "decide_fire_deadline: registration owner mismatch; "
            f"registration_id={command.registration_id!r} "
            f"expected_work_item_id={item.work_item_id!r} "
            f"actual_work_item_id={command.work_item_id!r}"
        )
    wait = item.active_wait
    if wait is None or _deadline_due_at(wait.wait) is None:
        raise WorkTransitionError("deadline registration does not exist")
    schedule = schedules.require(command.schedule_id)
    if not isinstance(schedule.target, WorkDeadlineTarget) or (
        schedule.target.registration_id != command.registration_id
        or schedule.target.work_item_id != item.work_item_id
    ):
        raise WorkTransitionError("deadline schedule target mismatch")
    schedule_fired = decide_fire_schedule(
        FireSchedule(schedule_id=command.schedule_id, fired_at=command.fired_at),
        schedules,
    )
    if isinstance(wait.wait, DeadlineWorkWait):
        # A deadline-only wait's firing is its only resolution path, so it
        # terminates the wait outright.
        return FireDeadlineDecision(
            schedule_fired=schedule_fired,
            work_wait_resolved=WorkWaitResolved(
                work_item_id=item.work_item_id,
                registration_id=command.registration_id,
                # The schedule fact is the resolution: a deadline wait names no
                # Message to match, so the one Message that ended it is the
                # firing itself.
                resolution_ids=(command.schedule_message_id,),
                wake_reason=WorkWaitWakeReason.TIMEOUT,
            ),
            work_wait_deadline_noticed=None,
        )
    # A MessageWorkWait's own deadline firing before its match: wake the Task
    # with a notice only. The registration is untouched, so a later-arriving
    # Message still resolves it normally.
    return FireDeadlineDecision(
        schedule_fired=schedule_fired,
        work_wait_resolved=None,
        work_wait_deadline_noticed=WorkWaitDeadlineNoticed(
            work_item_id=item.work_item_id,
            registration_id=command.registration_id,
        ),
    )


def pending_work_deadline(
    item: WorkItemRecord,
    schedules: ScheduleState,
) -> ScheduleRecord | None:
    active_wait = item.active_wait
    if active_wait is None or _deadline_due_at(active_wait.wait) is None:
        return None
    return next(
        (
            record
            for record in schedules.schedules
            if record.phase is SchedulePhase.PENDING
            and isinstance(record.target, WorkDeadlineTarget)
            and record.target.registration_id == active_wait.registration_id
        ),
        None,
    )
