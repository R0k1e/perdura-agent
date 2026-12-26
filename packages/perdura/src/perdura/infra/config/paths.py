"""Local Perdura instance path resolution.

This module is the source of truth for the local user-instance path boundary.
Domain state is owned by MessageLog and is intentionally absent from this
disposable/static path projection.
"""

from __future__ import annotations

import os
from contextvars import ContextVar, Token
from pathlib import Path

from perdura.infra.config.host_environment import INSTANCE_DIR_ENV
from perdura.infra.persistence.instance.store_layout import create_instance_layout
from perdura.primitive.logging import HOST_LOG_RELATIVE_PATH
from pydantic import BaseModel, ConfigDict

DEFAULT_INSTANCE_DIR = "~/.perdura"
DEFAULT_CONFIG_RESOURCE = "config.yml"
DEFAULT_CONFIG_FILENAME = "defaults.yml"
PLUGINS_DIRNAME = "plugins"
_RUNTIME_STATUS_FILENAME = "runtime_status.json"
_HEALTH_REPORT_FILENAME = "health_report.json"
_SECRETS_DIRNAME = "secrets"  # pragma: allowlist secret
KEYRING_INDEX_FILENAME = "keyring_index.json"
_SECRETS_OPERATIONS_FILENAME = "operations.json"  # pragma: allowlist secret
_MCP_OAUTH_DIRNAME = "mcp-oauth"
_MCP_OAUTH_STATE_FILENAME = "state.json"


def instance_config_path(instance_dir: Path) -> Path:
    """Return the sole instance config-file path."""

    return instance_dir / DEFAULT_CONFIG_RESOURCE


def instance_runtime_status_path(instance_dir: Path) -> Path:
    """Return the sole instance runtime-status file path."""

    return instance_dir / _RUNTIME_STATUS_FILENAME


def instance_health_report_path(instance_dir: Path) -> Path:
    """Return the sole instance diagnostic health-report file path."""

    return instance_dir / _HEALTH_REPORT_FILENAME


def instance_backend_log_dir(instance_dir: Path) -> Path:
    """Return the sole instance backend log directory."""

    return instance_dir / HOST_LOG_RELATIVE_PATH.parent


def instance_secrets_dir(instance_dir: Path) -> Path:
    """Return the sole instance secrets directory."""

    return instance_dir / _SECRETS_DIRNAME


def instance_secrets_operations_path(instance_dir: Path) -> Path:
    """Return the retired secret receipts file, which a started Host removes."""

    return instance_dir / _SECRETS_DIRNAME / _SECRETS_OPERATIONS_FILENAME


def instance_mcp_oauth_dir(instance_dir: Path) -> Path:
    """Return the sole instance MCP OAuth directory."""

    return instance_dir / _MCP_OAUTH_DIRNAME


def instance_mcp_oauth_state_path(instance_dir: Path) -> Path:
    """Return the sole instance MCP OAuth token-state ledger path."""

    return instance_mcp_oauth_dir(instance_dir) / _MCP_OAUTH_STATE_FILENAME


def instance_plugins_dir(instance_dir: Path) -> Path:
    """Return the sole instance directory of per-Plugin instance configuration."""

    return instance_dir / PLUGINS_DIRNAME


def default_base_config_path() -> Path:
    """Return the package-owned default config resource."""
    return Path(__file__).resolve().parents[2] / DEFAULT_CONFIG_FILENAME


class PerduraPaths(BaseModel):
    """Filesystem locations for a local Perdura instance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    repo_root: Path
    instance_dir: Path
    config_path: Path
    runtime_status_path: Path


class InstanceSelection(BaseModel):
    """One immutable CLI selection of the local Instance boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    paths: PerduraPaths
    explicit: bool


_ACTIVE_INSTANCE_SELECTION: ContextVar[InstanceSelection | None] = ContextVar(
    "perdura_active_instance_selection",
    default=None,
)


def bind_instance_selection(
    selection: InstanceSelection,
) -> Token[InstanceSelection | None]:
    """Bind one selection for the duration of CLI command dispatch."""
    return _ACTIVE_INSTANCE_SELECTION.set(selection)


def reset_instance_selection(token: Token[InstanceSelection | None]) -> None:
    _ACTIVE_INSTANCE_SELECTION.reset(token)


def current_instance_selection() -> InstanceSelection | None:
    return _ACTIVE_INSTANCE_SELECTION.get()


def build_instance_paths(
    *,
    repo_root: Path,
    instance_dir: Path,
) -> PerduraPaths:
    """Build path projections for an explicit runtime instance directory."""
    resolved_repo_root = repo_root.resolve()
    resolved_instance_dir = instance_dir.expanduser().absolute()
    return PerduraPaths(
        repo_root=resolved_repo_root,
        instance_dir=resolved_instance_dir,
        config_path=instance_config_path(resolved_instance_dir),
        runtime_status_path=instance_runtime_status_path(resolved_instance_dir),
    )


def resolve_instance_selection(
    *,
    explicit_instance: Path | None,
    invocation_dir: Path | None = None,
) -> InstanceSelection:
    """Resolve the CLI Instance root once before command dispatch."""
    resolved_invocation_dir = (invocation_dir or Path.cwd()).resolve()
    configured_instance = explicit_instance
    if configured_instance is None:
        configured_instance = Path(
            os.environ.get(INSTANCE_DIR_ENV, DEFAULT_INSTANCE_DIR)
        )
    expanded_instance = configured_instance.expanduser()
    selected_instance = expanded_instance
    if not expanded_instance.is_absolute():
        selected_instance = resolved_invocation_dir / expanded_instance
    return InstanceSelection(
        paths=build_instance_paths(
            repo_root=resolved_invocation_dir,
            instance_dir=selected_instance,
        ),
        explicit=explicit_instance is not None,
    )


def resolve_perdura_paths(repo_root: Path | None = None) -> PerduraPaths:
    """Resolve repo defaults and local user-instance paths."""
    active_selection = current_instance_selection()
    if repo_root is None and active_selection is not None:
        return active_selection.paths
    return resolve_instance_selection(
        explicit_instance=None,
        invocation_dir=repo_root,
    ).paths


def ensure_instance_dir(paths: PerduraPaths | None = None) -> PerduraPaths:
    """Create the local Instance and its fixed directories if needed."""
    resolved_paths = paths or resolve_perdura_paths()
    create_instance_layout(resolved_paths.instance_dir)
    return resolved_paths
