"""Context-owned metadata, invocations and bounded submitted-result heads."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Callable, Container, Iterable, Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import Self

from perdura.abi.context_reference import ReferenceRecord
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    CodeOperationOrigin,
    CodeRunOperationOrigin,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.communication.reducer import CommunicationState, message_index
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunSettlement,
    CodeRunState,
    CodeRunStillRunning,
    InferenceContextFull,
)
from perdura.kernel.context.context_sections import ContextSections
from perdura.kernel.context.conversation import (
    ContextConversationInput,
    RunCommunicationOrigin,
)
from perdura.kernel.context.conversation_lineage import ConversationLineage
from perdura.kernel.context.delegation_records import DelegationRecord
from perdura.kernel.context.events.models import (
    EventFired,
    EventState,
    EventSubscriptionRecord,
)
from perdura.kernel.context.events.pending_firings import (
    PendingEventFiring,
    retained_firing,
)
from perdura.kernel.context.events.source_failure import SOURCE_FAILURE_MESSAGE_NAMES
from perdura.kernel.context.held_messages import (
    MessagePinSources,
    counted_messages,
    held_communication,
    message_pins,
)
from perdura.kernel.context.history_not_loaded import ContextHistoryNotLoaded
from perdura.kernel.context.models import ContextDefinitionPin, ContextRecord
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.unread_configuration import (
    StoredRunConfigurationInvalid,
    UnreadRunConfiguration,
    configuration_digest,
)
from perdura.kernel.context.work.publications import ResultStore
from perdura.kernel.context.work.records import WorkItemRecord, WorkState
from perdura.kernel.delivery.messages import (
    DELIVERY_ABANDONED,
    DELIVERY_SUCCEEDED,
    DeliveryAbandoned,
    DeliverySucceeded,
)
from perdura.kernel.delivery.models import DeliveryState
from perdura.kernel.delivery.notice_ownership import admitted_delivery_notice
from perdura.kernel.execution.grounded_write_gate import GroundedWriteVersion
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.execution.operation_history_index import (
    carry_inference_history,
    inference_history,
)
from perdura.kernel.execution.prompt_definition_state import PromptDefinitionState
from perdura.kernel.execution.run_operation_facts import (
    carry_run_operation_facts,
    run_operation_facts,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.messaging.actor_state_planning import KeptRecord
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.operation.result_storage import HistoryBlob
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.kernel.run.inbox_models import RunInboxState
from perdura.kernel.run.maintenance_round import MaintainedContextHistory
from perdura.kernel.run.models import (
    MUTATING_RUN_PHASES,
    SETTLED_RUN_PHASES,
    RunInvocation,
    RunNameEntry,
    RunNameRecord,
    RunRecord,
)
from perdura.kernel.run.progress_history import StepProgressHistory
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.carried_index import remember_carried
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OperationId,
    RunId,
    StepId,
    StepSeq,
    WorkItemId,
)
from perdura.primitive.identity_span import (
    IdentitySpan,
    carried_positions,
    identical_prefix_length,
    identity_span,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


class StoredConfigurations(BaseModel):
    """How the store of a Context holds the configurations its facts name.

    Two states with the same facts are equal however their stores hold them.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # In stored order, so that a later one takes the next place. A Run's former
    # configuration stays here after its Builtins followed a new release.
    records: tuple[ResolvedContext, ...] = ()
    # Those whose long fields, if they are kept apart, are among `parts`.
    digests: frozenset[str] = frozenset()
    parts: tuple[KeptRecord, ...] = ()

    def __eq__(self, other: object) -> bool:
        return isinstance(other, StoredConfigurations)

    def __hash__(self) -> int:
        return hash(StoredConfigurations)


class ContextState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    log_position: LogPosition = LogPosition(0)
    record: ContextRecord
    reclaimed_close_archived: bool = False
    # Sandbox leavings a person granted this Context for the workspace; they
    # hold across Host restarts until the authorization epoch advances or the
    # Context closes.
    workspace_grants: tuple[AlwaysAllowEntry, ...] = ()
    communication: CommunicationState = CommunicationState()
    delivery: DeliveryState = DeliveryState()
    conversation_inputs: tuple[ContextConversationInput, ...] = ()
    runs: tuple[RunRecord, ...] = ()
    # How the store holds them, not a fact of the Context: a dump leaves it out.
    stored_configurations: StoredConfigurations = Field(
        default=StoredConfigurations(), exclude=True
    )
    steps: tuple[StepProjection, ...] = ()
    # The generation this Context's namespace is: the newest one a terminal
    # Step committed, in execution order across its Runs.
    namespace_head: NamespaceLineageEntry | None = None
    conversation: ConversationLineage = ConversationLineage()
    # The name people see for a Run, when one was recorded; display metadata
    # kept out of the Run's execution record.
    run_names: tuple[RunNameEntry, ...] = ()
    inbox: RunInboxState = RunInboxState()
    references: tuple[ReferenceRecord, ...] = ()
    definition_pins: tuple[ContextDefinitionPin, ...] = ()
    code_runs: CodeRunState = CodeRunState()
    maintained_history: MaintainedContextHistory | None = None
    # The editable model context: standing, history and tail lists.
    context_sections: ContextSections = ContextSections()
    events: EventState = EventState()
    pending_event_firings: tuple[PendingEventFiring, ...] = ()
    work: WorkState = WorkState()
    # What this Agent delegated to others and how each delegation ended.
    delegations: tuple[DelegationRecord, ...] = ()
    results: ResultStore = ResultStore()
    schedules: ScheduleState = ScheduleState()
    operations: NativeOperationState = NativeOperationState()
    grounded_write_versions: tuple[GroundedWriteVersion, ...] = ()
    history_blobs: tuple[HistoryBlob, ...] = ()
    step_prompts: StepPromptState = StepPromptState()
    prompt_definitions: PromptDefinitionState = PromptDefinitionState()
    resources: ResourceState = ResourceState(scope=ResourceScope.CONTEXT)

    def delegation(self, delegation_id: MessageId) -> DelegationRecord | None:
        return next(
            (
                record
                for record in self.delegations
                if record.delegation_id == delegation_id
            ),
            None,
        )

    def run_position(self, run_id: RunId) -> int | None:
        return _INDEXES.of(self, lambda: _index(self)).runs.get(run_id)

    def inbox_id(self, input_message_id: MessageId) -> MessageId:
        """The Inbox key of the input a Run answers.

        A message from another Agent's store keeps the id it has there as the
        input; its frame and deliveries have the id it was received under.
        """

        if self.inbox.has_frame(input_message_id):
            return input_message_id
        return next(
            (
                item.message_id
                for item in reversed(self.conversation_inputs)
                if item.source_message_id == input_message_id
            ),
            input_message_id,
        )

    def is_opening_input(self, message_id: MessageId) -> bool:
        """Whether this message opened the Context: its first Run's input.

        The opening has no Inbox frame; the Context's instructions are what
        the first inference answers.
        """

        return not self.inbox.has_frame(message_id) and message_id in {
            self.record.creation_message_id,
            self.record.opened_message_id,
        }

    def run(self, run_id: RunId) -> RunRecord:
        position = self.run_position(run_id)
        if position is None:
            raise ValueError(f"Run is absent: {run_id}")
        return self.runs[position]

    def original_invocation(self, run: RunRecord) -> RunInvocation:
        """The invocation whose input a Run answers: its own, or what it recovers."""

        invocation = run.invocation
        while invocation.recovery_of is not None:
            invocation = self.run(invocation.recovery_of).invocation
        return invocation

    def run_configurations(self) -> tuple[ResolvedContext, ...]:
        """Every configuration a recorded fact of this Context names."""

        named = _INDEXES.of(self, lambda: _index(self)).configurations
        recorded = self.stored_configurations.records
        held = {configuration_digest(item) for item in recorded}
        return (
            *recorded,
            *(
                configuration
                for configuration in named
                if configuration_digest(configuration) not in held
            ),
        )

    def inference_configuration(self, digest: str) -> ResolvedContext:
        """Resolve an admitted configuration by its content identity."""

        by_digest = _CONFIGURATIONS_BY_DIGEST.of(
            self,
            lambda: {
                configuration_digest(configuration): configuration
                for configuration in self.run_configurations()
                if not isinstance(configuration, UnreadRunConfiguration)
            },
        )
        try:
            return by_digest[digest]
        except KeyError as error:
            raise StoredRunConfigurationInvalid(digest) from error

    def with_inference_configuration(
        self, configuration: ResolvedContext
    ) -> ContextState:
        """Keep the content-addressed body an admitted Inference names."""
        digest = configuration_digest(configuration)
        records = self.stored_configurations.records
        if any(
            configuration_digest(item) == digest
            and not isinstance(item, UnreadRunConfiguration)
            for item in records
        ):
            return self
        updated = tuple(
            configuration if configuration_digest(item) == digest else item
            for item in records
        )
        if not any(configuration_digest(item) == digest for item in records):
            updated = (*updated, configuration)
        return self.model_copy(
            update={
                "stored_configurations": self.stored_configurations.model_copy(
                    update={"records": updated}
                )
            }
        )

    def with_read_configuration(self, configuration: ResolvedContext) -> ContextState:
        """The same state, its Runs that name this configuration holding its body."""

        digest = configuration_digest(configuration)
        if not any(
            isinstance(run.configuration, UnreadRunConfiguration)
            and run.configuration.sha256 == digest
            for run in self.runs
        ):
            return self
        return self.model_copy(
            update={
                "runs": tuple(
                    run.model_copy(update={"configuration": configuration})
                    if isinstance(run.configuration, UnreadRunConfiguration)
                    and run.configuration.sha256 == digest
                    else run
                    for run in self.runs
                ),
                # Runs name it in another order now than it was recorded in.
                "stored_configurations": self.stored_configurations.model_copy(
                    update={"records": self.run_configurations()}
                ),
            }
        )

    def with_lost_configuration(self, digest: str) -> ContextState:
        """The same state, its Runs that name this configuration knowing it is lost."""

        return self.model_copy(
            update={
                "runs": tuple(
                    run.model_copy(
                        update={
                            "configuration": UnreadRunConfiguration.named(
                                digest, run.configuration.size, lost=True
                            )
                        }
                    )
                    if isinstance(run.configuration, UnreadRunConfiguration)
                    and run.configuration.sha256 == digest
                    else run
                    for run in self.runs
                )
            }
        )

    def with_run_configurations(
        self, configurations: Mapping[RunId, ResolvedContext]
    ) -> ContextState:
        """Replace some Runs' configurations and keep the ones facts name."""

        recorded = self.run_configurations()
        runs = tuple(
            run
            if (configuration := configurations.get(run.invocation.run_id)) is None
            else run.model_copy(update={"configuration": configuration})
            for run in self.runs
        )
        return self.model_copy(
            update={
                "runs": runs,
                "stored_configurations": self.stored_configurations.model_copy(
                    update={"records": recorded}
                ),
            }
        )

    def prepare_execution_indexes(self) -> None:
        """Build indexes of recovered state before the Context starts accepting commands."""
        self.run_configurations()
        self.work.items_by_id()
        self.inbox.prepare_index()
        self.operations.prepare_index()
        self.step_prompts.prepare_index()
        inference_history(self)
        run_operation_facts(self.operations)

    def run_for_operation(self, operation_id: OperationId) -> RunRecord | None:
        position = _INDEXES.of(self, lambda: _index(self)).run_operations.get(
            operation_id
        )
        return None if position is None else self.runs[position]

    def unsettled_operations(self) -> tuple[OperationRecord, ...]:
        """The Operations without a terminal outcome, in the order they began."""

        operations = self.operations
        return tuple(
            operations.operations[position]
            for position in sorted(
                operations.position(identity)
                for identity in _INDEXES.of(
                    self, lambda: _index(self)
                ).unsettled_operations
            )
        )

    def has_conversation_origin(self, origin: RunCommunicationOrigin) -> bool:
        return origin in _INDEXES.of(self, lambda: _index(self)).run_origins or any(
            item.communication_origin == origin for item in self.code_runs.admissions
        )

    def conversation_origin_run(
        self, origin: RunCommunicationOrigin
    ) -> RunRecord | None:
        """The latest Run admitted to answer this conversation origin."""

        position = _INDEXES.of(self, lambda: _index(self)).run_origins.get(origin)
        return None if position is None else self.runs[position]

    def open_runs(self) -> tuple[RunRecord, ...]:
        index = _INDEXES.of(self, lambda: _index(self))
        return tuple(
            self.runs[position] for position in sorted(index.open_runs.values())
        )

    def conversation_input(
        self, message_id: MessageId
    ) -> ContextConversationInput | None:
        position = _INDEXES.of(self, lambda: _index(self)).conversation_inputs.get(
            message_id
        )
        return None if position is None else self.conversation_inputs[position]

    def pending_assigned_inputs(
        self,
    ) -> tuple[tuple[ContextConversationInput, RunId], ...]:
        """Each conversation input its assigned Run still holds pending, with that Run.

        Read from an index carried through each change, so the answer costs
        the inputs still waiting, not every input or Run the Context had.
        """
        index = _INDEXES.of(self, lambda: _index(self))
        return tuple(
            (self.conversation_inputs[index.conversation_inputs[message_id]], run_id)
            for message_id, run_id in index.pending_assignments.items()
        )

    def with_admitted_run(
        self, run: RunRecord, *, definition_pins: tuple[ContextDefinitionPin, ...]
    ) -> ContextState:
        """Append a typed Run and its pins to the existing ownership graph."""
        if (
            run.invocation.context_id != self.record.context_id
            or self.run_position(run.invocation.run_id) is not None
            or self.run_for_operation(run.invocation.operation_id) is not None
            or run.step_ids
            or (
                run.phase in MUTATING_RUN_PHASES
                and any(
                    other.phase in MUTATING_RUN_PHASES for other in self.open_runs()
                )
            )
        ):
            raise ValueError("Run admission requires a new owned Run with no Steps")
        return self.model_copy(
            update={"runs": (*self.runs, run), "definition_pins": definition_pins}
        )

    def recorded_name(self, run_id: RunId) -> RunNameRecord | None:
        return next(
            (entry.record for entry in self.run_names if entry.run_id == run_id),
            None,
        )

    def find_step(self, step_id: StepId) -> StepProjection | None:
        position = _INDEXES.of(self, lambda: _index(self)).steps.get(step_id)
        return None if position is None else _held_steps(self)[position]

    @property
    def current_steps(self) -> tuple[StepProjection, ...]:
        """The Steps current state keeps when its history is not loaded.

        For every Run: its latest Step, and, unless the Run succeeded, every
        Step after its last completed one, which is where an outstanding
        failure lives. For every open Work item: its latest activity Step.
        In conversation order.
        """
        return _CURRENT.of(self, lambda: _current_history(self)).steps

    @property
    def current_operations(self) -> NativeOperationState:
        """The Operations the current Steps originated, in Step order."""
        return _CURRENT.of(self, lambda: _current_history(self)).operations

    def current_view(self) -> CurrentContextState:
        """This state without its history: what a Context opens with.

        One value per state, so a reader that keys its work on the state it
        read sees the same object every time.
        """
        return _CURRENT_VIEWS.of(self, self._current_view)

    def message_pin_sources(self) -> MessagePinSources:
        """The current partitions that name the Messages a current view holds."""

        return MessagePinSources(
            conversation_inputs=self.conversation_inputs,
            deliveries=self.delivery.deliveries,
            current_operations=self.current_operations.operations,
            permission_rules=self.record.declarations.permissions.rules,
            work_items=self.work.items,
            delegations=self.delegations,
            runs=self.runs,
            admissions=self.code_runs.admissions,
            pending_code_runs=self.code_runs.pending,
            settled_code_runs=self.code_runs.settled,
            read_cursors=self.communication.channel_read_cursors,
            namespace_view=self.code_runs.namespace_view,
            permission_goal_epoch=self.record.permission_goal_epoch,
        )

    def with_read_message(
        self, message: PostedCommunicationMessage, order: int
    ) -> ContextState:
        """The same state, its current view also holding one Message read by id."""

        communication = self.communication.with_read_message(message, order)
        if communication is self.communication:
            return self
        return self.model_copy(update={"communication": communication})

    def selected_view(self) -> ContextState:
        """This state without the Messages read by id after it was selected."""

        communication = self.communication.without_read_messages()
        if communication is self.communication:
            return self
        return self.model_copy(update={"communication": communication})

    def _current_view(self) -> CurrentContextState:
        values = {name: getattr(self, name) for name in type(self).model_fields}
        values.update(
            communication=held_communication(
                self.communication,
                message_pins(self.message_pin_sources()),
                counted_messages(self.code_runs.namespace_view),
                self.record.permission_goal_epoch,
            ),
            steps=self.current_steps,
            operations=self.current_operations,
            step_prompts=StepPromptState(),
            prompt_definitions=PromptDefinitionState(),
            history_blobs=(),
        )
        return CurrentContextState.model_construct(set(values), **values)

    def step(self, step_id: StepId) -> StepProjection:
        step = self.find_step(step_id)
        if step is None:
            raise ValueError(f"Step is absent: {step_id}")
        return step

    def steps_of(self, run_id: RunId) -> tuple[StepProjection, ...]:
        """Read only the exact Step references retained by this Run."""
        return tuple(self.step(step_id) for step_id in self.run(run_id).step_ids)

    def prior_history_steps(
        self,
        *,
        before_seq: StepSeq,
        at_or_above: StepSeq | None = None,
    ) -> tuple[StepProjection, ...]:
        """The conversation's Steps numbered from `at_or_above` up to `before_seq`.

        Every Step of the Context is in the lineage at its own number, whichever
        Run executed it, so this is a slice of the Context's Steps.
        """
        start = 0 if at_or_above is None else max(0, int(at_or_above))
        stop = max(0, int(before_seq))
        return self.steps[start:stop]

    def next_step_seq(self) -> StepSeq:
        return self.conversation.next_step_seq()

    def active_step_ids(self) -> frozenset[StepId]:
        """The Context's Steps that have not yet ended: at most one."""
        active = _INDEXES.of(self, lambda: _index(self)).active_steps
        return frozenset(step_id for steps in active.values() for step_id in steps)

    def has_active_step(self) -> bool:
        """Whether any Step of the Context has not yet ended."""
        return bool(_INDEXES.of(self, lambda: _index(self)).active_steps)

    def step_progress_history(self) -> StepProgressHistory:
        return _INDEXES.of(self, lambda: _index(self)).progress

    def latest_step(self, run_id: RunId) -> StepProjection | None:
        run = self.run(run_id)
        return None if not run.step_ids else self.step(run.step_ids[-1])

    def active_step(self, run_id: RunId) -> StepProjection | None:
        run = self.run(run_id)
        if not run.step_ids:
            return None
        step = self.step(run.step_ids[-1])
        return step if step.terminal is None else None

    def with_step_work(self, step: StepProjection) -> ContextState:
        position = _INDEXES.of(self, lambda: _index(self)).steps.get(step.step_id)
        if position is None:
            raise ValueError("Cannot assign Work to an unadmitted Step")
        return self.model_copy(
            update={
                "steps": (*self.steps[:position], step, *self.steps[position + 1 :])
            }
        )

    def with_execution(
        self, run: RunRecord, step: StepProjection | None = None
    ) -> ContextState:
        position = _INDEXES.of(self, lambda: _index(self)).runs.get(
            run.invocation.run_id
        )
        if position is None:
            raise ValueError("Cannot replace an unadmitted Run")
        runs = (*self.runs[:position], run, *self.runs[position + 1 :])
        steps = self.steps
        if step is not None:
            existing = _INDEXES.of(self, lambda: _index(self)).steps.get(step.step_id)
            steps = (
                (*steps, step)
                if existing is None
                else (*steps[:existing], step, *steps[existing + 1 :])
            )
        return self.model_copy(update={"runs": runs, "steps": steps})

    def model_copy(
        self, *, update: Mapping[str, object] | None = None, deep: bool = False
    ) -> Self:
        copied = super().model_copy(update=update, deep=deep)
        if not deep:
            _carry_execution_index(self, copied)
        return copied

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> ContextState | None:
        """Check ordinary execution deltas; other changes use the full oracle."""
        if not isinstance(previous, cls):
            return None
        admitted = cls.model_construct(set(fields), **fields)
        changed = {
            name
            for name in cls.model_fields
            if getattr(admitted, name) is not getattr(previous, name)
        }
        if changed <= {"log_position", "work", "results", "steps"} and changed & {
            "work",
            "results",
        }:
            step_span = spans.get("steps")
            if step_span is not None:
                if step_span.previous_stop != step_span.resulting_stop:
                    return None
                for position in range(step_span.start, step_span.resulting_stop):
                    before = previous.steps[position]
                    after = admitted.steps[position]
                    if any(
                        getattr(before, field) is not getattr(after, field)
                        for field in StepProjection.model_fields.keys()
                        - {"work_item_ids"}
                    ):
                        return None
                    try:
                        admitted._require_step_work(after)
                    except ValueError:
                        return None
            span = identity_span(previous.work.items, admitted.work.items)
            if span is not None:
                try:
                    admitted._require_owned_work(
                        admitted.work.items[span.start : span.resulting_stop],
                        previous.find_step,
                    )
                except ValueError:
                    # Keep the full validator's structured error on refusal.
                    return None
            _carry_execution_index(previous, admitted)
            return admitted
        if (
            changed <= {"log_position", "record", "definition_pins"}
            and changed & {"record", "definition_pins"}
            and all(
                getattr(admitted.record, name) is getattr(previous.record, name)
                for name in ContextRecord.model_fields.keys()
                - {"declarations", "revision"}
            )
        ):
            if (
                admitted.definition_pins is not previous.definition_pins
                or admitted.record.declarations.plugin_bindings
                is not previous.record.declarations.plugin_bindings
            ):
                try:
                    admitted._require_definition_pins()
                except ValueError:
                    return None
            _carry_execution_index(previous, admitted)
            return admitted
        local = {
            "log_position",
            "runs",
            "steps",
            "operations",
            "step_prompts",
            "prompt_definitions",
            "inbox",
            "conversation",
            "record",
            "namespace_head",
            "history_blobs",
            "work",
            "conversation_inputs",
            "schedules",
            "events",
            # Messages are only appended and delivery records only advance,
            # so what earlier inputs and notices name stays as they were
            # checked; the sections are checked by nothing outside them.
            "communication",
            "delivery",
            "context_sections",
        }
        if "communication" in changed and not _communication_appended(
            previous, admitted
        ):
            return None
        if "record" in changed and any(
            getattr(admitted.record, name) is not getattr(previous.record, name)
            for name in ContextRecord.model_fields.keys()
            - {
                "paused",
                "permission_goal_epoch",
                "refusals_ended_at",
                "revision",
                "declarations",
            }
        ):
            return None
        if (
            admitted.record.declarations.plugin_bindings
            is not previous.record.declarations.plugin_bindings
        ):
            return None
        run_span = spans.get("runs")
        run_count = len(previous.runs)
        added_runs = admitted.runs[run_count:]
        if (
            changed - (local | {"definition_pins"})
            or len(admitted.runs) < run_count
            or len(admitted.steps) < len(previous.steps)
            or ("definition_pins" in changed and not added_runs)
        ):
            return None
        event_span = identity_span(
            previous.events.subscriptions, admitted.events.subscriptions
        )
        registered = _registered_subscriptions(
            previous.events.subscriptions, admitted.events.subscriptions, event_span
        )
        if registered is None:
            # Only new subscriptions joining between unchanged ones are
            # admitted here; any other change in length is validated whole.
            return None
        if registered:
            event_span = None
        if event_span is not None and (
            event_span.previous_stop != event_span.resulting_stop
            or any(
                before.subscription != after.subscription
                or before.registered_message_id != after.registered_message_id
                for before, after in zip(
                    previous.events.subscriptions[
                        event_span.start : event_span.previous_stop
                    ],
                    admitted.events.subscriptions[
                        event_span.start : event_span.resulting_stop
                    ],
                    strict=True,
                )
            )
        ):
            # Replacing a subscription can invalidate retained event inputs and
            # belongs to full validation. Updating its execution facts cannot.
            return None
        if added_runs:
            if run_span is None or not run_span.appends_only:
                return None
            if admitted.definition_pins is not previous.definition_pins and (
                admitted.definition_pins[: len(previous.definition_pins)]
                != previous.definition_pins
                or len(set(admitted.definition_pins)) != len(admitted.definition_pins)
            ):
                return None
            if any(
                ContextDefinitionPin.from_binding(plugin.binding)
                not in admitted.definition_pins
                for run in added_runs
                for plugin in run.configuration.plugins
                if plugin.binding is not None
            ):
                raise ValueError(
                    "Context Plugin bindings require retained admitted definition pins"
                )
        step_span = spans.get("steps")
        changed_runs = (
            ()
            if run_span is None
            else admitted.runs[run_span.start : run_span.resulting_stop]
        )
        if run_span is not None:
            for position in range(run_span.start, run_span.previous_stop):
                old, new = previous.runs[position], admitted.runs[position]
                if (
                    old.invocation != new.invocation
                    or old.configuration != new.configuration
                    or old.driver != new.driver
                    or old.responsible_endpoint_id != new.responsible_endpoint_id
                    or new.step_ids[: len(old.step_ids)] != old.step_ids
                ):
                    return None
        changed_steps = (
            ()
            if step_span is None
            else admitted.steps[step_span.start : step_span.resulting_stop]
        )
        if step_span is not None:
            for position in range(
                step_span.start, min(step_span.previous_stop, step_span.resulting_stop)
            ):
                old, new = previous.steps[position], admitted.steps[position]
                if (old.step_id, old.run_id, old.seq) != (
                    new.step_id,
                    new.run_id,
                    new.seq,
                ):
                    return None
        try:
            for step in changed_steps:
                admitted._require_step_work(step)
        except ValueError:
            return None
        if len(admitted.operations.operations) < len(previous.operations.operations):
            return None
        operation_span = identity_span(
            previous.operations.operations, admitted.operations.operations
        )
        if operation_span is not None:
            for position in range(
                operation_span.start,
                min(operation_span.previous_stop, operation_span.resulting_stop),
            ):
                old, new = (
                    previous.operations.operations[position],
                    admitted.operations.operations[position],
                )
                if (old.operation_id, old.context_id, old.run_id, old.origin) != (
                    new.operation_id,
                    new.context_id,
                    new.run_id,
                    new.origin,
                ):
                    return None
        frame_span = identity_span(previous.inbox.frames, admitted.inbox.frames)
        if frame_span is not None and not frame_span.appends_only:
            return None
        delivery_span = identity_span(
            previous.inbox.deliveries, admitted.inbox.deliveries
        )
        # A shrunk inbox released deliveries and moved the rest up; each
        # delivery in its span is checked again below.
        if delivery_span is not None and len(admitted.inbox.deliveries) >= len(
            previous.inbox.deliveries
        ):
            for position in range(
                delivery_span.start,
                min(delivery_span.previous_stop, delivery_span.resulting_stop),
            ):
                old, new = (
                    previous.inbox.deliveries[position],
                    admitted.inbox.deliveries[position],
                )
                # A delivery handed to another Run keeps its Message and its
                # place; the Run it names is checked below like any arrival.
                if old.message_id != new.message_id:
                    return None
        index = _carry_execution_index(previous, admitted)
        if index is None:
            return None
        context_id = admitted.record.context_id
        for record in registered:
            if record.subscription.owner_context_id != context_id:
                raise ValueError(
                    "Event subscriptions must belong to their owning Context"
                )
            registrar = record.subscription.registered_by_run_id
            if registrar is not None and registrar not in index.runs:
                raise ValueError("Event registrar must name an actual Context Run")
        if (
            admitted.namespace_head is not previous.namespace_head
            and admitted.namespace_head is not None
        ):
            _require_namespace_producer(
                admitted.find_step, admitted.code_runs, admitted.namespace_head
            )
        work_span = identity_span(previous.work.items, admitted.work.items)
        if work_span is not None:
            if work_span.previous_stop > work_span.resulting_stop:
                return None
            admitted._require_owned_work(
                admitted.work.items[work_span.start : work_span.resulting_stop],
                admitted.find_step,
            )
        if sum(run.phase in MUTATING_RUN_PHASES for run in admitted.open_runs()) > 1:
            raise ValueError("Context admits at most one mutating Run")
        if any(run.invocation.context_id != context_id for run in added_runs):
            raise ValueError("Context Run belongs to another Context")
        for step in changed_steps:
            if step.context_id != context_id or step.run_id not in index.runs:
                raise ValueError("Step ownership and order must match its Run")
            if (
                int(step.seq) >= len(admitted.steps)
                or admitted.steps[int(step.seq)].step_id != step.step_id
            ):
                raise ValueError("Context Steps must be numbered in conversation order")
        added_references: list[StepId] = []
        for run in changed_runs:
            former = previous.run_position(run.invocation.run_id)
            start = 0 if former is None else len(previous.runs[former].step_ids)
            appended = tuple(admitted.step(step_id) for step_id in run.step_ids[start:])
            added_references.extend(step.step_id for step in appended)
            if (
                any(step.run_id != run.invocation.run_id for step in appended)
                or any(left.seq >= right.seq for left, right in pairwise(appended))
                or (
                    start
                    and appended
                    and admitted.step(run.step_ids[start - 1]).seq >= appended[0].seq
                )
            ):
                raise ValueError("Step ownership and order must match its Run")
        added_steps = admitted.steps[len(previous.steps) :]
        if len(added_references) != len(added_steps) or set(added_references) != {
            step.step_id for step in added_steps
        }:
            raise ValueError(
                "Run Step references must cover each Context Step exactly once"
            )
        if sum(len(steps) for steps in index.active_steps.values()) > 1:
            raise ValueError("A Context admits at most one active Step")
        if admitted.conversation is not previous.conversation or len(
            admitted.steps
        ) != len(previous.steps):
            _require_conversation_head(admitted)
        affected = {run.invocation.run_id for run in changed_runs} | {
            step.run_id for step in changed_steps
        }
        for run_id in affected:
            run = admitted.run(run_id)
            active = tuple(
                admitted.step(step_id)
                for step_id in index.active_steps.get(run_id, frozenset())
            )
            if active and (
                run.phase
                not in {RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING}
                or any(step.attempt != run.attempt for step in active)
            ):
                raise ValueError("An active Step requires its exact running attempt")
            if len(active) > 1:
                raise ValueError("Run admits at most one active Step")
        if admitted.conversation is not previous.conversation or changed_steps:
            _require_code_history(
                admitted,
                previous=previous.conversation,
                changed_steps=changed_steps,
            )
        if operation_span is not None:
            for operation in admitted.operations.operations[
                operation_span.start : operation_span.resulting_stop
            ]:
                _require_operation_owner(admitted, operation, index.runs)
        changed_deliveries = (
            ()
            if delivery_span is None
            else admitted.inbox.deliveries[
                delivery_span.start : delivery_span.resulting_stop
            ]
        )
        for delivery in changed_deliveries:
            if delivery.run_id not in index.runs:
                raise ValueError("Inbox delivery belongs to an absent Context Run")
            if delivery.reserved_by_step_id is not None:
                step = admitted.find_step(delivery.reserved_by_step_id)
                if step is None or step.run_id != delivery.run_id:
                    raise ValueError(
                        "Reserved inbox delivery must name its actual Run Step"
                    )
        input_span = spans.get("conversation_inputs")
        if input_span is not None:
            if len(admitted.conversation_inputs) < len(previous.conversation_inputs):
                return None
            for position in range(input_span.start, input_span.resulting_stop):
                item = admitted.conversation_inputs[position]
                if (
                    position < input_span.previous_stop
                    and item.message_id
                    != previous.conversation_inputs[position].message_id
                ):
                    return None
                if index.conversation_inputs.get(item.message_id) != position:
                    raise ValueError("Conversation input identities must be unique")
                admitted._require_conversation_input(item, index.runs)
        if frame_span is not None:
            delivered = {entry.message_id for entry in changed_deliveries}
            if any(
                frame.message_id not in delivered
                and frame.message_id not in index.conversation_inputs
                for frame in admitted.inbox.frames[
                    frame_span.start : frame_span.resulting_stop
                ]
            ):
                raise ValueError(
                    "Inbox frames require a delivery or durable pending input"
                )
        carry_run_operation_facts(previous.operations, admitted.operations)
        prompt_span = identity_span(
            previous.step_prompts.records, admitted.step_prompts.records
        )
        if prompt_span is None or prompt_span.appends_only:
            carry_inference_history(previous, admitted)
        return admitted

    @model_validator(mode="after")
    def _require_owned_partitions(self) -> Self:
        return self._validate_owned_partitions()

    def _validate_owned_partitions(self) -> Self:
        known_runs = self._require_current_partitions()
        self._require_history(known_runs)
        return self

    def _require_current_partitions(self) -> frozenset[RunId]:
        """Check what current state holds besides Steps and Operations."""
        context_id = self.record.context_id
        self._require_definition_pins()
        if self.resources.scope is not ResourceScope.CONTEXT:
            raise ValueError("Context resource partition requires Context scope")
        self._require_responsible_endpoint()
        if any(ref.owner_context_id != context_id for ref in self.references):
            raise ValueError("Context reference belongs to another Context")
        reference_ids = tuple(ref.reference_id for ref in self.references)
        if len(reference_ids) != len(frozenset(reference_ids)):
            raise ValueError("Context reference identities must be unique")
        if any(run.invocation.context_id != context_id for run in self.runs):
            raise ValueError("Context Run belongs to another Context")
        identities = tuple(run.invocation.run_id for run in self.runs)
        operations = tuple(run.invocation.operation_id for run in self.runs)
        if len(identities) != len(frozenset(identities)):
            raise ValueError("Context Run identities must be unique")
        if len(operations) != len(frozenset(operations)):
            raise ValueError("Context invocation operation identities must be unique")
        if sum(run.phase in MUTATING_RUN_PHASES for run in self.runs) > 1:
            raise ValueError("Context admits at most one mutating Run")
        if any(
            item.subscription.owner_context_id != context_id
            for item in self.events.subscriptions
        ):
            raise ValueError("Event subscriptions must belong to their owning Context")
        firing_positions = tuple(item.position for item in self.pending_event_firings)
        if (
            firing_positions != tuple(sorted(set(firing_positions)))
            or any(
                item.position > self.log_position for item in self.pending_event_firings
            )
            or len({item.message_id for item in self.pending_event_firings})
            != len(self.pending_event_firings)
            or any(
                not retained_firing(self, item) for item in self.pending_event_firings
            )
        ):
            raise ValueError(
                "Pending event firings require ordered, eligible owned occurrences"
            )
        known_runs = frozenset(identities)
        named = tuple(entry.run_id for entry in self.run_names)
        if len(named) != len(set(named)) or not set(named) <= known_runs:
            raise ValueError("A recorded Run name belongs to one known Run")
        input_ids = tuple(item.message_id for item in self.conversation_inputs)
        if len(input_ids) != len(set(input_ids)):
            raise ValueError("Conversation input identities must be unique")
        frame_ids = {frame.message_id for frame in self.inbox.frames}
        referenced_frames = {entry.message_id for entry in self.inbox.deliveries} | set(
            input_ids
        )
        if frame_ids != referenced_frames:
            raise ValueError("Inbox frames require a delivery or durable pending input")
        for delivery in self.inbox.deliveries:
            if delivery.run_id not in known_runs:
                raise ValueError("Inbox delivery belongs to an absent Context Run")
        if any(
            item.subscription.registered_by_run_id is not None
            and item.subscription.registered_by_run_id not in known_runs
            for item in self.events.subscriptions
        ):
            raise ValueError("Event registrar must name an actual Context Run")
        return known_runs

    def _require_history(self, known_runs: frozenset[RunId]) -> None:
        """Check every Step and Operation against what refers to them."""
        context_id = self.record.context_id
        indexed_steps = {step.step_id: step for step in self.steps}
        if len(indexed_steps) != len(self.steps):
            raise ValueError("Context Step identities must be unique")
        referenced = tuple(step_id for run in self.runs for step_id in run.step_ids)
        if len(set(referenced)) != len(referenced) or set(referenced) != set(
            indexed_steps
        ):
            raise ValueError(
                "Run Step references must cover each Context Step exactly once"
            )
        if self.namespace_head is not None:
            _require_namespace_producer(
                indexed_steps.get, self.code_runs, self.namespace_head
            )
        for item in self.conversation_inputs:
            self._require_conversation_input(item, known_runs)
        for delivery in self.inbox.deliveries:
            if delivery.reserved_by_step_id is not None:
                reserved = indexed_steps.get(delivery.reserved_by_step_id)
                if reserved is None or reserved.run_id != delivery.run_id:
                    raise ValueError(
                        "Reserved inbox delivery must name its actual Run Step"
                    )
        for operation in self.operations.operations:
            _require_operation_owner(self, operation, known_runs)
        self._require_owned_work(self.work.items, indexed_steps.get)
        for step in self.steps:
            self._require_step_work(step)
        if any(int(step.seq) != position for position, step in enumerate(self.steps)):
            raise ValueError("Context Steps must be numbered in conversation order")
        _require_conversation_head(self)
        _require_code_history(self)
        if sum(step.terminal is None for step in self.steps) > 1:
            raise ValueError("A Context admits at most one active Step")
        for run in self.runs:
            numbers: list[int] = []
            for step_id in run.step_ids:
                step = indexed_steps[step_id]
                if (
                    step.context_id != context_id
                    or step.run_id != run.invocation.run_id
                ):
                    raise ValueError("Step ownership and order must match its Run")
                numbers.append(int(step.seq))
            if numbers != sorted(numbers):
                raise ValueError("A Run's Steps must follow the conversation order")
            active_steps = tuple(
                indexed_steps[step_id]
                for step_id in run.step_ids
                if indexed_steps[step_id].terminal is None
            )
            if active_steps and (
                run.phase
                not in {RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING}
                or any(step.attempt != run.attempt for step in active_steps)
            ):
                raise ValueError("An active Step requires its exact running attempt")

    def _require_conversation_input(
        self, item: ContextConversationInput, known_runs: Container[RunId]
    ) -> None:
        frame = self.inbox.frame(item.message_id)
        posted = message_by_id(self.communication, item.source_message_id)
        if item.source_context_id != self.record.context_id:
            if (
                frame.meta.name != parse_message_name("context.message_received")
                or not isinstance(frame.payload, dict)
                or (
                    frame.payload.get("source_context_id"),
                    frame.payload.get("source_message_id"),
                )
                != (item.source_context_id, item.source_message_id)
            ):
                raise ValueError(
                    "Foreign input requires its exact derived source reference"
                )
        elif item.source_message_id != item.message_id:
            raise ValueError("Local input requires its canonical Message identity")
        if item.channel_id is None:
            if frame.meta.name in SOURCE_FAILURE_MESSAGE_NAMES:
                if not isinstance(frame.payload, dict) or frame.payload.get(
                    "owner_context_id"
                ) != str(self.record.context_id):
                    raise ValueError(
                        "Source input requires the source fact of its own Context"
                    )
            elif frame.meta.name == CODE_RUN_SETTLED:
                settled = CodeRunSettlement.model_validate(frame.payload)
                # Current state keeps a settlement without its file facts.
                if (
                    not settled.wakes
                    or settled.claim.context_id != self.record.context_id
                    or settled.current_projection() not in self.code_runs.settled
                ):
                    raise ValueError(
                        "Code outcome input requires its owning settlement"
                    )
            elif frame.meta.name == CODE_RUN_STILL_RUNNING:
                reminder = CodeRunStillRunning.model_validate(frame.payload)
                if reminder.context_id != self.record.context_id:
                    raise ValueError("Code reminder input requires its owning Context")
            elif frame.meta.name == INFERENCE_CONTEXT_FULL:
                full = InferenceContextFull.model_validate(frame.payload)
                if full.context_id != self.record.context_id:
                    raise ValueError("Full inference input requires its owning Context")
            elif frame.meta.name == parse_message_name("event.timer_missed"):
                if not isinstance(frame.payload, dict) or frame.payload.get(
                    "owner_context_id"
                ) != str(self.record.context_id):
                    raise ValueError(
                        "Missed timer input requires its owning Context's fact"
                    )
            elif frame.meta.name == parse_message_name("context.metadata_changed"):
                # The creator's revision of this Context's own instructions.
                if (
                    not isinstance(frame.payload, dict)
                    or frame.payload.get("context_id") != str(self.record.context_id)
                    or frame.payload.get("previous_instructions") is None
                ):
                    raise ValueError(
                        "Instructions input requires its own Context's revision"
                    )
            elif frame.meta.name in CALL_END_MESSAGE_NAMES:
                # The end of a call whose code no longer awaited it.
                if not isinstance(frame.payload, dict):
                    raise ValueError("Call input requires the end of its own call")
            elif frame.meta.name in {DELIVERY_SUCCEEDED, DELIVERY_ABANDONED}:
                payload_type = (
                    DeliverySucceeded
                    if frame.meta.name == DELIVERY_SUCCEEDED
                    else DeliveryAbandoned
                )
                if not admitted_delivery_notice(
                    self, payload_type.model_validate(frame.payload)
                ):
                    raise ValueError(
                        "Delivery input requires its sender's own terminal send"
                    )
            elif frame.meta.name in _DELEGATION_INPUT_NAMES:
                # A delegation's result, recorded by the delegator, and a
                # request to stop delegated work, recorded by its owner.
                if not isinstance(frame.payload, dict):
                    raise ValueError("Delegation input requires its own fact")
            elif frame.meta.name != parse_message_name("event.fired"):
                raise ValueError(
                    "Non-channel input requires its canonical event firing"
                )
            else:
                fired = EventFired.model_validate(frame.payload)
                if (
                    fired.action is not None
                    or self.events.require(
                        fired.subscription_id
                    ).subscription.owner_context_id
                    != self.record.context_id
                ):
                    raise ValueError(
                        "Event input requires its owning Context's subscription "
                        "without an action"
                    )
        elif posted is None or posted.channel_id != item.channel_id:
            raise ValueError(
                "Conversation input requires its exact canonical Channel message"
            )
        if item.assigned_run_id is not None and item.assigned_run_id not in known_runs:
            raise ValueError("Conversation input names an absent Run")

    def _require_responsible_endpoint(self) -> None:
        responsible_id = self.record.responsible_endpoint_id
        if responsible_id is not None:
            endpoint = self.communication.endpoint(responsible_id).endpoint
            if (
                not isinstance(endpoint.descriptor, ContextEndpointDescriptor)
                or endpoint.descriptor.context_id != self.record.context_id
            ):
                raise ValueError("Responsible endpoint must belong to its Context")

    def _require_definition_pins(self) -> None:
        pins = set(self.definition_pins)
        if len(pins) != len(self.definition_pins):
            raise ValueError("Context definition pins must be unique")
        # Most Runs share a configuration, and configurations share bindings.
        configurations = {id(run.configuration): run.configuration for run in self.runs}
        required_bindings = {
            *self.record.declarations.plugin_bindings,
            *(
                item.binding
                for configuration in configurations.values()
                # Those of an unread one were checked when its Run was admitted.
                if not isinstance(configuration, UnreadRunConfiguration)
                for item in configuration.plugins
                if item.binding is not None
            ),
        }
        if any(
            ContextDefinitionPin.from_binding(binding) not in pins
            for binding in required_bindings
        ):
            raise ValueError(
                "Context Plugin bindings require retained admitted definition pins"
            )

    def _require_step_work(self, step: StepProjection) -> None:
        if any(
            self.work.get(work_item_id) is None for work_item_id in step.work_item_ids
        ):
            raise ValueError("Step scope must name Work owned by its Context")

    def _require_owned_work(
        self,
        items: tuple[WorkItemRecord, ...],
        find_step: Callable[[StepId], StepProjection | None],
    ) -> None:
        for item in items:
            if item.context_id != self.record.context_id:
                raise ValueError("WorkItems must belong to their owning Context")
            if (item.created_by_run_id is None) != (item.created_from_step_id is None):
                raise ValueError("Work creation provenance requires both Run and Step")
            if item.created_from_step_id is not None:
                created = find_step(item.created_from_step_id)
                if created is None or created.run_id != item.created_by_run_id:
                    raise ValueError("Work creation must name its actual Run and Step")
            if any(find_step(step_id) is None for step_id in item.activity_step_ids):
                raise ValueError("Work activity must reference committed Context Steps")


@dataclass(frozen=True)
class _ExecutionIndex:
    runs: Mapping[RunId, int]
    run_operations: Mapping[OperationId, int]
    run_origins: Mapping[RunCommunicationOrigin, int]
    open_runs: Mapping[RunId, int]
    conversation_inputs: Mapping[MessageId, int]
    # Each conversation input whose assigned Run still holds it pending.
    pending_assignments: Mapping[MessageId, RunId]
    configurations: tuple[ResolvedContext, ...]
    steps: Mapping[StepId, int]
    active_steps: Mapping[RunId, frozenset[StepId]]
    progress: StepProgressHistory
    # Operations still open or without an outcome: current state keeps them.
    unsettled_operations: frozenset[OperationId]
    # The first and latest Step positions scoped to each Work item.
    work_scope_bounds: Mapping[WorkItemId, tuple[int, int]]


def _require_namespace_producer(
    find_step: Callable[[StepId], StepProjection | None],
    code_runs: CodeRunState,
    entry: NamespaceLineageEntry,
) -> None:
    if entry.code_run_claim_id is not None:
        if any(
            settlement.claim.claim_id == entry.code_run_claim_id
            and settlement.namespace_commit is not None
            and settlement.namespace_commit.generation == entry.generation
            for settlement in reversed(code_runs.settled)
        ):
            return
        raise ValueError(
            "A namespace lineage entry must name its own generation-bearing CodeRun"
        )
    step = find_step(entry.step_id) if entry.step_id is not None else None
    if (
        step is None
        or step.run_id != entry.run_id
        or step.terminal is None
        or step.terminal_message_id != entry.generation.step_terminal_message_id
        or step.terminal.namespace_manifest_sha256 != entry.generation.manifest_sha256
    ):
        raise ValueError(
            "A namespace lineage entry must name its own generation-bearing Step"
        )


def _distinct_configurations(
    runs: tuple[RunRecord, ...],
) -> tuple[ResolvedContext, ...]:
    return _distinct(run.configuration for run in runs)


def _distinct(
    configurations: Iterable[ResolvedContext],
) -> tuple[ResolvedContext, ...]:
    """The read ones; the store of a Context holds the others already."""

    distinct: dict[str, ResolvedContext] = {}
    for config in configurations:
        if not isinstance(config, UnreadRunConfiguration):
            distinct.setdefault(configuration_digest(config), config)
    return tuple(distinct.values())


def _held_steps(state: ContextState) -> tuple[StepProjection, ...]:
    """The Steps this value holds: all of them, or only current ones."""
    return state.__dict__["steps"]


def _index(state: ContextState) -> _ExecutionIndex:
    held_steps = _held_steps(state)
    active: dict[RunId, frozenset[StepId]] = {}
    for step in held_steps:
        if step.terminal is None:
            active[step.run_id] = active.get(step.run_id, frozenset()) | {step.step_id}
    inputs = {
        item.message_id: index for index, item in enumerate(state.conversation_inputs)
    }
    return _ExecutionIndex(
        runs={run.invocation.run_id: index for index, run in enumerate(state.runs)},
        run_operations={
            run.invocation.operation_id: index for index, run in enumerate(state.runs)
        },
        run_origins={
            origin: index
            for index, run in enumerate(state.runs)
            if (origin := run.invocation.communication_origin) is not None
        },
        open_runs={
            run.invocation.run_id: index
            for index, run in enumerate(state.runs)
            if run.phase not in SETTLED_RUN_PHASES
        },
        conversation_inputs=inputs,
        pending_assignments=_pending_assignments(state, inputs, {}, positions=inputs),
        configurations=_distinct_configurations(state.runs),
        steps={step.step_id: index for index, step in enumerate(held_steps)},
        active_steps=active,
        progress=StepProgressHistory.from_steps(held_steps),
        unsettled_operations=frozenset(
            operation.operation_id
            for operation in state.__dict__["operations"].operations
            if _is_unsettled(operation)
        ),
        work_scope_bounds=_work_scope_bounds(held_steps),
    )


def _registered_subscriptions(
    previous: tuple[EventSubscriptionRecord, ...],
    resulting: tuple[EventSubscriptionRecord, ...],
    span: IdentitySpan | None,
) -> tuple[EventSubscriptionRecord, ...] | None:
    """The subscriptions a change registered between unchanged ones.

    Empty when the change kept the count, and None when it did anything else
    to the count than insert new records at one place.
    """

    if span is None or span.previous_stop == span.resulting_stop:
        return ()
    added = len(resulting) - len(previous)
    if (
        added <= 0
        or identical_prefix_length(
            previous[span.start :], resulting[span.start + added :]
        )
        != len(previous) - span.start
    ):
        return None
    return resulting[span.start : span.start + added]


def _pending_assignments(
    state: ContextState,
    message_ids: Iterable[MessageId],
    previous: Mapping[MessageId, RunId],
    *,
    positions: Mapping[MessageId, int],
) -> Mapping[MessageId, RunId]:
    """`previous` with each named input's assignment read again from `state`.

    An input belongs when its assigned Run still holds its delivery pending;
    only an input whose assignment or delivery changed can have moved in or
    out, so only those are read.
    """

    changed: dict[MessageId, RunId | None] = {}
    inbox = state.inbox
    for message_id in message_ids:
        position = positions.get(message_id)
        item = None if position is None else state.conversation_inputs[position]
        assigned = None if item is None else item.assigned_run_id
        at = None if assigned is None else inbox.delivery_position(assigned, message_id)
        held = (
            assigned
            if at is not None
            and inbox.deliveries[at].phase is RunInboxDeliveryPhase.PENDING
            else None
        )
        if previous.get(message_id) != held:
            changed[message_id] = held
    if not changed:
        return previous
    carried = dict(previous)
    for message_id, run_id in changed.items():
        if run_id is None:
            del carried[message_id]
        else:
            carried[message_id] = run_id
    return carried


_INDEXES: DerivedIndex[ContextState, _ExecutionIndex] = DerivedIndex()
_CONFIGURATIONS_BY_DIGEST: DerivedIndex[ContextState, dict[str, ResolvedContext]] = (
    DerivedIndex()
)


def _carry_execution_index(
    previous: ContextState, resulting: ContextState
) -> _ExecutionIndex | None:
    held = _INDEXES.held(previous)
    if held is None:
        return None
    run_span = identity_span(previous.runs, resulting.runs)
    step_span = identity_span(previous.steps, resulting.steps)
    runs, steps = held.runs, held.steps
    run_operations, run_origins = held.run_operations, held.run_origins
    open_runs = held.open_runs
    conversation_inputs = held.conversation_inputs
    active = dict(held.active_steps)
    configurations = held.configurations
    progress = held.progress
    work_scope_bounds = held.work_scope_bounds
    if run_span is not None:
        leaving = {
            run.invocation.run_id: position
            for position, run in enumerate(
                previous.runs[run_span.start : run_span.previous_stop], run_span.start
            )
        }
        arriving = {
            run.invocation.run_id: position
            for position, run in enumerate(
                resulting.runs[run_span.start : run_span.resulting_stop], run_span.start
            )
        }
        if len(arriving) != run_span.resulting_stop - run_span.start or any(
            key in runs and key not in leaving for key in arriving
        ):
            return None
        runs = carried_positions(runs, leaving, arriving)
        before = previous.runs[run_span.start : run_span.previous_stop]
        after = resulting.runs[run_span.start : run_span.resulting_stop]
        left_operations = {
            run.invocation.operation_id: position
            for position, run in enumerate(before, run_span.start)
        }
        right_operations = {
            run.invocation.operation_id: position
            for position, run in enumerate(after, run_span.start)
        }
        if len(right_operations) != len(after) or any(
            key in run_operations and key not in left_operations
            for key in right_operations
        ):
            return None
        run_operations = carried_positions(
            run_operations, left_operations, right_operations
        )
        # Communication origins can appear on multiple Runs in recovered evidence.
        # Appends update the last occurrence, while a changed admission rebuilds it.
        if len(after) < len(before) or any(
            old.invocation.communication_origin != new.invocation.communication_origin
            for old, new in zip(before, after, strict=False)
        ):
            run_origins = {
                origin: position
                for position, run in enumerate(resulting.runs)
                if (origin := run.invocation.communication_origin) is not None
            }
        elif new_origins := {
            origin: position
            for position, run in enumerate(after[len(before) :], run_span.previous_stop)
            if (origin := run.invocation.communication_origin) is not None
        }:
            run_origins = {**run_origins, **new_origins}
        open_runs = carried_positions(
            open_runs,
            {
                run.invocation.run_id: position
                for position, run in enumerate(before, run_span.start)
                if run.phase not in SETTLED_RUN_PHASES
            },
            {
                run.invocation.run_id: position
                for position, run in enumerate(after, run_span.start)
                if run.phase not in SETTLED_RUN_PHASES
            },
        )
        if len(after) < len(before) or any(
            old.configuration is not new.configuration
            for old, new in zip(before, after, strict=False)
        ):
            configurations = _distinct_configurations(resulting.runs)
        elif len(after) > len(before):
            distinct = {
                configuration_digest(config): config for config in configurations
            }
            for run in after[len(before) :]:
                config = run.configuration
                if not isinstance(config, UnreadRunConfiguration):
                    distinct.setdefault(configuration_digest(config), config)
            if len(distinct) != len(configurations):
                configurations = tuple(distinct.values())
    if step_span is not None:
        leaving = {
            step.step_id: position
            for position, step in enumerate(
                previous.steps[step_span.start : step_span.previous_stop],
                step_span.start,
            )
        }
        arriving = {
            step.step_id: position
            for position, step in enumerate(
                resulting.steps[step_span.start : step_span.resulting_stop],
                step_span.start,
            )
        }
        if len(arriving) != step_span.resulting_stop - step_span.start or any(
            key in steps and key not in leaving for key in arriving
        ):
            return None
        steps = carried_positions(steps, leaving, arriving)
        for step in previous.steps[step_span.start : step_span.previous_stop]:
            if step.terminal is None:
                active[step.run_id] = active.get(step.run_id, frozenset()) - {
                    step.step_id
                }
        for step in resulting.steps[step_span.start : step_span.resulting_stop]:
            if step.terminal is None:
                active[step.run_id] = active.get(step.run_id, frozenset()) | {
                    step.step_id
                }
        prior_steps = previous.steps[step_span.start : step_span.previous_stop]
        current_steps = resulting.steps[step_span.start : step_span.resulting_stop]
        if len(current_steps) < len(prior_steps) or any(
            old.terminal is not None
            and (
                old.terminal is not new.terminal
                or old.execution is not new.execution
                or old.step_id != new.step_id
                or old.run_id != new.run_id
                or old.attempt != new.attempt
                or old.mode != new.mode
            )
            for old, new in zip(prior_steps, current_steps, strict=False)
        ):
            progress = StepProgressHistory.from_steps(resulting.steps)
        else:
            for offset, step in enumerate(current_steps):
                if offset >= len(prior_steps) or prior_steps[offset].terminal is None:
                    progress = progress.recorded(step)
        active = {run_id: values for run_id, values in active.items() if values}
        work_scope_bounds = _carried_work_scope_bounds(
            work_scope_bounds,
            previous.steps[step_span.start : step_span.previous_stop],
            resulting.steps[step_span.start : step_span.resulting_stop],
            start=step_span.start,
            resulting_steps=resulting.steps,
        )
    input_span = identity_span(
        previous.conversation_inputs, resulting.conversation_inputs
    )
    if input_span is not None:
        conversation_inputs = carried_positions(
            conversation_inputs,
            {
                item.message_id: position
                for position, item in enumerate(
                    previous.conversation_inputs[
                        input_span.start : input_span.previous_stop
                    ],
                    input_span.start,
                )
            },
            {
                item.message_id: position
                for position, item in enumerate(
                    resulting.conversation_inputs[
                        input_span.start : input_span.resulting_stop
                    ],
                    input_span.start,
                )
            },
        )
    touched_inputs: set[MessageId] = set()
    if input_span is not None:
        touched_inputs.update(
            item.message_id
            for item in (
                *previous.conversation_inputs[
                    input_span.start : input_span.previous_stop
                ],
                *resulting.conversation_inputs[
                    input_span.start : input_span.resulting_stop
                ],
            )
        )
    delivery_span = (
        None
        if previous.inbox.deliveries is resulting.inbox.deliveries
        else identity_span(previous.inbox.deliveries, resulting.inbox.deliveries)
    )
    if delivery_span is not None:
        touched_inputs.update(
            delivery.message_id
            for delivery in (
                *previous.inbox.deliveries[
                    delivery_span.start : delivery_span.previous_stop
                ],
                *resulting.inbox.deliveries[
                    delivery_span.start : delivery_span.resulting_stop
                ],
            )
        )
    pending_assignments = _pending_assignments(
        resulting,
        touched_inputs,
        held.pending_assignments,
        positions=conversation_inputs,
    )
    unsettled = held.unsettled_operations
    operation_span = identity_span(
        previous.operations.operations, resulting.operations.operations
    )
    if operation_span is not None:
        unsettled = (
            unsettled
            - {
                operation.operation_id
                for operation in previous.operations.operations[
                    operation_span.start : operation_span.previous_stop
                ]
            }
        ) | {
            operation.operation_id
            for operation in resulting.operations.operations[
                operation_span.start : operation_span.resulting_stop
            ]
            if _is_unsettled(operation)
        }
    carried = _ExecutionIndex(
        runs=runs,
        run_operations=run_operations,
        run_origins=run_origins,
        open_runs=open_runs,
        conversation_inputs=conversation_inputs,
        pending_assignments=pending_assignments,
        configurations=configurations,
        steps=steps,
        active_steps=active,
        progress=progress,
        unsettled_operations=unsettled,
        work_scope_bounds=work_scope_bounds,
    )
    return remember_carried(
        _INDEXES,
        resulting,
        carried,
        rebuilt=lambda: _index(resulting),
        name="Context execution index",
    )


def _require_operation_owner(
    state: ContextState, operation: OperationRecord, known_runs: Container[RunId]
) -> None:
    context_id = state.record.context_id
    if operation.context_id != context_id or (
        operation.run_id is not None and operation.run_id not in known_runs
    ):
        raise ValueError("Operation belongs to another Context or absent Run")
    if isinstance(operation.origin, StepOperationOrigin):
        step = state.find_step(operation.origin.step_id)
        if step is None or step.run_id != operation.run_id:
            raise ValueError("Step operation must name its exact Context Run")
    if isinstance(operation.origin, AppPortOperationOrigin):
        if operation.origin.context_id != context_id:
            raise ValueError("App port operation belongs to another Context")
    if isinstance(operation.origin, CodeRunOperationOrigin):
        claim_message_id = operation.origin.claim_message_id
        claims = (
            *(settlement.claim for settlement in state.code_runs.settled),
            *state.code_runs.running,
        )
        if operation.run_id is not None or not any(
            claim.claim_id == claim_message_id and claim.context_id == context_id
            for claim in claims
        ):
            raise ValueError("CodeRun operation requires its exact Context claim")
    if isinstance(operation.origin, CodeOperationOrigin):
        parent = state.operations.get(operation.origin.code_operation_id)
        if (
            parent is None
            or parent.context_id != operation.context_id
            or parent.run_id != operation.run_id
        ):
            raise ValueError("Code operation must retain its parent's owner")


def _require_conversation_head(state: ContextState) -> None:
    """Every Step is at its own number, and the head is the newest of them."""

    steps = state.steps
    if steps and int(steps[-1].seq) != len(steps) - 1:
        raise ValueError("Context Steps must be numbered in conversation order")
    head = state.conversation.head
    newest = steps[-1] if steps else None
    if (head is None) != (newest is None) or (
        head is not None
        and newest is not None
        and (head.step_id, head.step_seq, head.run_id)
        != (newest.step_id, newest.seq, newest.run_id)
    ):
        raise ValueError("The conversation head must be the newest Context Step")


def _require_code_history(
    state: ContextState,
    *,
    previous: ConversationLineage | None = None,
    changed_steps: tuple[StepProjection, ...] = (),
) -> None:
    entries = state.conversation.code_history.raw_tail
    if previous is not None:
        span = identity_span(previous.code_history.raw_tail, entries)
        arriving = (
            {}
            if span is None
            else {
                entry.step_id: entry
                for entry in entries[span.start : span.resulting_stop]
            }
        )
        for step in changed_steps:
            position = bisect_left(
                entries, int(step.seq), key=lambda entry: int(entry.step_index)
            )
            if position < len(entries) and entries[position].step_index == step.seq:
                arriving[entries[position].step_id] = entries[position]
        entries = tuple(arriving.values())
    for entry in entries:
        recorded = state.find_step(entry.step_id)
        if (
            recorded is None
            or recorded.seq != entry.step_index
            or recorded.execution is None
            or recorded.execution.canonical_code != entry.canonical_code
        ):
            raise ValueError(
                "Code History must reference its actual recorded Step execution"
            )


@dataclass(frozen=True)
class _CurrentHistory:
    steps: tuple[StepProjection, ...]
    operations: NativeOperationState


_CURRENT: DerivedIndex[ContextState, _CurrentHistory] = DerivedIndex()
_CURRENT_VIEWS: DerivedIndex[ContextState, CurrentContextState] = DerivedIndex()


def _current_history(state: ContextState) -> _CurrentHistory:
    chosen: set[StepId] = set()
    for run in state.runs:
        if not run.step_ids:
            continue
        if run.phase is RunPhase.SUCCEEDED:
            chosen.add(run.step_ids[-1])
            continue
        for step_id in reversed(run.step_ids):
            chosen.add(step_id)
            terminal = state.step(step_id).terminal
            if terminal is not None and terminal.kind is StepTerminalKind.COMPLETED:
                break
    for item in state.work.items:
        if not item.phase.is_terminal and item.activity_step_ids:
            chosen.add(item.activity_step_ids[-1])
    marker = _maintenance_marker(state.steps)
    if marker is not None:
        chosen.add(marker.step_id)
    index = _INDEXES.of(state, lambda: _index(state))
    all_steps = state.steps
    if all_steps:
        # The receipt rows date the opening Work from the first Step.
        chosen.add(all_steps[0].step_id)
    # Each Work item's first and latest scoped Step date and settle its row.
    for first, latest in index.work_scope_bounds.values():
        chosen.update((all_steps[first].step_id, all_steps[latest].step_id))
    # A message a Step posted is owned by that Step's Work.
    # The index names each posting Step once, however many Messages it posted.
    context_id = state.record.context_id
    communication = state.communication
    if not communication.is_complete:
        raise ContextHistoryNotLoaded(context_id, "communication.messages")
    chosen.update(
        step_id
        for owner, step_id in message_index(communication).posting_steps()
        if owner == context_id and step_id in index.steps
    )
    positions = sorted(index.steps[step_id] for step_id in chosen)
    runs = {run.invocation.run_id: run for run in state.runs}
    operations = state.operations
    # Operations of a Step whose Run is not executing are settled history; each
    # unsettled Operation is current whichever Step originated it.
    selected = {
        position
        for step_id in chosen
        if step_is_executing(all_steps[index.steps[step_id]], runs)
        for position in operations.originated_positions(step_id)
    } | {operations.position(identity) for identity in index.unsettled_operations}
    # Both tuples follow the order the history keeps; values are already valid.
    return _CurrentHistory(
        steps=tuple(_current_form(all_steps[position], runs) for position in positions),
        operations=NativeOperationState.model_construct(
            operations=tuple(
                operations.operations[position] for position in sorted(selected)
            )
        ),
    )


_HEADS: DerivedIndex[StepProjection, StepProjection] = DerivedIndex()


def _current_form(
    step: StepProjection, runs: Mapping[RunId, RunRecord]
) -> StepProjection:
    """A current Step holds its execution and Operations only while its Run is executing.

    Any other current Step keeps its facts and its terminal; the execution
    record, which carries the code, the output and the whole namespace
    observation, stays in the Step history and is read from it on demand.
    """

    terminal = step.terminal
    if step_is_executing(step, runs) or (
        step.execution is None
        and (terminal is None or terminal.execution_result is None)
    ):
        return step
    return _HEADS.of(step, lambda: _head(step))


def step_is_executing(step: StepProjection, runs: Mapping[RunId, RunRecord]) -> bool:
    run = runs.get(step.run_id)
    return run is None or run.phase in MUTATING_RUN_PHASES


def _head(step: StepProjection) -> StepProjection:
    terminal = step.terminal
    return step.model_copy(
        update={
            "execution": None,
            "terminal": None
            if terminal is None
            else terminal.model_copy(update={"execution_result": None}),
        }
    )


def _is_unsettled(operation: OperationRecord) -> bool:
    return operation.phase is not OperationPhase.SETTLED or operation.outcome is None


def _maintenance_marker(
    steps: tuple[StepProjection, ...],
) -> StepProjection | None:
    """The newest settled Step that counts toward the maintenance cadence."""
    for step in reversed(steps):
        if step.terminal is not None and step.mode in _MAINTENANCE_CADENCE:
            return step
    return None


# The delegation facts that are inputs of their own Context; named here, not
# imported, because the delegation module reads this state.
_DELEGATION_INPUT_NAMES = frozenset(
    (
        parse_message_name("work.delegation_settled"),
        parse_message_name("work.cancel_requested"),
        parse_message_name("work.idle_reminded"),
    )
)
_MAINTENANCE_CADENCE = frozenset((StepMode.NORMAL, StepMode.MAINTENANCE))


class CurrentContextState(ContextState):
    """A Context's current state without its history.

    It holds every current partition, but only the `current_steps` and their
    Operations of the Context's Steps and Operations, and no prompts or history
    blobs. Each read of history refuses with `ContextHistoryNotLoaded`; the
    owner loads the complete state when a read or a Command needs it.
    """

    @property
    def current_steps(self) -> tuple[StepProjection, ...]:
        return _held_steps(self)

    @property
    def current_operations(self) -> NativeOperationState:
        return self.__dict__["operations"]

    def current_view(self) -> CurrentContextState:
        return self

    def find_step(self, step_id: StepId) -> StepProjection | None:
        step = super().find_step(step_id)
        if step is None:
            raise ContextHistoryNotLoaded(self.record.context_id, f"step:{step_id}")
        return step

    def prior_history_steps(
        self,
        *,
        before_seq: StepSeq,
        at_or_above: StepSeq | None = None,
    ) -> tuple[StepProjection, ...]:
        raise ContextHistoryNotLoaded(self.record.context_id, "prior_history_steps")

    def steps_of(self, run_id: RunId) -> tuple[StepProjection, ...]:
        raise ContextHistoryNotLoaded(self.record.context_id, "steps_of")

    def step_progress_history(self) -> StepProgressHistory:
        raise ContextHistoryNotLoaded(self.record.context_id, "step_progress_history")

    def prepare_execution_indexes(self) -> None:
        raise ContextHistoryNotLoaded(self.record.context_id, "execution_indexes")

    def model_copy(
        self, *, update: Mapping[str, object] | None = None, deep: bool = False
    ) -> Self:
        # A change of current partitions stays current state; a change of
        # history needs the history.
        if update is not None and not _HISTORY_FIELDS.isdisjoint(update):
            raise ContextHistoryNotLoaded(self.record.context_id, "model_copy")
        return BaseModel.model_copy(self, update=update, deep=deep)

    def _validate_owned_partitions(self) -> Self:
        known_runs = self._require_current_partitions()
        steps = _held_steps(self)
        if any(left.seq >= right.seq for left, right in pairwise(steps)):
            raise ValueError("Current Steps must follow the conversation order")
        runs = {run.invocation.run_id: run for run in self.runs}
        for step in steps:
            run = runs.get(step.run_id)
            if (
                step.context_id != self.record.context_id
                or run is None
                or step.step_id not in run.step_ids
            ):
                raise ValueError("A current Step must belong to its Run")
        if sum(step.terminal is None for step in steps) > 1:
            raise ValueError("A Context admits at most one active Step")
        current = {step.step_id for step in steps}
        for operation in self.current_operations.operations:
            origin = self.current_operations.origin_step_id(operation)
            if (
                operation.context_id != self.record.context_id
                or (
                    origin not in current
                    and operation.phase is OperationPhase.SETTLED
                    and operation.outcome is not None
                )
                or (operation.run_id is not None and operation.run_id not in known_runs)
            ):
                raise ValueError(
                    "A current Operation is unsettled or belongs to a current Step"
                )
        return self


def _history_guard(subject: str) -> property:
    def refuse(state: ContextState) -> object:
        raise ContextHistoryNotLoaded(state.record.context_id, subject)

    return property(refuse)


# Assigned after the class is built: pydantic would otherwise read these as
# field overrides. The values stay in the instance, where `current_steps`,
# `current_operations` and the planner's projections read them.
_HISTORY_FIELDS = frozenset(
    ("steps", "operations", "step_prompts", "prompt_definitions", "history_blobs")
)
for _subject in sorted(_HISTORY_FIELDS):
    setattr(CurrentContextState, _subject, _history_guard(_subject))


def _communication_appended(previous: ContextState, admitted: ContextState) -> bool:
    """Whether a change only appended to the complete communication slice.

    Any other change, or one that moves the responsible Endpoint out of its
    Context, is left to the full check.
    """

    before, after = previous.communication, admitted.communication
    if after.held is not None or len(after.messages) < len(before.messages):
        return False
    if after.endpoints is before.endpoints:
        return True
    try:
        admitted._require_responsible_endpoint()
    except (ValueError, KeyError):
        return False
    return True


def _work_scope_bounds(
    steps: tuple[StepProjection, ...],
) -> dict[WorkItemId, tuple[int, int]]:
    bounds: dict[WorkItemId, tuple[int, int]] = {}
    for position, step in enumerate(steps):
        for work_item_id in step.work_item_ids:
            first, _latest = bounds.get(work_item_id, (position, position))
            bounds[work_item_id] = (first, position)
    return bounds


def _carried_work_scope_bounds(
    held: Mapping[WorkItemId, tuple[int, int]],
    leaving: tuple[StepProjection, ...],
    arriving: tuple[StepProjection, ...],
    *,
    start: int,
    resulting_steps: tuple[StepProjection, ...],
) -> Mapping[WorkItemId, tuple[int, int]]:
    """Carry the bounds across the changed Steps; rebuild if a bound left one."""
    for offset, step in enumerate(leaving):
        position = start + offset
        kept = arriving[offset].work_item_ids if offset < len(arriving) else ()
        if any(
            work_item_id not in kept and position in held.get(work_item_id, ())
            for work_item_id in step.work_item_ids
        ):
            return _work_scope_bounds(resulting_steps)
    if not arriving:
        return held
    bounds = dict(held)
    for offset, step in enumerate(arriving):
        position = start + offset
        for work_item_id in step.work_item_ids:
            first, latest = bounds.get(work_item_id, (position, position))
            bounds[work_item_id] = (min(first, position), max(latest, position))
    return bounds
