"""The one authority for the environment a Perdura-launched process receives.

Every process Perdura starts on behalf of a Task -- the sandboxed Python kernel
and every Shell child -- gets its environment from one composition here. The
Host process environment is read once, at startup, into an immutable snapshot;
composition is a pure function of that snapshot plus the layers a Job, a Task,
an invocation and the runtime contribute. Nothing here writes to the Host
process environment, so the model, Provider and Dashboard clients keep the
environment the Host was launched with.

Three name classes exist and one classifier decides which a name belongs to.
Host-only control names describe the Host instance and never reach a child.
Runtime-owned names carry process identity, the sandbox handshake and the
network gateway route; only the runtime writes them, and caller data naming one
fails before spawn rather than being silently dropped. Everything else is
ordinary caller data, including the TLS trust variables, which are composable
process inputs validated against the child's own filesystem.
"""

from __future__ import annotations

import fnmatch
import os
from collections.abc import Mapping
from enum import StrEnum, unique
from pathlib import Path

from perdura.primitive.logging import PERDURA_LOG_LEVEL_ENV
from pydantic import BaseModel, ConfigDict, model_validator

PERDURA_ENV_PREFIX = "PERDURA_"

INSTANCE_DIR_ENV = "PERDURA_INSTANCE_DIR"

PERDURA_DASHBOARD_URL_ENV = "PERDURA_DASHBOARD_URL"
PERDURA_DASHBOARD_PORT_ENV = "PERDURA_DASHBOARD_PORT"
PERDURA_DASHBOARD_ACCESS_SCOPE_ENV = "PERDURA_DASHBOARD_ACCESS_SCOPE"
PERDURA_DASHBOARD_REMOTE_HOST_ENV = "PERDURA_DASHBOARD_REMOTE_HOST"

PERDURA_LOOP_WATCHDOG_STALL_SECONDS_ENV = "PERDURA_LOOP_WATCHDOG_STALL_SECONDS"

PERDURA_ZMQ_CMD_ADDR_ENV = "PERDURA_ZMQ_CMD_ADDR"
PERDURA_ZMQ_EVT_ADDR_ENV = "PERDURA_ZMQ_EVT_ADDR"
PERDURA_PATCH_CONFIG_PATH_ENV = "PERDURA_PATCH_CONFIG_PATH"
PERDURA_RUNTIME_IDENTITY_ENV = "PERDURA_RUNTIME_IDENTITY"
PERDURA_BLOB_NAMESPACE_ENV = "PERDURA_BLOB_NAMESPACE"
PERDURA_BOOT_REQUESTED_AT_NS_ENV = "PERDURA_BOOT_REQUESTED_AT_NS"
PERDURA_EGRESS_TOKEN_ENV = "_".join(("PERDURA", "EGRESS", "TOKEN"))

SANDBOX_TEMPORARY_DIRECTORY = str(Path(os.sep) / "tmp")

# Names that describe the Host instance itself. A child that inherited one
# would report another process's identity or port as its own.
HOST_ONLY_ENVIRONMENT_NAMES: frozenset[str] = frozenset(
    {
        INSTANCE_DIR_ENV,
        PERDURA_DASHBOARD_URL_ENV,
        PERDURA_DASHBOARD_PORT_ENV,
        PERDURA_DASHBOARD_ACCESS_SCOPE_ENV,
        PERDURA_DASHBOARD_REMOTE_HOST_ENV,
        PERDURA_LOOP_WATCHDOG_STALL_SECONDS_ENV,
    }
)

# Process identity, the sandbox handshake, the resolved log level and the
# network gateway route. Every one of these is a value the runtime computes for
# the exact process it is about to start.
PROXY_ENVIRONMENT_NAMES: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

RUNTIME_OWNED_ENVIRONMENT_NAMES: frozenset[str] = frozenset(
    {
        PERDURA_ZMQ_CMD_ADDR_ENV,
        PERDURA_ZMQ_EVT_ADDR_ENV,
        PERDURA_PATCH_CONFIG_PATH_ENV,
        PERDURA_RUNTIME_IDENTITY_ENV,
        PERDURA_BLOB_NAMESPACE_ENV,
        PERDURA_BOOT_REQUESTED_AT_NS_ENV,
        PERDURA_EGRESS_TOKEN_ENV,
        PERDURA_LOG_LEVEL_ENV,
        *PROXY_ENVIRONMENT_NAMES,
    }
)

# TLS trust is process input, not Perdura configuration. These names are passed to
# a child unchanged and validated against the child's own filesystem; the Host
# trust environment is never rewritten and no gateway CA is ever created. The
# OpenSSL pair is named on its own because it is the only part of this
# vocabulary a connection opened Host-side on a Task's behalf can consume; the
# rest belong to requests, curl, rustls, node and git, and mean something only
# to the child that reads them.
OPENSSL_CERTIFICATE_FILE_ENV_NAME = "SSL_CERT_FILE"
OUTBOUND_TLS_FILE_ENV_NAMES: tuple[str, ...] = (
    OPENSSL_CERTIFICATE_FILE_ENV_NAME,
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "RUSTLS_ROOT_CERTS_FILE",
    "NODE_EXTRA_CA_CERTS",
    "GIT_SSL_CAINFO",
)
OUTBOUND_TLS_DIRECTORY_ENV_NAME = "SSL_CERT_DIR"
OUTBOUND_TLS_ENV_NAMES: tuple[str, ...] = (
    *OUTBOUND_TLS_FILE_ENV_NAMES,
    OUTBOUND_TLS_DIRECTORY_ENV_NAME,
)

# What a Task process inherits from the Host environment: the identity, locale,
# time zone and temporary storage a process needs to run at all, and the TLS
# trust anchors a connection through a TLS-inspecting network needs. Nothing
# else is inherited, because whether a value is a secret cannot be told from
# its name: an operator includes a name or sets a value, and a secret is bound
# to the Task. A proxy name is runtime-owned and needs no inheritance.
CORE_ENVIRONMENT_NAMES: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "TZ",
        "USER",
        "LOGNAME",
        *OUTBOUND_TLS_ENV_NAMES,
    }
)
# Every locale category (`LC_CTYPE`, `LC_MESSAGES`, ...) is inherited with them.
CORE_ENVIRONMENT_NAME_PREFIXES: tuple[str, ...] = ("LC_",)


def is_core_environment_name(name: str) -> bool:
    """Whether a Task process inherits one Host name by default."""

    return name in CORE_ENVIRONMENT_NAMES or name.startswith(
        CORE_ENVIRONMENT_NAME_PREFIXES
    )


class EnvironmentBoundaryError(ValueError):
    """One caller-supplied environment name the runtime alone may write."""


@unique
class EnvironmentNameOwner(StrEnum):
    """Who may supply one environment name to a Perdura-launched process."""

    HOST_ONLY = "host_only"
    RUNTIME_OWNED = "runtime_owned"
    CALLER = "caller"


@unique
class EnvironmentInheritance(StrEnum):
    """How much of the startup Host snapshot a Task process starts from.

    ``CORE`` is the declared allowlist, ``CORE_ENVIRONMENT_NAMES`` and the
    ``LC_*`` names; ``NONE`` inherits nothing. Whichever is chosen, an include
    filter adds a named Host variable and ``set`` states a value.
    """

    CORE = "core"
    NONE = "none"


@unique
class EnvironmentFilterAction(StrEnum):
    """What one glob does to the names it matches."""

    INCLUDE = "include"
    EXCLUDE = "exclude"


@unique
class HostFilesystemMode(StrEnum):
    """How much of the Host filesystem a Task process may read.

    ``PLATFORM_MAXIMUM`` is a request rather than a shape: it asks for the
    strongest profile the resolved process boundary can actually prove, and is
    resolved to one of the other two before any process is built.
    ``READ_ONLY`` is a demand, so a platform that cannot prove the
    copy-on-write Host home it implies refuses instead of degrading.
    """

    READ_ONLY = "read_only"
    RUNTIME_MINIMAL = "runtime_minimal"
    PLATFORM_MAXIMUM = "platform_maximum"


class EnvironmentFilter(BaseModel):
    """One case-insensitive glob and the admission it decides."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pattern: str
    action: EnvironmentFilterAction

    def matches(self, name: str) -> bool:
        return fnmatch.fnmatchcase(name.upper(), self.pattern.upper())


class EnvironmentValue(BaseModel):
    """One environment name bound to one exact value."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    value: str


class HostExecutionPolicy(BaseModel):
    """The restart-required policy for executing Host commands from a Task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    inherit: EnvironmentInheritance = EnvironmentInheritance.CORE
    filters: tuple[EnvironmentFilter, ...] = ()
    set: tuple[EnvironmentValue, ...] = ()
    host_filesystem: HostFilesystemMode = HostFilesystemMode.PLATFORM_MAXIMUM

    @model_validator(mode="after")
    def _reject_ambiguous_declarations(self) -> HostExecutionPolicy:
        _require_unique_case_insensitive(
            tuple(value.name for value in self.set),
            location="HostExecutionPolicy.set",
            subject="name",
        )
        _require_unique_case_insensitive(
            tuple(item.pattern for item in self.filters),
            location="HostExecutionPolicy.filters",
            subject="pattern",
        )
        return self


class HostExecutionSnapshot(BaseModel):
    """The Host process environment exactly as it was at startup.

    ``executable_directories`` are the Host directories whose executables the
    Host resolved at startup and guarantees to every Task shell process: they
    come first on a shell's PATH whatever the inheritance policy selects, and
    they are sandbox read roots.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    values: tuple[EnvironmentValue, ...] = ()
    executable_directories: tuple[str, ...] = ()

    def mapping(self) -> dict[str, str]:
        return {value.name: value.value for value in self.values}


def _require_unique_case_insensitive(
    values: tuple[str, ...],
    *,
    location: str,
    subject: str,
) -> None:
    seen: dict[str, str] = {}
    for value in values:
        folded = value.upper()
        first = seen.get(folded)
        if first is not None:
            raise ValueError(
                f"process_environment.py:{location}: duplicate case-insensitive "
                f"{subject}; first={first!r} repeated={value!r} "
                f"declared={values!r}"
            )
        seen[folded] = value


def classify_environment_name(name: str) -> EnvironmentNameOwner:
    """Return who owns one environment name at the Task process boundary."""

    if name in HOST_ONLY_ENVIRONMENT_NAMES:
        return EnvironmentNameOwner.HOST_ONLY
    if name in RUNTIME_OWNED_ENVIRONMENT_NAMES:
        return EnvironmentNameOwner.RUNTIME_OWNED
    return EnvironmentNameOwner.CALLER


def capture_host_execution_snapshot(
    environment: Mapping[str, str],
) -> HostExecutionSnapshot:
    """Freeze the Host process environment once, at startup."""

    return HostExecutionSnapshot(
        values=tuple(
            EnvironmentValue(name=name, value=environment[name])
            for name in sorted(environment)
        )
    )


def require_caller_environment_names(
    environment: Mapping[str, str],
    *,
    source: str,
) -> None:
    """Fail before spawn when caller data names a reserved environment name."""

    refused = tuple(
        sorted(
            name
            for name in environment
            if classify_environment_name(name) is not EnvironmentNameOwner.CALLER
        )
    )
    if not refused:
        return
    raise EnvironmentBoundaryError(
        "process_environment.py:require_caller_environment_names: "
        f"{source} may not set a runtime-owned or Host-only environment name; "
        f"refused={refused!r} source={source!r} "
        f"supplied={tuple(sorted(environment))!r}"
    )


def require_valid_trust_inputs(environment: Mapping[str, str]) -> None:
    """Fail before spawn when a TLS trust input is not what its name promises."""

    for name in OUTBOUND_TLS_FILE_ENV_NAMES:
        value = environment.get(name, "").strip()
        if value and not Path(value).is_file():
            raise EnvironmentBoundaryError(
                "process_environment.py:require_valid_trust_inputs: "
                f"{name} must name a readable file; path={value!r} "
                f"exists={Path(value).exists()!r} "
                f"is_directory={Path(value).is_dir()!r}"
            )
    directory = environment.get(OUTBOUND_TLS_DIRECTORY_ENV_NAME, "").strip()
    if directory and not Path(directory).is_dir():
        raise EnvironmentBoundaryError(
            "process_environment.py:require_valid_trust_inputs: "
            f"{OUTBOUND_TLS_DIRECTORY_ENV_NAME} must name a readable directory; "
            f"path={directory!r} exists={Path(directory).exists()!r} "
            f"is_file={Path(directory).is_file()!r}"
        )


def select_inherited_environment(
    snapshot: HostExecutionSnapshot,
    policy: HostExecutionPolicy,
) -> dict[str, str]:
    """Apply one policy to the startup snapshot, without any overlay."""

    host = snapshot.mapping()
    inherited = {
        name: value
        for name, value in host.items()
        if policy.inherit is EnvironmentInheritance.CORE
        and is_core_environment_name(name)
    }
    excludes = tuple(
        item
        for item in policy.filters
        if item.action is EnvironmentFilterAction.EXCLUDE
    )
    includes = tuple(
        item
        for item in policy.filters
        if item.action is EnvironmentFilterAction.INCLUDE
    )
    selected = {
        name: value
        for name, value in inherited.items()
        if not any(item.matches(name) for item in excludes)
    }
    for name, value in host.items():
        if any(item.matches(name) for item in includes):
            selected[name] = value
    for declared in policy.set:
        selected[declared.name] = declared.value
    return {
        name: value
        for name, value in selected.items()
        if classify_environment_name(name) is EnvironmentNameOwner.CALLER
    }


def compose_task_process_environment(
    *,
    snapshot: HostExecutionSnapshot,
    policy: HostExecutionPolicy,
    runtime: Mapping[str, str | None],
    job_dotenv: Mapping[str, str] | None = None,
    task_dotenv: Mapping[str, str] | None = None,
    invocation: Mapping[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
    guarantee_executables: bool = False,
) -> dict[str, str]:
    """Compose the exact environment one Task process is spawned with.

    Precedence is the total order the Host execution decision states: the
    startup snapshot selected by ``policy``, then the Job ``.env``, the Task
    ``.env``, the invocation environment, the resolved secrets, and finally the
    runtime's own identity and gateway values. Caller layers may not name a
    reserved environment name, and the composed trust inputs must already be
    what their names promise; both fail here, before any process is spawned.
    A shell process (``guarantee_executables``) then gets the snapshot's
    ``executable_directories`` first on PATH, ahead of whatever PATH the layers
    left, or ahead of the platform default path when they left none.
    """

    composed = select_inherited_environment(snapshot, policy)
    for source, layer in (
        ("job .env", job_dotenv),
        ("task .env", task_dotenv),
        ("invocation env", invocation),
        ("env_secrets", secrets),
    ):
        if not layer:
            continue
        require_caller_environment_names(layer, source=source)
        composed.update(layer)
    for name, value in runtime.items():
        if value is None:
            composed.pop(name, None)
            continue
        composed[name] = value
    if guarantee_executables and snapshot.executable_directories:
        composed["PATH"] = os.pathsep.join(
            (
                *snapshot.executable_directories,
                composed.get("PATH") or os.defpath,
            )
        )
    require_valid_trust_inputs(composed)
    return composed


__all__ = [
    "CORE_ENVIRONMENT_NAMES",
    "CORE_ENVIRONMENT_NAME_PREFIXES",
    "HOST_ONLY_ENVIRONMENT_NAMES",
    "INSTANCE_DIR_ENV",
    "OPENSSL_CERTIFICATE_FILE_ENV_NAME",
    "OUTBOUND_TLS_DIRECTORY_ENV_NAME",
    "OUTBOUND_TLS_ENV_NAMES",
    "OUTBOUND_TLS_FILE_ENV_NAMES",
    "PERDURA_BLOB_NAMESPACE_ENV",
    "PERDURA_BOOT_REQUESTED_AT_NS_ENV",
    "PERDURA_DASHBOARD_ACCESS_SCOPE_ENV",
    "PERDURA_DASHBOARD_PORT_ENV",
    "PERDURA_DASHBOARD_REMOTE_HOST_ENV",
    "PERDURA_DASHBOARD_URL_ENV",
    "PERDURA_EGRESS_TOKEN_ENV",
    "PERDURA_ENV_PREFIX",
    "PERDURA_LOOP_WATCHDOG_STALL_SECONDS_ENV",
    "PERDURA_PATCH_CONFIG_PATH_ENV",
    "PERDURA_RUNTIME_IDENTITY_ENV",
    "PERDURA_ZMQ_CMD_ADDR_ENV",
    "PERDURA_ZMQ_EVT_ADDR_ENV",
    "PROXY_ENVIRONMENT_NAMES",
    "RUNTIME_OWNED_ENVIRONMENT_NAMES",
    "SANDBOX_TEMPORARY_DIRECTORY",
    "EnvironmentBoundaryError",
    "EnvironmentFilter",
    "EnvironmentFilterAction",
    "EnvironmentInheritance",
    "EnvironmentNameOwner",
    "EnvironmentValue",
    "HostExecutionPolicy",
    "HostExecutionSnapshot",
    "HostFilesystemMode",
    "capture_host_execution_snapshot",
    "classify_environment_name",
    "compose_task_process_environment",
    "is_core_environment_name",
    "require_caller_environment_names",
    "require_valid_trust_inputs",
    "select_inherited_environment",
]
