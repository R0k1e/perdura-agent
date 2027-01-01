"""Sample what the Instance holds in memory and on disk, and keep the curve.

One sample is one line of a bounded jsonl file pair. A sample measures the
Contexts that are open without loading anything; a Context that is not open
contributes only its database size, every half hour. Figures of an open Context
whose log has not moved are reused, so an idle Instance costs a few `stat`s.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol

from anyio import (
    CancelScope,
    ClosedResourceError,
    EndOfStream,
    create_task_group,
    sleep,
    to_thread,
)
from loguru import logger
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_message_log_path,
)
from perdura.infra.telemetry.usage_file import (
    BucketKey,
    UsageBucket,
    UsageLedger,
    active_line_count,
    read_lines,
    rotated_path,
)
from perdura.kernel.actor.log_advance import ContextChangeSubscription
from perdura.kernel.context.maintenance_effect import context_tokens
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.rows import context_of
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.primitive.identities import ContextId, LogPosition
from pydantic import BaseModel, ConfigDict, ValidationError

RESOURCE_FILE_NAME = "resources.jsonl"
RESOURCE_GENERATION_MAX_BYTES = 32 * 1024 * 1024
SAMPLE_INTERVAL_SECONDS = 60.0
CLOSED_CONTEXT_SAMPLE_SECONDS = 1800.0
# The Host budgets a request at this many characters per token.


def resolve_resource_file_path(instance_dir: Path) -> Path:
    """Return the active resource file; it sits beside the diagnostics file."""
    return instance_dir / "_instance" / "logs" / RESOURCE_FILE_NAME


class ContextResourceSample(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    # Absent when it could not be read.
    db_bytes: int | None = None
    # These too for a Context that is not open.
    cas_bytes: int | None = None
    records: int | None = None
    context_tokens: int | None = None


class ResourceSample(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    at: float
    host_rss_bytes: int
    children_rss_bytes: int
    instance_db_bytes: int | None = None
    contexts: dict[ContextId, ContextResourceSample]


def read_resource_samples(path: Path) -> tuple[ResourceSample, ...]:
    samples: list[ResourceSample] = []
    for line in read_lines(path):
        try:
            samples.append(ResourceSample.model_validate_json(line))
        except ValidationError:
            continue
    return tuple(samples)


class ResourceSampleFile:
    """Append samples; a full generation replaces the one rotated file."""

    def __init__(
        self,
        path: Path,
        *,
        max_samples: int,
        max_bytes: int = RESOURCE_GENERATION_MAX_BYTES,
    ) -> None:
        if max_samples < 1 or max_bytes < 1:
            raise ValueError("ResourceSampleFile bounds must be positive")
        self._path = path
        self._max_samples = max_samples
        self._max_bytes = max_bytes
        self._samples: int | None = None

    def append(self, sample: ResourceSample) -> None:
        line = sample.model_dump_json(exclude_none=True) + "\n"
        try:
            self._path.parent.mkdir(exist_ok=True)
            if self._samples is None:
                self._samples = active_line_count(self._path)
            if self._samples >= self._max_samples or (
                self._samples
                and self._path.stat().st_size + len(line) > self._max_bytes
            ):
                self._path.replace(rotated_path(self._path))
                self._samples = 0
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError as error:
            logger.error("A resource sample was not written: {}", error)
            return
        self._samples += 1


def _store_bytes(database: Path | str) -> int | None:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += os.stat(f"{database}{suffix}").st_size
        except FileNotFoundError:
            continue
        except OSError:
            return None
    return total


def _record_count(database: Path) -> int | None:
    try:
        connection = sqlite3.connect(
            f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=0.1
        )
        try:
            row = connection.execute("SELECT COUNT(*) FROM object").fetchone()
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        return None
    return int(row[0] or 0)


class _ContentSizes:
    """Bytes of a content store, re-listing only directories that changed."""

    def __init__(self) -> None:
        self._directories: dict[str, tuple[int, int]] = {}

    def measure(self, content: Path) -> int | None:
        total = 0
        if not os.path.lexists(content):
            return total
        try:
            with os.scandir(content) as children:
                for child in children:
                    if not child.is_dir(follow_symlinks=False):
                        continue
                    changed = child.stat(follow_symlinks=False).st_mtime_ns
                    known = self._directories.get(child.path)
                    if known is None or known[0] != changed:
                        known = (changed, _directory_bytes(child.path))
                        self._directories[child.path] = known
                    total += known[1]
        except OSError:
            return None
        return total


def _directory_bytes(path: str) -> int:
    with os.scandir(path) as entries:
        return sum(
            entry.stat(follow_symlinks=False).st_size
            for entry in entries
            if entry.is_file(follow_symlinks=False)
        )


class ResidentContexts(ContextReads, Protocol):
    def open_position(self, context_id: ContextId) -> LogPosition | None:
        """Up to where an open Context has committed; None when it is not open."""
        ...

    def reading_store(self, context_id: ContextId) -> AbstractContextManager[None]:
        """Held while the Context's store is open for a read of one's own."""
        ...

    def subscribe_changes(self) -> ContextChangeSubscription: ...


def ready_context_ids(directory: ContextDirectory) -> tuple[ContextId, ...]:
    return tuple(
        entry.intent.context_id
        for entry in directory.entries
        if entry.phase is ContextProvisioningPhase.READY
    )


@dataclass(frozen=True)
class _Open:
    context_id: ContextId
    position: int
    context_tokens: int


@dataclass(frozen=True)
class _Measured:
    """The figures of an open Context at one log position."""

    position: int
    context_tokens: int
    database: str
    cas_bytes: int | None
    records: int | None


def _opened(rows: ContextRows) -> _Open:
    return _Open(
        context_id=context_of(rows).context_id,
        position=int(rows.position),
        context_tokens=context_tokens(read_sections(rows)),
    )


class ResourceSampler:
    def __init__(
        self,
        *,
        instance_root: Path,
        contexts: ResidentContexts,
        directory: Callable[[], ContextDirectory],
        process_rss: Callable[[], tuple[int, int]],
        clock: Callable[[], float],
    ) -> None:
        self._instance_root = instance_root
        self._contexts = contexts
        self._directory = directory
        self._process_rss = process_rss
        self._clock = clock
        self._content = _ContentSizes()
        self._measured: dict[ContextId, _Measured] = {}
        self._closed_sampled_at: dict[ContextId, float] = {}

    async def sample(self, *, include_closed: bool = True) -> ResourceSample:
        """Measure now; a sample that is not kept leaves closed Contexts out."""
        at = self._clock()
        opened: list[_Open] = []
        closed: list[ContextId] = []
        for context_id in ready_context_ids(self._directory()):
            if await self._measured_open(context_id, opened):
                continue
            if include_closed:
                last = self._closed_sampled_at.get(context_id)
                if last is None or at - last >= CLOSED_CONTEXT_SAMPLE_SECONDS:
                    self._closed_sampled_at[context_id] = at
                    closed.append(context_id)
        return await to_thread.run_sync(
            partial(self._measure, at, tuple(opened), tuple(closed))
        )

    async def _measured_open(self, context_id: ContextId, opened: list[_Open]) -> bool:
        """Read what an open Context holds; say whether there was one to read."""

        position = self._contexts.open_position(context_id)
        if position is None:
            return False
        known = self._measured.get(context_id)
        if known is not None and known.position == position:
            opened.append(_Open(context_id, known.position, known.context_tokens))
            return True
        try:
            opened.append(await self._contexts.read(context_id, _opened))
        except ContextRuntimeUnavailableError:
            # Its size is all that is left to measure.
            return False
        return True

    def _records(self, context_id: ContextId, database: Path) -> int | None:
        try:
            with self._contexts.reading_store(context_id):
                return _record_count(database)
        except ContextRuntimeUnavailableError:
            return None

    def _measure(
        self, at: float, opened: tuple[_Open, ...], closed: tuple[ContextId, ...]
    ) -> ResourceSample:
        contexts: dict[ContextId, ContextResourceSample] = {}
        for item in opened:
            known = self._measured.get(item.context_id)
            if known is None or known.position != item.position:
                database = context_store_path(self._instance_root, item.context_id)
                content = (
                    context_resources_root(self._instance_root, item.context_id)
                    / "sha256"
                )
                known = _Measured(
                    item.position,
                    item.context_tokens,
                    str(database),
                    self._content.measure(content),
                    self._records(item.context_id, database),
                )
                self._measured[item.context_id] = known
            contexts[item.context_id] = ContextResourceSample(
                db_bytes=_store_bytes(known.database),
                cas_bytes=known.cas_bytes,
                records=known.records,
                context_tokens=item.context_tokens,
            )
        for context_id in closed:
            contexts[context_id] = ContextResourceSample(
                db_bytes=_store_bytes(
                    context_store_path(self._instance_root, context_id)
                )
            )
        host, children = self._process_rss()
        return ResourceSample(
            at=at,
            host_rss_bytes=host,
            children_rss_bytes=children,
            instance_db_bytes=_store_bytes(
                instance_message_log_path(self._instance_root)
            ),
            contexts=contexts,
        )


class HostObservation:
    """The running Host's usage ledger and resource curve.

    Turns are read from the rows of the Contexts that are open as their logs
    move; every interval the changed buckets and one resource sample are written.
    Nothing here may stop the Host.
    """

    def __init__(
        self,
        *,
        ledger: UsageLedger,
        sampler: ResourceSampler,
        samples: ResourceSampleFile,
        samples_path: Path,
        contexts: ResidentContexts,
        directory: Callable[[], ContextDirectory],
        prices: Callable[[], ModelPrices],
        storage_guard: Callable[[], object],
        interval_seconds: float = SAMPLE_INTERVAL_SECONDS,
    ) -> None:
        self._ledger = ledger
        self._sampler = sampler
        self._samples = samples
        self._samples_path = samples_path
        self._contexts = contexts
        self._directory = directory
        self._read_prices = prices
        self._prices = ModelPrices()
        # Refuses once the Instance root this Host owns is gone.
        self._storage_guard = storage_guard
        self._interval = interval_seconds
        self._visited: dict[ContextId, LogPosition] = {}

    async def run(self) -> None:
        subscription = self._contexts.subscribe_changes()
        try:
            # Read the retained buckets off the event loop once.
            await to_thread.run_sync(self._ledger.latest)
            async with create_task_group() as tasks:
                tasks.start_soon(self._follow, subscription)
                while True:
                    await self._tick()
                    await sleep(self._interval)
        finally:
            with CancelScope(shield=True):
                try:
                    await self._visit_all()
                    self._storage_guard()
                    await to_thread.run_sync(self._ledger.flush)
                    # The curve ends where the Host stopped, however briefly
                    # it ran.
                    sample = await self._sampler.sample(include_closed=False)
                    await to_thread.run_sync(self._samples.append, sample)
                except Exception:
                    logger.exception("The last observation was not written")
                await subscription.aclose()

    async def usage_buckets(self) -> Mapping[BucketKey, UsageBucket]:
        """Every bucket, including what completed since the last write."""
        await self._visit_all()
        return self._ledger.latest()

    async def resource_samples(self) -> tuple[ResourceSample, ...]:
        """The retained curve and one sample taken now."""
        retained = await to_thread.run_sync(read_resource_samples, self._samples_path)
        now = await self._sampler.sample(include_closed=False)
        return (*retained, now)

    async def _refresh_prices(self) -> None:
        try:
            self._prices = await to_thread.run_sync(self._read_prices)
        except Exception:
            logger.exception("Model prices for usage buckets were not read")

    async def _follow(self, subscription: ContextChangeSubscription) -> None:
        while True:
            try:
                changes = await subscription.receive()
            except (EndOfStream, ClosedResourceError):
                return
            for context_id in changes.contexts:
                await self._visit(context_id)
            await sleep(1.0)

    async def _visit(self, context_id: ContextId) -> None:
        try:
            position = self._contexts.open_position(context_id)
            if position is None or position == self._visited.get(context_id):
                return
            gained = await self._contexts.read(
                context_id, self._ledger.gained_since(context_id)
            )
            if gained is not None and gained.turns:
                # The price table is part of a provider's library: only a turn
                # to count is a reason to load it.
                await self._refresh_prices()
            await to_thread.run_sync(
                self._ledger.visit, context_id, gained, self._prices
            )
            # Read before the question was asked, so nothing later is missed.
            self._visited[context_id] = position
        except Exception:
            logger.exception("Usage of Context {} was not read", context_id)

    async def _visit_all(self) -> None:
        for context_id in ready_context_ids(self._directory()):
            await self._visit(context_id)

    async def _tick(self) -> None:
        try:
            await self._visit_all()
            self._storage_guard()
            await to_thread.run_sync(self._ledger.flush)
            sample = await self._sampler.sample()
            await to_thread.run_sync(self._samples.append, sample)
        except Exception:
            logger.exception("A resource sample was not taken")


__all__ = [
    "CLOSED_CONTEXT_SAMPLE_SECONDS",
    "RESOURCE_FILE_NAME",
    "ContextResourceSample",
    "HostObservation",
    "ResidentContexts",
    "ResourceSample",
    "ResourceSampleFile",
    "ResourceSampler",
    "read_resource_samples",
    "ready_context_ids",
    "resolve_resource_file_path",
]
