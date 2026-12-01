from __future__ import annotations

import asyncio
from pathlib import Path

from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.sandbox import ProcessMode, SandboxProfile
from perdura.infra.persistence.context.layout import (
    core_dump_root,
    runtime_environment_root,
)
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.runtime.concurrent_preparation import ConcurrentPreparation
from perdura.infra.runtime.execution.python_runtime_source import PythonRuntimeSource
from perdura.infra.runtime.sandbox.filesystem_bind_plan import (
    NativeFilesystemBinding,
    NativeFilesystemDenialMask,
)
from perdura.infra.runtime.sandbox.subprocess_launcher import (
    SandboxSubprocessKind,
    build_isolated_subprocess_cmd,
)
from pydantic import BaseModel, ConfigDict, ValidationError


class VenvRuntimeProbe(BaseModel):
    """Interpreter runtime paths reported by the agent venv Python."""

    model_config = ConfigDict(frozen=True)

    stdlib: str | None = None
    platstdlib: str | None = None
    purelib: str | None = None
    platlib: str | None = None
    libdir: str | None = None
    # Directories holding shared libraries the interpreter actually loaded,
    # asked of the dynamic loader rather than derived from the install layout.
    # A C extension links against whatever tree its builder used: CPython's
    # `_ssl` resolves `libssl` through a package manager's own prefix, which no
    # `sysconfig` path names. Under a deny-default profile that import fails
    # with "blocked by sandbox" and the Task never starts.
    loaded_library_dirs: tuple[str, ...] = ()


class RuntimePathProbeUnanswered(TimeoutError):
    """The runtime path discovery child neither answered nor exited.

    Only the launch backstop ends that wait, so the child is alive and silent;
    ``pid`` names it.
    """

    def __init__(self, message: str, *, pid: int) -> None:
        super().__init__(message)
        self.pid = pid


class _ProcessProbeResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    returncode: int
    stdout: str
    stderr: str


def find_environment_python(venv_dir: Path) -> Path | None:
    """Find the Python interpreter directly inside a venv directory."""
    for rel in ("bin/python", "Scripts/python.exe"):
        venv_py = venv_dir / rel
        if venv_py.exists():
            return venv_py.absolute()
    return None


def find_venv_python(runtime_root: Path) -> Path | None:
    """Return this Task environment's interpreter, without resolving it.

    ``.venv/bin/python`` is the launch path. Python reads ``pyvenv.cfg`` beside
    that path, so resolving the interpreter symlink would leave the environment.
    """

    interpreter = runtime_environment_root(runtime_root) / "bin" / "python"
    if not interpreter.exists():
        return None
    return interpreter.absolute()


# Run by the target interpreter, so every answer is that interpreter's own.
#
# The extensions imported here are the ones a Task reaches before it runs any
# agent code -- `bootstrap` imports `anyio`, which imports `ssl` -- and they are
# imported precisely so the loader maps their dependencies and can then be asked
# what it mapped. Enumerating the loader's images is what makes the answer the
# real dependency set instead of a guess about where a package manager puts
# things: `_ssl` reaches `libssl` through a path no `sysconfig` value mentions.
# An extension that will not import is skipped rather than fatal -- a build
# without it needs no rule for it.
_RUNTIME_PROBE = """
import json, sys, sysconfig

for name in ("ssl", "lzma", "bz2", "zlib", "ctypes", "sqlite3", "readline"):
    try:
        __import__(name)
    except (ImportError, OSError):
        pass

directories = []
if sys.platform == "darwin":
    import ctypes
    loader = ctypes.CDLL(None)
    loader._dyld_get_image_name.restype = ctypes.c_char_p
    loader._dyld_image_count.restype = ctypes.c_uint32
    for index in range(loader._dyld_image_count()):
        raw = loader._dyld_get_image_name(index)
        if raw:
            directories.append(raw.decode("utf-8", "replace"))
else:
    try:
        with open("/proc/self/maps", encoding="utf-8") as mapped:
            for line in mapped:
                fields = line.rsplit(" ", 1)
                if len(fields) == 2 and fields[1].strip().startswith("/"):
                    directories.append(fields[1].strip())
    except OSError:
        pass

import os.path
# The system trees are served from the dyld shared cache and are already
# admitted wholesale, so reporting them would only bury the handful of
# directories that actually need a rule.
SYSTEM_PREFIXES = ("/System/", "/usr/lib/", "/usr/share/", "/Library/")

def _wanted(path):
    return bool(path) and not path.startswith(SYSTEM_PREFIXES)

loaded = {path for path in directories if _wanted(path)}
library_dirs = {os.path.dirname(path) for path in loaded if os.path.dirname(path)}

# The loader reports where an image resolved to; a dependency is recorded in
# the Mach-O header as the path it will be *asked* for. Where a package manager
# installs versioned trees behind versionless symlinks those differ -- the
# resolved path carries the version, the recorded one does not -- and a rule for
# the resolved form alone leaves the link unreadable. The header is the
# authority for what to admit. Absent `otool` this yields nothing extra and the
# resolved paths still stand.
if sys.platform == "darwin":
    import glob
    import subprocess
    # Every extension the interpreter ships, not only the ones imported above:
    # a Task importing `decimal` needs `mpdecimal`, and asking the loader after
    # the fact would only ever report what this probe happened to touch.
    inspect = set(loaded)
    # `DESTSHARED` names the real extension directory; inside a virtualenv
    # `platstdlib` points at the environment's own empty tree instead.
    dynload = sysconfig.get_config_var("DESTSHARED")
    if dynload:
        inspect.update(glob.glob(os.path.join(dynload, "*.so")))
    # No figure of its own: the Host bounds this whole probe by the shared
    # launch backstop and names the wait if it runs out.
    for image in sorted(inspect):
        try:
            listed = subprocess.run(
                ["/usr/bin/otool", "-L", image],
                capture_output=True, text=True, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            break
        for line in listed.stdout.splitlines()[1:]:
            dependency = line.strip().split(" (compatibility")[0].strip()
            if dependency.startswith("/") and _wanted(dependency):
                library_dirs.add(os.path.dirname(dependency))

# The isolated probe's path contains only interpreter runtime paths. Task
# startup and editable paths must be activated after bootstrap restrictions;
# they cannot introduce ambient Host read roots during interpreter discovery.
library_dirs.update(entry for entry in sys.path if _wanted(entry) and os.path.isdir(entry))

# OpenSSL will not initialise without its configuration, and where that lives is
# decided by whoever built it. The library itself is the authority on the answer.
try:
    import ssl as _ssl_module
    _paths = _ssl_module.get_default_verify_paths()
    for _value in (_paths.openssl_cafile, _paths.openssl_capath, _paths.cafile, _paths.capath):
        if _value and _wanted(_value):
            library_dirs.add(_value if os.path.isdir(_value) else os.path.dirname(_value))
except (ImportError, OSError):
    pass

library_dirs = sorted(directory for directory in library_dirs if directory)

print(json.dumps({
    'stdlib': sysconfig.get_path('stdlib'),
    'platstdlib': sysconfig.get_path('platstdlib'),
    'purelib': sysconfig.get_path('purelib', vars={'base': sys.argv[1], 'platbase': sys.argv[1]}),
    'platlib': sysconfig.get_path('platlib', vars={'base': sys.argv[1], 'platbase': sys.argv[1]}),
    'libdir': sysconfig.get_config_var('LIBDIR'),
    'loaded_library_dirs': library_dirs,
}, ensure_ascii=False))
"""


def _runtime_path_values(payload: VenvRuntimeProbe) -> tuple[str, ...]:
    values: list[str] = []
    for value in (
        payload.stdlib,
        payload.platstdlib,
        payload.purelib,
        payload.platlib,
        payload.libdir,
    ):
        if value:
            values.append(value)
    values.extend(payload.loaded_library_dirs)
    return tuple(values)


def _collapse_existing_dirs(paths: tuple[Path, ...]) -> tuple[Path, ...]:
    """Drop paths another path already covers, keeping the names given.

    Names, not resolved locations: a mount makes a path *name* exist inside the
    sandbox, and an interpreter symlink names its target through whatever
    directory alias it was written with. `uv` installs its managed Pythons under
    a versionless alias -- `cpython-3.13-linux-x86_64-gnu` -> `cpython-3.13.13-`
    -- and points each venv at the alias. Resolving here collapsed the two onto
    one location and mounted only the versioned one, so the alias the symlink
    actually names did not exist in the sandbox and every Step died with
    `bwrap: execvp .../.venv/bin/python: No such file or directory`. On a host
    where `uv` preferred its own interpreter that was every Step; a host with
    conda activated happened to select a non-aliased interpreter and never saw
    it.
    """
    existing = sorted(
        {path for path in paths if path.is_dir()},
        key=lambda path: (len(path.parts), str(path)),
    )
    collapsed: list[Path] = []
    for path in existing:
        if any(path == parent or path.is_relative_to(parent) for parent in collapsed):
            continue
        collapsed.append(path)
    return tuple(collapsed)


def _existing_sys_path_entries(paths: list[str]) -> tuple[Path, ...]:
    existing_dirs: list[Path] = []
    existing_files: list[Path] = []
    for raw_path in paths:
        candidate = Path(raw_path)
        if not candidate.exists():
            continue
        # The name, not the resolved location: these become mount targets, and a
        # mount makes a path name exist inside the sandbox. See
        # `_collapse_existing_dirs` for the alias this used to erase.
        if candidate.is_dir():
            existing_dirs.append(candidate)
            continue
        existing_files.append(candidate)
    collapsed_dirs = _collapse_existing_dirs(tuple(existing_dirs))
    deduped_files = sorted(
        {
            path
            for path in existing_files
            if not any(path.is_relative_to(parent) for parent in collapsed_dirs)
        },
        key=lambda path: str(path),
    )
    return (*collapsed_dirs, *deduped_files)


async def discover_venv_runtime_paths(
    venv_python: Path,
    *,
    process_registry: ProcessRegistry,
) -> tuple[Path, ...]:
    """Discover read-only interpreter runtime paths required by this venv."""
    probe = _RUNTIME_PROBE
    try:
        completed = await _run_python_probe_async(
            [
                str(venv_python),
                "-I",
                "-S",
                "-c",
                probe,
                str(_python_install_root(venv_python)),
            ],
            timeout=LAUNCH_BACKSTOP_SECONDS,
            process_registry=process_registry,
        )
    except OSError as exc:
        raise RuntimeError(
            f"[sandbox] venv runtime path discovery failed for "
            f"venv_python={venv_python}: {type(exc).__name__}: {exc}"
        ) from exc
    stderr = completed.stderr.strip()
    if completed.returncode != 0:
        raise RuntimeError(
            f"[sandbox] venv runtime path discovery failed for "
            f"venv_python={venv_python}: returncode={completed.returncode} "
            f"stderr={stderr[:500]!r}"
        )
    try:
        payload = VenvRuntimeProbe.model_validate_json(completed.stdout)
    except ValidationError as exc:
        raise RuntimeError(
            f"[sandbox] venv runtime path discovery returned invalid JSON for "
            f"venv_python={venv_python}: stdout={completed.stdout[:500]!r}"
        ) from exc
    raw_paths = tuple(Path(value) for value in _runtime_path_values(payload))
    return _collapse_existing_dirs(raw_paths)


def _python_install_root(python_path: Path) -> Path:
    parent = python_path.parent
    return parent.parent if parent.name in {"bin", "Scripts"} else parent


def _symlink_chain_paths(path: Path) -> tuple[Path, ...]:
    paths: list[Path] = []
    pending = [path]
    visited: set[Path] = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        for ancestor in (current, *current.parents):
            if not ancestor.is_symlink():
                continue
            link_target = ancestor.readlink()
            next_path = (
                link_target
                if link_target.is_absolute()
                else (ancestor.parent / link_target)
            ) / current.relative_to(ancestor)
            if next_path in visited:
                continue
            paths.append(next_path)
            pending.append(next_path)
    return tuple(paths)


def _venv_support_ro_paths(
    venv_python: Path,
    runtime_paths: tuple[Path, ...],
) -> tuple[Path, ...]:
    install_paths: list[Path] = []
    install_paths.append(_python_install_root(venv_python))
    for chain_path in _symlink_chain_paths(venv_python):
        install_paths.append(_python_install_root(chain_path))
    resolved_python = venv_python.resolve()
    install_paths.append(_python_install_root(resolved_python))
    deduped_paths: list[Path] = []
    seen: set[Path] = set()
    for path in (*install_paths, *runtime_paths):
        if path in seen:
            continue
        seen.add(path)
        deduped_paths.append(path)
    return tuple(deduped_paths)


_RUNTIME_RO_PATHS = ConcurrentPreparation[str, tuple[Path, ...]]()


async def resolve_python_runtime_ro_paths(
    venv_python: Path,
    *,
    process_registry: ProcessRegistry,
) -> tuple[Path, ...]:
    """Resolve only the selected Task interpreter's runtime mount authority.

    Answered once per interpreter and remembered: discovery launches that
    interpreter and reads the header of every extension it ships, which is a
    second of work that every sandbox launch would otherwise repeat for an
    answer that cannot have changed. Concurrent launches join one discovery;
    failure and owner cancellation permit a later discovery to retry.

    The interpreter is the path as named, not the binary it resolves to: every
    environment built on one managed CPython resolves to the same binary, and
    the answer names the environment, so resolving first would hand one
    environment another's roots.
    """

    key = str(venv_python.absolute())

    async def discover() -> tuple[Path, ...]:
        runtime_paths = await discover_venv_runtime_paths(
            venv_python,
            process_registry=process_registry,
        )
        support_paths = _venv_support_ro_paths(venv_python, runtime_paths)
        return _existing_sys_path_entries([str(path) for path in support_paths])

    return await _RUNTIME_RO_PATHS.resolve(key, discover)


async def _run_python_probe_async(
    args: list[str],
    *,
    timeout: float,
    process_registry: ProcessRegistry,
) -> _ProcessProbeResult:
    process = await ManagedProcess.spawn(
        args,
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output = await process.communicate(timeout=timeout)
    except TimeoutError as exc:
        await process.terminate(grace_s=1.0)
        raise RuntimePathProbeUnanswered(
            "venv runtime path probe neither answered nor exited within "
            f"{timeout!r} seconds; pid={process.pid!r} awaited='probe result'",
            pid=process.pid,
        ) from exc
    finally:
        await process.finalize()
    return _ProcessProbeResult(
        returncode=int(output.returncode or 0),
        stdout=output.stdout.decode("utf-8", errors="replace"),
        stderr=output.stderr.decode("utf-8", errors="replace"),
    )


def isolated_bootstrap_script(source: PythonRuntimeSource) -> Path:
    """The script a sandbox child starts from, inside its sealed runtime."""
    return source.site_packages / "perdura/infra/runtime/sandbox/isolated_bootstrap.py"


async def build_subprocess_cmd(
    *,
    venv_python: Path | None,
    python_runtime_source: PythonRuntimeSource,
    workdir: Path,
    chdir: Path | None,
    cmd_addr: str,
    evt_addr: str,
    runtime_identity: str,
    runtime_artifacts_root: Path,
    process_boundary: ResolvedProcessBoundary,
    process_registry: ProcessRegistry,
    sandbox_profile: SandboxProfile | None,
    egress_socket_path: Path | None = None,
    file_bindings: tuple[NativeFilesystemBinding, ...] = (),
    file_denial_masks: tuple[NativeFilesystemDenialMask, ...] = (),
) -> list[str]:
    """Return the command list used to spawn the sandbox bootstrap subprocess."""
    if venv_python is None:
        raise RuntimeError(
            f"[sandbox] venv Python not found for workdir={workdir} — "
            "setup_venv() must run before SandboxProcess.start()"
        )
    python_runtime_source.require_current()
    base_cmd = (
        str(python_runtime_source.launcher),
        "-I",
        "-S",
        str(isolated_bootstrap_script(python_runtime_source)),
        str(python_runtime_source.site_packages),
    )
    ipc_socket_paths = tuple(
        addr[len("ipc://") :]
        for addr in (cmd_addr, evt_addr)
        if addr.startswith("ipc://")
    )
    if egress_socket_path is not None:
        ipc_socket_paths = (*ipc_socket_paths, str(egress_socket_path))
    python_runtime_source.require_current()
    runtime_paths = await resolve_python_runtime_ro_paths(
        python_runtime_source.launcher,
        process_registry=process_registry,
    )
    python_runtime_source.require_current()
    extra_ro_paths = tuple(
        str(path)
        for path in dict.fromkeys(
            (*runtime_paths, *python_runtime_source.support_roots)
        )
    )
    agent_profile = None
    if sandbox_profile is not None:
        profile_updates: dict[str, object] = {
            # Only the Python residency's trusted death handler writes this
            # leaf; Context providers keep the unmodified common profile.
            "runtime_rw_paths": tuple(
                dict.fromkeys(
                    (
                        *sandbox_profile.runtime_rw_paths,
                        str(
                            core_dump_root(
                                runtime_artifacts_root, runtime_identity
                            ).resolve()
                        ),
                    )
                )
            ),
            "process_mode": (
                ProcessMode.ALLOW
                if process_boundary.isolation_released
                else ProcessMode.DENY
            ),
        }
        if process_boundary.isolation_released:
            profile_updates.update(
                {
                    "file_read_roots": ("/",),
                    "file_write_roots": ("/",),
                }
            )
        agent_profile = sandbox_profile.model_copy(update=profile_updates)
    return build_isolated_subprocess_cmd(
        kind=SandboxSubprocessKind.BOOTSTRAP,
        base_cmd=base_cmd,
        workdir=workdir,
        chdir=chdir,
        runtime_identity=runtime_identity,
        process_boundary=process_boundary,
        sandbox_profile=agent_profile,
        file_bindings=file_bindings,
        file_denial_masks=file_denial_masks,
        extra_ro_paths=extra_ro_paths,
        ipc_socket_paths=ipc_socket_paths,
    )
