"""Isolate canonical-source and Handle tests from unrelated external services.

Every unrelated crossing fails explicitly; this fixture proves no Host wiring.
"""

from collections.abc import Callable

from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_runtime_queries import (
    ContextRuntimeQueries,
)
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.infra.runtime.file_watch_authority import (
    FileWatchAuthority,
    WatchedContexts,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.instance.rows import InstanceRows

from helpers.watch_storage_profile import watch_storage_profile


def file_watch_authority(
    *,
    contexts: WatchedContexts,
    configurations: ContextRuntimeQueries,
    coordinator: ContextAdmissionCoordinator,
    directories: ContextDirectories,
    instance: Callable[[], InstanceRows],
) -> FileWatchAuthority:
    """Use the fixture's live state and actual source registries without substitutes."""
    return FileWatchAuthority(
        contexts=contexts,
        configurations=configurations,
        coordinator=coordinator,
        filesystems=CurrentRunFilesystem(
            contexts=contexts,
            configurations=configurations,
            coordinator=coordinator,
            directories=directories,
        ),
        directories=directories,
        instance=instance,
        profile=watch_storage_profile(directories.instance_root),
        approval_grants=HostApprovalGrants(),
    )
