"""Single SQLite root-revision admission chain.

The baseline is the oldest revision a step upgrades from; a store below it was
written in an earlier format no step reaches and is refused with the typed
recreate error. A step upgrades from a revision a release wrote to the next
released revision, so a store at a revision between them was written by a
development build and is refused: it is upgraded again from a released copy.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from enum import StrEnum, unique
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from .schema import CURRENT_MESSAGE_LOG_GENERATION

MESSAGE_LOG_MIGRATION_BASELINE = 1
type StructuralUpgrade = Callable[[sqlite3.Connection], None]


@unique
class GenerationRejectionReason(StrEnum):
    PRE_BASELINE = "pre_baseline"
    DOWNGRADE = "downgrade"
    # A revision no release wrote: only a development build reaches it.
    UNRELEASED = "unreleased"


class GenerationChainError(RuntimeError):
    """The adjacent root-revision chain is incomplete."""


class GenerationMigrator(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    from_generation: int
    to_generation: int
    upgrade: StructuralUpgrade

    @model_validator(mode="after")
    def _check_step(self) -> Self:
        if self.from_generation < 1:
            raise ValueError(
                "GenerationMigrator.from_generation: revisions start at 1; "
                f"from_generation={self.from_generation}"
            )
        if self.to_generation <= self.from_generation:
            raise ValueError(
                "GenerationMigrator.to_generation: expected a later revision; "
                f"from_generation={self.from_generation} "
                f"to_generation={self.to_generation}"
            )
        return self


class UpgradePlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    from_generation: int
    to_generation: int
    steps: tuple[GenerationMigrator, ...]


class GenerationUpgradeRejection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    from_generation: int
    to_generation: int
    reason: GenerationRejectionReason
    detail: str


class GenerationMigratorChain(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    baseline: int
    current: int
    steps: tuple[GenerationMigrator, ...]

    @model_validator(mode="after")
    def _check_contiguous(self) -> Self:
        if self.baseline < 1:
            raise GenerationChainError(
                "GenerationMigratorChain.baseline: revisions start at 1; "
                f"actual={self.baseline}"
            )
        if self.current < self.baseline:
            raise GenerationChainError(
                "GenerationMigratorChain.current: current predates baseline; "
                f"baseline={self.baseline} current={self.current}"
            )
        reached = self.baseline
        for index, step in enumerate(self.steps):
            if step.from_generation != reached:
                raise GenerationChainError(
                    "GenerationMigratorChain.steps: gap or ordering error; "
                    f"index={index} expected_from={reached} "
                    f"actual_from={step.from_generation}"
                )
            reached = step.to_generation
        if reached != self.current:
            raise GenerationChainError(
                "GenerationMigratorChain.steps: chain does not cover the retained "
                "baseline through current; "
                f"baseline={self.baseline} current={self.current} reached={reached}"
            )
        return self

    def plan_upgrade(
        self,
        from_generation: int,
    ) -> UpgradePlan | GenerationUpgradeRejection:
        if from_generation < self.baseline:
            return GenerationUpgradeRejection(
                from_generation=from_generation,
                to_generation=self.current,
                reason=GenerationRejectionReason.PRE_BASELINE,
                detail=(
                    f"store generation {from_generation} predates final "
                    f"compatibility baseline {self.baseline}"
                ),
            )
        if from_generation > self.current:
            return GenerationUpgradeRejection(
                from_generation=from_generation,
                to_generation=self.current,
                reason=GenerationRejectionReason.DOWNGRADE,
                detail=(
                    f"store generation {from_generation} is ahead of current "
                    f"{self.current}; downgrade is forbidden"
                ),
            )
        if from_generation == self.current:
            return UpgradePlan(
                from_generation=from_generation, to_generation=self.current, steps=()
            )
        for offset, step in enumerate(self.steps):
            if step.from_generation == from_generation:
                return UpgradePlan(
                    from_generation=from_generation,
                    to_generation=self.current,
                    steps=self.steps[offset:],
                )
        return GenerationUpgradeRejection(
            from_generation=from_generation,
            to_generation=self.current,
            reason=GenerationRejectionReason.UNRELEASED,
            detail=(
                f"store generation {from_generation} was written by a development "
                "build; upgrade again from a copy a released build wrote"
            ),
        )


_REGISTERED_MIGRATORS: dict[int, GenerationMigrator] = {}


def register_generation_migrator(
    *,
    from_generation: int,
    to_generation: int,
) -> Callable[[StructuralUpgrade], StructuralUpgrade]:
    def _register(upgrade: StructuralUpgrade) -> StructuralUpgrade:
        migrator = GenerationMigrator(
            from_generation=from_generation,
            to_generation=to_generation,
            upgrade=upgrade,
        )
        existing = _REGISTERED_MIGRATORS.get(migrator.from_generation)
        if existing is not None:
            raise GenerationChainError(
                "register_generation_migrator: duplicate source generation; "
                f"from_generation={migrator.from_generation} "
                f"existing_to={existing.to_generation} "
                f"new_to={migrator.to_generation}"
            )
        _REGISTERED_MIGRATORS[migrator.from_generation] = migrator
        return upgrade

    return _register


def build_generation_migrator_chain(
    migrators: Iterable[GenerationMigrator],
    *,
    baseline: int,
    current: int,
) -> GenerationMigratorChain:
    by_from: dict[int, GenerationMigrator] = {}
    for migrator in migrators:
        existing = by_from.get(migrator.from_generation)
        if existing is not None:
            raise GenerationChainError(
                "build_generation_migrator_chain: duplicate source generation; "
                f"from_generation={migrator.from_generation} "
                f"first_to={existing.to_generation} "
                f"second_to={migrator.to_generation}"
            )
        by_from[migrator.from_generation] = migrator
    ordered: list[GenerationMigrator] = []
    generation = baseline
    while generation < current:
        migrator = by_from.get(generation)
        if migrator is None:
            raise GenerationChainError(
                "build_generation_migrator_chain: missing migration; "
                f"from_generation={generation} baseline={baseline} current={current}"
            )
        ordered.append(migrator)
        generation = migrator.to_generation
    unexpected = tuple(
        sorted(
            generation
            for generation in by_from
            if generation not in {step.from_generation for step in ordered}
        )
    )
    if unexpected:
        raise GenerationChainError(
            "build_generation_migrator_chain: migration lies outside retained "
            f"chain; generations={unexpected!r} "
            f"baseline={baseline} current={current}"
        )
    return GenerationMigratorChain(
        baseline=baseline,
        current=current,
        steps=tuple(ordered),
    )


def registered_generation_steps() -> frozenset[int]:
    """The source revision of every registered root step."""

    return frozenset(_REGISTERED_MIGRATORS)


def default_generation_migrator_chain() -> GenerationMigratorChain:
    return build_generation_migrator_chain(
        tuple(_REGISTERED_MIGRATORS.values()),
        baseline=MESSAGE_LOG_MIGRATION_BASELINE,
        current=CURRENT_MESSAGE_LOG_GENERATION,
    )


__all__ = [
    "MESSAGE_LOG_MIGRATION_BASELINE",
    "GenerationChainError",
    "GenerationMigrator",
    "GenerationMigratorChain",
    "GenerationRejectionReason",
    "GenerationUpgradeRejection",
    "StructuralUpgrade",
    "UpgradePlan",
    "build_generation_migrator_chain",
    "default_generation_migrator_chain",
    "register_generation_migrator",
    "registered_generation_steps",
]
