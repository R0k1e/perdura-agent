"""Copy stored permission rules that name a leaving into always-allow, once.

Object rules are not a sandbox authority. A rule that names a leaving becomes
an instance always-allow entry, and that leaving rule is then removed so a
later revoke is not undone by reading it again. Account and counterpart grants
and revocations stay. An all-objects grant becomes always-allow for the
leavings and is not kept as an account authorization. A denial, and a rule
that names no leaving and is not an account or counterpart object, is left
where it is when nothing names a leaving, and does not open the sandbox.
"""

from __future__ import annotations

from pathlib import Path, PurePath
from typing import Protocol

from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
)
from perdura.app.always_allow_settings import (
    AlwaysAllowRuntime,
    AlwaysAllowSettings,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.permissions import always_allow_from_rules
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandName, ContextId, RuntimeComponentId

_CLEAR_PERMISSIONS = CommandName("context.change_permissions")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("permission-rule-migration"),
)


class _ContextRules(Protocol):
    def resident_state(self, context_id: ContextId) -> ContextState: ...

    async def read_stored_state(self, context_id: ContextId) -> ContextState: ...

    async def read_stored_permission_rules(
        self, context_id: ContextId
    ) -> tuple[ContextMetadata, tuple[ObjectPermissionRule, ...]]: ...

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt: ...


def _retained_messaging_rules(
    rules: tuple[ObjectPermissionRule, ...],
) -> tuple[ObjectPermissionRule, ...]:
    """Keep account and counterpart grants and revocations."""

    return tuple(
        rule
        for rule in rules
        if isinstance(
            rule.object,
            (MessagingAccountPermissionObject, MessagingCounterpartPermissionObject),
        )
    )


async def migrate_stored_permission_rules(
    *,
    contexts: _ContextRules,
    instance: AlwaysAllowRuntime,
    home: Path,
    instance_private_root: str | None,
    timeout_seconds: float,
) -> None:
    """One startup pass. A failure on one Context does not stop the Host."""

    try:
        directory = instance.state.contexts.entries
    except Exception:
        logger.exception(
            "Permission rule migration could not read the Context directory"
        )
        return
    private = None if instance_private_root is None else PurePath(instance_private_root)
    for entry in directory:
        if entry.phase is not ContextProvisioningPhase.READY:
            continue
        context_id = entry.intent.context_id
        try:
            await _migrate_context(
                contexts,
                instance,
                context_id,
                home=PurePath(home),
                instance_private_root=private,
                timeout_seconds=timeout_seconds,
            )
        except Exception:
            logger.exception(
                "Permission rule migration failed: context_id={}", context_id
            )


async def _migrate_context(
    contexts: _ContextRules,
    instance: AlwaysAllowRuntime,
    context_id: ContextId,
    *,
    home: PurePath,
    instance_private_root: PurePath | None,
    timeout_seconds: float,
) -> None:
    try:
        state = contexts.resident_state(context_id)
    except ContextRuntimeUnavailableError:
        _, candidate_rules = await contexts.read_stored_permission_rules(context_id)
        if not always_allow_from_rules(
            candidate_rules, home=home, instance_private_root=instance_private_root
        ):
            return
        # Promoting a grant requires an intact Context, not just intact rules.
        state = await contexts.read_stored_state(context_id)
    record = state.record
    rules = record.declarations.permissions.rules
    if not rules:
        return
    entries = always_allow_from_rules(
        rules, home=home, instance_private_root=instance_private_root
    )
    if not entries:
        return
    identity = ",".join(sorted(rule.id for rule in rules))
    # An archived Context keeps its rules, so this is read again at each start.
    if not set(entries) <= set(instance.state.settings.always_allow):
        await AlwaysAllowSettings(instance).save(
            entries, seed=f"permission-rules:{context_id}:{identity}"
        )
    if (
        record.lifecycle is not ContextLifecycle.OPEN
        or record.opened_message_id is None
    ):
        return
    command_id = derive_ingress_command_id(
        IdempotencyKey(f"clear-permission-rules:{context_id}:{record.revision}"),
        _CLEAR_PERMISSIONS,
    )
    await contexts.submit(
        context_id,
        Command(
            command_id=command_id,
            name=_CLEAR_PERMISSIONS,
            data=ChangeContextPermissions(
                edit_intent_digest=None,
                context_id=context_id,
                expected_revision=record.revision,
                permissions=PermissionConfiguration(
                    rules=_retained_messaging_rules(rules)
                ),
                message_id=derive_message_id(command_id, 0),
                occurred_at=instance.command_time(),
                source=_SOURCE,
            ),
        ),
        deadline=create_local_deadline(timeout_seconds),
    )
