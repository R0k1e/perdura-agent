"""Pure WorkItem state transition and graph helpers."""

from __future__ import annotations

from typing import TypedDict

from perdura.kernel.context.work.models import WorkItemRecord, WorkPhase, WorkState
from perdura.kernel.context.work.refusal_sentences import phase_refusal_sentence
from perdura.kernel.messaging.command_refusal import CommandRefusal
from transitions import Machine


class WorkTransitionError(CommandRefusal, ValueError):
    """Typed Work-domain refusal with optional structured FSM facts."""

    def __init__(
        self,
        message: str,
        *,
        phase: WorkPhase | None = None,
        trigger: str | None = None,
        allowed_triggers: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.phase = phase
        self.trigger = trigger
        self.allowed_triggers = allowed_triggers


class WorkRefusal(WorkTransitionError):
    """An Agent-correctable outcome of the Work domain's own rules.

    Its constructor requires the one plain sentence the Agent reads, computed by
    the raise site from the typed facts it holds (the WorkItem's goal and its
    phase). The message stays the developer text the log and the
    Dashboard keep. `phase`, `trigger` and `allowed_triggers` keep the meaning
    they have on the base class, so the SyscallError codes and details the Work
    guides read are unchanged. A `WorkTransitionError` that is
    not a `WorkRefusal` is a reducer or consistency invariant and stays
    unexpected.
    """

    def __init__(
        self,
        message: str,
        *,
        agent_sentence: str,
        phase: WorkPhase | None = None,
        trigger: str | None = None,
        allowed_triggers: tuple[str, ...] = (),
    ) -> None:
        super().__init__(
            message,
            phase=phase,
            trigger=trigger,
            allowed_triggers=allowed_triggers,
        )
        self._agent_sentence = agent_sentence

    @property
    def agent_sentence(self) -> str:
        return self._agent_sentence


class _WorkTransition(TypedDict):
    trigger: str
    source: WorkPhase
    dest: WorkPhase


_WORK_TRANSITIONS: tuple[_WorkTransition, ...] = (
    {"trigger": "start", "source": WorkPhase.READY, "dest": WorkPhase.ACTIVE},
    {"trigger": "start", "source": WorkPhase.COMPLETED, "dest": WorkPhase.ACTIVE},
    {"trigger": "complete", "source": WorkPhase.ACTIVE, "dest": WorkPhase.COMPLETED},
    {"trigger": "cancel", "source": WorkPhase.READY, "dest": WorkPhase.CANCELLED},
    {"trigger": "cancel", "source": WorkPhase.ACTIVE, "dest": WorkPhase.CANCELLED},
)


def _build_machine() -> Machine:
    machine = Machine(
        model=None,
        states=[phase.value for phase in WorkPhase],
        initial=WorkPhase.READY.value,
        ignore_invalid_triggers=False,
        auto_transitions=False,
    )
    for transition in _WORK_TRANSITIONS:
        machine.add_transition(
            transition["trigger"],
            transition["source"].value,
            transition["dest"].value,
        )
    return machine


_WORK_MACHINE = _build_machine()


def next_phase(phase: WorkPhase, trigger: str) -> WorkPhase:
    transitions = _WORK_MACHINE.get_transitions(trigger=trigger, source=phase.value)
    if len(transitions) != 1:
        allowed_triggers = tuple(
            dict.fromkeys(
                transition["trigger"]
                for transition in _WORK_TRANSITIONS
                if transition["source"] is phase
            )
        )
        raise WorkTransitionError(
            "next_phase: illegal WorkItem transition; "
            f"phase={phase.value!r} trigger={trigger!r} "
            f"allowed_triggers={allowed_triggers!r}",
            phase=phase,
            trigger=trigger,
            allowed_triggers=allowed_triggers,
        )
    return WorkPhase(transitions[0].dest)


def require_phase(item: WorkItemRecord, trigger: str, *, call: str) -> None:
    """`next_phase` for a call the Agent made: a refusal states the state it is in.

    `next_phase` is a pure `(phase, trigger)` function and cannot name the
    WorkItem, so the caller that holds it turns the refusal into a
    `WorkRefusal` whose sentence names the goal. The phase, trigger and allowed
    triggers are the cause's own, so the guides keyed on them are unchanged.

    Lives here rather than beside any one decision because every Agent-callable
    decision that moves a WorkItem applies it: `start`, `complete`, and
    `cancel`.
    """

    try:
        next_phase(item.phase, trigger)
    except WorkTransitionError as cause:
        raise WorkRefusal(
            str(cause),
            agent_sentence=phase_refusal_sentence(call, item.goal, item.phase),
            phase=cause.phase,
            trigger=cause.trigger,
            allowed_triggers=cause.allowed_triggers,
        ) from cause


def replace_item(state: WorkState, replacement: WorkItemRecord) -> WorkState:
    return state.replace(replacement)
