"""Read-only whole-instance storage-generation inspection.

The walk covers the whole instance root except runtime content: the subtrees
the layout authorities name as written by execution environment builds, Plugin
package extraction, sandbox processes, or Agents.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from enum import StrEnum, unique
from pathlib import Path

from anyio import to_thread
from loguru import logger
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.context.layout import (
    context_runtime_content_roots,
    is_context_store_directory,
)
from perdura.infra.persistence.instance.store_layout import (
    DOMAIN_DATABASE_NAMES,
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
    instance_cache_root,
    instance_message_log_path,
    instance_plugin_python_root,
    instance_superseded_root,
    instance_task_environments_root,
)
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_on,
)
from perdura.infra.persistence.message_log.generation_materialization import (
    MessageLogGenerationMaterializationRejected,
    plan_message_log_generation,
)
from perdura.infra.persistence.message_log.generation_upgrade import (
    GenerationRejectionReason,
    GenerationUpgradeRejection,
)
from perdura.infra.persistence.message_log.schema import (
    readonly_uri,
    validate_store_at_generation,
)
from perdura.infra.telemetry.runtime_diagnostics import (
    LEGACY_RUNTIME_DIAGNOSTIC_DATABASE_NAME,
    LEGACY_TRACE_DATABASE_NAME,
)
from perdura.kernel.actor.instance_state_contracts import INSTANCE_PARTITION_CONTRACTS
from perdura.kernel.context.current_state import (
    admit_context_metadata,
    metadata_only_partitions,
)
from perdura.kernel.messaging.actor_state_contracts import ActorStateUpgradeFailed
from perdura.kernel.messaging.message_log import LegacyRuntimeStateDetected
from pydantic import BaseModel, ConfigDict

_INSTANCE_LOG_RELATIVE_PATH = instance_message_log_path(Path())
_OBSERVATION_DATABASE_NAMES = frozenset(
    {LEGACY_RUNTIME_DIAGNOSTIC_DATABASE_NAME, LEGACY_TRACE_DATABASE_NAME}
)
_LEGACY_FILE_NAMES = frozenset(
    {
        ".view_state.json",
        "plugin_assembly.yml",
        "secrets.env",
        "setup_state.json",
    }
)
_LEGACY_DIRECTORY_NAMES = frozenset({"runtime_state", "snapshot", "snapshots", "wal"})
_SQLITE_HEADER = b"SQLite format 3\x00"
_SQLITE_FILE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_SQLITE_SIDECAR_SUFFIXES = SQLITE_JOURNAL_SIDECAR_SUFFIXES


@unique
class InstanceStoreViolationKind(StrEnum):
    """One closed category of rejected instance-store evidence."""

    INVALID_ROOT = "invalid_root"
    LEGACY_MARKER = "legacy_marker"
    MISPLACED_DOMAIN_DATABASE = "misplaced_domain_database"
    INVALID_MESSAGE_LOG = "invalid_message_log"
    UNKNOWN_SQLITE_DATABASE = "unknown_sqlite_database"
    FILESYSTEM_INSPECTION_FAILED = "filesystem_inspection_failed"
    NON_UPGRADABLE_GENERATION = "non_upgradable_generation"
    SUPERSEDED_FORMAT = "superseded_format"


class InstanceStoreViolation(BaseModel):
    """One immutable relative-path diagnosis from the generation gate."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    relative_path: Path
    kind: InstanceStoreViolationKind
    reason: str


class InstanceStoreInspection(BaseModel):
    """Read-only paths required by release-format readiness preflight."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_root: Path
    instance_log_path: Path
    instance_log_exists: bool
    context_roots: tuple[Path, ...]
    diagnostics: tuple[InstanceStoreViolation, ...] = ()


class InstanceStoreGenerationRejected(RuntimeError):
    """The instance contains legacy, unknown, or misplaced durable state."""

    recovery = (
        "Select a fresh instance root; import, conversion, deletion, rename, "
        "and partial open are forbidden."
    )

    def __init__(
        self,
        *,
        instance_root: Path,
        violations: tuple[InstanceStoreViolation, ...],
    ) -> None:
        self.instance_root = instance_root
        self.violations = violations
        self.relative_paths = tuple(
            sorted(
                {violation.relative_path for violation in violations},
                key=lambda path: path.as_posix(),
            )
        )
        details = tuple(
            (
                violation.relative_path.as_posix(),
                violation.kind.value,
                violation.reason,
            )
            for violation in violations
        )
        super().__init__(
            "inspect_instance_store_generation: instance store generation "
            "rejected; "
            f"instance_root={str(instance_root)!r} violations={details!r}. "
            f"{self.recovery}"
        )


class SupersededStore(BaseModel):
    """One store written in a format revision no upgrade step reaches."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    relative_path: Path
    revision: int
    expected_revision: int
    # Written at a revision no release wrote, by a development build.
    unreleased: bool = False

    def violation(self) -> InstanceStoreViolation:
        return InstanceStoreViolation(
            relative_path=self.relative_path,
            kind=InstanceStoreViolationKind.SUPERSEDED_FORMAT,
            reason=(
                f"store format revision {self.revision} was written by a "
                "development build"
                if self.unreleased
                else f"store format revision {self.revision} predates this "
                f"release's revision {self.expected_revision}"
            ),
        )


class InstanceStoreMustBeRecreated(InstanceStoreGenerationRejected):
    """Every refused store was written by an earlier storage format.

    Such an instance is not upgraded, converted or partly opened: the operator
    recreates it. Its files are left exactly as they were.
    """

    def __init__(
        self, *, instance_root: Path, stores: tuple[SupersededStore, ...]
    ) -> None:
        self.stores = stores
        super().__init__(
            instance_root=instance_root,
            violations=tuple(store.violation() for store in stores),
        )
        self.args = (
            "This instance was written by an earlier Perdura storage format and "
            "cannot be opened by this release. Recreate the instance: start "
            "Perdura with a new, empty instance directory. The existing files "
            f"were not modified; instance_root={str(instance_root)!r} stores="
            + repr(
                tuple(
                    (
                        store.relative_path.as_posix(),
                        store.revision,
                        store.expected_revision,
                    )
                    for store in stores
                )
            ),
        )


class InstanceWrittenByDevelopmentBuild(InstanceStoreGenerationRejected):
    """A refused store was written at a revision no release wrote.

    Released builds wrote revision 1 and this release upgrades it in one step;
    a development build left the store between them. The operator upgrades
    again from a copy a released build wrote. The files are left as they were.
    """

    def __init__(
        self, *, instance_root: Path, stores: tuple[SupersededStore, ...]
    ) -> None:
        self.stores = stores
        super().__init__(
            instance_root=instance_root,
            violations=tuple(store.violation() for store in stores),
        )
        self.args = (
            "This instance was written by a development build of Perdura and "
            "cannot be opened by this release. Open a copy of the instance as a "
            "released Perdura version left it; this release upgrades that copy. "
            f"The existing files were not modified; instance_root={str(instance_root)!r} "
            "stores="
            + repr(
                tuple(
                    (store.relative_path.as_posix(), store.revision) for store in stores
                )
            ),
        )


def superseded_store(
    *,
    instance_root: Path,
    database_path: Path,
    rejection: GenerationUpgradeRejection,
) -> SupersededStore | None:
    """The superseded-format fact a refusal states, if it is one."""

    if rejection.reason not in {
        GenerationRejectionReason.PRE_BASELINE,
        GenerationRejectionReason.UNRELEASED,
    }:
        return None
    return SupersededStore(
        relative_path=database_path.relative_to(instance_root),
        revision=rejection.from_generation,
        expected_revision=rejection.to_generation,
        unreleased=rejection.reason is GenerationRejectionReason.UNRELEASED,
    )


def raise_store_refusal(
    instance_root: Path,
    violations: list[InstanceStoreViolation],
    superseded: list[SupersededStore],
) -> None:
    """Raise the one refusal that states why these stores cannot be opened."""

    if superseded and not violations:
        stores = tuple(
            sorted(superseded, key=lambda store: store.relative_path.as_posix())
        )
        if any(store.unreleased for store in stores):
            raise InstanceWrittenByDevelopmentBuild(
                instance_root=instance_root, stores=stores
            )
        raise InstanceStoreMustBeRecreated(instance_root=instance_root, stores=stores)
    _raise_rejected(
        instance_root,
        [*violations, *(store.violation() for store in superseded)],
    )


async def inspect_instance_store_generation(
    instance_root: Path,
) -> InstanceStoreInspection:
    """Inspect one instance without creating it or opening a MessageLog."""

    return await to_thread.run_sync(_inspect_instance_store_generation, instance_root)


def inspect_instance_store_generation_sync(
    instance_root: Path,
) -> InstanceStoreInspection:
    """The same read-only inspection for a caller with no event loop."""

    return _inspect_instance_store_generation(instance_root)


def _inspect_instance_store_generation(
    instance_root: Path,
) -> InstanceStoreInspection:
    instance_log_path = instance_message_log_path(instance_root)
    root_kind_violation = _inspect_root_kind(instance_root)
    if root_kind_violation is not None:
        _raise_rejected(instance_root, [root_kind_violation])
    if not instance_root.exists():
        return InstanceStoreInspection(
            instance_root=instance_root,
            instance_log_path=instance_log_path,
            instance_log_exists=False,
            context_roots=(),
        )

    violations: list[InstanceStoreViolation] = []
    superseded: list[SupersededStore] = []
    diagnostics: list[InstanceStoreViolation] = []
    domain_candidates: list[tuple[Path, Path]] = []
    context_roots: set[Path] = set()
    pruned_roots: set[Path] = set()
    try:
        for current_root, directory_names, file_names in os.walk(
            instance_root,
            topdown=True,
            followlinks=False,
        ):
            directory_names.sort()
            file_names.sort()
            current_path = Path(current_root)
            pruned_roots.update(_runtime_content_roots(instance_root, current_path))
            directory_names[:] = [
                name
                for name in directory_names
                if current_path / name not in pruned_roots
            ]
            _inspect_directories(
                instance_root=instance_root,
                current_path=current_path,
                directory_names=directory_names,
                violations=violations,
            )
            for file_name in file_names:
                candidate = current_path / file_name
                if candidate in pruned_roots:
                    continue
                relative_path = candidate.relative_to(instance_root)
                _inspect_file(
                    instance_root=instance_root,
                    candidate=candidate,
                    relative_path=relative_path,
                    domain_candidates=domain_candidates,
                    context_roots=context_roots,
                    violations=violations,
                )
    except OSError as error:
        error_path = _relative_error_path(instance_root, error)
        violations.append(
            InstanceStoreViolation(
                relative_path=error_path,
                kind=InstanceStoreViolationKind.FILESYSTEM_INSPECTION_FAILED,
                reason=f"filesystem traversal failed error={error}",
            )
        )

    for relative_path, database_path in sorted(
        domain_candidates,
        key=lambda item: item[0].as_posix(),
    ):
        _validate_domain_database(
            instance_root=instance_root,
            relative_path=relative_path,
            database_path=database_path,
            violations=violations,
            superseded=superseded,
            damaged=diagnostics,
        )
    if violations or superseded:
        raise_store_refusal(instance_root, violations, superseded)
    if diagnostics:
        logger.warning(
            "inspect_instance_store_generation: damaged Context stores; only "
            "these Contexts are unavailable; "
            "instance_root={!r} diagnostics={!r}",
            str(instance_root),
            tuple(
                (
                    item.relative_path.as_posix(),
                    item.kind.value,
                    item.reason,
                )
                for item in diagnostics
            ),
        )
    return InstanceStoreInspection(
        instance_root=instance_root,
        instance_log_path=instance_log_path,
        instance_log_exists=instance_log_path.is_file(),
        context_roots=tuple(
            sorted(
                context_roots
                - {(instance_root / item.relative_path).parent for item in diagnostics},
                key=str,
            )
        ),
        diagnostics=tuple(diagnostics),
    )


def _inspect_root_kind(instance_root: Path) -> InstanceStoreViolation | None:
    if instance_root.is_symlink():
        return InstanceStoreViolation(
            relative_path=Path("."),
            kind=InstanceStoreViolationKind.INVALID_ROOT,
            reason="instance root symlink is forbidden",
        )
    if not instance_root.exists():
        return None
    if instance_root.is_dir():
        return None
    return InstanceStoreViolation(
        relative_path=Path("."),
        kind=InstanceStoreViolationKind.INVALID_ROOT,
        reason="instance root must be a directory or absent",
    )


def _inspect_directories(
    *,
    instance_root: Path,
    current_path: Path,
    directory_names: list[str],
    violations: list[InstanceStoreViolation],
) -> None:
    for directory_name in directory_names:
        directory_path = current_path / directory_name
        relative_path = directory_path.relative_to(instance_root)
        if directory_name in _LEGACY_DIRECTORY_NAMES:
            violations.append(
                InstanceStoreViolation(
                    relative_path=relative_path,
                    kind=InstanceStoreViolationKind.LEGACY_MARKER,
                    reason="known legacy durable-state directory",
                )
            )
        if directory_name in DOMAIN_DATABASE_NAMES:
            _record_nonregular_domain_path(relative_path, violations)
            continue
        if not _is_observation_database(relative_path) and _is_sqlite_file_name(
            directory_name
        ):
            violations.append(
                InstanceStoreViolation(
                    relative_path=relative_path,
                    kind=InstanceStoreViolationKind.UNKNOWN_SQLITE_DATABASE,
                    reason="SQLite database path must be a regular file",
                )
            )


def _inspect_file(
    *,
    instance_root: Path,
    candidate: Path,
    relative_path: Path,
    domain_candidates: list[tuple[Path, Path]],
    context_roots: set[Path],
    violations: list[InstanceStoreViolation],
) -> None:
    if candidate.name in _LEGACY_FILE_NAMES:
        violations.append(
            InstanceStoreViolation(
                relative_path=relative_path,
                kind=InstanceStoreViolationKind.LEGACY_MARKER,
                reason="known legacy durable-state file",
            )
        )
    if candidate.name in DOMAIN_DATABASE_NAMES:
        domain_candidates.append((relative_path, candidate))
        context_root = _direct_context_root(instance_root, relative_path)
        if context_root is not None:
            context_roots.add(context_root)
            return
        if relative_path == _INSTANCE_LOG_RELATIVE_PATH:
            return
        violations.append(
            InstanceStoreViolation(
                relative_path=relative_path,
                kind=InstanceStoreViolationKind.MISPLACED_DOMAIN_DATABASE,
                reason=(
                    "domain database must be _instance/db/domain.db or "
                    "contexts/<digest>/domain.db"
                ),
            )
        )
        return
    if _is_observation_database(relative_path):
        return
    if _is_domain_database_sidecar(instance_root, relative_path):
        return
    if _is_sqlite_database_candidate(candidate):
        violations.append(
            InstanceStoreViolation(
                relative_path=relative_path,
                kind=InstanceStoreViolationKind.UNKNOWN_SQLITE_DATABASE,
                reason="SQLite database is outside a canonical domain-log path",
            )
        )


def _direct_context_root(instance_root: Path, relative_path: Path) -> Path | None:
    candidate = instance_root / relative_path
    if candidate.name != "domain.db":
        return None
    if is_context_store_directory(instance_root, candidate.parent):
        return candidate.parent
    return None


def _runtime_content_roots(instance_root: Path, directory: Path) -> tuple[Path, ...]:
    if directory == instance_root:
        return (
            instance_superseded_root(instance_root),
            instance_task_environments_root(instance_root),
            instance_cache_root(instance_root),
            instance_plugin_python_root(instance_root),
        )
    if is_context_store_directory(instance_root, directory):
        return context_runtime_content_roots(directory)
    return ()


def _is_sqlite_database_candidate(path: Path) -> bool:
    metadata = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(metadata.st_mode):
        return _is_sqlite_file_name(path.name)
    with path.open("rb") as stream:
        header = stream.read(len(_SQLITE_HEADER))
    return header == _SQLITE_HEADER or _is_sqlite_file_name(path.name)


def _matches_sqlite_family_name(file_name: str, database_names: frozenset[str]) -> bool:
    """True when `file_name` names one of `database_names` or its own sidecar."""

    return any(
        file_name == database_name
        or any(
            file_name == f"{database_name}{sidecar_suffix}"
            for sidecar_suffix in _SQLITE_SIDECAR_SUFFIXES
        )
        for database_name in database_names
    )


def _is_observation_database(relative_path: Path) -> bool:
    if len(relative_path.parts) != 1:
        return False
    return _matches_sqlite_family_name(relative_path.name, _OBSERVATION_DATABASE_NAMES)


def _is_domain_database_sidecar(instance_root: Path, relative_path: Path) -> bool:
    """True when `relative_path` is a domain database's own SQLite sidecar.

    A domain database's own journal-mode sidecar (`-wal`, `-shm`, `-journal`)
    is not a store violation, on the same terms an observation database's own
    sidecar already is not (`_is_observation_database`): the candidate must
    name a domain database plus a recognised sidecar suffix, and the sidecar
    must sit exactly where that base domain database itself is allowed to sit
    -- `_instance/db/domain.db[...]` or a Context store's
    `domain.db`, the same two placements `_direct_context_root` and
    `_INSTANCE_LOG_RELATIVE_PATH` already enforce for the exact database name.
    """

    if not _matches_sqlite_family_name(relative_path.name, DOMAIN_DATABASE_NAMES):
        return False
    if relative_path.name in DOMAIN_DATABASE_NAMES:
        return False
    for sidecar_suffix in _SQLITE_SIDECAR_SUFFIXES:
        if not relative_path.name.endswith(sidecar_suffix):
            continue
        base_name = relative_path.name[: -len(sidecar_suffix)]
        base_relative_path = relative_path.with_name(base_name)
        if (
            base_relative_path != _INSTANCE_LOG_RELATIVE_PATH
            and _direct_context_root(instance_root, base_relative_path) is None
        ):
            return False
        # An orphan sidecar with no owning domain database beside it is
        # unexplained state, not a recognised sidecar: only accept it when
        # the base domain database it names is actually present as a
        # regular file, the same standard `_validate_domain_database`
        # applies to the base file itself.
        try:
            base_metadata = (instance_root / base_relative_path).stat(
                follow_symlinks=False
            )
        except OSError:
            return False
        return stat.S_ISREG(base_metadata.st_mode)
    return False


def _is_sqlite_file_name(file_name: str) -> bool:
    for sidecar_suffix in _SQLITE_SIDECAR_SUFFIXES:
        if file_name.endswith(sidecar_suffix):
            sqlite_base_name = file_name[: -len(sidecar_suffix)]
            return sqlite_base_name.endswith(_SQLITE_FILE_SUFFIXES)
    return file_name.endswith(_SQLITE_FILE_SUFFIXES)


def _record_nonregular_domain_path(
    relative_path: Path,
    violations: list[InstanceStoreViolation],
) -> None:
    violations.append(
        InstanceStoreViolation(
            relative_path=relative_path,
            kind=InstanceStoreViolationKind.INVALID_MESSAGE_LOG,
            reason="domain database must be a regular non-symlink file",
        )
    )
    if relative_path == _INSTANCE_LOG_RELATIVE_PATH:
        return
    if _direct_context_root(Path(), relative_path) is not None:
        return
    violations.append(
        InstanceStoreViolation(
            relative_path=relative_path,
            kind=InstanceStoreViolationKind.MISPLACED_DOMAIN_DATABASE,
            reason=(
                "domain database must be _instance/db/domain.db or "
                "contexts/<digest>/domain.db"
            ),
        )
    )


def _validate_domain_database(
    *,
    instance_root: Path,
    relative_path: Path,
    database_path: Path,
    violations: list[InstanceStoreViolation],
    superseded: list[SupersededStore],
    damaged: list[InstanceStoreViolation],
) -> None:
    """Check one store: another format refuses the Instance, damage does not.

    A Context store of this release's format whose content does not read makes
    only its own Context unavailable, so it is reported and left as it is.
    """

    is_context = _direct_context_root(instance_root, relative_path) is not None
    metadata = database_path.stat(follow_symlinks=False)
    if database_path.is_symlink() or not stat.S_ISREG(metadata.st_mode):
        violations.append(
            InstanceStoreViolation(
                relative_path=relative_path,
                kind=InstanceStoreViolationKind.INVALID_MESSAGE_LOG,
                reason="domain database must be a regular non-symlink file",
            )
        )
        return
    if is_context and metadata.st_size == 0:
        damaged.append(_invalid_message_log(relative_path, "the store is empty"))
        return
    try:
        generation_plan = plan_message_log_generation(database_path)
        if generation_plan.steps:
            return
        validate_store_at_generation(database_path, generation_plan.to_generation)
        with closing(
            sqlite3.connect(readonly_uri(database_path), uri=True)
        ) as connection:
            connection.execute("BEGIN")
            scope = (
                MessageScope.INSTANCE
                if relative_path == _INSTANCE_LOG_RELATIVE_PATH
                else MessageScope.CONTEXT
            )
            # A Context store is admitted by its sealed root and its metadata;
            # its other partitions are decoded when its owner opens.
            materialization = read_current_state_on(
                connection,
                path=database_path,
                scope=scope,
                omitted_partitions=metadata_only_partitions()
                if scope is MessageScope.CONTEXT
                else (),
            )
            if scope is MessageScope.INSTANCE:
                declarations = {
                    contract.partition: contract
                    for contract in INSTANCE_PARTITION_CONTRACTS
                }
                for record in materialization.records:
                    declarations[record.partition].decode_record(record)
            else:
                admit_context_metadata(materialization)
    except MessageLogGenerationMaterializationRejected as error:
        store = superseded_store(
            instance_root=instance_root,
            database_path=database_path,
            rejection=error.rejection,
        )
        if store is not None:
            superseded.append(store)
            return
        violations.append(
            InstanceStoreViolation(
                relative_path=relative_path,
                kind=InstanceStoreViolationKind.INVALID_MESSAGE_LOG,
                reason=str(error),
            )
        )
    except LegacyRuntimeStateDetected as error:
        unreadable = isinstance(error.__cause__, sqlite3.DatabaseError)
        (damaged if is_context and unreadable else violations).append(
            _invalid_message_log(relative_path, str(error))
        )
    except (ActorStateUpgradeFailed, ValueError, sqlite3.DatabaseError) as error:
        (damaged if is_context else violations).append(
            _invalid_message_log(relative_path, str(error))
        )


def _invalid_message_log(relative_path: Path, reason: str) -> InstanceStoreViolation:
    return InstanceStoreViolation(
        relative_path=relative_path,
        kind=InstanceStoreViolationKind.INVALID_MESSAGE_LOG,
        reason=reason,
    )


def _relative_error_path(instance_root: Path, error: OSError) -> Path:
    if error.filename is None:
        return Path(".")
    error_path = Path(error.filename)
    try:
        return error_path.relative_to(instance_root)
    except ValueError:
        return Path(".")


def _raise_rejected(
    instance_root: Path,
    violations: list[InstanceStoreViolation],
) -> None:
    ordered = tuple(
        sorted(
            violations,
            key=lambda violation: (
                violation.relative_path.as_posix(),
                violation.kind.value,
            ),
        )
    )
    raise InstanceStoreGenerationRejected(
        instance_root=instance_root,
        violations=ordered,
    )


__all__ = [
    "InstanceStoreGenerationRejected",
    "InstanceStoreInspection",
    "InstanceStoreMustBeRecreated",
    "InstanceStoreViolation",
    "InstanceStoreViolationKind",
    "InstanceWrittenByDevelopmentBuild",
    "SupersededStore",
    "inspect_instance_store_generation",
    "inspect_instance_store_generation_sync",
    "raise_store_refusal",
    "superseded_store",
]
