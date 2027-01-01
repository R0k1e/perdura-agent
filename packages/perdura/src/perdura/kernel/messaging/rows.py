"""Objects as rows, and the transaction one Command writes them in.

An object is one row: its kind, its key and its JSON body. The row is the
truth. A Command runs inside the store's own write transaction: it reads the
rows it needs by key or by a declared lookup, writes the rows it changes, and
appends the facts that say why. All of it commits together or not at all, and
what a Command costs depends on the rows it names, never on how many exist.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import ClassVar, Final, NamedTuple, Protocol

from perdura.abi.notice.message import INTERNAL_REVALIDATION_CONTEXT, Message
from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.message_tombstone import MessageTombstone
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel, TypeAdapter

# The one row of this kind says that a store is a Context's, and its key says whose.
CONTEXT_ROW_KIND = "context"
# Stands among the kinds of row for what each commit moves, such as the position.
EVERY_COMMIT: Final = ""
_ESCAPED = re.compile(r"\\(.)", re.DOTALL)


def row_key(*parts: str) -> str:
    """One key of a row's identity parts, unambiguous for any text."""

    return "\0".join(part.replace("\\", "\\\\").replace("\0", "\\0") for part in parts)


def key_parts(key: str) -> tuple[str, ...]:
    """The identity parts `row_key` made this key of."""

    return tuple(
        _ESCAPED.sub(lambda found: "\0" if found[1] == "0" else found[1], part)
        for part in key.split("\0")
    )


class StoredKind[RowT: BaseModel](Protocol):
    """A kind as code that handles rows of any kind sees it.

    It reads rows as what they are and takes any row to store, which it
    refuses when the row is not one of its own.
    """

    @property
    def name(self) -> str: ...

    @property
    def models(self) -> tuple[type[RowT], ...]: ...

    @property
    def lookups(self) -> Mapping[str, Callable[..., str | None]]: ...

    @property
    def body(self) -> object: ...

    def key(self, row: BaseModel) -> str: ...

    def lookup_values(self, row: BaseModel) -> tuple[tuple[str, str], ...]: ...

    def found_by(self, row: BaseModel, lookup: str) -> str | None:
        """The value of one lookup for this row, None if it is not in it."""
        ...

    def parse(self, body: str) -> RowT: ...

    def decode(self, key: str, body: str) -> RowT: ...


class DeclaredKind[RowT: BaseModel](StoredKind[RowT], Protocol):
    """A kind that says whether its rows come to an end."""

    @property
    def unfinished(self) -> tuple[str, str] | None: ...


@dataclass(frozen=True)
class RowKind[RowT: BaseModel]:
    """One kind of object: its row models, its identity and its lookups.

    A lookup names a value rows are found by, such as the Run of an Operation.
    A row whose lookup value is None is not in that lookup, so a lookup such as
    `open` holds only what has not ended and stays small whatever has.
    """

    name: str
    models: tuple[type[RowT], ...]
    identity: Callable[[RowT], tuple[str, ...]]
    # The stored union when a kind has several models; one model needs none.
    annotation: object = None
    lookups: Mapping[str, Callable[[RowT], str | None]] = field(
        default_factory=dict[str, Callable[[RowT], str | None]]
    )

    @property
    def body(self) -> object:
        return self.models[0] if self.annotation is None else self.annotation

    @cached_property
    def adapter(self) -> TypeAdapter[RowT]:
        return TypeAdapter(self.body)

    def _own(self, row: BaseModel) -> RowT:
        for model in self.models:
            if isinstance(row, model):
                return row
        raise TypeError(f"{type(row).__name__} is no row of kind {self.name!r}")

    def key(self, row: BaseModel) -> str:
        return row_key(*self.identity(self._own(row)))

    def lookup_values(self, row: BaseModel) -> tuple[tuple[str, str], ...]:
        own = self._own(row)
        return tuple(
            (name, value)
            for name, value_of in self.lookups.items()
            if (value := value_of(own)) is not None
        )

    def found_by(self, row: BaseModel, lookup: str) -> str | None:
        return self.lookups[lookup](self._own(row))

    def parse(self, body: str) -> RowT:
        # A row is what the Host wrote itself, so rules for a manifest or value
        # somebody hands in do not refuse it.
        return self.adapter.validate_json(body, context=INTERNAL_REVALIDATION_CONTEXT)

    def decode(self, key: str, body: str) -> RowT:
        """Read one stored body, which must name the key it was stored under."""

        row = self.parse(body)
        if self.key(row) != key:
            raise ValueError(
                "A stored row's key does not name its body; "
                f"kind={self.name!r} key={key!r}"
            )
        return row


@dataclass(frozen=True)
class RecordKind[RowT: BaseModel](RowKind[RowT]):
    """A kind whose rows state what is or was, so none of them waits."""

    unfinished: None = field(default=None, init=False)


@dataclass(frozen=True)
class EndingKind[RowT: BaseModel](RowKind[RowT]):
    """A kind whose rows come to an end.

    `unfinished` finds the rows that have not ended, and is how every reader
    asks for them.
    """

    unfinished: tuple[str, str] = field(kw_only=True)

    def __post_init__(self) -> None:
        if self.unfinished[0] not in self.lookups:
            raise ValueError(
                "A kind with an end needs a lookup of what has not ended; "
                f"kind={self.name!r} lookup={self.unfinished[0]!r}"
            )


class KindTable[KindT: StoredKind[BaseModel] = StoredKind[BaseModel]]:
    """The kinds of one store. A row model belongs to exactly one kind."""

    def __init__(self, *kinds: KindT) -> None:
        self.by_name = {kind.name: kind for kind in kinds}
        self._of_model = {model: kind for kind in kinds for model in kind.models}
        if len(self.by_name) != len(kinds) or len(self._of_model) != sum(
            len(kind.models) for kind in kinds
        ):
            raise ValueError("A kind name or a row model is declared twice")

    def __iter__(self) -> Iterator[KindT]:
        return iter(self.by_name.values())

    def named(self, name: str) -> KindT:
        kind = self.by_name.get(name)
        if kind is None:
            raise ValueError(f"A stored row has an unknown kind; kind={name!r}")
        return kind

    def of(self, row: BaseModel) -> KindT:
        return self._of_model[type(row)]


class StoredRow(NamedTuple):
    """One row as the store holds it; `number` is the order it was first put in."""

    number: int
    kind: str
    key: str
    body: str


class RowPage(NamedTuple):
    """Which rows of a kind to read, in the order they were first put."""

    lookup: tuple[str, str] | None = None
    after: int | None = None
    before: int | None = None
    limit: int | None = None
    newest_first: bool = False
    # Rows found by one of these are left out.
    besides: tuple[tuple[str, str], ...] = ()


class RowSet(NamedTuple):
    """The rows a question is about to ask for, named as it will ask for them."""

    # Every row of a kind.
    kinds: tuple[StoredKind[BaseModel], ...] = ()
    # The rows with this lookup value, and those of which only the key is asked.
    lookups: tuple[tuple[StoredKind[BaseModel], str, str], ...] = ()
    keys: tuple[tuple[StoredKind[BaseModel], str, str], ...] = ()
    # One row by its key.
    rows: tuple[tuple[StoredKind[BaseModel], str], ...] = ()


class RowWrites(Protocol):
    """What writes the rows of one store, and reads none."""

    def put(
        self, kind: str, key: str, body: str, lookups: tuple[tuple[str, str], ...]
    ) -> None:
        """Store a row. One equal to the stored row writes nothing."""
        ...

    def delete(self, kind: str, key: str) -> None: ...


class RowStore(RowWrites, Protocol):
    """The rows and facts of one store, inside one SQLite transaction."""

    def get(self, kind: str, key: str) -> StoredRow | None: ...

    def named(self, kind: str, keys: Sequence[str]) -> Iterable[StoredRow]:
        """The rows of a kind that have these keys, in no order."""
        ...

    def select(self, kind: str, page: RowPage) -> Iterable[StoredRow]: ...

    def select_kinds(self, kinds: tuple[str, ...]) -> Iterable[StoredRow]: ...

    def kinds(self) -> Iterable[str]: ...

    def values(self, kind: str, lookup: str) -> Iterable[str]: ...

    def identities(self, kind: str) -> Iterable[str]:
        """The key of every row of a kind, without its body."""
        ...

    def count(self, kind: str, page: RowPage) -> int: ...

    def keys(self, kind: str, lookup: tuple[str, str]) -> Iterable[tuple[int, str]]: ...

    def lookups(self, kind: str, number: int) -> Iterable[tuple[str, str]]:
        """What one row is found by, also when the row itself does not read."""
        ...


def decode_stored[RowT: BaseModel](kind: StoredKind[RowT], stored: StoredRow) -> RowT:
    """The object of one stored row. Damage is no reason to refuse a Command."""

    try:
        return kind.decode(stored.key, stored.body)
    except ValueError as error:
        raise StoredRowInvalid(
            kind=kind.name,
            key=stored.key,
            reason=f"{type(error).__name__}: {error}",
            number=stored.number,
        ) from error


class AskedRows:
    """The rows of a store, for whoever says which kinds of row it asks for.

    A kept answer ends with a commit to a kind it rests on, so nobody else holds
    the store: a read cannot leave out what it asked.
    """

    def __init__(self, store: RowStore, asked: set[str] | None = None) -> None:
        self.__store = store
        # The kinds of row that were asked for, found or not.
        self.asked: set[str] = set() if asked is None else asked

    def of(self, kind: str, *others: str) -> RowStore:
        """The store, asked for rows of these kinds."""

        self.asked.update((kind, *others))
        return self.__store

    def note(self, kind: str) -> None:
        """Something was told from what was read before, or from the position alone."""

        self.asked.add(kind)

    def seen_through(self, view: Callable[[RowStore], RowStore]) -> RowStore:
        """The store as `view` shows it, for a reader that shares `asked`."""

        return view(self.__store)


class RowReader:
    """Typed reads over one store. Each read returns what the store holds now."""

    def __init__(self, store: RowStore, asked: set[str] | None = None) -> None:
        self._rows = AskedRows(store, asked)

    def read_ahead(self, wanted: RowSet) -> None:
        """Whoever can answer all of it at once does; every read answers the same."""

    def get[RowT: BaseModel](self, kind: StoredKind[RowT], *key: str) -> RowT | None:
        stored = self._rows.of(kind.name).get(kind.name, row_key(*key))
        return None if stored is None else self._decode(kind, stored)

    def named[RowT: BaseModel](
        self, kind: StoredKind[RowT], names: Iterable[str]
    ) -> dict[str, RowT]:
        """The rows with these names, by name, for a kind that one name identifies."""

        keys = {row_key(name): name for name in names}
        if not keys:
            return {}
        found = self._rows.of(kind.name).named(kind.name, tuple(keys))
        return {keys[stored.key]: self._decode(kind, stored) for stored in found}

    def number[RowT: BaseModel](self, kind: StoredKind[RowT], *key: str) -> int | None:
        """The order in which this row was first put, also when it is damaged."""

        try:
            stored = self._rows.of(kind.name).get(kind.name, row_key(*key))
        except StoredRowInvalid as damage:
            if damage.number is None:
                raise
            return damage.number
        return None if stored is None else stored.number

    def all[RowT: BaseModel](self, kind: StoredKind[RowT]) -> tuple[RowT, ...]:
        """Every row of a kind. Only for a kind whose rows stay few."""

        return tuple(row for _number, row in self.page(kind, RowPage()))

    def where[RowT: BaseModel](
        self, kind: StoredKind[RowT], lookup: str, value: str
    ) -> tuple[RowT, ...]:
        """The rows whose declared lookup has this value."""

        self._require_lookup(kind, lookup)
        page = RowPage(lookup=(lookup, value))
        return tuple(row for _number, row in self.page(kind, page))

    def figures[RowT: BaseModel, FiguresT: BaseModel](
        self, kind: StoredKind[RowT], model: type[FiguresT]
    ) -> tuple[FiguresT, ...]:
        """What a sum needs of every row of a kind, in no order, without a body."""

        return tuple(
            model.model_validate_json(value)
            for value in self._rows.of(kind.name).values(kind.name, "figures")
        )

    def identities[RowT: BaseModel](
        self, kind: StoredKind[RowT]
    ) -> tuple[tuple[str, ...], ...]:
        """The identity of every row of a kind, in no order, without a body."""

        return tuple(map(key_parts, self._rows.of(kind.name).identities(kind.name)))

    def greatest[RowT: BaseModel](
        self, kind: RowKind[RowT], lookup: str
    ) -> RowT | None:
        """The row with the greatest value of a lookup, the last one of equals.

        A damaged row is passed over.
        """

        self._require_lookup(kind, lookup)
        for value in sorted(
            set(self._rows.of(kind.name).values(kind.name, lookup)), reverse=True
        ):
            if held := self.sound(kind, RowPage(lookup=(lookup, value))):
                return held[-1][1]
        return None

    def count[RowT: BaseModel](
        self,
        kind: StoredKind[RowT],
        lookup: str,
        value: str,
        *,
        after: int | None = None,
        besides: tuple[tuple[str, str], ...] = (),
    ) -> int:
        """How many rows have this lookup value. It reads no row."""

        self._require_lookup(kind, lookup)
        page = RowPage(lookup=(lookup, value), after=after, besides=besides)
        return self._rows.of(kind.name).count(kind.name, page)

    def counts[RowT: BaseModel](
        self, kind: StoredKind[RowT], lookup: str
    ) -> Counter[str]:
        """How many rows each value of a lookup has. It reads no row."""

        self._require_lookup(kind, lookup)
        return Counter(self._rows.of(kind.name).values(kind.name, lookup))

    def keys[RowT: BaseModel](
        self, kind: StoredKind[RowT], lookup: str, value: str
    ) -> tuple[tuple[int, tuple[str, ...]], ...]:
        """The number and the identity of each row, without its body."""

        self._require_lookup(kind, lookup)
        return tuple(
            (number, key_parts(key))
            for number, key in self._rows.of(kind.name).keys(kind.name, (lookup, value))
        )

    def found_by[RowT: BaseModel](
        self, kind: StoredKind[RowT], number: int, lookup: str
    ) -> str | None:
        """The value one row has for a lookup, also when it does not read."""

        self._require_lookup(kind, lookup)
        return dict(self._rows.of(kind.name).lookups(kind.name, number)).get(lookup)

    def _decode[RowT: BaseModel](
        self, kind: StoredKind[RowT], stored: StoredRow
    ) -> RowT:
        return decode_stored(kind, stored)

    def _found[RowT: BaseModel](
        self, kind: StoredKind[RowT], stored: StoredRow, lookup: tuple[str, str] | None
    ) -> RowT:
        """The object of a row found by a lookup, which must say the asked value."""

        row = self._decode(kind, stored)
        if lookup is not None and kind.found_by(row, lookup[0]) != lookup[1]:
            raise StoredRowInvalid(
                kind=kind.name,
                key=stored.key,
                reason=f"Found by {lookup[0]}={lookup[1]!r}, which it does not say",
                number=stored.number,
            )
        return row

    @staticmethod
    def _require_lookup[RowT: BaseModel](kind: StoredKind[RowT], lookup: str) -> None:
        if lookup not in kind.lookups:
            raise ValueError(f"{kind.name!r} declares no lookup {lookup!r}")

    def page[RowT: BaseModel](
        self, kind: StoredKind[RowT], page: RowPage
    ) -> tuple[tuple[int, RowT], ...]:
        """One bounded page of rows, each with the number to continue from."""

        return tuple(
            (stored.number, self._found(kind, stored, page.lookup))
            for stored in self._rows.of(kind.name).select(kind.name, page)
        )

    def stored_by_kind(
        self, *kinds: StoredKind[BaseModel]
    ) -> dict[str, list[StoredRow]]:
        """Every stored row of these kinds, grouped by kind in put order."""

        by_kind: dict[str, list[StoredRow]] = {kind.name: [] for kind in kinds}
        for stored in self._rows.of(*by_kind).select_kinds(tuple(by_kind)):
            by_kind[stored.kind].append(stored)
        for grouped in by_kind.values():
            grouped.sort(key=lambda row: row.number)
        return by_kind

    def readable[RowT: BaseModel](
        self, kind: StoredKind[RowT], page: RowPage
    ) -> tuple[tuple[int, RowT | StoredRowInvalid], ...]:
        """One page of rows, with the damage in the place of each damaged one.

        For a reader whose answer the other rows still give. It says of each
        damaged row that it does not read.
        """

        found: list[tuple[int, RowT | StoredRowInvalid]] = []
        while page.limit is None or page.limit > 0:
            try:
                return (*found, *self.page(kind, page))
            except StoredRowInvalid as damage:
                if (at := damage.number) is None:
                    raise
                # The rows in front of it read; the next page begins behind it.
                sound = self.page(
                    kind,
                    page._replace(after=at)
                    if page.newest_first
                    else page._replace(before=at),
                )
                found += (*sound, (at, damage))
                limit = None if page.limit is None else page.limit - len(sound) - 1
                page = (
                    page._replace(before=at, limit=limit)
                    if page.newest_first
                    else page._replace(after=at, limit=limit)
                )
        return tuple(found)

    def sound[RowT: BaseModel](
        self, kind: StoredKind[RowT], page: RowPage
    ) -> tuple[tuple[int, RowT], ...]:
        """One page of the rows that read; its limit counts only those."""

        found: list[tuple[int, RowT]] = []
        while page.limit is None or len(found) < page.limit:
            rows = self.readable(kind, page)
            found += [
                (number, row)
                for number, row in rows
                if not isinstance(row, StoredRowInvalid)
            ]
            if page.limit is None or len(rows) < page.limit:
                break
            page = (
                page._replace(before=rows[-1][0])
                if page.newest_first
                else page._replace(after=rows[-1][0])
            )
        return tuple(found if page.limit is None else found[: page.limit])

    def sound_where[RowT: BaseModel](
        self, kind: StoredKind[RowT], lookup: str, value: str
    ) -> tuple[RowT, ...]:
        """The rows with this lookup value that read."""

        self._require_lookup(kind, lookup)
        page = RowPage(lookup=(lookup, value))
        return tuple(row for _number, row in self.sound(kind, page))

    def sound_row[RowT: BaseModel](
        self, kind: StoredKind[RowT], *key: str
    ) -> RowT | None:
        """The row, or None when it is absent or does not read."""

        try:
            return self.get(kind, *key)
        except StoredRowInvalid:
            return None


class Transaction(RowReader):
    """What one Command reads and writes. A subclass names its store's kinds.

    A locked database makes the store run the Command again from the start, so
    a Command decides only on its input and on what it reads here.
    """

    kinds: ClassVar[KindTable]
    # What a Command is refused with when the stored rows do not allow it, if
    # the callers of this store tell that from other refusals.
    refusal: ClassVar[type[CommandRefusal] | None] = None

    def __init__(self, store: RowStore, position: LogPosition) -> None:
        super().__init__(store)
        self._writes: RowWrites = store
        self.start_position = position
        self.facts: list[Message] = []
        self.tombstones: list[MessageTombstone] = []
        # The last write of each row: the row, or None once it is deleted.
        self.changes: dict[tuple[str, str], BaseModel | None] = {}

    def put(self, *rows: BaseModel) -> None:
        """Store each row. A row equal to the stored one writes nothing."""

        for row in rows:
            kind = self.kinds.of(row)
            key = kind.key(row)
            body = row.model_dump_json(by_alias=True)
            self._writes.put(kind.name, key, body, kind.lookup_values(row))
            self.changes[kind.name, key] = row

    def delete(self, *rows: BaseModel | None) -> None:
        """Delete these rows; None, a row that was not there, deletes nothing."""

        for row in rows:
            if row is None:
                continue
            kind = self.kinds.of(row)
            key = kind.key(row)
            self._writes.delete(kind.name, key)
            self.changes[kind.name, key] = None

    def discard(self, kind: StoredKind[BaseModel], *key: str) -> None:
        """Delete a row that may be damaged, which `delete` cannot name."""

        self._writes.delete(kind.name, row_key(*key))
        self.changes[kind.name, row_key(*key)] = None

    @property
    def position(self) -> LogPosition:
        """The position of the last fact, those of this Command included."""

        return LogPosition(self.start_position + len(self.facts))

    def append(self, message: Message) -> LogPosition:
        """Append one fact; the position it is committed at."""

        self.facts.append(message)
        return self.position


__all__ = [
    "CONTEXT_ROW_KIND",
    "EVERY_COMMIT",
    "AskedRows",
    "DeclaredKind",
    "EndingKind",
    "KindTable",
    "RecordKind",
    "RowKind",
    "RowPage",
    "RowReader",
    "RowSet",
    "RowStore",
    "StoredKind",
    "StoredRow",
    "Transaction",
    "decode_stored",
    "key_parts",
    "row_key",
]
