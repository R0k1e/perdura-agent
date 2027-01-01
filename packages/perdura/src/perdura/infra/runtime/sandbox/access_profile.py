"""Translate a sandbox mode into a concrete sandbox profile."""

from __future__ import annotations

import os
import sys
from hashlib import blake2b
from pathlib import Path

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    SANDBOX_TEMPORARY_DIRECTORY,
    HostExecutionPolicy,
    HostExecutionSnapshot,
    HostFilesystemMode,
)
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxProcessHome,
    SandboxProfile,
    process_home_private_roots,
)
from perdura.abi.execution.sandbox_policy import (
    LINUX_KEYRING_DIRECTORIES,
    MACOS_KEYCHAIN_DIRECTORY,
    PROTECTED_HOME_DIRECTORIES,
    PROTECTED_HOME_FILES,
)
from perdura.abi.execution.workdir import PROCESS_HOME_DIRECTORY, FileAccess
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.isolation import (
    ProcessIsolationUnavailable,
    interpreter_install_roots,
)
from perdura.primitive.durable_io import make_directories
from pydantic import BaseModel, ConfigDict

_HOST_ROOT = "/"
_HOME_ENV = "HOME"
# A root Host's Task holds the Host's own uid, so file modes do not keep it
# from the system's credential stores; these are masked instead.
_ROOT_HOST_SYSTEM_CREDENTIAL_PATHS = (
    "/etc/shadow",
    "/etc/shadow-",
    "/etc/gshadow",
    "/etc/gshadow-",
    "/etc/sudoers",
    "/etc/sudoers.d",
)
_SSH_HOST_KEY_DIRECTORY = "/etc/ssh"
_DEVELOPER_DIR_ENV = "DEVELOPER_DIR"
_XDG_CONFIG_HOME_ENV = "XDG_CONFIG_HOME"
_GIT_GLOBAL_CONFIG_FILE = ".gitconfig"
_XDG_DEFAULT_CONFIG_DIRECTORY = ".config"
_GIT_CONFIG_DIRECTORY = "git"
_SYSTEM_KEYCHAIN_DIRECTORY = "/Library/Keychains"
# Where `xcode-select` records the developer directory, current spelling first.
_MACOS_DEVELOPER_DIRECTORY_SELECTORS = (
    Path("/private/var/select/developer_dir"),
    Path("/private/var/db/xcode_select_link"),
)


class SandboxAccessSeed(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    file_read_roots: tuple[str, ...] = ()
    file_write_roots: tuple[str, ...] = ()
    process_mode: ProcessMode = ProcessMode.DENY


def access_seed_from_sandbox(
    mode: SandboxMode,
    *,
    workdir: Path,
    agent_root: Path,
    personal_root: Path,
) -> SandboxAccessSeed:
    """Read and write roots for one sandbox mode.

    Confined modes read any file. The protected paths are exclusions, not
    missing read roots. read-only does not write the workspace or the
    Personal directory; the compiler adds the agentdir, ``/tmp`` and the
    task package cache. workspace-write writes the workspace, the agentdir
    and the Personal directory. full-access is not a confining profile:
    the compiler discards these roots.
    """

    if mode is SandboxMode.FULL_ACCESS:
        return SandboxAccessSeed(
            file_read_roots=("/",),
            file_write_roots=("/",),
            process_mode=ProcessMode.ALLOW,
        )
    if mode is SandboxMode.READ_ONLY:
        return SandboxAccessSeed(
            file_read_roots=("/",),
            process_mode=ProcessMode.ALLOW,
        )
    return SandboxAccessSeed(
        file_read_roots=("/",),
        file_write_roots=(str(workdir), str(agent_root), str(personal_root)),
        process_mode=ProcessMode.ALLOW,
    )


def confined_protected_roots(
    host_environment: HostExecutionSnapshot | None,
    facts: FilesystemFacts,
    *,
    instance_private_root: str | None,
) -> tuple[str, ...]:
    """Host-observed roots excluded from direct confined-process I/O.

    Home credential directories and files are named whether or not they exist
    yet, in both the spelling under the home and the resolved path. The login
    keychain and Linux keyrings use their existing platform source owners.
    These same facts classify Host-mediated protected reads; preparation does
    not authorize them.
    The instance ``_instance`` directory is included only when the lineage
    names it.
    """

    roots: list[str] = []
    seen: dict[str, str] = {}
    if host_environment is not None:
        declared_home = host_environment.mapping().get(_HOME_ENV, "").strip()
        if declared_home and facts.is_dir(declared_home):
            home = Path(declared_home)
            for name in PROTECTED_HOME_DIRECTORIES:
                roots.extend(_spelling_and_resolved(home / name, facts, seen))
    roots.extend(_protected_files(host_environment, facts, seen))
    if sys.platform == "darwin":
        roots.extend(
            _spelling_and_resolved(Path(_SYSTEM_KEYCHAIN_DIRECTORY), facts, seen)
        )
    for root in (
        *_macos_host_credential_store_roots(host_environment, facts),
        *_linux_host_credential_store_roots(host_environment, facts),
    ):
        roots.extend(_spelling_and_resolved(Path(root), facts, seen))
    if instance_private_root:
        roots.extend(_spelling_and_resolved(Path(instance_private_root), facts, seen))
    return tuple(dict.fromkeys(roots))


def confined_protected_files(
    host_environment: HostExecutionSnapshot | None, facts: FilesystemFacts
) -> tuple[str, ...]:
    """The protected roots that are one credential file of the Host home."""

    return _protected_files(host_environment, facts, {})


def _protected_files(
    host_environment: HostExecutionSnapshot | None,
    facts: FilesystemFacts,
    seen: dict[str, str],
) -> tuple[str, ...]:
    if host_environment is None:
        return ()
    declared_home = host_environment.mapping().get(_HOME_ENV, "").strip()
    if not declared_home or not facts.is_dir(declared_home):
        return ()
    return tuple(
        dict.fromkeys(
            spelling
            for file in PROTECTED_HOME_FILES
            for spelling in _spelling_and_resolved(
                Path(declared_home) / file.path, facts, seen
            )
        )
    )


def _spelling_and_resolved(
    path: Path, facts: FilesystemFacts, seen: dict[str, str]
) -> tuple[str, ...]:
    spelling = str(path)
    return tuple(dict.fromkeys((spelling, _resolved(spelling, facts, seen))))


def _resolved(path: str, facts: FilesystemFacts, seen: dict[str, str]) -> str:
    """Where a path leads now, looking once at each folder that several share.

    Every permission check asks this of every root, as a person may link one
    elsewhere at any time. `seen` therefore serves one derivation only.
    """

    if path not in seen:
        folder, name = os.path.split(path)
        if name in ("", "..") or facts.is_symlink(path):
            seen[path] = str(facts.resolved(path))
        else:
            seen[path] = os.path.join(_resolved(folder, facts, seen), name)
    return seen[path]


def runtime_process_home(
    *,
    facts: FilesystemFacts,
    host_environment: HostExecutionSnapshot,
    host_execution: HostExecutionPolicy,
    runtime_root: Path,
    merged_root: Path,
    isolation_released: bool,
) -> SandboxProcessHome | None:
    """Derive one execution residency's private home, or None when it has none.

    The home is presented at the Host home's own path, so ``~`` names the
    directory the person means. Ordinary Host home entries are the read-only
    lower; the final profile still masks protected and scoped sources. A mode that releases
    isolation does not assemble this view: the Task process sees the real home.
    ``merged_root`` holds only the volatile mount point the view is assembled
    at; the layer that survives is the Task-private upper, which lives with the
    rest of the Task's private state and is removed with it.
    """

    if isolation_released:
        return None
    _require_resolved_host_filesystem(
        host_execution.host_filesystem,
        location="runtime_process_home",
    )
    if host_execution.host_filesystem is not HostFilesystemMode.READ_ONLY:
        return None
    declared_home = host_environment.mapping().get(_HOME_ENV, "").strip()
    if not declared_home:
        return None
    host_home = Path(declared_home)
    if not facts.is_dir(host_home):
        return None
    process_home_upper = facts.resolved(runtime_root) / PROCESS_HOME_DIRECTORY
    upper = process_home_upper / "upper"
    # The mount follows the unique private upper, not a caller-local name.
    merged_name = blake2b(str(upper).encode("utf-8"), digest_size=8).hexdigest()
    return SandboxProcessHome(
        host_home=str(host_home),
        lower=str(host_home),
        upper=str(upper),
        work=str(process_home_upper / "work"),
        merged=str(facts.resolved(merged_root) / f"process-home-{merged_name}"),
    )


def _macos_host_credential_store_roots(
    host_environment: HostExecutionSnapshot | None,
    facts: FilesystemFacts,
) -> tuple[str, ...]:
    """The macOS login keychain's native-process exclusion.

    The path is stated even when absent. Host-mediated typed reads use the
    same observed roots and current read-protected policy, rather than
    widening this native-process profile after an approval.
    """

    if sys.platform != "darwin" or host_environment is None:
        return ()
    declared_home = host_environment.mapping().get(_HOME_ENV, "").strip()
    if not declared_home or not facts.is_dir(declared_home):
        return ()
    return (str(Path(declared_home) / MACOS_KEYCHAIN_DIRECTORY),)


def _linux_host_credential_store_roots(
    host_environment: HostExecutionSnapshot | None,
    facts: FilesystemFacts,
) -> tuple[str, ...]:
    """The Linux credential stores' native-process exclusions.

    Every Host's login keyrings, and on a Host running as root the system's
    own credential files that exist: the shadow password and group files with
    their backups, the sudo policy and the SSH host private keys. A root Host's
    Task holds the Host's uid, ordinary and elevated alike, so these are masked
    rather than left to their modes. These stated paths also supply Host
    read-protected classification. An approval permits the held Host
    operation, not a change to this profile.
    """

    if sys.platform != "linux":
        return ()
    roots: list[str] = []
    if os.geteuid() == 0:
        roots.extend(
            path for path in _ROOT_HOST_SYSTEM_CREDENTIAL_PATHS if facts.exists(path)
        )
        if facts.is_dir(_SSH_HOST_KEY_DIRECTORY):
            roots.extend(
                str(entry)
                for entry in facts.entries(_SSH_HOST_KEY_DIRECTORY)
                if entry.name.startswith("ssh_host_")
                and entry.name.endswith("_key")
                and facts.is_file(entry)
            )
    if host_environment is not None:
        declared_home = host_environment.mapping().get(_HOME_ENV, "").strip()
        if declared_home and facts.is_dir(declared_home):
            home = Path(declared_home)
            roots.extend(str(home / name) for name in LINUX_KEYRING_DIRECTORIES)
    return tuple(roots)


def _task_interpreter_read_roots(
    task_interpreter: Path | None,
    facts: FilesystemFacts,
) -> tuple[str, ...]:
    """The install of the Task environment's interpreter, readable to every process.

    A Shell process runs uv against the Task environment as readily as a Python
    process runs in it, and uv resolves that environment's interpreter through
    its symlinks to the install it was built from, which may lie in a home the
    Task is not otherwise given. Only that install, under each spelling of its
    symlink chain, is granted read-only; nothing else of its surroundings.
    """

    if task_interpreter is None:
        return ()
    return tuple(sorted(interpreter_install_roots(str(task_interpreter), facts)))


def _git_configuration_read_roots(
    host_environment: HostExecutionSnapshot | None,
    *,
    host_filesystem: HostFilesystemMode,
    facts: FilesystemFacts,
) -> tuple[str, ...]:
    """git's own configuration under the Host home, which git cannot start without.

    git reads ``~/.gitconfig`` and ``$XDG_CONFIG_HOME/git`` (else
    ``~/.config/git``) before any command and exits when one exists and cannot
    be read, so they are read roots wherever the Host PATH ones are. A
    configuration that is a symbolic link, as a dotfiles checkout makes it, is
    read where it points: that file and nothing beside it. Only what exists is
    granted. ``~/.git-credentials`` is not git's configuration and is a
    protected path.
    """

    if host_environment is None or not (
        sys.platform == "darwin" or host_filesystem is HostFilesystemMode.READ_ONLY
    ):
        return ()
    environment = host_environment.mapping()
    declared_home = environment.get(_HOME_ENV, "").strip()
    if not declared_home:
        return ()
    home = Path(declared_home)
    declared_config = environment.get(_XDG_CONFIG_HOME_ENV, "").strip()
    config_root = (
        Path(declared_config)
        if declared_config and Path(declared_config).is_absolute()
        else home / _XDG_DEFAULT_CONFIG_DIRECTORY
    )
    roots: list[str] = []
    for candidate in (
        home / _GIT_GLOBAL_CONFIG_FILE,
        config_root / _GIT_CONFIG_DIRECTORY,
    ):
        if not facts.exists(candidate):
            continue
        roots.append(str(candidate))
        resolved = facts.resolved(candidate)
        if resolved != candidate:
            roots.append(str(resolved))
    return tuple(dict.fromkeys(roots))


def _macos_developer_directory_read_roots(
    host_environment: HostExecutionSnapshot | None,
    facts: FilesystemFacts,
) -> tuple[str, ...]:
    """The developer directory the Host selects, readable wherever it lies.

    The `/usr/bin` developer shims -- `git`, `make`, `cc`, `xcrun` -- run the
    real tool from the directory `DEVELOPER_DIR` names, or else the one the
    `xcode-select` link names. It is usually inside the system software set
    the Seatbelt renderer admits; an `Xcode.app` kept elsewhere is not.
    """

    if sys.platform != "darwin" or host_environment is None:
        return ()
    candidates: list[Path] = []
    declared = host_environment.mapping().get(_DEVELOPER_DIR_ENV, "").strip()
    if declared and Path(declared).is_absolute():
        candidates.append(Path(declared))
    candidates.extend(
        selector.parent / facts.readlink(selector)
        for selector in _MACOS_DEVELOPER_DIRECTORY_SELECTORS
        if facts.is_symlink(selector)
    )
    return tuple(
        dict.fromkeys(
            str(facts.resolved(candidate))
            for candidate in candidates
            if facts.is_dir(candidate)
        )
    )


def _host_cli_path_read_roots(
    host_environment: HostExecutionSnapshot | None,
    *,
    host_filesystem: HostFilesystemMode,
    facts: FilesystemFacts,
) -> tuple[str, ...]:
    """The Host ``PATH`` directories and the installs their executables run from.

    The startup Host PATH remains the authority for executable discovery.
    Explicit read-only installation bindings preserve runtime libraries and
    executable symlink targets alongside ordinary-home reads. On macOS the
    system baseline covers `/usr/bin` but not every package-manager install.
    On Linux the COW home exposes ordinary Host entries while protecting its
    named sources. A broad PATH entry does not replace those source masks.

    A binary launched from a granted ``bin`` directory commonly dynamically
    links against a shared library packaged as a separate, sibling install
    rather than bundled under the consuming binary's own tree -- Homebrew
    ships `bash` and `readline` as independent formulae this way, and exposes
    every formula's own directory through one per-prefix symlink hub,
    ``<prefix>/opt/<formula>`` (measured: `/opt/homebrew/opt/readline` links
    to `/opt/homebrew/Cellar/readline/<version>`). Granting only the ``bin``
    half leaves dyld unable to resolve that dependency at process launch, and
    the process aborts (observed: Homebrew `bash` failing with `SIGABRT`,
    "Library not loaded: .../libreadline.8.dylib ... blocked by sandbox").
    A `subpath` rule matches the real, resolved location a symlink points to,
    not the symlinked spelling a caller opened it through -- the same
    resolution `interpreter_install_roots` in this module already performs
    for the interpreter itself -- so both the ``opt`` hub directory itself
    and each formula symlink's real target are granted.

    Inside the home the same holds for the installs user tool managers make:
    a ``bin`` on PATH runs from its parent (a mise or pyenv Python and its
    ``lib``), and an executable symlinked onto PATH runs from where its target
    lies (``~/.local/bin/python3.12`` into uv's Python install). Those installs
    are granted; ``_home_install_roots`` states the rule. This grants neither a
    new executable name nor any write root.
    """

    if host_environment is None or not (
        sys.platform == "darwin" or host_filesystem is HostFilesystemMode.READ_ONLY
    ):
        return ()
    environment = host_environment.mapping()
    declared_home = environment.get(_HOME_ENV, "").strip()
    home = Path(declared_home) if declared_home else None
    bin_roots = {
        Path(entry)
        for entry in environment.get("PATH", "").split(os.pathsep)
        if entry.startswith(os.sep)
        and facts.is_dir(entry)
        and not (home is not None and home.is_relative_to(Path(entry)))
    }
    dependency_roots: set[Path] = set()
    for opt_dir in {root.parent / "opt" for root in bin_roots}:
        if not facts.is_dir(opt_dir):
            continue
        dependency_roots.add(opt_dir)
        dependency_roots.update(_formula_hub_targets(opt_dir, facts))
    if home is not None and facts.is_dir(home):
        dependency_roots.update(_home_install_roots(bin_roots, home, facts))
    return tuple(sorted(str(root) for root in bin_roots | dependency_roots))


def _home_install_roots(
    bin_roots: set[Path], home: Path, facts: FilesystemFacts
) -> frozenset[Path]:
    """The installs inside the Host home that PATH executables run from.

    For a PATH directory inside the home: its parent when it is named ``bin``,
    and for each executable symlinked into it, the directory its target lies
    in, or that directory's parent when it is named ``bin``. An install that
    would be the home or a top-level directory of it (``~/.local``,
    ``~/.cargo``) holds a user's tool state and credentials rather than one
    install, so it is never granted; the directory itself is granted instead
    when it lies deeper, and nothing otherwise.
    """

    resolved_home = facts.resolved(home)

    def install(directory: Path) -> Path | None:
        candidate = directory.parent if directory.name == "bin" else directory
        for choice in (candidate, directory):
            relative = choice.relative_to(resolved_home)
            if len(relative.parts) >= 2:
                return choice
        return None

    roots: set[Path] = set()
    for bin_root in bin_roots:
        resolved_bin = facts.resolved(bin_root)
        if not resolved_bin.is_relative_to(resolved_home):
            continue
        if resolved_bin.name == "bin":
            parent = install(resolved_bin)
            if parent is not None and parent != resolved_bin:
                roots.add(parent)
        for entry in facts.entries(resolved_bin):
            if not facts.is_symlink(entry):
                continue
            target = facts.resolved(entry)
            if (
                target.is_relative_to(resolved_home)
                and facts.is_file(target)
                and facts.executable(target)
            ):
                root = install(target.parent)
                if root is not None:
                    roots.add(root)
    return frozenset(roots)


def _formula_hub_targets(opt_dir: Path, facts: FilesystemFacts) -> frozenset[Path]:
    """One profile-owned snapshot of a formula hub's resolved symlink targets."""

    return frozenset(
        facts.resolved(formula)
        for formula in facts.entries(opt_dir)
        if facts.is_symlink(formula)
    )


def base_sandbox_profile(
    *,
    facts: FilesystemFacts,
    access_seed: SandboxAccessSeed,
    workdir: Path,
    runtime_root: Path,
    storage_dir: Path,
    capability_roots: tuple[tuple[Path, FileAccess], ...] = (),
    host_filesystem: HostFilesystemMode = HostFilesystemMode.RUNTIME_MINIMAL,
    process_home: SandboxProcessHome | None = None,
    host_environment: HostExecutionSnapshot | None = None,
    task_interpreter: Path | None = None,
    protected_storage_roots: tuple[Path, ...] = (),
    protected_storage_directories: tuple[Path, ...] = (),
    sealed_runtime_roots: tuple[Path, ...] = (),
    file_scoped_roots: tuple[Path, ...] = (),
    file_scoped_grants: tuple[Path, ...] = (),
    file_excluded_roots: tuple[Path, ...] = (),
    host_read_roots: bool = True,
) -> SandboxProfile:
    """The base profile; without Host read roots it can only read less.

    ``host_read_roots`` off leaves out the read roots a launched process
    needs to find and run Host tools: the PATH and its installs, git's
    configuration, the developer directory, the Task interpreter's install
    and the Host executable directories. Every write, runtime, excluded,
    scoped and protected root is derived the same either way.
    """
    runtime_rw_paths = [
        str(facts.resolved(storage_dir)),
        str(facts.resolved(runtime_root)),
        *_granted_roots_inside_protected_storage(
            protected_storage_roots, capability_roots, facts
        ),
    ]
    _require_resolved_host_filesystem(host_filesystem, location="base_sandbox_profile")
    read_roots = (
        *access_seed.file_read_roots,
        *(str(facts.resolved(root)) for root, _access in capability_roots),
        *(
            (
                *_host_cli_path_read_roots(
                    host_environment, host_filesystem=host_filesystem, facts=facts
                ),
                *_git_configuration_read_roots(
                    host_environment, host_filesystem=host_filesystem, facts=facts
                ),
                *_macos_developer_directory_read_roots(host_environment, facts),
                *_task_interpreter_read_roots(task_interpreter, facts),
                *(
                    ()
                    if host_environment is None
                    else host_environment.executable_directories
                ),
            )
            if host_read_roots
            else ()
        ),
    )
    write_roots = (
        *access_seed.file_write_roots,
        *(
            str(facts.resolved(root))
            for root, access in capability_roots
            if access is FileAccess.READ_WRITE
        ),
    )
    protected_directories = _protected_storage_inside_write_roots(
        protected_storage_directories,
        capability_roots,
        facts,
    )
    for directory in protected_directories:
        try:
            make_directories(Path(directory))
            # A reused profile is reused only while this directory still exists.
            facts.is_dir(directory)
        except OSError as error:
            raise ProcessIsolationUnavailable(
                f"Cannot create protected sandbox directory: {directory}"
            ) from error
    return SandboxProfile(
        profile_id="sandbox-profile-v0",
        version=0,
        file_read_roots=_collapse_roots(read_roots),
        # The private tmpfs cannot subsume explicit Host input binds beneath it.
        file_write_roots=tuple(
            sorted({SANDBOX_TEMPORARY_DIRECTORY, *_collapse_roots(write_roots)})
        ),
        process_mode=access_seed.process_mode,
        # Every sandbox child imports the sealed runtime first, which every
        # Context loads and none may write.
        runtime_ro_paths=(
            *(str(facts.resolved(root)) for root in sealed_runtime_roots),
            *_protected_storage_inside_write_roots(
                tuple(
                    root
                    for root in protected_storage_roots
                    if str(facts.resolved(root)) not in protected_directories
                ),
                capability_roots,
                facts,
            ),
        ),
        protected_directory_paths=protected_directories,
        runtime_rw_paths=_collapse_roots(runtime_rw_paths),
        file_excluded_roots=(
            *_macos_host_credential_store_roots(host_environment, facts),
            *_linux_host_credential_store_roots(host_environment, facts),
            *(str(facts.resolved(root)) for root in file_excluded_roots),
            *(() if process_home is None else process_home_private_roots(process_home)),
        ),
        file_scoped_roots=tuple(
            str(facts.resolved(root)) for root in file_scoped_roots
        ),
        file_scoped_grants=tuple(
            str(facts.resolved(root)) for root in file_scoped_grants
        ),
        process_home=process_home,
    )


def _protected_storage_inside_write_roots(
    protected_storage_roots: tuple[Path, ...],
    capability_roots: tuple[tuple[Path, FileAccess], ...],
    facts: FilesystemFacts,
) -> tuple[str, ...]:
    """Protected instance storage a write root holds, kept read-only.

    The mount stays writable everywhere else. A protected subtree is declared
    only when a write root holds it, so a Task gains no read access it did
    not already have.
    """

    write_roots = tuple(
        facts.resolved(root)
        for root, access in capability_roots
        if access is FileAccess.READ_WRITE
    )
    if not write_roots:
        return ()
    return tuple(
        str(storage)
        for storage in (facts.resolved(root) for root in protected_storage_roots)
        if any(storage.is_relative_to(write_root) for write_root in write_roots)
    )


def _granted_roots_inside_protected_storage(
    protected_storage_roots: tuple[Path, ...],
    capability_roots: tuple[tuple[Path, FileAccess], ...],
    facts: FilesystemFacts,
) -> tuple[str, ...]:
    """Read-write capability roots the host grants inside protected storage.

    The instance memory store lies inside `_instance` and every Task may write
    it. It stays
    writable when a write root also holds `_instance` read-only, because
    the most specific root decides at every boundary, exactly as a Task's own
    runtime root does. Only the host composes such a root: an operator's
    write root inside protected storage is refused where it is set.
    """

    protected = tuple(facts.resolved(root) for root in protected_storage_roots)
    return tuple(
        str(granted)
        for granted in (
            facts.resolved(root)
            for root, access in capability_roots
            if access is FileAccess.READ_WRITE
        )
        if any(
            granted != storage and granted.is_relative_to(storage)
            for storage in protected
        )
    )


def _require_resolved_host_filesystem(
    host_filesystem: HostFilesystemMode,
    *,
    location: str,
) -> None:
    """A profile is built from a decided mode, never from a request for one.

    ``PLATFORM_MAXIMUM`` names what the platform can prove, which only the
    resolved process boundary knows. Reaching a profile builder still carrying
    it means the composition root never bound the policy to the boundary, and
    silently reading it as the weaker mode would run every CLI against a Host
    home the operator was told it would see.
    """

    if host_filesystem is not HostFilesystemMode.PLATFORM_MAXIMUM:
        return
    raise ValueError(
        f"access_profile.py:{location}: host_filesystem is still "
        f"{HostFilesystemMode.PLATFORM_MAXIMUM.value!r}; resolve the Host "
        "execution policy against the resolved process boundary "
        "(resolve_host_execution_policy) before building a sandbox profile"
    )


def _collapse_roots(values: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    normalized = sorted({str(Path(value)) for value in values if str(value).strip()})
    collapsed: list[str] = []
    for value in normalized:
        if any(
            value == parent or value.startswith(parent + "/") for parent in collapsed
        ):
            continue
        collapsed.append(value)
    return tuple(collapsed)


__all__ = [
    "SandboxAccessSeed",
    "access_seed_from_sandbox",
    "base_sandbox_profile",
    "confined_protected_files",
    "confined_protected_roots",
    "runtime_process_home",
]
