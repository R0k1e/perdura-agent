"""One declared contract for each native Context current-state partition."""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.context_resources import ContextResourceGrant
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import ObjectPermissionRule
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    ChannelReadCursor,
    EndpointProjection,
)
from perdura.kernel.context.code_run_state import (
    CodeGoalRevision,
    CodeRunClaim,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceAdmission,
    InferenceNote,
    InferenceTurnRecord,
    NamespaceView,
)
from perdura.kernel.context.context_sections import (
    ContextSectionsHead,
    StoredContextEntry,
)
from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.conversation_lineage import ConversationLineage
from perdura.kernel.context.current_state_records import (
    ContextPluginDisabled,
    ContextReclaimArchive,
    ContextSecretDisabled,
    ContextWorkspaceGrants,
)
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.pending_firings import PendingEventFiring
from perdura.kernel.context.models import (
    ContextDefinitionPin,
    ContextMetadata,
    ContextPluginConfiguration,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.scheduling.models import ScheduleRecord
from perdura.kernel.context.work.publications import ResultStore
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.delivery.models import CircuitBreakerRecord, DeliveryRecord
from perdura.kernel.execution.grounded_write_gate import GroundedWriteVersion
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionRecord
from perdura.kernel.execution.step_prompt_record import StepPromptRecord
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordKey,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_contracts import (
    ActorStatePartitionContract,
    ActorStatePartitionDeclaration,
    adapted_partition_contract,
    keyed_partition_contract,
    singleton_partition_contract,
)
from perdura.kernel.messaging.actor_state_partitions import (
    CONTEXT_STATE_PARTITIONS,
    ActorStatePartition,
)
from perdura.kernel.messaging.json_codec import canonical_model_json
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.operation.result_storage import HistoryBlob
from perdura.kernel.resource.models import ResourceExportHead, ResourceRecord
from perdura.kernel.run.configuration_parts import (
    RunConfigurationPart,
    StoredRunConfiguration,
    stored_configuration_digest,
)
from perdura.kernel.run.configuration_storage import StoredRun
from perdura.kernel.run.inbox_models import RunInboxDelivery, RunInboxFrame
from perdura.kernel.run.maintenance_round import MaintainedContextHistory
from perdura.kernel.run.models import RunNameEntry
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.run.step_storage import StoredStepProjection
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, TypeAdapter


def _policy_key(record: BaseModel) -> ActorStateRecordKey:
    return actor_state_record_key(
        sha256(canonical_model_json(record).encode("utf-8")).hexdigest()
    )


CONTEXT_MAINTAINED_HISTORY = singleton_partition_contract(
    ActorStatePartition.CONTEXT_MAINTAINED_HISTORY, MaintainedContextHistory
)
CONTEXT_CODE_GOAL_REVISION = singleton_partition_contract(
    ActorStatePartition.CONTEXT_CODE_GOAL_REVISION, CodeGoalRevision
)
CONTEXT_CODE_RUN_PENDING = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CODE_RUN_PENDING,
    CodeRunSubmission,
    lambda item: actor_state_record_key(str(item.code_run_id)),
)
CONTEXT_CODE_RUN_ACTIVE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CODE_RUN_ACTIVE,
    CodeRunClaim,
    lambda item: actor_state_record_key(str(item.claim_id)),
)
CONTEXT_CODE_RUN_SETTLED = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CODE_RUN_SETTLED,
    CodeRunSettlement,
    lambda item: actor_state_record_key(str(item.claim.code_run_id)),
)
CONTEXT_CODE_RUN_RECORD = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CODE_RUN_RECORD,
    CodeRunRecord,
    lambda item: actor_state_record_key(str(item.code_run_id)),
)
CONTEXT_INFERENCE_TURN = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INFERENCE_TURN,
    InferenceTurnRecord,
    lambda item: actor_state_record_key(str(item.message_id)),
)
CONTEXT_INFERENCE_ADMISSION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INFERENCE_ADMISSION,
    InferenceAdmission,
    lambda item: actor_state_record_key(str(item.origin.operation_id)),
)
CONTEXT_INFERENCE_NOTE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_INFERENCE_NOTE,
    InferenceNote,
    lambda item: actor_state_record_key(str(item.inference_id)),
)
CONTEXT_NAMESPACE_VIEW = singleton_partition_contract(
    ActorStatePartition.CONTEXT_NAMESPACE_VIEW, NamespaceView
)
CONTEXT_RECLAIM_ARCHIVE = singleton_partition_contract(
    ActorStatePartition.CONTEXT_RECLAIM_ARCHIVE, ContextReclaimArchive
)
CONTEXT_DELEGATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_DELEGATION,
    DelegationRecord,
    lambda item: actor_state_record_key(str(item.delegation_id)),
)
CONTEXT_WORKSPACE_GRANTS = singleton_partition_contract(
    ActorStatePartition.CONTEXT_WORKSPACE_GRANTS, ContextWorkspaceGrants
)
CONTEXT_SECTIONS_HEAD = singleton_partition_contract(
    ActorStatePartition.CONTEXT_SECTIONS_HEAD, ContextSectionsHead
)
CONTEXT_SECTION_ENTRY = keyed_partition_contract(
    ActorStatePartition.CONTEXT_SECTION_ENTRY,
    StoredContextEntry,
    lambda item: actor_state_record_key(item.entry.id),
)
CONTEXT_RESULT_STORE = singleton_partition_contract(
    ActorStatePartition.CONTEXT_RESULT_STORE, ResultStore
)


CONTEXT_WORK_ITEM = keyed_partition_contract(
    ActorStatePartition.CONTEXT_WORK_ITEM,
    WorkItemRecord,
    lambda item: actor_state_record_key(str(item.work_item_id)),
)
CONTEXT_SCHEDULE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_SCHEDULE,
    ScheduleRecord,
    lambda item: actor_state_record_key(str(item.schedule_id)),
)
CONTEXT_GROUNDED_WRITE_VERSION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_GROUNDED_WRITE_VERSION,
    GroundedWriteVersion,
    lambda item: actor_state_record_key(
        sha256(canonical_json([item.path, item.sha256]).encode("utf-8")).hexdigest()
    ),
)
CONTEXT_OPERATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_OPERATION,
    NativeOperationRecord,
    lambda item: actor_state_record_key(str(item.operation_id)),
)
# The Operations of the current Steps, kept apart from the Operation history
# so a Context opens without reading that history.
CONTEXT_CURRENT_OPERATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CURRENT_OPERATION,
    NativeOperationRecord,
    lambda item: actor_state_record_key(str(item.operation_id)),
)
CONTEXT_HISTORY_BLOB = keyed_partition_contract(
    ActorStatePartition.CONTEXT_HISTORY_BLOB,
    HistoryBlob,
    lambda item: actor_state_record_key(str(item.sha256)),
)
CONTEXT_STEP_PROMPT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_STEP_PROMPT,
    StepPromptRecord,
    lambda item: actor_state_record_key(str(item.step_id)),
)
CONTEXT_PROMPT_DEFINITION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PROMPT_DEFINITION,
    PromptDefinitionRecord,
    lambda item: actor_state_record_key(item.digest),
)

CONTEXT_CONVERSATION_INPUT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CONVERSATION_INPUT,
    ContextConversationInput,
    lambda item: actor_state_record_key(str(item.message_id)),
)
CONTEXT_RUN_INBOX_FRAME = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RUN_INBOX_FRAME,
    RunInboxFrame,
    lambda item: actor_state_record_key(str(item.message_id)),
)
CONTEXT_RUN_INBOX_DELIVERY = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RUN_INBOX_DELIVERY,
    RunInboxDelivery,
    lambda item: actor_state_record_key(str(item.run_id), str(item.message_id)),
)
CONTEXT_EVENT_SUBSCRIPTION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_EVENT_SUBSCRIPTION,
    EventSubscriptionRecord,
    lambda item: actor_state_record_key(str(item.subscription.subscription_id)),
)
CONTEXT_PENDING_EVENT_FIRING = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PENDING_EVENT_FIRING,
    PendingEventFiring,
    lambda item: actor_state_record_key(str(item.message_id)),
)
CONTEXT_METADATA = singleton_partition_contract(
    ActorStatePartition.CONTEXT_METADATA, ContextMetadata
)
CONTEXT_SETTINGS = singleton_partition_contract(
    ActorStatePartition.CONTEXT_SETTINGS, ExecutionSettings
)
CONTEXT_PLUGIN_BINDING = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PLUGIN_BINDING,
    PluginBinding,
    lambda item: actor_state_record_key(str(item.name)),
)
CONTEXT_PLUGIN_DISABLEMENT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PLUGIN_DISABLEMENT,
    ContextPluginDisabled,
    lambda item: actor_state_record_key(str(item.name)),
)
CONTEXT_PLUGIN_CONFIGURATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PLUGIN_CONFIGURATION,
    ContextPluginConfiguration,
    lambda item: actor_state_record_key(str(item.name)),
)
CONTEXT_SECRET_BINDING = keyed_partition_contract(
    ActorStatePartition.CONTEXT_SECRET_BINDING,
    InstanceSecretBinding,
    lambda item: actor_state_record_key(str(item.name)),
)
CONTEXT_SECRET_DISABLEMENT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_SECRET_DISABLEMENT,
    ContextSecretDisabled,
    lambda item: actor_state_record_key(str(item.name)),
)
CONTEXT_PERMISSION_RULE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_PERMISSION_RULE,
    ObjectPermissionRule,
    lambda item: actor_state_record_key(item.id),
)
CONTEXT_RESOURCE_GRANT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RESOURCE_GRANT,
    ContextResourceGrant,
    _policy_key,
)
CONTEXT_RUN = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RUN,
    StoredRun,
    lambda item: actor_state_record_key(str(item.invocation.run_id)),
)
# A record is the whole configuration only where it was written before its long
# fields were kept once; such a record stays as it is.
CONTEXT_RUN_CONFIGURATION: ActorStatePartitionContract[
    ResolvedContext | StoredRunConfiguration
] = adapted_partition_contract(
    ActorStatePartition.CONTEXT_RUN_CONFIGURATION,
    ResolvedContext | StoredRunConfiguration,
    TypeAdapter(ResolvedContext | StoredRunConfiguration),
    lambda item: actor_state_record_key(stored_configuration_digest(item)),
)
CONTEXT_RUN_CONFIGURATION_PART = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RUN_CONFIGURATION_PART,
    RunConfigurationPart,
    lambda item: actor_state_record_key(item.sha256),
)
CONTEXT_STEP = keyed_partition_contract(
    ActorStatePartition.CONTEXT_STEP,
    StoredStepProjection,
    lambda item: actor_state_record_key(str(item.step_id)),
)
# The current Steps, each whole, so a Context opens without its Step history.
CONTEXT_CURRENT_STEP = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CURRENT_STEP,
    StepProjection,
    lambda item: actor_state_record_key(str(item.step_id)),
)
# At most one record: the generation the Context's namespace currently is.
CONTEXT_NAMESPACE_HEAD = keyed_partition_contract(
    ActorStatePartition.CONTEXT_NAMESPACE_HEAD,
    NamespaceLineageEntry,
    lambda _item: actor_state_record_key("head"),
)
# At most one record: the conversation lineage every Run of the Context extends.
CONTEXT_CONVERSATION = keyed_partition_contract(
    ActorStatePartition.CONTEXT_CONVERSATION,
    ConversationLineage,
    lambda _item: actor_state_record_key("lineage"),
)
# The name people see for each named Run, kept out of the Run record.
CONTEXT_RUN_NAME = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RUN_NAME,
    RunNameEntry,
    lambda item: actor_state_record_key(str(item.run_id)),
)
CONTEXT_REFERENCE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_REFERENCE,
    ReferenceRecord,
    lambda item: actor_state_record_key(str(item.reference_id)),
)

CONTEXT_RESOURCE_EXPORT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RESOURCE_EXPORT,
    ResourceExportHead,
    lambda item: actor_state_record_key(str(item.export_id)),
)

CONTEXT_RESOURCE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_RESOURCE,
    ResourceRecord,
    lambda item: actor_state_record_key(str(item.resource_id)),
)


CONTEXT_COMMUNICATION_ENDPOINT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_COMMUNICATION_ENDPOINT,
    EndpointProjection,
    lambda item: actor_state_record_key(str(item.endpoint.endpoint_id)),
)

CONTEXT_COMMUNICATION_CHANNEL = keyed_partition_contract(
    ActorStatePartition.CONTEXT_COMMUNICATION_CHANNEL,
    ChannelProjection,
    lambda item: actor_state_record_key(str(item.definition.channel_id)),
)

CONTEXT_COMMUNICATION_MEMBERSHIP = keyed_partition_contract(
    ActorStatePartition.CONTEXT_COMMUNICATION_MEMBERSHIP,
    ChannelMembership,
    lambda item: actor_state_record_key(str(item.channel_id), str(item.endpoint_id)),
)

CONTEXT_COMMUNICATION_MESSAGE = keyed_partition_contract(
    ActorStatePartition.CONTEXT_COMMUNICATION_MESSAGE,
    PostedCommunicationMessage,
    lambda item: actor_state_record_key(str(item.message_id)),
)

CONTEXT_COMMUNICATION_READ_CURSOR = keyed_partition_contract(
    ActorStatePartition.CONTEXT_COMMUNICATION_READ_CURSOR,
    ChannelReadCursor,
    lambda item: actor_state_record_key(
        str(item.channel_id), str(item.reader_endpoint_id)
    ),
)

CONTEXT_DELIVERY = keyed_partition_contract(
    ActorStatePartition.CONTEXT_DELIVERY,
    DeliveryRecord,
    lambda item: actor_state_record_key(str(item.delivery_id)),
)
CONTEXT_DELIVERY_CIRCUIT = keyed_partition_contract(
    ActorStatePartition.CONTEXT_DELIVERY_CIRCUIT,
    CircuitBreakerRecord,
    lambda item: actor_state_record_key(str(item.provider)),
)

CONTEXT_DEFINITION_PIN = keyed_partition_contract(
    ActorStatePartition.CONTEXT_DEFINITION_PIN,
    ContextDefinitionPin,
    lambda item: actor_state_record_key(
        str(item.name), str(item.version), str(item.content_digest)
    ),
)

CONTEXT_PARTITION_CONTRACTS: tuple[ActorStatePartitionDeclaration, ...] = tuple(
    sorted(
        (
            CONTEXT_METADATA,
            CONTEXT_SETTINGS,
            CONTEXT_CONVERSATION,
            CONTEXT_PLUGIN_BINDING,
            CONTEXT_PLUGIN_CONFIGURATION,
            CONTEXT_PLUGIN_DISABLEMENT,
            CONTEXT_SECRET_BINDING,
            CONTEXT_SECRET_DISABLEMENT,
            CONTEXT_PERMISSION_RULE,
            CONTEXT_RESOURCE_GRANT,
            CONTEXT_CONVERSATION_INPUT,
            CONTEXT_RUN,
            CONTEXT_RUN_CONFIGURATION,
            CONTEXT_RUN_CONFIGURATION_PART,
            CONTEXT_RUN_NAME,
            CONTEXT_STEP,
            CONTEXT_CURRENT_STEP,
            CONTEXT_NAMESPACE_HEAD,
            CONTEXT_EVENT_SUBSCRIPTION,
            CONTEXT_PENDING_EVENT_FIRING,
            CONTEXT_RUN_INBOX_FRAME,
            CONTEXT_RUN_INBOX_DELIVERY,
            CONTEXT_WORK_ITEM,
            CONTEXT_RESULT_STORE,
            CONTEXT_MAINTAINED_HISTORY,
            CONTEXT_CODE_GOAL_REVISION,
            CONTEXT_CODE_RUN_PENDING,
            CONTEXT_CODE_RUN_ACTIVE,
            CONTEXT_CODE_RUN_SETTLED,
            CONTEXT_CODE_RUN_RECORD,
            CONTEXT_INFERENCE_NOTE,
            CONTEXT_INFERENCE_TURN,
            CONTEXT_INFERENCE_ADMISSION,
            CONTEXT_NAMESPACE_VIEW,
            CONTEXT_RECLAIM_ARCHIVE,
            CONTEXT_DELEGATION,
            CONTEXT_WORKSPACE_GRANTS,
            CONTEXT_SECTIONS_HEAD,
            CONTEXT_SECTION_ENTRY,
            CONTEXT_SCHEDULE,
            CONTEXT_GROUNDED_WRITE_VERSION,
            CONTEXT_OPERATION,
            CONTEXT_CURRENT_OPERATION,
            CONTEXT_HISTORY_BLOB,
            CONTEXT_STEP_PROMPT,
            CONTEXT_PROMPT_DEFINITION,
            CONTEXT_REFERENCE,
            CONTEXT_RESOURCE,
            CONTEXT_RESOURCE_EXPORT,
            CONTEXT_DEFINITION_PIN,
            CONTEXT_DELIVERY,
            CONTEXT_DELIVERY_CIRCUIT,
            CONTEXT_COMMUNICATION_ENDPOINT,
            CONTEXT_COMMUNICATION_CHANNEL,
            CONTEXT_COMMUNICATION_MEMBERSHIP,
            CONTEXT_COMMUNICATION_MESSAGE,
            CONTEXT_COMMUNICATION_READ_CURSOR,
        ),
        key=lambda contract: contract.partition.value,
    )
)
if (
    tuple(contract.partition for contract in CONTEXT_PARTITION_CONTRACTS)
    != CONTEXT_STATE_PARTITIONS
):
    raise ValueError("Every Context partition requires exactly one contract")
