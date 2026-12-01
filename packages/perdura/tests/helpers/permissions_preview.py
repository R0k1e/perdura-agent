"""Start test Hosts on the sandbox and approval pair.

Preview and off both became on-request. That pair is also the host default
(workspace-write, on-request), so a test marked `host_default_permissions`
runs the same pair as every other harness Host. The marker stays so existing
marks still parse. Network is left on.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from perdura.infra.config.paths import instance_config_path

_HOST_DEFAULT_REQUESTED = False


def request_host_default_permissions(requested: bool) -> None:
    """Set by the test session for the current test from its marker."""

    global _HOST_DEFAULT_REQUESTED
    _HOST_DEFAULT_REQUESTED = requested


def state_harness_permissions(store_root: Path) -> None:
    """State workspace-write and on-request unless the test runs the default."""

    if not _HOST_DEFAULT_REQUESTED:
        run_permissions_preview(store_root)


def run_permissions_preview(store_root: Path) -> None:
    """Merge workspace-write and on-request into this Instance's configuration.

    Preview and off both became that pair. Network stays at its default.
    """

    path = instance_config_path(store_root)
    document = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(document, dict):
        raise TypeError("The instance configuration must be a mapping")
    runtime = document.setdefault("runtime", {})
    security = runtime.setdefault("security", {})
    security.pop("permissions", None)
    security["sandbox"] = "workspace-write"
    security["approval"] = "on-request"
    store_root.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=True), encoding="utf-8")
