"""What the Inbox of a Context holds: one entry per input.

An entry is written when its input arrives and claimed in place. Once the
inference or CodeRun that claimed it has ended, it leaves the live Inbox for
its settled form, which a Context opens without and reads with its history.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import Self

from perdura.abi.execution.run_inbox_delivery import InputClaim, RunInboxDeliveryPhase
from perdura.abi.notice.message import MessageMeta
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.history_not_loaded import ContextHistoryNotLoaded
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import FramedMessage
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

# A received input's source: the Context whose store holds the Message, and
# its id there.
SourceRef = tuple[ContextId, MessageId]
# What the key of a settled entry names: its id and its source.
SettledKey = tuple[MessageId, ContextId, MessageId, MessageName]


class RunDelivery(BaseModel):
    """One Run recorded before native execution that this input was given to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    phase: RunInboxDeliveryPhase

    @property
    def read(self) -> bool:
        return self.phase is RunInboxDeliveryPhase.CONSUMED


class InboxEntry(BaseModel):
    """One input: where it came from, who claimed it and the Message it is."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    position: LogPosition
    source_context_id: ContextId
    source_message_id: MessageId
    channel_id: ChannelId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    claimed_by: InputClaim | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    frame: RunInboxFrame
    # The Runs it was given to before native execution, in the order they
    # were; an input that arrived since has none.
    run_deliveries: tuple[RunDelivery, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # Its consumer has ended, so nothing acts on this input any more.
    ended: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _require_own_frame(self) -> Self:
        if self.frame.message_id != self.message_id:
            raise ValueError(
                "InboxEntry.frame: the frame of another Message; "
                f"message_id={self.message_id!r} frame={self.frame.message_id!r}"
            )
        return self

    @property
    def meta(self) -> MessageMeta:
        return self.frame.meta

    @property
    def name(self) -> MessageName:
        return self.frame.meta.name

    @property
    def at(self) -> OccurredAt:
        return self.frame.meta.at

    @property
    def schema_version(self) -> SchemaVersion:
        return self.frame.schema_version

    @property
    def body(self) -> JsonValue:
        """The committed Message payload as a JSON value."""

        return self.frame.payload

    @property
    def claimed(self) -> bool:
        return self.claimed_by is not None

    @property
    def unowned(self) -> bool:
        """Whether no consumer claimed this input."""

        return self.claimed_by is None

    def message(self, definitions: EffectiveMessageDefinitionRegistry) -> FramedMessage:
        """The input decoded as the Message it stands for."""

        return self.frame.framed_message(definitions)


class InboxState(BaseModel):
    """The live entries of a Context, oldest first, and the settled ones.

    `history_loaded` is false in the state a Context opens with: its settled
    entries are history, and a read of them refuses there.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: tuple[InboxEntry, ...] = ()
    settled: tuple[InboxEntry, ...] = ()
    history_loaded: bool = Field(default=True, exclude=True)
    # Each settled input's id and source, known without its history: the
    # settled record keys name them.
    settled_keys: frozenset[SettledKey] | None = Field(default=None, exclude=True)
    # The settled entries a view read from the store for the Messages it shows.
    held_settled: tuple[InboxEntry, ...] = Field(default=(), exclude=True)

    def without_history(self) -> InboxState:
        if not self.history_loaded and not self.settled:
            return self
        return InboxState(
            entries=self.entries,
            history_loaded=False,
            settled_keys=self.settled_key_set(),
        )

    def settled_key_set(self) -> frozenset[SettledKey]:
        """The id, source and fact name of each settled input."""

        if self.settled_keys is not None:
            return self.settled_keys
        return frozenset(
            (
                entry.message_id,
                entry.source_context_id,
                entry.source_message_id,
                entry.name,
            )
            for entry in self.settled
        )

    def settled_keys_of(
        self, message_ids: frozenset[MessageId]
    ) -> tuple[SettledKey, ...]:
        """The keys of the settled inputs named by these ids or received as them."""

        held = {entry.message_id for entry in self.held_settled}
        return tuple(
            key
            for key in self.settled_key_set()
            if (key[0] in message_ids or key[2] in message_ids) and key[0] not in held
        )

    def holding_settled(self, entries: tuple[InboxEntry, ...]) -> InboxState:
        """This Inbox also holding these settled entries, read from the store."""

        if self.history_loaded or not entries:
            return self
        return InboxState(
            entries=self.entries,
            history_loaded=False,
            settled_keys=self.settled_keys,
            held_settled=(*self.held_settled, *entries),
        )

    def received_sources(self) -> frozenset[SourceRef]:
        """Where each settled input came from."""

        return _key_index(self).sources

    def received_from(
        self, source_context_id: ContextId, source_message_id: MessageId
    ) -> bool:
        """Whether a Message of this source was ever received as an input."""

        return (
            any(
                entry.source_context_id == source_context_id
                and entry.source_message_id == source_message_id
                for entry in self.entries
            )
            or (source_context_id, source_message_id) in self.received_sources()
        )

    def name_of(self, message_id: MessageId) -> MessageName | None:
        """The fact name of this input, live or settled, read without history."""

        entry = self.live(message_id)
        if entry is not None:
            return entry.name
        return _key_index(self).names.get(message_id)

    def ids_named(self, name: MessageName) -> tuple[MessageId, ...]:
        """The inputs of this fact name, live and settled, read without history."""

        live = tuple(entry.message_id for entry in self.entries if entry.name == name)
        settled = _key_index(self).names.items()
        return (*live, *(item for item, named in settled if named == name))

    def source_of(self, message_id: MessageId) -> MessageId | None:
        """The Message this input carries, live or settled, read without history."""

        entry = self.live(message_id)
        if entry is not None:
            return entry.source_message_id
        return _key_index(self).source_ids.get(message_id)

    def live(self, message_id: MessageId) -> InboxEntry | None:
        """The live entry of this input, if it has not settled."""

        position = _live_index(self).get(message_id)
        return None if position is None else self.entries[position]

    def get(self, message_id: MessageId) -> InboxEntry | None:
        """The entry of this input, live or settled."""

        position = _live_index(self).get(message_id)
        if position is not None:
            return self.entries[position]
        if message_id not in _key_index(self).ids:
            return None
        held = next(
            (entry for entry in self.held_settled if entry.message_id == message_id),
            None,
        )
        if held is not None:
            return held
        self._require_history("inbox.settled")
        position = _settled_index(self).at.get(message_id)
        return None if position is None else self.settled[position]

    def received_as(self, source_message_id: MessageId) -> MessageId | None:
        """The input a Message was received as, live or settled, by its source id."""

        live = next(
            (
                entry.message_id
                for entry in reversed(self.entries)
                if entry.source_message_id == source_message_id
            ),
            None,
        )
        if live is not None:
            return live
        return _key_index(self).by_source.get(source_message_id)

    def all_entries(self) -> tuple[InboxEntry, ...]:
        """Every entry, live or settled, in the order the inputs arrived.

        A reader of ended inputs reads them here; on the state a Context
        opens with this refuses, and the reader reads the complete state.
        """

        self._require_history("inbox.settled")
        if not self.settled:
            return self.entries
        return _ALL.of(self, lambda: _settled_index(self).merged(self.entries))

    def received(self, entry: InboxEntry) -> InboxState:
        if entry.message_id in _live_index(self):
            raise ValueError(f"Inbox input already exists: {entry.message_id}")
        return self._with(entries=(*self.entries, entry))

    def replaced(self, replacements: dict[MessageId, InboxEntry]) -> InboxState:
        """This Inbox with some live entries replaced in place."""

        if not replacements:
            return self
        return self._with(
            entries=tuple(
                replacements.get(entry.message_id, entry) for entry in self.entries
            )
        )

    def settle(self, message_ids: frozenset[MessageId]) -> InboxState:
        """This Inbox with some live entries moved to their settled form."""

        if not message_ids:
            return self
        self._require_history("inbox.settle")
        return self._with(
            entries=tuple(
                entry for entry in self.entries if entry.message_id not in message_ids
            ),
            settled=(
                *self.settled,
                *(entry for entry in self.entries if entry.message_id in message_ids),
            ),
        )

    def _with(
        self,
        *,
        entries: tuple[InboxEntry, ...],
        settled: tuple[InboxEntry, ...] | None = None,
    ) -> InboxState:
        return InboxState.model_construct(
            entries=entries,
            settled=self.settled if settled is None else settled,
            history_loaded=self.history_loaded,
            settled_keys=None if settled is not None else self.settled_keys,
            held_settled=self.held_settled,
        )

    def _require_history(self, subject: str) -> None:
        if not self.history_loaded:
            raise ContextHistoryNotLoaded(None, subject)

    def prepare_index(self) -> None:
        _live_index(self)


_LIVE: DerivedIndex[InboxState, dict[MessageId, int]] = DerivedIndex()
# Settled entries are read rarely, so their index is built on the first read.
_SETTLED: DerivedIndex[InboxState, _SettledIndex] = DerivedIndex()
_ALL: DerivedIndex[InboxState, tuple[InboxEntry, ...]] = DerivedIndex()
_KEYS: DerivedIndex[InboxState, _KeyIndex] = DerivedIndex()


@dataclass(frozen=True, slots=True)
class _KeyIndex:
    ids: frozenset[MessageId]
    sources: frozenset[SourceRef]
    names: dict[MessageId, MessageName]
    # The Message each settled input carries, by the input's id.
    source_ids: dict[MessageId, MessageId]
    # The input a Message of another store was received as, by its id there;
    # the latest one when it was received more than once.
    by_source: dict[MessageId, MessageId]


def _key_index(inbox: InboxState) -> _KeyIndex:
    def build() -> _KeyIndex:
        keys = inbox.settled_key_set()
        if inbox.history_loaded:
            arrived = _settled_index(inbox).arrived
        else:
            arrived = ()
        by_source = {key[2]: key[0] for key in keys}
        # Settled in arrival order, the latest receipt of a source wins.
        by_source.update(
            {entry.source_message_id: entry.message_id for entry in arrived}
        )
        return _KeyIndex(
            ids=frozenset(key[0] for key in keys),
            sources=frozenset((key[1], key[2]) for key in keys),
            names={key[0]: key[3] for key in keys},
            source_ids={key[0]: key[2] for key in keys},
            by_source=by_source,
        )

    return _KEYS.of(inbox, build)


@dataclass(frozen=True, slots=True)
class _SettledIndex:
    at: dict[MessageId, int]
    # Settled entries in arrival order; they settle in another.
    arrived: tuple[InboxEntry, ...]
    # The input a Message of another store was received as, by its id there.
    by_source: dict[MessageId, MessageId]

    def merged(self, live: tuple[InboxEntry, ...]) -> tuple[InboxEntry, ...]:
        return tuple(
            heapq.merge(self.arrived, live, key=lambda entry: int(entry.position))
        )


def _live_index(inbox: InboxState) -> dict[MessageId, int]:
    def build() -> dict[MessageId, int]:
        live = {entry.message_id: at for at, entry in enumerate(inbox.entries)}
        if len(live) != len(inbox.entries):
            raise ValueError("Inbox entries require unique Message ids")
        return live

    return _LIVE.of(inbox, build)


def _settled_index(inbox: InboxState) -> _SettledIndex:
    def build() -> _SettledIndex:
        at = {
            entry.message_id: position for position, entry in enumerate(inbox.settled)
        }
        if len(at) != len(inbox.settled):
            raise ValueError("Settled Inbox entries require unique Message ids")
        return _SettledIndex(
            at=at,
            arrived=tuple(sorted(inbox.settled, key=lambda entry: int(entry.position))),
            by_source={
                entry.source_message_id: entry.message_id for entry in inbox.settled
            },
        )

    return _SETTLED.of(inbox, build)


__all__ = ["InboxEntry", "InboxState", "RunDelivery", "SettledKey", "SourceRef"]
