"""CLI status snapshot over host adapters."""

from __future__ import annotations

from urllib.parse import urlparse

import anyio
from perdura.contracts.dashboard.backend import RemoteAccessDiagnostic
from perdura.infra.config.paths import (
    PerduraPaths,
    resolve_perdura_paths,
)
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockObservation,
    instance_lock_path,
)
from perdura.infra.transport.remote_access.access import (
    BindHostSelection,
    dashboard_port_from_environment,
    observe_remote_access,
    select_bind_host,
)
from pydantic import BaseModel, ConfigDict


class CliStatusSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    paths: PerduraPaths
    remote_access: RemoteAccessDiagnostic
    bind_selection: BindHostSelection
    ownership: InstanceLockObservation
    dashboard_port: int


def read_cli_status_snapshot(*, port: int | None) -> CliStatusSnapshot:
    paths = resolve_perdura_paths()
    ownership = InstanceLock.observe(instance_lock_path(paths.instance_dir))
    origin = None if ownership.holder is None else ownership.holder.listen_origin
    live_port = None if origin is None else urlparse(origin).port
    # Without a running Host, the port the next `perdura start` would bind.
    dashboard_port = (
        port if port is not None else live_port or dashboard_port_from_environment()
    )
    return CliStatusSnapshot(
        paths=paths,
        remote_access=anyio.run(observe_remote_access),
        bind_selection=select_bind_host(port=dashboard_port),
        ownership=ownership,
        dashboard_port=dashboard_port,
    )
