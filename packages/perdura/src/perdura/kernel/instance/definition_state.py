"""Instance registry state selectors and the reducer core Instance facts declare."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.resource.models import ResourceScope, ResourceState
from pydantic import BaseModel


def instance_state(state: BaseModel, *, location: str) -> InstanceState:
    return require_closed_frozen_model_instance(
        state,
        model_type=InstanceState,
        location=location,
    )


def select_plugins(state: BaseModel) -> InstancePluginState:
    return instance_state(state, location="Plugin state selector").plugins


def select_resources(state: BaseModel, scope: ResourceScope) -> ResourceState:
    if scope is not ResourceScope.INSTANCE:
        raise ValueError(
            f"instance resource selector requires INSTANCE scope; scope={scope.value!r}"
        )
    return instance_state(state, location="Resource state selector").resources


def refuse_instance_object_fact_reducer(
    state: BaseModel, message: Message
) -> BaseModel:
    """The `MessageDefinition` reducer of a core fact that changes an object.

    Such a fact changes its Instance object only through its declared object
    transition (`perdura.kernel.instance.transitions.apply_instance_fact`),
    which the Instance writer applies before writing that object's rows.
    Folding it through its definition would change nothing and look like
    success, so this refuses.
    """

    del state
    raise RuntimeError(
        "A core Instance fact changes its object through its declared "
        "transition, not its MessageDefinition reducer; use apply_instance_fact; "
        f"message_name={message.meta.name!r}"
    )


def reduce_instance_observation_only(state: BaseModel, message: Message) -> BaseModel:
    """The `MessageDefinition` reducer of a core fact that changes no object."""

    del message
    return instance_state(state, location="instance observation-only reducer state")


__all__ = [
    "instance_state",
    "reduce_instance_observation_only",
    "refuse_instance_object_fact_reducer",
    "select_plugins",
    "select_resources",
]
