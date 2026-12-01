"""The sandbox bare-access confinement sources its verdict from sandbox_profile.

These are standalone behavior tests over the confinement checker: given a set of
profile roots, a path is allowed or denied by the same rule the kernel VFS layer
applies (sandbox_profile_allows), with sys.path (read) and tmp (read/write) as the
two runtime-owned exceptions. No YAML/spec is loaded at runtime.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from helpers.entropy_surface import preserved_entropy_surface
from helpers.file_surface import restore_file_surface, snapshot_file_surface
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox import SandboxProfile, sandbox_profile_allows
from perdura.abi.plugin.capability import AccessScope
from perdura.infra.persistence.context.layout import (
    runtime_environment_root,
    step_output_root,
)
from perdura.infra.runtime.sandbox import patches
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.config import SecurityConfig
from perdura.kernel.execution.termination import core_dump_path
from perdura.primitive.identities import ContextId, RunId

_NATIVE_FILE_SURFACE = snapshot_file_surface()


@pytest.fixture(autouse=True)
def _restore_installed_access():
    with preserved_entropy_surface():
        surface = snapshot_file_surface()
        try:
            yield
        finally:
            restore_file_surface(surface)


def _installed_file_access(
    workdir: str,
    sys_path_roots: list[str],
    tmp_roots: list[str],
    profile_read_roots: list[str],
    profile_write_roots: list[str],
    profile_runtime_roots: list[str],
    profile_excluded_roots: list[str],
    runtime_artifacts_root: str,
    environment_directory: str,
    media_inputs_root: str,
):
    """Exercise admission with the Agent's installed Python file operations."""
    restore_file_surface(_NATIVE_FILE_SURFACE)
    context = SandboxProcessContext(
        context_id=ContextId("context"),
        run_id=RunId("run"),
        runtime_identity="current-residency",
        patch={},
        workdir=workdir,
    )
    security = SecurityConfig()
    config = build_patch_config(
        workdir=Path(workdir),
        private_root=Path(workdir) / ".perdura",
        runtime_artifacts_root=Path(runtime_artifacts_root),
        environment_root=Path(environment_directory),
        media_inputs_root=Path(media_inputs_root),
        security_config=security,
        compute_ceilings=patches.resolve_compute_ceilings(
            rlimit_as_mb=security.rlimit_as_mb,
            rlimit_cpu_seconds=security.rlimit_cpu_seconds,
        ),
        high_water_mark=1000,
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=ContextId("context"),
        run_id=RunId("run"),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="file-admission",
            file_read_roots=tuple([*profile_read_roots, *tmp_roots, *sys_path_roots]),
            file_write_roots=tuple([*profile_write_roots, *tmp_roots]),
            runtime_ro_paths=tuple(profile_runtime_roots),
            file_excluded_roots=tuple(profile_excluded_roots),
        ),
        process_boundary_guarantees=(),
    )
    patches.install_patches(config, context)
    installed_open = open

    def access(path, *, is_write: bool) -> None:
        try:
            with installed_open(path, "w" if is_write else "r"):
                pass
        except FileNotFoundError:
            # Reaching the filesystem is an admitted access; refusal must raise
            # PermissionError before it can observe whether this path exists.
            pass

    return access


def test_managed_process_writes_only_its_own_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workdir = tmp_path / "workspace"
    runtime = tmp_path / "run" / "runtime"
    artifacts = runtime / "artifacts"
    environment = runtime_environment_root(runtime)
    shared = tmp_path / "shared-native"
    foreign = runtime_environment_root(tmp_path / "foreign" / "runtime")
    scratch = tmp_path / "scratch"
    for directory in (workdir, artifacts, environment, shared, foreign, scratch):
        directory.mkdir(parents=True)
    native = shared / "library.so"
    native.write_bytes(b"shared native bytes")
    native_link = environment / "library.so"
    native_link.symlink_to(native)
    escaped = environment / "foreign"
    escaped.symlink_to(foreign, target_is_directory=True)
    # Pytest's disposable root may itself be under /tmp; keep the sandbox's
    # scratch exception separate from the paths whose confinement is exercised.
    monkeypatch.setattr(patches, "SANDBOX_TEMPORARY_DIRECTORY", str(scratch))
    security = SecurityConfig()
    config = build_patch_config(
        workdir=workdir,
        private_root=runtime.parent,
        runtime_artifacts_root=artifacts,
        environment_root=runtime,
        media_inputs_root=artifacts / "media-inputs",
        security_config=security,
        compute_ceilings=patches.resolve_compute_ceilings(
            rlimit_as_mb=security.rlimit_as_mb,
            rlimit_cpu_seconds=security.rlimit_cpu_seconds,
        ),
        high_water_mark=1000,
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=ContextId("context"),
        run_id=RunId("run"),
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="managed-environment",
            file_read_roots=(str(workdir),),
            file_write_roots=(str(workdir),),
            runtime_ro_paths=(str(runtime), str(shared)),
            runtime_rw_paths=(
                str(environment),
                str(core_dump_path(artifacts, "lease").parent),
            ),
        ),
        process_boundary_guarantees=(),
        sandbox_mode=SandboxMode.WORKSPACE_WRITE,
    )
    ctx = SandboxProcessContext(
        patch={},
        workdir=str(workdir),
        context_id=ContextId("context"),
        run_id=RunId("run"),
        runtime_identity="lease",
    )
    with preserved_entropy_surface():
        originals = snapshot_file_surface()
        try:
            patches.install_patches(config, ctx)
            package = environment / "installed.py"
            with open(package, "w") as handle:
                handle.write("VALUE = 42\n")
            with open(package) as handle:
                assert handle.read() == "VALUE = 42\n"
            os.unlink(package)
            for denied in (
                runtime / "protected.txt",
                artifacts / "boot" / "patch-config.json",
                core_dump_path(artifacts, "lease"),
                foreign / "installed.py",
                escaped / "installed.py",
                native_link,
                native,
            ):
                with pytest.raises(PermissionError, match="Path escapes workdir"):
                    open(denied, "w")
        finally:
            restore_file_surface(originals)
    assert native.read_bytes() == b"shared native bytes"


def _real_dir(base: Path, name: str) -> str:
    directory = base / name
    directory.mkdir()
    return os.path.realpath(str(directory))


def test_confinement_refuses_a_symbolic_link_environment_root(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    artifacts = runtime / "artifacts"
    artifacts.mkdir(parents=True)
    foreign = tmp_path / "foreign-environment"
    foreign.mkdir()
    runtime_environment_root(runtime).symlink_to(foreign, target_is_directory=True)

    with pytest.raises(ValueError):
        _installed_file_access(
            str(tmp_path),
            [],
            [],
            [],
            [],
            [str(runtime)],
            [],
            str(artifacts),
            str(runtime),
            str(artifacts / "media-inputs"),
        )


def test_confinement_verdict_matches_profile_roots(tmp_path: Path) -> None:
    workdir = _real_dir(tmp_path, "workdir")
    read_only_root = _real_dir(tmp_path, "ro")
    sys_path_root = _real_dir(tmp_path, "site")
    tmp_root = _real_dir(tmp_path, "scratch")
    runtime_artifacts_root = _real_dir(tmp_path, "runtime")
    outside = _real_dir(tmp_path, "outside")

    check = _installed_file_access(
        workdir,
        [sys_path_root],
        [tmp_root],
        profile_read_roots=[workdir, read_only_root],
        profile_write_roots=[workdir],
        profile_runtime_roots=[runtime_artifacts_root],
        profile_excluded_roots=[],
        runtime_artifacts_root=runtime_artifacts_root,
        environment_directory=str(Path(runtime_artifacts_root) / "environment"),
        media_inputs_root=str(Path(runtime_artifacts_root) / "media-inputs"),
    )

    # workdir is in both read and write roots -> read and write allowed.
    check(os.path.join(workdir, "f.txt"), is_write=False)
    check(os.path.join(workdir, "f.txt"), is_write=True)

    # read-only profile root -> read allowed, write denied.
    check(os.path.join(read_only_root, "f.txt"), is_write=False)
    with pytest.raises(PermissionError):
        check(os.path.join(read_only_root, "f.txt"), is_write=True)

    # sys.path exception -> read allowed (import), write denied.
    check(os.path.join(sys_path_root, "m.py"), is_write=False)
    with pytest.raises(PermissionError):
        check(os.path.join(sys_path_root, "m.py"), is_write=True)

    # tmp exception -> read and write allowed.
    check(os.path.join(tmp_root, "t"), is_write=False)
    check(os.path.join(tmp_root, "t"), is_write=True)

    # Runtime artifacts are readable but protected; only the Step output spool
    # inside that root is writable by the runtime.
    check(os.path.join(runtime_artifacts_root, "artifact"), is_write=False)
    with pytest.raises(PermissionError):
        check(os.path.join(runtime_artifacts_root, "artifact"), is_write=True)
    spool_root = str(step_output_root(Path(runtime_artifacts_root)))
    check(os.path.join(spool_root, "step.txt"), is_write=True)
    dump = core_dump_path(Path(runtime_artifacts_root), "current-residency")
    for path in (dump, dump.with_suffix(".json.tmp")):
        with pytest.raises(PermissionError):
            check(path, is_write=True)
    with pytest.raises(PermissionError):
        check(
            os.path.join(runtime_artifacts_root, "sibling", "artifact"),
            is_write=True,
        )

    # outside every root/exception -> read and write denied with the escape message.
    with pytest.raises(PermissionError, match="Path escapes workdir"):
        check(os.path.join(outside, "x"), is_write=False)
    with pytest.raises(PermissionError, match="Path escapes workdir"):
        check(os.path.join(outside, "x"), is_write=True)


def test_same_path_verdict_flips_with_the_profile(tmp_path: Path) -> None:
    workdir = _real_dir(tmp_path, "workdir")
    extra = _real_dir(tmp_path, "extra")
    target = os.path.join(extra, "f.txt")

    grants = _installed_file_access(
        workdir,
        [],
        [],
        profile_read_roots=[workdir, extra],
        profile_write_roots=[workdir, extra],
        profile_runtime_roots=[],
        profile_excluded_roots=[],
        runtime_artifacts_root=extra,
        environment_directory=str(Path(extra) / "environment"),
        media_inputs_root=str(Path(extra) / "media-inputs"),
    )
    denies = _installed_file_access(
        workdir,
        [],
        [],
        profile_read_roots=[workdir],
        profile_write_roots=[workdir],
        profile_runtime_roots=[],
        profile_excluded_roots=[],
        runtime_artifacts_root=workdir,
        environment_directory=str(Path(workdir) / "environment"),
        media_inputs_root=str(Path(workdir) / "media-inputs"),
    )

    # Identical path + operation, opposite verdicts: the decision is sourced from
    # the passed-in profile roots, not a hard-coded workdir rule.
    grants(target, is_write=True)
    with pytest.raises(PermissionError):
        denies(target, is_write=True)


def test_profile_directory_root_controls_native_read_and_write() -> None:
    profile = SandboxProfile(
        profile_id="directory", file_read_roots=("/workspace/data",)
    )

    assert sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="read",
        selectors={"path": "/workspace/data/report.txt"},
    )
    assert not sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="read",
        selectors={"path": "/workspace/data-other/report.txt"},
    )
    assert not sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={"path": "/workspace/data/report.txt"},
    )


def test_runtime_read_only_roots_are_readable_but_not_writable() -> None:
    profile = SandboxProfile(
        profile_id="runtime-ro",
        runtime_ro_paths=("/task/runtime-ro",),
    )

    assert sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="read",
        selectors={"path": "/task/runtime-ro/profile.txt"},
    )
    assert not sandbox_profile_allows(
        profile,
        scope=AccessScope.FILE,
        op="write",
        selectors={"path": "/task/runtime-ro/profile.txt"},
    )


def test_a_read_only_runtime_path_stays_read_only_inside_a_write_root() -> None:
    """The Python file boundary agrees with Seatbelt and bwrap about one path.

    A directory above the read-only path is refused too: renaming it would give
    the same files a writable name.
    """

    profile = SandboxProfile(
        profile_id="runtime-ro-inside-rw",
        runtime_rw_paths=("/task/runtime",),
        runtime_ro_paths=("/task/runtime/python/environments",),
    )

    def allows(op: str, path: str) -> bool:
        return sandbox_profile_allows(
            profile, scope=AccessScope.FILE, op=op, selectors={"path": path}
        )

    native = "/task/runtime/python/environments/initial/lib/_native.so"
    assert allows("read", native)
    assert not allows("write", native)
    assert not allows("delete", native)
    assert not allows("write", "/task/runtime/python")
    assert not allows("delete", "/task/runtime")
    assert allows("write", "/task/runtime/runtime/note.txt")
    assert allows("write", "/task/runtime/python-sibling.txt")


def test_a_write_root_inside_a_read_only_path_stays_writable() -> None:
    """The most specific root decides, as Seatbelt and bwrap render it.

    A read-write mount of a Host home keeps the instance inside it read-only,
    while the Task's own workdir and runtime root inside that instance stay
    writable, and its environments inside the runtime root stay read-only.
    """

    profile = SandboxProfile(
        profile_id="rw-inside-ro-inside-rw",
        file_write_roots=("/home", "/home/.perdura/job/task/workdir"),
        runtime_rw_paths=("/home/.perdura/job/tasks/task",),
        runtime_ro_paths=(
            "/home/.perdura",
            "/home/.perdura/job/tasks/task/python/environments",
        ),
    )

    def allows(op: str, path: str) -> bool:
        return sandbox_profile_allows(
            profile, scope=AccessScope.FILE, op=op, selectors={"path": path}
        )

    assert allows("write", "/home/projects/notes.txt")
    assert not allows("write", "/home/.perdura/job/db/domain.db")
    assert not allows("delete", "/home/.perdura")
    assert allows("write", "/home/.perdura/job/task/workdir/notes.txt")
    assert allows("write", "/home/.perdura/job/tasks/task/runtime/note.txt")
    assert not allows(
        "write", "/home/.perdura/job/tasks/task/python/environments/initial/x.py"
    )


def test_an_excluded_root_is_reached_by_no_file_operation() -> None:
    """A credential store inside the home grant stays out of every operation."""

    profile = SandboxProfile(
        profile_id="excluded-inside-grants",
        file_read_roots=("/home",),
        file_write_roots=("/home/Library/Caches",),
        file_excluded_roots=("/home/Library/Keychains",),
    )

    def allows(op: str, path: str) -> bool:
        return sandbox_profile_allows(
            profile, scope=AccessScope.FILE, op=op, selectors={"path": path}
        )

    verdicts = {
        (op, path): allows(op, path)
        for op in ("read", "list", "write", "delete")
        for path in (
            "/home/Library/Keychains",
            "/home/Library/Keychains/login.keychain-db",
            "/home/Library/Preferences/x.plist",
            "/home/Library/Caches/x",
        )
    }
    assert verdicts == {
        ("read", "/home/Library/Keychains"): False,
        ("read", "/home/Library/Keychains/login.keychain-db"): False,
        ("read", "/home/Library/Preferences/x.plist"): True,
        ("read", "/home/Library/Caches/x"): True,
        ("list", "/home/Library/Keychains"): False,
        ("list", "/home/Library/Keychains/login.keychain-db"): False,
        ("list", "/home/Library/Preferences/x.plist"): True,
        ("list", "/home/Library/Caches/x"): True,
        ("write", "/home/Library/Keychains"): False,
        ("write", "/home/Library/Keychains/login.keychain-db"): False,
        ("write", "/home/Library/Preferences/x.plist"): False,
        ("write", "/home/Library/Caches/x"): True,
        ("delete", "/home/Library/Keychains"): False,
        ("delete", "/home/Library/Keychains/login.keychain-db"): False,
        ("delete", "/home/Library/Preferences/x.plist"): False,
        ("delete", "/home/Library/Caches/x"): True,
    }


def test_the_python_confinement_refuses_an_excluded_root(tmp_path: Path) -> None:
    workdir = _real_dir(tmp_path, "workdir")
    home = _real_dir(tmp_path, "home")
    keychains = os.path.join(home, "Keychains")
    os.mkdir(keychains)

    check = _installed_file_access(
        workdir,
        [],
        [],
        profile_read_roots=[workdir, home],
        profile_write_roots=[workdir],
        profile_runtime_roots=[],
        profile_excluded_roots=[keychains],
        runtime_artifacts_root=workdir,
        environment_directory=str(Path(workdir) / "environment"),
        media_inputs_root=str(Path(workdir) / "media-inputs"),
    )

    check(os.path.join(home, "notes.txt"), is_write=False)
    with pytest.raises(PermissionError):
        check(os.path.join(keychains, "login.keychain-db"), is_write=False)
