"""Authoritative changed, targeted, and final test feedback gates."""

from __future__ import annotations

import array
import ast
import fcntl
import hashlib
import io
import json
import os
import plistlib
import re
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tomllib
import traceback
import zipfile
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Annotated, BinaryIO, NoReturn

import anyio
import psutil
import typer
from dashboard_release_input import DashboardReleaseInput, NpmInstall
from declared_paths import declared_path_sets
from git_command import GitCommandError, changed_paths, git_output
from local_launch_contract import LaunchEffect, local_launch_effect
from operation_result import OperationResult, OperationStatus, status_for_exit_code
from perdura.infra.config.host_environment import PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV
from perdura.infra.plugin.builtin_declaration_documents import (
    write_builtin_declaration_documents,
)
from perdura.infra.runtime.execution.task_environment import (
    require_shared_task_environment,
)
from prepared_environment import preparation_root, prepared_runtime_cache_lease
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from repository_bytecode_cache import (
    restore_repository_bytecode,
    store_repository_bytecode,
)
from repository_inventory import RepositoryInventoryError, repository_inventory
from repository_modules import repository_module
from schedule_weights import (
    WEIGHTS_FILE,
    file_slices,
    load_weights,
    names_node,
    static_test_nodes,
)
from test_dependence import (
    DependenceResult,
    DependenceSelection,
    ImportBoundary,
    import_closure,
    select_test_files_for,
    select_unit_files,
)
from test_execution_record import (
    LineSelection,
    environment_site,
    install_child_hook,
    publish_line_record,
    remove_child_hook,
    select_by_lines,
)
from test_execution_record import (
    record_path as line_record_path,
)
from test_impact import (
    IMPACT_DIR_ENV,
    LINES_DIR_ENV,
    SelectionRoots,
    nearest_pass,
    paths_since,
    publish_map,
    record_pass,
    select_by_impact,
)
from typer._click.exceptions import UsageError
from validation_cache import validation_cache_root
from validation_receipt import (
    DELIVERY_BRANCH,
    FIRST_FAILURE_EXCEPTION_TYPE_LIMIT,
    FIRST_FAILURE_LOCATION_LIMIT,
    FIRST_FAILURE_MESSAGE_LIMIT,
    CiObligations,
    CommonShardOutcome,
    FailureKind,
    FailurePhase,
    FinalReceiptShard,
    FinalSliceEvidence,
    FirstFailure,
    PhaseTiming,
    ReceiptGate,
    ReceiptVerdictKind,
    ShardEvidenceClass,
    ShardOutcomeStatus,
    UnitSelectionMode,
    ValidationReceipt,
    WorkspaceBaseError,
    bounded_text,
    build_member_evidence,
    combine_slice_receipts,
    command_digest,
    member_commit_shape_errors,
    member_contribution_paths,
    member_receipt_path,
    member_receipt_verdict,
    nearest_member_test_evidence,
    publish_member_validation_receipt,
    publish_validation_receipt,
    recent_recoveries,
    resolve_git_revision,
    workspace_base,
)
from worker_memory import WorkerMemoryWatch, report_worker_memory

# A killed run loses everything a block-buffered stdout was still holding, so
# an abort's own diagnosis is missing the very output that would explain how
# far it got. Line-buffering here costs nothing while healthy and is the only
# thing that survives an abrupt kill. `sys.stdout`/`sys.stderr` are typed as
# the broader `TextIO`, which has no `reconfigure`; narrow to the concrete
# `TextIOWrapper` every real process start actually has instead of widening
# the type checker's view with an ignore.
if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(line_buffering=True)
if isinstance(sys.stderr, io.TextIOWrapper):
    sys.stderr.reconfigure(line_buffering=True)

REPO_ROOT = Path(__file__).resolve().parents[4]
# The gate manifest, as a repository-relative path.
GATE_MANIFEST = "tools/perdura_development/config/test-gates.toml"
DEFAULT_CONFIG = REPO_ROOT / GATE_MANIFEST
# The maintainer delivery manifest at the repository root. The public tree
# carries none.
SIGNETUM_MANIFEST_NAME = "signetum.toml"
SIGNETUM_MANIFEST = REPO_ROOT / SIGNETUM_MANIFEST_NAME
# quality_gate.sh remains the single definition of what static analysis is; this
# module owns only when it runs and what evidence that produces.
# Long enough for a faulthandler dump across every worker, short enough that a
# process too broken to dump does not become a second unbounded wait.
_ABORT_DUMP_GRACE_S = 30.0
# Distinct from any pytest exit code, so a hang never reads as a test failure.
_HUNG_JOB_EXIT_CODE = 99
_CI_DIAGNOSTIC_FILE_BYTES = 32 * 1024 * 1024
_STATIC_GATE_SCRIPT = "./tools/perdura_development/scripts/validation/quality_gate.sh"
# The static gate takes its scope as an argument. `final` judges the whole tree
# with every check; `member` judges what one member owns and additionally needs
# the workspace's base, its ratchet baseline and the member's changed paths to
# narrow and to ratchet against.
STATIC_GATE_COMMAND = (_STATIC_GATE_SCRIPT, "final")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Construct a fixed quality_gate argv with separate base and path arguments; the actual shell commands and their Python entrypoints are independently inspected by the launch-effect authority.",
)
def _member_static_gate_command(
    base_commit: str, ratchet_baseline: str, changed_paths_file: Path
) -> list[str]:
    return [
        _STATIC_GATE_SCRIPT,
        "member",
        "--base",
        base_commit,
        "--ratchet-baseline",
        ratchet_baseline,
        "--changed-paths-file",
        os.fspath(changed_paths_file),
    ]


_JSON_COMMANDS = frozenset(
    {"targeted", "static", "changed", "member", "final", "signetum-check"}
)
RAMDISK_ROOT_ENV = "PERDURA_TEST_RAMDISK"
INTEGRATION_ASSET_REPORT_ENV = "PERDURA_INTEGRATION_ASSET_REPORT_DIR"
# The automatic volume's declared capacity: 2.5 times the largest peak an
# attached integration shard has reached since its live Task environments became
# clones of one shared seed (3.19 GB). The volume mounts only when the host can
# spare all of it plus its reserve (`_planned_ramdisk_size_mb`); a shard that
# outgrows it fails with ENOSPC in its own tests after the half-capacity warning
# has named the peak, and the size is raised here.
_RAMDISK_SIZE_MB = 8192
# Half the declared capacity: a peak past it is the notice to raise the size
# while the shard still fits.
_RAMDISK_WARNING_RATIO = 0.5
# Invocation-unique names identify disposable test I/O. Runtime sockets use
# their own short per-user root through sandbox/temp_root.py.
_RAMDISK_VOLUME_PREFIX = "PerduraRAM-"
_SCRATCH_PREFIX = "ptg-"
_RAMDISK_GUARDIAN_EXIT_GRACE_S = 60.0
_RAMDISK_DETACH_GRACE_S = 30.0
_RAMDISK_DETACH_POLL_S = 0.1
# Historical worst observed contention-driven `integration_final` failure
# count on this repository, measured with every shard in one shared job
# wave rather than one job at a time: "24, then 23, then 18 nodes" across
# four complete-gate runs on one batch. Thirty keeps margin above that
# highest observed number while refusing to grind a genuinely broken build
# through hundreds of one-by-one solo reruns to manufacture a slow, false
# "passed".
_FLAKY_SOLO_RETRY_CEILING = 30
_RAMDISK_JOB_EXIT_GRACE_S = 10.0
# How often the guardian samples the attached volume and the integration
# memory probe samples host memory.
_SAMPLE_INTERVAL_S = 5.0
_active_ramdisk_guardian_fd: int | None = None
# Ownership records this process created, by path, with the descriptor whose
# lock marks the owning guardian alive (`_hold_ramdisk_ownership`).
_held_ramdisk_records: dict[Path, int] = {}
# Scratch roots `_temporary_root` created for this invocation and still holds:
# its RAM volume root or its own unique temporary directory. Jobs run one at a
# time, so a process still running from one of them after a job ends is this
# invocation's leftover; a concurrent gate holds its own, different roots.
_held_scratch_roots: list[Path] = []
_invocation_error = False
# The first refusal this invocation stated, and every failed shard report log
# it kept; the public result reports both.
_refusal: tuple[str, str] | None = None
_retained_report_logs: list[Path] = []
_REPORT_LOG_IDENTITY = secrets.token_hex(8)
CONTROLLED_TEST_ROOTS = (
    (REPO_ROOT / "packages/perdura/tests").resolve(),
    (REPO_ROOT / "apps/perdura-cli/tests").resolve(),
)
FRONT_END_ROOT = "apps/dashboard-web"
_CONTRACT_FAMILY_PATTERN = re.compile(
    r"pytest\.mark\.contract_family\(\s*[\"']([^\"']+)[\"']\s*\)"
)


def _front_end_test_command() -> list[str]:
    budget_ms = str(int(_declared_time_bounds().test_seconds * 1000))
    return [
        "mise",
        "exec",
        "--",
        "npm",
        "--prefix",
        FRONT_END_ROOT,
        "test",
        "--",
        "--testTimeout",
        budget_ms,
        "--hookTimeout",
        budget_ms,
    ]


def _front_end_suite_commands(fixture_output: str) -> tuple[list[str], ...]:
    """The whole front-end suite: its tests, then the component fixture.

    The fixture mounts the real shell over documents the generated Dashboard
    schemas parse, so building it and running its own browser verification is
    how a contract change that left those documents behind fails here rather
    than in the next demo. A targeted run selects test files and runs only the
    first command.
    """
    npm_run = ["mise", "exec", "--", "npm", "--prefix", FRONT_END_ROOT, "run"]
    return (
        _front_end_test_command(),
        [*npm_run, "build:fixture", "--", fixture_output],
        [
            *npm_run,
            "verify:fixture",
            "--",
            fixture_output,
            f"{_declared_time_bounds().test_seconds:g}",
        ],
    )


_FRONT_END_PREFIX = f"{FRONT_END_ROOT}/"
# Inputs every Dashboard test reads beside its imports: the dependency
# manifests and the test runner's own configuration.
_FRONT_END_WHOLE_SUITE_PATHS = frozenset(
    {
        "package.json",
        "package-lock.json",
        f"{FRONT_END_ROOT}/package.json",
        f"{FRONT_END_ROOT}/tsconfig.json",
        f"{FRONT_END_ROOT}/vite.config.ts",
    }
)
# Each OpenAPI document the Dashboard generates a client from, and that client.
_GENERATED_CLIENT_SCHEMAS = {
    "schemas/openapi/public-v1.json": "public",
    "schemas/openapi/ui-v1.json": "ui",
    "schemas/openapi/bridge-v1.json": "bridge",
}
_GENERATED_CLIENT_GENERATORS = frozenset(
    {
        f"{FRONT_END_ROOT}/orval.config.ts",
        f"{FRONT_END_ROOT}/scripts/ensure-generated-api.mjs",
        f"{FRONT_END_ROOT}/scripts/finalize-generated-api.mjs",
    }
)
_FRONT_END_FIXTURE_ROOT = f"{FRONT_END_ROOT}/fixtures"
_FRONT_END_TEST_FILE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")
# A test that reads files from disk depends on what no import graph shows.
_FRONT_END_DISK_READER = re.compile(
    r"""from\s+["'](?:node:)?fs(?:/promises)?["']|\bts\.sys\b|import\.meta\.glob"""
)


class MemberFrontendSelection(BaseModel):
    """What the member front-end shard runs for a set of changed paths.

    `related` are Dashboard-relative files the test runner's dependency graph
    starts from; `whole_suite` are paths that need every test. The component
    fixture runs when a component, stylesheet, fixture or generated contract
    changed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    related: tuple[str, ...] = ()
    disk_readers: tuple[str, ...] = ()
    whole_suite: tuple[str, ...] = ()
    fixture: bool = False

    @property
    def required(self) -> bool:
        return bool(self.related or self.whole_suite)


def _generated_client_files(client: str) -> tuple[str, ...]:
    return (
        f"src/generated/{client}/client.ts",
        f"src/generated/{client}/schemas/index.ts",
    )


def _front_end_disk_readers(repository: Path) -> tuple[str, ...]:
    listed = git_output(repository, "ls-files", "-z", "--", FRONT_END_ROOT)
    readers: list[str] = []
    for path in sorted(item for item in listed.split("\0") if item):
        if _FRONT_END_TEST_FILE.search(path) is None:
            continue
        text = (repository / path).read_text(encoding="utf-8", errors="replace")
        if _FRONT_END_DISK_READER.search(text) is not None:
            readers.append(path.removeprefix(_FRONT_END_PREFIX))
    return tuple(readers)


def select_member_frontend(
    repository: Path, changed_paths: tuple[str, ...]
) -> MemberFrontendSelection:
    """The Dashboard tests related to these paths, or none without a Dashboard path.

    A changed Dashboard file starts the dependency graph from itself. An
    OpenAPI document the Dashboard generates a client from, or that client's
    generator, starts it from the generated client. Tests that read files from
    disk run with any related selection. Dependency manifests, the runner's
    configuration and a deleted Dashboard file need the whole suite.
    """
    related: set[str] = set()
    whole_suite: list[str] = []
    fixture = False
    for path in sorted(set(changed_paths)):
        if path in _FRONT_END_WHOLE_SUITE_PATHS:
            whole_suite.append(path)
        elif path in _GENERATED_CLIENT_SCHEMAS:
            related.update(_generated_client_files(_GENERATED_CLIENT_SCHEMAS[path]))
            fixture = True
        elif path in _GENERATED_CLIENT_GENERATORS:
            for client in _GENERATED_CLIENT_SCHEMAS.values():
                related.update(_generated_client_files(client))
            fixture = True
        elif path.startswith(_FRONT_END_PREFIX):
            if not (repository / path).is_file():
                whole_suite.append(path)
                continue
            related.add(path.removeprefix(_FRONT_END_PREFIX))
            fixture = fixture or (
                _path_matches(path, _FRONT_END_FIXTURE_ROOT)
                or (
                    path.startswith(f"{_FRONT_END_PREFIX}src/")
                    and path.endswith((".tsx", ".css"))
                    and _FRONT_END_TEST_FILE.search(path) is None
                )
            )
    if whole_suite:
        return MemberFrontendSelection(whole_suite=tuple(whole_suite), fixture=True)
    readers = _front_end_disk_readers(repository) if related else ()
    return MemberFrontendSelection(
        related=tuple(sorted(related)), disk_readers=readers, fixture=fixture
    )


def _front_end_related_commands(
    selection: MemberFrontendSelection, fixture_output: str
) -> tuple[list[str], ...]:
    """The selected tests through the runner's graph, then the fixture if owed.

    The runner starts in the Dashboard root, as `npm test` does, after the
    generated clients the selection starts from are current.
    """
    budget_ms = str(int(_declared_time_bounds().test_seconds * 1000))
    npm_run = ["mise", "exec", "--", "npm", "--prefix", FRONT_END_ROOT, "run"]
    commands = [
        [*npm_run, "generate:api:ensure"],
        [
            "mise",
            "exec",
            "-C",
            FRONT_END_ROOT,
            "--",
            "npm",
            "exec",
            "--",
            "vitest",
            "related",
            "--run",
            "--passWithNoTests",
            "--testTimeout",
            budget_ms,
            "--hookTimeout",
            budget_ms,
            *sorted({*selection.related, *selection.disk_readers}),
        ],
    ]
    if selection.fixture:
        commands.extend(_front_end_suite_commands(fixture_output)[1:])
    return tuple(commands)


@contextmanager
def _front_end_fixture_output(environment: dict[str, str] | None) -> Iterator[str]:
    """A disposable directory for one suite's fixture build and captures."""
    with _temporary_directory(
        prefix="perdura-component-fixture-",
        dir=None if environment is None else environment.get("TMPDIR"),
    ) as output:
        yield output


# How a duration key names the width beside it is one rule, owned by the gate
# that reads the metrics file this one writes.
_budget_gate = repository_module(".github/ci/checks/check_budgets.py")


DESKTOP_ROOT = "apps/dashboard-desktop"
_DESKTOP_SUITE_COMMANDS: tuple[list[str], ...] = (
    [
        "mise",
        "exec",
        "--",
        "cargo",
        "test",
        "--offline",
        "--locked",
        "--manifest-path",
        f"{DESKTOP_ROOT}/src-tauri/Cargo.toml",
    ],
)


def _touches_desktop(changed_paths: tuple[str, ...]) -> bool:
    """Whether a change reaches the desktop shell, whose suites pytest cannot run.

    The shell's Rust product tests are an obligation selection reports beside
    the front-end suite.
    """
    return any(_path_matches(path, DESKTOP_ROOT) for path in changed_paths)


def _run_desktop_suite(environment: dict[str, str]) -> float:
    desktop_environment = {
        **environment,
        "CARGO_TARGET_DIR": os.fspath(validation_cache_root(REPO_ROOT) / "cargo"),
    }
    return sum(
        _execute(command, desktop_environment, shard="desktop")
        for command in _DESKTOP_SUITE_COMMANDS
    )


# Paths that change what the front-end suite renders, including a backend API
# shape. Anything else the classifier does not recognize still requires the
# suite. Only a diff whose every path is listed here skips it.
_FRONTEND_RELEVANT_FILES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "tools/perdura_development/scripts/generation/generate_boundary_openapi.py",
        # The suite runner. Its validation directory is otherwise irrelevant.
        "tools/perdura_development/scripts/validation/test_gate.py",
    }
)
_FRONTEND_RELEVANT_PREFIXES = (
    "apps/dashboard-web",
    "schemas/openapi",
)
_FRONTEND_IRRELEVANT_FILES = frozenset(
    {
        "signetum.toml",
        GATE_MANIFEST,
        WEIGHTS_FILE,
        "pyproject.toml",
        "uv.lock",
        "mise.toml",
        "Justfile",
        ".pre-commit-config.yaml",
        "_typos.toml",
        ".secrets.baseline",
        "conftest.py",
    }
)
_FRONTEND_IRRELEVANT_PREFIXES = (
    "docs",
    "changes",
    # Desktop native sources stay unclassified: they own commands and
    # serialized status the dashboard consumes. A desktop markdown file
    # still matches the documentation rule above.
    "packages/perdura/tests",
    "packages/perdura-sdk/tests",
    "packages/perdura-abi/tests",
    "apps/perdura-cli/tests",
    "tools/perdura_development/scripts/validation",
)


def _frontend_path_irrelevant(path: str) -> bool:
    if path in _FRONTEND_IRRELEVANT_FILES or path.endswith(".md"):
        return True
    return any(_path_matches(path, prefix) for prefix in _FRONTEND_IRRELEVANT_PREFIXES)


def _frontend_path_relevant(path: str) -> bool:
    if path in _FRONTEND_RELEVANT_FILES:
        return True
    return any(_path_matches(path, prefix) for prefix in _FRONTEND_RELEVANT_PREFIXES)


def _touches_front_end(changed_paths: tuple[str, ...]) -> bool:
    """Whether the front-end suite has to run for these paths.

    The suite runs for the dashboard, a backend API shape, or any path the
    classifier does not recognize. It does not run only when every path is
    classified as leaving the front end unchanged. An empty path list is that
    case. The caller treats an unreadable diff as required before calling.
    """
    return any(
        not _frontend_path_irrelevant(path) or _frontend_path_relevant(path)
        for path in changed_paths
    )


class GateMode(str, Enum):
    TARGETED = "targeted"
    CHANGED = "changed"
    FINAL = "final"
    MEMBER = "member"
    BATCH = "batch"


class FinalShard(str, Enum):
    UNIT = "unit"
    INTEGRATION = "integration"
    COMPATIBILITY = "compatibility"


class StaticScope(str, Enum):
    FINAL = "final"


class ScratchStorage(str, Enum):
    SYSTEM = "system"
    AUTOMATIC_INTEGRATION = "automatic_integration"


class ChangedRequirement(str, Enum):
    SUPPLEMENTAL = "supplemental"
    COMPLETE = "complete"


class GateShard(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    paths: tuple[str, ...] = Field(min_length=1)
    excludes: tuple[str, ...]
    workers: int = Field(ge=0)
    metric: str
    # What one worker of this shard holds in memory. Zero means memory does
    # not scale the width; effective CPUs, the ceiling and the operator limit
    # still do.
    worker_memory_mb: int = Field(ge=0, default=0)


class WorkerBudget(BaseModel):
    """The shared ceiling and per-worker reserve of every parallel partition.

    Effective CPUs, live memory under ``worker_memory_mb``, this ceiling and
    the operator limit choose one width. The ceiling stays above the CPUs and
    affordable memory of the host this budget is sized for, so it does not set
    a separate unit, integration or compatibility target. Startup load is
    diagnostic and is not an input to that width.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    ceiling: int = Field(ge=1)
    worker_memory_mb: int = Field(ge=1)


class WorkerAllocation(BaseModel):
    """A worker count and the observation that produced it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int = Field(ge=0)
    rationale: str


class GateMeasurement(BaseModel):
    """One timed run: what it measured, how long it took, how wide it ran.

    The width travels with the duration because a duration alone is not a
    measurement of this repository -- a shard runs as wide as the machine
    affords at start, so the same tree produces different wall clocks and
    nothing in a recorded series says which is which.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    metric: str = Field(min_length=1)
    seconds: float = Field(ge=0.0)
    workers: int = Field(ge=0)


class ShardPlan(BaseModel):
    """Selection varies by gate; execution order and setup do not."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: GateMode
    static_command: tuple[str, ...] = ()
    collection_roots: tuple[Path, ...] = ()
    unit: GateShard | None = None
    compatibility: GateShard | None = None
    integration: GateShard | None = None
    accept_empty_integration: bool = False
    frontend: bool = False
    # Absent runs the whole front-end suite.
    frontend_selection: MemberFrontendSelection | None = None
    desktop: bool = False


class ShardResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    shard: FinalShard
    measurement: GateMeasurement
    recovered: tuple[FirstFailure, ...]
    terminal_test_count: int


class ShardPlanResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    timings: tuple[PhaseTiming, ...]
    shards: tuple[ShardResult, ...]

    @property
    def recovered(self) -> tuple[FirstFailure, ...]:
        return tuple(failure for shard in self.shards for failure in shard.recovered)

    @property
    def integration_terminal_test_count(self) -> int:
        return sum(
            shard.terminal_test_count
            for shard in self.shards
            if shard.shard is FinalShard.INTEGRATION
        )


class RamdiskReady(BaseModel):
    """The exact automatic volume whose lifetime the guardian owns."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    device: str = Field(pattern=r"^/dev/disk\d+$")
    guardian_pid: int = Field(gt=0)
    mountpoint: Path
    size_mb: int = Field(gt=0)


class RamdiskOwnership(BaseModel):
    """Recovery identity retained outside the owned volume until release."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    device: str = Field(pattern=r"^/dev/disk\d+$")
    mountpoint: Path
    volume_uuid: str | None = None


class RamdiskEntity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    device: str | None = Field(default=None, alias="dev-entry")
    mountpoint: str | None = Field(default=None, alias="mount-point")


class RamdiskImage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    path: str = Field(alias="image-path")
    entities: tuple[RamdiskEntity, ...] = Field(alias="system-entities")


class RamdiskImages(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    images: tuple[RamdiskImage, ...]


class RamdiskPhysicalStore(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    identifier: str = Field(
        alias="APFSPhysicalStore",  # pragma: allowlist secret - public macOS plist key
        pattern=r"^disk\d+(?:s\d+)*$",
    )


class RamdiskStoreDevice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    device: str = Field(alias="DeviceNode", pattern=r"^/dev/disk\d+(?:s\d+)*$")
    whole_disk: bool = Field(alias="WholeDisk")
    parent_disk: str | None = Field(
        default=None, alias="ParentWholeDisk", pattern=r"^disk\d+$"
    )


class RamdiskVolume(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)

    name: str = Field(alias="VolumeName")
    uuid: str = Field(alias="VolumeUUID")
    mountpoint: Path = Field(alias="MountPoint")
    physical_stores: tuple[RamdiskPhysicalStore, ...] = Field(
        alias="APFSPhysicalStores",  # pragma: allowlist secret - public macOS plist key
        min_length=1,
        max_length=1,
    )


class GuardianVolumeResult(BaseModel):
    """The guardian's final sampled volume observation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    guardian_pid: int = Field(gt=0)
    peak_used_bytes: int = Field(ge=0)


class RamVolumeObservation:
    """Invocation-local high-water state fed by guardian samples.

    `capacity_bytes` starts as the provisional ceiling a caller must supply
    before the automatic volume is even known to exist (both `final()` call
    sites construct this before `_owned_macos_ramdisk`'s guardian subprocess
    has measured live headroom). `rebind_capacity_bytes` corrects it to the
    guardian's real attached size (`RamdiskReady.size_mb`) the moment that
    size becomes known -- `_macos_ramdisk` calls it before the guardian's
    result is applied -- so the warning always compares usage against the
    capacity actually mounted, never the historical ceiling constant.

    The guardian samples the volume for the whole shard and reports one peak
    when it releases the volume; the peak past half the capacity warns once.
    """

    def __init__(self, capacity_bytes: int) -> None:
        self._validate_capacity(capacity_bytes)
        self._capacity_bytes = capacity_bytes
        self._peak_bytes = 0
        self._warning_emitted = False
        self._observed = False
        self._attached = False
        self._lock = threading.Lock()

    @staticmethod
    def _validate_capacity(capacity_bytes: int) -> None:
        if capacity_bytes <= 0:
            raise ValueError(
                "[test_gate.RamVolumeObservation] capacity must be positive; "
                f"capacity_bytes={capacity_bytes}"
            )

    def rebind_capacity_bytes(self, capacity_bytes: int) -> None:
        """Replace the provisional capacity with the real attached size.

        Must run before the first `observe()`: once usage has been sampled
        against a capacity, changing that capacity out from under an
        already-computed peak or warning state would make the emitted
        warning (or its silent absence) describe a capacity nothing was
        ever actually measured against.

        This is also where `attached` becomes true, because a real attached
        size is the only thing that produces this call: `_macos_ramdisk`
        reaches it only after `_owned_macos_ramdisk` has yielded a mounted
        volume, and a run whose host could not spare the memory
        (`_planned_ramdisk_size_mb` returning `None`) never gets here at all.
        """
        self._validate_capacity(capacity_bytes)
        with self._lock:
            if self._observed:
                raise RuntimeError(
                    "[test_gate.RamVolumeObservation.rebind_capacity_bytes] "
                    "capacity cannot be rebound after observation has started; "
                    f"capacity_bytes={capacity_bytes}"
                )
            self._capacity_bytes = capacity_bytes
            self._attached = True

    @property
    def attached(self) -> bool:
        """Whether the automatic RAM volume was really mounted for this run."""
        with self._lock:
            return self._attached

    @property
    def capacity_bytes(self) -> int:
        return self._capacity_bytes

    @property
    def peak_bytes(self) -> int:
        with self._lock:
            return self._peak_bytes

    @property
    def peak_ratio(self) -> float:
        return self.peak_bytes / self._capacity_bytes

    def observe(self, used_bytes: int) -> None:
        if used_bytes < 0:
            raise ValueError(
                "[test_gate.RamVolumeObservation.observe] usage must be non-negative; "
                f"used_bytes={used_bytes} capacity_bytes={self._capacity_bytes}"
            )
        with self._lock:
            self._observed = True
            observed_peak = max(self._peak_bytes, used_bytes)
            self._peak_bytes = observed_peak
            should_warn = (
                not self._warning_emitted
                and observed_peak / self._capacity_bytes >= _RAMDISK_WARNING_RATIO
            )
            if should_warn:
                self._warning_emitted = True
        if should_warn:
            typer.echo(
                "[test_gate] location=automatic integration RAM volume; "
                "cause=integration RAM volume nearing capacity; "
                f"context=observed_peak_bytes={observed_peak}, "
                f"capacity_bytes={self._capacity_bytes}, "
                f"threshold_ratio={_RAMDISK_WARNING_RATIO}",
                err=True,
            )


class ChangedImpact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    paths: tuple[str, ...] = Field(min_length=1)
    tests: tuple[str, ...] = ()
    families: tuple[str, ...] = ()
    requirement: ChangedRequirement


class ContractFamily(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)


class IntegrationAssetObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: str = Field(min_length=1)
    family: str = Field(min_length=1)
    group: str | None
    seconds: float = Field(ge=0.0)


class IntegrationAssetInventoryItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    node_id: str = Field(min_length=1)
    family: str = Field(min_length=1)


def _read_integration_asset_observations(
    report_root: Path,
) -> tuple[IntegrationAssetObservation, ...]:
    observations: list[IntegrationAssetObservation] = []
    for report_path in sorted(report_root.glob("worker-*.jsonl")):
        for line in report_path.read_text(encoding="utf-8").splitlines():
            observations.append(IntegrationAssetObservation.model_validate_json(line))
    return tuple(observations)


def _read_integration_asset_inventory(
    report_root: Path,
) -> tuple[IntegrationAssetInventoryItem, ...]:
    inventory: list[IntegrationAssetInventoryItem] = []
    for report_path in sorted(report_root.glob("inventory-*.jsonl")):
        for line in report_path.read_text(encoding="utf-8").splitlines():
            inventory.append(IntegrationAssetInventoryItem.model_validate_json(line))
    return tuple(inventory)


def _integration_family_inventory(
    inventory: tuple[IntegrationAssetInventoryItem, ...],
) -> dict[str, tuple[int, int]]:
    unique: dict[str, str] = {}
    for item in inventory:
        previous = unique.get(item.node_id)
        if previous is not None and previous != item.family:
            raise ValueError(
                "location=test_gate._integration_family_inventory "
                "cause=node has conflicting family owners "
                f"context=node_id={item.node_id!r} owners={(previous, item.family)!r}"
            )
        unique[item.node_id] = item.family
    family_files: dict[str, set[str]] = {}
    family_nodes: dict[str, int] = {}
    for node_id, family in unique.items():
        family_files.setdefault(family, set()).add(node_id.split("::", maxsplit=1)[0])
        family_nodes[family] = family_nodes.get(family, 0) + 1
    return {
        family: (len(files), family_nodes[family])
        for family, files in sorted(family_files.items())
    }


def _report_integration_assets(report_root: Path) -> None:
    observations = _read_integration_asset_observations(report_root)
    inventory = _read_integration_asset_inventory(report_root)
    family_summary = _integration_family_inventory(inventory)
    typer.echo(
        f"mode=final integration_asset_nodes={len({item.node_id for item in inventory})} "
        f"integration_asset_groups={len({item.group for item in observations if item.group is not None})}"
    )
    for family, (files, nodes) in family_summary.items():
        typer.echo(
            f"mode=final integration_asset_family={family} files={files} nodes={nodes}"
        )


class ChangedGate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    global_paths: tuple[str, ...]
    source_roots: tuple[str, ...] = Field(min_length=1)
    impacts: tuple[ChangedImpact, ...] = Field(min_length=1)


class ShardTimeBounds(BaseModel):
    """The wall-clock bounds a shard and each of its tests run under.

    A shard with no bound is indistinguishable from a slow one: the gate waits
    forever and reports nothing an operator can act on. One repository-level
    default covers every shard, and `shards` names the exceptions.
    `test_seconds` bounds one test; it stays below every shard bound, so a hung
    test ends its own worker and the shard bound is left for a hang outside any
    test.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    default_seconds: float = Field(gt=0.0)
    test_seconds: float = Field(gt=0.0)
    shards: dict[str, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _test_bound_below_every_shard_bound(self) -> ShardTimeBounds:
        shard_bounds = {"default": self.default_seconds, **self.shards}
        reaching = {
            name: bound
            for name, bound in shard_bounds.items()
            if bound <= self.test_seconds
        }
        if reaching:
            raise ValueError(
                "ShardTimeBounds.test_seconds: must be below every shard bound; "
                f"test_seconds={self.test_seconds} reaching={reaching}"
            )
        return self

    def seconds(self, shard: str) -> float:
        return self.shards.get(shard, self.default_seconds)


class FlakeRecord(BaseModel):
    """When a node that keeps needing the solo retry is named.

    A node recovered in this run that the stored receipts also recovered in at
    least `flake_repeat_threshold` of the latest `flake_window_receipts`,
    counting this run, blocks member readiness. Final reports the same count.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    flake_window_receipts: int = Field(ge=1)
    flake_repeat_threshold: int = Field(ge=1)


class ScriptAuthority(BaseModel):
    """One declared validation script and whether a gate runs it.

    check_validation_authority.py checks the declaration against the gate.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    gated: bool
    reason: str = ""


class TestGateManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    time_bounds: ShardTimeBounds
    flakes: FlakeRecord
    authorities: dict[str, ScriptAuthority] = Field(default_factory=dict)
    worker_budget: WorkerBudget
    test_roots: tuple[str, ...] = Field(min_length=1)
    dedicated_markers: tuple[str, ...]
    ci_only_jobs: dict[str, str]
    ci_marker_excludes: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    ci_obligations: CiObligations
    dedicated_paths: tuple[str, ...] = ()
    performance_paths: tuple[str, ...] = ()
    unit_final: GateShard
    integration_final: GateShard
    compatibility_final: GateShard
    targeted: dict[str, GateShard]
    changed: ChangedGate
    contract_families: tuple[ContractFamily, ...] = ()
    selection: DependenceSelection = Field(default_factory=DependenceSelection)


# The bounds in force for this invocation. Set from the manifest each command
# loads; a command that loads none (`static`) reads the default manifest's
# `[time_bounds]` when it first needs a bound.
_shard_time_bounds: ShardTimeBounds | None = None


def _declared_time_bounds() -> ShardTimeBounds:
    global _shard_time_bounds
    if _shard_time_bounds is None:
        with DEFAULT_CONFIG.open("rb") as handle:
            _shard_time_bounds = ShardTimeBounds.model_validate(
                tomllib.load(handle)["time_bounds"]
            )
    return _shard_time_bounds


def _time_bound(shard: str) -> float:
    return _declared_time_bounds().seconds(shard)


def _test_timeout_argument() -> str:
    """The per-test bound every pytest job this gate starts runs under."""
    return f"--timeout={_declared_time_bounds().test_seconds:g}"


# What this invocation actually ran, in order, for the evidence document. A
# shard is recorded only after it succeeds: a failing shard ends the gate and
# publishes nothing, so there is no outcome to describe.
_executed_shards: list[CommonShardOutcome] = []

# First-attempt pytest node outcomes of this invocation, for the installed
# Skill's failure memory. A solo retry never changes them.
_first_attempt_failed: set[str] = set()
_first_attempt_passed: set[str] = set()
# Where `signetum-check` writes them: its `{signetum.node_report_file}` argument.
_node_report_path: Path | None = None
# A positive decimal operator cap. Absent means the project budget stands.
_OPERATOR_WORKER_LIMIT = "SIGNETUM_VALIDATION_WORKER_LIMIT"
# Set in an xdist worker: this process is already one lane of a fan-out.
_XDIST_WORKER = "PYTEST_XDIST_WORKER"


def _observe_first_attempt(outcomes: ReportLogOutcomes) -> None:
    _first_attempt_failed.update(
        _strip_xdist_group_suffix(node) for node in outcomes.failures
    )
    _first_attempt_passed.update(
        _strip_xdist_group_suffix(node) for node in outcomes.passed
    )


def _write_node_report() -> None:
    """Hand the engine the first-attempt node outcomes when it asks for them.

    `{"failed": [...], "passed": [...], "unreached": [...]}`: `unreached` are
    selected nodes with no verdict yet. The report is replaced atomically when
    stages are planned, after each settles and at exit, so a kill at any
    moment leaves a current report.
    """
    if _node_report_path is None:
        return
    outcomes = {
        "failed": sorted(_first_attempt_failed),
        "passed": sorted(_first_attempt_passed - _first_attempt_failed),
    }
    unreached = _unreached_nodes()
    outcomes["unreached"] = list(unreached)
    _settle_owed_entries(outcomes, unreached)
    staged = _node_report_path.with_name(f".{_node_report_path.name}.{os.getpid()}.tmp")
    staged.write_text(json.dumps(outcomes), encoding="utf-8")
    staged.replace(_node_report_path)


def _record_shard(
    shard: str, arguments: list[str], evidence: ShardEvidenceClass
) -> None:
    _executed_shards.append(
        CommonShardOutcome(
            name=f"perdura:{shard}",
            command_digest=command_digest(arguments),
            evidence=evidence,
            status=ShardOutcomeStatus.PASSED,
            # Only a shard whose result depends on when it was taken records
            # the instant it was taken.
            observed_at=(
                datetime.now(UTC).isoformat()
                if evidence is ShardEvidenceClass.WORLD
                else None
            ),
            waivers=(),
            findings=(),
        )
    )


app = typer.Typer(add_completion=False, no_args_is_help=True)


def _diagnostic(mode: GateMode, location: str, cause: str, context: str) -> str:
    return (
        f"[test_gate] location={location}; cause={cause}; "
        f"context=mode={mode.value}, {context}"
    )


def _fail(mode: GateMode, location: str, cause: str, context: str) -> NoReturn:
    global _invocation_error, _refusal
    _invocation_error = True
    _refusal = (cause, context)
    typer.echo(_diagnostic(mode, location, cause, context), err=True)
    raise typer.Exit(code=2)


def _normalise_public_exit_code(
    raw_code: int, *, invocation_error: bool = False
) -> int:
    """Map implementation exits onto the public gate result contract.

    ``2`` is reserved for invocation/manifest errors. Test or static failures
    are ``3``; infrastructure failures, including a hung job, are ``4``.
    Keeping this mapping at the process boundary prevents individual phases
    from becoming competing result protocols.
    """
    if raw_code == 0:
        return 0
    if raw_code == 2 and invocation_error:
        return 2
    if raw_code in {3, 4}:
        return raw_code
    if raw_code == _HUNG_JOB_EXIT_CODE:
        return 4
    return 3


def _public_command(arguments: list[str]) -> str | None:
    for argument in arguments:
        if argument == "--":
            return None
        if argument == "--help" or argument.startswith("-"):
            continue
        return argument
    return None


def _gate_summary(output: str) -> str:
    """Retain stable gate facts while keeping the JSON result bounded."""
    prefixes = (
        "mode=",
        "selected=",
        "selected_unit=",
        "unit_fallback=",
        "affected_integration_family=",
        "pytest_started=",
        "requires_final=",
        "validation=",
        "ownership=",
        "test_roots=",
        "front_end_suite=",
        "job=",
        "repeated_flake=",
        "advisory=",
    )
    return "\n".join(line for line in output.splitlines() if line.startswith(prefixes))


def _close_output_descriptor(descriptor: int, owned: set[int]) -> None:
    if descriptor in owned:
        owned.remove(descriptor)
        os.close(descriptor)


def _forward_gate_output(
    source: int, captured: BinaryIO, stop: int, destination: int, owned: set[int]
) -> OSError | None:
    """Capture stdout and forward it to stderr without waiting for child EOF."""
    failure: OSError | None = None
    active = True

    def drain(size: int) -> int:
        nonlocal failure, active
        try:
            chunk = os.read(source, size)
        except BlockingIOError:
            return 0
        if not chunk:
            active = False
            return 0
        try:
            captured.write(chunk)
        except OSError as error:
            if failure is None:
                failure = error
        try:
            pending = memoryview(chunk)
            while pending:
                written = os.write(destination, pending)
                if written == 0:
                    raise OSError("gate diagnostic destination accepted no bytes")
                pending = pending[written:]
        except OSError as error:
            # A failed sink must not strand the command behind a full pipe.
            if failure is None:
                failure = error
        return len(chunk)

    try:
        os.set_blocking(source, False)
        while True:
            readable, _, _ = select.select([source, stop] if active else [stop], [], [])
            if stop in readable:
                available = array.array("i", [0])
                fcntl.ioctl(source, termios.FIONREAD, available, True)
                remaining = available[0]
                while remaining:
                    consumed = drain(min(65536, remaining))
                    if consumed == 0:
                        break
                    remaining -= consumed
                return failure
            drain(65536)
    except BaseException:
        # An unexpected reader failure makes writers fail instead of hanging.
        _close_output_descriptor(source, owned)
        raise


@contextmanager
def _live_gate_output(captured: BinaryIO) -> Iterator[None]:
    with ExitStack() as resources:
        owned: set[int] = set()

        def own(descriptor: int) -> int:
            owned.add(descriptor)
            resources.callback(_close_output_descriptor, descriptor, owned)
            return descriptor

        original_stdout = own(os.dup(sys.stdout.fileno()))
        original_stderr = own(os.dup(sys.stderr.fileno()))
        stdout_read, stdout_write = os.pipe()
        own(stdout_read)
        own(stdout_write)
        stop_read, stop_write = os.pipe()
        own(stop_read)
        own(stop_write)
        executor = resources.enter_context(ThreadPoolExecutor(max_workers=1))
        forwarding = executor.submit(
            _forward_gate_output,
            stdout_read,
            captured,
            stop_read,
            original_stderr,
            owned,
        )
        failure: BaseException | None = None
        try:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(stdout_write, sys.stdout.fileno())
            yield
        except BaseException as error:
            failure = error
        finally:

            def retain(error: BaseException) -> None:
                nonlocal failure
                if failure is None or isinstance(failure, SystemExit):
                    failure = error

            for stream in (sys.stdout, sys.stderr):
                try:
                    stream.flush()
                except BaseException as error:
                    retain(error)
            try:
                os.dup2(original_stdout, sys.stdout.fileno())
            except BaseException as error:
                retain(error)
            try:
                os.write(stop_write, b"1")
            except BaseException as error:
                retain(error)
            finally:
                # EOF also wakes select if the control write itself failed.
                _close_output_descriptor(stop_write, owned)
            try:
                forwarding_failure = forwarding.result()
                if forwarding_failure is not None:
                    retain(forwarding_failure)
            except BaseException as error:
                retain(error)
        if failure is not None:
            raise failure


def _public_gate_entrypoint(arguments: list[str]) -> NoReturn:
    """Run a public gate command and emit its one machine-readable result."""
    try:
        operator_worker_limit()
    except ValueError as error:
        typer.echo(
            "[test_gate] location=SIGNETUM_VALIDATION_WORKER_LIMIT; "
            f"cause={error}; context=refused",
            err=True,
        )
        raise SystemExit(2) from error
    app.registered_commands[:] = [
        command for command in app.registered_commands if command.callback is not member
    ]
    command = _public_command(arguments[1:])
    if command is None or command not in _JSON_COMMANDS or "--help" in arguments:
        app()
        raise SystemExit(0)

    with ExitStack() as resources:
        result_output = resources.enter_context(
            os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
        )
        diagnostic_output = resources.enter_context(
            io.TextIOWrapper(
                os.fdopen(os.dup(sys.stderr.fileno()), "wb", buffering=0),
                encoding="utf-8",
                write_through=True,
            )
        )
        captured = resources.enter_context(tempfile.TemporaryFile(mode="w+b"))
        global _invocation_error, _refusal
        _invocation_error = False
        _refusal = None
        _retained_report_logs.clear()
        raw_code = 0
        unexpected: BaseException | None = None
        try:
            with _live_gate_output(captured):
                try:
                    result = app(standalone_mode=False)
                except UsageError as error:
                    _invocation_error = True
                    raw_code = error.exit_code
                    error.show()
                else:
                    raw_code = 0 if result is None else int(result)
        except SystemExit as error:
            raw_code = 0 if error.code is None else int(error.code)
        except BaseException as error:
            unexpected = error
            raw_code = 4
        finally:
            captured_output = ""
            capture_failures: list[str] = []
            try:
                captured.seek(0)
                captured_output = captured.read().decode("utf-8", errors="replace")
            except BaseException as error:
                capture_failures.append(f"stdout capture unavailable: {error!r}")
                if unexpected is None:
                    unexpected = error
                raw_code = 4
            finally:
                try:
                    captured.close()
                except BaseException as error:
                    capture_failures.append(f"stdout capture close failed: {error!r}")
                    if unexpected is None:
                        unexpected = error
                    raw_code = 4

        if unexpected is not None:
            formatted_traceback = "".join(
                traceback.format_exception(
                    type(unexpected), unexpected, unexpected.__traceback__
                )
            )
            try:
                typer.echo(
                    f"[test_gate] location={command}; cause=unexpected gate exception; "
                    f"context=exception={unexpected!r}\n{formatted_traceback}"
                    f"{chr(10).join(capture_failures)}",
                    file=diagnostic_output,
                )
            except OSError:
                # A failed diagnostic sink cannot suppress the stdout result.
                pass
        public_code = _normalise_public_exit_code(
            raw_code,
            invocation_error=_invocation_error,
        )
        summary = _gate_summary(captured_output)
        requires_final_match = re.search(r"requires_final=(true|false)", summary)
        pytest_started_match = re.search(r"pytest_started=(true|false)", summary)
        status = status_for_exit_code(public_code)
        fields = {
            "pytest_started": (
                None
                if pytest_started_match is None
                else pytest_started_match.group(1) == "true"
            ),
            "requires_final": (
                False
                if requires_final_match is None
                else requires_final_match.group(1) == "true"
            ),
            "summary": summary,
        }
        if status is OperationStatus.PASSED:
            result = OperationResult.build(command, status, fields)
        else:
            cause, context = _refusal or (
                f"{command} gate {status}",
                summary.splitlines()[-1] if summary else f"exit_code={public_code}",
            )
            result = OperationResult.build(
                command,
                status,
                fields,
                cause=cause,
                context=context,
                expected=f"{command} to pass; its diagnostics are on stderr",
                log="; ".join(str(path) for path in _retained_report_logs) or None,
            )
        typer.echo(result.line(), file=result_output)
        raise SystemExit(public_code)


def _load_manifest(
    config: Path, mode: GateMode, *, report_local: bool = True
) -> TestGateManifest:
    resolved_config = config.resolve()
    if not resolved_config.is_file():
        _fail(
            mode,
            str(config),
            "manifest does not exist",
            f"expected_file={resolved_config}",
        )
    try:
        with resolved_config.open("rb") as handle:
            payload: object = tomllib.load(handle)
        manifest = TestGateManifest.model_validate(payload)
        if report_local:
            typer.echo(
                f"mode={mode.value} scope=local "
                f"ci_only_excluded={','.join(manifest.dedicated_markers)} "
                f"pending_ci_jobs={','.join(manifest.ci_obligations.required_jobs)} "
                f"owning_jobs={json.dumps(manifest.ci_only_jobs, separators=(',', ':'))}",
                err=True,
            )
        # Every shard this invocation runs is bounded by what this manifest
        # declares, including the ones started before any shard-specific
        # object exists.
        global _shard_time_bounds
        _shard_time_bounds = manifest.time_bounds
        return manifest
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as error:
        _fail(
            mode,
            str(config),
            "manifest cannot be parsed or validated",
            f"expected_file={resolved_config}, error={error}",
        )


def _resolve_test_roots(raw_paths: tuple[str, ...], mode: GateMode) -> tuple[Path, ...]:
    resolved = tuple((REPO_ROOT / raw_path).resolve() for raw_path in raw_paths)
    if resolved != CONTROLLED_TEST_ROOTS:
        _fail(
            mode,
            GATE_MANIFEST,
            "manifest must declare every controlled test root exactly once",
            f"declared={resolved}, controlled={CONTROLLED_TEST_ROOTS}",
        )
    missing = tuple(path for path in resolved if not path.is_dir())
    if missing:
        _fail(
            mode,
            GATE_MANIFEST,
            "manifest test root does not exist",
            f"missing={missing}",
        )
    return resolved


def _resolve_repo_path(
    raw_path: str, mode: GateMode, test_roots: tuple[Path, ...]
) -> Path:
    candidate = (REPO_ROOT / raw_path).resolve()
    if not any(candidate.is_relative_to(test_root) for test_root in test_roots):
        _fail(
            mode,
            raw_path,
            "target escapes the controlled repository test roots",
            f"test_roots={test_roots}, resolved={candidate}",
        )
    if not candidate.exists():
        _fail(
            mode,
            raw_path,
            "target does not exist",
            f"test_roots={test_roots}, resolved={candidate}",
        )
    return candidate


def _validated_shard_paths(
    shard: GateShard, mode: GateMode, test_roots: tuple[Path, ...]
) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    paths = tuple(
        _resolve_repo_path(raw_path, mode, test_roots) for raw_path in shard.paths
    )
    excludes = tuple(
        _resolve_repo_path(raw_path, mode, test_roots) for raw_path in shard.excludes
    )
    return paths, excludes


def _is_pytest_test_file(path: Path) -> bool:
    """Match pytest's own configured collection convention.

    This is the sole authority for "is this path a collectible pytest test
    file" across the gate: pyproject.toml declares
    ``python_files = ["test_*.py"]``, so pytest itself only collects files
    whose name starts with ``test_`` and whose suffix is ``.py``.
    """
    return path.name.startswith("test_") and path.suffix == ".py"


def _test_files(
    paths: tuple[Path, ...],
    excludes: tuple[Path, ...],
    inventory: tuple[str, ...],
) -> set[Path]:
    excluded = set(excludes)
    selected: set[Path] = set()
    available: tuple[Path, ...] | None = None
    for path in paths:
        if path.is_file():
            candidates = (path,)
        else:
            if available is None:
                available = tuple(
                    (REPO_ROOT / relative).resolve()
                    for relative in inventory
                    if (REPO_ROOT / relative).is_file()
                )
            candidates = tuple(
                candidate for candidate in available if candidate.is_relative_to(path)
            )
        selected.update(
            candidate.resolve()
            for candidate in candidates
            if _is_pytest_test_file(candidate)
        )
    return selected - excluded


def _repository_inventory(mode: GateMode) -> tuple[str, ...]:
    try:
        return repository_inventory(REPO_ROOT)
    except RepositoryInventoryError as error:
        _fail(mode, "repository inventory", "cannot read Git inventory", str(error))


def _normalize_changed_path(raw_path: str, mode: GateMode) -> str:
    candidate = PurePosixPath(raw_path)
    if candidate.is_absolute() or ".." in candidate.parts:
        _fail(
            mode,
            raw_path,
            "changed path must be repository-relative",
            f"normalized={candidate.as_posix()}",
        )
    return candidate.as_posix()


def _path_matches(changed_path: str, configured_path: str) -> bool:
    return changed_path == configured_path or changed_path.startswith(
        f"{configured_path.rstrip('/')}/"
    )


def _member_paths(mode: GateMode) -> tuple[str, ...]:
    """This workspace's own contribution, the one member path set."""
    try:
        return member_contribution_paths(REPO_ROOT, DELIVERY_BRANCH)
    except ValueError as error:
        _fail(
            mode,
            "member paths",
            "cannot compute this workspace's own changed paths",
            f"delivery={DELIVERY_BRANCH}, error={error}",
        )


def _uncommitted_paths() -> tuple[str, ...]:
    """Tracked or untracked, non-ignored paths that differ from HEAD."""
    status = git_output(REPO_ROOT, "status", "--porcelain", "--untracked-files=all")
    return tuple(line[3:] for line in status.splitlines() if line.strip())


def _validate_changed_manifest(
    changed: ChangedGate,
    mode: GateMode,
    test_roots: tuple[Path, ...],
    inventory: tuple[str, ...],
) -> None:
    configured_paths = (
        *changed.global_paths,
        *changed.source_roots,
        *(path for impact in changed.impacts for path in impact.paths),
    )
    for raw_path in configured_paths:
        _normalize_changed_path(raw_path, mode)
    for impact in changed.impacts:
        if impact.requirement is ChangedRequirement.COMPLETE:
            invalid_complete_paths = tuple(
                raw_path
                for raw_path in impact.paths
                if not (
                    raw_path in inventory and (REPO_ROOT / raw_path).resolve().is_file()
                )
            )
            if invalid_complete_paths:
                _fail(
                    mode,
                    GATE_MANIFEST,
                    "complete impact paths must be repository files",
                    f"impact={impact.name}, paths={invalid_complete_paths}",
                )
        paths = tuple(
            _resolve_repo_path(raw_path, mode, test_roots) for raw_path in impact.tests
        )
        _test_files(paths, (), inventory)


def _changed_selection(
    manifest: TestGateManifest,
    changed_paths: tuple[str, ...],
    test_roots: tuple[Path, ...],
    inventory: tuple[str, ...],
) -> tuple[set[Path], bool]:
    mode = GateMode.CHANGED
    normalized_paths = tuple(
        _normalize_changed_path(path, mode) for path in changed_paths
    )
    selected: set[Path] = set()
    requires_final = False
    test_root_names = tuple(
        path.relative_to(REPO_ROOT).as_posix() for path in test_roots
    )
    for changed_path in normalized_paths:
        if any(
            _path_matches(changed_path, global_path)
            for global_path in manifest.changed.global_paths
        ):
            requires_final = True
        for test_root_name in test_root_names:
            if not _path_matches(changed_path, test_root_name):
                continue
            candidate = (REPO_ROOT / changed_path).resolve()
            if candidate.is_file() and _is_pytest_test_file(candidate):
                selected.add(candidate)
        complete_impact = False
        for impact in manifest.changed.impacts:
            if not any(
                _path_matches(changed_path, source_path) for source_path in impact.paths
            ):
                continue
            paths = tuple(
                _resolve_repo_path(raw_path, mode, test_roots)
                for raw_path in impact.tests
            )
            selected.update(_test_files(paths, (), inventory))
            if impact.requirement is ChangedRequirement.COMPLETE:
                complete_impact = True
        if not complete_impact and any(
            _path_matches(changed_path, source_root)
            for source_root in manifest.changed.source_roots
        ):
            requires_final = True
    return selected, requires_final


def _modified_test_files(
    changed_paths: tuple[str, ...], test_roots: tuple[Path, ...]
) -> set[Path]:
    """Return changed executable test files, excluding test support modules."""
    return {
        candidate
        for raw_path in changed_paths
        if (
            (candidate := (REPO_ROOT / raw_path).resolve()).is_file()
            and candidate.name.startswith("test_")
            and candidate.suffix == ".py"
            and any(candidate.is_relative_to(root) for root in test_roots)
        )
    }


def _affected_contract_families(
    impacts: tuple[ChangedImpact, ...], changed_paths: tuple[str, ...]
) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                family
                for impact in impacts
                if any(
                    _path_matches(path, source)
                    for path in changed_paths
                    for source in impact.paths
                )
                for family in impact.families
            }
        )
    )


@dataclass(frozen=True)
class MemberIntegrationSelection:
    files: tuple[str, ...]
    family_paths: dict[str, tuple[str, ...]]
    reached: dict[str, tuple[str, ...]]
    fallbacks: dict[str, tuple[str, ...]]
    changed_tests: tuple[str, ...]


# These modules assemble every surface even for tests exercising one runtime
# operation. For Dashboard surface changes, follow their readers through the
# graph without propagating the incidental imports of that shared wiring.
_DASHBOARD_REACH = ImportBoundary(
    surface="packages/perdura/src/perdura/contracts/dashboard",
    readers="packages/perdura/src/perdura/app",
    stop_at=(
        "conftest.py",
        "packages/perdura/src/perdura/api/http/deps.py",
        "packages/perdura/src/perdura/api/http/router_catalog.py",
        "packages/perdura/src/perdura/app/application_services.py",
        "packages/perdura/src/perdura/app/context_use_cases.py",
        "packages/perdura/src/perdura/bootstrap",
        "packages/perdura/tests/conftest.py",
        "packages/perdura/tests/helpers/http_app.py",
        "packages/perdura/tests/helpers/http_sdk_lane_app.py",
        "packages/perdura/tests/helpers/native_external_runs.py",
        "packages/perdura/tests/integration/conftest.py",
    ),
)


def select_member_integration(
    repository: Path,
    manifest: TestGateManifest,
    changed_paths: tuple[str, ...],
    families: frozenset[str],
    file_owners: Mapping[str, str],
) -> MemberIntegrationSelection:
    """Select declared families, reaching test files and changed test files.

    A declared family impact selects its whole families. Other governed Python
    sources, and test helpers, conftest modules and fixtures under the test
    roots, select the integration test files that reach them through the
    committed import graph. A conftest reaches every test below its directory.
    Paths nothing can be derived for select every family.
    """
    changed = manifest.changed
    path_families: dict[str, set[str]] = {}
    fallbacks: dict[str, tuple[str, ...]] = {}
    changed_tests: list[str] = []
    graph_paths: list[str] = []
    support_paths: set[str] = set()
    for path in sorted(set(changed_paths)):
        if path in file_owners:
            changed_tests.append(path)
        affected = {
            family
            for impact in changed.impacts
            if any(_path_matches(path, source) for source in impact.paths)
            for family in impact.families
        }
        if any(_path_matches(path, source) for source in changed.global_paths):
            fallbacks[path] = ("global_input",)
        elif affected:
            path_families[path] = affected
        elif any(_path_matches(path, root) for root in changed.source_roots):
            if any(
                _path_matches(path, root)
                for loader in manifest.selection.dynamic_loaders
                for root in loader.paths
            ):
                fallbacks[path] = ("dynamic_plugin_or_tool",)
            elif not path.endswith(".py"):
                fallbacks[path] = ("no_static_import_for_data",)
            else:
                graph_paths.append(path)
        elif any(
            _path_matches(path, root) for root in manifest.test_roots
        ) and not _is_pytest_test_file(Path(path)):
            # Test support reaches only the tests that import or read it, so
            # no reach selects nothing rather than every family.
            graph_paths.append(path)
            support_paths.add(path)

    reached: dict[str, tuple[str, ...]] = {}
    if graph_paths:
        results = select_test_files_for(
            repository,
            tuple((path,) for path in graph_paths),
            tuple(file_owners),
            changed.source_roots,
            manifest.test_roots,
            (),
            manifest.selection,
            boundary=_DASHBOARD_REACH,
        )
        for path, result in zip(graph_paths, results, strict=True):
            if result.fallbacks:
                fallbacks[path] = result.fallbacks
            elif result.files:
                reached[path] = result.files
            elif path not in support_paths:
                fallbacks[path] = ("no_integration_import_reach",)

    family_paths: dict[str, list[str]] = {}
    for path in sorted(path_families.keys() | fallbacks.keys()):
        for family in families if path in fallbacks else path_families[path]:
            family_paths.setdefault(family, []).append(path)
    selected = set(changed_tests)
    selected.update(file for files in reached.values() for file in files)
    selected.update(
        path for path, family in file_owners.items() if family in family_paths
    )
    return MemberIntegrationSelection(
        files=tuple(sorted(selected)),
        family_paths={
            family: tuple(paths) for family, paths in sorted(family_paths.items())
        },
        reached=dict(sorted(reached.items())),
        fallbacks=dict(sorted(fallbacks.items())),
        changed_tests=tuple(changed_tests),
    )


@dataclass(frozen=True)
class MemberExecutionSelection:
    """The member integration files: by recorded lines, then by imports."""

    files: tuple[str, ...]
    lines: LineSelection
    imports: MemberIntegrationSelection
    unrecorded: tuple[str, ...]


def _line_candidates(
    manifest: TestGateManifest,
    changed_paths: tuple[str, ...],
    file_owners: Mapping[str, str],
) -> tuple[str, ...]:
    """Paths the line record may select for.

    Changed integration tests and global inputs keep their own selection; so
    does every path outside the source and test roots.
    """
    changed = manifest.changed
    return tuple(
        path
        for path in sorted(set(changed_paths))
        if path not in file_owners
        and not any(_path_matches(path, root) for root in changed.global_paths)
        and (
            any(_path_matches(path, root) for root in changed.source_roots)
            or (
                any(_path_matches(path, root) for root in manifest.test_roots)
                and not _is_pytest_test_file(Path(path))
            )
        )
    )


def sandbox_modules(
    repository: Path, manifest: TestGateManifest
) -> frozenset[str] | None:
    """Committed Python files the sandbox Task interpreter can load.

    The import closure of the manifest's sandbox entries, plus the dynamic
    loaders' paths, which the sandbox loads by name through the Plugin loader.
    None when the graph cannot be built.
    """
    selection = manifest.selection
    try:
        return import_closure(
            repository,
            selection.sandbox_entries,
            manifest.changed.source_roots,
            manifest.test_roots,
            selection,
        )
    except (OSError, SyntaxError, ValueError, GitCommandError):
        return None


def _declared_families(manifest: TestGateManifest, path: str) -> bool:
    return any(
        _path_matches(path, source)
        for impact in manifest.changed.impacts
        if impact.families
        for source in impact.paths
    )


def _sandbox_loaded(
    path: str, modules: frozenset[str], manifest: TestGateManifest
) -> bool:
    return path in modules or any(
        _path_matches(path, root)
        for loader in manifest.selection.dynamic_loaders
        for root in loader.paths
    )


def select_member_integration_by_lines(
    repository: Path,
    manifest: TestGateManifest,
    changed_paths: tuple[str, ...],
    families: frozenset[str],
    file_owners: Mapping[str, str],
    base: str,
    head: str,
) -> MemberExecutionSelection:
    """Select by the lines the member changed, and by imports for the rest.

    The newest line record of an ancestor of `base` selects, for each changed
    path it can map, the integration files that executed the changed lines or
    opened the changed file, plus the files it could not observe and every
    integration file it does not name. A path with declared families keeps
    them and adds what its lines select. A module the sandbox Task
    interpreter can load, which no recording observes, and every path the
    record cannot decide go through `select_member_integration`, each with
    its reason.
    """
    candidates = _line_candidates(manifest, changed_paths, file_owners)
    declared = {path for path in candidates if _declared_families(manifest, path)}
    fallbacks: dict[str, str] = {}
    if len(candidates) > len(declared):
        modules = sandbox_modules(repository, manifest)
        for path in candidates:
            if path in declared:
                continue
            if modules is None:
                fallbacks[path] = "sandbox_modules_unknown"
            elif _sandbox_loaded(path, modules, manifest):
                fallbacks[path] = "sandbox_module"
    remaining = tuple(path for path in candidates if path not in fallbacks)
    if not base:
        lines = LineSelection(
            record=None,
            selected={},
            fallbacks=dict.fromkeys(remaining, "no_member_base"),
            opaque=(),
        )
    else:
        lines = select_by_lines(
            repository,
            base,
            head,
            remaining,
            (*declared_path_sets(repository)["source"], *manifest.test_roots),
        )
    lines = LineSelection(
        record=lines.record,
        selected=lines.selected,
        fallbacks=dict(sorted({**lines.fallbacks, **fallbacks}.items())),
        opaque=lines.opaque,
        recorded=lines.recorded,
    )
    imports = select_member_integration(
        repository,
        manifest,
        tuple(
            path
            for path in changed_paths
            if path not in lines.selected or path in declared
        ),
        families,
        file_owners,
    )
    files = set(imports.files)
    unrecorded: tuple[str, ...] = ()
    if lines.selected:
        files.update(
            file
            for selected in lines.selected.values()
            for file in selected
            if file in file_owners
        )
        files.update(file for file in lines.opaque if file in file_owners)
        unrecorded = tuple(
            sorted(file for file in file_owners if file not in lines.recorded)
        )
        files.update(unrecorded)
    return MemberExecutionSelection(
        files=tuple(sorted(files)), lines=lines, imports=imports, unrecorded=unrecorded
    )


def _declared_contract_families(test_file: Path) -> tuple[str, ...]:
    return tuple(
        _CONTRACT_FAMILY_PATTERN.findall(test_file.read_text(encoding="utf-8"))
    )


def _integration_files_for_families(
    integration_files: set[Path], families: tuple[str, ...]
) -> set[Path]:
    wanted = frozenset(families)
    if not wanted:
        return set()
    selected: set[Path] = set()
    for test_file in integration_files:
        declared = _declared_contract_families(test_file)
        if len(declared) == 1 and declared[0] in wanted:
            selected.add(test_file)
    return selected


def _registered_contract_families(
    manifest: TestGateManifest, mode: GateMode
) -> frozenset[str]:
    registered_families = tuple(family.name for family in manifest.contract_families)
    registered = frozenset(registered_families)
    if len(registered_families) != len(registered):
        _fail(
            mode,
            GATE_MANIFEST,
            "contract family names must be unique",
            f"families={registered_families}",
        )
    unknown = {
        family for impact in manifest.changed.impacts for family in impact.families
    } - registered
    if unknown:
        _fail(
            mode,
            GATE_MANIFEST,
            "impact names an unknown contract family",
            f"unknown={sorted(unknown)}",
        )
    return registered


def _integration_file_owners(
    files: set[Path], registered: frozenset[str], mode: GateMode
) -> dict[str, str]:
    owners: dict[str, str] = {}
    for test_file in sorted(files):
        relative = test_file.relative_to(REPO_ROOT).as_posix()
        declared = _declared_contract_families(test_file)
        if len(declared) != 1 or declared[0] not in registered:
            _fail(
                mode,
                relative,
                "integration file must declare exactly one registered contract family",
                f"declared={declared} registered={sorted(registered)}",
            )
        owners[relative] = declared[0]
    return owners


def _validate_final(
    manifest: TestGateManifest,
    test_roots: tuple[Path, ...],
    inventory: tuple[str, ...],
) -> tuple[int, int, int]:
    unit_paths, unit_excludes = _validated_shard_paths(
        manifest.unit_final, GateMode.FINAL, test_roots
    )
    integration_paths, integration_excludes = _validated_shard_paths(
        manifest.integration_final, GateMode.FINAL, test_roots
    )
    compatibility_paths, compatibility_excludes = _validated_shard_paths(
        manifest.compatibility_final, GateMode.FINAL, test_roots
    )
    dedicated_paths = tuple(
        _resolve_repo_path(raw_path, GateMode.FINAL, test_roots)
        for raw_path in manifest.dedicated_paths
    )
    unit_files = _test_files(unit_paths, unit_excludes, inventory)
    integration_files = _test_files(integration_paths, integration_excludes, inventory)
    compatibility_files = _test_files(
        compatibility_paths,
        compatibility_excludes,
        inventory,
    )
    dedicated_files = _test_files(dedicated_paths, (), inventory)
    overlap = (
        (unit_files & integration_files)
        | (unit_files & compatibility_files)
        | (integration_files & compatibility_files)
        | (unit_files & dedicated_files)
        | (integration_files & dedicated_files)
        | (compatibility_files & dedicated_files)
    )
    if overlap:
        _fail(
            GateMode.FINAL,
            GATE_MANIFEST,
            "final shard ownership overlaps",
            f"overlap={sorted(str(path.relative_to(REPO_ROOT)) for path in overlap)}",
        )
    all_files = _test_files(test_roots, (), inventory)
    missing = (
        all_files
        - unit_files
        - integration_files
        - compatibility_files
        - dedicated_files
    )
    if missing:
        _fail(
            GateMode.FINAL,
            GATE_MANIFEST,
            "final shard ownership is incomplete",
            f"missing={sorted(str(path.relative_to(REPO_ROOT)) for path in missing)}",
        )
    _integration_file_owners(
        integration_files | dedicated_files,
        _registered_contract_families(manifest, GateMode.FINAL),
        GateMode.FINAL,
    )
    _require_shared_worker_budget(manifest, SIGNETUM_MANIFEST)
    return len(unit_files), len(integration_files), len(compatibility_files)


def _require_shared_worker_budget(
    manifest: TestGateManifest, signetum_manifest: Path
) -> None:
    """Parallel partitions share the project budget; the engine does not cap it.

    The three pytest sections carry the ceiling and reserve. Where the
    repository declares Signetum shards beside the gate manifest, they name no
    worker count, memory reserve or engine worker placeholder, so the engine
    has no second resource calculation to apply. The public tree carries no
    Signetum manifest and so no engine shard that could cap the budget.
    """

    budget = manifest.worker_budget
    declared = (
        ("unit_final", manifest.unit_final),
        ("integration_final", manifest.integration_final),
        ("compatibility_final", manifest.compatibility_final),
    )
    mismatched = [
        name
        for name, shard in declared
        if shard.workers != budget.ceiling
        or shard.worker_memory_mb != budget.worker_memory_mb
    ]
    if mismatched:
        _fail(
            GateMode.FINAL,
            GATE_MANIFEST,
            "parallel partitions must share one worker budget",
            f"ceiling={budget.ceiling} worker_memory_mb={budget.worker_memory_mb} "
            f"mismatched={mismatched}",
        )
    if not signetum_manifest.is_file():
        return
    document = tomllib.loads(signetum_manifest.read_text(encoding="utf-8"))
    shards = {
        shard["name"]: shard
        for shard in document.get("validation", {}).get("shards", ())
        if isinstance(shard, dict) and isinstance(shard.get("name"), str)
    }
    expected = (
        "perdura:member-integration",
        "perdura:final-unit",
        "perdura:final-compatibility",
        "perdura:final-integration",
    )
    for name in expected:
        shard = shards.get(name)
        command = shard.get("command") if isinstance(shard, dict) else None
        engine_caps_budget = (
            not isinstance(shard, dict)
            or "workers" in shard
            or "worker_memory_mb" in shard
            or not isinstance(command, list)
            or "--workers" in command
            or any(
                isinstance(argument, str)
                and "{signetum.validation_workers}" in argument
                for argument in command
            )
        )
        if engine_caps_budget:
            _fail(
                GateMode.FINAL,
                SIGNETUM_MANIFEST_NAME,
                "final pytest shards must leave width to the project budget",
                f"shard={name} ceiling={budget.ceiling} "
                f"worker_memory_mb={budget.worker_memory_mb}",
            )


def _memory_cgroup_paths(
    cgroup_root: Path, cgroup_path: Path | None
) -> tuple[Path, ...]:
    """Cgroup directories whose memory limit can tighten host availability.

    A caller-supplied path is the whole observation, including a probe tree.
    Otherwise the unified hierarchy and a v1 memory controller are read from
    this process. A path outside ``cgroup_root`` is ignored.
    """

    if cgroup_path is not None:
        if cgroup_path.is_relative_to(cgroup_root):
            return (cgroup_path,)
        return ()
    membership = Path("/proc/self/cgroup")
    if not membership.is_file():
        return ()
    paths: list[Path] = []
    for line in membership.read_text().splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        _hierarchy, controllers, relative = parts
        relative_path = relative.lstrip("/")
        if not controllers:
            paths.append(cgroup_root / relative_path)
        elif "memory" in controllers.split(","):
            paths.append(cgroup_root / controllers / relative_path)
    return tuple(path for path in paths if path.is_relative_to(cgroup_root))


def _cgroup_memory_headroom_bytes(directory: Path) -> int | None:
    """Remaining bytes at one directory, or None when it sets no finite limit."""

    remaining: int | None = None
    observations = (
        (directory / "memory.max", directory / "memory.current"),
        (directory / "memory.limit_in_bytes", directory / "memory.usage_in_bytes"),
    )
    for limit_file, used_file in observations:
        if not limit_file.is_file() or not used_file.is_file():
            continue
        limit = limit_file.read_text().strip()
        if limit == "max":
            continue
        headroom = max(0, int(limit) - int(used_file.read_text().strip()))
        remaining = headroom if remaining is None else min(remaining, headroom)
    return remaining


def available_memory_mb(
    *,
    host_available_bytes: int | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    cgroup_path: Path | None = None,
) -> int:
    """How much memory a new worker can take, in MiB.

    Host availability applies. A published cgroup memory limit tightens it to
    the bytes that limit still has free, including every ancestor that
    publishes one. A hierarchy with no finite limit leaves the host figure.
    """

    if host_available_bytes is None:
        remaining = int(psutil.virtual_memory().available)
    elif host_available_bytes < 0:
        raise ValueError("available memory must be non-negative")
    else:
        remaining = host_available_bytes
    for path in _memory_cgroup_paths(cgroup_root, cgroup_path):
        for directory in (path, *path.parents):
            if not directory.is_relative_to(cgroup_root):
                break
            headroom = _cgroup_memory_headroom_bytes(directory)
            if headroom is not None:
                remaining = min(remaining, headroom)
    return max(0, remaining // 1024 // 1024)


def _memory_safety_floor_mb(total_mb: int) -> int:
    """Free RAM that must stay available for the host when an automatic RAM
    volume mounts.

    2 GiB is comfortably above the ~70 MB free a prior incident actually drove
    this machine to, with real
    margin left for the OS and for any concurrent process outside this gate's
    own visibility. Scaling up on a larger machine (5% of total) keeps the
    reserve proportional instead of pinning one laptop-sized number on a much
    bigger build host.
    """
    return max(2048, int(total_mb * 0.05))


def _planned_ramdisk_size_mb(size_mb: int) -> int | None:
    """`size_mb` when this machine can spare it right now, or `None` when it
    cannot and the caller must fall back to real disk.

    The size is the caller's, never the host's: the integration shard asks for
    `_RAMDISK_SIZE_MB`, because the shard's need is a property of the shard
    rather than of the host -- a volume sized from live memory made the same
    tree pass or fail depending on what else was running, which is the one
    thing a validation gate must not do. The `ramdisk-probe` contract test
    asks for a small volume, because what it proves is the release path, not
    the shard's capacity.

    What stays live is the refusal. `psutil.virtual_memory()` is read fresh at
    call time -- never a cached or pre-negotiated number -- so a machine that
    genuinely cannot spare the volume declines to mount one instead of
    overcommitting host memory to it. `_memory_safety_floor_mb` is what the
    host keeps for itself in that judgement.
    """
    memory = psutil.virtual_memory()
    total_mb = int(memory.total // 1024 // 1024)
    available_mb = int(memory.available // 1024 // 1024)
    spendable_mb = available_mb - _memory_safety_floor_mb(total_mb)
    if spendable_mb < size_mb:
        return None
    return size_mb


def _ci_diagnostics_root(environment: Mapping[str, str]) -> Path | None:
    coverage_file = environment.get("COVERAGE_FILE")
    if environment.get("GITHUB_ACTIONS") != "true" or coverage_file is None:
        return None
    root = Path(coverage_file).parent / "diagnostics"
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        typer.echo(
            f"diagnostic=resource-root result=unavailable errno={error.errno}", err=True
        )
        return None
    return root


def effective_cpu_count(
    *,
    affinity_count: int | None = None,
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    cgroup_path: Path | None = None,
) -> int:
    """Respect affinity and every visible ancestor's CPU quota."""
    allowed = affinity_count or os.process_cpu_count() or os.cpu_count() or 1
    if cgroup_path is None:
        membership = Path("/proc/self/cgroup")
        if not membership.is_file():
            return allowed
        for line in membership.read_text().splitlines():
            _hierarchy, controllers, relative = line.split(":", 2)
            if not controllers:
                cgroup_path = cgroup_root / relative.lstrip("/")
                break
            if "cpu" in controllers.split(","):
                cgroup_root = cgroup_root / controllers
                cgroup_path = cgroup_root / relative.lstrip("/")
                break
    if cgroup_path is None or not cgroup_path.is_relative_to(cgroup_root):
        return allowed
    for directory in (cgroup_path, *cgroup_path.parents):
        if not directory.is_relative_to(cgroup_root):
            break
        quota_file = directory / "cpu.max"
        legacy_quota = directory / "cpu.cfs_quota_us"
        if quota_file.is_file():
            quota, period = quota_file.read_text().split()
            if quota != "max":
                allowed = min(allowed, max(1, int(quota) // int(period)))
        elif legacy_quota.is_file():
            quota = legacy_quota.read_text().strip()
            period = (directory / "cpu.cfs_period_us").read_text().strip()
            if int(quota) > 0:
                allowed = min(allowed, max(1, int(quota) // int(period)))
    return allowed


def operator_worker_limit(
    environ: Mapping[str, str] | None = None,
) -> int | None:
    """The operator cap, or None when ``SIGNETUM_VALIDATION_WORKER_LIMIT`` is unset.

    A present value must be a positive decimal integer. Zero, a negative
    number and any nondecimal text are refused. This cap is independent of
    any engine allocation.
    """

    source = os.environ if environ is None else environ
    if _OPERATOR_WORKER_LIMIT not in source:
        return None
    raw = source[_OPERATOR_WORKER_LIMIT]
    if not raw.isdecimal() or int(raw) < 1:
        raise ValueError(f"{_OPERATOR_WORKER_LIMIT} must be a positive decimal integer")
    return int(raw)


def _diagnostic_load(load_average: float | None) -> str:
    """The one-minute load sample printed with an allocation."""

    if load_average is not None:
        return f"{load_average:.2f}"
    try:
        return f"{os.getloadavg()[0]:.2f}"
    except OSError:
        return "unavailable"


def allocate_workers(
    shard: GateShard,
    available_mb: int,
    *,
    effective_cpus: int | None = None,
    operator_limit: int | None = None,
    environ: Mapping[str, str] | None = None,
    load_average: float | None = None,
    enclosed: bool | None = None,
) -> WorkerAllocation:
    """Bound one fan-out by CPU, live memory, its ceiling and the operator.

    The width is the least of those inputs, and at least one when the
    declaration is positive. Startup load is printed and never changes the
    width. A declared width of zero stays serial. An xdist worker is already
    one lane, so a nested fan-out stays at one instead of multiplying the
    enclosing width. The gate takes no lock and does not wait.
    """

    if available_mb < 0:
        raise ValueError("available memory must be non-negative")
    if operator_limit is None:
        resolved_limit = operator_worker_limit(environ)
    elif operator_limit < 1:
        raise ValueError("operator worker limit must be a positive integer")
    else:
        resolved_limit = operator_limit
    if effective_cpus is None:
        observed_cpus = effective_cpu_count()
    elif effective_cpus < 1:
        raise ValueError("effective CPU count must be positive")
    else:
        observed_cpus = effective_cpus
    if enclosed is None:
        enclosed = _XDIST_WORKER in os.environ
    affordable = (
        available_mb // shard.worker_memory_mb if shard.worker_memory_mb else None
    )
    if shard.workers == 0:
        count = 0
        limiting = "serial"
    elif enclosed:
        count = 1
        limiting = "enclosing"
    else:
        bounds = {"ceiling": shard.workers, "cpu": observed_cpus}
        if affordable is not None:
            bounds["memory"] = affordable
        if resolved_limit is not None:
            bounds["operator"] = resolved_limit
        raw = min(bounds.values())
        count = max(1, raw)
        limiting = ",".join(
            name
            for name in ("ceiling", "cpu", "memory", "operator")
            if bounds.get(name) == raw
        )
    limit_text = "none" if resolved_limit is None else str(resolved_limit)
    affordable_text = "unbounded" if affordable is None else str(affordable)
    return WorkerAllocation(
        count=count,
        rationale=(
            f"declared={shard.workers} effective_cpus={observed_cpus} "
            f"available_mb={available_mb} "
            f"worker_memory_mb={shard.worker_memory_mb} "
            f"affordable={affordable_text} operator_limit={limit_text} "
            f"load1={_diagnostic_load(load_average)} limiting={limiting}"
        ),
    )


def bounded_width(
    declared: int,
    metric: str,
    *,
    available_mb: int | None = None,
    effective_cpus: int | None = None,
    operator_limit: int | None = None,
    environ: Mapping[str, str] | None = None,
    load_average: float | None = None,
    enclosed: bool | None = None,
) -> WorkerAllocation:
    """Width for one fan-out that has no memory reserve of its own.

    ``declared`` is that fan-out's own job count. The same allocator bounds
    it by effective CPUs, that count and the operator limit. A nested call
    passes its own count; it does not multiply by the caller's width.
    """

    if declared < 0:
        raise ValueError("declared width must be non-negative")
    shard = GateShard(
        paths=(".",),
        excludes=(),
        workers=declared,
        metric=metric,
        worker_memory_mb=0,
    )
    observed_mb = available_memory_mb() if available_mb is None else available_mb
    return allocate_workers(
        shard,
        observed_mb,
        effective_cpus=effective_cpus,
        operator_limit=operator_limit,
        environ=environ,
        load_average=load_average,
        enclosed=enclosed,
    )


class _StageNodes(BaseModel):
    """What one planned pytest stage selected and settled."""

    model_config = ConfigDict(extra="forbid")

    paths: tuple[str, ...]
    selected: frozenset[str] | None = None
    settled: frozenset[str] = frozenset()


# The engine's `{signetum.priority_nodes_file}` argument, when it names nodes.
_priority_nodes_path: Path | None = None
_priority_entries: tuple[str, ...] = ()
# Planned pytest stages of this invocation, by shard, in plan order.
_planned_stages: dict[FinalShard, _StageNodes] = {}


def _selected_nodes_root(report_log: Path) -> Path:
    return report_log.with_name(report_log.stem + "-selected")


def _observe_stage(
    shard: FinalShard, report_log: Path, settled: frozenset[str] | None
) -> None:
    """Record what a stage selected and which of its nodes reached a verdict."""
    stage = _planned_stages.get(shard)
    root = _selected_nodes_root(report_log)
    if stage is None:
        shutil.rmtree(root, ignore_errors=True)
        return
    selected: set[str] = set()
    observed = False
    for listing in sorted(root.glob("selected-*.json")) if root.is_dir() else ():
        try:
            nodes = json.loads(listing.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        observed = True
        selected.update(_strip_xdist_group_suffix(str(node)) for node in nodes)
    shutil.rmtree(root, ignore_errors=True)
    if settled is None:
        settled = _terminal_report_log_outcomes(report_log, shard).terminal
    stage.selected = frozenset(selected) if observed else None
    stage.settled = frozenset(_strip_xdist_group_suffix(node) for node in settled)
    _write_node_report()


def _unreached_nodes() -> tuple[str, ...]:
    """Selected nodes no stage settled; a stage never collected names its paths."""
    unreached: set[str] = set()
    for stage in _planned_stages.values():
        if stage.selected is None:
            if not stage.settled:
                unreached.update(stage.paths)
            continue
        unreached.update(stage.selected - stage.settled)
    return tuple(sorted(unreached))


def _settle_owed_entries(
    outcomes: dict[str, list[str]], unreached: tuple[str, ...]
) -> None:
    """Report a priority entry that names a collector by its exact string.

    An engine releases an owed entry only when that string is reported, and an
    earlier unreached report may have named a file or directory. Such an entry
    passed when every selected node under it has a result and none failed, so
    a platform skip does not keep it owed; it failed when any of them failed;
    one still unreached under it, or a stage that never collected over it,
    leaves it unreported. An entry that is itself a selected node keeps the
    engine's own rule: it passes only by passing.
    """
    passed, failed = set(outcomes["passed"]), set(outcomes["failed"])
    selected_nodes = {
        node
        for stage in _planned_stages.values()
        if stage.selected is not None
        for node in stage.selected
    }
    settled_nodes = {
        node for stage in _planned_stages.values() for node in stage.settled
    }
    for entry in _priority_entries:
        if entry in passed or entry in failed or entry in selected_nodes:
            continue
        if any(
            names_node(entry, node) or names_node(node, entry) for node in unreached
        ):
            if any(names_node(entry, node) for node in failed):
                failed.add(entry)
            continue
        under = {node for node in selected_nodes if names_node(entry, node)}
        if under & failed:
            failed.add(entry)
        elif under and under <= settled_nodes:
            passed.add(entry)
    outcomes["passed"] = sorted(passed)
    outcomes["failed"] = sorted(failed)


def _report_unreached(phase: str) -> None:
    """State how many selected nodes this invocation never ran."""
    if _node_report_path is not None:
        typer.echo(f"mode={phase} unreached={len(_unreached_nodes())}")


def _raise_interrupt_on_terminate(_signum: int, _frame: object) -> None:
    # An engine abort arrives as SIGTERM; unwinding as an interrupt ends the
    # running job group and still writes the node report.
    raise KeyboardInterrupt


def _pytest_arguments(
    shard: GateShard,
    marker_expression: str | None,
    coverage_arguments: tuple[str, ...],
    workers: int,
    *,
    basetemp: Path | None = None,
    report_log: Path | None = None,
) -> list[str]:
    arguments = [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "-o",
        "addopts=",
        "-o",
        "tmp_path_retention_policy=failed",
        _test_timeout_argument(),
        "-n",
        str(workers),
    ]
    if workers > 0:
        # `loadgroup`, not `loadfile`: an undeclared test is scheduled on its own,
        # so a slow file is not a floor a worker count cannot go under, while a
        # test that holds an exclusive resource names that resource and becomes
        # mutually exclusive with the same resource in other files -- which
        # file-based distribution cannot express, since it schedules by file and
        # a resource is not one.
        # `--no-loadscope-reorder` because the root conftest has already put
        # the heaviest scheduling unit first; xdist's own reorder would sort
        # the units by test count again, and a 150 s test holds one test.
        arguments.extend(("--dist", "loadgroup", "--no-loadscope-reorder"))
    arguments.append("--durations=0")
    if basetemp is not None:
        # Pytest's default base keeps several historical sessions and deletes
        # them opportunistically at session end. On a large integration run
        # that turns a small verification into an unbounded old-tree cleanup.
        # Each final shard owns one explicit disposable base instead.
        arguments.extend(("--basetemp", str(basetemp)))
    arguments.extend(shard.paths)
    for excluded in shard.excludes:
        arguments.extend(("--ignore", excluded))
    if marker_expression is not None:
        arguments.extend(("-m", marker_expression))
    if _priority_nodes_path is not None:
        arguments.extend(("--priority-nodes", str(_priority_nodes_path)))
    if report_log is not None and _node_report_path is not None:
        selected_root = _selected_nodes_root(report_log)
        selected_root.mkdir(parents=True, exist_ok=True)
        arguments.extend(("--selected-nodes-report", str(selected_root)))
    if report_log is not None:
        # Pytest core's own `--report-log` was deprecated then removed; the
        # `pytest-reportlog` plugin (a pytest-org package, installed as a dev
        # dependency for this) restores the identical flag and JSONL schema
        # -- one flushed `TestReport`-shaped JSON object per test phase, from
        # the xdist controller (it explicitly refuses to register on a
        # worker: `pytest_reportlog.plugin.pytest_configure` checks
        # `hasattr(config, "workerinput")`), so a `-n N --dist loadgroup`
        # shard still gets one incremental, real-time log even though the
        # reports it forwards originate on 12 separate worker processes.
        arguments.append(f"--report-log={report_log}")
        arguments.append("--report-log-exclude-logs-on-passed-tests")
    arguments.extend(coverage_arguments)
    return arguments


def _dedicated_marker_expression(manifest: TestGateManifest) -> str:
    """Deselect every test a dedicated leg owns, for every closing selection.

    Every local entry, including targeted feedback, uses this expression.
    Hosted installation and service coverage has a distinct CI-only selector.
    """
    return " and ".join(f"not {marker}" for marker in manifest.dedicated_markers)


def _direct_pytest_arguments(
    targets: tuple[str, ...],
    basetemp: Path,
    *,
    marker_expression: str | None = None,
    workers: int = 0,
) -> list[str]:
    """Build direct pytest feedback, using a named section's allocated width.

    Local callers supply the manifest exclusion expression. The hosted selector
    supplies a declared inclusion expression; an explicit CI-owned node never
    makes targeted a local installation escape hatch.

    Direct feedback is serial by default. An explicit PYTEST_ADDOPTS width
    supports controlled reproduction. Named sections use the declared worker
    allocation; member slices also use shard solo retry.
    """

    arguments = [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "-o",
        "addopts=",
        "-o",
        "tmp_path_retention_policy=failed",
        _test_timeout_argument(),
        "--no-cov",
        "--basetemp",
        str(basetemp),
    ]
    if workers > 0:
        arguments.extend(
            ("-n", str(workers), "--dist", "loadgroup", "--no-loadscope-reorder")
        )
    if marker_expression is not None:
        arguments.extend(("-m", marker_expression))
    arguments.extend(targets)
    return arguments


# pytest's exit status when no test is left to run, here after deselection.
_PYTEST_NO_TESTS_COLLECTED = 5
# pytest removes this prefix from a rewritten assertion's crash message.
_REWRITTEN_ASSERTION_PREFIX = "assert"
_EXCEPTION_TYPE_PATTERN = re.compile(r"[A-Za-z_][\w.]*(?=:|$)")
# A message pytest renders as the exception's repr, `AssertionError('...')`.
_EXCEPTION_REPR_PATTERN = re.compile(r"([A-Za-z_][\w.]*)\(")
# How much of a first failure's message the per-node gate line shows; the
# receipt keeps up to FIRST_FAILURE_MESSAGE_LIMIT.
_FIRST_FAILURE_LINE_MESSAGE_LIMIT = 160


def _repository_location(path: str, line: int | None) -> str:
    """`path:line`, repository-relative when `path` lies in this repository."""
    candidate = Path(path)
    if candidate.is_absolute() and candidate.is_relative_to(REPO_ROOT):
        path = candidate.relative_to(REPO_ROOT).as_posix()
    return path if line is None else f"{path}:{line}"


def _crash_text(longrepr: object) -> tuple[str, str | None]:
    """The crash message of a serialized longrepr and its location, if any.

    pytest serializes an exception longrepr as a mapping whose `reprcrash`
    holds `path`, `lineno`, and `message`; any other longrepr is its string.
    A crash with no `reprcrash` falls back to the last traceback entry's `E`
    lines.
    """
    if isinstance(longrepr, str):
        return longrepr.strip(), None
    if not isinstance(longrepr, dict):
        return "", None
    crash = longrepr.get("reprcrash")
    if isinstance(crash, dict):
        message = crash.get("message")
        path = crash.get("path")
        line = crash.get("lineno")
        location = (
            _repository_location(path, line if isinstance(line, int) else None)
            if isinstance(path, str)
            else None
        )
        return (message if isinstance(message, str) else ""), location
    traceback_repr = longrepr.get("reprtraceback")
    entries = (
        traceback_repr.get("reprentries") if isinstance(traceback_repr, dict) else None
    )
    error_lines: list[str] = []
    if isinstance(entries, list) and entries:
        last = entries[-1]
        data = last.get("data") if isinstance(last, dict) else None
        lines = data.get("lines") if isinstance(data, dict) else None
        if isinstance(lines, list):
            error_lines = [
                line[1:].strip()
                for line in lines
                if isinstance(line, str) and line.startswith("E ")
            ]
    return "\n".join(error_lines), None


# Exception types a deadline raises: the builtin, asyncio's and anyio's, and
# pytest-timeout's own.
_TIMEOUT_EXCEPTION_TYPES = frozenset(
    {
        "TimeoutError",
        "asyncio.TimeoutError",
        "asyncio.exceptions.TimeoutError",
        "concurrent.futures.TimeoutError",
        "anyio.TimeoutError",
        "trio.TooSlowError",
        "Timeout",
        "pytest_timeout.Timeout",
    }
)
# The phase xdist reports for a node whose worker died while running it.
_CRASHED_WORKER_PHASE = "???"


def _failure_kind(exception_type: str, phase: str) -> FailureKind:
    """What one first failure was, from its record's phase and exception type."""
    if phase == _CRASHED_WORKER_PHASE:
        return FailureKind.CRASH
    if exception_type == "AssertionError":
        return FailureKind.ASSERTION
    if exception_type in _TIMEOUT_EXCEPTION_TYPES:
        return FailureKind.TIMEOUT
    return FailureKind.ERROR


def _first_failure(
    record: Mapping[str, object], node_id: str, phase: str, shard: FinalShard
) -> FirstFailure:
    """Why one node failed, from its failed `pytest-reportlog` record.

    A node whose worker crashed has no phase of its own and is recorded at
    `call`, the phase it was running.
    """
    message, crash_location = _crash_text(record.get("longrepr"))
    report_location = record.get("location")
    if crash_location is not None:
        location = crash_location
    elif (
        isinstance(report_location, list)
        and report_location
        and isinstance(report_location[0], str)
    ):
        report_line = report_location[1] if len(report_location) > 1 else None
        location = _repository_location(
            report_location[0],
            report_line + 1 if isinstance(report_line, int) else None,
        )
    else:
        location = node_id.split("::", 1)[0]
    first_line = message.splitlines()[0] if message else ""
    type_match = _EXCEPTION_TYPE_PATTERN.match(first_line)
    repr_match = _EXCEPTION_REPR_PATTERN.match(first_line)
    if type_match is not None:
        exception_type = type_match.group(0)
    elif repr_match is not None:
        exception_type = repr_match.group(1)
    elif first_line.startswith(_REWRITTEN_ASSERTION_PREFIX):
        exception_type = "AssertionError"
    else:
        exception_type = "unknown"
    duration = record.get("duration")
    return FirstFailure(
        node_id=node_id,
        shard=FinalReceiptShard(shard.value),
        phase=(
            FailurePhase.CALL if phase == _CRASHED_WORKER_PHASE else FailurePhase(phase)
        ),
        kind=_failure_kind(exception_type, phase),
        exception_type=bounded_text(exception_type, FIRST_FAILURE_EXCEPTION_TYPE_LIMIT),
        message=bounded_text(message, FIRST_FAILURE_MESSAGE_LIMIT),
        location=bounded_text(location, FIRST_FAILURE_LOCATION_LIMIT),
        duration_seconds=(
            float(duration)
            if isinstance(duration, int | float) and duration >= 0
            else 0.0
        ),
    )


def _report_repeated_flakes(
    flakes: FlakeRecord, recovered: tuple[FirstFailure, ...]
) -> tuple[FirstFailure, ...]:
    """Name each node recovered here that the stored receipts keep recovering.

    Read before this run's receipt is published, so this run counts once.
    """
    if not recovered:
        return ()
    stored = recent_recoveries(flakes.flake_window_receipts, REPO_ROOT)
    repeated: list[FirstFailure] = []
    for node_id in dict.fromkeys(failure.node_id for failure in recovered):
        history = stored.get(node_id)
        recoveries = 1 + (0 if history is None else history.receipts)
        if recoveries < flakes.flake_repeat_threshold:
            continue
        kinds = {failure.kind for failure in recovered if failure.node_id == node_id}
        if history is not None:
            kinds.update(history.kinds)
        current = next(failure for failure in recovered if failure.node_id == node_id)
        repeated.append(current)
        typer.echo(
            f"repeated_flake={node_id} recoveries={recoveries} "
            f"kinds={','.join(sorted(kind.value for kind in kinds))} "
            f"window_receipts={flakes.flake_window_receipts}"
        )
    return tuple(repeated)


def _refuse_repeated_member_recoveries(
    flakes: FlakeRecord, recovered: tuple[FirstFailure, ...]
) -> None:
    repeated = _report_repeated_flakes(flakes, recovered)
    if not repeated:
        return
    for failure in repeated:
        typer.echo(
            "mode=member result=failed cause=repeated-recovered-defect "
            f"first_failure={failure.model_dump_json()}"
        )
    raise typer.Exit(code=3)


def _first_failure_line(failure: FirstFailure) -> str:
    """One compact gate-output rendering of a first failure."""
    first_line = failure.message.splitlines()[0] if failure.message else ""
    return (
        f"kind={failure.kind.value} "
        f"first_failure={failure.phase.value} {failure.exception_type} "
        f"at {failure.location} duration={failure.duration_seconds:.2f}s: "
        f"{bounded_text(first_line, _FIRST_FAILURE_LINE_MESSAGE_LIMIT)}"
    )


class ReportLogOutcomes(BaseModel):
    """What one `pytest-reportlog` file settled, by node id.

    `terminal` holds every node with a verdict pytest will not revise: failed
    on any phase, skipped, or passed on its `call` phase. `passed` holds the
    nodes whose `call` phase passed and that failed no phase. `failures` maps
    each failed node, setup, call, teardown or a crashed worker, to its first
    failed record in log order.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    terminal: frozenset[str]
    passed: frozenset[str]
    failures: dict[str, FirstFailure]


def _terminal_report_log_outcomes(
    report_log_path: Path,
    shard: FinalShard,
) -> ReportLogOutcomes:
    """Read a `pytest-reportlog` JSONL file, tolerating a SIGKILL-truncated
    tail.

    A `setup`/`teardown`-only failure is a failure: a solo retry re-runs all
    three phases in isolation, so a contention-driven fixture failure is as
    recoverable as a contention-driven assertion failure. The failures are read
    here because the report-log is scratch its shard unlinks.

    `pytest_reportlog.plugin.ReportLogPlugin._write_json_data` flushes after
    every line, so a process killed mid-write only ever loses the one line in
    flight. A JSON-decode failure on a truncated final line is therefore
    expected under a kill, not corruption, and is skipped rather than raised.
    """
    terminal: set[str] = set()
    passed: set[str] = set()
    failed: dict[str, FirstFailure] = {}
    if not report_log_path.is_file():
        return ReportLogOutcomes(terminal=frozenset(), passed=frozenset(), failures={})
    with report_log_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if record.get("$report_type") != "TestReport":
                continue
            nodeid = record.get("nodeid")
            when = record.get("when")
            outcome = record.get("outcome")
            if not isinstance(nodeid, str) or when not in (
                "setup",
                "call",
                "teardown",
                _CRASHED_WORKER_PHASE,
            ):
                continue
            if outcome == "failed":
                terminal.add(nodeid)
                if nodeid not in failed:
                    failed[nodeid] = _first_failure(record, nodeid, when, shard)
            elif outcome == "skipped":
                terminal.add(nodeid)
            elif outcome == "passed" and when == "call":
                terminal.add(nodeid)
                passed.add(nodeid)
    return ReportLogOutcomes(
        terminal=frozenset(terminal),
        passed=frozenset(passed - set(failed)),
        failures=failed,
    )


def _final_shard(manifest: TestGateManifest, shard: FinalShard) -> GateShard:
    if shard is FinalShard.UNIT:
        return manifest.unit_final
    if shard is FinalShard.INTEGRATION:
        return manifest.integration_final
    return manifest.compatibility_final


def _coverage_arguments(append: bool) -> tuple[str, ...]:
    arguments = (
        "--cov=packages/perdura/src",
        "--cov=packages/perdura-abi/src",
        "--cov=packages/perdura-sdk/src",
        "--cov=apps/perdura-cli/src",
        "--cov-report=",
        "--cov-fail-under=0",
    )
    if append:
        return (*arguments, "--cov-append")
    return arguments


def _execute(
    arguments: list[str],
    environment: dict[str, str] | None = None,
    *,
    shard: str,
    evidence: ShardEvidenceClass = ShardEvidenceClass.TREE,
) -> float:
    start = time.perf_counter()
    process = subprocess.Popen(
        arguments,
        cwd=REPO_ROOT,
        env=environment,
        start_new_session=True,
    )
    _register_guardian_job(process.pid)
    try:
        try:
            returncode = process.wait(timeout=_time_bound(shard))
        except subprocess.TimeoutExpired:
            returncode = _abort_hung_job(process, arguments, shard)
    except KeyboardInterrupt:
        _terminate_job_group(process)
        _end_leftover_processes(arguments, shard, job_pid=process.pid)
        raise
    finally:
        _unregister_guardian_job(process.pid)
    returncode = _judge_leftovers(returncode, arguments, shard, process.pid)
    elapsed = time.perf_counter() - start
    if returncode != 0:
        raise typer.Exit(code=returncode)
    _record_shard(shard, arguments, evidence)
    return elapsed


def _execute_selection(
    arguments: list[str],
    environment: dict[str, str] | None,
    *,
    shard: str,
) -> float:
    """Run one deselecting direct selection; nothing left to run is a pass.

    A selection whose every test belongs to a dedicated leg has nothing left
    for this gate to run, exactly like an empty selection.
    """
    elapsed, status = _execute_status(arguments, environment, shard=shard)
    if status == _PYTEST_NO_TESTS_COLLECTED:
        _record_shard(shard, arguments, ShardEvidenceClass.TREE)
    elif status != 0:
        raise typer.Exit(code=status)
    return elapsed


def _execute_status(
    arguments: list[str],
    environment: dict[str, str] | None = None,
    *,
    shard: str,
    evidence: ShardEvidenceClass = ShardEvidenceClass.TREE,
    quiet_stdout: bool = False,
    record: bool = True,
    worker_memory: tuple[str, int] | None = None,
    accept_empty: bool = False,
) -> tuple[float, int]:
    """Run one job and report its outcome instead of exiting on failure.

    `_execute` raises `typer.Exit`, which ends the process. Raised on a worker
    thread it would end nothing, so a concurrently scheduled job reports its
    status and the caller decides the verdict.

    `worker_memory` names the shard and its declared per-worker reserve: the
    job's worker process trees are watched while it runs and their peak is
    reported beside that reserve, without affecting the status.
    """
    with ExitStack() as resources:
        if "pytest" in arguments:
            restore_repository_bytecode(REPO_ROOT)
            resources.callback(store_repository_bytecode, REPO_ROOT)
        captured = (
            resources.enter_context(tempfile.TemporaryFile(mode="w+b"))
            if quiet_stdout
            else None
        )
        start = time.perf_counter()
        process = subprocess.Popen(
            arguments,
            cwd=REPO_ROOT,
            env=environment,
            stdout=captured,
            start_new_session=True,
        )
        _register_guardian_job(process.pid)
        watch = (
            WorkerMemoryWatch(
                shard=worker_memory[0],
                declared_mb=worker_memory[1],
                job_pid=process.pid,
            )
            if worker_memory is not None and worker_memory[1] > 0
            else None
        )
        try:
            with watch if watch is not None else nullcontext():
                try:
                    returncode = process.wait(timeout=_time_bound(shard))
                except subprocess.TimeoutExpired:
                    returncode = _abort_hung_job(process, arguments, shard)
                except KeyboardInterrupt:
                    _terminate_job_group(process)
                    _end_leftover_processes(arguments, shard, job_pid=process.pid)
                    raise
        finally:
            _unregister_guardian_job(process.pid)
        if watch is not None:
            report_worker_memory(watch.result())
        if accept_empty and returncode == _PYTEST_NO_TESTS_COLLECTED:
            typer.echo(f"job={shard} result=no-local-tests")
            returncode = 0
        returncode = _judge_leftovers(returncode, arguments, shard, process.pid)
        if returncode == 0 and record:
            _record_shard(shard, arguments, evidence)
        if captured is not None and returncode != 0:
            captured.seek(0, os.SEEK_END)
            size = captured.tell()
            limit = 16384
            root = _ci_diagnostics_root(environment or os.environ)
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=f"perdura-test-gate-{shard}-",
                suffix=".stdout.log",
                dir=root or _system_temporary_parent(),
                delete=False,
            ) as artifact:
                captured.seek(0)
                shutil.copyfileobj(captured, artifact)
            captured.seek(0)
            head = captured.read(limit // 2 if size > limit else limit)
            tail = b""
            if size > limit:
                captured.seek(size - limit // 2)
                tail = (
                    b"\n[diagnostic middle omitted; full output in artifact]\n"
                    + captured.read()
                )
            diagnostic = (head + tail).decode("utf-8", errors="replace")
            typer.echo(
                f"job=failed-output shard={shard} exit_code={returncode} "
                f"captured_bytes={size} omitted_bytes={max(0, size - limit)} "
                f"artifact={artifact.name}\n"
                f"{diagnostic}",
                err=True,
            )
        return time.perf_counter() - start, returncode


def _judge_leftovers(
    returncode: int, arguments: list[str], shard: str, job_pid: int
) -> int:
    """A job that left a process behind did not pass, whatever it reported."""
    leftovers = _end_leftover_processes(arguments, shard, job_pid=job_pid)
    if leftovers and returncode == 0:
        return 1
    return returncode


def _end_leftover_processes(
    arguments: list[str],
    shard: str,
    candidates: tuple[psutil.Process, ...] = (),
    *,
    job_pid: int | None = None,
) -> tuple[int, ...]:
    """End every process a finished job left behind, and name each one.

    A job leads its own session. What it starts through the process broker
    leads sessions of their own, so once the job has exited those remain
    linked only where they run: its scratch root. Session members of the
    finished job pid are still the job's. `candidates` are processes already
    known to be the job's (the descendants an abort listed). A process still
    exiting on its own gets the same grace a terminated job gets; only what
    outlives that grace is a leak. Metadata is read per process so one
    unreadable process does not abort the walk.
    """
    scratch_roots = _job_scratch_roots(arguments)
    own_lineage = {os.getpid(), *(parent.pid for parent in psutil.Process().parents())}
    found: dict[int, psutil.Process] = {
        process.pid: process for process in candidates if process.pid not in own_lineage
    }
    if job_pid is not None or scratch_roots:
        for process in psutil.process_iter():
            if process.pid in own_lineage or process.pid in found:
                continue
            if job_pid is not None and _session_member(process, job_pid):
                found[process.pid] = process
                continue
            if scratch_roots and _runs_from(_process_paths(process), scratch_roots):
                found[process.pid] = process
    if not found:
        return ()
    _, leftovers = psutil.wait_procs(
        tuple(found.values()), timeout=_RAMDISK_JOB_EXIT_GRACE_S
    )
    ended: list[int] = []
    for process in leftovers:
        try:
            command = _process_command(process)
            if process.status() == psutil.STATUS_ZOMBIE:
                continue
            process.kill()
        except (psutil.Error, OSError, SystemError):
            continue
        ended.append(process.pid)
        typer.echo(
            f"job=leaked-process shard={shard} pid={process.pid} command={command}"
        )
    psutil.wait_procs(leftovers, timeout=_RAMDISK_JOB_EXIT_GRACE_S)
    return tuple(ended)


def _session_member(process: psutil.Process, job_pid: int) -> bool:
    try:
        return os.getsid(process.pid) == job_pid
    except OSError:
        return False


def _process_paths(process: psutil.Process) -> dict[str, object]:
    info: dict[str, object] = {}
    for name in ("cwd", "exe", "cmdline"):
        try:
            info[name] = getattr(process, name)()
        except (psutil.Error, OSError, SystemError):
            continue
    return info


def _process_command(process: psutil.Process) -> str:
    try:
        return " ".join(process.cmdline())[:240]
    except (psutil.Error, OSError, SystemError):
        return f"pid={process.pid}"


def _job_scratch_roots(arguments: list[str]) -> tuple[Path, ...]:
    """Every root a finished job's leftovers can run from: this invocation's own.

    The job's `--basetemp` and the scratch roots this invocation created and
    still holds. Never a root named by an inherited variable: TMPDIR or an
    operator's RAM parent is shared with other gates and the user.
    """
    basetemp = _basetemp_from_arguments(arguments)
    owned = [*_held_scratch_roots, *(() if basetemp is None else (basetemp,))]
    return tuple({form for root in owned for form in (root.absolute(), root.resolve())})


def _argument_paths(argument: str) -> tuple[str, ...]:
    """The absolute paths one argv element names, bare or as an option value.

    Chromium names its profile only as `--user-data-dir=/path`; a short option
    may carry its value attached, as `-o/path`.
    """
    if argument.startswith("/"):
        return (argument,)
    _, separator, value = argument.partition("=")
    if separator and value.startswith("/"):
        return (value,)
    if len(argument) > 2 and argument[0] == "-" and argument[2] == "/":
        return (argument[2:],)
    return ()


def _runs_from(info: dict[str, object], roots: tuple[Path, ...]) -> bool:
    cmdline = info.get("cmdline")
    candidates = [
        value
        for value in (info.get("cwd"), info.get("exe"))
        if isinstance(value, str) and value.startswith("/")
    ]
    if isinstance(cmdline, list):
        candidates.extend(
            path
            for argument in cmdline
            if isinstance(argument, str)
            for path in _argument_paths(argument)
        )
    for value in candidates:
        path = Path(value)
        if any(path == root or path.is_relative_to(root) for root in roots):
            return True
    return False


def _report_volume_holders(mountpoint: Path) -> None:
    """Name every process seen running from a volume that would not release.

    The same cwd, exe and argv match the leftover sweep uses; a holder that
    names the volume nowhere in those (only an open descriptor) is not seen,
    which the count makes visible.
    """
    roots = tuple({mountpoint.absolute(), mountpoint.resolve()})
    holders = 0
    for process in psutil.process_iter():
        if process.pid == os.getpid():
            continue
        if not _runs_from(_process_paths(process), roots):
            continue
        holders += 1
        typer.echo(
            f"job=ram-volume-holder mountpoint={mountpoint} pid={process.pid} "
            f"command={_process_command(process)}",
            err=True,
        )
    typer.echo(
        f"job=ram-volume-holders mountpoint={mountpoint} count={holders}", err=True
    )


def _register_guardian_job(pid: int) -> None:
    if _active_ramdisk_guardian_fd is None:
        return
    os.write(_active_ramdisk_guardian_fd, f"start {pid}\n".encode("ascii"))


def _unregister_guardian_job(pid: int) -> None:
    if _active_ramdisk_guardian_fd is None:
        return
    os.write(_active_ramdisk_guardian_fd, f"finish {pid}\n".encode("ascii"))


def _terminate_job_group(process: subprocess.Popen[bytes]) -> None:
    try:
        leader = psutil.Process(process.pid)
        members = [leader, *leader.children(recursive=True)]
    except psutil.NoSuchProcess:
        process.wait()
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    _, surviving_members = psutil.wait_procs(
        members,
        timeout=_RAMDISK_JOB_EXIT_GRACE_S,
    )
    if surviving_members:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        psutil.wait_procs(surviving_members, timeout=_RAMDISK_JOB_EXIT_GRACE_S)
    process.wait()


def _abort_descendants(pid: int) -> tuple[psutil.Process, ...]:
    """SIGABRT every descendant, so each one dumps its own threads.

    Best effort by construction: a process that exits between being listed and
    being signalled is exactly the process we did not need a stack from.
    """
    try:
        parent = psutil.Process(pid)
        descendants = parent.children(recursive=True)
    except psutil.Error:
        return ()
    for child in descendants:
        try:
            child.send_signal(signal.SIGABRT)
        except psutil.Error:
            continue
    return tuple(descendants)


def _basetemp_from_arguments(arguments: list[str]) -> Path | None:
    for index, argument in enumerate(arguments):
        if argument == "--basetemp" and index + 1 < len(arguments):
            return Path(arguments[index + 1])
    return None


def _report_retained_test_directories(basetemp: Path) -> None:
    """Name every test whose `tmp_path` outlived the abort, not just the dump.

    `-o tmp_path_retention_policy=failed` already keeps a test's directory
    when it fails; the same directory survives just as well when the process
    is killed before that test's teardown ever ran. Either way its name is
    the evidence a thread dump does not carry -- a stack trace says where a
    worker was blocked, never which nodeid it was running. Nothing here is
    conditional on the abort finding anything: an empty tree means the ceiling
    fired after every test had already cleaned up its own directory.
    """
    if not basetemp.is_dir():
        return
    worker_roots = sorted(basetemp.glob("popen-gw*"))
    scan_roots = worker_roots if worker_roots else [basetemp]
    retained = sorted(
        str(entry.relative_to(basetemp))
        for root in scan_roots
        for entry in root.iterdir()
        if entry.is_dir()
    )
    if not retained:
        typer.echo(
            "job exceeded its ceiling; no test directory was retained under "
            f"{basetemp} -- every test that ran had already torn its own down"
        )
        return
    typer.echo(
        f"job exceeded its ceiling; {len(retained)} test directory(ies) under "
        f"{basetemp} never tore down (failed, or still running at the abort):"
    )
    for name in retained:
        typer.echo(f"  {name}")


def _abort_hung_job(
    process: subprocess.Popen[bytes], arguments: list[str], shard: str
) -> int:
    """Turn a hang into a reported failure that says where it was.

    A job with no ceiling is indistinguishable from a slow one, and this
    repository has paid for that twice in one session: a shard finished its
    tests in about 18 minutes, sat blocked in session teardown for 28 more, and
    the wall clock it reported was read as a threefold performance regression
    that nearly caused a working change to be reverted.

    SIGABRT before SIGKILL is the whole point. `PYTHONFAULTHANDLER` is set for
    every job, so SIGABRT makes the interpreter dump every thread of every
    process before it dies -- which is the evidence a hang otherwise never
    leaves, and which no amount of reasoning from `ps` output substitutes for.
    """
    bound = _time_bound(shard)
    # On stdout and with a prefix `_gate_summary` retains, so the JSON result
    # says which shard exceeded which bound. A timeout reported as an ordinary
    # failure tells an operator nothing they can act on.
    typer.echo(
        f"job=time-bound-exceeded shard={shard} bound_seconds={bound:.1f} "
        f"command={' '.join(arguments[:6])}..."
    )
    typer.echo(
        f"shard {shard} exceeded its declared time bound of {bound:.1f}s and was "
        "aborted for a stack dump",
        err=True,
    )
    # Every descendant, not just the one we spawned. Under xdist the controller
    # is only ever the process that is *waiting*: its stack says it is blocked
    # in `pytest_runtestloop` reading from a worker channel, which names the
    # symptom and not one line of the cause. The cause is in a worker, and a
    # worker only dumps if it is signalled too.
    descendants = _abort_descendants(process.pid)
    process.send_signal(signal.SIGABRT)
    try:
        process.wait(timeout=_ABORT_DUMP_GRACE_S)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    # A descendant that survived its SIGABRT, or one started after the list was
    # taken and now adopted by launchd, is ended here rather than left running.
    _end_leftover_processes(arguments, shard, descendants, job_pid=process.pid)
    basetemp = _basetemp_from_arguments(arguments)
    if basetemp is not None:
        _report_retained_test_directories(basetemp)
    # Always this code, never whatever the aborted process happened to exit
    # with. A job killed by SIGABRT exits as `-6`, which the public result
    # contract maps to an ordinary test failure -- so the one outcome an
    # operator most needs to tell apart from a failing test reported itself as
    # a failing test. `_normalise_public_exit_code` maps this to `4`.
    return _HUNG_JOB_EXIT_CODE


def _temporary_environment(
    temporary_root: Path,
    base: dict[str, str] | None = None,
) -> dict[str, str]:
    environment = (os.environ if base is None else base).copy()
    temporary_path = os.fspath(temporary_root)
    environment["TMPDIR"] = temporary_path
    environment["TEMP"] = temporary_path
    environment["TMP"] = temporary_path
    environment[RAMDISK_ROOT_ENV] = temporary_path
    # Same reasoning as the reconfigured stdout above, one level down: a
    # shard's own pytest subprocess is a fresh process with its own stdio
    # buffering, so an abort loses its output independently of the parent's.
    environment["PYTHONUNBUFFERED"] = "1"
    environment[PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV] = str(
        preparation_root(REPO_ROOT) / "task-environments"
    )
    environment["PERDURA_LOCAL_TEST_POLICY"] = "1"
    # LoopWatchdog's own default (5s) is tuned for a production server that
    # should stay responsive, not a 12-way parallel test run on real disk;
    # it was tripping on legitimate I/O latency and failing otherwise-passing
    # tests wholesale. Effectively off (not zero -- the constructor requires
    # a finite positive value) until this gets its own real tuning pass.
    environment["PERDURA_LOOP_WATCHDOG_STALL_SECONDS"] = "3600"
    return environment


def _shard_environment(
    coverage_dir: Path,
    name: str,
    temporary_root: Path,
) -> dict[str, str]:
    environment = _temporary_environment(temporary_root)
    environment["COVERAGE_FILE"] = str(coverage_dir / f".coverage.{name}")
    # What makes the ceiling diagnostic rather than merely fatal: with the
    # handler installed, the SIGABRT that aborts a hung job dumps every thread
    # of every process on its way out.
    environment["PYTHONFAULTHANDLER"] = "1"
    return environment


def _writable_directory(path: Path) -> bool:
    return path.is_dir() and os.access(path, os.W_OK)


def _ramdisk_ownership_path(mountpoint: Path) -> Path:
    return _system_temporary_parent() / f"perdura-ramdisk-owner-{mountpoint.name}.json"


def _hold_ramdisk_ownership(owner: RamdiskOwnership) -> None:
    """Publish this guardian's ownership record already locked by it.

    The record's exclusive `flock` is the guardian's liveness: the kernel
    drops it exactly when the guardian process ends, however it ends. The
    record is written and locked under a name the orphan sweep does not
    match, then renamed into place, so no sweep ever sees an unlocked or
    partial record of a live guardian. The descriptor stays open until
    `_release_macos_ramdisk` removes the record.
    """
    path = _ramdisk_ownership_path(owner.mountpoint)
    staging = path.with_name(f"{path.name}.{os.getpid()}.staging")
    descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(descriptor, owner.model_dump_json().encode("utf-8"))
        os.rename(staging, path)
    except BaseException:
        os.close(descriptor)
        _unlink_if_exists(staging)
        raise
    _held_ramdisk_records[path] = descriptor


def _claim_orphaned_ramdisk_record(
    record_path: Path,
) -> tuple[int, RamdiskOwnership] | None:
    """Lock one ownership record whose guardian has ended, or return `None`.

    A record whose lock is held belongs to a live guardian, so it is never
    claimed. The caller owns the returned descriptor and closes it.
    """
    try:
        descriptor = os.open(record_path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return None
        try:
            current = record_path.stat()
        except FileNotFoundError:
            os.close(descriptor)
            return None
        if current.st_ino != os.fstat(descriptor).st_ino:
            # The released record was removed and its name reused.
            os.close(descriptor)
            return None
        try:
            with os.fdopen(os.dup(descriptor), "rb") as record:
                owner = RamdiskOwnership.model_validate_json(record.read())
        except ValidationError:
            print(
                f"[test_gate] skipping unsupported or malformed RAM ownership record: {record_path}",
                file=sys.stderr,
            )
            os.close(descriptor)
            return None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor, owner


def _cleanup_orphaned_ramdisks() -> None:
    for mountpoint in sorted(
        (Path(os.sep) / "Volumes").glob(f"{_RAMDISK_VOLUME_PREFIX}*")
    ):
        if mountpoint.is_mount() and not _ramdisk_ownership_path(mountpoint).is_file():
            raise RuntimeError(
                f"RAM orphan ownership unavailable; refusing unverified device: {mountpoint}"
            )
    for record_path in sorted(
        _system_temporary_parent().glob("perdura-ramdisk-owner-*.json")
    ):
        claimed = _claim_orphaned_ramdisk_record(record_path)
        if claimed is None:
            continue
        descriptor, owner = claimed
        try:
            if record_path != _ramdisk_ownership_path(owner.mountpoint):
                raise RuntimeError(
                    f"RAM volume ownership record path mismatch: {record_path}"
                )
            # This process did not create the volume: a busy one is refused,
            # never force-detached.
            _release_macos_ramdisk(owner, force=False)
        finally:
            os.close(descriptor)


@contextmanager
def _owned_macos_ramdisk(
    size_mb: int,
    observation: RamVolumeObservation | None = None,
) -> Iterator[RamdiskReady | None]:
    """Own one automatic volume of `size_mb` for this invocation, or yield
    `None`.

    The guardian subprocess is the sole authority for whether a volume gets
    created at all: it re-measures live headroom immediately before attaching
    (`_planned_ramdisk_size_mb`) and refuses -- reporting nothing on `ready_fd`
    -- when the machine cannot safely spare one. That refusal takes the same
    path as every other reason attach can fail here: this context manager
    yields `None` and the caller falls back to real disk. No headroom decision
    is duplicated in this process.
    """
    global _active_ramdisk_guardian_fd

    if sys.platform != "darwin" or not _ramdisk_commands_available():
        yield None
        return

    _cleanup_orphaned_ramdisks()
    owner_read, owner_write = os.pipe()
    ready_read, ready_write = os.pipe()
    result_read, result_write = os.pipe()
    guardian = subprocess.Popen(
        [
            sys.executable,
            os.fspath(Path(__file__).resolve()),
            "ramdisk-guardian",
            "--owner-fd",
            str(owner_read),
            "--ready-fd",
            str(ready_write),
            "--result-fd",
            str(result_write),
            "--size-mb",
            str(size_mb),
        ],
        cwd=REPO_ROOT,
        pass_fds=(owner_read, ready_write, result_write),
        start_new_session=True,
    )
    os.close(owner_read)
    os.close(ready_write)
    os.close(result_write)
    owner_channel = os.fdopen(owner_write, "wb", closefd=True)
    attached_volume = False
    try:
        with os.fdopen(
            ready_read, "r", encoding="utf-8", closefd=True
        ) as ready_channel:
            ready_payload = ready_channel.readline()
        if not ready_payload:
            guardian.wait(timeout=_RAMDISK_GUARDIAN_EXIT_GRACE_S)
            if guardian.returncode != 0:
                raise RuntimeError(
                    f"RAM guardian acquisition failed: status={guardian.returncode}"
                )
            yield None
            return
        ready = RamdiskReady.model_validate_json(ready_payload)
        if ready.guardian_pid != guardian.pid:
            raise RuntimeError(
                "[test_gate._macos_ramdisk] guardian identity mismatch; "
                f"expected_pid={guardian.pid} reported_pid={ready.guardian_pid}"
            )
        attached_volume = True
        _active_ramdisk_guardian_fd = owner_channel.fileno()
        yield ready
    finally:
        _active_ramdisk_guardian_fd = None
        owner_channel.close()
        guardian.wait(timeout=_RAMDISK_GUARDIAN_EXIT_GRACE_S)
        with os.fdopen(
            result_read, "r", encoding="utf-8", closefd=True
        ) as result_channel:
            result_payload = result_channel.readline()
        if guardian.returncode != 0:
            raise RuntimeError(
                f"RAM guardian teardown failed: status={guardian.returncode}"
            )
        if attached_volume and observation is not None and not result_payload:
            raise RuntimeError(
                "[test_gate._macos_ramdisk] guardian final volume result unavailable"
            )
        if result_payload and observation is not None:
            result = GuardianVolumeResult.model_validate_json(result_payload)
            if result.guardian_pid != guardian.pid:
                raise RuntimeError(
                    "[test_gate._macos_ramdisk] guardian result identity mismatch; "
                    f"expected_pid={guardian.pid} reported_pid={result.guardian_pid}"
                )
            observation.observe(result.peak_used_bytes)


@contextmanager
def _macos_ramdisk(
    observation: RamVolumeObservation,
) -> Iterator[Path | None]:
    with _owned_macos_ramdisk(_RAMDISK_SIZE_MB, observation) as ready:
        if ready is None:
            yield None
            return
        # `ready.size_mb` is the guardian's live-measured attach size
        # (`_planned_ramdisk_size_mb`), known only now -- correct the
        # provisional construction-time capacity to it before the first
        # `observe()` so every warning check compares against what is
        # actually mounted.
        observation.rebind_capacity_bytes(ready.size_mb * 1024 * 1024)
        yield ready.mountpoint


def _ramdisk_commands_available() -> bool:
    required_commands = ("diskutil", "hdiutil", "umount")
    return all(shutil.which(command) is not None for command in required_commands)


def _worktree_lock_identity() -> str:
    """Identify this exact worktree, distinct from every sibling worktree.

    `--git-dir` (unlike `--git-common-dir`) resolves to a worktree-specific
    path for a linked worktree (`<common-dir>/worktrees/<name>`). Shard scratch
    state such as a report log is keyed by it, so a second worktree's shard
    never unlinks or overwrites a first worktree's log while it is still being
    written.
    """
    git_dir = git_output(
        REPO_ROOT, "rev-parse", "--path-format=absolute", "--git-dir"
    ).strip()
    common_dir = git_output(
        REPO_ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).strip()
    # The primary checkout reports the shared `.git` directory for both
    # queries. Its checkout path is still a distinct scratch owner.
    if git_dir == common_dir:
        git_dir = str(REPO_ROOT.resolve())
    return hashlib.sha256(git_dir.encode("utf-8")).hexdigest()[:16]


def _system_temporary_parent() -> Path:
    return Path(Path(tempfile.gettempdir()).anchor) / "tmp"


def _scratch_parent() -> Path:
    """The parent of a scratch root on ordinary disk.

    A Linux Task replaces `/tmp`, `/dev` and `/dev/shm` with its own tmpfs, so
    a Host fixture under any of them is absent inside the Task, or becomes the
    Task's own writable file. Linux scratch therefore lives under `/var/tmp`,
    which a Task sees as the Host's own directory.
    """
    if sys.platform.startswith("linux"):
        return Path(os.sep) / "var" / "tmp"
    return _system_temporary_parent()


def _unlink_if_exists(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return


def _shard_report_log_path(shard: FinalShard) -> Path:
    """Where one final shard's `pytest-reportlog` events land.

    System storage rather than the shard's scratch root, so a failed shard's
    log can still be read and retained after the scratch root is removed. Keyed
    by shard, worktree and this process's random identity, so simultaneous
    gates in the same worktree retain independent verdict evidence.
    """
    return (
        _system_temporary_parent()
        / f"perdura-test-gate-{shard.value}-report-log-{_worktree_lock_identity()}-{_REPORT_LOG_IDENTITY}.jsonl"
    )


def _delivery_check_log_root() -> Path:
    """Where failed delivery-check output is kept, beside the receipts."""
    common_dir = git_output(
        REPO_ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).strip()
    return Path(common_dir) / "perdura" / "validation" / "delivery-check-logs"


def _settle_report_log(
    path: Path, environment: Mapping[str, str], shard: FinalShard, *, failed: bool
) -> None:
    """Archive one shard report log for CI, then keep it if the shard failed.

    A failed shard's complete report log moves under the Git common
    directory and the gate's result names it in `log`; a passing shard's
    scratch log is removed.
    """
    try:
        _archive_ci_report_log(path, environment, shard)
    finally:
        if failed and path.is_file():
            root = _delivery_check_log_root()
            root.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            kept = root / f"{path.stem}-{stamp}{path.suffix}"
            shutil.move(path, kept)
            _retained_report_logs.append(kept)
            typer.echo(f"diagnostic=reportlog result=retained path={kept}", err=True)
        else:
            _unlink_if_exists(path)


def _archive_ci_report_log(
    path: Path, environment: Mapping[str, str], shard: FinalShard
) -> None:
    """Keep bounded invocation evidence in the existing ephemeral CI artifact."""
    root = _ci_diagnostics_root(environment)
    if root is None or not path.is_file():
        return
    limit = _CI_DIAGNOSTIC_FILE_BYTES
    try:
        size = path.stat().st_size
        truncated = size > limit
        with path.open("rb") as source:
            raw = source.read(limit // 2 if truncated else limit)
            if truncated:
                source.seek(size - limit // 2)
                (root / f"{path.stem}.tail.jsonl").write_bytes(source.read(limit // 2))
        (root / path.name).write_bytes(raw)
        outcomes = _terminal_report_log_outcomes(path, shard)
        terminal, failures = outcomes.terminal, outcomes.failures
        (root / f"{path.name}.metadata.json").write_text(
            json.dumps(
                {
                    "diagnostic_only": True,
                    "receipt": False,
                    "source_bytes": size,
                    "head_bytes": len(raw),
                    "tail_offset": size - limit // 2 if truncated else None,
                    "truncated": truncated,
                    "terminal_node_ids": sorted(terminal),
                    "first_failures": [
                        failure.model_dump(mode="json") for failure in failures.values()
                    ],
                }
            )
        )
    except (OSError, UnicodeError, ValueError, AttributeError, TypeError) as error:
        typer.echo(
            "diagnostic=reportlog-archive result=unavailable "
            f"error={type(error).__name__}",
            err=True,
        )
        try:
            (root / f"{path.name}.metadata.json").write_text(
                json.dumps(
                    {
                        "diagnostic_only": True,
                        "receipt": False,
                        "cohort_available": False,
                        "diagnostic_error": type(error).__name__,
                    }
                )
            )
        except OSError as metadata_error:
            typer.echo(
                "diagnostic=reportlog-metadata result=unavailable "
                f"errno={metadata_error.errno}",
                err=True,
            )


def _ramdisk_command(arguments: list[str]) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        arguments,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=_RAMDISK_DETACH_GRACE_S,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"RAM command failed: argv={arguments!r} status={result.returncode} stderr={result.stderr.strip()}"
        )
    return result


def _ramdisk_images() -> RamdiskImages:
    info = _ramdisk_command(["hdiutil", "info", "-plist"])
    # Type-boundary rationale: plistlib decodes the OS plist; the model validates it.
    return RamdiskImages.model_validate(plistlib.loads(info.stdout.encode("utf-8")))


def _ramdisk_volume(mountpoint: Path) -> RamdiskVolume:
    info = _ramdisk_command(["diskutil", "info", "-plist", os.fspath(mountpoint)])
    return RamdiskVolume.model_validate(plistlib.loads(info.stdout.encode("utf-8")))


def _ramdisk_volume_name() -> str:
    # Eight hex characters separate invocation names; the ownership record
    # binds the volume by its own UUID.
    return f"{_RAMDISK_VOLUME_PREFIX}{secrets.token_hex(4)}"


def _attach_macos_ramdisk(size_mb: int) -> RamdiskOwnership | None:
    block_count = size_mb * 2048
    attached = subprocess.run(
        ["hdiutil", "attach", "-nomount", f"ram://{block_count}"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=_RAMDISK_DETACH_GRACE_S,
    )
    device = next(
        (
            line.split(maxsplit=1)[0]
            for line in attached.stdout.splitlines()
            if line.startswith("/dev/")
        ),
        None,
    )
    if device is None:
        if attached.returncode != 0:
            return None
        raise RuntimeError("RAM attach succeeded without an identifiable device")
    volume_name = _ramdisk_volume_name()
    mountpoint = Path(os.sep) / "Volumes" / volume_name
    owner = RamdiskOwnership(device=device, mountpoint=mountpoint)
    try:
        _hold_ramdisk_ownership(owner)
        if attached.returncode != 0:
            raise RuntimeError(
                f"RAM attach failed after acquiring {device}: {attached.stderr.strip()}"
            )
        _ramdisk_command(["diskutil", "erasevolume", "APFS", volume_name, device])
        if not mountpoint.is_mount():
            raise RuntimeError(f"RAM formatted volume is not mounted: {mountpoint}")
        volume = _ramdisk_volume(mountpoint)
        if volume.name != volume_name:
            raise RuntimeError(f"RAM formatted volume identity mismatch: {mountpoint}")
        owner = owner.model_copy(update={"volume_uuid": volume.uuid})
        _ramdisk_ownership_path(mountpoint).write_text(
            owner.model_dump_json(), encoding="utf-8"
        )
    except BaseException as acquisition_error:
        try:
            _release_macos_ramdisk(owner, force=True)
        except BaseException as cleanup_error:
            raise BaseExceptionGroup(
                "RAM acquisition and cleanup failed", [acquisition_error, cleanup_error]
            ) from None
        raise
    return owner


def _detach_macos_ramdisk(device: str, *, force: bool) -> None:
    """Detach `device`; only its creating guardian (`force`) may force it."""
    failures: list[Exception] = []
    try:
        _ramdisk_command(["hdiutil", "detach", device])
    except Exception as error:
        failures.append(error)
        if not force:
            raise ExceptionGroup(
                f"RAM device teardown refused for a busy volume: {device}", failures
            ) from None
        try:
            _ramdisk_command(["hdiutil", "detach", "-force", device])
        except Exception as force_error:
            failures.append(force_error)
    deadline = time.monotonic() + _RAMDISK_DETACH_GRACE_S
    try:
        while True:
            images = _ramdisk_images()
            if not any(
                entity.device == device
                for image in images.images
                for entity in image.entities
            ):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"RAM device still attached after teardown deadline: {device}"
                )
            time.sleep(_RAMDISK_DETACH_POLL_S)
    except Exception as error:
        failures.append(error)
    if failures:
        raise ExceptionGroup(f"RAM device teardown failed: {device}", failures)


def _release_macos_ramdisk(owner: RamdiskOwnership, *, force: bool) -> None:
    """Unmount and detach the owned volume, then remove its record.

    `force` is for the creating guardian alone, after it has ended its jobs.
    The orphan sweep releases without it, so a volume still in use is refused
    rather than detached from under its users.
    """
    device, mountpoint = owner.device, owner.mountpoint
    record_path = _ramdisk_ownership_path(mountpoint)
    images = _ramdisk_images()
    image = next(
        (
            image
            for image in images.images
            if any(entity.device == device for entity in image.entities)
        ),
        None,
    )
    if image is None:
        if mountpoint.is_mount():
            raise RuntimeError(
                f"RAM volume device disappeared with mount retained: {mountpoint}"
            )
        if mountpoint.exists():
            mountpoint.rmdir()
        _remove_ramdisk_ownership(record_path)
        return
    if not image.path.startswith("ram://"):
        raise RuntimeError(f"RAM image identity mismatch: {device}")
    try:
        volume = _ramdisk_volume(mountpoint)
    except Exception as identity_error:
        raise RuntimeError(
            f"RAM volume identity unavailable: {device} {mountpoint}"
        ) from identity_error
    if volume.name != mountpoint.name or (
        owner.volume_uuid is not None and volume.uuid != owner.volume_uuid
    ):
        raise RuntimeError(f"RAM volume identity mismatch: {device} {mountpoint}")
    if (
        not volume.mountpoint.is_absolute()
        or volume.mountpoint.resolve() != mountpoint.resolve()
    ):
        raise RuntimeError(f"RAM volume mount identity mismatch: {device} {mountpoint}")
    store = volume.physical_stores[0]
    store_info = _ramdisk_command(["diskutil", "info", "-plist", store.identifier])
    store_device = RamdiskStoreDevice.model_validate(
        plistlib.loads(store_info.stdout.encode("utf-8"))
    )
    if store_device.device != f"/dev/{store.identifier}":
        raise RuntimeError(
            f"RAM volume physical store query identity mismatch: {device}"
        )
    physical_device = (
        store_device.device
        if store_device.whole_disk
        else f"/dev/{store_device.parent_disk}"
    )
    if physical_device != device:
        raise RuntimeError(
            f"RAM volume physical store identity mismatch: {device} {mountpoint}"
        )
    if owner.volume_uuid is None:
        if record_path not in _held_ramdisk_records:
            raise RuntimeError(
                f"RAM volume identity unavailable for orphan acquisition: {device}"
            )
        acquired_owner = owner.model_copy(update={"volume_uuid": volume.uuid})
        record_path.write_text(acquired_owner.model_dump_json(), encoding="utf-8")
    failures: list[Exception] = []
    if mountpoint.is_mount():
        try:
            _ramdisk_command(["umount", os.fspath(mountpoint)])
        except Exception as error:
            failures.append(error)
    if not failures or force:
        try:
            _detach_macos_ramdisk(device, force=force)
        except Exception as error:
            failures.append(error)
    if mountpoint.is_mount():
        failures.append(
            RuntimeError(f"RAM volume still mounted after teardown: {mountpoint}")
        )
    if failures:
        raise ExceptionGroup(
            f"RAM volume release failed: {device} {mountpoint}", failures
        )
    if mountpoint.exists():
        mountpoint.rmdir()
    _remove_ramdisk_ownership(record_path)


def _remove_ramdisk_ownership(record_path: Path) -> None:
    record_path.unlink(missing_ok=True)
    descriptor = _held_ramdisk_records.pop(record_path, None)
    if descriptor is not None:
        os.close(descriptor)


def _guardian_wait_loop(
    owner_fd: int,
    mountpoint: Path,
    *,
    sample_interval_seconds: float = _SAMPLE_INTERVAL_S,
) -> tuple[set[int], int]:
    """Track registered jobs and the volume's peak usage until the owner exits.

    A `select` timeout is this loop's only clock. Every iteration applies at
    most one available chunk of owner events -- a `start`/`finish` job
    registration, or EOF on a normal or uncatchable owner exit -- and then
    samples the volume's usage once. Returns the jobs still registered when the
    owner went away and the peak usage observed.
    """
    active_jobs: set[int] = set()
    peak_used_bytes = shutil.disk_usage(mountpoint).used
    buffer = b""
    try:
        while True:
            readable, _, _ = select.select([owner_fd], [], [], sample_interval_seconds)
            if readable:
                # A raw read returns as soon as `select` reports data; a
                # buffered read would wait for a full buffer that a small job
                # registration never fills.
                chunk = os.read(owner_fd, 4096)
                if chunk == b"":
                    return active_jobs, peak_used_bytes
                buffer += chunk
                while b"\n" in buffer:
                    raw_event, buffer = buffer.split(b"\n", maxsplit=1)
                    event, raw_pid = raw_event.decode("ascii").split(" ", maxsplit=1)
                    pid = int(raw_pid)
                    if event == "start":
                        active_jobs.add(pid)
                        continue
                    if event == "finish":
                        active_jobs.discard(pid)
                        continue
                    raise ValueError(
                        "[test_gate._guardian_wait_loop] unknown guardian event; "
                        f"event={event!r} pid={pid}"
                    )
            peak_used_bytes = max(peak_used_bytes, shutil.disk_usage(mountpoint).used)
    finally:
        os.close(owner_fd)


def _terminate_guardian_jobs(active_jobs: set[int]) -> None:
    for pid in active_jobs:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
    for pid in active_jobs:
        try:
            process = psutil.Process(pid)
            process.wait(timeout=_RAMDISK_JOB_EXIT_GRACE_S)
        except (psutil.NoSuchProcess, psutil.TimeoutExpired):
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                continue


def _write_guardian_volume_result(
    result_fd: int, guardian_pid: int, peak_used_bytes: int
) -> None:
    result = GuardianVolumeResult(
        guardian_pid=guardian_pid,
        peak_used_bytes=peak_used_bytes,
    )
    with os.fdopen(result_fd, "w", encoding="utf-8", closefd=True) as result_channel:
        result_channel.write(result.model_dump_json() + "\n")
        result_channel.flush()


def _configured_ramdisk_parent(mode: GateMode) -> Path | None:
    configured = os.environ.get(RAMDISK_ROOT_ENV)
    if configured is None:
        return None
    candidate = Path(configured).expanduser()
    if not candidate.is_absolute():
        _fail(
            mode,
            RAMDISK_ROOT_ENV,
            "RAM-disk override must be an absolute directory",
            f"configured={configured}",
        )
    if not _writable_directory(candidate):
        _fail(
            mode,
            RAMDISK_ROOT_ENV,
            "RAM-disk override is missing or not writable",
            f"configured={candidate}",
        )
    return candidate


def _final_scratch_storage(shard: FinalShard) -> ScratchStorage:
    if shard is FinalShard.INTEGRATION:
        return ScratchStorage.AUTOMATIC_INTEGRATION
    return ScratchStorage.SYSTEM


def _remove_temporary_directory(root: Path) -> None:
    root_path = root.absolute()
    repaired: set[Path] = set()

    def repair_directory(directory: Path) -> bool:
        if not directory.is_relative_to(root_path) or directory in repaired:
            return False
        # Never traverse a symlink, including an ancestor of the failing path.
        current = root_path
        for part in ("", *directory.relative_to(root_path).parts):
            current = current / part
            if not stat.S_ISDIR(current.lstat().st_mode):
                return False
        mode = directory.lstat().st_mode
        if mode & stat.S_IRWXU == stat.S_IRWXU:
            return False
        directory.chmod(mode | stat.S_IRWXU, follow_symlinks=False)
        repaired.add(directory)
        return True

    def handle_cleanup_error(
        _function: object,
        path: str,
        exc_info: tuple[type[BaseException], BaseException, object],
    ) -> None:
        error = exc_info[1]
        candidate = Path(path).absolute()
        if not candidate.is_relative_to(root_path):
            raise error
        if isinstance(error, FileNotFoundError):
            return
        if not isinstance(error, PermissionError):
            raise error
        try:
            parent_repaired = repair_directory(candidate.parent)
            candidate_repaired = repair_directory(candidate)
            if not parent_repaired and not candidate_repaired:
                raise error
            if stat.S_ISDIR(candidate.lstat().st_mode):
                shutil.rmtree(candidate, onerror=handle_cleanup_error)
            else:
                candidate.unlink()
        except FileNotFoundError:
            return

    shutil.rmtree(root_path, onerror=handle_cleanup_error)


@contextmanager
def _temporary_directory(
    *,
    prefix: str = "",
    dir: str | os.PathLike[str] | None = None,
) -> Iterator[str]:
    temporary_directory = Path(tempfile.mkdtemp(prefix=prefix, dir=dir))
    try:
        yield os.fspath(temporary_directory)
    finally:
        _remove_temporary_directory(temporary_directory)


@contextmanager
def _temporary_root(
    mode: GateMode,
    storage: ScratchStorage = ScratchStorage.SYSTEM,
    observation: RamVolumeObservation | None = None,
) -> Iterator[Path]:
    """The one scratch root of an invocation's jobs, held for the leftover sweep.

    While it is held, a process running from it after a job ends is that
    job's leftover (`_job_scratch_roots`).
    """
    with _allocated_temporary_root(mode, storage, observation) as root:
        _held_scratch_roots.append(root)
        try:
            yield root
        finally:
            _held_scratch_roots.remove(root)


@contextmanager
def _allocated_temporary_root(
    mode: GateMode,
    storage: ScratchStorage,
    observation: RamVolumeObservation | None,
) -> Iterator[Path]:
    """Allocate the scratch root `_temporary_root` holds.

    Complete integration on macOS uses the root of its own RAM volume; every
    other root is one `ptg-` directory under its parent: an operator-named
    `PERDURA_TEST_RAMDISK`, or `_scratch_parent()` -- `/var/tmp` on Linux,
    which no Task hides, and the stable system temporary parent `/tmp`
    elsewhere. Runtime socket allocation is independent of these disposable
    data roots.
    """
    configured = _configured_ramdisk_parent(mode)
    if configured is not None:
        with _temporary_directory(
            prefix=_SCRATCH_PREFIX, dir=os.fspath(configured)
        ) as temporary_directory:
            yield Path(temporary_directory)
        return

    if storage is ScratchStorage.SYSTEM:
        with _temporary_directory(
            prefix=_SCRATCH_PREFIX, dir=os.fspath(_scratch_parent())
        ) as temporary_directory:
            yield Path(temporary_directory)
        return

    if observation is None:
        raise ValueError(
            "[test_gate._temporary_root] automatic integration storage requires "
            f"an observation; mode={mode.value} storage={storage.value}"
        )

    with _macos_ramdisk(observation) as macos_root:
        if macos_root is not None:
            yield macos_root
            return
        with _temporary_directory(
            prefix=_SCRATCH_PREFIX, dir=os.fspath(_scratch_parent())
        ) as temporary_directory:
            yield Path(temporary_directory)


def _scoped_pytest_basetemp(coverage_dir: Path, shard: FinalShard) -> Path:
    basetemp = coverage_dir / "pytest" / shard.value
    basetemp.parent.mkdir(parents=True, exist_ok=True)
    return basetemp


def _write_metrics(
    metrics_path: Path | None,
    measurements: tuple[GateMeasurement, ...],
    composites: dict[str, float] | None = None,
) -> None:
    """Record each measurement as its two scalars, seconds and width.

    `composites` carries a duration no single pytest invocation produced -- the
    complete gate's wall clock spans three shards run concurrently -- so it has
    no one width to record. Each of those shards records its own in the same
    file, which is where a reader of the composite finds them.
    """
    if metrics_path is None:
        return
    recorded: dict[str, float | int] = dict(composites or {})
    for measurement in measurements:
        recorded[measurement.metric] = measurement.seconds
        recorded[_budget_gate.width_metric(measurement.metric)] = measurement.workers
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    metrics_path.write_text(json.dumps(recorded, sort_keys=True), encoding="utf-8")


def _ram_volume_metrics(
    observation: RamVolumeObservation | None,
) -> dict[str, float | int]:
    if observation is None:
        return {}
    return {
        "integration_ram_volume_capacity_bytes": observation.capacity_bytes,
        "integration_ram_volume_peak_bytes": observation.peak_bytes,
        "integration_ram_volume_peak_ratio": observation.peak_ratio,
    }


@app.command()
def ci_environment(
    targets: Annotated[list[str] | None, typer.Argument()] = None,
    marker: Annotated[str, typer.Option("--marker")] = "environment_install",
    config: Annotated[Path, typer.Option("--config")] = DEFAULT_CONFIG,
    validate_only: Annotated[bool, typer.Option("--validate-only")] = False,
) -> None:
    """Run a declared CI-owned inventory in hosted or release CI only."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise UsageError(
            "ci-environment requires hosted CI; local checks never install dependencies"
        )
    manifest = _load_manifest(config, GateMode.TARGETED, report_local=False)
    _run_dedicated_inventory(
        manifest, tuple(targets or manifest.test_roots), marker, validate_only
    )


@app.command()
def performance() -> None:
    """Measure the dedicated backend performance inventory serially."""
    manifest = _load_manifest(DEFAULT_CONFIG, GateMode.TARGETED, report_local=False)
    if not manifest.performance_paths:
        raise UsageError("No backend performance paths are declared")
    _run_dedicated_inventory(manifest, manifest.performance_paths, "performance", False)


def _run_dedicated_inventory(
    manifest: TestGateManifest,
    selected: tuple[str, ...],
    marker: str,
    validate_only: bool,
) -> None:
    if marker not in manifest.dedicated_markers:
        raise UsageError(f"Undeclared CI-only marker: {marker}")
    excludes = manifest.ci_marker_excludes.get(marker, ())
    if any(excluded not in manifest.dedicated_markers for excluded in excludes):
        raise UsageError("CI marker exclusions must name declared dedicated markers")
    expression = " and ".join((marker, *(f"not {excluded}" for excluded in excludes)))
    for target in selected:
        _resolve_repo_path(
            target.split("::", 1)[0], GateMode.TARGETED, CONTROLLED_TEST_ROOTS
        )
    mode = "performance" if marker == "performance" else "ci-environment"
    typer.echo(
        f"mode={mode} marker={marker} owning_job={manifest.ci_only_jobs[marker]}"
    )
    if validate_only:
        typer.echo(f"mode={mode} result=validated pytest_started=false")
        return
    with (
        prepared_runtime_cache_lease(REPO_ROOT),
        _temporary_root(GateMode.TARGETED) as temporary_root,
    ):
        environment = _temporary_environment(temporary_root)
        environment["PERDURA_LOCAL_TEST_POLICY"] = "0"
        _build_dashboard_release_input()
        _ensure_builtin_declaration_documents()
        report = temporary_root / "ci-environment-report.jsonl"
        arguments = _direct_pytest_arguments(
            selected,
            temporary_root / "ci-environment",
            marker_expression=expression,
        )
        arguments.extend(
            ("--report-log", str(report), "--report-log-exclude-logs-on-passed-tests")
        )
        if marker == "performance":
            arguments.extend(
                ("-n", "0", "-s", "--timeout", str(manifest.time_bounds.test_seconds))
            )
        _elapsed, status = _execute_status(
            arguments, environment, shard="ci-environment"
        )
        outcomes = _terminal_report_log_outcomes(report, FinalShard.INTEGRATION)
        if status != 0:
            raise typer.Exit(code=status)
        if not outcomes.passed:
            raise UsageError(
                "CI installation coverage requires at least one passing call; empty or entirely skipped selections cannot complete an obligation"
            )
        if marker == "performance":
            passed_paths = {node.split("::", 1)[0] for node in outcomes.passed}
            missing = set(selected) - passed_paths
            if missing or outcomes.terminal != outcomes.passed:
                raise UsageError(
                    f"Incomplete performance measurements: missing={sorted(missing)}"
                )
        typer.echo(
            f"mode={mode} completed_call_nodes={len(outcomes.passed)} skipped_nodes={len(outcomes.terminal - outcomes.passed)}"
        )
    typer.echo(f"mode={mode} result=passed")


def _declared_markers(expressions: tuple[ast.AST, ...]) -> frozenset[str]:
    result: set[str] = set()
    for expression in expressions:
        if isinstance(expression, (ast.List, ast.Tuple)):
            result.update(_declared_markers(tuple(expression.elts)))
            continue
        node = expression.func if isinstance(expression, ast.Call) else expression
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "mark"
        ):
            result.add(node.attr)
    return frozenset(result)


def _refuse_explicit_ci_target(target: str, manifest: TestGateManifest) -> None:
    """Refuse statically declared CI nodes before runtime preconditions run.

    Collection enforces inherited and parametrized marks as well; this early
    diagnosis never imports a test module or executes its setup.
    """
    path_text, separator, selection = target.partition("::")
    if not separator:
        return
    tree = ast.parse((REPO_ROOT / path_text).read_text())
    module_marks = _declared_markers(
        tuple(
            node.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(name, ast.Name) and name.id == "pytestmark"
                for name in node.targets
            )
        )
    )
    scopes: tuple[ast.stmt, ...] = tuple(tree.body)
    marks = set(module_marks)
    for name in selection.split("::"):
        identifier = name.split("[", 1)[0]
        definition = next(
            (
                node
                for node in scopes
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                )
                and node.name == identifier
            ),
            None,
        )
        if definition is None:
            break
        marks.update(_declared_markers(tuple(definition.decorator_list)))
        scopes = tuple(definition.body)
    owned = sorted(marks.intersection(manifest.dedicated_markers))
    if owned:
        raise UsageError(
            f"Local execution refuses CI-only node {target}; "
            f"owning CI job: {', '.join(manifest.ci_only_jobs[marker] for marker in owned)}"
        )


@app.command()
def targeted(
    targets: Annotated[list[str] | None, typer.Argument()] = None,
    section: Annotated[str | None, typer.Option("--section")] = None,
    config: Annotated[Path, typer.Option("--config")] = DEFAULT_CONFIG,
    validate_only: Annotated[bool, typer.Option("--validate-only")] = False,
) -> None:
    """Run explicit product test files, or a section the manifest declares.

    A caller that names a section cannot drift from the tree: the manifest
    resolves every path and rejects one that does not exist, so a selection
    surviving a refactor by accident is not possible.
    """
    mode = GateMode.TARGETED
    manifest = _load_manifest(config, mode)
    explicit = tuple(targets or ())
    if bool(explicit) == (section is not None):
        _fail(
            mode,
            "targets",
            "exactly one of explicit targets or --section is required",
            f"targets={len(explicit)} section={section!r}",
        )
    validated: list[str] = []
    frontend_targets: list[str] = []
    desktop = False
    section_shard: GateShard | None = None
    if section is not None:
        declared = manifest.targeted.get(section)
        if declared is None:
            _fail(
                mode,
                section,
                "manifest declares no such targeted section",
                f"declared_sections={sorted(manifest.targeted)}",
            )
        section_shard = declared
        test_roots = _resolve_test_roots(manifest.test_roots, mode)
        inventory = _repository_inventory(mode)
        paths, excludes = _validated_shard_paths(declared, mode, test_roots)
        validated.extend(
            str(selected.relative_to(REPO_ROOT))
            for selected in sorted(_test_files(paths, excludes, inventory))
        )
    for target in explicit:
        path_text = target.split("::", maxsplit=1)[0]
        target_path = (REPO_ROOT / path_text).resolve()
        frontend_root = REPO_ROOT / FRONT_END_ROOT
        if target_path.is_relative_to(
            frontend_root / "src"
        ) and target_path.name.endswith((".test.ts", ".test.tsx")):
            _resolve_repo_path(path_text, mode, (frontend_root / "src",))
            frontend_targets.append(str(target_path.relative_to(frontend_root)))
            continue
        if target_path == REPO_ROOT / DESKTOP_ROOT / "src-tauri/Cargo.toml":
            _resolve_repo_path(path_text, mode, (REPO_ROOT / DESKTOP_ROOT,))
            desktop = True
            continue
        _resolve_repo_path(path_text, mode, CONTROLLED_TEST_ROOTS)
        _refuse_explicit_ci_target(target, manifest)
        validated.append(target)
    if not validated and not frontend_targets and not desktop:
        _fail(
            mode,
            section or "targets",
            "target selection is empty",
            f"test_roots={CONTROLLED_TEST_ROOTS}",
        )
    typer.echo(
        f"mode=targeted selected={len(validated)} "
        f"frontend_selected={len(frontend_targets)} desktop_suite={str(desktop).lower()}"
    )
    if validate_only:
        typer.echo("mode=targeted result=validated")
        return
    with (
        prepared_runtime_cache_lease(REPO_ROOT),
        _temporary_root(mode) as temporary_root,
    ):
        with _temporary_directory(
            prefix="perdura-test-gate-targeted-",
            dir=os.fspath(temporary_root),
        ) as temp_directory:
            basetemp = Path(temp_directory)
            environment = _temporary_environment(temporary_root)
            if frontend_targets:
                _require_front_end_dependencies()
                _execute(
                    [*_front_end_test_command(), *frontend_targets],
                    environment,
                    shard="frontend",
                )
            if desktop:
                _run_desktop_suite(environment)
            if not validated:
                typer.echo("mode=targeted result=passed")
                return
            _require_prepared_test_inputs(mode)
            integration_roots = tuple(
                root / "integration" for root in CONTROLLED_TEST_ROOTS
            )
            selected_paths = tuple(
                (REPO_ROOT / target.split("::", maxsplit=1)[0]).resolve()
                for target in validated
            )
            includes_integration = any(
                path.is_relative_to(root) or root.is_relative_to(path)
                for path in selected_paths
                for root in integration_roots
            )
            _ensure_builtin_declaration_documents()
            if includes_integration:
                _build_dashboard_release_input()
            preparation = (
                _prepared_integration_environment(environment)
                if includes_integration
                else nullcontext(environment)
            )
            with preparation as execution_environment:
                if section_shard is None:
                    section_workers = 0
                    typer.echo("mode=targeted workers=0")
                else:
                    allocation = allocate_workers(section_shard, available_memory_mb())
                    section_workers = allocation.count
                    typer.echo(
                        f"mode=targeted workers={section_workers} "
                        f"{allocation.rationale}"
                    )
                elapsed = _execute_selection(
                    _direct_pytest_arguments(
                        tuple(validated),
                        basetemp,
                        workers=section_workers,
                        marker_expression=_dedicated_marker_expression(manifest),
                    ),
                    execution_environment,
                    shard="targeted",
                )
    typer.echo(f"mode=targeted elapsed_seconds={elapsed:.3f} result=passed")


def _workspace_base(mode: GateMode) -> str:
    """This workspace's immutable base, read rather than accepted.

    A caller-supplied base makes evidence a property of the invocation instead
    of a property of the workspace, and a wrong one cannot be detected where it
    is used.
    """
    try:
        return workspace_base(REPO_ROOT)
    except WorkspaceBaseError as error:
        _fail(mode, "workspace base", "this workspace has no usable base", str(error))


@app.command()
def static(
    scope: Annotated[StaticScope, typer.Option("--scope")] = StaticScope.FINAL,
    receipt_output: Annotated[Path | None, typer.Option("--receipt-output")] = None,
    without: Annotated[
        list[str] | None,
        typer.Option(
            "--without",
            help="Leave out one check hosted CI runs in its own job; quality_gate.sh names which may be.",
        ),
    ] = None,
) -> None:
    """Run the repository static gate and publish its evidence.

    Separated from the test shards because it answers a different question and
    costs the same regardless of how the tests are partitioned. A complete
    verdict needs both this and every shard, and in hosted CI the job of each
    check left out with `--without`.
    """
    started_at = datetime.now(UTC).isoformat()
    _load_manifest(DEFAULT_CONFIG, GateMode.FINAL)
    delegated = [
        argument for check in without or () for argument in ("--without", check)
    ]
    with _temporary_root(GateMode.FINAL) as temporary_root:
        elapsed = _execute(
            [_STATIC_GATE_SCRIPT, scope.value, *delegated],
            _temporary_environment(temporary_root),
            shard="static",
            evidence=ShardEvidenceClass.WORLD,
        )
    if receipt_output is not None:
        publish_validation_receipt(
            gate=ReceiptGate.STATIC,
            completed_shards=(),
            static_analysis=True,
            output=receipt_output,
            executed_shards=tuple(_executed_shards),
            phase_timings=(PhaseTiming(phase="static", seconds=round(elapsed, 3)),),
            started_at=started_at,
        )
    typer.echo(f"mode=static elapsed_seconds={elapsed:.3f} result=passed")


@app.command()
def changed(
    changed_paths: Annotated[list[str] | None, typer.Argument()] = None,
    validate_only: Annotated[bool, typer.Option("--validate-only")] = False,
    explain: Annotated[bool, typer.Option("--explain")] = False,
    config: Annotated[Path, typer.Option("--config")] = DEFAULT_CONFIG,
) -> None:
    """Run tests selected by explicit paths, or by this workspace's own commits.

    Without paths, `changed` validates what this workspace committed: it refuses
    uncommitted work, which it would run without selecting for it, and states
    that a workspace with nothing committed has nothing to validate. Explicit
    paths take no such precondition. Selecting nothing is reported as that, never as a pass.
    """
    mode = GateMode.CHANGED
    explicit_paths = tuple(changed_paths or ())
    if not explicit_paths:
        _workspace_base(mode)
        uncommitted = _uncommitted_paths()
        if uncommitted:
            _fail(
                mode,
                "working tree",
                "uncommitted work is not validated by changed",
                f"uncommitted_paths={len(uncommitted)}; commit it, then run changed",
            )
    resolved_changed_paths = explicit_paths or _member_paths(mode)
    if not resolved_changed_paths:
        _fail(
            mode,
            "workspace commits",
            "nothing committed to validate",
            f"no path differs from {DELIVERY_BRANCH} in this workspace's own commits",
        )
    manifest = _load_manifest(config, mode)
    test_roots = _resolve_test_roots(manifest.test_roots, mode)
    inventory = _repository_inventory(mode)
    _validate_changed_manifest(manifest.changed, mode, test_roots, inventory)
    selected, requires_final = _changed_selection(
        manifest, resolved_changed_paths, test_roots, inventory
    )
    affected_families = _affected_contract_families(
        manifest.changed.impacts, resolved_changed_paths
    )
    selected_targets = tuple(
        str(path.relative_to(REPO_ROOT)) for path in sorted(selected)
    )
    front_end = _touches_front_end(resolved_changed_paths)
    desktop = _touches_desktop(resolved_changed_paths)
    typer.echo(
        f"mode=changed changed_paths={len(resolved_changed_paths)} "
        f"selected_files={len(selected_targets)} "
        f"requires_final={str(requires_final).lower()} "
        f"front_end_suite={'required' if front_end else 'skipped'} "
        f"desktop_suite={'required' if desktop else 'skipped'}"
    )
    if explain:
        for selected_target in selected_targets:
            typer.echo(f"selected={selected_target}")
        for family in affected_families:
            typer.echo(f"affected_integration_family={family}")
    if validate_only:
        typer.echo("pytest_started=false")
        return
    if not selected_targets and not front_end and not desktop:
        typer.echo("mode=changed result=nothing-selected pytest_started=false")
        return
    with (
        prepared_runtime_cache_lease(REPO_ROOT),
        _temporary_root(mode) as temporary_root,
    ):
        environment = _temporary_environment(temporary_root)
        if front_end:
            _require_front_end_dependencies()
            with _front_end_fixture_output(environment) as fixture_output:
                front_end_elapsed = sum(
                    _execute(command, environment, shard="frontend")
                    for command in _front_end_suite_commands(fixture_output)
                )
            typer.echo(
                f"mode=changed front_end_suite_seconds={front_end_elapsed:.3f} "
                "result=passed"
            )
        if desktop:
            desktop_elapsed = _run_desktop_suite(environment)
            typer.echo(
                f"mode=changed desktop_suite_seconds={desktop_elapsed:.3f} "
                "result=passed"
            )
        if not selected_targets:
            typer.echo("pytest_started=false")
            return
        with _temporary_directory(
            prefix="perdura-test-gate-changed-",
            dir=os.fspath(temporary_root),
        ) as temp_directory:
            elapsed = _execute_selection(
                _direct_pytest_arguments(
                    selected_targets,
                    Path(temp_directory),
                    marker_expression=_dedicated_marker_expression(manifest),
                ),
                environment,
                shard="changed",
            )
    typer.echo(
        f"mode=changed elapsed_seconds={elapsed:.3f} result=passed pytest_started=true"
    )


_SECRET_SCAN_COMMAND = (
    "uv",
    "run",
    "--no-sync",
    "python",
    ".github/ci/checks/check_secrets.py",
)


_PERSISTED_DECLARATIONS_COMMAND = (
    "uv",
    "run",
    "--no-sync",
    "python",
    ".github/ci/checks/check_persisted_declarations.py",
)


def _member_declarations(
    mode: GateMode = GateMode.MEMBER, *, secret_scan: bool = True
) -> None:
    """Judge every declaration a member must register before any test runs.

    A missing persisted structure digest, write-site classification, fixture
    or secret-baseline record means only "register this intended change", and
    each check names every such problem it finds. Every check therefore runs
    to completion and the phase fails once, after all of them have reported,
    so one run lists everything a member still has to register. Under the
    installed Skill the secret scan runs per
    changed file in the per-file check shard instead, so the Signetum phase
    passes `secret_scan=False`. Final runs both in its static gate.
    """
    failed: list[str] = []
    checks: list[tuple[str, list[str]]] = [
        ("persisted_declarations", list(_PERSISTED_DECLARATIONS_COMMAND))
    ]
    if secret_scan:
        checks.append(("secret_scan", list(_SECRET_SCAN_COMMAND)))
    with _temporary_root(mode) as temporary_root:
        environment = _temporary_environment(temporary_root)
        for shard, command in checks:
            elapsed, status = _execute_status(command, environment, shard=shard)
            typer.echo(
                f"check={shard} elapsed_seconds={elapsed:.3f} "
                f"result={'passed' if status == 0 else 'failed'}"
            )
            if status != 0:
                failed.append(shard)
    if failed:
        typer.echo(
            _diagnostic(
                mode,
                "declarations",
                "a declaration is not registered; every problem is listed above",
                f"failed={','.join(failed)}",
            ),
            err=True,
        )
        typer.echo("mode=declarations result=failed pytest_started=false")
        raise typer.Exit(code=1)
    typer.echo("mode=declarations result=passed pytest_started=false")


def _member_unit_selection(
    manifest: TestGateManifest, changed_paths: tuple[str, ...], unit_files: set[Path]
) -> DependenceResult:
    return select_unit_files(
        REPO_ROOT,
        changed_paths,
        tuple(path.relative_to(REPO_ROOT).as_posix() for path in sorted(unit_files)),
        manifest.changed.source_roots,
        manifest.test_roots,
        manifest.changed.global_paths,
        manifest.selection,
    )


def _member_unit_shard(
    manifest: TestGateManifest,
    mode: GateMode,
    changed_paths: tuple[str, ...],
    test_roots: tuple[Path, ...],
    inventory: tuple[str, ...],
    changed_selected: set[Path],
) -> tuple[GateShard, set[Path], DependenceResult, set[Path]]:
    """The unit shard a change selects.

    Returns `(spec, unit_files, dependence_selection, selected_unit_files)`;
    the spec is sliced to the selected files unless they are every unit file.
    """
    unit_spec = _final_shard(manifest, FinalShard.UNIT)
    unit_paths, unit_excludes = _validated_shard_paths(unit_spec, mode, test_roots)
    unit_files = _test_files(unit_paths, unit_excludes, inventory)
    unit_selection = _member_unit_selection(manifest, changed_paths, unit_files)
    selected_unit_files = {REPO_ROOT / path for path in unit_selection.files} | (
        changed_selected & unit_files
    )
    if selected_unit_files != unit_files:
        unit_spec = _slice_shard(unit_spec, selected_unit_files)
    return unit_spec, unit_files, unit_selection, selected_unit_files


def _slice_shard(spec: GateShard, files: set[Path]) -> GateShard:
    paths = tuple(path.relative_to(REPO_ROOT).as_posix() for path in sorted(files))
    # Static function count is a conservative width bound, not a collection
    # phase. Parametrization may add nodes; generated tests retain one worker.
    nodes = 0
    for path in files:
        try:
            tree = ast.parse(path.read_bytes())
            nodes += static_test_nodes(tree)
        except (OSError, SyntaxError):
            nodes += 1
    return spec.model_copy(
        update={
            "paths": paths,
            "excludes": (),
            "workers": min(spec.workers, max(1, nodes)),
        }
    )


def _no_test_fixup(
    ancestor: ValidationReceipt,
    manifest: TestGateManifest,
    test_roots: tuple[Path, ...],
    inventory: tuple[str, ...],
) -> bool:
    if ancestor.member is None:
        return False
    paths = changed_paths(REPO_ROOT, ancestor.member.commit, "HEAD")
    if any(
        _path_matches(path, source)
        for path in paths
        for impact in manifest.changed.impacts
        for source in impact.paths
    ):
        return False
    guarded = (
        manifest.changed.source_roots
        + manifest.changed.global_paths
        + tuple(root.relative_to(REPO_ROOT).as_posix() for root in test_roots)
    )
    if (
        any(_path_matches(path, root) for path in paths for root in guarded)
        or _touches_front_end(paths)
        or _touches_desktop(paths)
        or _affected_contract_families(manifest.changed.impacts, paths)
    ):
        return False
    selected, requires_final = _changed_selection(
        manifest, paths, test_roots, inventory
    )
    return not selected and not requires_final


@app.command()
def member(
    validate_only: Annotated[bool, typer.Option("--validate-only")] = False,
    config: Annotated[Path, typer.Option("--config")] = DEFAULT_CONFIG,
) -> None:
    """Close one delivery member and publish exact reusable evidence."""
    started_at = datetime.now(UTC).isoformat()
    mode = GateMode.MEMBER
    resolved_base = _workspace_base(mode)
    # The native path has no verified synchronization, so its recorded base is
    # its ratchet baseline.
    resolved_ratchet_baseline = resolved_base
    shape_errors = member_commit_shape_errors(REPO_ROOT, resolved_base, DELIVERY_BRANCH)
    if shape_errors:
        _fail(
            mode,
            "member commit shape",
            "member must be clean, descend from its recorded base and be implementation-ready",
            f"base={resolved_base}, delivery={DELIVERY_BRANCH}, errors={shape_errors}",
        )
    manifest = _load_manifest(config, mode)
    test_roots = _resolve_test_roots(manifest.test_roots, mode)
    inventory = _repository_inventory(mode)
    _validate_changed_manifest(manifest.changed, mode, test_roots, inventory)
    _validate_final(manifest, test_roots, inventory)
    changed_paths = _member_paths(mode)
    selected, requires_final = _changed_selection(
        manifest, changed_paths, test_roots, inventory
    )
    changed_selected_files = len(selected)
    affected_families = _affected_contract_families(
        manifest.changed.impacts, changed_paths
    )
    unit_spec, unit_files, unit_selection, selected_unit_files = _member_unit_shard(
        manifest, mode, changed_paths, test_roots, inventory, selected
    )
    integration_spec = _final_shard(manifest, FinalShard.INTEGRATION)
    integration_paths, integration_excludes = _validated_shard_paths(
        integration_spec, mode, test_roots
    )
    integration_files = _test_files(integration_paths, integration_excludes, inventory)
    selected = selected | _integration_files_for_families(
        integration_files, affected_families
    )
    compatibility_spec = _final_shard(manifest, FinalShard.COMPATIBILITY)
    compatibility_paths, compatibility_excludes = _validated_shard_paths(
        compatibility_spec, mode, test_roots
    )
    compatibility_files = _test_files(
        compatibility_paths, compatibility_excludes, inventory
    )
    modified_test_files = _modified_test_files(changed_paths, test_roots)
    explicit_modified = tuple(
        str(path.relative_to(REPO_ROOT))
        for path in sorted(modified_test_files - unit_files)
    )
    changed_targets = tuple(
        str(path.relative_to(REPO_ROOT))
        for path in sorted(selected - unit_files - modified_test_files)
    )
    integration_selected = (
        (selected | modified_test_files) - unit_files - compatibility_files
    )
    # Each integration slice requires the complete compatibility suite as well;
    # explicit compatibility changes also select it on their own.
    compatibility_required = bool(
        integration_selected or ((selected | modified_test_files) & compatibility_files)
    )
    if compatibility_required:
        selected.update(compatibility_files)
        changed_targets = tuple(
            path.relative_to(REPO_ROOT).as_posix()
            for path in sorted(selected - unit_files - modified_test_files)
        )
    frontend_required = _touches_front_end(changed_paths)
    desktop_required = _touches_desktop(changed_paths)
    commit = git_output(REPO_ROOT, "rev-parse", "HEAD").strip()
    receipt = member_receipt_path(commit)
    selection_summary = (
        f"changed_paths={len(changed_paths)} selected_files={changed_selected_files} "
        f"unit_selected_files={len(selected_unit_files)} integration_selected_files={len(integration_selected)} "
        f"unit_selection={'full' if unit_selection.fallbacks else 'dependence'} "
        f"unit_fallbacks={len(unit_selection.fallbacks)} "
        f"unit_fallback_reasons={json.dumps(unit_selection.fallbacks, separators=(',', ':'))} "
        f"modified_tests={len(explicit_modified)} changed_targets={len(changed_targets)} "
        f"frontend_required={str(frontend_required).lower()} "
        f"desktop_required={str(desktop_required).lower()}"
    )
    typer.echo(f"mode=member {selection_summary}", err=True)
    for reason in unit_selection.fallbacks:
        typer.echo(f"unit_fallback={reason}", err=True)
    if member_receipt_verdict(receipt, resolved_base).kind is ReceiptVerdictKind.READY:
        typer.echo(
            f"mode=member result=passed reused=true receipt={receipt} "
            f"{selection_summary} requires_final={str(requires_final).lower()}"
        )
        return
    if validate_only:
        typer.echo(
            f"mode=member validation=passed {selection_summary} "
            f"requires_final={str(requires_final).lower()} pytest_started=false"
        )
        for family in affected_families:
            typer.echo(f"affected_integration_family={family}")
        for target in changed_targets:
            typer.echo(f"selected={target}")
        for path in sorted(selected_unit_files):
            typer.echo(f"selected_unit={path.relative_to(REPO_ROOT).as_posix()}")
        for reason in unit_selection.fallbacks:
            typer.echo(f"unit_fallback={reason}")
        return
    _member_declarations()
    ancestor = nearest_member_test_evidence(resolved_base, REPO_ROOT)
    if ancestor is not None and _no_test_fixup(
        ancestor, manifest, test_roots, inventory
    ):
        with _temporary_root(mode) as temporary_root:
            paths_file = temporary_root / "member-changed-paths.txt"
            paths_file.write_text(
                "".join(f"{path}\n" for path in changed_paths), encoding="utf-8"
            )
            result = _run_shard_plan(
                ShardPlan(
                    mode=mode,
                    static_command=tuple(
                        _member_static_gate_command(
                            resolved_base, resolved_ratchet_baseline, paths_file
                        )
                    ),
                ),
                _dedicated_marker_expression(manifest),
                temporary_root,
            )
        inherited = ancestor.member
        if inherited is None:
            raise ValueError("inherited receipt requires member evidence")
        evidence = build_member_evidence(
            base_commit=resolved_base,
            changed_paths=changed_paths,
            executed_changed_targets=inherited.executed_changed_targets,
            executed_modified_tests=inherited.executed_modified_tests,
            frontend_required=frontend_required,
            frontend_complete=frontend_required,
            desktop_required=desktop_required,
            desktop_complete=desktop_required,
            requires_final=requires_final,
            executed_unit_tests=inherited.executed_unit_tests,
            unit_selection_fallbacks=inherited.unit_selection_fallbacks,
            unit_shard_complete=inherited.unit_shard_complete,
            unit_selection=inherited.unit_selection,
        )
        timings = result.timings
        static_elapsed = timings[0].seconds
        output = publish_member_validation_receipt(
            evidence,
            executed_shards=tuple(_executed_shards)
            + tuple(
                outcome
                for outcome in ancestor.evidence.execution.shards
                if outcome.name != "perdura:static"
            ),
            flaky_recovered_first_failures=ancestor.flaky_recovered_first_failures,
            phase_timings=timings,
            started_at=started_at,
            inherited_test_evidence_from=inherited.commit,
        )
        typer.echo(
            f"mode=member result=passed reused=false receipt={output} "
            f"inherited_test_evidence_from={inherited.commit} {selection_summary} "
            f"requires_final={str(requires_final).lower()} phases=static:{static_elapsed:.3f}"
        )
        return
    with _temporary_root(mode) as temporary_root:
        changed_paths_file = temporary_root / "member-changed-paths.txt"
        changed_paths_file.write_text(
            "".join(f"{path}\n" for path in changed_paths), encoding="utf-8"
        )
        plan = ShardPlan(
            mode=mode,
            static_command=tuple(
                _member_static_gate_command(
                    resolved_base, resolved_ratchet_baseline, changed_paths_file
                )
            ),
            unit=unit_spec if selected_unit_files else None,
            compatibility=compatibility_spec if compatibility_required else None,
            integration=(
                _slice_shard(integration_spec, integration_selected)
                if integration_selected
                else None
            ),
            frontend=frontend_required or bool(integration_selected),
            desktop=desktop_required,
        )
        result = _run_shard_plan(
            plan,
            _dedicated_marker_expression(manifest),
            temporary_root,
        )
    measurements = result.timings
    member_flaky_recovered_failures = result.recovered
    evidence = build_member_evidence(
        base_commit=resolved_base,
        changed_paths=changed_paths,
        executed_changed_targets=changed_targets,
        executed_modified_tests=explicit_modified,
        frontend_required=frontend_required,
        frontend_complete=frontend_required,
        desktop_required=desktop_required,
        desktop_complete=desktop_required,
        requires_final=requires_final,
        executed_unit_tests=tuple(
            path.relative_to(REPO_ROOT).as_posix()
            for path in sorted(selected_unit_files)
        ),
        unit_selection_fallbacks=unit_selection.fallbacks,
        unit_shard_complete=selected_unit_files == unit_files,
        unit_selection=UnitSelectionMode.FULL
        if unit_selection.fallbacks
        else UnitSelectionMode.DEPENDENCE,
    )
    _refuse_repeated_member_recoveries(manifest.flakes, member_flaky_recovered_failures)
    output = publish_member_validation_receipt(
        evidence,
        executed_shards=tuple(_executed_shards),
        flaky_recovered_first_failures=member_flaky_recovered_failures,
        phase_timings=tuple(measurements),
        started_at=started_at,
    )
    phase_summary = ",".join(
        f"{item.phase}:{item.seconds:.3f}" for item in measurements
    )
    typer.echo(
        f"mode=member result=passed reused=false receipt={output} "
        f"{selection_summary} requires_final={str(requires_final).lower()} "
        f"flaky_recovered={len(member_flaky_recovered_failures)} "
        f"flaky_recovered_details={output}:flaky_recovered_first_failures "
        f"phases={phase_summary}"
    )


class SignetumPhase(str, Enum):
    DECLARATIONS = "declarations"
    MEMBER_UNIT = "member-unit"
    MEMBER_FRONTEND = "member-frontend"
    MEMBER_DESKTOP = "member-desktop"
    MEMBER_INTEGRATION = "member-integration"
    FINAL_STATIC = "final-static"
    FINAL_UNIT = "final-unit"
    FINAL_FRONTEND = "final-frontend"
    FINAL_COMPATIBILITY = "final-compatibility"
    FINAL_INTEGRATION = "final-integration"


_MEMBER_PHASES = frozenset(
    {
        SignetumPhase.DECLARATIONS,
        SignetumPhase.MEMBER_UNIT,
        SignetumPhase.MEMBER_FRONTEND,
        SignetumPhase.MEMBER_DESKTOP,
        SignetumPhase.MEMBER_INTEGRATION,
    }
)


def _check_first_failures(result: ShardPlanResult) -> None:
    """Solo retries diagnose a defect; they cannot qualify check-only execution."""
    if result.recovered:
        for failure in result.recovered:
            typer.echo(f"first_failure={failure.model_dump_json()}", err=True)
        raise typer.Exit(code=1)


def _engine_commit(value: str, option: str, phase: SignetumPhase) -> str:
    """A commit the installed Skill substituted for a declared placeholder."""
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value) is None:
        _fail(
            GateMode.MEMBER,
            "engine handoff",
            f"the {phase.value} phase needs {option} from the installed Skill's "
            "member or batch gate",
            f"{option}={value!r}",
        )
    return resolve_git_revision(value)


def _engine_paths(document: str, phase: SignetumPhase) -> tuple[str, ...]:
    """The member's own paths from the engine's contribution paths document."""
    if not document:
        _fail(
            GateMode.MEMBER,
            "engine handoff",
            f"the {phase.value} phase needs --contribution-paths from the "
            "installed Skill's member or batch gate",
            "--contribution-paths=''",
        )
    try:
        payload: object = json.loads(Path(document).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise UsageError(f"unreadable contribution paths document: {error}") from error
    paths = payload.get("paths") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or not isinstance(paths, list)
    ):
        raise UsageError(
            'contribution paths must be {"schema_version": 1, "paths": [...]}'
        )
    checked: list[str] = []
    for value in paths:
        if not isinstance(value, str) or not value:
            raise UsageError(f"Unsafe owned contribution path: {value!r}")
        path = PurePosixPath(value)
        if (
            path.is_absolute()
            or ".." in path.parts
            or str(path) != value
            or "\\" in value
        ):
            raise UsageError(f"Unsafe owned contribution path: {value!r}")
        checked.append(value)
    return tuple(sorted(set(checked)))


def _owed_nodes(document: str) -> tuple[str, ...]:
    """The nodes an earlier failed gate left this shard owing."""
    if not document:
        return ()
    try:
        payload: object = json.loads(Path(document).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise UsageError(f"unreadable priority nodes document: {error}") from error
    nodes = payload.get("nodes") if isinstance(payload, dict) else None
    if not isinstance(nodes, list):
        raise UsageError('priority nodes must be {"schema_version": 1, "nodes": [...]}')
    return tuple(node for node in nodes if isinstance(node, str))


def _delivery_diff_paths() -> tuple[str, ...] | None:
    """Paths from the delivery merge-base to HEAD, or None when the diff cannot be read."""

    try:
        base = git_output(REPO_ROOT, "merge-base", "HEAD", DELIVERY_BRANCH).strip()
        listed = git_output(
            REPO_ROOT, "diff", "--name-only", "--relative", base, "HEAD"
        )
    except (GitCommandError, OSError, UnicodeError):
        return None
    return tuple(line for line in listed.splitlines() if line)


def _final_frontend_required() -> bool:
    """The full suite, including when the delivery diff cannot be classified."""

    paths = _delivery_diff_paths()
    if paths is None:
        return True
    return _touches_front_end(paths)


_MEMBER_UNIT_RECORD = "member-unit"
_MEMBER_FRONTEND_RECORD = "member-frontend"
_MEMBER_INTEGRATION_RECORD = "member-integration"


def paths_since_pass(
    repository: Path, record: str, base: str, changed_paths: tuple[str, ...]
) -> tuple[str | None, tuple[str, ...]]:
    """The member's paths changed since this phase last passed, and that pass.

    A phase that passed at an earlier commit of the member, on the same base
    and identity, judged everything up to it, so what it still owes are the
    paths changed since. A failed run records no pass: its paths, and so every
    node it failed or never reached, stay owed. Without a base or a pass the
    whole contribution is owed.
    """
    last_pass = nearest_pass(repository, record, base) if base else None
    if last_pass is None:
        return None, changed_paths
    return last_pass, tuple(
        sorted(paths_since(repository, last_pass) & set(changed_paths))
    )


def _impact_roots(manifest: TestGateManifest) -> SelectionRoots:
    return SelectionRoots(
        source_roots=manifest.changed.source_roots,
        python_sources=declared_path_sets(REPO_ROOT)["source"],
        test_roots=manifest.test_roots,
        global_paths=manifest.changed.global_paths,
        whole_shard_paths=(
            *manifest.selection.impact_whole_shard_paths,
            *(
                path
                for loader in manifest.selection.dynamic_loaders
                for path in loader.paths
            ),
        ),
    )


def _signetum_member_unit(
    base: str,
    changed_paths: tuple[str, ...],
    owed: tuple[str, ...],
    validate_only: bool,
) -> None:
    """The unit tests the member's paths since its last pass may affect.

    The paths count from the nearest commit after the base at which this phase
    passed, otherwise from the base. Their dependence selection is narrowed by
    the nearest execution map, and the files of owed nodes are always added.
    """
    mode = GateMode.MEMBER
    manifest = _load_manifest(DEFAULT_CONFIG, mode)
    test_roots = _resolve_test_roots(manifest.test_roots, mode)
    inventory = _repository_inventory(mode)
    _validate_changed_manifest(manifest.changed, mode, test_roots, inventory)
    last_pass, since = paths_since_pass(
        REPO_ROOT, _MEMBER_UNIT_RECORD, base, changed_paths
    )
    selected, _requires_final = _changed_selection(
        manifest, since, test_roots, inventory
    )
    unit_spec = _final_shard(manifest, FinalShard.UNIT)
    unit_paths, unit_excludes = _validated_shard_paths(unit_spec, mode, test_roots)
    unit_files = _test_files(unit_paths, unit_excludes, inventory)
    relative_units = tuple(
        path.relative_to(REPO_ROOT).as_posix() for path in sorted(unit_files)
    )
    head = git_output(REPO_ROOT, "rev-parse", "HEAD").strip()
    impact = select_by_impact(REPO_ROOT, head, relative_units, _impact_roots(manifest))
    unit_selection, reach = select_test_files_for(
        REPO_ROOT,
        (since, impact.reach_paths),
        relative_units,
        manifest.changed.source_roots,
        manifest.test_roots,
        manifest.changed.global_paths,
        manifest.selection,
    )
    dependence_files = {REPO_ROOT / path for path in unit_selection.files} | (
        selected & unit_files
    )
    narrowed = not impact.full and not reach.fallbacks
    selected_unit_files = (
        dependence_files & {REPO_ROOT / path for path in impact.kept | set(reach.files)}
        if narrowed
        else dependence_files
    )
    owed_files = {
        path
        for path in unit_files
        if any(
            names_node(entry, path.relative_to(REPO_ROOT).as_posix())
            or names_node(path.relative_to(REPO_ROOT).as_posix(), entry)
            for entry in owed
        )
    }
    selected_unit_files = selected_unit_files | owed_files
    if selected_unit_files != unit_files:
        unit_spec = _slice_shard(unit_spec, selected_unit_files)
    impact_reasons = impact.reasons + reach.fallbacks
    typer.echo(
        f"mode=member-unit changed_paths={len(changed_paths)} "
        f"since={last_pass or base} paths_since={len(since)} "
        f"unit_files={len(unit_files)} dependence_files={len(dependence_files)} "
        f"unit_selected_files={len(selected_unit_files)} owed_files={len(owed_files)} "
        f"unit_selection={'full' if unit_selection.fallbacks else 'dependence'} "
        f"unit_fallbacks={len(unit_selection.fallbacks)} "
        f"execution_map={impact.map_commit or 'none'} "
        f"impact_narrowed={str(narrowed).lower()}",
        err=True,
    )
    for reason in unit_selection.fallbacks:
        typer.echo(f"unit_fallback={reason}", err=True)
    for reason in impact_reasons[:20]:
        typer.echo(f"impact_unnarrowed={reason}", err=True)
    if validate_only:
        for path in sorted(selected_unit_files):
            typer.echo(f"selected_unit={path.relative_to(REPO_ROOT).as_posix()}")
        typer.echo("mode=member-unit pytest_started=false")
        return
    if not selected_unit_files:
        record_pass(REPO_ROOT, _MEMBER_UNIT_RECORD, base)
        typer.echo("mode=member-unit result=nothing-to-judge pytest_started=false")
        return
    with _temporary_root(mode) as temporary_root:
        result = _run_shard_plan(
            ShardPlan(mode=mode, unit=unit_spec),
            _dedicated_marker_expression(manifest),
            temporary_root,
        )
    _check_first_failures(result)
    record_pass(REPO_ROOT, _MEMBER_UNIT_RECORD, base)
    _echo_phases("member-unit", result)


def _signetum_member_frontend(
    changed_paths: tuple[str, ...], base: str, validate_only: bool
) -> None:
    """The Dashboard tests related to the member's paths since its last pass."""
    phase = SignetumPhase.MEMBER_FRONTEND.value
    last_pass, since = paths_since_pass(
        REPO_ROOT, _MEMBER_FRONTEND_RECORD, base, changed_paths
    )
    selection = select_member_frontend(REPO_ROOT, since)
    typer.echo(
        f"mode={phase} changed_paths={len(changed_paths)} "
        f"since={last_pass or base or 'none'} paths_since={len(since)} "
        f"required={str(selection.required).lower()} "
        f"frontend_selection={'whole-suite' if selection.whole_suite else 'related'} "
        f"related_paths={len(selection.related)} "
        f"disk_readers={len(selection.disk_readers)} "
        f"fixture={str(selection.fixture).lower()}",
        err=True,
    )
    for path in selection.whole_suite:
        typer.echo(f"frontend_whole_suite_path={json.dumps(path)}", err=True)
    if validate_only:
        for path in selection.related:
            typer.echo(f"related_frontend={FRONT_END_ROOT}/{path}")
        typer.echo(f"mode={phase} pytest_started=false")
        return
    if not selection.required:
        if base:
            record_pass(REPO_ROOT, _MEMBER_FRONTEND_RECORD, base)
        typer.echo(f"mode={phase} result=nothing-to-judge")
        return
    mode = GateMode.MEMBER
    manifest = _load_manifest(DEFAULT_CONFIG, mode)
    with _temporary_root(mode) as temporary_root:
        result = _run_shard_plan(
            ShardPlan(mode=mode, frontend=True, frontend_selection=selection),
            _dedicated_marker_expression(manifest),
            temporary_root,
        )
    if base:
        record_pass(REPO_ROOT, _MEMBER_FRONTEND_RECORD, base)
    _echo_phases(phase, result)


def _signetum_member_desktop(
    changed_paths: tuple[str, ...], validate_only: bool
) -> None:
    """The desktop suite, only when the member changed its sources."""
    phase = SignetumPhase.MEMBER_DESKTOP.value
    required = _touches_desktop(changed_paths)
    typer.echo(f"mode={phase} required={str(required).lower()}", err=True)
    if validate_only or not required:
        typer.echo(f"mode={phase} result=nothing-to-judge")
        return
    mode = GateMode.MEMBER
    manifest = _load_manifest(DEFAULT_CONFIG, mode)
    with _temporary_root(mode) as temporary_root:
        result = _run_shard_plan(
            ShardPlan(mode=mode, desktop=True),
            _dedicated_marker_expression(manifest),
            temporary_root,
        )
    _echo_phases(phase, result)


def _signetum_member_integration(
    changed_paths: tuple[str, ...], base: str, validate_only: bool
) -> None:
    mode = GateMode.MEMBER
    phase = SignetumPhase.MEMBER_INTEGRATION.value
    # Selection reads only the paths owed since this phase last passed.
    contribution = changed_paths
    last_pass, changed_paths = paths_since_pass(
        REPO_ROOT, _MEMBER_INTEGRATION_RECORD, base, contribution
    )
    typer.echo(
        f"mode={phase} contribution_paths={len(contribution)} "
        f"since={last_pass or base or 'none'} paths_since={len(changed_paths)}"
    )
    manifest = _load_manifest(DEFAULT_CONFIG, mode)
    test_roots = _resolve_test_roots(manifest.test_roots, mode)
    inventory = _repository_inventory(mode)
    spec = _final_shard(manifest, FinalShard.INTEGRATION)
    paths, excludes = _validated_shard_paths(spec, mode, test_roots)
    registered = _registered_contract_families(manifest, mode)
    owners = _integration_file_owners(
        _test_files(paths, excludes, inventory), registered, mode
    )
    head = git_output(REPO_ROOT, "rev-parse", "HEAD").strip()
    combined = select_member_integration_by_lines(
        REPO_ROOT, manifest, changed_paths, registered, owners, base, head
    )
    selection = combined.imports
    lines = combined.lines
    typer.echo(
        f"mode={phase} changed_paths={len(changed_paths)} "
        f"execution_record={lines.record or 'none'} "
        f"line_selected_paths={len(lines.selected)} "
        f"line_fallback_paths={len(lines.fallbacks)} "
        f"opaque_files={len(lines.opaque) if lines.selected else 0} "
        f"unrecorded_files={len(combined.unrecorded)} "
        f"integration_selected_families={len(selection.family_paths)} "
        f"integration_reaching_paths={len(selection.reached)} "
        f"integration_selected_files={len(combined.files)}"
    )
    for path, files in lines.selected.items():
        typer.echo(f"line_selected_path={json.dumps(path)} files={len(files)}")
    for path, reason in lines.fallbacks.items():
        typer.echo(f"line_fallback=imports path={json.dumps(path)} reason={reason}")
    for family, reasons in selection.family_paths.items():
        typer.echo(f"affected_integration_family={family} paths={json.dumps(reasons)}")
    for path, files in selection.reached.items():
        typer.echo(f"reaching_integration_path={json.dumps(path)} files={len(files)}")
    for path, reasons in selection.fallbacks.items():
        typer.echo(
            f"integration_fallback=all-families path={json.dumps(path)} "
            f"reasons={json.dumps(reasons)}"
        )
    for path in selection.changed_tests:
        typer.echo(f"changed_integration_test={path} family={owners[path]}")
    if not combined.files:
        if base and not validate_only:
            record_pass(REPO_ROOT, _MEMBER_INTEGRATION_RECORD, base)
        typer.echo(f"mode={phase} result=nothing-to-judge pytest_started=false")
        return
    if validate_only:
        for path in combined.files:
            typer.echo(f"selected_integration={path}")
        typer.echo(f"mode={phase} pytest_started=false")
        return
    with _temporary_root(mode) as temporary_root:
        result = _run_shard_plan(
            ShardPlan(
                mode=mode,
                integration=_slice_shard(
                    spec, {REPO_ROOT / path for path in combined.files}
                ),
                accept_empty_integration=True,
            ),
            _dedicated_marker_expression(manifest),
            temporary_root,
        )
    _check_first_failures(result)
    if base:
        record_pass(REPO_ROOT, _MEMBER_INTEGRATION_RECORD, base)
    _echo_phases(phase, result)


def _node_file(node: str) -> str | None:
    path = Path(node.split("::", 1)[0])
    if path.is_absolute():
        try:
            path = path.relative_to(REPO_ROOT)
        except ValueError:
            return None
    return path.as_posix() if path.suffix == ".py" else None


@contextmanager
def _line_recording(temporary_root: Path) -> Iterator[None]:
    """Record the lines the integration partition executes, for this tree.

    The prepared environment's start hook observes the product processes the
    tests start while the run lasts; the sandbox, started `-I -S`, loads no
    hook and is never observed. The record is published whether or not tests
    failed: a file with a failed or unreached node is opaque, and a file that
    never ran is absent, so either always runs in member selection. Nothing
    is recorded for a dirty tree or an environment outside the checkout.
    """
    site = environment_site()
    if not site.resolve().is_relative_to(REPO_ROOT.resolve()):
        typer.echo(
            f"mode=final-integration execution_record=none reason=shared_environment site={site}",
            err=True,
        )
        yield
        return
    observations = temporary_root / "test-lines"
    children = temporary_root / "test-lines-children"
    install_child_hook(site, children)
    os.environ[LINES_DIR_ENV] = str(observations)
    try:
        yield
    finally:
        os.environ.pop(LINES_DIR_ENV, None)
        remove_child_hook(site)
        started = time.monotonic()
        unfinished = {
            file
            for node in (*_first_attempt_failed, *_unreached_nodes())
            if (file := _node_file(node)) is not None
        }
        try:
            commit = git_output(REPO_ROOT, "rev-parse", "HEAD").strip()
            published = publish_line_record(
                REPO_ROOT,
                observations,
                children,
                line_record_path(REPO_ROOT, commit),
                session_pids=frozenset({os.getpid()}),
                opaque=frozenset(unfinished),
            )
        except (OSError, ValueError, GitCommandError) as error:
            typer.echo(
                f"mode=final-integration execution_record=none reason={type(error).__name__}",
                err=True,
            )
        else:
            typer.echo(
                "mode=final-integration execution_record="
                + (
                    f"{published.path} tests={published.tests} "
                    f"opaque={published.opaque} "
                    f"product_processes={published.children} "
                    f"unattributed_processes={published.unattributed} "
                    f"publish_seconds={time.monotonic() - started:.1f}"
                    if published is not None
                    else "none reason=dirty_tree_or_unobserved"
                ),
                err=True,
            )


def _signetum_final_part(phase: SignetumPhase, validate_only: bool) -> None:
    """One complete final partition; final runs every part, each after the last."""
    mode = GateMode.FINAL
    manifest = _load_manifest(DEFAULT_CONFIG, mode)
    test_roots = _resolve_test_roots(manifest.test_roots, mode)
    inventory = _repository_inventory(mode)
    unit_count, integration_count, compatibility_count = _validate_final(
        manifest, test_roots, inventory
    )
    frontend_required = (
        _final_frontend_required() if phase is SignetumPhase.FINAL_FRONTEND else False
    )
    if phase is SignetumPhase.FINAL_FRONTEND:
        typer.echo(
            f"mode=final-frontend required={str(frontend_required).lower()}",
            err=True,
        )
    if validate_only:
        typer.echo(
            f"mode={phase.value} unit_files={unit_count} "
            f"integration_files={integration_count} "
            f"compatibility_files={compatibility_count} pytest_started=false"
        )
        if phase is SignetumPhase.FINAL_FRONTEND:
            commands = (
                len(_front_end_suite_commands("fixture")) if frontend_required else 0
            )
            typer.echo(
                f"mode=final-frontend frontend_commands={commands} "
                f"desktop_commands={len(_DESKTOP_SUITE_COMMANDS)} pytest_started=false"
            )
        return
    plan = {
        SignetumPhase.FINAL_STATIC: ShardPlan(
            mode=mode, static_command=tuple(STATIC_GATE_COMMAND)
        ),
        SignetumPhase.FINAL_UNIT: ShardPlan(
            mode=mode, collection_roots=test_roots, unit=manifest.unit_final
        ),
        SignetumPhase.FINAL_FRONTEND: ShardPlan(
            mode=mode, frontend=frontend_required, desktop=True
        ),
        SignetumPhase.FINAL_COMPATIBILITY: ShardPlan(
            mode=mode, compatibility=manifest.compatibility_final
        ),
        SignetumPhase.FINAL_INTEGRATION: ShardPlan(
            mode=mode, integration=manifest.integration_final
        ),
    }[phase]
    observation = (
        RamVolumeObservation(_RAMDISK_SIZE_MB * 1024 * 1024)
        if phase is SignetumPhase.FINAL_INTEGRATION
        else None
    )
    with _temporary_root(mode) as temporary_root:
        # The complete unit partition also observes what each test file
        # executed; a passing run publishes that as its commit's execution map.
        observations = (
            temporary_root / "test-impact"
            if phase is SignetumPhase.FINAL_UNIT
            else None
        )
        if observations is not None:
            os.environ[IMPACT_DIR_ENV] = str(observations)
        recording = (
            _line_recording(temporary_root)
            if phase is SignetumPhase.FINAL_INTEGRATION
            else nullcontext()
        )
        try:
            with recording:
                result = _run_shard_plan(
                    plan,
                    _dedicated_marker_expression(manifest),
                    temporary_root,
                    observation,
                )
        finally:
            os.environ.pop(IMPACT_DIR_ENV, None)
        _check_first_failures(result)
        if observations is not None:
            published = publish_map(REPO_ROOT, observations)
            typer.echo(f"mode=final-unit execution_map={published or 'none'}", err=True)
    _echo_phases(phase.value, result)


def _echo_phases(phase: str, result: ShardPlanResult) -> None:
    phases = ",".join(f"{item.phase}:{item.seconds:.3f}" for item in result.timings)
    typer.echo(f"mode={phase} result=passed phases={phases}")


@app.command()
def signetum_check(
    phase: SignetumPhase,
    validate_only: Annotated[bool, typer.Option("--validate-only")] = False,
    base: Annotated[str, typer.Option("--base")] = "",
    contribution_paths: Annotated[str, typer.Option("--contribution-paths")] = "",
    node_report: Annotated[str, typer.Option("--node-report")] = "",
    priority_nodes: Annotated[str, typer.Option("--priority-nodes")] = "",
) -> None:
    """Execute project checks; the installed Skill alone qualifies and publishes.

    Every engine value arrives as a declared `{signetum.*}` placeholder argument.
    Outside a member or batch gate the engine substitutes an empty argument.
    Worker width comes from the project allocator, not an engine placeholder.
    """
    global _node_report_path, _priority_nodes_path, _priority_entries
    _node_report_path = Path(node_report).resolve() if node_report else None
    _priority_entries = _owed_nodes(priority_nodes)
    _priority_nodes_path = Path(priority_nodes).resolve() if _priority_entries else None
    if _priority_entries:
        typer.echo(
            f"mode={phase.value} priority_nodes={len(_priority_entries)}", err=True
        )
    if _node_report_path is not None:
        signal.signal(signal.SIGTERM, _raise_interrupt_on_terminate)
    try:
        if phase in _MEMBER_PHASES:
            paths = _engine_paths(contribution_paths, phase)
            if phase is SignetumPhase.DECLARATIONS:
                if validate_only:
                    typer.echo("mode=declarations pytest_started=false")
                else:
                    _member_declarations(secret_scan=False)
            elif phase is SignetumPhase.MEMBER_UNIT:
                _signetum_member_unit(
                    _engine_commit(base, "--base", phase),
                    paths,
                    _priority_entries,
                    validate_only,
                )
            elif phase is SignetumPhase.MEMBER_INTEGRATION:
                _signetum_member_integration(
                    paths,
                    _engine_commit(base, "--base", phase) if base else "",
                    validate_only,
                )
            elif phase is SignetumPhase.MEMBER_FRONTEND:
                _signetum_member_frontend(
                    paths,
                    _engine_commit(base, "--base", phase) if base else "",
                    validate_only,
                )
            else:
                _signetum_member_desktop(paths, validate_only)
        else:
            _signetum_final_part(phase, validate_only)
    finally:
        _write_node_report()
        _report_unreached(phase.value)


def _final_file_slices(
    manifest: TestGateManifest, shard: FinalShard, count: int
) -> tuple[tuple[str, ...], ...]:
    if shard is FinalShard.COMPATIBILITY or count < 2:
        raise ValueError(
            "slices require unit or integration and a count of at least two"
        )
    roots = _resolve_test_roots(manifest.test_roots, GateMode.FINAL)
    paths, excludes = _validated_shard_paths(
        _final_shard(manifest, shard), GateMode.FINAL, roots
    )
    files = _test_files(paths, excludes, _repository_inventory(GateMode.FINAL))
    return file_slices(
        REPO_ROOT,
        tuple(path.relative_to(REPO_ROOT).as_posix() for path in sorted(files)),
        load_weights(REPO_ROOT / WEIGHTS_FILE),
        count,
    )


@app.command()
def slice_matrix(
    shard: Annotated[FinalShard, typer.Option("--shard")],
    slices: Annotated[int, typer.Option("--slices", min=2)],
    config: Annotated[Path, typer.Option("--config")] = DEFAULT_CONFIG,
) -> None:
    """Resolve the matrix through the same selector that executes its slices."""
    selections = _final_file_slices(
        _load_manifest(config, GateMode.FINAL), shard, slices
    )
    typer.echo(
        json.dumps(
            {
                "include": [
                    {"slice": index, "slices": len(selections)}
                    for index in range(len(selections))
                ]
            }
        )
    )


@app.command()
def combine_slices(
    shard: Annotated[FinalShard, typer.Option("--shard")],
    slices: Annotated[int, typer.Option("--slices", min=2)],
    receipts: Annotated[Path, typer.Option("--receipts")],
    output: Annotated[Path, typer.Option("--output")],
    metrics: Annotated[Path, typer.Option("--metrics")],
    config: Annotated[Path, typer.Option("--config")] = DEFAULT_CONFIG,
) -> None:
    """Verify exact coverage and combine successful slices of one final shard."""
    manifest = _load_manifest(config, GateMode.FINAL)
    selections = _final_file_slices(manifest, shard, slices)
    paths = tuple(sorted(receipts.glob("**/*-receipt.json")))
    combine_slice_receipts(paths, FinalReceiptShard(shard.value), selections, output)
    combined = ValidationReceipt.model_validate_json(output.read_text())
    measurements = tuple(
        GateMeasurement(
            metric=_final_shard(manifest, shard).metric,
            seconds=timing.seconds,
            workers=timing.workers or 0,
        )
        for timing in combined.phase_timings
    )
    _write_metrics(
        metrics,
        (max(measurements, key=lambda item: item.seconds),),
        {"final_gate_seconds": max(item.seconds for item in measurements)},
    )


@app.command()
def diagnostics(
    source: Annotated[Path, typer.Option("--source")],
    output: Annotated[Path, typer.Option("--output")],
) -> None:
    """Bundle at most 32 MiB of diagnostics, with bounded reads per file."""
    remaining = _CI_DIAGNOSTIC_FILE_BYTES
    entries: list[dict[str, object]] = []
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(source.rglob("*")):
            if remaining == 0 or len(entries) == 128:
                break
            if (
                path.is_symlink()
                or not path.is_file()
                or path.resolve() == output.resolve()
            ):
                continue
            relative = path.relative_to(source).as_posix()
            with path.open("rb") as stream:
                payload = stream.read(min(remaining, 1024 * 1024))
            bundle.writestr(relative, payload)
            entries.append(
                {
                    "path": relative,
                    "kept_bytes": len(payload),
                    "source_bytes": path.stat().st_size,
                }
            )
            remaining -= len(payload)
        bundle.writestr(
            "bundle-manifest.json",
            json.dumps(
                {"limit_bytes": _CI_DIAGNOSTIC_FILE_BYTES, "files": entries},
                sort_keys=True,
            ),
        )


@app.command()
def final(
    checks_only: Annotated[bool, typer.Option("--checks-only")] = False,
    validate_only: Annotated[bool, typer.Option("--validate-only")] = False,
    metrics: Annotated[Path | None, typer.Option("--metrics")] = None,
    config: Annotated[Path, typer.Option("--config")] = DEFAULT_CONFIG,
    shard: Annotated[FinalShard | None, typer.Option("--shard")] = None,
    coverage_dir: Annotated[Path | None, typer.Option("--coverage-dir")] = None,
    receipt_output: Annotated[Path | None, typer.Option("--receipt-output")] = None,
    slice_index: Annotated[int | None, typer.Option("--slice-index", min=0)] = None,
    slices: Annotated[int | None, typer.Option("--slices", min=2)] = None,
) -> None:
    """Run the complete non-live suite; CI shards collect explicit coverage."""
    if checks_only and any(
        value is not None
        for value in (shard, receipt_output, coverage_dir, slice_index, slices)
    ):
        raise UsageError(
            "check-only final is complete and publishes no native receipt or coverage fragment"
        )
    started_at = datetime.now(UTC).isoformat()
    manifest = _load_manifest(config, GateMode.FINAL)
    test_roots = _resolve_test_roots(manifest.test_roots, GateMode.FINAL)
    inventory = _repository_inventory(GateMode.FINAL)
    unit_count, integration_count, compatibility_count = _validate_final(
        manifest,
        test_roots,
        inventory,
    )
    if validate_only:
        if receipt_output is not None:
            _fail(
                GateMode.FINAL,
                str(receipt_output),
                "validate-only cannot publish validation evidence",
                "pytest_started=false",
            )
        typer.echo(
            f"mode=final ownership=complete ownership=disjoint "
            f"test_roots={len(test_roots)} "
            f"unit_files={unit_count} integration_files={integration_count} "
            f"compatibility_files={compatibility_count} "
            "pytest_started=false"
        )
        return
    marker_expression = _dedicated_marker_expression(manifest)
    selected_slice: FinalSliceEvidence | None = None
    if slice_index is not None or slices is not None:
        if (
            shard is None
            or slice_index is None
            or slices is None
            or slice_index >= slices
        ):
            raise UsageError(
                "--slice-index and --slices require one shard and an index within range"
            )
        selections = _final_file_slices(manifest, shard, slices)
        selected_slice = FinalSliceEvidence(
            index=slice_index, count=slices, files=selections[slice_index]
        )
    if shard is not None:
        shard_spec = _final_shard(manifest, shard)
        if selected_slice is not None:
            shard_spec = _slice_shard(
                shard_spec, {REPO_ROOT / path for path in selected_slice.files}
            )
        ram_observation = (
            RamVolumeObservation(_RAMDISK_SIZE_MB * 1024 * 1024)
            if shard is FinalShard.INTEGRATION
            else None
        )
        owns_frontend = shard is FinalShard.INTEGRATION and (
            selected_slice is None or selected_slice.index == 0
        )
        frontend_required = _final_frontend_required() if owns_frontend else False
        if owns_frontend:
            typer.echo(f"mode=final-frontend required={str(frontend_required).lower()}")
        plan = ShardPlan(
            mode=GateMode.FINAL,
            unit=shard_spec if shard is FinalShard.UNIT else None,
            compatibility=(shard_spec if shard is FinalShard.COMPATIBILITY else None),
            integration=(shard_spec if shard is FinalShard.INTEGRATION else None),
            frontend=frontend_required,
        )
        with _temporary_root(GateMode.FINAL) as temporary_root:
            if coverage_dir is not None:
                coverage_dir.mkdir(parents=True, exist_ok=True)
            result = _run_shard_plan(
                plan,
                marker_expression,
                temporary_root,
                ram_observation,
                coverage_dir,
                _coverage_arguments(append=shard is FinalShard.INTEGRATION)
                if coverage_dir is not None
                else ("--no-cov",),
            )
        shard_measurement = result.shards[0].measurement
        flaky_recovered_failures = result.recovered
        terminal_test_count = result.integration_terminal_test_count
        _write_metrics(
            metrics,
            (shard_measurement,),
            {
                **_ram_volume_metrics(ram_observation),
                f"{shard.value}_final_flaky_recovered_count": float(
                    len(flaky_recovered_failures)
                ),
                f"{shard.value}_final_terminal_test_count": float(terminal_test_count),
            },
        )
        _report_repeated_flakes(manifest.flakes, flaky_recovered_failures)
        if receipt_output is not None:
            publish_validation_receipt(
                gate=ReceiptGate.FINAL,
                final_slice=selected_slice,
                completed_shards=(FinalReceiptShard(shard.value),),
                output=receipt_output,
                flaky_recovered_first_failures=flaky_recovered_failures,
                integration_terminal_test_count=terminal_test_count,
                integration_ram_volume_attached=(
                    ram_observation is not None and ram_observation.attached
                ),
                integration_ram_volume_peak_bytes=(
                    ram_observation.peak_bytes
                    if ram_observation is not None and ram_observation.attached
                    else 0
                ),
                executed_shards=tuple(_executed_shards),
                started_at=started_at,
                phase_timings=result.timings,
            )
        return

    if receipt_output is None and not checks_only:
        # Only the complete, unshardred sweep reaches here (a `--shard`
        # narrowing already returned above, and `--validate-only` already
        # returned before this point too). A full `unit`+`integration`+
        # `compatibility` run that passes with exit code 0 and no
        # `--receipt-output` used to publish nothing at all -- no error, no
        # warning -- so `batch-deliver`'s own `_require_final_receipt`
        # preflight later refused with `cause=final receipt missing` on a
        # tree that had, in fact, already passed the full gate once. A
        # `--shard`-scoped partial run keeps `--receipt-output` optional
        # deliberately: `docs/architecture/validation-and-receipts.md` states
        # "A single shard is explicitly partial and carries neither [static
        # analysis nor completeness]", so a lone shard has no completeness
        # claim to publish evidence for in the first place.
        _fail(
            GateMode.FINAL,
            "--receipt-output",
            "the complete final gate must publish a receipt or its passing "
            "result is unrecoverable evidence",
            "shards=('unit', 'integration', 'compatibility'); pass "
            "--receipt-output <path> to publish, or --shard to run a "
            "partial sweep that legitimately has none",
        )
    started = time.perf_counter()
    integration_observation = RamVolumeObservation(_RAMDISK_SIZE_MB * 1024 * 1024)
    frontend_required = _final_frontend_required()
    typer.echo(f"mode=final-frontend required={str(frontend_required).lower()}")
    plan = ShardPlan(
        mode=GateMode.FINAL,
        static_command=tuple(STATIC_GATE_COMMAND),
        collection_roots=test_roots,
        unit=manifest.unit_final,
        compatibility=manifest.compatibility_final,
        integration=manifest.integration_final,
        frontend=frontend_required,
        desktop=checks_only,
    )
    with _temporary_root(GateMode.FINAL) as temporary_root:
        result = _run_shard_plan(
            plan,
            marker_expression,
            temporary_root,
            integration_observation,
        )
    if checks_only:
        _check_first_failures(result)
        typer.echo("mode=final checks_only=true result=passed receipt=none")
        return
    final_elapsed = time.perf_counter() - started
    _write_metrics(
        metrics,
        tuple(shard.measurement for shard in result.shards),
        {
            "final_gate_seconds": final_elapsed,
            **{
                f"{shard.shard.value}_final_flaky_recovered_count": float(
                    len(shard.recovered)
                )
                for shard in result.shards
            },
            "integration_final_terminal_test_count": float(
                result.integration_terminal_test_count
            ),
            **_ram_volume_metrics(integration_observation),
        },
    )
    _report_repeated_flakes(manifest.flakes, result.recovered)
    if receipt_output is None:
        raise ValueError("native final requires a receipt output")
    publish_validation_receipt(
        gate=ReceiptGate.FINAL,
        completed_shards=(
            FinalReceiptShard.UNIT,
            FinalReceiptShard.INTEGRATION,
            FinalReceiptShard.COMPATIBILITY,
        ),
        static_analysis=True,
        output=receipt_output,
        flaky_recovered_first_failures=result.recovered,
        integration_terminal_test_count=result.integration_terminal_test_count,
        integration_ram_volume_attached=integration_observation.attached,
        integration_ram_volume_peak_bytes=(
            integration_observation.peak_bytes
            if integration_observation.attached
            else 0
        ),
        executed_shards=tuple(_executed_shards),
        started_at=started_at,
        phase_timings=result.timings,
    )
    typer.echo(
        f"mode=final unit_files={unit_count} integration_files={integration_count} "
        f"compatibility_files={compatibility_count} "
        f"test_roots={len(test_roots)} "
        f"coverage=false elapsed_seconds={final_elapsed:.3f} concurrency=sequential "
        f"phases={','.join(f'{item.phase}:{item.seconds:.3f}' for item in result.timings)} "
        f"flaky_recovered={len(result.recovered)} "
        f"flaky_recovered_details={receipt_output}:flaky_recovered_first_failures "
        f"integration_terminal_tests={result.integration_terminal_test_count} "
        "result=passed"
    )


def _retry_coverage_arguments(coverage_arguments: tuple[str, ...]) -> tuple[str, ...]:
    """`--cov-append` for the retry regardless of the original shard-level
    append flag: a retry is always a *second* write to the same
    `COVERAGE_FILE` the parallel run already wrote, so it appends and never
    truncates. Coverage disabled entirely (`--no-cov`) stays disabled.
    """
    if coverage_arguments == ("--no-cov",):
        return coverage_arguments
    return _coverage_arguments(append=True)


def _shard_solo_retry_report_log_path(shard: FinalShard) -> Path:
    """Where one shard's flaky solo-retry `--report-log` events land.

    A distinct path from `_shard_report_log_path(shard)`: that path is the
    main run's report-log, already consumed for its own verdict before this
    retry ever starts. This retry's batched node ids need their own,
    separately readable verdicts, so it gets its own file rather than a
    second writer contending for the same one.

    Keyed by shard, worktree and process identity like the main report, so
    concurrent gates cannot replace each other's retry verdicts.
    """
    return (
        _system_temporary_parent()
        / f"perdura-test-gate-{shard.value}-flaky-solo-retry-report-log-{_worktree_lock_identity()}-{_REPORT_LOG_IDENTITY}.jsonl"
    )


def _strip_xdist_group_suffix(node_id: str) -> str:
    """Return the real pytest collection id, without pytest-xdist's own
    `@group` decoration.

    `pytest.mark.xdist_group(...)` makes pytest-xdist report a grouped
    test's `nodeid` as `<real node id>@<group name>` while the main shard
    run actually distributes across workers (see
    `packages/perdura/tests/integration/runtime/test_tool_sandbox_surface.py`
    and sibling `test_tool_*_lifecycle.py` files for real `xdist_group`
    users). That suffix is not valid pytest node-id syntax on its own: a
    later `-n 0` solo retry that is not distributing anything has no group
    to represent, and passing the decorated string straight to a fresh
    pytest invocation's positional node-id arguments fails collection
    outright ("no match in any of [...]"), which previously surfaced as an
    abnormal retry exit that made every co-retried node id -- grouped or
    not -- count as a genuine failure regardless of its own outcome. No
    real node id in this repository's suite contains a literal `@`
    (Python identifiers cannot), so splitting on the first one is exact.
    """
    return node_id.split("@", 1)[0]


def _retry_pytest_arguments(
    node_ids: tuple[str, ...],
    coverage_arguments: tuple[str, ...],
    basetemp: Path,
    *,
    report_log: Path | None = None,
) -> list[str]:
    """Explicit node ids only, retried serially (`-n 0`) so nothing else
    contends with any of them.

    Used by the solo retry: every node id that reached a genuine `FAILED`
    verdict in the parallel run, isolated from parallel contention. The sole
    caller threads `report_log` through, since it needs each retried node id's
    own solo verdict back.

    `node_ids` are stripped of any pytest-xdist `@group` decoration first
    (see `_strip_xdist_group_suffix`) and deduplicated while preserving
    order, since a solo `-n 0` run has no grouping to represent and the
    decorated form is not valid node-id syntax on its own.
    """
    basetemp.parent.mkdir(parents=True, exist_ok=True)
    real_node_ids: list[str] = []
    for node_id in node_ids:
        real_node_id = _strip_xdist_group_suffix(node_id)
        if real_node_id not in real_node_ids:
            real_node_ids.append(real_node_id)
    arguments = [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "-o",
        "addopts=",
        "-o",
        "tmp_path_retention_policy=failed",
        _test_timeout_argument(),
        "-n",
        "0",
        "--basetemp",
        str(basetemp),
        *real_node_ids,
    ]
    if report_log is not None:
        arguments.append(f"--report-log={report_log}")
        arguments.append("--report-log-exclude-logs-on-passed-tests")
    arguments.extend(coverage_arguments)
    return arguments


def _recover_flaky_failures(
    shard: FinalShard,
    retry_report_log: Path,
    coverage_arguments: tuple[str, ...],
    failures: Mapping[str, FirstFailure],
    basetemp: Path,
    environment: dict[str, str],
    first_elapsed: float,
    first_status: int,
) -> tuple[float, int, tuple[FirstFailure, ...]]:
    """Give every genuinely-`FAILED` node id of `shard` exactly one solo
    (`-n 0`) retry before the shard's verdict is final.

    `failures` maps each failed node id to its first failure, read from the
    main run's report-log before that scratch file is unlinked. The retry
    writes its own `retry_report_log`, so a concurrent shard's retry never
    shares a writer.

    The retry reuses the shard's own storage and environment.

    Returns `(elapsed, status, recovered_first_failures)`. `status` preserves the first failing exit even when every failed node passes
    the diagnostic solo retry. A node that fails again retains its solo cause.
    `recovered_first_failures` is always the recovered subset, in node-id
    order, even when the combined status is still nonzero, so a partial
    recovery is still visible together with why each node failed first.
    """
    label = f"mode=final shard={shard.value}"
    ordered_failed_ids = tuple(sorted(failures))
    typer.echo(
        f"{label} failed={len(ordered_failed_ids)} "
        "action=solo-retrying each once (-n 0, no parallel contention) "
        "before the final verdict",
        err=True,
    )
    retry_basetemp = basetemp.parent / f"{basetemp.name}-flaky-retry"
    _unlink_if_exists(retry_report_log)
    retry_failed = True
    try:
        retry_arguments = _retry_pytest_arguments(
            ordered_failed_ids,
            _retry_coverage_arguments(coverage_arguments),
            retry_basetemp,
            report_log=retry_report_log,
        )
        retry_start = time.perf_counter()
        # Output is captured, unlike `_execute_status`'s inherited
        # stdout/stderr, so an abnormal exit has something to print; a clean or
        # ordinary-failure exit discards it unread, since the report-log is the
        # evidence for those.
        try:
            completed = subprocess.run(
                retry_arguments,
                cwd=REPO_ROOT,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=_time_bound(f"{shard.value}_final_solo_retry"),
            )
            retry_status = completed.returncode
            retry_stdout, retry_stderr = completed.stdout, completed.stderr
        except subprocess.TimeoutExpired as error:
            # A hang here must not propagate as an uncaught exception; it is
            # an abnormal exit like any other.
            retry_status = -1
            retry_stdout = error.stdout or ""
            retry_stderr = error.stderr or ""
        retry_elapsed = time.perf_counter() - retry_start
        retry_failed = retry_status != 0
        if retry_status not in (0, 1):
            # An abnormal retry exit (interrupted, internal error, usage
            # error) means the retry's own report-log cannot be trusted to
            # be complete. Every retried node id is treated as still failed
            # rather than risk crediting one a partial log merely omitted.
            typer.echo(
                f"{label} solo retry exited abnormally "
                f"exit_code={retry_status}; treating all "
                f"{len(ordered_failed_ids)} solo-retried node id(s) as still "
                "failed",
                err=True,
            )
            typer.echo(
                f"{label} solo retry command="
                f"{retry_arguments!r}\n--- stdout ---\n{retry_stdout}\n"
                f"--- stderr ---\n{retry_stderr}",
                err=True,
            )
            for node_id in ordered_failed_ids:
                typer.echo(
                    f"{label} genuine-failure "
                    f"node_id={node_id} kind={failures[node_id].kind.value} "
                    "verdict=failed-in-parallel-run,solo-retry-abnormal-exit",
                    err=True,
                )
            return first_elapsed + retry_elapsed, first_status, ()
        retry = _terminal_report_log_outcomes(retry_report_log, shard)
    finally:
        _settle_report_log(retry_report_log, environment, shard, failed=retry_failed)
    # A recovery is a pass the retry recorded, never the absence of a failure:
    # a node the retry skipped, deselected, did not collect or did not reach
    # stays failed. The retry ran with no xdist grouping, so its own report
    # log never carries an `@group` suffix; compare on the real node id both
    # sides agree on (see `_strip_xdist_group_suffix`).
    retry_passed = frozenset(_strip_xdist_group_suffix(node) for node in retry.passed)
    retry_failed_ids = frozenset(
        _strip_xdist_group_suffix(node) for node in retry.failures
    )
    recovered = tuple(
        failures[node_id]
        for node_id in ordered_failed_ids
        if _strip_xdist_group_suffix(node_id) in retry_passed
    )
    recovered_ids = frozenset(failure.node_id for failure in recovered)
    still_failed_ids = tuple(
        node_id for node_id in ordered_failed_ids if node_id not in recovered_ids
    )
    for failure in recovered:
        typer.echo(
            f"{label} flaky-recovered node_id={failure.node_id} "
            "verdict=failed-in-parallel-run,passed-solo "
            f"{_first_failure_line(failure)}",
            err=True,
        )
    combined_elapsed = first_elapsed + retry_elapsed
    details = "details=receipt:flaky_recovered_first_failures"
    if still_failed_ids:
        for node_id in still_failed_ids:
            solo = (
                "failed-solo"
                if _strip_xdist_group_suffix(node_id) in retry_failed_ids
                else "not-rerun"
            )
            typer.echo(
                f"{label} genuine-failure node_id={node_id} "
                f"kind={failures[node_id].kind.value} "
                f"verdict=failed-in-parallel-run,{solo}",
                err=True,
            )
        typer.echo(
            f"{label} solo retry recovered={len(recovered)} "
            f"still_failed={len(still_failed_ids)} combined_result=failed "
            f"{details}",
            err=True,
        )
        return combined_elapsed, first_status, recovered
    typer.echo(
        f"{label} solo retry recovered={len(recovered)} "
        f"still_failed=0 combined_result=failed-first-attempt {details}",
        err=True,
    )
    return combined_elapsed, first_status, recovered


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The existing runtime seed identity is proved through require_shared_task_environment; missing entries refuse without calling entry or publish.",
)
def _require_integration_task_environment(cache_root: Path) -> None:
    """Prove the explicit preparation, without building an absent runtime."""
    anyio.run(require_shared_task_environment, cache_root)


def _require_prepared_test_inputs(mode: GateMode) -> None:
    """Refuse before even a unit fixture could start a cold production Host."""
    try:
        DashboardReleaseInput(checkout_root=REPO_ROOT).require_current()
        _require_integration_task_environment(
            preparation_root(REPO_ROOT) / "task-environments"
        )
    except (OSError, ValueError, RuntimeError) as error:
        _fail(
            mode,
            "prepared test inputs",
            "explicit preparation is missing or stale",
            str(error),
        )


@contextmanager
@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Only the previously proven prepared cache location is injected into test workers; this context does not create or populate a runtime.",
)
def _prepared_integration_environment(
    environment: dict[str, str],
) -> Iterator[dict[str, str]]:
    """Use the existing seed authority at the explicit preparation location."""
    cache_root = preparation_root(REPO_ROOT) / "task-environments"
    _require_integration_task_environment(cache_root)
    prepared = dict(environment)
    prepared[PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV] = str(cache_root)
    yield prepared


def _execute_integration_shard_pytest(
    shard_spec: GateShard,
    marker_expression: str | None,
    coverage_arguments: tuple[str, ...],
    workers: int,
    basetemp: Path,
    environment: dict[str, str],
    *,
    accept_empty: bool,
) -> tuple[float, int, tuple[FirstFailure, ...], int]:
    """Run the integration shard with its published Task environment.

    Returns `(elapsed, status, recovered_first_failures, terminal_test_count)`.
    `terminal_test_count` is how many node ids the report log settled to a
    pass, fail or skip verdict.
    """
    with _prepared_integration_environment(environment) as prepared:
        return _execute_solo_retry_shard_pytest(
            FinalShard.INTEGRATION,
            shard_spec,
            marker_expression,
            coverage_arguments,
            workers,
            basetemp,
            prepared,
            job=shard_spec.metric,
            accept_empty=accept_empty,
        )


def _finish_shard_pytest(
    shard: FinalShard,
    coverage_arguments: tuple[str, ...],
    failures: Mapping[str, FirstFailure],
    basetemp: Path,
    environment: dict[str, str],
    elapsed: float,
    status: int,
) -> tuple[float, int, tuple[FirstFailure, ...]]:
    """Decide the solo-retry outcome once a shard's status and genuinely-
    failed node id set are settled.

    This is the one place eligibility and the ceiling are judged, for every
    shard.
    """
    if status != 0:
        for node_id in sorted(failures):
            typer.echo(
                f"mode=final shard={shard.value} settled-failure "
                f"node_id={node_id} {_first_failure_line(failures[node_id])}",
                err=True,
            )
    if status != 1 or not failures:
        # Either an exit that is not pytest's ordinary "some tests failed"
        # or a nonzero exit with no recorded FAILED node id -- e.g. a crash
        # that left the report-log incomplete, or a report-log that read
        # back empty. Nothing this mechanism is scoped to retry, and the
        # failing status stands.
        return elapsed, status, ()
    if len(failures) > _FLAKY_SOLO_RETRY_CEILING:
        typer.echo(
            f"mode=final shard={shard.value} failed={len(failures)} "
            f"exceeds solo-retry ceiling={_FLAKY_SOLO_RETRY_CEILING}; "
            "treating as a real regression, no solo retry attempted",
            err=True,
        )
        return elapsed, status, ()
    return _recover_flaky_failures(
        shard,
        _shard_solo_retry_report_log_path(shard),
        coverage_arguments,
        failures,
        basetemp,
        environment,
        elapsed,
        status,
    )


def _execute_shard_pytest(
    shard: FinalShard,
    shard_spec: GateShard,
    marker_expression: str | None,
    coverage_arguments: tuple[str, ...],
    workers: int,
    basetemp: Path,
    environment: dict[str, str],
    *,
    job: str,
    accept_empty: bool,
) -> tuple[float, int, tuple[FirstFailure, ...], int]:
    """Run one final shard using the explicitly prepared Task environment.

    Returns `(elapsed, status, recovered_first_failures, terminal_test_count)`,
    with `terminal_test_count` reported for the integration shard alone.
    """
    if shard is FinalShard.INTEGRATION:
        return _execute_integration_shard_pytest(
            shard_spec,
            marker_expression,
            coverage_arguments,
            workers,
            basetemp,
            environment,
            accept_empty=accept_empty,
        )
    elapsed, status, recovered, _terminal_test_count = _execute_solo_retry_shard_pytest(
        shard,
        shard_spec,
        marker_expression,
        coverage_arguments,
        workers,
        basetemp,
        environment,
        job=job,
    )
    return elapsed, status, recovered, 0


def _execute_solo_retry_shard_pytest(
    shard: FinalShard,
    shard_spec: GateShard,
    marker_expression: str | None,
    coverage_arguments: tuple[str, ...],
    workers: int,
    basetemp: Path,
    environment: dict[str, str],
    *,
    job: str,
    accept_empty: bool = False,
) -> tuple[float, int, tuple[FirstFailure, ...], int]:
    """Run one shard's pytest job, then give every node id that reached a
    genuine `FAILED` verdict exactly one solo retry before the shard's
    pass/fail verdict is final.

    Every shard runs through here; `job` is the name the run is bounded and
    recorded under. Returns `(elapsed, status, recovered_first_failures,
    terminal_test_count)`.
    """
    report_log_path = _shard_report_log_path(shard)
    _unlink_if_exists(report_log_path)
    shard_failed = True
    settled: frozenset[str] | None = None
    try:
        elapsed, status = _execute_status(
            _pytest_arguments(
                shard_spec,
                marker_expression,
                coverage_arguments,
                workers,
                basetemp=basetemp,
                report_log=report_log_path,
            ),
            environment,
            shard=job,
            worker_memory=(shard.value, shard_spec.worker_memory_mb),
            accept_empty=accept_empty,
        )
        shard_failed = status != 0
        outcomes = _terminal_report_log_outcomes(report_log_path, shard)
        settled = outcomes.terminal
        _observe_first_attempt(outcomes)
        if status == 0:
            # Only the integration receipt records how many nodes reached a
            # verdict.
            terminal = len(outcomes.terminal) if shard is FinalShard.INTEGRATION else 0
            return elapsed, status, (), terminal
        terminal_ids, failures = outcomes.terminal, outcomes.failures
        finished_elapsed, finished_status, recovered = _finish_shard_pytest(
            shard,
            coverage_arguments,
            failures,
            basetemp,
            environment,
            elapsed,
            status,
        )
        return finished_elapsed, finished_status, recovered, len(terminal_ids)
    finally:
        if settled is None:
            # Interrupted before its verdicts were read: what it did settle
            # still counts as first-attempt evidence.
            interrupted = _terminal_report_log_outcomes(report_log_path, shard)
            _observe_first_attempt(interrupted)
            settled = interrupted.terminal
        _observe_stage(shard, report_log_path, settled)
        _settle_report_log(report_log_path, environment, shard, failed=shard_failed)


def _run_shard_plan(
    plan: ShardPlan,
    marker_expression: str,
    temporary_root: Path,
    integration_observation: RamVolumeObservation | None = None,
    coverage_dir: Path | None = None,
    coverage_arguments: tuple[str, ...] = ("--no-cov",),
) -> ShardPlanResult:
    """Hold the shared cache from preflight through test process cleanup."""
    with prepared_runtime_cache_lease(REPO_ROOT):
        return _run_shard_plan_held(
            plan,
            marker_expression,
            temporary_root,
            integration_observation,
            coverage_dir,
            coverage_arguments,
        )


def _run_shard_plan_held(
    plan: ShardPlan,
    marker_expression: str,
    temporary_root: Path,
    integration_observation: RamVolumeObservation | None,
    coverage_dir: Path | None,
    coverage_arguments: tuple[str, ...],
) -> ShardPlanResult:
    """Run selected stages in one order, returning evidence only after success."""
    for planned_shard, planned_spec in (
        (FinalShard.UNIT, plan.unit),
        (FinalShard.COMPATIBILITY, plan.compatibility),
        (FinalShard.INTEGRATION, plan.integration),
    ):
        if planned_spec is not None and planned_shard not in _planned_stages:
            _planned_stages[planned_shard] = _StageNodes(paths=planned_spec.paths)
    _write_node_report()
    timings: list[PhaseTiming] = []
    results: list[ShardResult] = []
    resolved_integration_observation = (
        integration_observation
        if integration_observation is not None or plan.integration is None
        else RamVolumeObservation(_RAMDISK_SIZE_MB * 1024 * 1024)
    )
    environment = _temporary_environment(temporary_root)
    if (
        plan.unit is not None
        or plan.compatibility is not None
        or plan.integration is not None
        or plan.collection_roots
    ):
        _require_prepared_test_inputs(plan.mode)
    if plan.static_command:
        elapsed = _execute(
            list(plan.static_command),
            environment,
            shard="static",
            evidence=(
                ShardEvidenceClass.WORLD
                if plan.mode is GateMode.FINAL
                else ShardEvidenceClass.TREE
            ),
        )
        timings.append(PhaseTiming(phase="static", seconds=round(elapsed, 3)))
    if plan.collection_roots or plan.integration is not None or plan.frontend:
        started = time.perf_counter()
        _ensure_builtin_declaration_documents()
        if plan.integration is not None or plan.frontend:
            _build_dashboard_release_input()
        if plan.collection_roots:
            elapsed, status = _collect_only_status(
                plan.collection_roots, temporary_root, environment
            )
            _judge_collection(elapsed, status)
        timings.append(
            PhaseTiming(
                phase="preconditions", seconds=round(time.perf_counter() - started, 3)
            )
        )
    for shard, spec in (
        (FinalShard.UNIT, plan.unit),
        (FinalShard.COMPATIBILITY, plan.compatibility),
        (FinalShard.INTEGRATION, plan.integration),
    ):
        if spec is None:
            continue
        storage = (
            _temporary_root(
                plan.mode,
                _final_scratch_storage(shard),
                resolved_integration_observation,
            )
            if shard is FinalShard.INTEGRATION
            else nullcontext(temporary_root)
        )
        with storage as shard_root:
            measurement, recovered, terminal = _run_final_shard(
                shard,
                spec,
                coverage_dir if coverage_dir is not None else shard_root,
                marker_expression,
                shard_root,
                coverage_arguments,
                accept_empty=(
                    shard is FinalShard.INTEGRATION and plan.accept_empty_integration
                ),
            )
        results.append(
            ShardResult(
                shard=shard,
                measurement=measurement,
                recovered=recovered,
                terminal_test_count=terminal,
            )
        )
        timings.append(
            PhaseTiming(
                phase=shard.value,
                seconds=round(measurement.seconds, 3),
                workers=measurement.workers,
            )
        )
    if plan.frontend:
        elapsed, status = _front_end_suite_status(environment, plan.frontend_selection)
        _judge_front_end_suite(elapsed, status)
        timings.append(PhaseTiming(phase="frontend", seconds=round(elapsed, 3)))
    elif plan.desktop and plan.mode is GateMode.FINAL:
        typer.echo("mode=final-frontend frontend=not-required")
    if plan.desktop:
        timings.append(
            PhaseTiming(
                phase="desktop", seconds=round(_run_desktop_suite(environment), 3)
            )
        )
    return ShardPlanResult(timings=tuple(timings), shards=tuple(results))


def _run_final_shard(
    shard: FinalShard,
    shard_spec: GateShard,
    coverage_dir: Path,
    marker_expression: str,
    temporary_root: Path,
    coverage_arguments: tuple[str, ...] = ("--no-cov",),
    *,
    accept_empty: bool,
) -> tuple[GateMeasurement, tuple[FirstFailure, ...], int]:
    """Run one final shard to completion, raising on failure.

    Returns `(measurement, recovered_first_failures, terminal_test_count)`.
    `terminal_test_count` is the integration shard's alone and 0 for the
    others. A node that failed its solo retry too raises before returning, so
    a caller only receives these values for a shard that passed.
    """
    environment = _shard_environment(coverage_dir, shard.value, temporary_root)
    started = time.perf_counter()
    allocation = allocate_workers(shard_spec, available_memory_mb())
    typer.echo(
        f"mode=final shard={shard.value} workers={allocation.count} "
        f"{allocation.rationale} phase=start"
    )
    asset_report_root: Path | None = None
    if shard is FinalShard.INTEGRATION:
        asset_report_root = temporary_root / "integration-assets"
        asset_report_root.mkdir(parents=True, exist_ok=True)
        environment[INTEGRATION_ASSET_REPORT_ENV] = str(asset_report_root)
    pytest_basetemp = _scoped_pytest_basetemp(temporary_root, shard)
    _test_elapsed, test_status, flaky_recovered_failures, terminal_test_count = (
        _execute_shard_pytest(
            shard,
            shard_spec,
            marker_expression,
            coverage_arguments,
            allocation.count,
            pytest_basetemp,
            environment,
            job=shard.value,
            accept_empty=accept_empty,
        )
    )
    if asset_report_root is not None:
        _report_integration_assets(asset_report_root)
    if test_status != 0:
        raise typer.Exit(code=test_status)
    elapsed = time.perf_counter() - started
    measurement = GateMeasurement(
        metric=shard_spec.metric,
        seconds=elapsed,
        workers=allocation.count,
    )
    typer.echo(
        f"mode=final shard={shard.value} workers={allocation.count} "
        f"{allocation.rationale} "
        f"coverage={str(coverage_arguments != ('--no-cov',)).lower()} elapsed_seconds={elapsed:.3f} "
        f"flaky_recovered={len(flaky_recovered_failures)} result=passed"
    )
    return measurement, flaky_recovered_failures, terminal_test_count


def _front_end_suite_status(
    environment: dict[str, str] | None = None,
    selection: MemberFrontendSelection | None = None,
) -> tuple[float, int]:
    """Run the suite that guards what the release input renders.

    A member selection without whole-suite paths runs only its related tests.

    The build proves the bundle compiles and lints; it renders nothing and
    asserts nothing. These 161 files were running in no gate at all, which is how
    two broken surfaces reached a batch. Run after the release input is current,
    not beside it: a suite run against a bundle that does not build reports
    failures about the wrong thing.
    """
    _require_front_end_dependencies()
    elapsed, status = 0.0, 0
    with _front_end_fixture_output(environment) as fixture_output:
        commands = (
            _front_end_suite_commands(fixture_output)
            if selection is None or selection.whole_suite
            else _front_end_related_commands(selection, fixture_output)
        )
        for command in commands:
            seconds, status = _execute_status(command, environment, shard="frontend")
            elapsed += seconds
            if status != 0:
                break
    return elapsed, status


def _require_front_end_dependencies() -> None:
    """Refuse before the suite reports a missing install as failing sources.

    Against a tree that does not hold what the lockfile pins, these 161 files
    produced 1362 errors in 58 seconds, every one of them naming a source file.
    `NpmInstall` owns what a satisfied install is and what to say about one that
    is not; this gate decides only that a front-end command needs it.
    """
    NpmInstall(checkout_root=REPO_ROOT).require_satisfied()


def _collect_only_status(
    test_roots: tuple[Path, ...],
    temporary_root: Path,
    environment: dict[str, str],
) -> tuple[float, int]:
    with _temporary_directory(
        prefix="perdura-test-gate-collection-",
        dir=os.fspath(temporary_root),
    ) as temp_directory:
        return _execute_status(
            [
                "uv",
                "run",
                "--no-sync",
                "pytest",
                "-o",
                "addopts=",
                "--collect-only",
                "-q",
                "--no-cov",
                "--basetemp",
                temp_directory,
                *(str(path.relative_to(REPO_ROOT)) for path in test_roots),
            ],
            environment,
            shard="collection",
            quiet_stdout=True,
        )


def _ensure_builtin_declaration_documents() -> None:
    """Write digest-keyed Builtin declaration documents for this checkout."""

    write_builtin_declaration_documents()


def _build_dashboard_release_input() -> None:
    """Require the input prepared by the Dashboard's existing identity authority."""
    DashboardReleaseInput(checkout_root=REPO_ROOT).require_current()


def _judge_front_end_suite(elapsed: float, status: int) -> None:
    if status != 0:
        _fail(
            GateMode.FINAL,
            FRONT_END_ROOT,
            "the front-end suite fails",
            f"exit_code={status}, elapsed_seconds={elapsed:.3f}, "
            "expected=every front-end test and the component fixture verification pass",
        )
    typer.echo(f"mode=final front_end_suite_seconds={elapsed:.3f} result=passed")


def _judge_collection(elapsed: float, status: int) -> None:
    """Refuse before any shard runs if a test module cannot even be imported.

    A collection error removes a whole module from the run while pytest still
    reports `N passed`, so the loss is invisible: one broken import once hid 704
    tests behind a summary that read `4200 collected, 108 errors`. Collecting
    first costs seconds and states the breakage before an hour of shards buries
    it in their own output.
    """
    if status != 0:
        _fail(
            GateMode.FINAL,
            "test collection",
            "a test module cannot be imported, so its tests would not run",
            f"exit_code={status}, elapsed_seconds={elapsed:.3f}",
        )
    typer.echo(f"mode=final collection_seconds={elapsed:.3f} result=passed")


@app.command(hidden=True)
def ramdisk_guardian(
    owner_fd: Annotated[int, typer.Option(min=0)],
    ready_fd: Annotated[int, typer.Option(min=0)],
    result_fd: Annotated[int, typer.Option(min=0)],
    size_mb: Annotated[int, typer.Option(min=1)],
) -> None:
    """Own one automatic volume of `size_mb` until the owner pipe closes.

    The volume mounts only when available memory covers `size_mb` plus the
    host reserve (`_planned_ramdisk_size_mb`); a refusal is indistinguishable
    to the caller from any other attach failure. While the volume is held, the
    guardian samples its usage for the peak. When the owner exits or dies, the
    guardian ends every job still registered with it, detaches the exact
    device and reports the peak.
    """
    readable, _, _ = select.select([owner_fd], [], [], 0)
    if readable:
        owner_state = os.read(owner_fd, 1)
        if owner_state == b"":
            os.close(ready_fd)
            os.close(owner_fd)
            os.close(result_fd)
            return
    planned_size_mb = _planned_ramdisk_size_mb(size_mb)
    if planned_size_mb is None:
        typer.echo(
            "[test_gate] location=automatic integration RAM volume; "
            "cause=available memory does not cover the volume and the host reserve; "
            f"context=available_mb={available_memory_mb()}, "
            f"required_mb={size_mb}",
            err=True,
        )
        os.close(ready_fd)
        os.close(owner_fd)
        os.close(result_fd)
        return
    attached = _attach_macos_ramdisk(planned_size_mb)
    if attached is None:
        os.close(ready_fd)
        os.close(owner_fd)
        os.close(result_fd)
        return
    owner = attached
    device, mountpoint = owner.device, owner.mountpoint
    peak_used_bytes = 0
    sampling_complete = False
    try:
        ready = RamdiskReady(
            device=device,
            guardian_pid=os.getpid(),
            mountpoint=mountpoint,
            size_mb=planned_size_mb,
        )
        with os.fdopen(
            ready_fd,
            "w",
            encoding="utf-8",
            closefd=True,
        ) as ready_channel:
            ready_channel.write(ready.model_dump_json() + "\n")
            ready_channel.flush()
        active_jobs, peak_used_bytes = _guardian_wait_loop(owner_fd, mountpoint)
        sampling_complete = True
        _terminate_guardian_jobs(active_jobs)
    finally:
        try:
            _release_macos_ramdisk(owner, force=True)
        except BaseException:
            _report_volume_holders(mountpoint)
            raise
        finally:
            if sampling_complete:
                _write_guardian_volume_result(result_fd, os.getpid(), peak_used_bytes)
            else:
                os.close(result_fd)


@app.command(hidden=True)
def ramdisk_probe(
    size_mb: Annotated[int, typer.Option(min=1)],
) -> None:
    """Expose automatic-volume identity for the abrupt-death behavior test."""
    with _owned_macos_ramdisk(size_mb) as ready:
        if ready is None:
            raise typer.Exit(code=2)
        held_job = subprocess.Popen(
            [sys.executable, "-c", "import signal; signal.pause()"],
            cwd=ready.mountpoint,
            start_new_session=True,
        )
        _register_guardian_job(held_job.pid)
        try:
            probe_payload = ready.model_dump(mode="json")
            probe_payload["owner_pid"] = os.getpid()
            probe_payload["held_job_pid"] = held_job.pid
            typer.echo(json.dumps(probe_payload))
            signal.pause()
        finally:
            _terminate_job_group(held_job)
            _unregister_guardian_job(held_job.pid)


if __name__ == "__main__":
    _public_gate_entrypoint(sys.argv)
