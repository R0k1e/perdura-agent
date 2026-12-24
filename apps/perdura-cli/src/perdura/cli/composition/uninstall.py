"""Remove the footprints a Perdura installation left, and nothing else.

Every footprint is derived from the user's home and the selected Instance:
the Instance directory and its lock, the keyring entries its index names, the
`~/.local/bin/perdura` launcher when it links into a Perdura checkout, the
marked PATH blocks the installer wrote into shell profiles, the Host sandbox
and restart records beside the Instance,
the Perdura-scoped installer cache directory, the user-level Plugin declaration
cache that Hosts of this user share, and what the install record names: when
the installer installed mise, that mise with the tool versions it installed
for Perdura, their records and shims, its state and caches and the sigstore
cache it created; the shell profiles the installer created, when they hold
nothing but its block; and the home directories it created, once they are
empty. A mise that was already present, its tools, every shared cache and
anything the installation did not create are left alone. The source checkout the launcher links into is
never removed: it is the person's own repository to keep or delete, so it is
listed with the command that removes it. Root-owned Linux preparation and the
desktop app are listed the same way; this command never elevates and never
deletes an application bundle.
"""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import typer
from perdura.cli.context import cli_dependencies
from perdura.infra.config.paths import instance_secrets_dir
from perdura.infra.persistence.security.secrets.factory import KEYRING_INDEX_FILENAME
from perdura.infra.persistence.security.secrets.keyring_backend import (
    KEYRING_SERVICE,
    KeyringSecretBackend,
)
from perdura.infra.runtime.execution.task_environment_cache import remove_tree
from perdura.infra.runtime.host_restart import host_restart_path
from perdura.infra.runtime.instance_lock import InstanceLock, instance_lock_path
from perdura.infra.runtime.sandbox_mode import host_sandbox_mode_path
from typer._click import exceptions as click_exceptions

# The installer's own markers and profile set (scripts/install.sh).
PATH_MARKER_START = b"# >>> perdura tool path >>>"
PATH_MARKER_END = b"# <<< perdura tool path <<<"
SHELL_PROFILES = (".profile", ".bashrc", ".zshrc", ".bash_profile", ".bash_login")
LAUNCHER = Path(".local/bin/perdura")
# The installer's key=value install record and its scoped uv and npm caches.
INSTALL_RECORD = Path(".perdura.install")
SCOPED_CACHE = Path(".cache/perdura-install")
# Written by releases up to 0.1.4; no later Host reads or writes it.
RELEASED_DECLARATION_CACHE = Path(".local/share/perdura/plugin-declarations")
# What mise writes beside the versions it installs (installs/<tool>/ and installs/).
MISE_BACKEND_RECORD = ".mise.backend.toml"
MISE_INSTALLS_INDEX = ".mise-installs.toml"
LINUX_CONSTRUCTOR = Path("/usr/local/libexec/perdura/task-namespace-entry")
LINUX_APPARMOR_PROFILE = Path("/etc/apparmor.d/perdura-task-namespace-entry")
DESKTOP_APPS = (Path("/Applications/Perdura.app"), Path("Applications/Perdura.app"))


@dataclass(frozen=True)
class Footprint:
    label: str
    path: Path
    remove: Callable[[], str | None]


@dataclass(frozen=True)
class UninstallPlan:
    removals: tuple[Footprint, ...]
    kept: tuple[tuple[str, Path, str], ...]
    manual: tuple[tuple[str, str], ...]


KEEP_DATA_OPTION = typer.Option(
    False,
    "--keep-data",
    help="Keep the Instance directory, its lock and its keyring secrets.",
)
YES_OPTION = typer.Option(
    False,
    "--yes",
    help="Remove the listed footprints without an interactive confirmation.",
)


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        remove_tree(path)


def _remove_declaration_cache(cache: Path) -> None:
    """Remove the cache, then its Perdura data directory once nothing else is in it."""

    _remove_path(cache)
    owner = cache.parent
    if owner.is_dir() and not any(owner.iterdir()):
        owner.rmdir()


def _read_install_record(home: Path) -> dict[str, list[str]]:
    record = home / INSTALL_RECORD
    values: dict[str, list[str]] = {}
    if not record.is_file():
        return values
    for line in record.read_text(encoding="utf-8", errors="replace").splitlines():
        key, separator, value = line.partition("=")
        if separator and value:
            values.setdefault(key, []).append(value)
    return values


def _inside_home(path: Path, home: Path) -> bool:
    normalized = Path(os.path.normpath(path))
    return (
        normalized.is_absolute()
        and normalized != home
        and normalized.is_relative_to(home)
    )


def _recorded_paths(record: dict[str, list[str]], key: str, home: Path) -> list[Path]:
    """The recorded paths of one key that lie inside the home, normalized."""
    return [
        Path(os.path.normpath(raw))
        for raw in record.get(key, [])
        if _inside_home(Path(raw), home)
    ]


def _recorded_path(record: dict[str, list[str]], key: str, home: Path) -> Path | None:
    paths = _recorded_paths(record, key, home)
    return paths[0] if paths else None


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _foreign_mise_entries(data_dir: Path, tools: frozenset[Path]) -> tuple[Path, ...]:
    """What the mise data directory holds that this installation did not put there.

    Beside each tool version it installs, mise writes the tool's backend record,
    version symlinks, the installs index, the shims of every installed tool and
    its downloads. Everything else, such as a version installed for something
    other than Perdura, is someone else's.
    """
    resolved_tools = {Path(os.path.realpath(tool)) for tool in tools}
    foreign: list[Path] = []
    for entry in sorted(data_dir.iterdir()):
        if entry.name in {"downloads", "shims"} and not entry.is_symlink():
            continue
        if entry.name != "installs" or entry.is_symlink() or not entry.is_dir():
            foreign.append(entry)
            continue
        for tool in sorted(entry.iterdir()):
            if tool.name == MISE_INSTALLS_INDEX:
                continue
            if tool.is_symlink() or not tool.is_dir():
                foreign.append(tool)
                continue
            for version in sorted(tool.iterdir()):
                if version.name == MISE_BACKEND_RECORD or version in tools:
                    continue
                if version.is_symlink() and (
                    not version.exists()
                    or Path(os.path.realpath(version)) in resolved_tools
                ):
                    continue
                foreign.append(version)
    return tuple(foreign)


def _prune_mise_data(data_dir: Path) -> str | None:
    """Remove downloads and what removing Perdura's tools emptied; report the rest."""
    _remove_path(data_dir / "downloads")
    installs = data_dir / "installs"
    if installs.is_dir():
        for tool in installs.iterdir():
            if not tool.is_dir() or tool.is_symlink():
                continue
            for entry in tool.iterdir():
                if entry.is_symlink() and not entry.exists():
                    entry.unlink()
            if {entry.name for entry in tool.iterdir()} <= {MISE_BACKEND_RECORD}:
                _remove_path(tool)
        if {entry.name for entry in installs.iterdir()} <= {MISE_INSTALLS_INDEX}:
            _remove_path(installs)
    if not any(data_dir.iterdir()):
        data_dir.rmdir()
        return None
    return "it holds other files"


def _remove_empty_directory(directory: Path) -> str | None:
    if any(directory.iterdir()):
        return "it holds other files"
    directory.rmdir()
    return None


def _plan_mise(
    *,
    home: Path,
    record: dict[str, list[str]],
    removals: list[Footprint],
    kept: list[tuple[str, Path, str]],
) -> None:
    """Plan the mise the installer installed, or note the one it did not.

    The installed mise goes with everything it created for Perdura: the tool
    versions, their records and shims, its state, its cache and the sigstore
    trust cache it verifies downloads with. When its data directory also holds
    tools Perdura did not install, only Perdura's versions leave, and the data
    and state directories stay with those tools.
    """
    installed = "1" in record.get("mise_installed_by_perdura", [])
    present = shutil.which("mise")
    if not installed:
        if present is not None:
            kept.append(("mise", Path(present), "Perdura did not install it"))
        return
    data_dir = _recorded_path(record, "mise_data_dir", home)
    state_dir = _recorded_path(record, "mise_state_dir", home)
    tools = frozenset(
        tool
        for tool in _recorded_paths(record, "mise_tool_path", home)
        if data_dir is not None and tool.is_relative_to(data_dir / "installs")
    )
    foreign = (
        _foreign_mise_entries(data_dir, tools)
        if data_dir is not None and data_dir.is_dir() and not data_dir.is_symlink()
        else ()
    )
    if foreign and data_dir is not None:
        for tool in sorted(tools):
            if _present(tool):
                removals.append(
                    Footprint("mise tool version", tool, lambda p=tool: _remove_path(p))
                )
        removals.append(
            Footprint(
                "mise downloads and emptied tool directories in",
                data_dir,
                lambda: _prune_mise_data(data_dir),
            )
        )
        reason = f"it holds tools Perdura did not install, such as {foreign[0]}"
        kept.append(("mise data directory", data_dir, reason))
        if state_dir is not None and _present(state_dir):
            kept.append(("mise state directory", state_dir, reason))
    else:
        for label, directory in (
            ("mise data directory", data_dir),
            ("mise state directory", state_dir),
        ):
            if directory is not None and _present(directory):
                removals.append(
                    Footprint(label, directory, lambda d=directory: _remove_path(d))
                )
    for label, key in (
        ("mise cache", "mise_cache_dir"),
        ("sigstore cache mise created", "mise_sigstore_cache_dir"),
    ):
        cache = _recorded_path(record, key, home)
        if cache is not None and _present(cache):
            removals.append(Footprint(label, cache, lambda c=cache: _remove_path(c)))
    binary = _recorded_path(record, "mise_bin", home)
    if binary is not None and _present(binary):
        removals.append(Footprint("mise executable", binary, binary.unlink))


def _plan_created_directories(
    *, home: Path, record: dict[str, list[str]], removals: list[Footprint]
) -> None:
    """The home directories the installer created, deepest first, once empty."""
    created = sorted(
        set(_recorded_paths(record, "created_dir", home)),
        key=lambda directory: len(directory.parts),
        reverse=True,
    )
    for directory in created:
        if directory.is_dir() and not directory.is_symlink():
            removals.append(
                Footprint(
                    "directory the installer created, once empty",
                    directory,
                    lambda d=directory: _remove_empty_directory(d),
                )
            )


def _without_path_block(contents: bytes) -> bytes | None:
    """The profile without the installer's marked block, or None if unmarked."""
    kept: list[bytes] = []
    inside = False
    found = False
    for line in contents.splitlines(keepends=True):
        marker = line.rstrip(b"\r\n")
        if marker == PATH_MARKER_START and not inside:
            inside = True
            found = True
        elif marker == PATH_MARKER_END and inside:
            inside = False
        elif not inside:
            kept.append(line)
    if not found or inside:
        return None
    return b"".join(kept)


def _rewrite_profile(path: Path) -> None:
    target = path.resolve()
    updated = _without_path_block(target.read_bytes())
    if updated is None:
        return
    mode = stat.S_IMODE(target.stat().st_mode)
    with tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=f".{target.name}.perdura-", delete=False
    ) as stream:
        pending = Path(stream.name)
        stream.write(updated)
    try:
        pending.chmod(mode)
        os.replace(pending, target)
    finally:
        pending.unlink(missing_ok=True)


def _launcher_checkout(launcher: Path) -> Path | None:
    """The Perdura checkout the launcher links into, if it links into one."""
    if not launcher.is_symlink():
        return None
    target = Path(os.path.realpath(launcher))
    # <checkout>/.venv-production/bin/perdura, as select_local_cli writes it.
    checkout = target.parents[2] if len(target.parents) > 2 else None
    if (
        checkout is None
        or target.parent.parent.name != ".venv-production"
        or not (checkout / "scripts" / "install.sh").is_file()
        or not (checkout / "packages" / "perdura" / "pyproject.toml").is_file()
    ):
        return None
    return checkout


def _keyring_removal(instance_root: Path) -> Footprint | None:
    index = instance_secrets_dir(instance_root) / KEYRING_INDEX_FILENAME
    if not index.is_file():
        return None

    def remove() -> None:
        backend = KeyringSecretBackend(index)
        for name in backend.list_names():
            backend.delete(name)

    return Footprint(
        f"OS keyring secrets of service {KEYRING_SERVICE!r} named in", index, remove
    )


def _instance_holds_more(
    instance_root: Path, home: Path, checkout: Path | None
) -> str | None:
    """Why an Instance path must not be deleted whole, or None when it may be.

    A selected Instance directory can be any folder; one that is or contains the
    home directory or the source checkout holds the person's own files.
    """
    if home.is_relative_to(instance_root):
        return "it is or contains your home directory"
    if checkout is not None and checkout.is_relative_to(instance_root):
        return "it contains the source checkout"
    return None


def plan_uninstall(
    *, home: Path, instance_root: Path, keep_data: bool
) -> UninstallPlan:
    removals: list[Footprint] = []
    kept: list[tuple[str, Path, str]] = []
    manual: list[tuple[str, str]] = []
    lock = instance_lock_path(instance_root)
    if keep_data:
        kept.append(("Instance", instance_root, "--keep-data"))
    else:
        keyring_entries = _keyring_removal(instance_root)
        if keyring_entries is not None:
            removals.append(keyring_entries)
    record = _read_install_record(home)
    created_files = set(_recorded_paths(record, "created_file", home))
    for name in SHELL_PROFILES:
        profile = home / name
        if not profile.is_file():
            continue
        remaining = _without_path_block(profile.resolve().read_bytes())
        if remaining is None:
            continue
        # A profile the installer created and nobody wrote to since holds only
        # the block, and goes with it.
        if remaining == b"" and profile in created_files and not profile.is_symlink():
            removals.append(
                Footprint(
                    "shell profile the installer created", profile, profile.unlink
                )
            )
        else:
            removals.append(
                Footprint(
                    "PATH block in", profile, lambda p=profile: _rewrite_profile(p)
                )
            )
    launcher = home / LAUNCHER
    checkout = _launcher_checkout(launcher)
    if checkout is not None:
        removals.append(Footprint("CLI launcher", launcher, launcher.unlink))
    elif launcher.exists() or launcher.is_symlink():
        kept.append(
            ("CLI launcher", launcher, "it does not link into a Perdura checkout")
        )
    for label, host_record in (
        ("Host sandbox record", host_sandbox_mode_path(instance_root)),
        ("Host restart record", host_restart_path(instance_root)),
    ):
        if keep_data:
            if host_record.exists():
                kept.append((label, host_record, "--keep-data"))
        elif host_record.exists():
            removals.append(Footprint(label, host_record, host_record.unlink))
    if not keep_data:
        if instance_root.exists():
            holds = _instance_holds_more(instance_root, home, checkout)
            if holds is not None:
                kept.append(("Instance", instance_root, holds))
            else:
                removals.append(
                    Footprint(
                        "Instance", instance_root, lambda: _remove_path(instance_root)
                    )
                )
        if lock.exists():
            removals.append(Footprint("Instance lock", lock, lock.unlink))
    if checkout is not None:
        kept.append(("source checkout", checkout, "Perdura never removes it"))
        manual.append(
            (
                "source checkout (yours to keep or delete)",
                f"rm -rf {shlex.quote(str(checkout))}",
            )
        )
    _plan_mise(home=home, record=record, removals=removals, kept=kept)
    scoped_cache = home / SCOPED_CACHE
    if scoped_cache.exists():
        removals.append(
            Footprint(
                "Perdura installer cache",
                scoped_cache,
                lambda: _remove_path(scoped_cache),
            )
        )
    declaration_cache = home / RELEASED_DECLARATION_CACHE
    if declaration_cache.exists():
        removals.append(
            Footprint(
                "Perdura Plugin declaration cache",
                declaration_cache,
                lambda: _remove_declaration_cache(declaration_cache),
            )
        )
    install_record = home / INSTALL_RECORD
    if install_record.exists():
        removals.append(
            Footprint("install record", install_record, install_record.unlink)
        )
    _plan_created_directories(home=home, record=record, removals=removals)
    if LINUX_APPARMOR_PROFILE.exists():
        manual.append(
            (
                "Linux AppArmor profile",
                f"sudo apparmor_parser -R {LINUX_APPARMOR_PROFILE} && "
                f"sudo rm {LINUX_APPARMOR_PROFILE}",
            )
        )
    if LINUX_CONSTRUCTOR.exists():
        manual.append(
            (
                "Linux namespace constructor",
                f"sudo rm -r {LINUX_CONSTRUCTOR.parent}",
            )
        )
    for app in DESKTOP_APPS:
        location = app if app.is_absolute() else home / app
        if location.exists():
            manual.append(
                ("desktop app", f"quit Perdura, then move {location} to the Trash")
            )
    return UninstallPlan(tuple(removals), tuple(kept), tuple(manual))


def _print_plan(plan: UninstallPlan) -> None:
    if not plan.removals:
        print("Nothing of Perdura's to remove here.")
    for footprint in plan.removals:
        print(f"Remove: {footprint.label} {footprint.path}")
    _print_kept(plan)
    _print_manual(plan)


def _print_kept(plan: UninstallPlan) -> None:
    for label, path, reason in plan.kept:
        print(f"Keep: {label} {path} ({reason})")


def _print_manual(plan: UninstallPlan) -> None:
    if not plan.manual:
        return
    print("Perdura leaves these; remove them yourself if you want them gone:")
    for label, command in plan.manual:
        print(f"- {label}: {command}")


def _confirmed() -> bool:
    if not sys.stdin.isatty():
        print(
            "Refusing to uninstall without confirmation; rerun with --yes.",
            file=sys.stderr,
        )
        return False
    try:
        return typer.confirm("Remove these now?", default=False)
    except click_exceptions.Abort:
        return False


def uninstall_command(
    context: typer.Context,
    keep_data: bool = KEEP_DATA_OPTION,
    yes: bool = YES_OPTION,
) -> int:
    """List Perdura's footprints, confirm, then remove them."""
    instance_root = cli_dependencies(context).store_root
    holder = InstanceLock.read_live_holder(instance_lock_path(instance_root))
    if holder is not None:
        print(
            f"A Perdura Host (pid {holder.pid}) holds the Instance {instance_root}. "
            "Stop it, then run perdura uninstall again.",
            file=sys.stderr,
        )
        return 1
    plan = plan_uninstall(
        home=Path.home(), instance_root=instance_root, keep_data=keep_data
    )
    _print_plan(plan)
    if not yes and plan.removals and not _confirmed():
        print("Nothing was removed.")
        return 1
    for footprint in plan.removals:
        print(f"Removing: {footprint.label} {footprint.path}", flush=True)
        try:
            left = footprint.remove()
        except (OSError, RuntimeError) as error:
            print(
                f"Could not remove {footprint.label} {footprint.path}: {error}. "
                "Later footprints were left in place.",
                file=sys.stderr,
            )
            return 1
        if left is None:
            print(f"Removed: {footprint.label} {footprint.path}")
        else:
            print(f"Kept: {footprint.label} {footprint.path} ({left})")
    return 0


__all__ = ["plan_uninstall", "uninstall_command"]
