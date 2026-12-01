"""The real sandbox compiler with synthetic Host execution inputs for watches."""

from pathlib import Path

from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostFilesystemMode,
)
from perdura.infra.persistence.instance.protected_storage import (
    protected_storage_directories,
    protected_storage_roots,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)

from helpers.host_environment import real_host_execution_snapshot


def watch_storage_profile(root: Path) -> ContextRunSandboxProfileResolver:
    cache = root / "sealed-environments"
    return ContextRunSandboxProfileResolver(
        instance_root=root,
        task_environment_cache_root=cache,
        host_environment=real_host_execution_snapshot(
            HOME=str(root / "synthetic-home")
        ),
        host_execution=HostExecutionPolicy(
            host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL
        ),
        protected_storage_roots=lambda: protected_storage_roots(root, cache),
        protected_storage_directories=lambda: protected_storage_directories(
            root, cache
        ),
        sealed_runtime_roots=lambda _: (),
        plugin_packages=lambda _: (),
    )
