"""What happened in a Context, as a test of a running Host asks for it.

A test reads the objects a Context has: its inferences, its code, its messages,
its calls. How the product stores them is known here alone.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.communication.attention_queries import pending_owned_interaction
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.communication.queries import (
    channel_dashboard_reader_endpoint,
    interaction_response_for,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    ChannelReadCursor,
    EndpointProjection,
)
from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceAdmission,
    InferenceNote,
    InferenceTurnRecord,
    NamespaceView,
)
from perdura.kernel.context.context_sections import ContextSections
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.pending_firings import PendingEventFiring
from perdura.kernel.context.inference_reading import (
    InferenceReadFacts,
    inference_read_facts,
)
from perdura.kernel.context.models import ContextDefinitionPin, ContextRecord
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.run_attention import inference_needing_attention
from perdura.kernel.context.scheduling.models import ScheduleRecord
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.value_index import ContextValue
from perdura.kernel.context.work.publications import (
    PublishedResult,
    ResultPublication,
)
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.delivery.sends import Send, open_sends, sends
from perdura.kernel.execution.grounded_write_gate import GroundedWriteVersion
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.inbox.inputs import inbox_id, is_opening_input
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.wakes import context_input_wakes
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OperationId,
    ResourceId,
    RunId,
    ScheduleId,
    SubscriptionId,
    WorkItemId,
)

from helpers.context_definitions import context_message_registry


@dataclass(frozen=True, slots=True)
class ContextView:
    """One Context at one position of its log."""

    _state: ContextState

    @property
    def position(self) -> LogPosition:
        return self._state.log_position

    @property
    def record(self) -> ContextRecord:
        return self._state.record

    @property
    def definition_pins(self) -> tuple[ContextDefinitionPin, ...]:
        """The exact Plugin versions the Context has ever used."""

        return self._state.definition_pins

    @property
    def workspace_grants(self) -> tuple[AlwaysAllowEntry, ...]:
        return self._state.workspace_grants

    @property
    def status(self) -> ContextExecutionStatus:
        return context_execution_status(self._state)

    # Inferences

    @property
    def inferences(self) -> tuple[InferenceAdmission, ...]:
        """Every inference, in the order it was admitted."""

        return self._state.code_runs.admissions

    @property
    def active_inference(self) -> InferenceAdmission | None:
        return self._state.code_runs.active_inference()

    def find_inference(self, inference_id: OperationId) -> InferenceAdmission | None:
        return self._state.code_runs.inference_admission(inference_id)

    def inference_at(
        self, address: InferenceAddress | RunId
    ) -> InferenceAdmission | None:
        """The inference a public address names."""

        return self._state.code_runs.inference_for_public_id(address)

    def inferences_reading(self, input_id: MessageId) -> tuple[InferenceAdmission, ...]:
        return self._state.code_runs.admissions_reading(input_id)

    @property
    def inference_facts(self) -> tuple[InferenceReadFacts, ...]:
        """How each inference stands, under the address a person sees."""

        return inference_read_facts(self._state)

    @property
    def latest_phase(self) -> RunPhase | None:
        """The phase of the latest inference, or None before the first."""

        facts = self.inference_facts
        return facts[-1].phase if facts else None

    def configuration_of(self, inference: InferenceAdmission) -> ResolvedContext:
        return self._state.inference_configuration(inference.configuration_ref.sha256)

    @property
    def inference_needing_attention(self) -> InferenceAdmission | None:
        """The failed inference a person is asked to look at, if there is one."""

        return inference_needing_attention(self._state)

    @property
    def notes(self) -> tuple[InferenceNote, ...]:
        return self._state.code_runs.notes

    @property
    def turns(self) -> tuple[InferenceTurnRecord, ...]:
        return self._state.code_runs.turns

    # Code

    @property
    def code_runs(self) -> tuple[CodeRunRecord, ...]:
        """Every CodeRun, in the order it was submitted."""

        return self._state.code_runs.records

    @property
    def code_run_ends(self) -> tuple[CodeRunSettlement, ...]:
        """How each CodeRun that ended did so, in that order."""

        return self._state.code_runs.settled

    @property
    def archived_code_runs(self) -> tuple[ArchivedCodeRun, ...]:
        """The CodeRuns an upgrade kept from a released Run."""

        return self._state.archived_code_runs

    @property
    def open_code_runs(self) -> tuple[CodeRunSubmission, ...]:
        """The CodeRuns that have not ended, started or not."""

        return self._state.code_runs.pending

    @property
    def running_code(self) -> tuple[CodeRunClaim, ...]:
        return self._state.code_runs.running

    @property
    def waiting_code_runs(self) -> tuple[CodeRunSubmission, ...]:
        """The CodeRuns nobody has begun."""

        return self._state.code_runs.unclaimed()

    def running_code_run(self, claim_id: MessageId) -> CodeRunSubmission | None:
        return self._state.code_runs.running_submission(claim_id)

    def code_run(self, code_run_id: CodeRunId) -> CodeRunRecord | None:
        return self._state.code_runs.record(code_run_id)

    def code_run_end(self, code_run_id: CodeRunId) -> CodeRunSettlement | None:
        return self._state.code_runs.settlement(code_run_id)

    def code_runs_of(
        self, address: InferenceAddress | RunId
    ) -> tuple[CodeRunRecord, ...]:
        return self._state.code_runs.records_of(address)

    @property
    def goal_revision(self) -> int:
        return self._state.code_runs.goal_revision.value

    @property
    def namespace_view(self) -> NamespaceView | None:
        return self._state.code_runs.namespace_view

    @property
    def namespace(self) -> NamespaceLineageEntry | None:
        return self._state.namespace_head

    # Calls

    @property
    def operations(self) -> tuple[NativeOperationRecord, ...]:
        """Every call, in the order it was requested."""

        return self._state.operations.operations

    @property
    def recent_operations(self) -> tuple[NativeOperationRecord, ...]:
        """The newest and every open call; an idle Context answers this too."""

        return self._state.current_operations.operations

    @property
    def open_operations(self) -> tuple[NativeOperationRecord, ...]:
        """The calls that have not ended; held even while the history is not."""

        return tuple(item for item in self.recent_operations if item.outcome is None)

    def operation(self, operation_id: OperationId) -> NativeOperationRecord:
        return _required(self.operations, "operation_id", operation_id)

    def find_operation(self, operation_id: OperationId) -> NativeOperationRecord | None:
        return _found(self.operations, "operation_id", operation_id)

    def operations_of(self, claim_id: MessageId) -> tuple[NativeOperationRecord, ...]:
        """The calls one run of code made."""

        made = {
            item.operation_id for item in self._state.operations.of_code_run(claim_id)
        }
        return tuple(item for item in self.operations if item.operation_id in made)

    @property
    def sends(self) -> tuple[Send, ...]:
        """Every message on its way to an external recipient, or ended there."""

        return tuple(sends(self._state.current_operations).values())

    @property
    def open_sends(self) -> tuple[Send, ...]:
        """The sends that neither arrived nor were given up."""

        return open_sends(self._state.current_operations)

    @property
    def grounded_writes(self) -> tuple[GroundedWriteVersion, ...]:
        return self._state.grounded_write_versions

    # Messages

    @property
    def messages(self) -> tuple[PostedCommunicationMessage, ...]:
        """Every message, in the order it was posted."""

        return self._state.communication.all_messages()

    @property
    def recent_messages(self) -> tuple[PostedCommunicationMessage, ...]:
        """The newest messages; an idle Context answers this at any time."""

        return self._state.communication.messages

    def message(self, message_id: MessageId) -> PostedCommunicationMessage:
        return self._state.communication.posted_message(message_id)

    def has_message(self, message_id: MessageId) -> bool:
        return self._state.communication.stores_message(message_id)

    def find_message(self, message_id: MessageId) -> PostedCommunicationMessage | None:
        return _found(self.messages, "message_id", message_id)

    def answer_to(self, message_id: MessageId) -> PostedCommunicationMessage | None:
        """The answer a card has, if a person or an Agent gave one."""

        return interaction_response_for(self._state.communication, message_id)

    @property
    def channels(self) -> tuple[ChannelProjection, ...]:
        return self._state.communication.channels

    @property
    def endpoints(self) -> tuple[EndpointProjection, ...]:
        return self._state.communication.endpoints

    def endpoint(self, endpoint_id: EndpointId) -> EndpointProjection:
        return self._state.communication.endpoint(endpoint_id)

    def dashboard_reader_of(self, channel_id: ChannelId) -> EndpointId | None:
        return channel_dashboard_reader_endpoint(self._state.communication, channel_id)

    @property
    def request_waiting_on_the_person(self) -> PostedCommunicationMessage | None:
        return pending_owned_interaction(
            self._state.communication, self.record.context_id, run_id=None
        )

    @property
    def conversation(self) -> tuple[tuple[object, ...], ...]:
        """All that was said, who may say it and what each has read."""

        return (
            self.messages,
            self.channels,
            self.endpoints,
            self.memberships,
            self.read_cursors,
        )

    @property
    def memberships(self) -> tuple[ChannelMembership, ...]:
        return self._state.communication.memberships

    @property
    def read_cursors(self) -> tuple[ChannelReadCursor, ...]:
        return self._state.communication.channel_read_cursors

    @property
    def inputs(self) -> tuple[InboxEntry, ...]:
        """Everything the Context was told, read or not."""

        return self._state.inbox.all_entries()

    @property
    def open_inputs(self) -> tuple[InboxEntry, ...]:
        """The inputs whose reader has not ended."""

        return self._state.inbox.entries

    def input(self, message_id: MessageId) -> InboxEntry:
        return _required(self.inputs, "message_id", message_id)

    def find_input(self, message_id: MessageId) -> InboxEntry | None:
        return _found(self.inputs, "message_id", message_id)

    def received_as(self, source_message_id: MessageId) -> MessageId | None:
        """The id under which this Context received a Message of another one."""

        return self._state.inbox.received_as(source_message_id)

    def inputs_named(self, name: MessageName) -> tuple[InboxEntry, ...]:
        return tuple(item for item in self.inputs if item.name == name)

    @property
    def ended_input_ids(self) -> tuple[tuple[MessageName, MessageId], ...]:
        """The name and the id of each input whose reader has ended."""

        return tuple(
            (name, message_id)
            for message_id, _, _, name in self._state.inbox.settled_key_set()
        )

    def wakes(self, message_id: MessageId) -> bool:
        """Whether this input starts an inference."""

        return context_input_wakes(self._state, message_id, context_message_registry())

    def opened_with(self, message_id: MessageId) -> bool:
        """Whether this message opened the Context."""

        return is_opening_input(self._state, message_id)

    def input_id(self, message_id: MessageId) -> MessageId:
        """The id an input has here, given the id its message has at the sender."""

        return inbox_id(self._state, message_id)

    # Work and what it waits for

    @property
    def work_items(self) -> tuple[WorkItemRecord, ...]:
        return self._state.work.items

    def work_item(self, work_item_id: WorkItemId) -> WorkItemRecord:
        return _required(self.work_items, "work_item_id", work_item_id)

    def find_work_item(self, work_item_id: WorkItemId) -> WorkItemRecord | None:
        return _found(self.work_items, "work_item_id", work_item_id)

    @property
    def open_work(self) -> tuple[WorkItemRecord, ...]:
        """The work this Context has not ended."""

        return self._state.work.open_items(self.record.context_id)

    @property
    def delegations(self) -> tuple[DelegationRecord, ...]:
        return self._state.delegations

    @property
    def results(self) -> tuple[PublishedResult, ...]:
        """Every version of every published result."""

        return self._state.results.versions

    @property
    def publications(self) -> tuple[ResultPublication, ...]:
        """Each completion of a WorkItem and the results it handed over."""

        return self._state.results.completions

    def publications_of(
        self, work_item_id: WorkItemId
    ) -> tuple[ResultPublication, ...]:
        return self._state.results.work_completions(work_item_id)

    @property
    def subscriptions(self) -> tuple[EventSubscriptionRecord, ...]:
        return self._state.events.subscriptions

    def subscription(self, subscription_id: SubscriptionId) -> EventSubscriptionRecord:
        return self._state.events.require(subscription_id)

    @property
    def pending_firings(self) -> tuple[PendingEventFiring, ...]:
        """The firings that have not reached the model yet."""

        return self._state.pending_event_firings

    @property
    def schedules(self) -> tuple[ScheduleRecord, ...]:
        return self._state.schedules.schedules

    def schedule(self, schedule_id: ScheduleId) -> ScheduleRecord:
        return self._state.schedules.require(schedule_id)

    @property
    def pending_schedules(self) -> tuple[ScheduleRecord, ...]:
        return self._state.schedules.pending()

    @property
    def resources(self) -> tuple[ResourceRecord, ...]:
        return self._state.resources.records

    def resource(self, resource_id: ResourceId) -> ResourceRecord:
        return self._state.resources.require(resource_id)

    @property
    def values(self) -> tuple[ContextValue, ...]:
        """The long texts and Python values the Context keeps."""

        return self._state.value_index.entries

    # What the model is shown

    @property
    def sections(self) -> ContextSections:
        return self._state.context_sections

    def recorded_text(self) -> str:
        """Everything recorded of the Context, to look for what must not be there."""

        return self._state.model_dump_json()


def _found[ItemT](items: Iterable[ItemT], identity: str, value: str) -> ItemT | None:
    return next((item for item in items if getattr(item, identity) == value), None)


def _required[ItemT](items: Iterable[ItemT], identity: str, value: str) -> ItemT:
    item = _found(items, identity, value)
    if item is None:
        raise LookupError(f"The Context has none with this {identity}: {value}")
    return item


class ReadableContexts(Protocol):
    """The Contexts of a running Host."""

    async def snapshot(self, context_id: ContextId) -> ContextState: ...


async def view_context(
    contexts: ReadableContexts, context_id: ContextId | str
) -> ContextView:
    """The Context as its log stands now."""

    return ContextView(await contexts.snapshot(ContextId(context_id)))


__all__ = ["ContextView", "ReadableContexts", "view_context"]
