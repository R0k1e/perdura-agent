"""Context secret masking and release preserve the canonical inherited binding."""

import pytest
from perdura.abi.context import ContextLifecycle
from perdura.abi.context_resources import (
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.security_commands import (
    ChangeContextResourceGrants,
    ChangeContextSecret,
    security_command_definitions,
    security_message_definitions,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SecretName,
    SecretRevision,
)


@pytest.mark.parametrize(
    "decision,enabled",
    ((SecretLocalDecision.DISABLE, False), (SecretLocalDecision.INHERIT, True)),
)
def test_secret_disable_and_release_have_distinct_recursive_meanings(decision, enabled):
    binding = InstanceSecretBinding(
        binding_identity=derive_secret_binding_id(
            CommandId("snapshot-fixture:test_security_commands.py"),
            SecretName("credential"),
        ),
        name=SecretName("credential"),
        revision=SecretRevision("revision"),
    )
    root = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        instructions="",
        declarations=ContextDeclarations(secret_bindings=(binding,)),
    )
    leaf = ContextRecord(
        context_id=ContextId("leaf"),
        parent_context_id=root.context_id,
        layer=AgentRole.WORKSPACE,
        title="Leaf",
        instructions="",
        opened_message_id=MessageId("opened"),
        declarations=ContextDeclarations(secret_bindings=(binding,)),
    )
    state = ContextState(
        record=leaf,
    )
    request = ChangeContextSecret(
        context_id=leaf.context_id,
        expected_revision=0,
        name=binding.name,
        decision=decision,
        binding=None,
        message_id=MessageId("changed"),
        occurred_at=OccurredAt(1),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("operator"),
        ),
    )
    definition = next(
        item
        for item in security_command_definitions()
        if str(item.name) == "context.change_secret"
    )
    assert definition.authorizer(request, state)
    (fact,) = definition.decision(request, state)
    message_definition = next(
        item for item in security_message_definitions() if item.name == fact.meta.name
    )
    changed = message_definition.reducer(state, fact)
    assert changed.record.revision == 1
    resolved = resolve_context(ContextLineage(nodes=(root, changed.record)))
    assert (resolved.secrets[0].binding is not None) is enabled
    with pytest.raises(ValueError, match="stale"):
        definition.decision(request, changed)
    closed = state.model_copy(
        update={
            "record": leaf.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        }
    )
    assert not definition.authorizer(request, closed)


def test_resource_sharing_uses_the_source_revision_and_can_be_revoked():
    owner = ContextId("preferences")
    state = ContextState(
        record=ContextRecord(
            context_id=owner,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Preferences",
            instructions="",
            opened_message_id=MessageId("open"),
        ),
    )
    grant = ContextResourceGrant(
        resource=SharedContextResource.MEMORY,
        audience=ResourceAudience.ALL_CONTEXTS,
        grantee_context_id=None,
        export_id=None,
        access=FileAccess.READ_WRITE,
    )
    request = ChangeContextResourceGrants(
        context_id=owner,
        expected_revision=0,
        resource_grants=(grant,),
        message_id=MessageId("share"),
        occurred_at=OccurredAt(1),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("operator"),
        ),
    )
    command = next(
        item
        for item in security_command_definitions()
        if str(item.name) == "context.change_resource_grants"
    )
    (fact,) = command.decision(request, state)
    definition = next(
        item for item in security_message_definitions() if item.name == fact.meta.name
    )
    shared = definition.reducer(state, fact)
    assert shared.record.declarations.resource_grants == (grant,)
    assert shared.record.revision == 1
    with pytest.raises(ValueError, match="stale"):
        command.decision(request, shared)
    revoke = request.model_copy(
        update={
            "expected_revision": 1,
            "resource_grants": (),
            "message_id": MessageId("revoke"),
        }
    )
    (revoked_fact,) = command.decision(revoke, shared)
    revoked = definition.reducer(shared, revoked_fact)
    assert revoked.record.revision == 2
    assert revoked.record.declarations.resource_grants == ()
