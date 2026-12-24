"""Native Context recovery reconstructs declared keyed partitions exactly."""

from __future__ import annotations

import json

import pytest
from helpers.work_result_facts import recorded_result
from perdura.abi.context import ContextControlAction
from perdura.abi.context_resources import (
    ContextGrantExtent,
    ContextResourceGrant,
    ResourceAudience,
    SharedContextResource,
)
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.endpoint import EndpointKind, context_endpoint_id
from perdura.abi.plugin.ownership import PluginBinding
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
from perdura.abi.resource_attachment import SubmittedResource
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
)
from perdura.kernel.communication.reducer import CommunicationState, EndpointProjection
from perdura.kernel.context.context_sections import (
    ContextEntry,
    ContextSections,
    context_entry_id,
)
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_context_state_commit,
    plan_initial_context_state,
)
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    ContextRecord,
    retain_definition_pins,
)
from perdura.kernel.context.partitions.declaration import CONTEXT_WORKSPACE_GRANTS
from perdura.kernel.context.partitions.metadata import (
    CONTEXT_METADATA,
    CONTEXT_RECLAIM_ARCHIVE,
)
from perdura.kernel.context.partitions.section import (
    CONTEXT_SECTION_ENTRY,
    CONTEXT_SECTIONS_HEAD,
)
from perdura.kernel.context.partitions.work import CONTEXT_WORK_ITEM
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkCompleted, WorkResultVersion
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorCurrentStateRoot,
    ActorStateInitialPlan,
    ActorStateOwnerId,
    ActorStatePartitionDescriptor,
    ActorStateStoredRecord,
    digest_partition_descriptors,
)
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
    SecretName,
    SecretRevision,
    WorkItemId,
)


def state() -> ContextState:
    context_id = ContextId("research")
    bindings = (
        PluginBinding(
            name=PluginName("mail"),
            version=PluginVersion("1.0.0"),
            content_digest=PluginContentDigest("a" * 64),
            binding_message_id=MessageId("mail-bound"),
        ),
    )
    return ContextState(
        definition_pins=retain_definition_pins((), bindings),
        record=ContextRecord(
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
        ),
        communication=CommunicationState(
            endpoints=(
                EndpointProjection(
                    endpoint=CommunicationEndpoint(
                        endpoint_id=context_endpoint_id(context_id),
                        descriptor=ContextEndpointDescriptor(
                            kind=EndpointKind.CONTEXT,
                            context_id=context_id,
                            display_name="Researcher",
                            role="Research",
                            driver=LlmDriverSpec(description="Research agent"),
                        ),
                    ),
                    registered_at=OccurredAt(1),
                ),
            )
        ),
    )


def materialize(plan: ActorStateInitialPlan) -> ActorCurrentStateMaterialization:
    descriptors = tuple(
        ActorStatePartitionDescriptor(
            partition=delta.partition,
            record_count=delta.record_count,
            last_changed_position=LogPosition(0),
        )
        for delta in plan.partition_deltas
    )
    return ActorCurrentStateMaterialization(
        root=ActorCurrentStateRoot(
            scope=plan.scope,
            owner_id=plan.owner_id,
            position=LogPosition(0),
            partitions=descriptors,
            root_sha256=digest_partition_descriptors(descriptors),
        ),
        records=tuple(
            ActorStateStoredRecord(
                **record.model_dump(mode="python"), last_changed_position=LogPosition(0)
            )
            for delta in plan.partition_deltas
            for record in delta.upserts
        ),
    )


@pytest.mark.parametrize("last_cancel_revision", (0, 2))
def test_control_revision_roundtrips_with_or_without_latest_cancel(
    last_cancel_revision: int,
) -> None:
    original = state()
    original = original.model_copy(
        update={
            "record": original.record.model_copy(
                update={
                    "control_revision": 3,
                    "control_action": ContextControlAction.RESUME,
                    "control_message_id": MessageId("resumed"),
                    "control_occurred_at": OccurredAt(3),
                    "last_cancel_revision": last_cancel_revision,
                }
            )
        }
    )
    persisted = materialize(plan_initial_context_state(original))
    (metadata,) = (
        json.loads(record.payload_json)
        for record in persisted.records
        if CONTEXT_METADATA.owns_key(record.record_key)
    )
    if last_cancel_revision:
        assert metadata["last_cancel_revision"] == last_cancel_revision
    else:
        # This is the metadata shape written by Hosts before the projection.
        assert "last_cancel_revision" not in metadata
    restored = assemble_context_state(persisted)
    assert restored.record.control_revision == 3
    assert restored.record.last_cancel_revision == last_cancel_revision


def test_context_current_state_roundtrips_its_declarations() -> None:
    original = state()
    restored = assemble_context_state(materialize(plan_initial_context_state(original)))
    assert restored == original
    assert restored.record.declarations.settings.user_timezone == "UTC"

    context_rule, file_rule, network_rule = (
        restored.record.declarations.permissions.rules
    )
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
    lineage = ContextLineage(nodes=(restored.record,))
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


def test_an_archived_reclaim_survives_reassembly() -> None:
    """A Context that returns to current state after its history was loaded
    must reassemble the same value; the archive mark is current state."""

    archived = state().model_copy(update={"reclaimed_close_archived": True})
    plan = plan_initial_context_state(archived)
    materialized = materialize(plan)
    assert CONTEXT_RECLAIM_ARCHIVE.holds_records(materialized)
    restored = assemble_context_state(materialized)
    assert restored.reclaimed_close_archived
    assert restored.current_view() == archived.current_view()

    unarchived = plan_context_state_commit(
        archived,
        archived.model_copy(update={"reclaimed_close_archived": False}),
        resulting_position=LogPosition(1),
        owner_id=ActorStateOwnerId("research"),
    )
    assert tuple(delta.partition for delta in unarchived.partition_deltas) == (
        CONTEXT_RECLAIM_ARCHIVE.partition,
    )
    # Only the Context's own record is left in its metadata.
    assert unarchived.partition_deltas[0].record_count == 1


def test_a_store_without_the_archive_partition_reads_no_archive() -> None:
    plan = plan_initial_context_state(state())
    assert not CONTEXT_RECLAIM_ARCHIVE.holds_records(materialize(plan))
    assert not assemble_context_state(materialize(plan)).reclaimed_close_archived


def test_a_workspace_grant_survives_reassembly() -> None:
    """A workspace grant is current state: a reloaded Context holds it."""

    entry = AlwaysAllowEntry(kind=EscalationKind.NETWORK, target="example.test:443")
    granted = state().model_copy(update={"workspace_grants": (entry,)})
    plan = plan_initial_context_state(granted)
    materialized = materialize(plan)
    assert CONTEXT_WORKSPACE_GRANTS.holds_records(materialized)
    restored = assemble_context_state(materialized)
    assert restored.workspace_grants == (entry,)
    assert restored.current_view() == granted.current_view()

    ended = plan_context_state_commit(
        granted,
        granted.model_copy(update={"workspace_grants": ()}),
        resulting_position=LogPosition(1),
        owner_id=ActorStateOwnerId("research"),
    )
    assert tuple(delta.partition for delta in ended.partition_deltas) == (
        CONTEXT_WORKSPACE_GRANTS.partition,
    )
    assert ended.partition_deltas[0].deletes == (
        CONTEXT_WORKSPACE_GRANTS.key("singleton"),
    )


def test_a_store_without_the_grant_partition_reads_no_workspace_grant() -> None:
    plan = plan_initial_context_state(state())
    assert not CONTEXT_WORKSPACE_GRANTS.holds_records(materialize(plan))
    assert assemble_context_state(materialize(plan)).workspace_grants == ()


def test_context_sections_survive_reassembly() -> None:
    """The edited context lists are current state: a Context reloaded after
    its history was released renders the same lists in the same order."""

    later = ContextEntry(id=context_entry_id("test", "b"), kind="message", text="B")
    earlier = ContextEntry(id=context_entry_id("test", "a"), kind="message", text="A")
    sections = (
        ContextSections()
        .appended(later)
        .appended(earlier)
        .model_copy(
            update={
                "standing": (
                    ContextEntry(
                        id=context_entry_id("test", "fact"), kind="fact", text="F"
                    ),
                )
            }
        )
    )
    edited = state().model_copy(update={"context_sections": sections})
    plan = plan_initial_context_state(edited)
    materialized = materialize(plan)
    assert CONTEXT_SECTIONS_HEAD.holds_records(materialized)
    assert CONTEXT_SECTION_ENTRY.holds_records(materialized)
    restored = assemble_context_state(materialized)
    assert restored.context_sections == sections
    assert restored.current_view() == edited.current_view()


def test_a_store_without_context_sections_reads_empty_lists() -> None:
    plan = plan_initial_context_state(state())
    assert not CONTEXT_SECTIONS_HEAD.holds_records(materialize(plan))
    assert assemble_context_state(materialize(plan)).context_sections == (
        ContextSections()
    )


def test_absent_current_state_cannot_fabricate_a_root_context() -> None:
    with pytest.raises(ValueError):
        assemble_context_state(ActorCurrentStateMaterialization(root=None, records=()))


def test_recovery_refuses_a_rule_owned_by_another_context() -> None:
    original = state()
    first, *remaining = original.record.declarations.permissions.rules
    foreign = first.model_copy(update={"owner_context_id": ContextId("other")})
    declarations = original.record.declarations.model_copy(
        update={"permissions": PermissionConfiguration(rules=(foreign, *remaining))}
    )
    malformed = original.model_copy(
        update={
            "record": original.record.model_copy(update={"declarations": declarations})
        }
    )

    with pytest.raises(ValueError):
        assemble_context_state(materialize(plan_initial_context_state(malformed)))


def test_a_new_result_only_changes_its_keyed_partition() -> None:
    original = state()
    publication = WorkCompleted(
        work_item_id=WorkItemId("result-work"),
        result=WorkResultVersion(
            version=1,
            goal="Publish a brief",
            done_when=None,
            title="Brief",
            resources=(
                SubmittedResource(
                    resource_id=ResourceId("result-body"), name="result.md"
                ),
            ),
        ),
    )
    next_state = original.model_copy(
        update={
            "work": recorded_result(
                original.work,
                original.record.context_id,
                publication,
                MessageId("brief"),
                OccurredAt(1),
            )
        }
    )
    plan = plan_context_state_commit(
        original,
        next_state,
        resulting_position=LogPosition(1),
        owner_id=ActorStateOwnerId("research"),
    )
    assert tuple(delta.partition for delta in plan.partition_deltas) == (
        CONTEXT_WORK_ITEM.partition,
    )
    (upserted,) = (
        item
        for item in plan.partition_deltas[0].upserts
        if CONTEXT_WORK_ITEM.owns_key(item.record_key)
    )
    assert upserted.record_key == CONTEXT_WORK_ITEM.key("result-work")


def test_wrong_owner_is_refused_before_a_context_commit() -> None:
    original = state()
    with pytest.raises(ValueError):
        plan_context_state_commit(
            original,
            original,
            resulting_position=LogPosition(1),
            owner_id=ActorStateOwnerId("other"),
        )
