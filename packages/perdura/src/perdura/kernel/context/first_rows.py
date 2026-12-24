"""The rows a Context starts with, before anything happened in it."""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.kernel.context.current_state_records import (
    ContextPluginDisabled,
    ContextSecretDisabled,
    ContextWorkspaceGrants,
)
from perdura.kernel.context.models import ContextDeclarations, ContextMetadata
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.resource.models import ResourceRecord


def write_first_rows(
    tx: ContextTransaction,
    context: ContextMetadata,
    declared: ContextDeclarations,
    *,
    workspace_grants: tuple[AlwaysAllowEntry, ...] = (),
    resources: Iterable[ResourceRecord] = (),
) -> None:
    """Store who the Context is and what its creator declared for it.

    No fact says this: the Instance recorded the creation, and the opening of
    the Context is the first fact of its own log.
    """

    tx.put(
        context,
        declared.settings,
        *declared.plugin_bindings,
        *declared.plugin_configurations,
        *(ContextPluginDisabled(name=name) for name in declared.disabled_plugins),
        *declared.secret_bindings,
        *(ContextSecretDisabled(name=name) for name in declared.disabled_secrets),
        *declared.permissions.rules,
        *declared.resource_grants,
        *resources,
    )
    if workspace_grants:
        tx.put(ContextWorkspaceGrants(entries=workspace_grants))


__all__ = ["write_first_rows"]
