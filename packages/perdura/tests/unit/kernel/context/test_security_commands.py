"""Context secret masking and release preserve the canonical inherited binding."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import context_record
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_RESOURCE_GRANTS,
    CHANGE_CONTEXT_SECRET,
    ChangeContextResourceGrants,
    ChangeContextSecret,
)
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    SecretName,
    SecretRevision,
)

pytestmark = pytest.mark.anyio

_ROOT = ContextId("root")


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[LivedContext]:
    held = await open_lived_context(
        tmp_path / "domain.db",
        context_id=ContextId("leaf"),
        parent=_ROOT,
        layer=AgentRole.WORKSPACE,
    )
    try:
        yield held
    finally:
        await held.close()


@pytest.mark.parametrize(
    "decision,enabled",
    ((SecretLocalDecision.DISABLE, False), (SecretLocalDecision.INHERIT, True)),
)
async def test_secret_disable_and_release_have_distinct_recursive_meanings(
    context: LivedContext, decision: SecretLocalDecision, enabled: bool
) -> None:
    binding = InstanceSecretBinding(
        binding_identity=derive_secret_binding_id(
            CommandId("snapshot-fixture:test_security_commands.py"),
            SecretName("credential"),
        ),
        name=SecretName("credential"),
        revision=SecretRevision("revision"),
    )
    root = ContextRecord(
        context_id=_ROOT,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        instructions="",
        declarations=ContextDeclarations(secret_bindings=(binding,)),
    )
    await context.happens(
        CHANGE_CONTEXT_SECRET,
        await context.changes(
            ChangeContextSecret,
            name=binding.name,
            decision=SecretLocalDecision.BIND,
            binding=binding,
        ),
    )
    request = await context.changes(
        ChangeContextSecret, name=binding.name, decision=decision, binding=None
    )

    await context.happens(CHANGE_CONTEXT_SECRET, request)

    changed = await context.store.read(context_record)
    assert changed.revision == request.expected_revision + 1
    resolved = resolve_context(ContextLineage(nodes=(root, changed)))
    assert (resolved.secrets[0].binding is not None) is enabled
    with pytest.raises(ContextCommandRefused, match="stale"):
        await context.happens(CHANGE_CONTEXT_SECRET, request)
    await context.closes()
    held = await context.store.everything()
    with pytest.raises(ContextCommandRefused):
        await context.happens(
            CHANGE_CONTEXT_SECRET,
            await context.changes(
                ChangeContextSecret,
                name=binding.name,
                decision=decision,
                binding=None,
            ),
        )
    assert await context.store.everything() == held


async def test_resource_sharing_uses_the_source_revision_and_can_be_revoked(
    context: LivedContext,
) -> None:
    grant = ContextResourceGrant(
        resource=SharedContextResource.MEMORY,
        audience=ResourceAudience.ALL_CONTEXTS,
        grantee_context_id=None,
        export_id=None,
        access=FileAccess.READ_WRITE,
    )
    request = await context.changes(
        ChangeContextResourceGrants, resource_grants=(grant,)
    )
    await context.happens(CHANGE_CONTEXT_RESOURCE_GRANTS, request)

    shared = await context.store.read(context_record)
    assert shared.declarations.resource_grants == (grant,)
    assert shared.revision == request.expected_revision + 1
    with pytest.raises(ContextCommandRefused, match="stale"):
        await context.happens(CHANGE_CONTEXT_RESOURCE_GRANTS, request)
    await context.shares()
    revoked = await context.store.read(context_record)
    assert revoked.revision == shared.revision + 1
    assert revoked.declarations.resource_grants == ()
