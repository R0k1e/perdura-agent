"""Versioned Context permission and opaque secret declarations."""

from dataclasses import dataclass
from typing import Self

from perdura.abi.context import ContextLifecycle
from perdura.abi.context_resources import ContextResourceGrant
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.permission import (
    PermissionConfiguration,
    PermissionRuleLifetime,
)
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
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


@dataclass(frozen=True)
class _Specification:
    command: CommandName
    message: MessageName
    request: (
        type[ChangeContextPermissions]
        | type[ChangeContextSecret]
        | type[ChangeContextResourceGrants]
    )
    payload: (
        type[ContextPermissionsChanged]
        | type[ContextSecretChanged]
        | type[ContextResourceGrantsChanged]
    )


_SPECIFICATIONS = (
    _Specification(
        CHANGE_CONTEXT_RESOURCE_GRANTS,
        CONTEXT_RESOURCE_GRANTS_CHANGED,
        ChangeContextResourceGrants,
        ContextResourceGrantsChanged,
    ),
    _Specification(
        CHANGE_CONTEXT_PERMISSIONS,
        CONTEXT_PERMISSIONS_CHANGED,
        ChangeContextPermissions,
        ContextPermissionsChanged,
    ),
    _Specification(
        CHANGE_CONTEXT_SECRET,
        CONTEXT_SECRET_CHANGED,
        ChangeContextSecret,
        ContextSecretChanged,
    ),
)


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="context.security.state"
    )


def _apply(
    state: ContextState,
    payload: ContextPermissionsChanged
    | ContextSecretChanged
    | ContextResourceGrantsChanged,
) -> ContextState:
    record = state.record
    if payload.context_id != record.context_id:
        raise ContextCommandRefused("Security edit targets another Context")
    if payload.expected_revision != record.revision:
        raise ContextCommandRefused("Context security revision is stale")
    if (
        record.lifecycle is not ContextLifecycle.OPEN
        or record.opened_message_id is None
    ):
        raise ContextCommandRefused("Context is not open for security edits")
    if isinstance(payload, ContextPermissionsChanged):
        for rule in payload.permissions.rules:
            if rule.owner_context_id != record.context_id:
                raise ContextCommandRefused(
                    "Permission rule belongs to another Context"
                )
            if (
                rule.lifetime is PermissionRuleLifetime.TASK
                and rule.goal_epoch != record.permission_goal_epoch
            ):
                raise ContextCommandRefused(
                    "Permission rule belongs to an expired task goal"
                )
    if isinstance(payload, ContextSecretChanged):
        declarations = apply_context_secret_declaration(record.declarations, payload)
    else:
        update = (
            {"permissions": payload.permissions}
            if isinstance(payload, ContextPermissionsChanged)
            else {"resource_grants": payload.resource_grants}
        )
        declarations = revalidate_replaced_nodes(
            record.declarations.model_copy(update=update),
            previous=record.declarations,
            model_type=ContextDeclarations,
            location="context.security.declarations",
        )
    return state.model_copy(
        update={
            "record": record.model_copy(
                update={"revision": record.revision + 1, "declarations": declarations}
            )
        }
    )


def apply_context_secret_declaration(
    declarations: ContextDeclarations, payload: ContextSecretChanged
) -> ContextDeclarations:
    """Apply one validated opaque secret decision without advancing its owner."""

    validated = ContextSecretChanged.model_validate(payload.model_dump(mode="python"))
    existing = next(
        (item for item in declarations.secret_bindings if item.name == validated.name),
        None,
    )
    if (
        validated.decision is SecretLocalDecision.BIND
        and existing is not None
        and validated.binding is not None
        and existing.binding_identity != validated.binding.binding_identity
    ):
        raise ContextCommandRefused(
            "Secret value rotation must preserve its actual binding lifetime"
        )
    bindings = tuple(
        item for item in declarations.secret_bindings if item.name != validated.name
    )
    disabled = tuple(
        name for name in declarations.disabled_secrets if name != validated.name
    )
    if validated.decision is SecretLocalDecision.BIND:
        if validated.binding is None:
            raise ValueError("Validated secret bind is missing its revision")
        bindings += (validated.binding,)
    elif validated.decision is SecretLocalDecision.DISABLE:
        disabled += (validated.name,)
    return revalidate_replaced_nodes(
        declarations.model_copy(
            update={"secret_bindings": bindings, "disabled_secrets": disabled}
        ),
        previous=declarations,
        model_type=ContextDeclarations,
        location="context.security.secret_declaration",
    )


def _commands(spec: _Specification) -> CommandDefinition:
    def request(data: BaseModel):
        return require_closed_frozen_model_instance(
            data, model_type=spec.request, location="context.security.input"
        )

    def authorize(data: BaseModel, state: BaseModel) -> bool:
        value, owner = request(data), _state(state)
        return (
            value.context_id == owner.record.context_id
            and owner.record.opened_message_id is not None
            and owner.record.lifecycle is ContextLifecycle.OPEN
        )

    def decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        value = request(data)
        payload = spec.payload.model_validate(
            {key: getattr(value, key) for key in spec.payload.model_fields}
        )
        _apply(_state(state), payload)
        return (
            Message(
                meta=MessageMeta(
                    id=value.message_id,
                    name=spec.message,
                    at=value.occurred_at,
                    source=value.source,
                ),
                data=payload,
            ),
        )

    return CommandDefinition(
        name=spec.command,
        actor_scope=ActorScope.CONTEXT,
        input_model=spec.request,
        fingerprint_projector=default_fingerprint_projector(spec.request),
        authorizer=authorize,
        decision=decide,
        emitted_message_names=(spec.message,),
    )


def _messages(spec: _Specification) -> MessageDefinition:
    def reduce(state: BaseModel, message: Message) -> BaseModel:
        if message.meta.name != spec.message:
            raise ValueError("Security reducer received another fact")
        payload = require_closed_frozen_model_instance(
            message.data, model_type=spec.payload, location="context.security.fact"
        )
        return _apply(_state(state), payload)

    return MessageDefinition(
        name=spec.message,
        scope=MessageScope.CONTEXT,
        payload=spec.payload,
        schema_version=SchemaVersion(1),
        reducer=reduce,
    )


def security_command_definitions() -> tuple[CommandDefinition, ...]:
    return tuple(_commands(spec) for spec in _SPECIFICATIONS)


def security_message_definitions() -> tuple[MessageDefinition, ...]:
    return tuple(_messages(spec) for spec in _SPECIFICATIONS)
