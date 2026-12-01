"""Persist and verify disposable measured rows through existing store owners."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from typing import Protocol, Self

from anyio import to_thread
from loguru import logger
from perdura.abi.observability import StepObservationView
from perdura.abi.tool.results import ToolCallRecord
from perdura.infra.diagnostics.observation_totals import RunContributions
from perdura.infra.diagnostics.run_projection import RunProjection
from perdura.infra.persistence.message_log.projection import (
    PROJECTION_FORMAT,
    ProjectionBasis,
    StoredProjection,
)
from perdura.kernel.context.change_coverage import ContextReadSnapshot
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator


class _MeasuredRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    format_id: str
    context_id: ContextId
    run_id: RunId
    incarnation: MessageId
    basis: ProjectionBasis
    rows: tuple[StepObservationView, ...]
    calls: Mapping[StepId, tuple[ToolCallRecord, ...]]
    available: frozenset[StepId]
    boundary_id: StepId | None
    model_steps: Mapping[StepId, str]
    identities: Mapping[str, tuple[str, str]]
    history: tuple[CompactablePrefixMode, StepSeq | None]

    @model_validator(mode="after")
    def complete_rows(self) -> Self:
        ids = {row.step_id for row in self.rows}
        if (
            len(ids) != len(self.rows)
            or self.calls.keys() != ids
            or not self.available <= ids
            or not self.model_steps.keys() <= ids
            or not set(self.model_steps.values()) <= self.identities.keys()
            or (self.boundary_id is not None and self.boundary_id not in self.available)
            or any(
                row.context_id != self.context_id or row.run_id != self.run_id
                for row in self.rows
            )
        ):
            raise ValueError(
                "Persisted projection has incomplete measured dependencies"
            )
        return self

    def restore(self, snapshot: ContextReadSnapshot) -> RunProjection:
        totals = RunContributions()
        for row in self.rows:
            totals.add(row, self.calls[row.step_id])
        return RunProjection(
            cursor=snapshot.cursor,
            rows={row.step_id: row for row in self.rows},
            calls=self.calls,
            available=self.available,
            boundary_id=self.boundary_id,
            boundary=None,
            model_steps=self.model_steps,
            identities=self.identities,
            history=self.history,
            totals=totals,
        )


class InstanceProjectionPort(Protocol):
    async def read_run_projection(
        self, context_id: ContextId, run_id: RunId
    ) -> StoredProjection | None: ...
    async def write_run_projection(
        self, entry: StoredProjection, run_ids: tuple[RunId, ...]
    ) -> None: ...


class ContextProjectionPort(Protocol):
    async def projection_basis(
        self, context_id: ContextId, position: LogPosition
    ) -> ProjectionBasis | None: ...
    async def projection_anchor(
        self, context_id: ContextId, position: LogPosition
    ) -> MessageId | None: ...


@dataclass(frozen=True)
class RestoredProjection:
    projection: RunProjection
    snapshot: ContextReadSnapshot


class RunProjectionPersistence(Protocol):
    async def capture(
        self, snapshot: ContextReadSnapshot
    ) -> ProjectionBasis | None: ...
    async def load(
        self, snapshot: ContextReadSnapshot, run_id: RunId, basis: ProjectionBasis
    ) -> RestoredProjection | None: ...
    async def save(
        self,
        snapshot: ContextReadSnapshot,
        run_id: RunId,
        projection: RunProjection,
        basis: ProjectionBasis,
    ) -> None: ...


@dataclass(frozen=True)
class LocalRunProjectionPersistence:
    instance: InstanceProjectionPort
    contexts: ContextProjectionPort

    async def capture(self, snapshot: ContextReadSnapshot) -> ProjectionBasis | None:
        return await self.contexts.projection_basis(
            snapshot.state.record.context_id, snapshot.cursor.position
        )

    async def load(
        self, snapshot: ContextReadSnapshot, run_id: RunId, basis: ProjectionBasis
    ) -> RestoredProjection | None:
        context_id = snapshot.state.record.context_id
        stored = await self.instance.read_run_projection(context_id, run_id)
        if stored is None:
            return None
        measured = await to_thread.run_sync(partial(_decode, stored))
        if measured is None or (
            measured.format_id != PROJECTION_FORMAT
            or measured.context_id != context_id
            or measured.run_id != run_id
            or measured.incarnation != snapshot.state.record.provisioning_message_id
            or measured.incarnation != stored.provisioning_message_id
            or measured.basis.owner_id != str(context_id)
            or basis.owner_id != str(context_id)
            or measured.basis.position > basis.position
        ):
            return None
        anchor = await self.contexts.projection_anchor(
            context_id, measured.basis.position
        )
        if anchor != measured.basis.message_id:
            return None
        return await to_thread.run_sync(partial(_restore, measured, snapshot, basis))

    async def save(
        self,
        snapshot: ContextReadSnapshot,
        run_id: RunId,
        projection: RunProjection,
        basis: ProjectionBasis,
    ) -> None:
        incarnation = snapshot.state.record.provisioning_message_id
        if incarnation is None or basis.position != projection.cursor.position:
            return
        entry = await to_thread.run_sync(
            partial(_encode, snapshot, run_id, projection, basis, incarnation)
        )
        await self.instance.write_run_projection(
            entry, tuple(run.invocation.run_id for run in snapshot.state.runs)
        )


def _decode(stored: StoredProjection) -> _MeasuredRun | None:
    try:
        if not stored.intact():
            logger.warning(
                "Discarding corrupt derived Run projection: {} / {}",
                stored.context_id,
                stored.run_id,
            )
            return None
        return _MeasuredRun.model_validate_json(stored.payload_json)
    except ValidationError:
        logger.warning(
            "Discarding invalid derived Run projection: {} / {}",
            stored.context_id,
            stored.run_id,
        )
        return None


def _restore(
    measured: _MeasuredRun, snapshot: ContextReadSnapshot, basis: ProjectionBasis
) -> RestoredProjection:
    verified = snapshot.model_copy(
        update={"changes": basis.changes_since(measured.basis)}
    )
    return RestoredProjection(measured.restore(verified), verified)


def _encode(
    snapshot: ContextReadSnapshot,
    run_id: RunId,
    projection: RunProjection,
    basis: ProjectionBasis,
    incarnation: MessageId,
) -> StoredProjection:
    payload = _MeasuredRun(
        format_id=PROJECTION_FORMAT,
        context_id=snapshot.state.record.context_id,
        run_id=run_id,
        incarnation=incarnation,
        basis=basis,
        rows=tuple(projection.rows.values()),
        calls=projection.calls,
        available=projection.available,
        boundary_id=projection.boundary_id,
        model_steps=projection.model_steps,
        identities=projection.identities,
        history=projection.history,
    ).model_dump_json()
    return StoredProjection(
        context_id=snapshot.state.record.context_id,
        run_id=run_id,
        provisioning_message_id=incarnation,
        payload_json=payload,
        payload_sha256=sha256(payload.encode("utf-8")).hexdigest(),
    )
