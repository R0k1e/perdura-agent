"""Atomic retained-baseline MessageLog upgrades under the instance lock."""

from __future__ import annotations

from functools import partial
from pathlib import Path

from anyio import to_thread
from loguru import logger
from perdura.infra.persistence.context.layout import is_context_store_directory
from perdura.infra.persistence.message_log.generation_materialization import (
    publish_message_log_upgrade,
)
from perdura.infra.persistence.message_log.generation_upgrade import (
    GenerationMigratorChain,
    GenerationUpgradeRejection,
    UpgradePlan,
    default_generation_migrator_chain,
)
from perdura.infra.persistence.message_log.schema import (
    read_store_generation,
)
from pydantic import BaseModel, ConfigDict

from .generation_gate import (
    InstanceStoreViolation,
    InstanceStoreViolationKind,
    SupersededStore,
    raise_store_refusal,
    superseded_store,
)


class GenerationUpgradeRecord(BaseModel):
    """One inherited store, from its prior generation to current."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    relative_path: Path
    from_generation: int
    to_generation: int


class GenerationUpgradeReport(BaseModel):
    """The complete set of in-place upgrades performed for one instance root."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    upgrades: tuple[GenerationUpgradeRecord, ...]
    # Context stores left in their format: an upgrade step failed on them.
    not_upgraded: tuple[InstanceStoreViolation, ...] = ()


async def run_message_log_generation_upgrades(
    instance_root: Path,
    database_paths: tuple[Path, ...],
    *,
    chain: GenerationMigratorChain | None = None,
) -> GenerationUpgradeReport:
    """Upgrade one complete caller-declared MessageLog set off the event loop."""

    resolved_chain = default_generation_migrator_chain() if chain is None else chain
    return await to_thread.run_sync(
        partial(
            upgrade_message_log_generations,
            instance_root,
            database_paths,
            chain=resolved_chain,
        )
    )


async def run_message_log_generation_upgrade(
    instance_root: Path,
    database_path: Path,
    *,
    chain: GenerationMigratorChain | None = None,
) -> GenerationUpgradeRecord | None:
    """Upgrade one already-declared live MessageLog under the Instance lock."""

    resolved_chain = default_generation_migrator_chain() if chain is None else chain
    return await to_thread.run_sync(
        partial(
            upgrade_message_log_generation,
            instance_root,
            database_path,
            chain=resolved_chain,
        )
    )


def upgrade_message_log_generation(
    instance_root: Path,
    database_path: Path,
    *,
    chain: GenerationMigratorChain,
) -> GenerationUpgradeRecord | None:
    """Plan and atomically upgrade one canonical live MessageLog."""

    report = upgrade_message_log_generations(
        instance_root,
        (database_path,),
        chain=chain,
    )
    if not report.upgrades:
        return None
    return report.upgrades[0]


def upgrade_message_log_generations(
    instance_root: Path,
    database_paths: tuple[Path, ...],
    *,
    chain: GenerationMigratorChain,
) -> GenerationUpgradeReport:
    """Plan every declared store, reject before any write, then publish.

    A step that fails on a Context store leaves that store as it was: the
    upgrade works on a copy. Only that Context is unavailable then, and a later
    start upgrades it once it reads.
    """

    # The Instance store goes first: it takes the always-allow entries of the
    # grants each Context store drops when it is published.
    databases = tuple(
        sorted(
            dict.fromkeys(database_paths),
            key=lambda path: is_context_store_directory(instance_root, path.parent),
        )
    )
    upgrade_targets: list[tuple[Path, int, UpgradePlan]] = []
    rejections: list[InstanceStoreViolation] = []
    superseded: list[SupersededStore] = []
    for database_path in databases:
        generation = read_store_generation(database_path)
        outcome = chain.plan_upgrade(generation)
        if isinstance(outcome, GenerationUpgradeRejection):
            store = superseded_store(
                instance_root=instance_root,
                database_path=database_path,
                rejection=outcome,
            )
            if store is None:
                rejections.append(
                    _rejection_violation(instance_root, database_path, outcome)
                )
            else:
                superseded.append(store)
            continue
        if outcome.steps:
            upgrade_targets.append((database_path, generation, outcome))
    if rejections or superseded:
        raise_store_refusal(instance_root, rejections, superseded)
    records: list[GenerationUpgradeRecord] = []
    not_upgraded: list[InstanceStoreViolation] = []
    for database_path, generation, plan in upgrade_targets:
        try:
            publish_message_log_upgrade(database_path, plan=plan)
        except OSError:
            raise
        except Exception as error:
            if not is_context_store_directory(instance_root, database_path.parent):
                raise
            logger.opt(exception=error).error(
                "generation_upgrade_runner: a Context store could not be upgraded "
                "and keeps its format; only its Context is unavailable; "
                "store={!r} from_generation={} to_generation={}",
                database_path.relative_to(instance_root).as_posix(),
                generation,
                plan.to_generation,
            )
            not_upgraded.append(
                InstanceStoreViolation(
                    relative_path=database_path.relative_to(instance_root),
                    kind=InstanceStoreViolationKind.NON_UPGRADABLE_GENERATION,
                    reason=f"upgrade_failed error={type(error).__name__}: {error}",
                )
            )
            continue
        records.append(
            GenerationUpgradeRecord(
                relative_path=database_path.relative_to(instance_root),
                from_generation=generation,
                to_generation=plan.to_generation,
            )
        )
    report = GenerationUpgradeReport(
        upgrades=tuple(records), not_upgraded=tuple(not_upgraded)
    )
    if report.upgrades:
        logger.info(
            "generation_upgrade_runner: inherited below-current stores in place; "
            "instance_root={!r} upgrades={!r}",
            str(instance_root),
            tuple(
                (
                    record.relative_path.as_posix(),
                    record.from_generation,
                    record.to_generation,
                )
                for record in report.upgrades
            ),
        )
    return report


def _rejection_violation(
    instance_root: Path,
    database_path: Path,
    rejection: GenerationUpgradeRejection,
) -> InstanceStoreViolation:
    return InstanceStoreViolation(
        relative_path=database_path.relative_to(instance_root),
        kind=InstanceStoreViolationKind.NON_UPGRADABLE_GENERATION,
        reason=(
            "generation_upgrade_rejected "
            f"reason={rejection.reason.value} "
            f"from_generation={rejection.from_generation} "
            f"to_generation={rejection.to_generation} detail={rejection.detail}"
        ),
    )


__all__ = [
    "GenerationUpgradeRecord",
    "GenerationUpgradeReport",
    "run_message_log_generation_upgrade",
    "run_message_log_generation_upgrades",
    "upgrade_message_log_generation",
    "upgrade_message_log_generations",
]
