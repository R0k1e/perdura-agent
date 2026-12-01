"""Context creation shared by Public and local operator clients."""

from typing import Protocol

from perdura.abi.execution.context_creation import ContextCreationIMProfile
from perdura.app.application_boundary import BoundaryError, MutationCallContext
from perdura.contracts.public.context_creation import (
    ContextCreated,
    ContextCreateRequest,
)
from returns.result import Result


class ContextCreation(Protocol):
    async def create(
        self,
        call: MutationCallContext,
        request: ContextCreateRequest,
        *,
        im_profile: ContextCreationIMProfile | None = None,
    ) -> Result[ContextCreated, BoundaryError]: ...
