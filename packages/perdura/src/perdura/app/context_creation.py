"""The one Context creation pipeline and its operator entry.

Every creation plane -- `workspace.open`, `agents.create`, the Public API and
the Dashboard -- states a `ContextCreateOptions` and the role it creates. The
role fixes where the Context sits, whose endpoint answers for it, and what it
starts with; no entry assembles a provisioning intent of its own. Creation
records the Agent and its instructions, never work.
"""

from typing import Protocol

from perdura.abi.context import ContextTitleSource
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_creation import (
    ContextCreationIMProfile,
    ContextCreationPreparation,
)
from perdura.abi.execution.context_operations import ContextCreateOptions
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.plugin.endpoint import EndpointKind
from perdura.abi.plugin.permission import ObjectPermissionRule, PermissionConfiguration
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import BoundaryError, MutationCallContext
from perdura.contracts.public.context_creation import (
    ContextCreated,
    ContextCreateRequest,
)
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resource_access import parent_context_control_grant
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ContextId, OperationId, RunId
from pydantic import BaseModel, ConfigDict, Field
from returns.result import Result

type InheritedGrants = tuple[
    tuple[AlwaysAllowEntry, ...], tuple[ObjectPermissionRule, ...]
]

WORKSPACE_AGENT_ROLE = "Workspace agent"
"""The responsible role every workspace records for itself."""


class ContextCreation(Protocol):
    async def create(
        self,
        call: MutationCallContext,
        request: ContextCreateRequest,
        *,
        im_profile: ContextCreationIMProfile | None = None,
    ) -> Result[ContextCreated, BoundaryError]: ...


class ContextCreationOrigin(BaseModel):
    """Who asked for the Context, recorded so a retried request finds it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    source_context_id: ContextId | None = None
    source_run_id: RunId | None = None
    source_request_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    creation_preparation: ContextCreationPreparation | None = None


def workspace_responsible(
    personal: ContextEndpointDescriptor,
    context_id: ContextId,
    *,
    model_id: str | None = None,
) -> ContextEndpointDescriptor:
    """A workspace's own responsible endpoint: Personal's Agent name, its own role."""

    return ContextEndpointDescriptor(
        kind=EndpointKind.CONTEXT,
        context_id=context_id,
        display_name=personal.display_name,
        role=WORKSPACE_AGENT_ROLE,
        driver=LlmDriverSpec(model_id=model_id, description=""),
    )


def context_creation_intent(
    options: ContextCreateOptions,
    *,
    role: AgentRole,
    context_id: ContextId,
    parent: ContextEndpointDescriptor,
    origin: ContextCreationOrigin,
    title: str | None = None,
    settings: ExecutionSettings | None = None,
    initial_resources: tuple[ResourceRecord, ...] = (),
    inherited: InheritedGrants = ((), ()),
) -> ContextProvisioningIntent:
    """The provisioning intent of one Context of `role` beneath `parent`.

    A workspace is Personal's direct child: its own endpoint answers for it,
    it may work in an admitted folder, and it may name its model. A child
    works in its parent's workspace with its parent's endpoint and model.
    The folder in `options` is the one the entry already admitted.
    ``inherited`` is the parent's workspace grants as they stand at a child's
    creation; a workspace starts with none.
    """

    if role is AgentRole.PERSONAL:
        raise ValueError("Personal has no parent")
    if role is AgentRole.CHILD and (
        options.folder is not None or options.model_id is not None
    ):
        raise ValueError("A child Agent takes no folder and no model of its own")
    grants = (parent_context_control_grant(parent.context_id),)
    if role is AgentRole.WORKSPACE and inherited != ((), ()):
        raise ValueError("A workspace starts with no inherited grants")
    sandbox_grants, object_rules = inherited
    if role is AgentRole.CHILD:
        responsible = parent.model_copy(update={"context_id": context_id})
    else:
        responsible = workspace_responsible(
            parent, context_id, model_id=options.model_id
        )
    return ContextProvisioningIntent(
        context_id=context_id,
        parent_context_id=parent.context_id,
        layer=role,
        operation_id=origin.operation_id,
        source_context_id=origin.source_context_id,
        source_run_id=origin.source_run_id,
        source_request_digest=origin.source_request_digest,
        title=title,
        title_source=ContextTitleSource.UNKNOWN
        if title is None
        else ContextTitleSource.MANUAL,
        instructions=options.instructions,
        creation_preparation=origin.creation_preparation,
        initial_resources=initial_resources,
        initial_responsible=responsible,
        parent_endpoint=parent,
        initial_declarations=ContextDeclarations(
            settings=ExecutionSettings(default_model_id=options.model_id)
            if settings is None
            else settings,
            resource_grants=grants,
            permissions=PermissionConfiguration(rules=object_rules),
        ),
        initial_workspace_grants=sandbox_grants,
        workspace_folder=options.folder,
    )


__all__ = [
    "WORKSPACE_AGENT_ROLE",
    "ContextCreation",
    "ContextCreationOrigin",
    "context_creation_intent",
    "workspace_responsible",
]
