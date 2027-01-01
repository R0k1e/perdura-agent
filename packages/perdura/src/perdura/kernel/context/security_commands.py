"""Versioned Context permission and opaque secret declarations."""

from typing import Self

from perdura.abi.context_resources import ContextResourceGrant
from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.permission import (
    PermissionConfiguration,
)
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    SecretName,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

CHANGE_CONTEXT_RESOURCE_GRANTS = CommandName("context.change_resource_grants")
CHANGE_CONTEXT_PERMISSIONS = CommandName("context.change_permissions")
CHANGE_CONTEXT_SECRET = CommandName("context.change_secret")
CONTEXT_RESOURCE_GRANTS_CHANGED = parse_message_name("context.resource_grants_changed")
CONTEXT_PERMISSIONS_CHANGED = parse_message_name("context.permissions_changed")
CONTEXT_SECRET_CHANGED = parse_message_name("context.secret_changed")


class ContextSecurityEdit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)


class ContextPermissionsChanged(ContextSecurityEdit):
    permissions: PermissionConfiguration
    edit_intent_digest: str | None


class ChangeContextPermissions(ContextPermissionsChanged):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ContextResourceGrantsChanged(ContextSecurityEdit):
    resource_grants: tuple[ContextResourceGrant, ...]


class ChangeContextResourceGrants(ContextResourceGrantsChanged):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ContextSecretChanged(ContextSecurityEdit):
    name: SecretName
    decision: SecretLocalDecision
    binding: InstanceSecretBinding | None

    @model_validator(mode="after")
    def _binding_matches_decision(self) -> Self:
        if self.decision is SecretLocalDecision.BIND:
            if self.binding is None or self.binding.name != self.name:
                raise ValueError("Secret bind requires its exact named opaque revision")
        elif self.binding is not None:
            raise ValueError("Secret release or disable cannot contain a binding")
        return self


class ChangeContextSecret(ContextSecretChanged):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
