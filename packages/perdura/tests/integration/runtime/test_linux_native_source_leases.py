"""A constructor namespace never borrows a Host name it does not hold."""

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import anyio
import pytest
from helpers.native_filesystem_views import acquired_native_filesystem_view
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import (
    SandboxProfile,
)
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.infra.process.managed_process import (
    ManagedProcess,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import (
    ORDINARY_UID,
)
from perdura.kernel.context.filesystem_sources import (
    source_binding,
)
from perdura.primitive.identities import ContextId, InstanceId, RunId

pytestmark = [
    pytest.mark.contract_family("runtime.sandbox"),
    pytest.mark.skipif(
        sys.platform != "linux", reason="Real Linux namespace source proof"
    ),
]

_INSTANCE = InstanceId("constructor-source-instance")
_CONTEXT = ContextId("constructor-source-context")
_RUN = RunId("constructor-source-run")


@pytest.fixture
def source_root() -> Iterator[Path]:
    # This is deliberately inside the constructor's /tmp placement even when
    # the test runner puts its general scratch trees on a separate RAM disk.
    with TemporaryDirectory(prefix="perdura-source-lease-", dir="/tmp") as temporary:
        yield Path(temporary).resolve()


def _ownership(path: str) -> PermissionRequirement:
    return PermissionRequirement(
        object=FilesystemPermissionObject(
            instance_id=_INSTANCE,
            namespace=FilesystemNamespace.TASK,
            owner_context_id=_CONTEXT,
            path=path,
            extent=FilesystemObjectExtent.DIRECTORY,
        ),
        level=PermissionLevel.READ_WRITE,
    )


def _workspace(root: Path) -> Path:
    workspace = root / "workspace"
    workspace.mkdir()
    return workspace


async def _ordinary_principal(process: ManagedProcess) -> None:
    if process.stderr is None:
        raise RuntimeError("Constructor has no actual principal report")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        principal = json.loads(await process.stderr.readline())
    assert principal == {"uid": ORDINARY_UID, "euid": ORDINARY_UID}


@pytest.mark.asyncio
async def test_missing_constructor_tmp_does_not_read_or_modify_a_host_namesake(
    source_root: Path,
) -> None:
    root = source_root
    workspace = _workspace(root)
    with TemporaryDirectory(prefix="perdura-host-namesake-", dir="/tmp") as temporary:
        secret = Path(temporary) / "secret.txt"
        secret.write_bytes(b"Host-only secret")
        async with acquired_native_filesystem_view(
            bindings=(
                source_binding(
                    _INSTANCE,
                    workspace,
                    FilesystemNamespace.TASK,
                    _CONTEXT,
                    logical_root="/workspace",
                    resolve=Path.resolve,
                ),
            ),
            ownership=(_ownership("/workspace"), _ownership("/tmp")),
            instance_id=_INSTANCE,
            context_id=_CONTEXT,
            run_id=_RUN,
            profile=SandboxProfile(
                profile_id="born-tmp-selection", file_write_roots=(str(workspace),)
            ),
            private_tmp=True,
            after_ack=_ordinary_principal,
        ) as view:
            with pytest.raises(FileNotFoundError):
                view.host_resources.prepare_target(
                    str(secret), FilesystemObjectExtent.EXACT
                )
            prospective = view.host_resources.prepare_creation(str(secret))
            try:
                assert prospective.identity.namespace is FilesystemNamespace.TASK
                assert prospective.identity.path == str(secret)
            finally:
                prospective.close()
            host = view.host_resources.prepare_host_target(str(secret))
            try:
                assert host.identity.namespace is FilesystemNamespace.HOST
            finally:
                host.close()
        assert secret.read_bytes() == b"Host-only secret"
