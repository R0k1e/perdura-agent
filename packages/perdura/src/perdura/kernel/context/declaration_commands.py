"""The Commands that change what a Context declares.

Its settings, permission rules, resource grants, secrets and workspace grants,
the exports it publishes and the references it holds. Each names the revision
it was decided on, where one exists, and is refused on any other.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import revalidate_replaced_nodes
from perdura.abi.plugin.permission import PermissionRuleLifetime
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.current_state_records import (
    ContextSecretDisabled,
)
from perdura.kernel.context.export_commands import (
    ATTACH_CONTEXT_REFERENCE,
    CONTEXT_REFERENCE_ATTACHED,
    CONTEXT_REFERENCE_UNLINKED,
    CONTEXT_RESOURCE_EXPORTED,
    PUBLISH_CONTEXT_EXPORT,
    UNLINK_CONTEXT_REFERENCE,
    AttachContextReference,
    ContextReferenceUnlinked,
    ContextResourceExported,
    PublishContextExport,
    UnlinkContextReference,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.rows import (
    PERMISSION_RULE,
    REFERENCE,
    RESOURCE,
    RESOURCE_EXPORT,
    RESOURCE_GRANT,
    SECRET_BINDING,
    SECRET_DISABLED,
    SETTINGS,
    WORKSPACE_GRANTS,
    ContextTransaction,
)
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_PERMISSIONS,
    CHANGE_CONTEXT_RESOURCE_GRANTS,
    CHANGE_CONTEXT_SECRET,
    CONTEXT_PERMISSIONS_CHANGED,
    CONTEXT_RESOURCE_GRANTS_CHANGED,
    CONTEXT_SECRET_CHANGED,
    ChangeContextPermissions,
    ChangeContextResourceGrants,
    ChangeContextSecret,
    ContextPermissionsChanged,
    ContextResourceGrantsChanged,
    ContextSecretChanged,
)
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    CONTEXT_SETTINGS_CHANGED,
    ChangeContextSettings,
    ContextSettingsChanged,
)
from perdura.kernel.context.workspace_grants import (
    CONTEXT_WORKSPACE_GRANT_REVOKED,
    CONTEXT_WORKSPACE_GRANTED,
    GRANT_WORKSPACE,
    REVOKE_WORKSPACE_GRANT,
    ContextWorkspaceGranted,
    ContextWorkspaceGrantRevoked,
    GrantWorkspace,
    RevokeWorkspaceGrant,
    add_workspace_grants,
    remove_workspace_grant,
)
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.resource.models import (
    ResourceExportHead,
    ResourceNotRegistered,
    ResourceScope,
)
from perdura.primitive.identities import CommandName, ContextId
from pydantic import BaseModel


def open_context(tx: ContextTransaction, context_id: ContextId) -> ContextMetadata:
    """The Context, which must be the named one and open."""

    context = tx.context
    if context_id != context.context_id:
        raise ContextCommandRefused("The command names another Context")
    if (
        context.lifecycle is not ContextLifecycle.OPEN
        or context.opened_message_id is None
    ):
        raise ContextCommandRefused("The Context is not open")
    return context


def _revised(
    tx: ContextTransaction,
    context_id: ContextId,
    expected_revision: int,
    *,
    edited: str,
) -> ContextMetadata:
    """The next revision of an open Context, decided on its current one."""

    context = open_context(tx, context_id)
    if context.revision != expected_revision:
        raise ContextCommandRefused(f"Context {edited} revision is stale")
    context = context.model_copy(update={"revision": context.revision + 1})
    tx.put(context)
    return context


def _payload[FactT: BaseModel](model: type[FactT], data: BaseModel) -> FactT:
    return model.model_validate(
        {name: getattr(data, name) for name in model.model_fields}
    )


def change_settings(tx: ContextTransaction, data: ChangeContextSettings) -> None:
    _revised(tx, data.context_id, data.expected_revision, edited="settings")
    settings = data.settings
    if data.fields is not None:
        previous = tx.get(SETTINGS, "singleton") or ExecutionSettings()
        settings = revalidate_replaced_nodes(
            previous.model_copy(
                update={name: getattr(settings, name) for name in data.fields}
            ),
            previous=previous,
            model_type=ExecutionSettings,
            location="context.settings.patch",
        )
    tx.put(settings)
    tx.fact(
        data.message_id,
        CONTEXT_SETTINGS_CHANGED,
        ContextSettingsChanged(
            context_id=data.context_id,
            expected_revision=data.expected_revision,
            settings=settings,
        ),
        at=data.occurred_at,
        source=data.source,
    )


def change_permissions(tx: ContextTransaction, data: ChangeContextPermissions) -> None:
    context = _revised(tx, data.context_id, data.expected_revision, edited="security")
    for rule in data.permissions.rules:
        if rule.owner_context_id != context.context_id:
            raise ContextCommandRefused("Permission rule belongs to another Context")
        if (
            rule.lifetime is PermissionRuleLifetime.TASK
            and rule.goal_epoch != context.permission_goal_epoch
        ):
            raise ContextCommandRefused(
                "Permission rule belongs to an expired task goal"
            )
    kept = {rule.id for rule in data.permissions.rules}
    tx.delete(*(rule for rule in tx.all(PERMISSION_RULE) if rule.id not in kept))
    tx.put(*data.permissions.rules)
    tx.fact(
        data.message_id,
        CONTEXT_PERMISSIONS_CHANGED,
        _payload(ContextPermissionsChanged, data),
        at=data.occurred_at,
        source=data.source,
    )


def change_resource_grants(
    tx: ContextTransaction, data: ChangeContextResourceGrants
) -> None:
    _revised(tx, data.context_id, data.expected_revision, edited="security")
    selectors = {
        (
            grant.resource,
            grant.export_id,
            grant.audience,
            grant.grantee_context_id,
            grant.extent,
        )
        for grant in data.resource_grants
    }
    if len(selectors) != len(data.resource_grants):
        raise ContextCommandRefused(
            "Context resource grants require unique resource and audience selectors"
        )
    tx.delete(
        *(
            grant
            for grant in tx.all(RESOURCE_GRANT)
            if grant not in data.resource_grants
        )
    )
    tx.put(*data.resource_grants)
    tx.fact(
        data.message_id,
        CONTEXT_RESOURCE_GRANTS_CHANGED,
        _payload(ContextResourceGrantsChanged, data),
        at=data.occurred_at,
        source=data.source,
    )


def change_secret(tx: ContextTransaction, data: ChangeContextSecret) -> None:
    _revised(tx, data.context_id, data.expected_revision, edited="security")
    write_secret_decision(tx, data)
    tx.fact(
        data.message_id,
        CONTEXT_SECRET_CHANGED,
        _payload(ContextSecretChanged, data),
        at=data.occurred_at,
        source=data.source,
    )


def write_secret_decision(
    tx: ContextTransaction, decided: ContextSecretChanged
) -> None:
    """Bind, release or disable one secret; a rotation keeps its lifetime."""

    name = str(decided.name)
    bound = tx.get(SECRET_BINDING, name)
    if (
        bound is not None
        and decided.binding is not None
        and bound.binding_identity != decided.binding.binding_identity
    ):
        raise ContextCommandRefused(
            "Secret value rotation must preserve its actual binding lifetime"
        )
    disabled = tx.get(SECRET_DISABLED, name)
    if decided.binding is not None:
        tx.delete(disabled)
        tx.put(decided.binding)
        return
    tx.delete(bound)
    if decided.decision is SecretLocalDecision.DISABLE:
        tx.put(ContextSecretDisabled(name=decided.name))
    else:
        tx.delete(disabled)


def grant_workspace(tx: ContextTransaction, data: GrantWorkspace) -> None:
    """Record what a person allowed; a grant that adds nothing states nothing."""

    context = tx.context
    if data.context_id != context.context_id:
        raise ContextCommandRefused("Workspace grant targets another Context")
    if context.lifecycle is not ContextLifecycle.OPEN:
        raise ContextCommandRefused("Workspace grant Context is not open")
    if data.goal_epoch != context.permission_goal_epoch:
        raise ContextCommandRefused("Approval belongs to an expired task goal")
    held = tx.get(WORKSPACE_GRANTS, "singleton")
    updated = add_workspace_grants(held, data.entries, at=data.occurred_at)
    if updated is None:
        return
    tx.put(updated)
    tx.fact(
        data.message_id,
        CONTEXT_WORKSPACE_GRANTED,
        _payload(ContextWorkspaceGranted, data),
        at=data.occurred_at,
        source=data.source,
    )


def revoke_workspace_grant(tx: ContextTransaction, data: RevokeWorkspaceGrant) -> None:
    """Remove one exact workspace grant; an already-absent entry succeeds unchanged."""

    open_context(tx, data.context_id)
    held = tx.get(WORKSPACE_GRANTS, "singleton")
    removed, remaining = remove_workspace_grant(held, data.entry)
    if removed:
        if remaining is None:
            tx.delete(held)
        else:
            tx.put(remaining)
    tx.fact(
        data.message_id,
        CONTEXT_WORKSPACE_GRANT_REVOKED,
        ContextWorkspaceGrantRevoked(
            context_id=data.context_id,
            entry=data.entry,
            removed=removed,
        ),
        at=data.occurred_at,
        source=data.source,
    )


def publish_export(tx: ContextTransaction, data: PublishContextExport) -> None:
    open_context(tx, data.context_id)
    if tx.get(RESOURCE, str(data.resource_id)) is None:
        raise ResourceNotRegistered(
            resource_id=data.resource_id, scope=ResourceScope.CONTEXT.value
        )
    head = tx.get(RESOURCE_EXPORT, str(data.export_id))
    if (None if head is None else head.version) != data.expected_version:
        raise ContextCommandRefused("Export publication version is stale")
    tx.put(
        ResourceExportHead(
            export_id=data.export_id, version=data.message_id, label=data.label
        )
    )
    tx.fact(
        data.message_id,
        CONTEXT_RESOURCE_EXPORTED,
        _payload(ContextResourceExported, data),
        at=data.occurred_at,
        source=data.source,
    )


def attach_reference(tx: ContextTransaction, data: AttachContextReference) -> None:
    reference = data.reference
    open_context(tx, reference.owner_context_id)
    if reference.reference_id != data.message_id:
        raise ContextCommandRefused(
            "Reference must cite its actual owning attachment fact"
        )
    if tx.get(REFERENCE, str(reference.reference_id)) is not None:
        raise ContextCommandRefused("Reference identity is already attached")
    tx.put(reference)
    tx.fact(
        data.message_id,
        CONTEXT_REFERENCE_ATTACHED,
        reference,
        at=data.occurred_at,
        source=data.source,
    )


def unlink_reference(tx: ContextTransaction, data: UnlinkContextReference) -> None:
    open_context(tx, data.context_id)
    reference = tx.get(REFERENCE, str(data.reference_id))
    if reference is None:
        raise ContextCommandRefused("Reference is not attached to this Context")
    tx.delete(reference)
    tx.fact(
        data.message_id,
        CONTEXT_REFERENCE_UNLINKED,
        _payload(ContextReferenceUnlinked, data),
        at=data.occurred_at,
        source=data.source,
    )


DECLARATION_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    CHANGE_CONTEXT_SETTINGS: row_command(ChangeContextSettings, change_settings),
    CHANGE_CONTEXT_PERMISSIONS: row_command(
        ChangeContextPermissions, change_permissions
    ),
    CHANGE_CONTEXT_RESOURCE_GRANTS: row_command(
        ChangeContextResourceGrants, change_resource_grants
    ),
    CHANGE_CONTEXT_SECRET: row_command(ChangeContextSecret, change_secret),
    GRANT_WORKSPACE: row_command(GrantWorkspace, grant_workspace),
    REVOKE_WORKSPACE_GRANT: row_command(RevokeWorkspaceGrant, revoke_workspace_grant),
    PUBLISH_CONTEXT_EXPORT: row_command(PublishContextExport, publish_export),
    ATTACH_CONTEXT_REFERENCE: row_command(AttachContextReference, attach_reference),
    UNLINK_CONTEXT_REFERENCE: row_command(UnlinkContextReference, unlink_reference),
}


__all__ = [
    "DECLARATION_COMMANDS",
    "open_context",
    "write_secret_decision",
]
