"""Workspace grants record when they were given and can be taken back one by one."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE
from helpers.lived_context import open_lived_context
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    CommandSelector,
    EscalationKind,
    GrantExtent,
)
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.current_state_records import ContextWorkspaceGrants
from perdura.kernel.context.declaration_commands import DECLARATION_COMMANDS
from perdura.kernel.context.lifecycle_commands import (
    FINALIZE_CONTEXT_CLOSE,
    FinalizeContextClose,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import (
    HostApprovalGrants,
    bind_approval_grants,
    note_workspace_grants,
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import WORKSPACE_GRANTS, ContextTransaction
from perdura.kernel.context.workspace_grants import (
    CONTEXT_WORKSPACE_GRANT_REVOKED,
    GRANT_WORKSPACE,
    REVOKE_WORKSPACE_GRANT,
    ContextWorkspaceGrantRevoked,
    GrantWorkspace,
    RevokeWorkspaceGrant,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import CommandIdReuseDetected
from perdura.kernel.messaging.row_commands import execute_command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_HOST = AlwaysAllowEntry(
    kind=EscalationKind.NETWORK,
    target="api.example.test",
    extent=GrantExtent.CONTAINING,
)
_FILE = AlwaysAllowEntry(
    kind=EscalationKind.WRITE_OUTSIDE, target="/srv/reports/out.txt"
)
_COMMAND = AlwaysAllowEntry(
    kind=EscalationKind.SHELL_EXTERNAL,
    target="/bin/echo one",
    command=CommandSelector(argv=("/bin/echo", "one"), cwd="/tmp"),
)


async def test_grant_records_time_and_revoke_removes_exact_entry_on_rows(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        await context.happens(
            GRANT_WORKSPACE,
            GrantWorkspace(
                context_id=CONTEXT,
                goal_epoch=0,
                entries=(_HOST, _FILE),
                request_message_id=MessageId("m_card1"),
                message_id=MessageId("m_grant1"),
                occurred_at=OccurredAt(1000.0),
                source=SOURCE,
            ),
        )
        await context.happens(
            GRANT_WORKSPACE,
            GrantWorkspace(
                context_id=CONTEXT,
                goal_epoch=0,
                entries=(_COMMAND,),
                request_message_id=MessageId("m_card2"),
                message_id=MessageId("m_grant2"),
                occurred_at=OccurredAt(2000.0),
                source=SOURCE,
            ),
        )

        stored = await context.read(
            lambda rows: rows.get(WORKSPACE_GRANTS, "singleton")
        )
        assert stored is not None
        assert stored.items() == (
            (_HOST, OccurredAt(1000.0)),
            (_FILE, OccurredAt(1000.0)),
            (_COMMAND, OccurredAt(2000.0)),
        )

        # Revoking one exact entry leaves the other entries and their times intact.
        await context.happens(
            REVOKE_WORKSPACE_GRANT,
            RevokeWorkspaceGrant(
                context_id=CONTEXT,
                entry=_FILE,
                message_id=MessageId("m_revoke1"),
                occurred_at=OccurredAt(3000.0),
                source=SOURCE,
            ),
        )
        after_first = await context.read(
            lambda rows: rows.get(WORKSPACE_GRANTS, "singleton")
        )
        assert after_first is not None
        assert after_first.items() == (
            (_HOST, OccurredAt(1000.0)),
            (_COMMAND, OccurredAt(2000.0)),
        )

        # Revoking an entry that is already gone succeeds without changing the row.
        await context.happens(
            REVOKE_WORKSPACE_GRANT,
            RevokeWorkspaceGrant(
                context_id=CONTEXT,
                entry=_FILE,
                message_id=MessageId("m_revoke_again"),
                occurred_at=OccurredAt(3001.0),
                source=SOURCE,
            ),
        )
        after_repeat = await context.read(
            lambda rows: rows.get(WORKSPACE_GRANTS, "singleton")
        )
        assert after_repeat == after_first
        page = await context.store.log.read_by_name(
            CONTEXT_WORKSPACE_GRANT_REVOKED, after=LogPosition(0), limit=20
        )
        revoked_facts = [msg.data for _, _, msg in page]
        assert revoked_facts == [
            ContextWorkspaceGrantRevoked(context_id=CONTEXT, entry=_FILE, removed=True),
            ContextWorkspaceGrantRevoked(
                context_id=CONTEXT, entry=_FILE, removed=False
            ),
        ]

        # Revoking the remaining entries removes the row altogether.
        await context.happens(
            REVOKE_WORKSPACE_GRANT,
            RevokeWorkspaceGrant(
                context_id=CONTEXT,
                entry=_HOST,
                message_id=MessageId("m_revoke2"),
                occurred_at=OccurredAt(3002.0),
                source=SOURCE,
            ),
        )
        await context.happens(
            REVOKE_WORKSPACE_GRANT,
            RevokeWorkspaceGrant(
                context_id=CONTEXT,
                entry=_COMMAND,
                message_id=MessageId("m_revoke3"),
                occurred_at=OccurredAt(3003.0),
                source=SOURCE,
            ),
        )
        assert (
            await context.read(lambda rows: rows.get(WORKSPACE_GRANTS, "singleton"))
            is None
        )
    finally:
        await context.close()


async def test_revoke_handles_legacy_row_without_timestamps_and_enforces_idempotency(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:

        def seed(tx: ContextTransaction) -> None:
            tx.put(ContextWorkspaceGrants(entries=(_HOST, _FILE)))

        await context.store.step(seed)
        stored = await context.read(
            lambda rows: rows.get(WORKSPACE_GRANTS, "singleton")
        )
        assert stored is not None
        assert stored.items() == ((_HOST, None), (_FILE, None))

        cmd_id = CommandId("revoke-same-key")
        command = Command(
            command_id=cmd_id,
            name=REVOKE_WORKSPACE_GRANT,
            data=RevokeWorkspaceGrant(
                context_id=CONTEXT,
                entry=_HOST,
                message_id=MessageId("m_rev_idem"),
                occurred_at=OccurredAt(4000.0),
                source=SOURCE,
            ),
        )
        first = await execute_command(
            context.store.log,
            DECLARATION_COMMANDS,
            command,
            lambda rows, pos, _cmd: ContextTransaction(rows, pos),
        )
        replay = await execute_command(
            context.store.log,
            DECLARATION_COMMANDS,
            command,
            lambda rows, pos, _cmd: ContextTransaction(rows, pos),
        )
        assert replay.receipt == first.receipt
        assert replay.transaction is None

        different = Command(
            command_id=cmd_id,
            name=REVOKE_WORKSPACE_GRANT,
            data=RevokeWorkspaceGrant(
                context_id=CONTEXT,
                entry=_FILE,
                message_id=MessageId("m_rev_conflict"),
                occurred_at=OccurredAt(4001.0),
                source=SOURCE,
            ),
        )
        with pytest.raises(CommandIdReuseDetected):
            await execute_command(
                context.store.log,
                DECLARATION_COMMANDS,
                different,
                lambda rows, pos, _cmd: ContextTransaction(rows, pos),
            )

        remaining = await context.read(
            lambda rows: rows.get(WORKSPACE_GRANTS, "singleton")
        )
        assert remaining == ContextWorkspaceGrants(entries=(_FILE,))
    finally:
        await context.close()


async def test_revoke_refuses_closed_or_foreign_context(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        with pytest.raises(ContextCommandRefused):
            await context.happens(
                REVOKE_WORKSPACE_GRANT,
                RevokeWorkspaceGrant(
                    context_id=ContextId("other-context"),
                    entry=_HOST,
                    message_id=MessageId("m_foreign"),
                    occurred_at=OccurredAt(1000.0),
                    source=SOURCE,
                ),
            )
        await context.asked_to_close()
        await context.happens(
            FINALIZE_CONTEXT_CLOSE, await context.changes(FinalizeContextClose)
        )
        with pytest.raises(ContextCommandRefused):
            await context.happens(
                REVOKE_WORKSPACE_GRANT,
                RevokeWorkspaceGrant(
                    context_id=CONTEXT,
                    entry=_HOST,
                    message_id=MessageId("m_closed"),
                    occurred_at=OccurredAt(1001.0),
                    source=SOURCE,
                ),
            )
    finally:
        await context.close()


def test_host_approval_grants_revoke_clears_cached_and_active_scopes() -> None:
    instance = InstanceId("inst")
    record = ContextRecord(
        context_id=CONTEXT,
        parent_context_id=None,
        layer=AgentRole.WORKSPACE,
        title="Work",
        instructions="Run",
    )
    lineage = ContextLineage(
        nodes=(record,),
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ON_REQUEST,
        network=False,
    )
    requirement = PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=instance,
            namespace=NetworkNamespace.TASK,
            host="api.example.test",
            port=443,
        ),
        level=PermissionLevel.READ,
    )

    grants = HostApprovalGrants()
    with bind_approval_grants(grants, str(CONTEXT), 0, workspace=(_HOST,)):
        note_workspace_grants((_HOST,))
        assert resolve_context_permissions(
            lineage, (requirement,), goal_epoch=0
        ).permits_effect
        grants.revoke(str(CONTEXT), _HOST)
        # Even inside the already-bound scope, the revoked grant no longer admits.
        assert not resolve_context_permissions(
            lineage, (requirement,), goal_epoch=0
        ).permits_effect

    with bind_approval_grants(grants, str(CONTEXT), 0):
        assert not resolve_context_permissions(
            lineage, (requirement,), goal_epoch=0
        ).permits_effect

    # Re-granting the same entry afterwards admits again.
    grants.grant(str(CONTEXT), 0, (_HOST,))
    with bind_approval_grants(grants, str(CONTEXT), 0, workspace=(_HOST,)):
        assert resolve_context_permissions(
            lineage, (requirement,), goal_epoch=0
        ).permits_effect
