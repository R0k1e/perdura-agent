"""Instance usage by Context and hour, kept in a bounded jsonl file pair.

A bucket holds the absolute totals of the model calls one Context completed in
one hour, computed from its committed Inference turns. The running Host appends
the buckets that changed; a later line for the same bucket replaces an earlier
one. The all-time totals are never read from here: they come from committed
Context state, and this file serves time windows and long-run curves.

A bucket with `failed_calls` counts every provider call. One without it was
written by an earlier build: it counts one call per request and only the tokens
of the request's last call. A Host recomputes the hours it still adds turns to,
so older lines keep the count they were written with.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from threading import Lock
from typing import IO, NamedTuple

from loguru import logger
from perdura.abi.observability import FailedModelCallsView, MeasuredCostView
from perdura.abi.plugin.provider import CostBasis
from perdura.kernel.context.code_run_state import InferenceTurnRecord
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import TURN
from perdura.kernel.execution.usage import (
    ModelCall,
    ModelPrices,
    UsageTally,
    turn_calls,
)
from perdura.kernel.messaging.rows import RowPage
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, ValidationError

USAGE_FILE_NAME = "usage.jsonl"
HOUR_SECONDS = 3600
_TURN_PAGE = 200

type BucketKey = tuple[ContextId, int]


def resolve_usage_file_path(instance_dir: Path) -> Path:
    """Return the active usage file; it sits beside the diagnostics file."""
    return instance_dir / "_instance" / "logs" / USAGE_FILE_NAME


def rotated_path(path: Path) -> Path:
    return path.with_name(f"{path.stem}.1{path.suffix}")


def read_lines(path: Path) -> tuple[str, ...]:
    """The lines of the pair, the older generation first."""
    lines: list[str] = []
    for source in (rotated_path(path), path):
        try:
            lines.extend(
                source.read_text(encoding="utf-8", errors="replace").splitlines()
            )
        except FileNotFoundError:
            continue
    return tuple(lines)


def active_line_count(path: Path) -> int:
    """Count the lines of the active file, ending a torn last line first."""
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return 0
    if content and not content.endswith(b"\n"):
        with path.open("ab") as handle:
            handle.write(b"\n")
        return content.count(b"\n") + 1
    return content.count(b"\n")


class UsageSums(BaseModel):
    """What some calls spent, as an hour of the file states it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_calls: int = 0
    unmeasured_calls: int | None = None
    # Calls that gave their request no answer; the sums here include them.
    failed_calls: FailedModelCallsView | None = None
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    output_tokens: int = 0
    # The sum of the calls that have a cost; unpriced calls are counted.
    priced_cost: float = 0.0
    unpriced_calls: int = 0
    estimated: bool = False

    @property
    def measured_cost(self) -> MeasuredCostView:
        """The cost without unmeasured calls, when every other call has one."""

        if self.model_calls <= (self.unmeasured_calls or 0) or self.unpriced_calls > (
            self.unmeasured_calls or 0
        ):
            return MeasuredCostView()
        return MeasuredCostView(
            total_cost=self.priced_cost,
            cost_basis=CostBasis.ESTIMATED if self.estimated else CostBasis.PRICE_TABLE,
        )


class UsageBucket(UsageSums):
    context_id: ContextId
    # The epoch second the hour starts.
    hour: int

    @property
    def key(self) -> BucketKey:
        return (self.context_id, self.hour)


class OutsideCalls(BaseModel):
    """The calls one model test made: no Context recorded them.

    Each line adds its calls, so a command beside a running Host can append one.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    at: float
    calls: tuple[ModelCall, ...]


def hour_of(at: float) -> int:
    return int(at // HOUR_SECONDS) * HOUR_SECONDS


class GainedTurns(NamedTuple):
    """The model turns of every hour, from the first that gained one, whole."""

    turns: tuple[InferenceTurnRecord, ...]
    # The row number of the newest turn.
    newest: int


def _gained_turns(
    rows: ContextRows, *, after: int | None, since: int
) -> GainedTurns | None:
    """The hours that gained turns after row `after`, None when none did.

    Without `after`, every hour from `since` counts as one that gained.
    """

    if after is None:
        gained = rows.page(TURN, RowPage(limit=1, newest_first=True))
    else:
        gained = rows.page(TURN, RowPage(after=after))
        since = min((hour_of(turn.completed_at) for _, turn in gained), default=since)
    if not gained:
        return None
    found: list[InferenceTurnRecord] = []
    before: int | None = None
    while page := rows.page(
        TURN, RowPage(before=before, limit=_TURN_PAGE, newest_first=True)
    ):
        found.extend(turn for _number, turn in page if turn.completed_at >= since)
        # Turns are recorded in completion order, so a whole earlier hour ends
        # the search.
        if page[-1][1].completed_at < since - HOUR_SECONDS:
            break
        before = page[-1][0]
    return GainedTurns(tuple(found), gained[-1][0])


def usage_sums(calls: Iterable[ModelCall], prices: ModelPrices) -> UsageSums:
    tally = UsageTally()
    tally.add_calls(calls)
    spend = tally.spend(prices)
    usage = spend.usage
    priced = tally.priced(prices)
    return UsageSums(
        model_calls=spend.model_calls,
        unmeasured_calls=spend.unmeasured_calls,
        failed_calls=spend.failed,
        input_tokens=usage.input_tokens or 0,
        cached_input_tokens=usage.cached_input_tokens or 0,
        cache_write_input_tokens=usage.cache_write_input_tokens or 0,
        output_tokens=usage.output_tokens or 0,
        priced_cost=sum(part.total_cost for _, part in priced),
        unpriced_calls=sum(
            total.calls for total, part in priced if part.cost_basis is CostBasis.NONE
        ),
        estimated=any(part.cost_basis is CostBasis.ESTIMATED for _, part in priced),
    )


@contextmanager
def _writing(path: Path) -> Iterator[IO[str]]:
    """The active file, open for one writer among all processes.

    Compaction empties this file and never replaces it, so every writer locks
    the same one.
    """
    path.parent.mkdir(exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        # Closing the file ends the lock, after the last line is written.
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield handle


def append_outside_calls(path: Path, made: OutsideCalls) -> None:
    """Add one line; a failed write is logged and never fails the test."""
    try:
        with _writing(path) as handle:
            handle.write(made.model_dump_json() + "\n")
    except OSError as error:
        logger.error("Calls of a model test were not written: {}", error)


def read_outside_calls(path: Path) -> tuple[OutsideCalls, ...]:
    made: list[OutsideCalls] = []
    # A stop during compaction leaves a line in both files.
    for line in dict.fromkeys(read_lines(path)):
        try:
            made.append(OutsideCalls.model_validate_json(line))
        except ValidationError:
            continue  # A bucket, or a torn line.
    return tuple(made)


def read_usage_buckets(path: Path) -> dict[BucketKey, UsageBucket]:
    """The latest value of every bucket the pair retains."""
    latest: dict[BucketKey, UsageBucket] = {}
    for line in read_lines(path):
        try:
            bucket = UsageBucket.model_validate_json(line)
        except ValidationError:
            # A torn line from an interrupted write is not a bucket.
            continue
        latest[bucket.key] = bucket
    return latest


class UsageLedger:
    """The running Host's buckets: what the file holds and what is still pending.

    Each file of the pair holds at most `max_buckets` lines. When the active one
    is full, the older one becomes the newest `max_buckets` distinct buckets of
    both, so the pair never grows beyond twice that.
    """

    def __init__(self, path: Path, *, max_buckets: int, started_at: float) -> None:
        if max_buckets < 1:
            raise ValueError(f"UsageLedger: max_buckets must be >= 1; {max_buckets!r}")
        self._path = path
        self._max = max_buckets
        # A turn that completed before this was never seen by this Host run.
        self._since_hour = hour_of(started_at) - HOUR_SECONDS
        self._lock = Lock()
        self._written: dict[BucketKey, UsageBucket] | None = None
        self._pending: dict[BucketKey, UsageBucket] = {}
        # The row number of the newest turn counted of each Context.
        self._seen: dict[ContextId, int] = {}
        self._active_lines: int | None = None

    def gained_since(
        self, context_id: ContextId
    ) -> Callable[[ContextRows], GainedTurns | None]:
        """What to ask a Context for the turns no bucket here counts yet."""

        with self._lock:
            if (seen := self._seen.get(context_id)) is not None:
                return partial(_gained_turns, after=seen, since=self._since_hour)
            newest = max(
                (hour for owner, hour in self._load() if owner == context_id),
                default=self._since_hour,
            )
        return partial(_gained_turns, after=None, since=min(newest, self._since_hour))

    def visit(
        self, context_id: ContextId, gained: GainedTurns | None, prices: ModelPrices
    ) -> None:
        """Recompute the hours that gained turns since the last visit."""

        if gained is None:
            return
        by_hour: dict[int, list[InferenceTurnRecord]] = {}
        for turn in gained.turns:
            by_hour.setdefault(hour_of(turn.completed_at), []).append(turn)
        with self._lock:
            if (seen := self._seen.get(context_id)) is not None and (
                seen >= gained.newest
            ):
                # Another visit counted a later answer of the Context.
                return
            written = self._load()
            for hour, turns in by_hour.items():
                bucket = UsageBucket(
                    context_id=context_id,
                    hour=hour,
                    **dict(
                        usage_sums(
                            (call for turn in turns for call in turn_calls(turn)),
                            prices,
                        )
                    ),
                )
                if written.get(bucket.key) == bucket:
                    self._pending.pop(bucket.key, None)
                else:
                    self._pending[bucket.key] = bucket
            self._seen[context_id] = gained.newest

    def latest(self) -> Mapping[BucketKey, UsageBucket]:
        """Every retained bucket, including the ones not written yet."""
        with self._lock:
            return self._load() | self._pending

    def flush(self) -> None:
        """Append the changed buckets; a failed write keeps them pending."""
        with self._lock:
            if not self._pending:
                return
            written = self._load()
            try:
                with _writing(self._path) as handle:
                    if self._active_lines is None:
                        self._active_lines = active_line_count(self._path)
                    if self._active_lines + len(self._pending) > self._max:
                        self._compact(written, handle)
                    handle.writelines(
                        bucket.model_dump_json() + "\n"
                        for bucket in self._pending.values()
                    )
            except OSError as error:
                logger.error("Usage buckets were not written: {}", error)
                return
            self._active_lines += len(self._pending)
            written.update(self._pending)
            self._pending.clear()

    def _load(self) -> dict[BucketKey, UsageBucket]:
        if self._written is None:
            self._written = read_usage_buckets(self._path)
        return self._written

    def _compact(self, written: dict[BucketKey, UsageBucket], active: IO[str]) -> None:
        kept = sorted(written.values(), key=lambda bucket: bucket.hour)[-self._max :]
        staged = self._path.with_name(f"{self._path.name}.tmp")
        staged.write_text(
            "".join(
                line.model_dump_json() + "\n"
                for line in (*kept, *read_outside_calls(self._path))
            ),
            encoding="utf-8",
        )
        os.replace(staged, rotated_path(self._path))
        active.truncate(0)
        self._active_lines = 0
        written.clear()
        written.update((bucket.key, bucket) for bucket in kept)


__all__ = [
    "HOUR_SECONDS",
    "USAGE_FILE_NAME",
    "BucketKey",
    "GainedTurns",
    "OutsideCalls",
    "UsageBucket",
    "UsageLedger",
    "UsageSums",
    "active_line_count",
    "append_outside_calls",
    "hour_of",
    "read_lines",
    "read_outside_calls",
    "read_usage_buckets",
    "resolve_usage_file_path",
    "rotated_path",
    "usage_sums",
]
