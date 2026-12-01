"""One Skill lifecycle mechanism and Run-local references to frozen Plugin pins."""

from __future__ import annotations

from enum import StrEnum
from typing import ClassVar, TypedDict

from perdura.primitive.identities import MessageId, PluginName
from pydantic import BaseModel, ConfigDict, Field
from transitions import Machine


class SkillState(StrEnum):
    INACTIVE = "inactive"
    ACTIVE = "active"


class SkillTransitionError(ValueError):
    """A requested Task Skill state edge is absent from the FSM."""


class _TransitionDefinition(TypedDict):
    source: SkillState
    dest: SkillState


class SkillLifecycle:
    """The complete two-state lifecycle for one Run Skill."""

    _TRANSITIONS: ClassVar[tuple[_TransitionDefinition, ...]] = (
        {"source": SkillState.INACTIVE, "dest": SkillState.ACTIVE},
        {"source": SkillState.ACTIVE, "dest": SkillState.INACTIVE},
    )

    def __init__(self, initial: SkillState) -> None:
        self._state_name = initial.value
        self._machine = Machine(
            model=self,
            states=tuple(state.value for state in SkillState),
            initial=initial.value,
            ignore_invalid_triggers=False,
            auto_transitions=False,
            model_attribute="_state_name",
        )
        for transition in self._TRANSITIONS:
            self._machine.add_transition(
                "_go",
                transition["source"].value,
                transition["dest"].value,
            )

    @property
    def state(self) -> SkillState:
        return SkillState(self._state_name)

    def transition_to(self, destination: SkillState) -> SkillState:
        valid_destinations = frozenset(
            SkillState(transition.dest)
            for transition in self._machine.get_transitions(source=self._state_name)
        )
        if destination not in valid_destinations:
            raise SkillTransitionError(
                "Skill lifecycle rejects transition; "
                f"source={self.state.name} destination={destination.name}"
            )
        self._machine.set_state(destination.value)
        return self.state


class ExecutionSkillPin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_name: PluginName
    name: str = Field(min_length=1)
    activation_message_id: MessageId
