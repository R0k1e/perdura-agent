"""One catalog condition for role and owning-Context availability."""

from enum import StrEnum

from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict


class AgentRole(StrEnum):
    PERSONAL = "personal"
    WORKSPACE = "workspace"
    CHILD = "child"


class CallableAvailability(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    roles: tuple[AgentRole, ...] = tuple(AgentRole)
    own_context: bool = False

    def allows(
        self,
        role: AgentRole,
        *,
        caller: ContextId | None = None,
        target: ContextId | None = None,
    ) -> bool:
        return role in self.roles and (
            not self.own_context or target is None or target == caller
        )


PERSONAL_ONLY = CallableAvailability(roles=(AgentRole.PERSONAL,))
WORKERS_ONLY = CallableAvailability(roles=(AgentRole.WORKSPACE, AgentRole.CHILD))
OWN_CONTEXT = CallableAvailability(own_context=True)
OWN_SPACE = CallableAvailability(
    roles=(AgentRole.PERSONAL, AgentRole.WORKSPACE), own_context=True
)

AVAILABLE = CallableAvailability()
