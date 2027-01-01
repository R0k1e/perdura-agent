"""The Context's objects as rows, and what they are found by.

One object is one row. The lookup `live` holds the rows an owner may still act
on: open Work, an unsettled CodeRun, an input whose consumer has not ended. A
row leaves it by the Command that ends the object and stays in the table, so a
Command reads what is open however long the Context has run. A kind without
that lookup is one whose rows stay few, or one read only by key.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256

from perdura.abi.context import ContextLifecycle
from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.context_resources import ContextResourceGrant
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.operation_names import OperationOperation
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    HostOperationOrigin,
)
from perdura.abi.notice.message import Message, MessageMeta, MessageSource
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.events import EventFunctionAction
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import ObjectPermissionRule, PermissionConfiguration
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelProjection,
    ChannelReadCursor,
    EndpointProjection,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MessageAddressing,
    MessageFigures,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunFigures,
    ArchivedToolCallFigures,
)
from perdura.kernel.context.code_run_state import (
    CodeGoalRevision,
    CodeRunClaim,
    CodeRunFigures,
    CodeRunId,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceAdmission,
    InferenceFigures,
    InferenceNote,
    InferencePhase,
    InferenceTurnRecord,
    NamespaceView,
    ReleasedRunState,
    TurnFigures,
    code_run_source,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.context_sections import (
    ContextSectionsHead,
    StoredContextEntry,
)
from perdura.kernel.context.current_state_records import (
    ContextPluginDisabled,
    ContextReclaimArchive,
    ContextSecretDisabled,
    ContextWorkspaceGrants,
    SourceReaders,
    SourceVersionReader,
)
from perdura.kernel.context.delegation_records import Delegation
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    EventSubscriptionStatus,
    event_action_id,
)
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.source_failure import UnavailableSource
from perdura.kernel.context.interrupted_request import OpenModelRequest
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextMetadata,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.unread_configuration import configuration_digest
from perdura.kernel.context.value_index import (
    ContextValue,
    ResultBodyValue,
    StoredValue,
    message_values,
    value_identity,
)
from perdura.kernel.context.work.operations import changed_work_item
from perdura.kernel.context.work.publications import (
    ResultFigures,
    StoredResultPublication,
    StoredResultVersion,
)
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.delivery.models import DeliveryBreaker
from perdura.kernel.execution.grounded_write_gate import GroundedWriteVersion
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.json_codec import canonical_json, canonical_model_json
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import (
    CONTEXT_ROW_KIND,
    DeclaredKind,
    EndingKind,
    KindTable,
    RecordKind,
    RowKind,
    RowPage,
    RowReader,
    RowStore,
    StoredRow,
    Transaction,
    decode_stored,
    row_key,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    operation_figures,
)
from perdura.kernel.operation.send_lookups import SEND_LOOKUPS
from perdura.kernel.resource.models import ResourceExportHead, ResourceRecord
from perdura.kernel.run.configuration_parts import (
    RunConfigurationPart,
    StoredRunConfiguration,
    stored_configuration_digest,
)
from perdura.primitive.identities import (
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
)
from pydantic import BaseModel


def _only(_row: object) -> tuple[str, ...]:
    return ("singleton",)


def _content(row: BaseModel) -> tuple[str, ...]:
    return (sha256(canonical_model_json(row).encode()).hexdigest(),)


def _text(value: object) -> str | None:
    return None if value is None else str(value)


def _figures(model: type[BaseModel], row: BaseModel) -> str:
    return model.model_validate(row).model_dump_json(exclude_defaults=True)


def _archived_code_run_figures(row: ArchivedCodeRun) -> str:
    return ArchivedCodeRunFigures(
        code_run_id=row.code_run_id,
        execution_ms=row.execution_ms,
        tool_calls=tuple(
            ArchivedToolCallFigures(
                key=call.key,
                name=call.name,
                failed=call.error is not None,
                duration_ms=call.duration_ms,
            )
            for call in row.tool_calls
        ),
    ).model_dump_json(exclude_defaults=True)


def _inference_figures(row: InferenceAdmission) -> str | None:
    if row.name is None and not row.prefix_changed:
        return None
    ended = None if row.lifecycle is None else row.lifecycle.settled_at
    return InferenceFigures(
        prefix_changed=row.prefix_changed,
        inference_id=row.origin.operation_id,
        run_id=row.origin.run_id,
        at=row.admitted_at if ended is None else ended,
        model_id=row.model_id if row.name is None else row.name.model_id,
        usage=None if row.name is None else row.name.usage,
    ).model_dump_json(exclude_defaults=True)


def _message_figures(row: PostedCommunicationMessage) -> str | None:
    """A card, and an answer the Host gave from saved rules, count as neither."""

    answers = isinstance(row.content, InteractionResponseContent)
    if isinstance(row.content, InteractionRequestContent) or (
        isinstance(row.content, InteractionResponseContent)
        and row.content.answered_by_policy
    ):
        return None
    figures = MessageFigures.model_validate(row).model_copy(update={"answers": answers})
    return figures.model_dump_json(exclude_defaults=True)


def _when(holds: bool) -> str | None:
    return "1" if holds else None


def _approval_goal(row: PostedCommunicationMessage) -> str | None:
    """The goal an approval card belongs to; an older goal's card is over."""

    content = row.content
    return (
        str(content.request.goal_epoch)
        if isinstance(content, InteractionRequestContent)
        and isinstance(content.request, ApprovalRequest)
        else None
    )


def _goal_of_noted_cards(row: NativeOperationRecord) -> str | None:
    """The goal of the cards a call noted; few calls ever ask a person."""

    noted = row.authorization
    return None if noted is None else str(noted.goal_epoch)


def _connects_to(row: NativeOperationRecord) -> str | None:
    """The MCP server a call of code connects; the prompt tells how it went."""

    asked = row.request.arguments
    if (
        row.request.name != "mcp.connect"
        or not isinstance(row.origin, CodeRunOperationOrigin)
        or not isinstance(asked, dict)
    ):
        return None
    server = asked.get("connect_id")
    return server if isinstance(server, str) else None


def _sent_message(row: NativeOperationRecord) -> str | None:
    value = None if row.result is None else row.result.value
    named = value.get("message_id") if isinstance(value, dict) else None
    return named if isinstance(named, str) else None


def _operation_read(row: NativeOperationRecord) -> str | None:
    read = row.request.arguments
    if (
        row.request.name != OperationOperation.RESULT_READ.value
        or row.result is None
        or row.result.value is None
        or not isinstance(read, dict)
        or not isinstance(named := read.get("operation_id"), str)
    ):
        return None
    return named


# The call that saves a page's bytes: its file rests on that page.
WEB_DOWNLOAD = "web.download"

CONTEXT = RecordKind(
    CONTEXT_ROW_KIND, (ContextMetadata,), lambda row: (str(row.context_id),)
)
RECLAIM_ARCHIVE = RecordKind("reclaim_archive", (ContextReclaimArchive,), _only)
GOAL_REVISION = RecordKind("goal_revision", (CodeGoalRevision,), _only)

SETTINGS = RecordKind("settings", (ExecutionSettings,), _only)
PLUGIN_BINDING = RecordKind(
    "plugin_binding", (PluginBinding,), lambda row: (str(row.name),)
)
PLUGIN_CONFIGURATION = RecordKind(
    "plugin_configuration",
    (ContextPluginConfiguration,),
    lambda row: (str(row.name),),
)
PLUGIN_DISABLED = RecordKind(
    "plugin_disablement", (ContextPluginDisabled,), lambda row: (str(row.name),)
)
SECRET_BINDING = RecordKind(
    "secret_binding", (InstanceSecretBinding,), lambda row: (str(row.name),)
)
SECRET_DISABLED = RecordKind(
    "secret_disablement", (ContextSecretDisabled,), lambda row: (str(row.name),)
)
PERMISSION_RULE = RecordKind(
    "permission_rule", (ObjectPermissionRule,), lambda row: (row.id,)
)
RESOURCE_GRANT = RecordKind("resource_grant", (ContextResourceGrant,), _content)
WORKSPACE_GRANTS = RecordKind("workspace_grants", (ContextWorkspaceGrants,), _only)

SECTIONS = RecordKind("sections", (ContextSectionsHead,), _only)
SECTION_ENTRY = RecordKind(
    "section_entry",
    (StoredContextEntry,),
    lambda row: (row.entry.id,),
    lookups={"segment": lambda row: row.segment.value},
)

NAMESPACE = RecordKind("namespace", (NamespaceLineageEntry,), _only)
NAMESPACE_VIEW = RecordKind(
    "namespace_view",
    (NamespaceView,),
    lambda row: (row.key,),
    lookups={"claim": lambda row: str(row.claim_id)},
)

ENDPOINT = RecordKind(
    "endpoint", (EndpointProjection,), lambda row: (str(row.endpoint.endpoint_id),)
)
CHANNEL = RecordKind(
    "channel", (ChannelProjection,), lambda row: (str(row.definition.channel_id),)
)
MEMBERSHIP = RecordKind(
    "membership",
    (ChannelMembership,),
    lambda row: (str(row.channel_id), str(row.endpoint_id)),
    lookups={
        "channel": lambda row: str(row.channel_id),
        "endpoint": lambda row: str(row.endpoint_id),
    },
)
READ_CURSOR = RecordKind(
    "read_cursor",
    (ChannelReadCursor,),
    lambda row: (str(row.channel_id), str(row.reader_endpoint_id)),
)
MESSAGE = RecordKind(
    "message",
    (PostedCommunicationMessage,),
    lambda row: (str(row.message_id),),
    lookups={
        "channel": lambda row: str(row.channel_id),
        "sender": lambda row: row_key(row.channel_id, row.sender_endpoint_id),
        "reply_to": lambda row: _text(row.reply_to),
        "figures": _message_figures,
        "attached": lambda row: _when(bool(row.attachments)),
        # A Message that notifies its reader; a card asks instead.
        "alert": lambda row: (
            str(row.channel_id)
            if row.alert and not isinstance(row.content, InteractionRequestContent)
            else None
        ),
        # Who wrote a text to the Agent, not beside the conversation.
        "writer": lambda row: (
            str(row.sender_endpoint_id)
            if row.addressing is MessageAddressing.DIRECTED
            and isinstance(row.content, TextMessageContent)
            else None
        ),
        "request": lambda row: _when(
            isinstance(row.content, InteractionRequestContent)
        ),
        "approval_goal": _approval_goal,
        "waiting_call": lambda row: (
            _text(row.content.in_flight_operation_id)
            if isinstance(row.content, InteractionRequestContent)
            else None
        ),
    },
)

INPUT = RecordKind(
    "input",
    (InboxEntry,),
    lambda row: (str(row.message_id),),
    lookups={
        "live": lambda row: _when(not row.ended),
        # Who took what the Agent has not been told of.
        "untold": lambda row: (
            f"{row.claimed_by.kind.value} {row.claimed_by.consumer_id}"
            if row.untold and row.claimed_by is not None
            else None
        ),
        "unclaimed": lambda row: _when(row.claimed_by is None and not row.ended),
        "claimed_by": lambda row: (
            None if row.claimed_by is None else str(row.claimed_by.consumer_id)
        ),
        "source": lambda row: str(row.source_message_id),
        "channel": lambda row: _text(row.channel_id),
        "name": lambda row: str(row.name),
    },
)

CONFIGURATION = RecordKind[ResolvedContext | StoredRunConfiguration](
    "configuration",
    (ResolvedContext, StoredRunConfiguration),
    lambda row: (
        configuration_digest(row)
        if isinstance(row, ResolvedContext)
        else str(stored_configuration_digest(row)),
    ),
    annotation=ResolvedContext | StoredRunConfiguration,
)
CONFIGURATION_PART = RecordKind(
    "configuration_part", (RunConfigurationPart,), lambda row: (row.sha256,)
)

INFERENCE = EndingKind(
    "inference",
    (InferenceAdmission,),
    lambda row: (str(row.origin.operation_id),),
    lookups={
        "live": lambda row: _when(
            row.lifecycle is not None and row.lifecycle.phase is InferencePhase.QUEUED
        ),
        "phase": lambda row: (
            None if row.lifecycle is None else row.lifecycle.phase.value
        ),
        # When it ended, in digits that sort as the times do.
        "settled": lambda row: (
            None
            if row.lifecycle is None or row.lifecycle.settled_at is None
            else f"{row.lifecycle.settled_at:020.6f}"
        ),
        # The Agent's own turns that have ended; Maintenance is not one.
        "ended_turn": lambda row: _when(
            not row.maintenance
            and row.lifecycle is not None
            and row.lifecycle.settled_at is not None
        ),
        "input": lambda row: _text(row.origin.input_message_id),
        "conversation": lambda row: (
            None
            if row.communication_origin is None
            else str(row.communication_origin.message_id)
        ),
        "continues": lambda row: _text(row.continued_from),
        # The message, event or control that started it.
        "request": lambda row: _text(row.request_message_id),
        "figures": _inference_figures,
        "legacy_run": lambda row: _text(row.origin.run_id),
        "owes_results": lambda row: _when(
            row.at_upgrade in {ReleasedRunState.STOPPED, ReleasedRunState.GOES_ON}
        ),
        "ended_by": lambda row: (
            None if row.lifecycle is None else _text(row.lifecycle.terminal_message_id)
        ),
    },
    unfinished=("live", "1"),
)
NOTE = RecordKind("note", (InferenceNote,), lambda row: (str(row.inference_id),))
TURN = RecordKind(
    "turn",
    (InferenceTurnRecord,),
    lambda row: (str(row.message_id),),
    lookups={
        "inference": lambda row: str(row.inference_id),
        "legacy_run": lambda row: _text(row.run_id),
        "chain": lambda row: _text(row.progress_chain),
        "figures": lambda row: _figures(TurnFigures, row),
    },
)

# What a CodeRun was asked to run, kept after it ended. Its claim is here while
# the code runs. Whether it has settled is what its record says: ask `open_code`.
# Its code is read by `submitted_code.code_of`.
CODE_RUN = RecordKind(
    "code_run", (CodeRunSubmission,), lambda row: (str(row.code_run_id),)
)
CODE_RUN_CLAIM = RecordKind(
    "code_run_claim",
    (CodeRunClaim,),
    lambda row: (str(row.claim_id),),
    lookups={"code_run": lambda row: str(row.code_run_id)},
)
CODE_RUN_SETTLEMENT = RecordKind(
    "code_run_settlement",
    (CodeRunSettlement,),
    lambda row: (str(row.claim.code_run_id),),
    lookups={
        "failed": lambda row: _when(
            row.outcome in {CodeRunOutcome.FAILED, CodeRunOutcome.INTERRUPTED}
        ),
        "chain": lambda row: _text(row.progress_chain),
    },
)
CODE_RUN_RECORD = EndingKind(
    "code_run_record",
    (CodeRunRecord,),
    lambda row: (str(row.code_run_id),),
    lookups={
        "live": lambda row: _when(row.settled_at is None),
        "number": lambda row: str(row.seq),
        "claim": lambda row: _text(row.claim_id),
        "inference": lambda row: _text(row.inference_id),
        # The few of an Inference's CodeRuns that changed a WorkItem.
        "changed_work_in": lambda row: (
            _text(row.inference_id) if row.work_item_ids else None
        ),
        "source": code_run_source,
        "settled": lambda row: _text(row.settled_message_id),
        "figures": lambda row: _figures(CodeRunFigures, row),
    },
    unfinished=("live", "1"),
)
CODE_RUN_ARCHIVE = RecordKind(
    "code_run_archive",
    (ArchivedCodeRun,),
    lambda row: (str(row.code_run_id),),
    lookups={"figures": _archived_code_run_figures},
)

DELIVERY_BREAKER = RecordKind(
    "delivery_breaker", (DeliveryBreaker,), lambda row: (row.provider,)
)
OPERATION = EndingKind(
    "operation",
    (NativeOperationRecord,),
    lambda row: (str(row.operation_id),),
    lookups={
        "open": lambda row: _when(row.outcome is None),
        "claim": lambda row: (
            str(row.origin.claim_message_id)
            if isinstance(row.origin, CodeRunOperationOrigin)
            else None
        ),
        # The Message a call posted, which another Agent's store may keep alone.
        "sent": _sent_message,
        "noted_cards_in": _goal_of_noted_cards,
        "connects_to": _connects_to,
        "host_call": lambda row: (
            str(row.request.name)
            if isinstance(row.origin, HostOperationOrigin)
            else None
        ),
        "changes_work": changed_work_item,
        "figures": operation_figures,
        # The Operation whose result a call read and returned.
        "read_result_of": _operation_read,
        **SEND_LOOKUPS,
    },
    unfinished=("open", "1"),
)

WORK_ITEM = EndingKind(
    "work_item",
    (WorkItemRecord,),
    lambda row: (str(row.work_item_id),),
    lookups={
        "live": lambda row: _when(not row.phase.is_terminal),
        # Results recorded before files had versions of their own.
        "result": lambda row: _when(bool(row.results)),
        # A delegated item that was taken up again and ended once more: created,
        # ended, started, ended. Its delegator may know only the first end.
        "ended_again": lambda row: _when(
            row.phase.is_terminal
            and row.delegation is not None
            and row.delegation.delegator_context_id is not None
            and len(row.clock.events) > 3
        ),
        "request": lambda row: (
            None if row.delegation is None else str(row.delegation.request_message_id)
        ),
    },
    unfinished=("live", "1"),
)
# One row for each time an item ended, found by the fact that ended it.
WORK_TERMINAL = RecordKind(
    "work_terminal",
    (WorkTerminal,),
    lambda row: (str(row.terminal_message_id),),
    lookups={"work_item": lambda row: str(row.work_item_id)},
)
DELEGATION = EndingKind(
    "delegation",
    (Delegation,),
    lambda row: (str(row.delegation_id),),
    lookups={
        "live": lambda row: _when(row.outcome is None),
        "attached": lambda row: _when(
            row.outcome is not None and bool(row.outcome.attachments)
        ),
        "work_item": lambda row: str(row.work_item_id),
        "request": lambda row: str(row.request_message_id),
    },
    unfinished=("live", "1"),
)
RESULT_VERSION = RecordKind(
    "result_version",
    (StoredResultVersion,),
    lambda row: (str(row.version.work_item_id), str(row.version.ref.version_id)),
    lookups={
        "work_item": lambda row: _text(row.version.work_item_id),
        "path": lambda row: row.version.file.path,
        "version": lambda row: str(row.version.ref.version_id),
        "series": lambda row: str(row.version.ref.result_id),
        "current": lambda row: _when(not row.superseded),
        "legacy_run": lambda row: _text(row.version.run_id),
        "figures": lambda row: _figures(ResultFigures, row.version),
    },
)
RESULT_PUBLICATION = RecordKind(
    "result_publication",
    (StoredResultPublication,),
    lambda row: (str(row.publication.work_item_id), str(row.seq)),
    lookups={"work_item": lambda row: _text(row.publication.work_item_id)},
)

SUBSCRIPTION = EndingKind(
    "subscription",
    (EventSubscriptionRecord,),
    lambda row: (str(row.subscription.subscription_id),),
    lookups={
        "live": lambda row: _when(row.status is EventSubscriptionStatus.ACTIVE),
        "paused": lambda row: _when(row.status is EventSubscriptionStatus.PAUSED),
        "source": lambda row: row.subscription.source.kind.value,
        "schedule": lambda row: (
            None if row.waits_until is None else str(row.schedule_id)
        ),
    },
    unfinished=("live", "1"),
)
UNAVAILABLE_SOURCE = RecordKind(
    "unavailable_source", (UnavailableSource,), lambda row: (row.kind.value, row.name)
)
# The function of a subscription, once for each text it ever had.
EVENT_ACTION = RecordKind(
    "event_action",
    (EventFunctionAction,),
    lambda row: (event_action_id(row),),
)
# One row for each firing and each refused arrival, in the order they came.
EVENT_OCCURRENCE = EndingKind(
    "event_occurrence",
    (EventOccurrence,),
    lambda row: (str(row.message_id),),
    lookups={
        "waits": lambda row: _when(row.waits),
        "subscription": lambda row: str(row.subscription_id),
        "code_run": lambda row: None if row.action is None else str(row.code_run_id),
        "file": lambda row: row.file,
        "released_command": lambda row: (
            str(row.subscription_id) if row.command_selected else None
        ),
    },
    unfinished=("waits", "1"),
)
RESOURCE = RecordKind(
    "resource",
    (ResourceRecord,),
    lambda row: (str(row.resource_id),),
)
RESOURCE_EXPORT = RecordKind(
    "resource_export", (ResourceExportHead,), lambda row: (str(row.export_id),)
)
REFERENCE = RecordKind(
    "reference", (ReferenceRecord,), lambda row: (str(row.reference_id),)
)
SOURCE_READERS = RecordKind(
    "source_readers", (SourceReaders,), lambda row: (row.source,)
)
SOURCE_VERSION_READER = RecordKind(
    "source_version_reader",
    (SourceVersionReader,),
    lambda row: (row.source, row.version.kind.value, row.version.value),
)
GROUNDED_WRITE_VERSION = RecordKind(
    "grounded_write_version",
    (GroundedWriteVersion,),
    lambda row: (sha256(canonical_json([row.path, row.sha256]).encode()).hexdigest(),),
)
VALUE = RecordKind[ResultBodyValue | StoredValue](
    "value",
    (ResultBodyValue, StoredValue),
    value_identity,
    annotation=ContextValue,
)

CONTEXT_KINDS = KindTable[DeclaredKind[BaseModel]](
    CONTEXT,
    RECLAIM_ARCHIVE,
    GOAL_REVISION,
    SETTINGS,
    PLUGIN_BINDING,
    PLUGIN_CONFIGURATION,
    PLUGIN_DISABLED,
    SECRET_BINDING,
    SECRET_DISABLED,
    PERMISSION_RULE,
    RESOURCE_GRANT,
    WORKSPACE_GRANTS,
    SECTIONS,
    SECTION_ENTRY,
    NAMESPACE,
    NAMESPACE_VIEW,
    ENDPOINT,
    CHANNEL,
    MEMBERSHIP,
    READ_CURSOR,
    MESSAGE,
    INPUT,
    CONFIGURATION,
    CONFIGURATION_PART,
    INFERENCE,
    NOTE,
    TURN,
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_SETTLEMENT,
    CODE_RUN_RECORD,
    CODE_RUN_ARCHIVE,
    OPERATION,
    DELIVERY_BREAKER,
    WORK_ITEM,
    WORK_TERMINAL,
    DELEGATION,
    RESULT_VERSION,
    RESULT_PUBLICATION,
    SUBSCRIPTION,
    UNAVAILABLE_SOURCE,
    EVENT_ACTION,
    EVENT_OCCURRENCE,
    RESOURCE,
    RESOURCE_EXPORT,
    REFERENCE,
    SOURCE_READERS,
    SOURCE_VERSION_READER,
    GROUNDED_WRITE_VERSION,
    VALUE,
)


CONTEXT_DECLARATION_KINDS = (
    SETTINGS,
    PLUGIN_BINDING,
    PLUGIN_CONFIGURATION,
    PLUGIN_DISABLED,
    SECRET_BINDING,
    SECRET_DISABLED,
    PERMISSION_RULE,
    RESOURCE_GRANT,
)


def singleton[RowT: BaseModel](
    kind: RowKind[RowT], rows: Sequence[StoredRow]
) -> RowT | None:
    for stored in rows:
        if stored.key == "singleton":
            return decode_stored(kind, stored)
    return None


def context_of(rows: RowReader) -> ContextMetadata:
    """The Context itself, which every Command but its creation needs."""

    held = rows.all(CONTEXT)
    if not held:
        raise LookupError("The Context does not exist")
    (context,) = held
    return context


def context_record_from_rows(
    metadata: ContextMetadata, by_kind: Mapping[str, Sequence[StoredRow]]
) -> ContextRecord:
    """Build a ContextRecord from already-read metadata and declaration rows."""

    declarations = ContextDeclarations(
        settings=singleton(SETTINGS, by_kind[SETTINGS.name]) or ExecutionSettings(),
        plugin_bindings=tuple(
            decode_stored(PLUGIN_BINDING, row) for row in by_kind[PLUGIN_BINDING.name]
        ),
        plugin_configurations=tuple(
            decode_stored(PLUGIN_CONFIGURATION, row)
            for row in by_kind[PLUGIN_CONFIGURATION.name]
        ),
        disabled_plugins=tuple(
            decode_stored(PLUGIN_DISABLED, row).name
            for row in by_kind[PLUGIN_DISABLED.name]
        ),
        secret_bindings=tuple(
            decode_stored(SECRET_BINDING, row) for row in by_kind[SECRET_BINDING.name]
        ),
        disabled_secrets=tuple(
            decode_stored(SECRET_DISABLED, row).name
            for row in by_kind[SECRET_DISABLED.name]
        ),
        permissions=PermissionConfiguration(
            rules=tuple(
                decode_stored(PERMISSION_RULE, row)
                for row in by_kind[PERMISSION_RULE.name]
            )
        ),
        resource_grants=tuple(
            decode_stored(RESOURCE_GRANT, row) for row in by_kind[RESOURCE_GRANT.name]
        ),
    )
    fields = {name: getattr(metadata, name) for name in ContextMetadata.model_fields}
    fields["declarations"] = declarations
    return ContextRecord.model_construct(
        metadata.model_fields_set | {"declarations"}, **fields
    )


def context_record(rows: RowReader) -> ContextRecord:
    """The Context with everything it declares, as a lineage names it."""

    by_kind = rows.stored_by_kind(CONTEXT, *CONTEXT_DECLARATION_KINDS)
    held = by_kind[CONTEXT.name]
    if not held:
        raise LookupError("The Context does not exist")
    (context_stored,) = held
    return context_record_from_rows(decode_stored(CONTEXT, context_stored), by_kind)


def active_inference(rows: RowReader) -> InferenceAdmission | None:
    """The one Inference that has not ended, if there is one.

    One whose row is damaged cannot go on: `lost_inferences` has it.
    """

    return next(iter(rows.sound_where(INFERENCE, *INFERENCE.unfinished)), None)


def may_start_inference(rows: RowReader) -> bool:
    """Whether a new Inference may start here if something asks for one."""

    context = context_of(rows)
    return (
        context.lifecycle is ContextLifecycle.OPEN
        and not context.paused
        and not (
            context.creation_requires_activation and context.creation_message_id is None
        )
        and active_inference(rows) is None
    )


def addressed_inference(
    rows: RowReader, address: InferenceAddress | RunId
) -> InferenceAdmission | None:
    """The Inference a public address names, by its own id or its old Run's."""

    native = rows.get(INFERENCE, str(address))
    retained = next(iter(rows.where(INFERENCE, "legacy_run", str(address))), None)
    if native is not None and retained is not None and native != retained:
        raise ValueError("Execution address ambiguously names two Inferences")
    return native or retained


def shown_inference(
    rows: RowReader, address: InferenceAddress | RunId
) -> InferenceAdmission | None:
    """The same for a list, which goes on without one that does not read."""

    try:
        return addressed_inference(rows, address)
    except StoredRowInvalid:
        return None


def last_inference(rows: RowReader) -> InferenceAdmission | None:
    """The Inference admitted last of those that read."""

    page = rows.sound(INFERENCE, RowPage(limit=1, newest_first=True))
    return page[0][1] if page else None


def latest[RowT: BaseModel](rows: RowReader, kind: RowKind[RowT]) -> RowT | None:
    """The row of a kind that was put last."""

    page = rows.page(kind, RowPage(limit=1, newest_first=True))
    return page[0][1] if page else None


def last_ended_turn(rows: RowReader) -> InferenceAdmission | None:
    """The Agent's latest own turn that has ended; Maintenance is not one.

    One Inference is active at a time, so the latest admitted ended latest.
    """

    page = rows.sound(
        INFERENCE, RowPage(lookup=("ended_turn", "1"), limit=1, newest_first=True)
    )
    return page[0][1] if page else None


class ContextTransaction(Transaction):
    """One Command on one Context: its rows, and the facts that say why."""

    kinds = CONTEXT_KINDS
    refusal = ContextCommandRefused

    def __init__(
        self,
        store: RowStore,
        position: LogPosition,
        *,
        open_request: OpenModelRequest | None = None,
    ) -> None:
        super().__init__(store, position)
        # The model request that is running, as the Host saw it when it sent
        # the Command. Ending its Inference records it.
        self.open_request = open_request

    @property
    def context(self) -> ContextMetadata:
        return context_of(self)

    def put(self, *rows: BaseModel) -> None:
        """Store each row, and with a finished read who made it.

        An Operation becomes the last reader of its sources. A CodeRun becomes
        the reader of each version it read when it settles.
        """

        for row in rows:
            if (
                isinstance(row, NativeOperationRecord)
                and row.sources
                and (
                    (held := self.get(OPERATION, str(row.operation_id))) is None
                    or not held.sources
                )
            ):
                self._read_last_by(row)
                self._read_after_settling(row)
            elif (
                isinstance(row, CodeRunSettlement)
                and self.get(CODE_RUN_SETTLEMENT, str(row.claim.code_run_id)) is None
            ):
                for operation in self.where(
                    OPERATION, "claim", str(row.claim.claim_id)
                ):
                    self._read_by_code(operation, row.claim.code_run_id)
            super().put(row)

    def _read_by_code(
        self, operation: NativeOperationRecord, code_run_id: CodeRunId
    ) -> None:
        super().put(
            *(
                SourceVersionReader(
                    source=read.source, version=read.version, code_run_id=code_run_id
                )
                for read in operation.sources
                if read.version is not None
            )
        )

    def _read_after_settling(self, operation: NativeOperationRecord) -> None:
        """A call can end after its code did; code that settled later stays."""

        if not isinstance(operation.origin, CodeRunOperationOrigin):
            return
        claim_id = str(operation.origin.claim_message_id)
        for record in self.where(CODE_RUN_RECORD, "claim", claim_id):
            settled = self._settled_as(record.code_run_id)
            if settled is None:
                return
            for read in operation.sources:
                held = (
                    None
                    if read.version is None
                    else self.get(
                        SOURCE_VERSION_READER,
                        read.source,
                        read.version.kind.value,
                        read.version.value,
                    )
                )
                if held is None or (self._settled_as(held.code_run_id) or 0) < settled:
                    self._read_by_code(
                        operation.model_copy(update={"sources": (read,)}),
                        record.code_run_id,
                    )

    def _settled_as(self, code_run_id: CodeRunId) -> int | None:
        """The place of a CodeRun in the order in which they settled."""

        return self.number(CODE_RUN_SETTLEMENT, str(code_run_id))

    def _read_last_by(self, operation: NativeOperationRecord) -> None:
        for source in {read.source for read in operation.sources}:
            earlier = self.get(SOURCE_READERS, source)
            super().put(
                SourceReaders(
                    source=source,
                    read_by=operation.operation_id,
                    downloaded_by=operation.operation_id
                    if operation.request.name == WEB_DOWNLOAD
                    else None
                    if earlier is None
                    else earlier.downloaded_by,
                )
            )

    def append(self, message: Message) -> LogPosition:
        """Append one fact, and index the bodies it is the first to name."""

        self.index_values(message.data)
        return super().append(message)

    def index_values(self, named: BaseModel) -> None:
        """Index the bodies a fact, or the row it leaves them to, names first."""

        self.put(
            *(
                value
                for value in message_values(named)
                # One body can be named as a text and as a Python value. It
                # stays what it was first, or cleanup would delete it.
                if self.get(VALUE, *VALUE.identity(value)) is None
            )
        )

    def fact(
        self,
        message_id: MessageId,
        name: MessageName,
        data: BaseModel,
        *,
        at: OccurredAt,
        source: MessageSource,
        caused_by: MessageId | None = None,
        reply_to: MessageId | None = None,
    ) -> LogPosition:
        """Append one fact; the position it is committed at."""

        return self.append(
            Message(
                meta=MessageMeta(
                    id=message_id,
                    name=name,
                    source=source,
                    at=at,
                    caused_by=caused_by,
                    reply_to=reply_to,
                ),
                data=data,
            )
        )


__all__ = [
    "CHANNEL",
    "CODE_RUN",
    "CODE_RUN_ARCHIVE",
    "CODE_RUN_CLAIM",
    "CODE_RUN_RECORD",
    "CODE_RUN_SETTLEMENT",
    "CONFIGURATION",
    "CONFIGURATION_PART",
    "CONTEXT",
    "CONTEXT_DECLARATION_KINDS",
    "CONTEXT_KINDS",
    "DELEGATION",
    "DELIVERY_BREAKER",
    "ENDPOINT",
    "EVENT_ACTION",
    "EVENT_OCCURRENCE",
    "GOAL_REVISION",
    "GROUNDED_WRITE_VERSION",
    "INFERENCE",
    "INPUT",
    "MEMBERSHIP",
    "MESSAGE",
    "NAMESPACE",
    "NAMESPACE_VIEW",
    "NOTE",
    "OPERATION",
    "PERMISSION_RULE",
    "PLUGIN_BINDING",
    "PLUGIN_CONFIGURATION",
    "PLUGIN_DISABLED",
    "READ_CURSOR",
    "RECLAIM_ARCHIVE",
    "REFERENCE",
    "RESOURCE",
    "RESOURCE_EXPORT",
    "RESOURCE_GRANT",
    "RESULT_PUBLICATION",
    "RESULT_VERSION",
    "SECRET_BINDING",
    "SECRET_DISABLED",
    "SECTIONS",
    "SECTION_ENTRY",
    "SETTINGS",
    "SOURCE_READERS",
    "SOURCE_VERSION_READER",
    "SUBSCRIPTION",
    "TURN",
    "UNAVAILABLE_SOURCE",
    "VALUE",
    "WORKSPACE_GRANTS",
    "WORK_ITEM",
    "WORK_TERMINAL",
    "ContextTransaction",
    "active_inference",
    "addressed_inference",
    "context_of",
    "context_record",
    "context_record_from_rows",
    "latest",
    "singleton",
]
