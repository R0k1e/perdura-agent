"""What this Host process inherited, reported as evidence.

Perdura's own host process inherits whatever launched it, and that inherited
environment simultaneously selects the instance, carries the process-tree log
level, and hands the operating system its outbound TLS trust anchor. This
module names every variable Perdura itself consults, together with the boundary
that owns it, so an inherited value is evidence rather than a surprise.

The vocabulary itself -- which names exist, who owns each one, and how a Task
process environment is composed -- lives in
``perdura.abi.execution.process_environment``, because the kernel, this package
and the Shell Plugin all decide against the same classifier. This module adds
only the reporting layer and the one selection that is not a Task process
environment at all: what ``uv`` receives when it seeds a Task venv on the Host.

The declaration answers questions rather than admitting or refusing an
environment. It reports which declared names arrived, which `PERDURA_`-prefixed
names this build does not declare, and whether the operating system's own TLS
trust variables were set. Those TLS variables stay honoured, because they
configure the whole process and a private-CA deployment depends on them; they
are never read as Perdura configuration.

Startup does not refuse an undeclared `PERDURA_` name. The prefix is a
repository-wide namespace rather than this contract's private one: CI report
paths, secret-catalog keys, and test probes all use it without ever reaching
this module. Reporting a name such as a misspelled `PERDURA_INSTANCE_DIRECTORY`
makes the mistake visible in the startup log and the diagnostics bundle without
breaking a deployment whose environment legitimately carries other names.

An environment variable becomes Perdura configuration only where an operator names
it explicitly at a boundary that converts it immediately, such as
`perdura provider set --api-key-env`. Nothing here resolves a credential.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Collection, Mapping
from enum import StrEnum
from pathlib import Path

from perdura.abi.execution.process_environment import (
    CORE_ENVIRONMENT_NAMES,
    INSTANCE_DIR_ENV,
    OUTBOUND_TLS_ENV_NAMES,
    PERDURA_BLOB_NAMESPACE_ENV,
    PERDURA_BOOT_REQUESTED_AT_NS_ENV,
    PERDURA_DASHBOARD_PORT_ENV,
    PERDURA_ENV_PREFIX,
    PERDURA_LOOP_WATCHDOG_STALL_SECONDS_ENV,
    PERDURA_PATCH_CONFIG_PATH_ENV,
    PERDURA_RUNTIME_IDENTITY_ENV,
    PERDURA_ZMQ_CMD_ADDR_ENV,
    PERDURA_ZMQ_EVT_ADDR_ENV,
    PROXY_ENVIRONMENT_NAMES,
    HostExecutionSnapshot,
)
from perdura.primitive.logging import PERDURA_LOG_LEVEL_ENV
from perdura.primitive.sdk_environment import (
    CUSTOM_TIKTOKEN_CACHE_DIR_ENV,
    LITELLM_MODE_ENV,
    LOCAL_MODEL_COST_MAP_ENV,
    TIKTOKEN_CACHE_DIR_ENV,
)
from pydantic import BaseModel, ConfigDict

COVERAGE_PROCESS_START_ENV = "COVERAGE_PROCESS_START"
COVERAGE_FILE_ENV = "COVERAGE_FILE"

# What `uv` needs to resolve and fetch packages when seeding a Task environment:
# where to find itself, how to reach an index, and which trust anchors to use.
# This is not a Task process environment and no Host execution policy selects
# it: the seed runs on the Host, outside any sandbox, before the Task exists,
# and its contents are decided by uv's own command contract. Deliberately absent
# are `UV_PROJECT_ENVIRONMENT` and `UV_NO_SYNC`, which name a different
# environment and would defeat the seed, and `UV_CACHE_DIR` and
# `XDG_CACHE_HOME`, because the cache is the build's own and is assigned, never
# inherited (`SharedTaskEnvironmentCache.uv_cache`).
TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "UV_DEFAULT_INDEX",
        "UV_HTTP_TIMEOUT",
        "UV_INDEX_URL",
        "UV_NATIVE_TLS",
        "UV_PYTHON_INSTALL_DIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        # The trust anchors uv itself honours -- deliberately not every
        # composable child trust name, because a Node or Git bundle would be
        # inert in a package resolver.
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMROOT",
        "USERPROFILE",
    }
)

PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV = (
    "PERDURA_TASK_ENVIRONMENT_PERDURA_BUILD_PROFILE"
)

# Relocates the shared Task-environment cache root away from its derived
# location under the instance root. The value must name a directory on the same
# filesystem as the Job roots it serves: an entry and the Task generations
# cloned from it cannot share extents across a device boundary, and the
# cross-device answer is a full physical copy of a whole Python environment.
PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV = "PERDURA_TASK_ENVIRONMENT_CACHE_DIR"


class HostEnvironmentBoundary(StrEnum):
    """The boundary that owns one environment variable's meaning."""

    INSTANCE_SELECTION = "instance_selection"
    PROCESS_LOGGING = "process_logging"
    DASHBOARD_TRANSPORT = "dashboard_transport"
    DIAGNOSTICS = "diagnostics"
    SANDBOX_HANDSHAKE = "sandbox_handshake"
    SANDBOX_FORWARDED = "sandbox_forwarded"
    TASK_ENVIRONMENT_SEED = "task_environment_seed"
    SDK_BOOTSTRAP = "sdk_bootstrap"


class HostEnvironmentVariable(BaseModel):
    """One declared variable, its owning boundary, and what it decides."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    boundary: HostEnvironmentBoundary
    purpose: str


def _forwarded(name: str) -> HostEnvironmentVariable:
    return HostEnvironmentVariable(
        name=name,
        boundary=HostEnvironmentBoundary.SANDBOX_FORWARDED,
        purpose="Inherited by a Task process when the Host execution policy selects it.",
    )


HOST_ENVIRONMENT_CONTRACT: tuple[HostEnvironmentVariable, ...] = (
    *(
        HostEnvironmentVariable(
            name=name,
            boundary=HostEnvironmentBoundary.SDK_BOOTSTRAP,
            purpose="Fixed once during Host bootstrap before SDK implementation imports.",
        )
        for name in (
            LOCAL_MODEL_COST_MAP_ENV,
            LITELLM_MODE_ENV,
            TIKTOKEN_CACHE_DIR_ENV,
            CUSTOM_TIKTOKEN_CACHE_DIR_ENV,
        )
    ),
    HostEnvironmentVariable(
        name=INSTANCE_DIR_ENV,
        boundary=HostEnvironmentBoundary.INSTANCE_SELECTION,
        purpose="Selects the local instance directory when no path is supplied.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_LOG_LEVEL_ENV,
        boundary=HostEnvironmentBoundary.PROCESS_LOGGING,
        purpose="The resolved log level every process in the tree adopts.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_DASHBOARD_PORT_ENV,
        boundary=HostEnvironmentBoundary.DASHBOARD_TRANSPORT,
        purpose="The Host's listener port when none is supplied: `perdura start` without --port and the programmatic Host bootstrap.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_LOOP_WATCHDOG_STALL_SECONDS_ENV,
        boundary=HostEnvironmentBoundary.DIAGNOSTICS,
        purpose="Seconds of event-loop stall before the watchdog reports.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_ZMQ_CMD_ADDR_ENV,
        boundary=HostEnvironmentBoundary.SANDBOX_HANDSHAKE,
        purpose="Command socket address the Host hands its sandbox child.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_ZMQ_EVT_ADDR_ENV,
        boundary=HostEnvironmentBoundary.SANDBOX_HANDSHAKE,
        purpose="Event socket address the Host hands its sandbox child.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_PATCH_CONFIG_PATH_ENV,
        boundary=HostEnvironmentBoundary.SANDBOX_HANDSHAKE,
        purpose="Path to the generated sandbox patch configuration file.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_RUNTIME_IDENTITY_ENV,
        boundary=HostEnvironmentBoundary.SANDBOX_HANDSHAKE,
        purpose="Ephemeral sandbox routing identity, distinct from its Context and Run.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_BLOB_NAMESPACE_ENV,
        boundary=HostEnvironmentBoundary.SANDBOX_HANDSHAKE,
        purpose="Private shared-memory transfer namespace for one sandbox peer.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV,
        boundary=HostEnvironmentBoundary.TASK_ENVIRONMENT_SEED,
        purpose="Internal perdura build profile selected by the source Task seed.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_BOOT_REQUESTED_AT_NS_ENV,
        boundary=HostEnvironmentBoundary.SANDBOX_HANDSHAKE,
        purpose="Host clock reading at spawn, used for boot latency accounting.",
    ),
    HostEnvironmentVariable(
        name=COVERAGE_PROCESS_START_ENV,
        boundary=HostEnvironmentBoundary.SANDBOX_FORWARDED,
        purpose="Coverage configuration path forwarded to the sandbox child.",
    ),
    HostEnvironmentVariable(
        name=COVERAGE_FILE_ENV,
        boundary=HostEnvironmentBoundary.SANDBOX_FORWARDED,
        purpose="Coverage data file forwarded to the sandbox child.",
    ),
    HostEnvironmentVariable(
        name=PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV,
        boundary=HostEnvironmentBoundary.TASK_ENVIRONMENT_SEED,
        purpose=(
            "Relocates the shared Task-environment cache root; must name a "
            "directory on the same filesystem as the Job roots it serves."
        ),
    ),
    *(_forwarded(name) for name in sorted(CORE_ENVIRONMENT_NAMES)),
    *(
        HostEnvironmentVariable(
            name=name,
            boundary=HostEnvironmentBoundary.TASK_ENVIRONMENT_SEED,
            purpose=(
                "Passed to uv when seeding a Task environment and, for standard "
                "proxy names, available to startup Task egress route resolution."
                if name in PROXY_ENVIRONMENT_NAMES
                else "Passed to uv when seeding a Task environment."
            ),
        )
        for name in sorted(TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST - CORE_ENVIRONMENT_NAMES)
    ),
)


class ObservedTlsTrustOverride(BaseModel):
    """One operating-system TLS trust variable the host process inherited."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    path: str


class HostEnvironmentObservation(BaseModel):
    """What the host process actually inherited, as evidence.

    ``undeclared_perdura_names`` is a report, not a verdict: a name here may be a
    misspelling of a declared one, or may belong to another user of the
    repository-wide prefix.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    declared_present: tuple[HostEnvironmentVariable, ...] = ()
    undeclared_perdura_names: tuple[str, ...] = ()
    outbound_tls_overrides: tuple[ObservedTlsTrustOverride, ...] = ()


def bounded_child_environment(
    allowlist: Collection[str],
    **assigned: str,
) -> dict[str, str]:
    """Take only the named variables from this host, and state everything else.

    Applying an allowlist is one operation, and it was written three times: the
    sandbox boundary, the Task-environment seed, and the tests that launch their
    own children. Three copies of a rule are three chances for a launch to be
    written without it -- which is what happened to the four launches in
    `task_environment`, one of them the probe that decides whether a Task venv
    is sealed. Inheriting the host there let the host's `PYTHONPATH` answer the
    question the probe was asked.

    A name the host does not set stays unset in the child; that is what an
    allowlist means, as distinct from a default. Keyword arguments assign values
    the caller chose and win over anything forwarded, because a caller naming a
    variable means the value it built rather than the operator's.
    """
    forwarded = {
        name: os.environ[name] for name in sorted(allowlist) if name in os.environ
    }
    return {**forwarded, **assigned}


def declared_environment_names() -> frozenset[str]:
    """Return every environment name this contract declares."""

    return frozenset(variable.name for variable in HOST_ENVIRONMENT_CONTRACT)


def declared_perdura_environment_names() -> frozenset[str]:
    """Return the declared names Perdura owns by prefix."""

    return frozenset(
        name
        for name in declared_environment_names()
        if name.startswith(PERDURA_ENV_PREFIX)
    )


def observe_host_environment(
    environment: Mapping[str, str],
) -> HostEnvironmentObservation:
    """Record what the host process inherited, without admitting or refusing it."""

    owned = declared_perdura_environment_names()
    return HostEnvironmentObservation(
        undeclared_perdura_names=tuple(
            sorted(
                name
                for name in environment
                if name.startswith(PERDURA_ENV_PREFIX) and name not in owned
            )
        ),
        declared_present=tuple(
            variable
            for variable in HOST_ENVIRONMENT_CONTRACT
            if variable.name in environment
        ),
        outbound_tls_overrides=tuple(
            ObservedTlsTrustOverride(name=name, path=value)
            for name in OUTBOUND_TLS_ENV_NAMES
            if (value := environment.get(name, "").strip())
        ),
    )


class HostUvUnavailableError(RuntimeError):
    """The Host cannot start: no uv resolves on its startup PATH."""


def guarantee_host_uv(snapshot: HostExecutionSnapshot) -> HostExecutionSnapshot:
    """Resolve the one uv this Host runs, or refuse to start without it.

    Task environment seeding and Shell sessions run uv by name through this
    same PATH, and every Task shell process is guaranteed to find it: its
    directory (and, for a symlinked uv, the directory it resolves to) becomes
    one of the snapshot's ``executable_directories``. Which project or
    environment uv then selects is uv's own behavior.
    """

    search_path = snapshot.mapping().get("PATH", "")
    resolved = shutil.which("uv", path=search_path)
    if resolved is None:
        raise HostUvUnavailableError(
            "host_environment.py:guarantee_host_uv: uv is not on the Host PATH; "
            "Task environments and Shell sessions need it; install uv or put it "
            f"on PATH; searched PATH={search_path!r}"
        )
    named_directory = str(Path(resolved).absolute().parent)
    real_directory = str(Path(resolved).resolve().parent)
    directories = tuple(dict.fromkeys((named_directory, real_directory)))
    return snapshot.model_copy(update={"executable_directories": directories})


__all__ = [
    "COVERAGE_FILE_ENV",
    "COVERAGE_PROCESS_START_ENV",
    "HOST_ENVIRONMENT_CONTRACT",
    "PERDURA_TASK_ENVIRONMENT_BUILD_PROFILE_ENV",
    "PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV",
    "TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST",
    "HostEnvironmentBoundary",
    "HostEnvironmentObservation",
    "HostEnvironmentVariable",
    "HostUvUnavailableError",
    "ObservedTlsTrustOverride",
    "declared_environment_names",
    "declared_perdura_environment_names",
    "guarantee_host_uv",
    "observe_host_environment",
]
