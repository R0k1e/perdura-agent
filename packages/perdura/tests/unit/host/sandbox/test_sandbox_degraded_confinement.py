"""The write interception layer installs on every resolved process boundary.

Behavior tests over ``install_patches``: path confinement -- refusing a
write outside the permitted roots -- is the one concern an OS filesystem
namespace already replaces, so under ``FILESYSTEM_ISOLATION`` (bwrap/Seatbelt)
the Python layer selects a permissive checker and contributes no second
refusal; the kernel boundary is the sole access authority for that concern.
Under ``MANAGED_PROCESS`` the root-checking checker installs and denies a
bare write outside the workdir. In both cases the patched
surface (``builtins.open``, ``os.open``, ...) installs identically, because
write capture and pre-write grounding are not boundary-conditional -- an OS
namespace enforces a path but hands the interception layer no content and
knows nothing about what the Agent has observed. The entropy patch installs
in both cases. No YAML/spec is loaded at runtime.
"""

from __future__ import annotations

import builtins
import os
from pathlib import Path

import pytest
from helpers.entropy_surface import preserved_entropy_surface
from helpers.file_surface import restore_file_surface, snapshot_file_surface
from perdura.abi.execution.process_boundary import ProcessBoundaryGuarantee
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.infra.runtime.sandbox import patches
from perdura.infra.runtime.sandbox.patches import (
    install_patches,
    resolve_compute_ceilings,
)
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.config import SecurityConfig
from perdura.primitive.identities import ContextId, RunId

_FS_ISOLATION = ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION.value

# An absolute path outside the workdir, and outside every runtime-owned
# exception (sys.path, tmp): a bare write to it is refused by the Python
# root-checking checker under MANAGED_PROCESS, and left to whatever real
# OS-level outcome opening it produces under FILESYSTEM_ISOLATION's
# permissive checker -- there is no such directory, so the real `open()`
# raises OSError without ever reaching the filesystem.
_OUTSIDE = "/perdura_confinement_denied_probe/f.txt"


def _patch_config(
    workdir: Path,
    task_id: str,
    guarantees: tuple[str, ...],
    runtime_ro_paths: tuple[str, ...] = (),
) -> dict[str, object]:
    security_config = SecurityConfig()
    return build_patch_config(
        workdir=workdir,
        private_root=workdir / ".perdura",
        runtime_artifacts_root=workdir / "runtime",
        environment_root=workdir / "runtime" / "environment",
        media_inputs_root=workdir / "runtime" / "media-inputs",
        security_config=security_config,
        compute_ceilings=resolve_compute_ceilings(
            rlimit_as_mb=security_config.rlimit_as_mb,
            rlimit_cpu_seconds=security_config.rlimit_cpu_seconds,
        ),
        high_water_mark=1000,
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=ContextId("sandbox-context"),
        run_id=RunId(task_id),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="test-sandbox",
            file_read_roots=(str(workdir.resolve()),),
            file_write_roots=(str(workdir.resolve()),),
            runtime_ro_paths=runtime_ro_paths,
        ),
        process_boundary_guarantees=guarantees,
    )


def test_filesystem_isolation_installs_the_full_interception_layer(
    tmp_path: Path,
) -> None:
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("sandbox-context"),
        run_id=RunId("iso"),
        runtime_identity="sandbox-lease",
    )
    with preserved_entropy_surface():
        originals = snapshot_file_surface()
        real_urandom = os.__dict__["urandom"]
        real_open = builtins.open
        real_os_open = os.open
        install_patches(_patch_config(tmp_path, "iso", (_FS_ISOLATION,)), ctx)
        try:
            # The interception layer installs identically to the degraded
            # lane: only which confinement checker it received differs.
            assert builtins.open is not real_open
            assert os.open is not real_os_open
            # Entropy patch still installs regardless of the boundary.
            assert os.__dict__["urandom"] is not real_urandom
        finally:
            restore_file_surface(originals)


def test_filesystem_isolation_confinement_checker_is_permissive(
    tmp_path: Path,
) -> None:
    """Under FILESYSTEM_ISOLATION the kernel boundary is the sole access
    authority for confinement: the Python layer's checker never raises its own
    "Path escapes workdir" refusal. Whatever a real, unmediated `open()` would
    do to a nonexistent absolute path is what happens -- a genuine OS-level
    failure, never a second Python-contributed refusal.
    """
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("sandbox-context"),
        run_id=RunId("iso2"),
        runtime_identity="sandbox-lease",
    )
    with preserved_entropy_surface():
        originals = snapshot_file_surface()
        install_patches(_patch_config(tmp_path, "iso2", (_FS_ISOLATION,)), ctx)
        try:
            with pytest.raises(OSError):
                builtins.open(_OUTSIDE, "w")
        finally:
            restore_file_surface(originals)


def test_managed_process_installs_confinement(tmp_path: Path) -> None:
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("sandbox-context"),
        run_id=RunId("mp"),
        runtime_identity="sandbox-lease",
    )
    with preserved_entropy_surface():
        originals = snapshot_file_surface()
        real_open = builtins.open
        real_urandom = os.__dict__["urandom"]
        install_patches(_patch_config(tmp_path, "mp", ()), ctx)
        try:
            # Confinement installed (best-effort degraded boundary): open is wrapped.
            assert builtins.open is not real_open
            # A bare write outside every root is denied with the escape message
            # -- this is the root denial that remains unique to the degraded
            # lane; under FILESYSTEM_ISOLATION the kernel refuses it instead.
            with pytest.raises(PermissionError, match="Path escapes workdir"):
                builtins.open(_OUTSIDE, "w")
            # Entropy patch still installs.
            assert os.__dict__["urandom"] is not real_urandom
        finally:
            restore_file_surface(originals)


def test_confinement_decision_is_sourced_from_guarantees(tmp_path: Path) -> None:
    # The only signal that selects the permissive checker is the presence of
    # FILESYSTEM_ISOLATION in the forwarded guarantees. A non-isolation
    # guarantee must not select it -- the root-checking checker still denies
    # a write outside the workdir, exactly as under MANAGED_PROCESS.
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=ContextId("sandbox-context"),
        run_id=RunId("other"),
        runtime_identity="sandbox-lease",
    )
    other = ProcessBoundaryGuarantee.PROCESS_LIFECYCLE.value
    with preserved_entropy_surface():
        originals = snapshot_file_surface()
        install_patches(_patch_config(tmp_path, "other", (other,)), ctx)
        try:
            with pytest.raises(PermissionError, match="Path escapes workdir"):
                builtins.open(_OUTSIDE, "w")
        finally:
            restore_file_surface(originals)


def test_the_degraded_lane_reads_a_read_only_runtime_path_and_never_writes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A Task's native libraries resolve into its shared build, which the
    # profile declares a read-only runtime path. The Python boundary is the only
    # one a degraded lane has, so it must read that path as the OS boundaries do
    # and refuse to write it.
    # Keep the runtime scratch exception separate from confinement targets.
    scratch = tmp_path / "sandbox-scratch"
    scratch.mkdir()
    monkeypatch.setattr(patches, "SANDBOX_TEMPORARY_DIRECTORY", str(scratch))
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    build = tmp_path / "build"
    build.mkdir()
    library = build / "library.so"
    library.write_bytes(b"native library bytes\n")
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(workdir),
        context_id=ContextId("sandbox-context"),
        run_id=RunId("ro"),
        runtime_identity="sandbox-lease",
    )
    with preserved_entropy_surface():
        originals = snapshot_file_surface()
        install_patches(
            _patch_config(workdir, "ro", (), runtime_ro_paths=(str(build.resolve()),)),
            ctx,
        )
        try:
            with builtins.open(library, "rb") as handle:
                read = handle.read()
            with pytest.raises(PermissionError, match="Path escapes workdir"):
                builtins.open(library, "ab")
        finally:
            restore_file_surface(originals)
    assert read == b"native library bytes\n"
