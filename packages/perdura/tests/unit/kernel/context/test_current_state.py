"""What a Context declares is read back from its rows and decides access."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE
from helpers.held_contexts import HeldContext
from helpers.lived_context import open_lived_context
from perdura.abi.context import (
    ContextControlAction,
)
from perdura.abi.context_resources import (
    ContextGrantExtent,
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import (
    ExecutionSettings,
)
from perdura.abi.execution.filesystem_identity import (
    FilesystemNamespace,
)
from perdura.abi.execution.sandbox_policy import (
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.execution.workdir import (
    FileAccess,
)
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
)
from perdura.abi.plugin.ownership import (
    PluginBinding,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import (
    AgentRole,
)
from perdura.kernel.context.commands import (
    ContextCommandRefused,
)
from perdura.kernel.context.control import (
    CONTROL_CONTEXT,
    ControlContext,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.permissions import (
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import (
    ContextLineage,
)
from perdura.kernel.context.rows import (
    context_record,
)
from perdura.kernel.instance.rows import (
    LOCAL_INSTANCE_ID,
)
from perdura.kernel.instance.settings_models import (
    InstanceSecretBinding,
)
from perdura.kernel.messaging.idempotency import (
    derive_secret_binding_id,
)
from perdura.kernel.plugin_configuration import (
    ValidatedPluginConfig,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    SecretName,
    SecretRevision,
)


def declared() -> ContextRecord:
    context_id = ContextId("research")
    bindings = (
        PluginBinding(
            name=PluginName("mail"),
            version=PluginVersion("1.0.0"),
            content_digest=PluginContentDigest("a" * 64),
            binding_message_id=MessageId("mail-bound"),
        ),
    )
    return ContextRecord(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Research",
        instructions="Read sources",
        responsible_endpoint_id=context_endpoint_id(context_id),
        declarations=ContextDeclarations(
            resource_grants=(
                ContextResourceGrant(
                    resource=SharedContextResource.CONTEXT,
                    audience=ResourceAudience.CONTEXT,
                    grantee_context_id=ContextId("caller"),
                    export_id=None,
                    access=FileAccess.READ_ONLY,
                    extent=ContextGrantExtent.SUBTREE,
                ),
                ContextResourceGrant(
                    resource=SharedContextResource.MEMORY,
                    audience=ResourceAudience.ALL_CONTEXTS,
                    grantee_context_id=None,
                    export_id=None,
                    access=FileAccess.READ_WRITE,
                ),
            ),
            settings=ExecutionSettings(user_timezone="UTC"),
            plugin_bindings=bindings,
            plugin_configurations=(
                ContextPluginConfiguration(
                    name=PluginName("mail"),
                    config=ValidatedPluginConfig(
                        content_digest=PluginContentDigest("a" * 64),
                        values={"region": "eu"},
                    ),
                    configuration_message_id=MessageId("configured"),
                ),
            ),
            disabled_plugins=(PluginName("browser"),),
            secret_bindings=(
                InstanceSecretBinding(
                    binding_identity=derive_secret_binding_id(
                        CommandId("snapshot-fixture:test_current_state.py"),
                        SecretName("mail-key"),
                    ),
                    name=SecretName("mail-key"),
                    revision=SecretRevision("mail-key-revision"),
                ),
            ),
            disabled_secrets=(SecretName("retired"),),
            permissions=PermissionConfiguration(
                rules=(
                    ObjectPermissionRule(
                        id="context-read",
                        object=ContextPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            context_id=ContextId("resource"),
                        ),
                        level=PermissionLevel.READ,
                        lifetime=PermissionRuleLifetime.TASK,
                        owner_context_id=context_id,
                        goal_epoch=0,
                        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                    ),
                    ObjectPermissionRule(
                        id="file-read",
                        object=FilesystemPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            namespace=FilesystemNamespace.HOST,
                            owner_context_id=None,
                            path="/fixture/local",
                        ),
                        level=PermissionLevel.READ,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                        owner_context_id=context_id,
                        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                    ),
                    ObjectPermissionRule(
                        id="network-none",
                        object=NetworkEndpointPermissionObject(
                            instance_id=LOCAL_INSTANCE_ID,
                            namespace=NetworkNamespace.HOST,
                            host="example.com",
                            port=443,
                        ),
                        level=PermissionLevel.NONE,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                        owner_context_id=context_id,
                        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                    ),
                )
            ),
        ),
    )


def test_a_context_reads_its_declarations_back_and_decides_by_them() -> None:
    original = declared()
    restored = HeldContext(original).ask(context_record)

    assert restored == original
    assert restored.declarations.settings.user_timezone == "UTC"

    context_rule, file_rule, network_rule = restored.declarations.permissions.rules
    read_context = PermissionRequirement(
        object=context_rule.object, level=PermissionLevel.READ
    )
    read_file = PermissionRequirement(
        object=file_rule.object, level=PermissionLevel.READ
    )
    write_file = PermissionRequirement(
        object=file_rule.object, level=PermissionLevel.READ_WRITE
    )
    network = PermissionRequirement(
        object=network_rule.object, level=PermissionLevel.READ_WRITE
    )
    lineage = ContextLineage(nodes=(restored,))
    current = resolve_context_permissions(
        lineage,
        (read_context, read_file, write_file, network),
        goal_epoch=0,
        ownership=(network,),
    )
    assert current.allowed == (read_context, read_file, network)
    assert current.missing == (write_file,)
    assert current.denied == ()
    assert current.asks[0].kind is EscalationKind.WRITE_OUTSIDE
    closed = lineage.model_copy(
        update={"network": False, "approval": ApprovalPolicy.NEVER}
    )
    refused = resolve_context_permissions(
        closed,
        (read_context, read_file, write_file, network),
        goal_epoch=0,
    )
    assert refused.allowed == (read_context, read_file)
    assert refused.denied == (write_file, network)
    assert refused.missing == refused.asks == ()
    expired = resolve_context_permissions(
        lineage, (read_context, read_file), goal_epoch=1
    )
    assert expired.allowed == (read_context, read_file)
    assert expired.missing == expired.denied == ()


async def test_the_latest_cancel_is_kept_through_later_controls(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")

    async def controls() -> tuple[int, int]:
        record = await context.read(context_record)
        return record.control_revision, record.last_cancel_revision

    await context.pauses()
    assert await controls() == (1, 0)
    await context.stops()
    assert await controls() == (2, 2)
    await context.happens(
        CONTROL_CONTEXT,
        ControlContext(
            context_id=CONTEXT,
            action=ContextControlAction.RESUME,
            message_id=MessageId("resumed"),
            occurred_at=OccurredAt(9.0),
            source=SOURCE,
        ),
    )
    assert await controls() == (3, 2)
    await context.close()


async def test_a_rule_owned_by_another_context_is_refused(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    foreign = (
        declared()
        .declarations.permissions.rules[1]
        .model_copy(update={"owner_context_id": ContextId("other")})
    )
    before = await context.store.everything()

    with pytest.raises(ContextCommandRefused, match="belongs to another Context"):
        await context.permits(foreign)

    assert await context.store.everything() == before
    await context.close()
