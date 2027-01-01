"""What happened in a Context, as a test of a running Host asks for it.

A test reads the objects a Context has: its inferences, its code, its messages,
its calls. How the product stores them is known here alone.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass

from perdura.abi.context import ContextExecutionStatus, ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM, parse_endpoint_id
from perdura.abi.plugin.events import EventSubscriptionOrigin
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.channel_records import (
    ChannelMembership,
    ChannelProjection,
    ChannelReadCursor,
    EndpointProjection,
)
from perdura.kernel.communication.channel_rows import endpoint_row, message_row
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    INFERENCE_CONTEXT_FULL,
    CodeRunClaim,
    CodeRunId,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceAdmission,
    InferenceNote,
    InferencePhase,
    InferenceTurnRecord,
    NamespaceView,
    inference_public_id,
)
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.context_sections import ContextSections
from perdura.kernel.context.delegation_records import Delegation
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.now import context_now
from perdura.kernel.context.open_code import open_code_runs
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.rows import (
    CHANNEL,
    CODE_RUN,
    CODE_RUN_ARCHIVE,
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    CONTEXT_KINDS,
    DELEGATION,
    ENDPOINT,
    EVENT_OCCURRENCE,
    GROUNDED_WRITE_VERSION,
    INFERENCE,
    INPUT,
    MEMBERSHIP,
    MESSAGE,
    NAMESPACE,
    NAMESPACE_VIEW,
    NOTE,
    OPERATION,
    READ_CURSOR,
    RESOURCE,
    RESULT_PUBLICATION,
    RESULT_VERSION,
    SUBSCRIPTION,
    TURN,
    VALUE,
    WORK_ITEM,
    WORK_TERMINAL,
    active_inference,
    addressed_inference,
    context_record,
    latest,
)
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.context.value_index import ContextValue
from perdura.kernel.context.work.publications import (
    PublishedResult,
    ResultPublication,
)
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.delivery.send_rows import open_sends
from perdura.kernel.delivery.sends import Send, send_of
from perdura.kernel.execution.grounded_write_gate import GroundedWriteVersion
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.inbox.claims import find_input, goal_revision, is_opening_input
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.inbox.wake_rows import entry_wakes
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowKind, RowPage, RowStore, StoredRow
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.resource.models import ResourceRecord
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    SubscriptionId,
    WorkItemId,
)
from pydantic import BaseModel

from helpers.context_definitions import context_message_registry


@dataclass(frozen=True, slots=True)
class InferenceReadFacts:
    """How one inference stands, under the address a person sees."""

    inference_id: InferenceAddress
    phase: RunPhase
    admitted_at: OccurredAt
    settled_at: OccurredAt | None
    error: RunFailure | None


def _sound(store: RowStore, kind: str) -> Iterator[StoredRow]:
    """The rows of a kind without those a test damaged."""

    after: int | None = None
    while True:
        try:
            yield from store.select(kind, RowPage(after=after))
            return
        except StoredRowInvalid as damage:
            assert damage.number is not None
            yield from store.select(kind, RowPage(after=after, before=damage.number))
            after = damage.number


@dataclass(frozen=True, slots=True)
class _StoredRows:
    """Every sound row of one store as it was, answering as the store does."""

    held: Mapping[str, tuple[StoredRow, ...]]

    @classmethod
    def of(cls, store: RowStore) -> _StoredRows:
        return cls({kind: tuple(_sound(store, kind)) for kind in store.kinds()})

    def get(self, kind: str, key: str) -> StoredRow | None:
        return next((row for row in self.held.get(kind, ()) if row.key == key), None)

    def named(self, kind: str, keys: Sequence[str]) -> tuple[StoredRow, ...]:
        return tuple(row for key in keys if (row := self.get(kind, key)) is not None)

    def select(self, kind: str, page: RowPage) -> tuple[StoredRow, ...]:
        rows = tuple(
            row
            for row in self.held.get(kind, ())
            if (page.after is None or row.number > page.after)
            and (page.before is None or row.number < page.before)
            and (page.lookup is None or page.lookup in _lookups(row))
            and not any(lookup in _lookups(row) for lookup in page.besides)
        )
        ordered = tuple(reversed(rows)) if page.newest_first else rows
        return ordered[: page.limit]

    def select_kinds(self, kinds: tuple[str, ...]) -> tuple[StoredRow, ...]:
        return tuple(row for kind in kinds for row in self.held.get(kind, ()))

    def kinds(self) -> tuple[str, ...]:
        return tuple(self.held)

    def identities(self, kind: str) -> tuple[str, ...]:
        return tuple(row.key for row in self.held.get(kind, ()))

    def values(self, kind: str, lookup: str) -> tuple[str, ...]:
        return tuple(
            value
            for row in self.held.get(kind, ())
            for name, value in _lookups(row)
            if name == lookup
        )

    def count(self, kind: str, page: RowPage) -> int:
        return len(self.select(kind, page))

    def keys(self, kind: str, lookup: tuple[str, str]) -> tuple[tuple[int, str], ...]:
        return tuple(
            (row.number, row.key) for row in self.select(kind, RowPage(lookup=lookup))
        )

    def lookups(self, kind: str, number: int) -> tuple[tuple[str, str], ...]:
        return tuple(
            lookup
            for row in self.held.get(kind, ())
            if row.number == number
            for lookup in _lookups(row)
        )

    def put(
        self, kind: str, key: str, body: str, lookups: tuple[tuple[str, str], ...]
    ) -> None:
        raise AssertionError("A view of a Context is only read")

    def delete(self, kind: str, key: str) -> None:
        raise AssertionError("A view of a Context is only read")


def _lookups(row: StoredRow) -> tuple[tuple[str, str], ...]:
    kind = CONTEXT_KINDS.named(row.kind)
    return kind.lookup_values(kind.decode(row.key, row.body))


@dataclass(frozen=True, slots=True)
class ContextView:
    """One Context at one position of its log.

    It keeps a copy of every row, so what a test read once does not change.
    """

    position: LogPosition
    _stored: _StoredRows

    @classmethod
    def of(cls, rows: ContextRows) -> ContextView:
        """The question that copies the whole Context."""

        taken: list[_StoredRows] = []

        def copy(store: RowStore) -> RowStore:
            taken.append(_StoredRows.of(store))
            return store

        rows.seen_through(copy)
        (stored,) = taken
        return cls(rows.position, stored)

    def ask[AnswerT](self, question: Callable[[ContextRows], AnswerT]) -> AnswerT:
        """Put a question of the product to the Context as it was then."""

        return question(ContextRows(self._stored, self.position))

    def _all[RowT: BaseModel](self, kind: RowKind[RowT]) -> tuple[RowT, ...]:
        return self.ask(lambda rows: rows.all(kind))

    def _where[RowT: BaseModel](
        self, kind: RowKind[RowT], lookup: str, value: str = "1"
    ) -> tuple[RowT, ...]:
        return self.ask(lambda rows: rows.where(kind, lookup, value))

    def _get[RowT: BaseModel](self, kind: RowKind[RowT], *key: str) -> RowT | None:
        return self.ask(lambda rows: rows.get(kind, *key))

    @property
    def record(self) -> ContextRecord:
        return self.ask(context_record)

    @property
    def workspace_grants(self) -> tuple[AlwaysAllowEntry, ...]:
        return self.ask(context_now).workspace_grants

    @property
    def status(self) -> ContextExecutionStatus:
        return self.ask(context_execution_status)

    # Inferences

    @property
    def inferences(self) -> tuple[InferenceAdmission, ...]:
        """Every inference, in the order it was admitted."""

        return self._all(INFERENCE)

    @property
    def active_inference(self) -> InferenceAdmission | None:
        return self.ask(active_inference)

    def find_inference(self, inference_id: OperationId) -> InferenceAdmission | None:
        return self._get(INFERENCE, str(inference_id))

    def inference_at(
        self, address: InferenceAddress | RunId
    ) -> InferenceAdmission | None:
        """The inference a public address names."""

        return self.ask(lambda rows: addressed_inference(rows, address))

    def inferences_reading(self, input_id: MessageId) -> tuple[InferenceAdmission, ...]:
        return tuple(
            item
            for item in self.inferences
            if input_id in (item.origin.input_message_id, *item.additional_input_ids)
        )

    @property
    def inference_facts(self) -> tuple[InferenceReadFacts, ...]:
        """How each inference stands, under the address a person sees."""

        return tuple(
            sorted(
                (
                    InferenceReadFacts(
                        inference_public_id(item.origin),
                        RunPhase(item.lifecycle.phase.value),
                        item.admitted_at,
                        item.lifecycle.settled_at,
                        item.lifecycle.failure,
                    )
                    for item in self.inferences
                    if item.lifecycle is not None
                ),
                key=lambda fact: fact.admitted_at,
            )
        )

    @property
    def latest_phase(self) -> RunPhase | None:
        """The phase of the latest inference, or None before the first."""

        facts = self.inference_facts
        return facts[-1].phase if facts else None

    def configuration_of(self, inference: InferenceAdmission) -> ResolvedContext:
        return self.ask(
            lambda rows: kept_configuration(rows, inference.configuration_ref)
        )

    @property
    def inference_needing_attention(self) -> InferenceAdmission | None:
        """The failed inference a person is asked to look at, if there is one."""

        latest = next(
            (item for item in reversed(self.inferences) if item.lifecycle is not None),
            None,
        )
        if (
            latest is None
            or latest.lifecycle is None
            or latest.lifecycle.phase is not InferencePhase.FAILED
            or self.record.lifecycle is ContextLifecycle.CLOSED
        ):
            return None
        return latest

    @property
    def notes(self) -> tuple[InferenceNote, ...]:
        return self._all(NOTE)

    @property
    def turns(self) -> tuple[InferenceTurnRecord, ...]:
        return self._all(TURN)

    # Code

    @property
    def code_runs(self) -> tuple[CodeRunRecord, ...]:
        """Every CodeRun, in the order it was submitted."""

        return self._all(CODE_RUN_RECORD)

    @property
    def code_run_ends(self) -> tuple[CodeRunSettlement, ...]:
        """How each CodeRun that ended did so, in that order."""

        return self._all(CODE_RUN_SETTLEMENT)

    @property
    def archived_code_runs(self) -> tuple[ArchivedCodeRun, ...]:
        """The CodeRuns an upgrade kept from a released Run."""

        return self._all(CODE_RUN_ARCHIVE)

    @property
    def open_code_runs(self) -> tuple[CodeRunSubmission, ...]:
        """The CodeRuns that have not ended, started or not."""

        return self.ask(open_code_runs)

    @property
    def running_code(self) -> tuple[CodeRunClaim, ...]:
        return self._all(CODE_RUN_CLAIM)

    @property
    def waiting_code_runs(self) -> tuple[CodeRunSubmission, ...]:
        """The CodeRuns nobody has begun."""

        running = {claim.code_run_id for claim in self.running_code}
        return tuple(
            item for item in self.open_code_runs if item.code_run_id not in running
        )

    def running_code_run(self, claim_id: MessageId) -> CodeRunSubmission | None:
        claim = self._get(CODE_RUN_CLAIM, str(claim_id))
        return None if claim is None else self._get(CODE_RUN, str(claim.code_run_id))

    def code_run(self, code_run_id: CodeRunId) -> CodeRunRecord | None:
        return self._get(CODE_RUN_RECORD, str(code_run_id))

    def code_run_end(self, code_run_id: CodeRunId) -> CodeRunSettlement | None:
        return self._get(CODE_RUN_SETTLEMENT, str(code_run_id))

    def code_runs_of(
        self, address: InferenceAddress | RunId
    ) -> tuple[CodeRunRecord, ...]:
        inference = self.inference_at(address)
        turns = (
            self._where(TURN, "legacy_run", str(address))
            if inference is None
            else self._where(TURN, "inference", str(inference.origin.operation_id))
        )
        return tuple(
            record
            for turn in turns
            if turn.code_run_id is not None
            and (record := self.code_run(turn.code_run_id)) is not None
        )

    @property
    def goal_revision(self) -> int:
        return self.ask(goal_revision)

    @property
    def namespace_view(self) -> NamespaceView | None:
        return self.ask(lambda rows: latest(rows, NAMESPACE_VIEW))

    @property
    def namespace(self) -> NamespaceLineageEntry | None:
        return self._get(NAMESPACE, "singleton")

    # Calls

    @property
    def operations(self) -> tuple[NativeOperationRecord, ...]:
        """Every call, in the order it was requested."""

        return self._all(OPERATION)

    @property
    def open_operations(self) -> tuple[NativeOperationRecord, ...]:
        """The calls that have not ended."""

        return self._where(OPERATION, "open")

    def operation(self, operation_id: OperationId) -> NativeOperationRecord:
        return _required(self.operations, "operation_id", operation_id)

    def find_operation(self, operation_id: OperationId) -> NativeOperationRecord | None:
        return _found(self.operations, "operation_id", operation_id)

    def operations_of(self, claim_id: MessageId) -> tuple[NativeOperationRecord, ...]:
        """The calls one run of code made."""

        return self._where(OPERATION, "claim", str(claim_id))

    @property
    def sends(self) -> tuple[Send, ...]:
        """Every message on its way to an external recipient, or ended there."""

        return tuple(
            send for item in self.operations if (send := send_of(item)) is not None
        )

    @property
    def open_sends(self) -> tuple[Send, ...]:
        """The sends that neither arrived nor were given up."""

        return self.ask(open_sends)

    @property
    def grounded_writes(self) -> tuple[GroundedWriteVersion, ...]:
        return self._all(GROUNDED_WRITE_VERSION)

    # Messages

    @property
    def messages(self) -> tuple[PostedCommunicationMessage, ...]:
        """Every message, in the order it was posted."""

        return self._all(MESSAGE)

    def message(self, message_id: MessageId) -> PostedCommunicationMessage:
        return self.ask(lambda rows: message_row(rows, message_id))

    def has_message(self, message_id: MessageId) -> bool:
        return self._get(MESSAGE, str(message_id)) is not None

    def find_message(self, message_id: MessageId) -> PostedCommunicationMessage | None:
        return _found(self.messages, "message_id", message_id)

    def answer_to(self, message_id: MessageId) -> PostedCommunicationMessage | None:
        """The answer a card has, if a person or an Agent gave one."""

        return self.ask(lambda rows: response_to(rows, message_id))

    @property
    def channels(self) -> tuple[ChannelProjection, ...]:
        return self._all(CHANNEL)

    @property
    def endpoints(self) -> tuple[EndpointProjection, ...]:
        return self._all(ENDPOINT)

    def endpoint(self, endpoint_id: EndpointId) -> EndpointProjection:
        return self.ask(lambda rows: endpoint_row(rows, endpoint_id))

    def dashboard_reader_of(self, channel_id: ChannelId) -> EndpointId | None:
        readers = tuple(
            member.endpoint_id
            for member in self._where(MEMBERSHIP, "channel", str(channel_id))
            if (named := parse_endpoint_id(str(member.endpoint_id))) is not None
            and named.platform == DASHBOARD_PLATFORM
        )
        assert len(readers) <= 1, readers
        return readers[0] if readers else None

    @property
    def request_waiting_on_the_person(self) -> PostedCommunicationMessage | None:
        return next(
            (
                posted
                for posted in self._where(MESSAGE, "request")
                if isinstance(content := posted.content, InteractionRequestContent)
                and content.context_id == self.record.context_id
                # A card that waits for nobody only explains a refusal.
                and not (
                    isinstance(content.request, ApprovalRequest)
                    and not content.request.waits_for_decision
                )
                and self.answer_to(posted.message_id) is None
            ),
            None,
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
        return self._all(MEMBERSHIP)

    @property
    def read_cursors(self) -> tuple[ChannelReadCursor, ...]:
        return self._all(READ_CURSOR)

    @property
    def inputs(self) -> tuple[InboxEntry, ...]:
        """Everything the Context was told, read or not."""

        return self._all(INPUT)

    @property
    def open_inputs(self) -> tuple[InboxEntry, ...]:
        """The inputs whose reader has not ended."""

        return self._where(INPUT, "live")

    def input(self, message_id: MessageId) -> InboxEntry:
        return _required(self.inputs, "message_id", message_id)

    def find_input(self, message_id: MessageId) -> InboxEntry | None:
        return _found(self.inputs, "message_id", message_id)

    def received_as(self, source_message_id: MessageId) -> MessageId | None:
        """The id under which this Context received a Message of another one."""

        received = self._where(INPUT, "source", str(source_message_id))
        return received[-1].message_id if received else None

    def inputs_named(self, name: MessageName) -> tuple[InboxEntry, ...]:
        return tuple(item for item in self.inputs if item.name == name)

    @property
    def ended_input_ids(self) -> tuple[tuple[MessageName, MessageId], ...]:
        """The name and the id of each input whose reader has ended."""

        return tuple((item.name, item.message_id) for item in self.inputs if item.ended)

    def wakes(self, message_id: MessageId) -> bool:
        """Whether this input starts an inference."""

        entry = self.input(message_id)
        definitions = context_message_registry()
        return self.ask(lambda rows: entry_wakes(rows, entry, definitions))

    def goes_on(self) -> bool:
        """Whether an inference reads, or is to start for, work begun before it.

        That is the end of some code, or an inference that ran full, whose work
        goes on after Maintenance.
        """

        active = self.active_inference
        read_by_active = None if active is None else active.origin.input_message_id
        return any(
            entry.name == INFERENCE_CONTEXT_FULL
            or (
                entry.name == CODE_RUN_SETTLED
                and (entry.message_id == read_by_active or self.wakes(entry.message_id))
            )
            for entry in self.open_inputs
        )

    def opened_with(self, message_id: MessageId) -> bool:
        """Whether this message opened the Context."""

        return self.ask(lambda rows: is_opening_input(rows, message_id))

    def input_id(self, message_id: MessageId) -> MessageId:
        """The id an input has here, given the id its message has at the sender."""

        held = self.ask(lambda rows: find_input(rows, message_id))
        return message_id if held is None else held.message_id

    # Work and what it waits for

    @property
    def work_items(self) -> tuple[WorkItemRecord, ...]:
        return self._all(WORK_ITEM)

    def work_item(self, work_item_id: WorkItemId) -> WorkItemRecord:
        return _required(self.work_items, "work_item_id", work_item_id)

    def find_work_item(self, work_item_id: WorkItemId) -> WorkItemRecord | None:
        return _found(self.work_items, "work_item_id", work_item_id)

    @property
    def open_work(self) -> tuple[WorkItemRecord, ...]:
        """The work this Context has not ended."""

        return tuple(
            item
            for item in self._where(WORK_ITEM, "live")
            if item.context_id == self.record.context_id
        )

    def ends_of(self, work_item_id: WorkItemId) -> tuple[WorkTerminal, ...]:
        """Each time this item ended, the first first."""

        return self._where(WORK_TERMINAL, "work_item", str(work_item_id))

    @property
    def delegations(self) -> tuple[Delegation, ...]:
        return self._all(DELEGATION)

    @property
    def results(self) -> tuple[PublishedResult, ...]:
        """Every version of every published result."""

        return tuple(item.version for item in self._all(RESULT_VERSION))

    @property
    def publications(self) -> tuple[ResultPublication, ...]:
        """Each completion of a WorkItem and the results it handed over."""

        return tuple(item.publication for item in self._all(RESULT_PUBLICATION))

    def publications_of(
        self, work_item_id: WorkItemId
    ) -> tuple[ResultPublication, ...]:
        return tuple(
            item.publication
            for item in self._where(RESULT_PUBLICATION, "work_item", str(work_item_id))
        )

    @property
    def subscriptions(self) -> tuple[EventSubscriptionRecord, ...]:
        return self._all(SUBSCRIPTION)

    @property
    def agent_subscriptions(self) -> tuple[EventSubscriptionRecord, ...]:
        return tuple(
            record
            for record in self.subscriptions
            if record.subscription.origin is EventSubscriptionOrigin.AGENT
        )

    def subscription(self, subscription_id: SubscriptionId) -> EventSubscriptionRecord:
        return _known(self._get(SUBSCRIPTION, str(subscription_id)), subscription_id)

    def last_firing(self, subscription_id: SubscriptionId) -> MessageId | None:
        """The latest firing of a subscription that the Agent was told of."""

        return next(
            (
                item.message_id
                for item in reversed(self.inputs_named(EVENT_FIRED))
                if isinstance(item.body, dict)
                and item.body.get("subscription_id") == subscription_id
            ),
            None,
        )

    @property
    def pending_firings(self) -> tuple[EventOccurrence, ...]:
        """The firings whose code has not been submitted yet."""

        return self._where(EVENT_OCCURRENCE, "waits", "1")

    @property
    def waiting_timers(self) -> tuple[EventSubscriptionRecord, ...]:
        """The subscriptions whose timer waits for a time."""

        return tuple(
            record for record in self.subscriptions if record.waits_until is not None
        )

    @property
    def resources(self) -> tuple[ResourceRecord, ...]:
        return self._all(RESOURCE)

    def resource(self, resource_id: ResourceId) -> ResourceRecord:
        return _known(self._get(RESOURCE, str(resource_id)), resource_id)

    @property
    def values(self) -> tuple[ContextValue, ...]:
        """The long texts and Python values the Context keeps."""

        return self._all(VALUE)

    # What the model is shown

    @property
    def sections(self) -> ContextSections:
        return self.ask(read_sections)

    def recorded_text(self) -> str:
        """Everything recorded of the Context, to look for what must not be there."""

        return "\n".join(
            row.body for kind in self._stored.held.values() for row in kind
        )


def _found[ItemT](items: Iterable[ItemT], identity: str, value: str) -> ItemT | None:
    return next((item for item in items if getattr(item, identity) == value), None)


def _required[ItemT](items: Iterable[ItemT], identity: str, value: str) -> ItemT:
    item = _found(items, identity, value)
    if item is None:
        raise LookupError(f"The Context has none with this {identity}: {value}")
    return item


def _known[ItemT](item: ItemT | None, identity: str) -> ItemT:
    if item is None:
        raise LookupError(f"The Context has nothing with this id: {identity}")
    return item


async def view_context(
    contexts: ContextReads, context_id: ContextId | str
) -> ContextView:
    """The Context as its log stands now."""

    return await contexts.read(ContextId(context_id), ContextView.of)


__all__ = ["ContextView", "InferenceReadFacts", "view_context"]
