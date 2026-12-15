"""Stored permission rules that name a leaving become always-allow once."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.runtime.permission_rule_migration import (
    migrate_stored_permission_rules,
)
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.settings_models import ChangeInstanceSettings
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import ContextId, InstanceId, MessageId, OccurredAt

_HOME = Path("/Users/someone")
_CONTEXT = ContextId("job")
_INSTANCE = InstanceId("local")


def _rule(path: str, level: PermissionLevel, name: str) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=name,
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=FilesystemNamespace.HOST,
            owner_context_id=None,
            path=path,
        ),
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


class _Contexts:
    def __init__(self, state: SimpleNamespace) -> None:
        self.state = state
        self.resident = True
        self.full_reads = 0
        self.commands: list[object] = []

    def resident_state(self, context_id: ContextId) -> object:
        del context_id
        if not self.resident:
            raise ContextRuntimeUnavailableError(_CONTEXT)
        return self.state

    async def read_stored_state(self, context_id: ContextId) -> object:
        assert context_id == _CONTEXT
        assert not self.resident
        self.full_reads += 1
        return self.state

    async def read_stored_permission_rules(
        self, context_id: ContextId
    ) -> tuple[object, tuple[ObjectPermissionRule, ...]]:
        assert context_id == _CONTEXT
        assert not self.resident
        record = self.state.record
        return record, record.declarations.permissions.rules

    async def submit(
        self,
        context_id: ContextId,
        command: object,
        *,
        deadline: object,
    ) -> None:
        del context_id, deadline
        self.commands.append(command)


class _Instance:
    def __init__(self, rules: tuple[ObjectPermissionRule, ...], *, open_: bool) -> None:
        record = SimpleNamespace(
            context_id=_CONTEXT,
            revision=4,
            lifecycle=ContextLifecycle.OPEN if open_ else ContextLifecycle.CLOSED,
            opened_message_id=MessageId("opened") if open_ else None,
            declarations=SimpleNamespace(permissions=SimpleNamespace(rules=rules)),
        )
        self._contexts = _Contexts(SimpleNamespace(record=record))
        self.state = SimpleNamespace(
            contexts=SimpleNamespace(
                entries=(
                    SimpleNamespace(
                        phase=ContextProvisioningPhase.READY,
                        intent=SimpleNamespace(context_id=_CONTEXT),
                    ),
                )
            ),
            settings=SimpleNamespace(always_allow=()),
        )
        self.commands: list[object] = []

    def command_time(self) -> OccurredAt:
        return OccurredAt(1)

    async def submit_instance(self, command: object) -> None:
        self.commands.append(command)


async def _migrate(instance: _Instance) -> None:
    await migrate_stored_permission_rules(
        contexts=instance._contexts,  # type: ignore[arg-type]
        instance=instance,  # type: ignore[arg-type]
        home=_HOME,
        instance_private_root=None,
        timeout_seconds=5,
    )


@pytest.mark.parametrize("resident", [True, False])
async def test_a_leaving_rule_is_stored_and_then_cleared(resident: bool) -> None:
    instance = _Instance(
        (_rule("/srv/notes.txt", PermissionLevel.READ_WRITE, "outside"),),
        open_=True,
    )
    instance._contexts.resident = resident
    await _migrate(instance)
    assert instance._contexts.full_reads == int(not resident)
    assert len(instance.commands) == 1
    stored = instance.commands[0]
    assert isinstance(stored, Command)
    assert isinstance(stored.data, ChangeInstanceSettings)
    assert stored.data.patch.always_allow == (
        AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/notes.txt"),
    )
    assert len(instance._contexts.commands) == 1
    cleared = instance._contexts.commands[0]
    assert isinstance(cleared, Command)
    assert isinstance(cleared.data, ChangeContextPermissions)
    assert cleared.data.permissions.rules == ()
    assert cleared.data.expected_revision == 4
    assert cleared.data.context_id == _CONTEXT


@pytest.mark.parametrize("resident", [True, False])
async def test_a_denial_is_not_an_allow_and_is_not_rewritten(resident: bool) -> None:
    instance = _Instance(
        (_rule(str(_HOME / ".ssh"), PermissionLevel.NONE, "denial"),),
        open_=True,
    )
    instance._contexts.resident = resident
    await _migrate(instance)
    assert instance._contexts.full_reads == 0
    assert instance.commands == []
    assert instance._contexts.commands == []


def _account_rule(level: PermissionLevel, name: str) -> ObjectPermissionRule:
    account = MessagingAccountPermissionObject(
        instance_id=_INSTANCE,
        owner=IMProfileOwner.instance(),
        platform="example",
        profile_name="main",
        account_identity="account-one",
        service_identity="https://example.test/send",
    )
    target = (
        account
        if name == "account"
        else MessagingCounterpartPermissionObject(
            instance_id=_INSTANCE,
            account=account,
            counterpart_kind=MessagingCounterpartKind.CHAT,
            counterpart_id="chat-1",
        )
    )
    return ObjectPermissionRule(
        id=name,
        object=target,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


async def test_a_leaving_migration_keeps_the_account_grant_and_revocation() -> None:
    account = _account_rule(PermissionLevel.READ_WRITE, "account")
    revoked = _account_rule(PermissionLevel.NONE, "counterpart")
    blanket = ObjectPermissionRule(
        id="everything",
        object=AllPermissionObjects(instance_id=_INSTANCE),
        level=PermissionLevel.READ_WRITE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    instance = _Instance(
        (
            _rule("/srv/notes.txt", PermissionLevel.READ_WRITE, "outside"),
            account,
            revoked,
            blanket,
        ),
        open_=True,
    )
    await _migrate(instance)
    assert len(instance._contexts.commands) == 1
    cleared = instance._contexts.commands[0]
    assert isinstance(cleared, Command)
    assert isinstance(cleared.data, ChangeContextPermissions)
    assert cleared.data.permissions.rules == (account, revoked)
    stored = instance.commands[0]
    assert isinstance(stored, Command)
    assert isinstance(stored.data, ChangeInstanceSettings)
    assert stored.data.patch.always_allow is not None
    assert (
        AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/notes.txt")
        in stored.data.patch.always_allow
    )


async def test_a_closed_context_stores_the_grant_without_a_clear() -> None:
    instance = _Instance(
        (_rule("/srv/notes.txt", PermissionLevel.READ_WRITE, "outside"),),
        open_=False,
    )
    await _migrate(instance)
    assert len(instance.commands) == 1
    assert instance._contexts.commands == []
