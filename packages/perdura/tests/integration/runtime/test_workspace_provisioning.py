"""Recovered behavior: durable Task workspace provisioning.

Every assertion reads the resulting filesystem tree, the public provisioning
result, or the typed failure — never a helper delegation or a marker identity.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import threading
from collections.abc import Callable
from contextvars import ContextVar
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

import anyio
import httpx
import pytest
from helpers.directory_storage_owner import directory_storage_guard
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from helpers.task_environment import ensure_task_environment
from perdura.abi.plugin.filesystem import (
    ArtifactCopyDisposition,
    ArtifactCopyResult,
    ArtifactCopyScope,
)
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    runtime_environment_root,
)
from perdura.infra.plugin import artifact_materializer
from perdura.infra.plugin.artifact_materializer import (
    PinnedPluginArtifactBinding,
    ResolvedPluginPackage,
    materialize_pinned_plugin_artifacts,
)
from perdura.infra.plugin.message_definition_package import VerifiedPluginPackage
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    build_canonical_plugin_package,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from perdura.infra.runtime.sandbox.process_launch import find_venv_python
from perdura.primitive import durable_io
from perdura.primitive.durable_io import SyncableFile
from perdura.primitive.identities import (
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
)

PLUGIN_TARGET = "plugin-notes"


@pytest.mark.anyio
@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("boundary", ["queued", "prepared", "staged"])
async def test_a_queued_plugin_copy_cannot_publish_after_observed_instance_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: bool, boundary: str
) -> None:
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()
    replacement_tree: dict[str, bytes | None] = {}

    def wait_for_release() -> None:
        entered.set()
        if not release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("The queued Plugin copy was not released")

    materializing = ContextVar("materializing_seed", default=False)
    read_contents = artifact_materializer.read_plugin_package_contents

    def read_package(*args, **kwargs):
        contents = read_contents(*args, **kwargs)
        if boundary == "prepared" and materializing.get():
            wait_for_release()
        return contents

    monkeypatch.setattr(
        artifact_materializer, "read_plugin_package_contents", read_package
    )
    synchronize = durable_io.sync_file

    def sync_file(stream: SyncableFile) -> None:
        synchronize(stream)
        if boundary != "staged":
            return
        readable = (
            fcntl.fcntl(stream.fileno(), fcntl.F_GETFL) & os.O_ACCMODE != os.O_WRONLY
        )
        if readable and os.pread(stream.fileno(), 11, 0) == b"owned seed":
            wait_for_release()

    monkeypatch.setattr(durable_io, "sync_file", sync_file)

    def materialize(
        *,
        binding: PinnedPluginArtifactBinding,
        package: CanonicalPluginPackage | VerifiedPluginPackage | ResolvedPluginPackage,
        scope: ArtifactCopyScope,
        target_root: Path,
        marker_root: Path,
        storage_guard: Callable[[], None],
    ) -> tuple[ArtifactCopyResult, ...]:
        if binding.name == "workspace-notes" and scope is ArtifactCopyScope.RUN:
            if boundary == "queued":
                wait_for_release()
            token = materializing.set(True)
            try:
                return materialize_pinned_plugin_artifacts(
                    binding=binding,
                    package=package,
                    scope=scope,
                    storage_guard=storage_guard,
                    target_root=target_root,
                    marker_root=marker_root,
                )
            finally:
                materializing.reset(token)
                completed.set()
        return materialize_pinned_plugin_artifacts(
            binding=binding,
            package=package,
            scope=scope,
            storage_guard=storage_guard,
            target_root=target_root,
            marker_root=marker_root,
        )

    monkeypatch.setattr(
        "perdura.infra.plugin.run_bound_capabilities.materialize_pinned_plugin_artifacts",
        materialize,
    )
    store_root = tmp_path / "instance"
    _, package = build_plugin_package(seed_files={"guide.md": b"owned seed"})
    source = tmp_path / "seed-source"
    source.mkdir()
    with ZipFile(BytesIO(package.content)) as archive:
        archive.extractall(source)
    async with scripted_inference(
        store_root, monkeypatch, (execute_python_turn("Finish", return_expression()),)
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as client:
                try:
                    created = await client.post(
                        "/api/v1/contexts",
                        headers={"Idempotency-Key": "root-loss:seed-context"},
                        json={
                            "instructions": "finish",
                            "spec": {
                                "model_id": "fake-model",
                                "mcp_servers": [],
                                "plugins": [str(source)],
                            },
                        },
                    )
                    assert created.status_code == 200, created.text
                    assert await anyio.to_thread.run_sync(
                        entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )
                    staged_paths = (
                        tuple(
                            path.relative_to(store_root)
                            for path in store_root.rglob("*.tmp")
                            if path.is_file() and path.read_bytes() == b"owned seed"
                        )
                        if boundary == "staged"
                        else ()
                    )
                    if boundary == "staged":
                        assert len(staged_paths) == 1
                    shutil.rmtree(store_root)
                    if replacement:
                        store_root.mkdir()
                        (store_root / "replacement.txt").write_text("separate owner")
                        for relative in staged_paths:
                            foreign_stage = store_root / relative
                            foreign_stage.parent.mkdir(parents=True, exist_ok=True)
                            foreign_stage.write_bytes(b"foreign staging")
                        replacement_tree = {
                            path.relative_to(store_root).as_posix(): path.read_bytes()
                            if path.is_file()
                            else None
                            for path in store_root.rglob("*")
                        }
                    unavailable = await client.get("/api/v1/workspaces")
                    assert unavailable.status_code == 503
                finally:
                    release.set()
                assert await anyio.to_thread.run_sync(
                    completed.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
    if replacement:
        assert {
            path.relative_to(store_root).as_posix(): path.read_bytes()
            if path.is_file()
            else None
            for path in store_root.rglob("*")
        } == replacement_tree
    else:
        assert not store_root.exists(), tuple(store_root.rglob("*"))


def build_plugin_package(
    *, seed_files: dict[str, bytes]
) -> tuple[PinnedPluginArtifactBinding, VerifiedPluginPackage]:
    """Build one canonical plugin package declaring a per-Task artifact copy."""

    manifest_payload = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "workspace-notes",
        "version": "1.0.0",
        "description": "Workspace artifact seeds.",
        "extensions": {
            "dev.perdura": {
                "abi": 1,
                "entrypoint": "dev.perdura/plugin.py:register",
                "filesystem": [
                    {
                        "scope": "run",
                        "package_relative_source": "seeds/task",
                        "plugin_relative_target": PLUGIN_TARGET,
                    }
                ],
            }
        },
    }
    manifest_bytes = json.dumps(manifest_payload, sort_keys=True).encode("utf-8")
    with TemporaryDirectory(prefix="artifact-package-") as directory:
        source = Path(directory)
        (source / "plugin.json").write_bytes(manifest_bytes)
        files = {"dev.perdura/plugin.py": b"def register(ctx): pass\n"}
        files.update(
            {f"seeds/task/{name}": value for name, value in seed_files.items()}
        )
        for name, value in files.items():
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(value)
        canonical = build_canonical_plugin_package(source)
    content_bytes = canonical.content
    digest = canonical.content_digest
    binding = PinnedPluginArtifactBinding(
        name=PluginName("workspace-notes"),
        version=PluginVersion("1.0.0"),
        content_digest=digest,
        manifest=canonical.manifest,
    )
    package = VerifiedPluginPackage(
        resource_id=ResourceId("resource-workspace-notes"),
        content=content_bytes,
        content_digest=digest,
    )
    return binding, package


def apply_plugin_artifacts(
    binding: PinnedPluginArtifactBinding,
    package: VerifiedPluginPackage,
    workdir: Path,
    request: pytest.FixtureRequest,
) -> tuple[ArtifactCopyDisposition, ...]:
    results = materialize_pinned_plugin_artifacts(
        storage_guard=directory_storage_guard(workdir.parent, request=request),
        binding=binding,
        package=package,
        scope=ArtifactCopyScope.RUN,
        target_root=workdir,
        marker_root=workdir.parent / "runtime",
    )
    return tuple(result.disposition for result in results)


def test_a_matching_digest_does_not_admit_noncanonical_package_bytes(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    binding, package = build_plugin_package(seed_files={"guide.md": b"guide"})
    buffer = BytesIO()
    with ZipFile(BytesIO(package.content)) as source:
        with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
            for name in source.namelist():
                archive.writestr(name, source.read(name))
    content = buffer.getvalue()
    digest = PluginContentDigest(sha256(content).hexdigest())
    binding = binding.model_copy(update={"content_digest": digest})
    package = package.model_copy(update={"content": content, "content_digest": digest})
    with pytest.raises(ValueError, match="canonical"):
        apply_plugin_artifacts(binding, package, tmp_path / "workdir", request=request)


async def _seed_git_repository(workdir: Path) -> None:
    executable = shutil.which("git")
    if executable is None:
        raise RuntimeError("git executable is required for workspace rollback tests")
    identity = (
        "-c",
        "user.name=Recovered Workspace",
        "-c",
        "user.email=recovered@example.invalid",
        "-c",
        "commit.gpgsign=false",
    )
    commands: tuple[tuple[str, ...], ...] = (
        ("init", "--initial-branch", "main"),
        ("add", "tracked.txt"),
        ("commit", "-m", "seed"),
    )
    for command in commands:
        await anyio.run_process(
            (executable, *identity, *command),
            cwd=workdir,
            env=subprocess_environment(),
            check=True,
        )


@pytest.fixture
def git_workdir(tmp_path: Path) -> Path:
    """A real Git workdir whose branch HEAD holds one committed tracked file."""

    workdir = tmp_path / "git-workdir"
    workdir.mkdir()
    (workdir / "tracked.txt").write_text("committed content\n", encoding="utf-8")
    anyio.run(_seed_git_repository, workdir)
    return workdir


def tree_snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_reapplying_unchanged_artifacts_preserves_the_existing_destination(
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    binding, package = build_plugin_package(
        seed_files={"guide.md": b"packaged-guide", "nested/detail.md": b"detail"}
    )

    first = apply_plugin_artifacts(binding, package, workdir, request=request)
    destination_before = tree_snapshot(
        workdir / "plugins/workspace-notes" / PLUGIN_TARGET
    )
    second = apply_plugin_artifacts(binding, package, workdir, request=request)
    destination_after = tree_snapshot(
        workdir / "plugins/workspace-notes" / PLUGIN_TARGET
    )

    assert first == (ArtifactCopyDisposition.COPIED,)
    assert second == (ArtifactCopyDisposition.SKIPPED,)
    assert destination_after == destination_before
    assert destination_after == {
        "guide.md": "packaged-guide",
        "nested/detail.md": "detail",
    }


@pytest.mark.asyncio
async def test_incomplete_virtual_environment_is_replaced_with_a_usable_one(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    task_environment_cache: SharedTaskEnvironmentCache,
) -> None:
    runtime_root = context_environment_root(
        tmp_path, ContextId("incomplete-environment")
    )
    incomplete_bin = runtime_environment_root(runtime_root) / "bin"
    incomplete_bin.mkdir(parents=True)
    (incomplete_bin / "python").write_text("", encoding="utf-8")

    await ensure_task_environment(
        runtime_root=runtime_root,
        context_id=ContextId("incomplete-environment"),
        shared_dir=tmp_path / "shared",
        shared_cache=task_environment_cache,
        runner=process_registry,
    )

    library_root = runtime_environment_root(runtime_root) / "lib"
    assert library_root.is_dir()
    assert [entry.name for entry in library_root.iterdir() if entry.is_dir()]
    site_packages = next(library_root.iterdir()) / "site-packages"
    assert site_packages.is_dir()


@pytest.mark.asyncio
async def test_prepared_workspace_publishes_the_resulting_executable_path(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    task_environment_cache: SharedTaskEnvironmentCache,
) -> None:
    runtime_root = context_environment_root(tmp_path, ContextId("prepared-executable"))
    await ensure_task_environment(
        runtime_root=runtime_root,
        context_id=ContextId("incomplete-environment"),
        shared_dir=tmp_path / "shared",
        shared_cache=task_environment_cache,
        runner=process_registry,
    )
    published = find_venv_python(runtime_root)
    environment = runtime_environment_root(runtime_root).absolute()

    assert published is not None
    assert published.is_file()
    assert published.is_absolute()
    assert published == environment / "bin" / "python"
    assert not (runtime_root / "python" / "environments" / "initial").exists()


pytestmark = pytest.mark.contract_family("runtime.files")
