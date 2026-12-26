"""Every fact the log of a Context holds, in one enumeration."""

from __future__ import annotations

from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.observation_shown import OBSERVATION_SHOWN, ObservationShownFact
from perdura.abi.tool.handle_ready import HandleReady
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_CREATED,
    CHANNEL_RENAMED,
    ENDPOINT_REGISTERED,
    ENDPOINT_REMOVED,
    MEMBER_ADDED,
    MEMBER_REMOVED,
    READ_CURSOR_ADVANCED,
    ChannelClosed,
    ChannelCreated,
    ChannelRenamed,
    EndpointRegistered,
    EndpointRemoved,
    MemberAdded,
    MemberRemoved,
    MessagePosted,
    ReadCursorAdvanced,
)
from perdura.kernel.context.carried_steps import STEPS_CARRIED, StepsCarried
from perdura.kernel.context.change import CONTEXT_CHANGED, ContextChanged
from perdura.kernel.context.code_run_definitions import (
    CODE_RUN_NAMESPACE_OBSERVED,
    CODE_RUN_SUBMITTED,
    INFERENCE_ENDED,
    INFERENCE_REQUEST_RECORDED,
    CodeRunCancelRequested,
    CodeRunSubmitted,
    InferenceEnded,
    InferenceRequestRecorded,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunClaim,
    CodeRunSettled,
    CodeRunStillRunning,
    InferenceContextFull,
    NamespaceChange,
)
from perdura.kernel.context.context_editing import (
    CONTEXT_EDITED,
    MAINTENANCE_REQUESTED,
    ContextEdited,
)
from perdura.kernel.context.context_sections import MaintenanceRequest
from perdura.kernel.context.control import CONTEXT_CONTROLLED, ContextControlled
from perdura.kernel.context.creation import (
    AGENT_NOT_CREATED,
    CONTEXT_CREATION_ACTIVATED,
    AgentNotCreated,
    ContextCreationActivated,
)
from perdura.kernel.context.delegation import (
    DELEGATION_OWNER_LOST,
    DELEGATION_OWNER_STOPPED,
    DELEGATION_SETTLED,
    WORK_CANCEL_REQUESTED,
    WORK_DELEGATED,
    WORK_IDLE_REMINDED,
    DelegationOwnerLost,
    DelegationOwnerStopped,
    DelegationSettled,
    WorkCancelRequested,
    WorkDelegated,
    WorkIdleReminded,
)
from perdura.kernel.context.events.messages import (
    EVENT_FIRED,
    EVENT_SOURCE_CONDITION_FAILED,
    EVENT_SUBSCRIPTION_CANCELLED,
    EVENT_SUBSCRIPTION_REGISTERED,
    EVENT_SUBSCRIPTION_RESUMED,
    EVENT_SUBSCRIPTION_UPDATED,
    EVENT_TIMER_MISSED,
)
from perdura.kernel.context.events.models import (
    EventFired,
    EventSourceConditionFailed,
    EventSubscriptionCancelled,
    EventSubscriptionRegistered,
    EventSubscriptionResumed,
    EventSubscriptionUpdated,
    EventTimerMissed,
)
from perdura.kernel.context.events.source_failure import (
    EVENT_SOURCE_ITEM_REFUSED,
    EVENT_SOURCE_RESTORED,
    EVENT_SOURCE_UNAVAILABLE,
    SourceItemRefused,
    SourceRestored,
    SourceUnavailable,
)
from perdura.kernel.context.export_commands import (
    CONTEXT_REFERENCE_ATTACHED,
    CONTEXT_REFERENCE_UNLINKED,
    CONTEXT_RESOURCE_EXPORTED,
    ContextReferenceUnlinked,
    ContextResourceExported,
)
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    InferenceAdmitted,
    InferenceTerminated,
)
from perdura.kernel.context.inference_commands import (
    CODE_RUN_CANCEL_REQUESTED,
    CODE_RUN_CLAIMED,
)
from perdura.kernel.context.inference_prompt_record import (
    INFERENCE_PROMPT_RECORDED,
    InferencePromptRecorded,
)
from perdura.kernel.context.lifecycle_commands import (
    CONTEXT_CLOSE_REQUESTED,
    CONTEXT_CLOSED,
    CONTEXT_RECLAIM_ARCHIVED,
    CONTEXT_REOPENED,
    ContextClosed,
    ContextCloseRequested,
    ContextReclaimArchived,
    ContextReopened,
)
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    context_message_version,
)
from perdura.kernel.context.messages import (
    CONTEXT_OPENED,
    CONVERSATION_INPUT_ASSIGNED,
    ContextOpened,
    ConversationInputAssigned,
    RunAdmitted,
)
from perdura.kernel.context.metadata_commands import (
    CONTEXT_METADATA_CHANGED,
    ContextMetadataChanged,
)
from perdura.kernel.context.plugin_commands import (
    CONTEXT_BUILTIN_PLUGINS_UPGRADED,
    CONTEXT_PLUGIN_CONFIGURATION_RELEASED,
    CONTEXT_PLUGIN_CONFIGURED,
    CONTEXT_PLUGIN_DISABLED,
    CONTEXT_PLUGIN_RELEASED,
    ContextBuiltinPluginsUpgraded,
    ContextPluginBound,
    ContextPluginConfigurationReleased,
    ContextPluginConfigured,
    ContextPluginDisabled,
    ContextPluginReleased,
)
from perdura.kernel.context.received_message import (
    CONTEXT_MESSAGE_RECEIVED,
    ContextMessageReceived,
)
from perdura.kernel.context.result_delivered import (
    CONTEXT_RESULT_DELIVERED,
    ContextResultDelivered,
)
from perdura.kernel.context.routing import INPUT_ROUTED, InputRouted
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_FIRED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import (
    ScheduleCancelled,
    ScheduleFired,
    ScheduleRegistered,
)
from perdura.kernel.context.scheduling.names import SCHEDULE_CANCELLED
from perdura.kernel.context.security_commands import (
    CONTEXT_PERMISSIONS_CHANGED,
    CONTEXT_RESOURCE_GRANTS_CHANGED,
    CONTEXT_SECRET_CHANGED,
    ContextPermissionsChanged,
    ContextResourceGrantsChanged,
    ContextSecretChanged,
)
from perdura.kernel.context.settings_commands import (
    CONTEXT_SETTINGS_CHANGED,
    ContextSettingsChanged,
)
from perdura.kernel.context.skill.commands import (
    INFERENCE_SKILL_ACTIVATED,
    INFERENCE_SKILL_DEACTIVATED,
    RUN_SKILL_ACTIVATED,
    RUN_SKILL_DEACTIVATED,
    InferenceSkillActivated,
    InferenceSkillDeactivated,
    RunSkillActivated,
    RunSkillDeactivated,
)
from perdura.kernel.context.value_commands import VALUES_ADOPTED, ValuesAdopted
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_CREATED,
    WORK_STARTED,
    WORK_UPDATED,
)
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkStarted,
    WorkUpdated,
)
from perdura.kernel.context.work.publications import (
    RESULT_VERSION_PUBLISHED,
    PublishedResult,
)
from perdura.kernel.context.work.runtime_message import WORK_COMPLETED
from perdura.kernel.context.workspace_grants import (
    CONTEXT_WORKSPACE_GRANT_REVOKED,
    CONTEXT_WORKSPACE_GRANTED,
    ContextWorkspaceGranted,
    ContextWorkspaceGrantRevoked,
)
from perdura.kernel.execution.opening_brief import RUN_OPENING_BRIEF, RunOpeningBrief
from perdura.kernel.execution.step_check_receipt import (
    STEP_CHECK_RECEIPT,
    StepCheckReceipt,
)
from perdura.kernel.execution.step_report_body import STEP_REPORT, StepReport
from perdura.kernel.execution.step_write_receipt import (
    STEP_WRITE_RECEIPT,
    StepWriteReceipt,
)
from perdura.kernel.inbox.lost_input_notice import INPUT_UNREADABLE, InputUnreadable
from perdura.kernel.inbox.request_source import InputFact
from perdura.kernel.messaging.definition_publication_names import (
    CONTEXT_PLUGIN_BOUND,
    INFERENCE_ADMITTED,
    RUN_ADMITTED,
)
from perdura.kernel.messaging.definition_registry import folds_nothing
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.resource.messages import (
    CONTEXT_RESOURCE_REGISTERED,
    CONTEXT_RESOURCE_REMOVED,
    ResourceRegistered,
    ResourceRemoved,
)
from perdura.kernel.run.context_budget_unrelievable import (
    RUN_CONTEXT_BUDGET_UNRELIEVABLE,
    RunContextBudgetUnrelievable,
)
from perdura.kernel.run.messages import (
    RUN_CANCEL_REQUESTED,
    RUN_FAILED,
    RUN_PAUSE_REQUESTED,
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunChanged,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.naming_commands import RUN_NAMED, RunNamed
from perdura.kernel.run.special_requests import (
    RUN_COMPRESSION_REQUESTED,
    RUN_MAINTENANCE_REQUESTED,
    RunCompressionRequested,
    RunMaintenanceRequested,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_AUTHORIZATION_NOTED,
    SYSCALL_CANCELLED,
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_FAILED,
    SYSCALL_OUTCOME_UNKNOWN,
    SYSCALL_POSTPONED,
    SYSCALL_QUEUED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SYSCALL_TIMED_OUT,
    SyscallAuthorizationNoted,
    SyscallEnded,
    SyscallExecutionStarted,
    SyscallPostponed,
    SyscallQueued,
    SyscallRequested,
)
from pydantic import BaseModel

# What each fact says, by its name. Facts of released Runs and Steps are only
# read; no Command of this build writes one.
CONTEXT_FACTS: dict[MessageName, type[BaseModel]] = {
    CONTEXT_MESSAGE_RECEIVED: ContextMessageReceived,
    CONVERSATION_INPUT_ASSIGNED: ConversationInputAssigned,
    CONTEXT_RESOURCE_REGISTERED: ResourceRegistered,
    CONTEXT_RESOURCE_REMOVED: ResourceRemoved,
    CONTEXT_SETTINGS_CHANGED: ContextSettingsChanged,
    CONTEXT_METADATA_CHANGED: ContextMetadataChanged,
    VALUES_ADOPTED: ValuesAdopted,
    CONTEXT_CONTROLLED: ContextControlled,
    CONTEXT_CREATION_ACTIVATED: ContextCreationActivated,
    AGENT_NOT_CREATED: AgentNotCreated,
    RUN_NAMED: RunNamed,
    RUN_STARTED: RunStarted,
    RUN_FAILED: RunChanged,
    RUN_CANCEL_REQUESTED: RunChanged,
    RUN_PAUSE_REQUESTED: RunChanged,
    STEP_STARTED: StepStarted,
    STEP_EXIT_RECORDED: StepExitRecorded,
    RUN_COMPRESSION_REQUESTED: RunCompressionRequested,
    RUN_MAINTENANCE_REQUESTED: RunMaintenanceRequested,
    CONTEXT_RESOURCE_GRANTS_CHANGED: ContextResourceGrantsChanged,
    CONTEXT_PERMISSIONS_CHANGED: ContextPermissionsChanged,
    CONTEXT_SECRET_CHANGED: ContextSecretChanged,
    CONTEXT_RESOURCE_EXPORTED: ContextResourceExported,
    CONTEXT_REFERENCE_ATTACHED: ReferenceRecord,
    CONTEXT_REFERENCE_UNLINKED: ContextReferenceUnlinked,
    CONTEXT_CLOSE_REQUESTED: ContextCloseRequested,
    CONTEXT_CLOSED: ContextClosed,
    CONTEXT_REOPENED: ContextReopened,
    CONTEXT_RECLAIM_ARCHIVED: ContextReclaimArchived,
    CONTEXT_WORKSPACE_GRANTED: ContextWorkspaceGranted,
    CONTEXT_WORKSPACE_GRANT_REVOKED: ContextWorkspaceGrantRevoked,
    OBSERVATION_SHOWN: ObservationShownFact,
    RUN_CONTEXT_BUDGET_UNRELIEVABLE: RunContextBudgetUnrelievable,
    RUN_OPENING_BRIEF: RunOpeningBrief,
    STEP_REPORT: StepReport,
    STEP_WRITE_RECEIPT: StepWriteReceipt,
    STEP_CHECK_RECEIPT: StepCheckReceipt,
    SYSCALL_REQUESTED: SyscallRequested,
    SYSCALL_AUTHORIZATION_NOTED: SyscallAuthorizationNoted,
    SYSCALL_QUEUED: SyscallQueued,
    SYSCALL_EXECUTION_STARTED: SyscallExecutionStarted,
    SYSCALL_POSTPONED: SyscallPostponed,
    SYSCALL_SUCCEEDED: SyscallEnded,
    SYSCALL_FAILED: SyscallEnded,
    SYSCALL_OUTCOME_UNKNOWN: SyscallEnded,
    SYSCALL_TIMED_OUT: SyscallEnded,
    SYSCALL_CANCELLED: SyscallEnded,
    HANDLE_READY: HandleReady,
    CONTEXT_RESULT_DELIVERED: ContextResultDelivered,
    WORK_CREATED: WorkCreated,
    WORK_STARTED: WorkStarted,
    WORK_UPDATED: WorkUpdated,
    WORK_COMPLETED: WorkCompleted,
    WORK_CANCELLED: WorkCancelled,
    RESULT_VERSION_PUBLISHED: PublishedResult,
    EVENT_SUBSCRIPTION_REGISTERED: EventSubscriptionRegistered,
    EVENT_SUBSCRIPTION_UPDATED: EventSubscriptionUpdated,
    EVENT_SUBSCRIPTION_CANCELLED: EventSubscriptionCancelled,
    EVENT_SUBSCRIPTION_RESUMED: EventSubscriptionResumed,
    EVENT_FIRED: EventFired,
    EVENT_SOURCE_CONDITION_FAILED: EventSourceConditionFailed,
    EVENT_TIMER_MISSED: EventTimerMissed,
    EVENT_SOURCE_ITEM_REFUSED: SourceItemRefused,
    EVENT_SOURCE_UNAVAILABLE: SourceUnavailable,
    EVENT_SOURCE_RESTORED: SourceRestored,
    CODE_RUN_SUBMITTED: CodeRunSubmitted,
    INFERENCE_ENDED: InferenceEnded,
    INFERENCE_REQUEST_RECORDED: InferenceRequestRecorded,
    INFERENCE_CONTEXT_FULL: InferenceContextFull,
    CODE_RUN_CLAIMED: CodeRunClaim,
    CODE_RUN_STILL_RUNNING: CodeRunStillRunning,
    CODE_RUN_CANCEL_REQUESTED: CodeRunCancelRequested,
    CODE_RUN_SETTLED: CodeRunSettled,
    CODE_RUN_NAMESPACE_OBSERVED: NamespaceChange,
    INFERENCE_PROMPT_RECORDED: InferencePromptRecorded,
    INFERENCE_ADMITTED: InferenceAdmitted,
    INFERENCE_TERMINATED: InferenceTerminated,
    CONTEXT_EDITED: ContextEdited,
    MAINTENANCE_REQUESTED: MaintenanceRequest,
    STEPS_CARRIED: StepsCarried,
    WORK_DELEGATED: WorkDelegated,
    DELEGATION_SETTLED: DelegationSettled,
    DELEGATION_OWNER_LOST: DelegationOwnerLost,
    DELEGATION_OWNER_STOPPED: DelegationOwnerStopped,
    WORK_CANCEL_REQUESTED: WorkCancelRequested,
    WORK_IDLE_REMINDED: WorkIdleReminded,
    INPUT_UNREADABLE: InputUnreadable,
    INPUT_ROUTED: InputRouted,
    SCHEDULE_REGISTERED: ScheduleRegistered,
    SCHEDULE_CANCELLED: ScheduleCancelled,
    SCHEDULE_FIRED: ScheduleFired,
    CONTEXT_CHANGED: ContextChanged,
    CONTEXT_BUILTIN_PLUGINS_UPGRADED: ContextBuiltinPluginsUpgraded,
    CONTEXT_PLUGIN_CONFIGURED: ContextPluginConfigured,
    CONTEXT_PLUGIN_CONFIGURATION_RELEASED: ContextPluginConfigurationReleased,
    CONTEXT_PLUGIN_BOUND: ContextPluginBound,
    CONTEXT_PLUGIN_RELEASED: ContextPluginReleased,
    CONTEXT_PLUGIN_DISABLED: ContextPluginDisabled,
    RUN_SKILL_ACTIVATED: RunSkillActivated,
    RUN_SKILL_DEACTIVATED: RunSkillDeactivated,
    INFERENCE_SKILL_ACTIVATED: InferenceSkillActivated,
    INFERENCE_SKILL_DEACTIVATED: InferenceSkillDeactivated,
    ENDPOINT_REGISTERED: EndpointRegistered,
    ENDPOINT_REMOVED: EndpointRemoved,
    CHANNEL_CREATED: ChannelCreated,
    CHANNEL_RENAMED: ChannelRenamed,
    CHANNEL_CLOSED: ChannelClosed,
    MEMBER_ADDED: MemberAdded,
    MEMBER_REMOVED: MemberRemoved,
    MESSAGE_POSTED: MessagePosted,
    READ_CURSOR_ADVANCED: ReadCursorAdvanced,
    CONTEXT_OPENED: ContextOpened,
    RUN_ADMITTED: RunAdmitted,
}


# Every Message an Agent can be given. A received one reads as a posted one.
AGENT_INPUT_NAMES = frozenset(
    {
        MESSAGE_POSTED,
        *(name for name, fact in CONTEXT_FACTS.items() if issubclass(fact, InputFact)),
    }
)


def context_message_definitions() -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=payload,
            schema_version=context_message_version(name),
            migration_chain=CONTEXT_MESSAGE_MIGRATIONS.get(name),
            reducer=folds_nothing,
        )
        for name, payload in CONTEXT_FACTS.items()
    )


__all__ = ["AGENT_INPUT_NAMES", "CONTEXT_FACTS", "context_message_definitions"]
