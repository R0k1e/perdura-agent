"""How anything outside a Command reads a Context: by asking its rows.

A question is a plain function of the rows. It is answered from the store at one
committed position, on a thread, whether or not the Context has an owner. It
returns values and keeps nothing: a caller that needs a later answer asks again.
Whoever answers may keep the answer to a `StandingQuestion` while it holds.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import NamedTuple, Protocol, TypeGuard

from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.archived_code_run import ArchivedCodeRun, ArchivedTurn
from perdura.kernel.context.code_run_state import CodeRunId, NamespaceChange
from perdura.kernel.context.messages import ContextOpened
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.namespace_rows import NamespaceWindow
from perdura.kernel.context.rows import context_of
from perdura.kernel.messaging.message_log import (
    MessageLogPage,
    MessageTimeKey,
    PositionedMessage,
    StoredRowInvalid,
)
from perdura.kernel.messaging.rows import (
    CONTEXT_ROW_KIND,
    EVERY_COMMIT,
    RowKind,
    RowPage,
    RowReader,
    RowSet,
    RowStore,
    StoredKind,
    StoredRow,
)
from perdura.primitive.identities import ContextId, LogPosition, MessageId, OccurredAt
from pydantic import BaseModel

# How many rows one page looks at when it leaves rows out.
_SCAN_PAGES = 8


class ContextFacts(Protocol):
    """The log of one Context, up to the position of its rows."""

    def archived_turn(self, archive: ArchivedCodeRun) -> ArchivedTurn | None: ...

    def message(self, message_id: MessageId) -> PositionedMessage | None: ...

    def namespace_changes(
        self, settlement: MessageId
    ) -> tuple[tuple[CodeRunId, NamespaceChange], ...]: ...

    def step_namespace(
        self, archive: ArchivedCodeRun, settled: MessageId
    ) -> NamespaceWindow | None: ...

    def prompt_sections(
        self, ids: tuple[MessageId, ...]
    ) -> dict[MessageId, dict[str, int]]: ...

    def positions(
        self, message_ids: tuple[MessageId, ...], *, through: LogPosition
    ) -> Mapping[MessageId, int]: ...

    def named_before_time(
        self,
        name: MessageName,
        *,
        high_water: LogPosition,
        before: MessageTimeKey | None,
        limit: int,
        not_before: OccurredAt | None = None,
    ) -> MessageLogPage: ...


class ContextRows(RowReader):
    """The rows of one Context at one committed position."""

    def __init__(
        self,
        store: RowStore,
        position: LogPosition,
        *,
        asked: set[str] | None = None,
        answers: StandingAnswers | None = None,
        besides: str | None = None,
        facts: ContextFacts | None = None,
        read_ahead: Callable[[RowSet], None] | None = None,
    ) -> None:
        super().__init__(store, asked)
        self._read_ahead = read_ahead
        self._facts = facts
        self._position = position
        # Only answers of this very position are of these rows.
        self._answers = (
            answers if answers is not None and answers.are_of(position) else None
        )
        # The kind that a view shows otherwise than the store.
        self._besides = besides
        self._context: ContextMetadata | None = None
        self._decoded: dict[tuple[str, str], tuple[StoredRow, BaseModel]] = {}

    def _decode[RowT: BaseModel](
        self, kind: StoredKind[RowT], stored: StoredRow
    ) -> RowT:
        """A row that the store hands out again is decoded once."""

        before, row = self._decoded.get((stored.kind, stored.key), (None, None))
        if before is not stored or not isinstance(row, kind.models):
            row = super()._decode(kind, stored)
            self._decoded[stored.kind, stored.key] = stored, row
        return row

    def read_ahead(self, wanted: RowSet) -> None:
        if self._read_ahead is not None:
            self._read_ahead(wanted)

    def get[RowT: BaseModel](self, kind: StoredKind[RowT], *key: str) -> RowT | None:
        with self._meeting_damage():
            return super().get(kind, *key)

    def page[RowT: BaseModel](
        self, kind: StoredKind[RowT], page: RowPage
    ) -> tuple[tuple[int, RowT], ...]:
        with self._meeting_damage():
            return super().page(kind, page)

    @contextmanager
    def _meeting_damage(self) -> Iterator[None]:
        """No commit tells of damage, so what was kept may rest on the row as it was."""

        try:
            yield
        except StoredRowInvalid:
            if self._answers is not None:
                self._answers.forget()
            raise

    @property
    def position(self) -> LogPosition:
        self._rows.note(EVERY_COMMIT)
        return self._position

    def seen_through(
        self, view: Callable[[RowStore], RowStore], kind: str | None = None
    ) -> ContextRows:
        """The same position, as `view` shows its rows, or those of one `kind`."""

        return ContextRows(
            self._rows.seen_through(view),
            self._position,
            asked=self._rows.asked,
            answers=None if kind is None else self._answers,
            besides=kind,
            facts=self._facts,
            read_ahead=self._read_ahead,
        )

    def prompt_sections(
        self, ids: tuple[MessageId, ...]
    ) -> dict[MessageId, dict[str, int]]:
        if self._facts is None or not ids:
            return {}
        return self.facts.prompt_sections(ids)

    @property
    def facts(self) -> ContextFacts:
        """The log beside the rows, for whoever was given both."""

        if self._facts is None:
            raise ValueError("These rows were read without their log")
        self._rows.note(EVERY_COMMIT)
        return self._facts

    @property
    def context(self) -> ContextMetadata:
        self._rows.note(CONTEXT_ROW_KIND)
        if self._context is None:
            self._context = context_of(self)
        return self._context

    @property
    def opened_at(self) -> OccurredAt | None:
        """When the Context opened, if it has."""

        opened = self.context.opened_message_id
        if opened is None:
            return None
        fact = self.facts.message(opened)
        if fact is None or not (
            isinstance(said := fact[2].data, ContextOpened)
            and said.context_id == self.context.context_id
        ):
            raise StoredRowInvalid(
                kind=CONTEXT_ROW_KIND,
                key=str(self.context.context_id),
                reason=f"The log holds no opening under {opened!r}",
            )
        return fact[2].meta.at

    def standing[AnswerT](self, question: StandingQuestion[AnswerT]) -> AnswerT:
        """The kept answer, or the one these rows give, which is kept."""

        if self._answers is None:
            return question.ask(self)
        kept = self._answers.find(question, besides=self._besides)
        if kept is not None:
            self._rows.asked |= kept.asked
            return kept.answer
        before = frozenset(self._rows.asked)
        self._rows.asked.clear()
        try:
            answer = question.ask(self)
            if self._besides not in self._rows.asked:
                self._answers.keep(
                    KeptAnswer(question, answer, frozenset(self._rows.asked))
                )
        finally:
            # A question around this one rests on what both of them read.
            self._rows.asked |= before
        return answer


@dataclass(frozen=True, slots=True)
class StandingQuestion[AnswerT]:
    """A question that is asked again after every commit.

    Its answer is an immutable value that rests on the rows alone, not on the
    time or on who asks. It holds until a commit writes a kind of row that it
    read, so whoever answers may keep it that long.
    """

    ask: Callable[[ContextRows], AnswerT]

    def __call__(self, rows: ContextRows) -> AnswerT:
        return rows.standing(self)


@dataclass(frozen=True, slots=True)
class KeptAnswer[AnswerT]:
    question: Callable[[ContextRows], AnswerT]
    answer: AnswerT
    # The kinds of row it rests on.
    asked: frozenset[str]


class StandingAnswers:
    """What the standing questions to a Context are answered at one position.

    Without a position they are those of the first rows that are asked. Two
    threads may ask at once: one operation on a dictionary decides.
    """

    def __init__(
        self,
        position: LogPosition | None = None,
        kept: Iterable[KeptAnswer[object]] = (),
    ) -> None:
        self._position = {} if position is None else {"position": position}
        self._kept: dict[object, KeptAnswer[object]] = {
            item.question: item for item in kept
        }
        self._forgets = False

    def are_of(self, position: LogPosition) -> bool:
        return self._position.setdefault("position", position) == position

    def find[AnswerT](
        self, question: Callable[[ContextRows], AnswerT], *, besides: str | None = None
    ) -> KeptAnswer[AnswerT] | None:
        """The answer, unless it rests on the rows of the kind `besides`."""

        kept = self._kept.get(question)
        return kept if _answers(kept, question) and besides not in kept.asked else None

    def keep(self, kept: KeptAnswer[object]) -> None:
        if not self._forgets:
            self._kept[kept.question] = kept

    def forget(self) -> None:
        """Keep nothing until the next commit: a row turned out to be damaged."""

        self._forgets = True
        self._kept.clear()

    def after(self, written: Collection[str], position: LogPosition) -> StandingAnswers:
        """Those that still hold after a commit wrote these kinds of row."""

        return StandingAnswers(
            position,
            (
                item
                for item in tuple(self._kept.values())
                if item.asked.isdisjoint(written) and EVERY_COMMIT not in item.asked
            ),
        )


def _answers[AnswerT](
    kept: KeptAnswer[object] | None, question: Callable[[ContextRows], AnswerT]
) -> TypeGuard[KeptAnswer[AnswerT]]:
    return kept is not None and kept.question is question


class ContextReads(Protocol):
    """Whoever can put a question to a Context."""

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        """Answer one question at one position. It opens no owner."""
        ...


class Page[RowT: BaseModel](NamedTuple):
    """Part of a long list, newest first.

    `before` continues it, and is None once nothing older is left. A page can
    hold fewer rows than asked for, even none, and still have a rest.
    """

    rows: tuple[RowT, ...]
    before: int | None


def newest_page[RowT: BaseModel](
    rows: RowReader,
    kind: RowKind[RowT],
    *,
    limit: int,
    before: int | None = None,
    lookup: tuple[str, str] | None = None,
    keep: Callable[[RowT], bool] | None = None,
) -> Page[RowT]:
    """The newest rows older than `before`, at most `limit` of them.

    `keep` leaves rows out. It bounds what one page reads, so a list that
    leaves most rows out still answers quickly.
    """

    if limit < 1:
        raise ValueError(f"A page holds at least one row; limit={limit}")
    found: list[RowT] = []
    for _ in range(1 if keep is None else _SCAN_PAGES):
        read = rows.page(
            kind,
            RowPage(lookup=lookup, before=before, limit=limit + 1, newest_first=True),
        )
        for number, row in read[:limit]:
            before = number
            if keep is None or keep(row):
                found.append(row)
                if len(found) == limit:
                    break
        if not read or (len(read) <= limit and before == read[-1][0]):
            return Page(tuple(found), None)
        if len(found) == limit:
            break
    return Page(tuple(found), before)


__all__ = [
    "ContextReads",
    "ContextRows",
    "KeptAnswer",
    "Page",
    "StandingAnswers",
    "StandingQuestion",
    "newest_page",
]
