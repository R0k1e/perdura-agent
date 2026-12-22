"""Canonical current-state authority for Task inbox delivery lifecycle."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from typing import Annotated, Protocol, Self, runtime_checkable

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.json import validate_json_object_projection
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageMeta,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import FramedMessage
from perdura.kernel.run.inbox_admission import (
    keys_alike,
    require_admissible,
    require_index_equals_rebuilt,
)
from perdura.kernel.run.inbox_index import (
    InboxIndex,
    Positions,
    build_inbox_index,
    carry_inbox_index,
)
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    RunId,
    SchemaVersion,
    StepId,
)
from perdura.primitive.identity_span import (
    IdentitySpan,
    cross_check_incremental_state,
)
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    ValidationInfo,
    field_validator,
    model_validator,
)


@runtime_checkable
class ReferencedInboxMessage(Protocol):
    def source_framed_message(
        self, definitions: EffectiveMessageDefinitionRegistry
    ) -> FramedMessage: ...


class RunInboxFrame(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    schema_version: SchemaVersion
    meta: MessageMeta
    # The Message payload as a JSON value, not as the JSON text of one. A
    # string here is escaped a second time when the record holding it is
    # serialized, which cost about half of every stored frame: the largest row
    # of the store that first hit SQLite's per-value ceiling was 883,759,860
    # bytes of job.task_inbox_frame carrying a 445,366,383-byte step.report
    # payload. Every consumer already called parse_json_object on it, so
    # holding the value costs nothing to read either.
    #
    # Type-boundary rationale: the frame is generic over every registered
    # Message name, so its payload's model is known only to the definition
    # registry `framed_message` decodes through. This is the same boundary the
    # string form already stood at; only its encoding changes. The annotation
    # is a JsonValue the schema closure accepts, narrowed to an object by the one
    # projection validator, so "a Message payload is a JSON object" keeps one
    # authority rather than gaining a second.
    payload: Annotated[
        JsonValue,
        BeforeValidator(
            lambda value: validate_json_object_projection(
                value,
                location="RunInboxFrame.payload",
            )
        ),
        ExternalProtocolData(protocol="run.inbox_frame.payload"),
    ]

    @model_validator(mode="after")
    def _validate_identity(self) -> Self:
        if self.meta.id != self.message_id:
            raise ValueError(
                "RunInboxFrame.meta: Message identity mismatch; "
                f"message_id={self.message_id!r} meta_id={self.meta.id!r}"
            )
        return self

    def framed_message(
        self,
        definitions: EffectiveMessageDefinitionRegistry,
    ) -> FramedMessage:
        payload = definitions.decode_payload(
            self.meta.name,
            self.schema_version,
            self.payload,
        )
        if isinstance(payload, ReferencedInboxMessage):
            return payload.source_framed_message(definitions)
        return self.schema_version, Message(meta=self.meta, data=payload)


class RunInboxDelivery(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    message_id: MessageId
    position: LogPosition
    phase: RunInboxDeliveryPhase = RunInboxDeliveryPhase.PENDING
    reserved_by_step_id: StepId | None = None

    @model_validator(mode="after")
    def _validate_phase(self) -> Self:
        if self.position < 1:
            raise ValueError(
                "RunInboxDelivery.position: expected a positive MessageLog "
                f"position; run_id={self.run_id!r} "
                f"message_id={self.message_id!r} position={self.position}"
            )
        is_reserved = self.phase is RunInboxDeliveryPhase.RESERVED
        if is_reserved != (self.reserved_by_step_id is not None):
            raise ValueError(
                "RunInboxDelivery.reserved_by_step_id: expected exactly for a "
                "reserved delivery; "
                f"run_id={self.run_id!r} message_id={self.message_id!r} "
                f"phase={self.phase.value!r} "
                f"reserved_by_step_id={self.reserved_by_step_id!r}"
            )
        return self


class RunInboxState(BaseModel):
    """Every frame the Runs of one Context were given, and every delivery of one.

    Frames are in arrival order and deliveries in log-position order, which
    is the order the partitions store them in. Every lookup is answered from
    one keyed index held beside the state (`task_inbox_index`), and a change
    made through `changed` -- or admitted by `admit_change` -- carries that
    index forward through what it changed, so no reader walks the history.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    frames: tuple[RunInboxFrame, ...] = ()
    deliveries: tuple[RunInboxDelivery, ...] = Field(default=(), validate_default=True)

    # A validator of the `deliveries` field rather than of the model: pydantic
    # re-runs a model's after-validators whenever an instance is placed in
    # another model, and every command-state slice holds the inbox, so a
    # model validator here re-read the whole history on every command.
    @field_validator("deliveries")
    @classmethod
    def _validate_state(
        cls,
        deliveries: tuple[RunInboxDelivery, ...],
        info: ValidationInfo,
    ) -> tuple[RunInboxDelivery, ...]:
        frames = info.data.get("frames")
        if not isinstance(frames, tuple):
            return deliveries
        frame_ids = tuple(frame.message_id for frame in frames)
        if len(frame_ids) != len(frozenset(frame_ids)):
            raise ValueError(
                "RunInboxState.frames: expected unique MessageIds; "
                f"message_ids={frame_ids!r}"
            )
        delivery_ids = tuple(
            (delivery.run_id, delivery.message_id) for delivery in deliveries
        )
        if len(delivery_ids) != len(frozenset(delivery_ids)):
            raise ValueError(
                "RunInboxState.deliveries: expected unique Run/Message identities; "
                f"identities={delivery_ids!r}"
            )
        referenced = frozenset(delivery.message_id for delivery in deliveries)
        missing = referenced - frozenset(frame_ids)
        if missing:
            raise ValueError(
                "RunInboxState: frames and delivery references must be exact; "
                f"missing_frames={sorted(missing)!r}"
            )
        positions = tuple(delivery.position for delivery in deliveries)
        if positions != tuple(sorted(positions)):
            raise ValueError(
                "RunInboxState.deliveries: expected log-position order; "
                f"positions={positions!r}"
            )
        return deliveries

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> RunInboxState | None:
        """Decide every inbox invariant over the frames and deliveries a change moved.

        Uniqueness, exact frame references and log-position order are each a
        statement about one key or one neighbour, so the members the change
        left in place, having passed them when they were installed, still
        pass them; only the members inside each span, and the two neighbours
        of the deliveries span, are read. The installed state keeps the
        index its predecessor's carries to it.
        """

        if not isinstance(previous, RunInboxState):
            return None
        admitted = cls.model_construct(set(fields), **fields)
        frame_span = spans.get("frames")
        delivery_span = spans.get("deliveries")
        built = (
            _INBOX_INDEXES.held(candidate)
            if isinstance(candidate, RunInboxState)
            and keys_alike(candidate, admitted, frame_span, delivery_span)
            else None
        )
        carried = (
            built
            if built is not None
            else carry_inbox_index(
                _index_of(previous),
                previous_frames=previous.frames,
                frames=admitted.frames,
                frame_span=frame_span,
                previous_deliveries=previous.deliveries,
                deliveries=admitted.deliveries,
                delivery_span=delivery_span,
            )
        )
        require_admissible(
            previous,
            admitted,
            index=carried,
            frame_span=frame_span,
            delivery_span=delivery_span,
        )
        _remember_index(admitted, carried)
        if cross_check_incremental_state():
            require_index_equals_rebuilt(admitted, carried)
        return admitted

    def received(
        self,
        frame: RunInboxFrame,
        deliveries: tuple[RunInboxDelivery, ...],
    ) -> RunInboxState:
        """This inbox with one Message's frame and deliveries appended.

        Nothing is validated here: the state a command installs is validated
        once, through `admit_change`, by the domain-command boundary.
        """

        frame_count = len(self.frames)
        delivery_count = len(self.deliveries)
        return self._succeeded_by(
            frames=(*self.frames, frame),
            frame_span=IdentitySpan(
                start=frame_count,
                previous_stop=frame_count,
                resulting_stop=frame_count + 1,
            ),
            deliveries=(*self.deliveries, *deliveries),
            delivery_span=IdentitySpan(
                start=delivery_count,
                previous_stop=delivery_count,
                resulting_stop=delivery_count + len(deliveries),
            )
            if deliveries
            else None,
        )

    def with_deliveries_replaced(
        self,
        replacements: Mapping[int, RunInboxDelivery],
    ) -> RunInboxState:
        """This inbox with the deliveries at some positions replaced in place."""

        if not replacements:
            return self
        deliveries = list(self.deliveries)
        for position, delivery in replacements.items():
            deliveries[position] = delivery
        start = min(replacements)
        stop = max(replacements) + 1
        return self._succeeded_by(
            frames=self.frames,
            frame_span=None,
            deliveries=tuple(deliveries),
            delivery_span=IdentitySpan(
                start=start, previous_stop=stop, resulting_stop=stop
            ),
        )

    def with_message_deliveries_consumed(self, message_id: MessageId) -> RunInboxState:
        """This inbox with every pending delivery of one Message consumed."""

        return self.with_deliveries_replaced(
            {
                position: delivery.model_copy(
                    update={"phase": RunInboxDeliveryPhase.CONSUMED}
                )
                for position, delivery in self.message_positions(message_id)
                if delivery.phase is RunInboxDeliveryPhase.PENDING
            }
        )

    def with_deliveries_added(
        self,
        additions: tuple[RunInboxDelivery, ...],
    ) -> RunInboxState:
        """This inbox with deliveries added.

        Each addition joins after every delivery at its log position, as a
        stable sort of the whole tuple would place it, so only the deliveries
        from the first change onward move.
        """

        if not additions:
            return self
        deliveries = list(self.deliveries)
        inserted_at: list[int] = []
        for delivery in sorted(additions, key=lambda item: int(item.position)):
            at = bisect_right(
                deliveries, delivery.position, key=lambda item: item.position
            )
            deliveries.insert(at, delivery)
            inserted_at.append(at)
        return self._succeeded_by(
            frames=self.frames,
            frame_span=None,
            deliveries=tuple(deliveries),
            delivery_span=IdentitySpan(
                start=min(inserted_at),
                previous_stop=len(self.deliveries),
                resulting_stop=len(deliveries),
            ),
        )

    def with_deliveries_removed(self, positions: frozenset[int]) -> RunInboxState:
        """This inbox without the deliveries at some positions.

        Frames stay: the caller removes only deliveries whose Message keeps
        another one. Deliveries after the first removal move up, so the
        changed span runs to the end of the tuple.
        """

        if not positions:
            return self
        deliveries = tuple(
            delivery
            for position, delivery in enumerate(self.deliveries)
            if position not in positions
        )
        return self._succeeded_by(
            frames=self.frames,
            frame_span=None,
            deliveries=deliveries,
            delivery_span=IdentitySpan(
                start=min(positions),
                previous_stop=len(self.deliveries),
                resulting_stop=len(deliveries),
            ),
        )

    def _succeeded_by(
        self,
        *,
        frames: tuple[RunInboxFrame, ...],
        frame_span: IdentitySpan | None,
        deliveries: tuple[RunInboxDelivery, ...],
        delivery_span: IdentitySpan | None,
    ) -> RunInboxState:
        resulting = RunInboxState.model_construct(
            frames=frames,
            deliveries=deliveries,
        )
        _remember_index(
            resulting,
            carry_inbox_index(
                _index_of(self),
                previous_frames=self.frames,
                frames=frames,
                frame_span=frame_span,
                previous_deliveries=self.deliveries,
                deliveries=deliveries,
                delivery_span=delivery_span,
            ),
        )
        return resulting

    def has_frame(self, message_id: MessageId) -> bool:
        return message_id in _index_of(self).frame_at

    def frame(self, message_id: MessageId) -> RunInboxFrame:
        position = _index_of(self).frame_at.get(message_id)
        if position is None:
            raise ValueError(
                "RunInboxState.frame: Message frame does not exist; "
                f"message_id={message_id!r}"
            )
        return self.frames[position]

    def frames_named(self, name: MessageName) -> tuple[RunInboxFrame, ...]:
        """Every frame of one Message name, in arrival order."""

        return self._frames_at(_index_of(self).frames_named.get(name, ()))

    def frames_replying_to(self, message_id: MessageId) -> tuple[RunInboxFrame, ...]:
        """Every frame whose Message replies to one Message, in arrival order."""

        return self._frames_at(_index_of(self).frames_replying_to.get(message_id, ()))

    def frames_naming_operation(self, operation_id: str) -> tuple[RunInboxFrame, ...]:
        """Every frame whose payload names one operation at its top level."""

        return self._frames_at(
            _index_of(self).frames_naming_operation.get(operation_id, ())
        )

    def deliveries_of_message(
        self,
        message_id: MessageId,
    ) -> tuple[RunInboxDelivery, ...]:
        """Every Task's delivery of one Message, in log order."""

        return self._deliveries_at(
            _index_of(self).deliveries_of_message.get(message_id, ())
        )

    def deliveries_of_run(self, run_id: RunId) -> tuple[RunInboxDelivery, ...]:
        """Every delivery one Run was given, whatever its phase, in log order."""

        return self._deliveries_at(_index_of(self).deliveries_of_run.get(run_id, ()))

    def deliveries_at_log_position(
        self, position: LogPosition
    ) -> tuple[RunInboxDelivery, ...]:
        """Deliveries recorded at exactly this log position, in arrival order."""
        first = bisect_left(self.deliveries, position, key=lambda item: item.position)
        last = bisect_right(
            self.deliveries, position, lo=first, key=lambda item: item.position
        )
        return self.deliveries[first:last]

    def deliveries_after(
        self,
        run_id: RunId | None,
        position: LogPosition,
    ) -> tuple[RunInboxDelivery, ...]:
        """Deliveries after a position; None selects the Context's whole stream."""

        if run_id is None:
            first = bisect_right(
                self.deliveries, position, key=lambda item: item.position
            )
            return self.deliveries[first:]
        positions = _index_of(self).deliveries_of_run.get(run_id, ())
        deliveries = self.deliveries
        first = bisect_right(
            positions,
            position,
            key=lambda at: deliveries[at].position,
        )
        return self._deliveries_at(positions[first:])

    def reserved_positions(
        self,
        step_id: StepId,
    ) -> tuple[tuple[int, RunInboxDelivery], ...]:
        """Every delivery one Step holds reserved, with where it stands."""

        return self._positioned(_index_of(self).reserved_by_step.get(step_id, ()))

    def message_positions(
        self,
        message_id: MessageId,
    ) -> tuple[tuple[int, RunInboxDelivery], ...]:
        """Every Task's delivery of one Message, with where it stands."""

        return self._positioned(
            _index_of(self).deliveries_of_message.get(message_id, ())
        )

    def delivery_position(self, run_id: RunId, message_id: MessageId) -> int | None:
        """Where one Run's delivery of one Message stands, if it was given."""

        return _index_of(self).delivery_at.get((run_id, message_id))

    def first_delivery(self, message_id: MessageId) -> RunInboxDelivery | None:
        """The first delivery of one Message in log order, if it was given."""

        positions = _index_of(self).deliveries_of_message.get(message_id, ())
        return self.deliveries[positions[0]] if positions else None

    def unread_first_deliveries(self) -> tuple[tuple[int, RunInboxDelivery], ...]:
        """Each Message no Run consumed, through its still pending first delivery.

        With where each stands, in log order. A Message given to several Runs
        is one entry, however many Runs it was given to.
        """

        deliveries = self.deliveries
        return tuple(
            (position, deliveries[position])
            for position in sorted(_index_of(self).unread_first.values())
        )

    def delivery(
        self,
        run_id: RunId,
        message_id: MessageId,
    ) -> RunInboxDelivery:
        position = self.delivery_position(run_id, message_id)
        if position is None:
            raise ValueError(
                "RunInboxState.delivery: Task delivery does not exist; "
                f"run_id={run_id!r} message_id={message_id!r}"
            )
        return self.deliveries[position]

    def prepare_index(self) -> None:
        """Index recovered frames and deliveries before the first command."""
        _index_of(self)

    def pending(self, run_id: RunId) -> tuple[RunInboxDelivery, ...]:
        """Every delivery still owed to one Run, whatever it is now about.

        The raw phase reading. Whether a pending delivery can still be given
        to its Run depends on the state its Message is about, which this
        aggregate does not hold: `run.inbox_projection.deliverable_pending`
        is what every reader outside reservation and settlement asks.
        """

        return self._deliveries_at(_index_of(self).pending_of_run.get(run_id, ()))

    def has_consumed(self, message_id: MessageId) -> bool:
        return message_id in _index_of(self).consumed_of_message

    def framed_messages(
        self,
        *,
        run_id: RunId,
        step_id: StepId,
        message_ids: tuple[MessageId, ...],
        definitions: EffectiveMessageDefinitionRegistry,
    ) -> tuple[FramedMessage, ...]:
        frames: list[FramedMessage] = []
        for message_id in message_ids:
            delivery = self.delivery(run_id, message_id)
            if delivery.phase not in {
                RunInboxDeliveryPhase.RESERVED,
                RunInboxDeliveryPhase.CONSUMED,
            }:
                raise ValueError(
                    "RunInboxState.framed_messages: Step input must be reserved "
                    "or consumed; "
                    f"run_id={run_id!r} step_id={step_id!r} "
                    f"message_id={message_id!r} phase={delivery.phase.value!r}"
                )
            if (
                delivery.phase is RunInboxDeliveryPhase.RESERVED
                and delivery.reserved_by_step_id != step_id
            ):
                raise ValueError(
                    "RunInboxState.framed_messages: reservation belongs to another "
                    "Step; "
                    f"run_id={run_id!r} step_id={step_id!r} "
                    f"message_id={message_id!r} "
                    f"reserved_by={delivery.reserved_by_step_id!r}"
                )
            frames.append(self.frame(message_id).framed_message(definitions))
        return tuple(frames)

    def _frames_at(self, positions: Positions) -> tuple[RunInboxFrame, ...]:
        frames = self.frames
        return tuple(frames[position] for position in positions)

    def _deliveries_at(self, positions: Positions) -> tuple[RunInboxDelivery, ...]:
        deliveries = self.deliveries
        return tuple(deliveries[position] for position in positions)

    def _positioned(
        self,
        positions: Positions,
    ) -> tuple[tuple[int, RunInboxDelivery], ...]:
        deliveries = self.deliveries
        return tuple((position, deliveries[position]) for position in positions)


# One index per live inbox value (`DerivedIndex`), built on the first lookup of
# a state nobody derived and carried by every change after that.
_INBOX_INDEXES: DerivedIndex[RunInboxState, InboxIndex] = DerivedIndex()


def _index_of(inbox: RunInboxState) -> InboxIndex:
    return _INBOX_INDEXES.of(
        inbox, lambda: build_inbox_index(inbox.frames, inbox.deliveries)
    )


def _remember_index(inbox: RunInboxState, index: InboxIndex) -> None:
    _INBOX_INDEXES.remember(inbox, index)


__all__ = [
    "RunInboxDelivery",
    "RunInboxFrame",
    "RunInboxState",
]
