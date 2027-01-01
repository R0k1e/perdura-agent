"""On-demand installation of the Python dependencies a Plugin declares.

Perdura ships without the heavy SDKs only some Plugins need (the browser's
Playwright, Feishu's `lark-oapi`). A Plugin declares them in `plugin.json`
(`python_dependencies`); admission only checks that they import. This module is
the one place that installs them, into an Instance-owned directory
(`instance_plugin_python_root`) so a sealed or read-only runtime stays
untouched. The Host and every CLI invocation append that directory to their
import path through `activate_plugin_python_site`.
"""

from __future__ import annotations

import fcntl
import importlib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.plugin.manifest import PluginManifest, PluginPythonDependency
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_plugin_python_root,
    instance_replaced_plugin_python_root,
)
from perdura.infra.runtime.instance_cache import hold_staging_directory
from perdura.primitive.text_redaction import sanitize_diagnostic_text

#: The command that provisions what a package needs beyond its Python files,
#: keyed by distribution name. Playwright downloads its Chromium separately.
_PROVISIONING_COMMANDS: Mapping[str, tuple[str, ...]] = {
    "playwright": ("-m", "playwright", "install", "chromium"),
}

_INSTALL_TIMEOUT_SECONDS = 1800.0
_STDERR_TAIL_CHARS = 2000

CommandRunner = Callable[..., "subprocess.CompletedProcess[str]"]


class PluginDependencyInstallError(RuntimeError):
    """A Plugin's Python dependencies could not be installed."""


@dataclass(frozen=True)
class PluginDependencyInstallResult:
    """What one installation put where."""

    root: Path
    requirements: tuple[str, ...]
    provisioned: tuple[str, ...]


def install_command_for(plugin_name: str) -> str:
    """The CLI command that installs one Plugin's declared dependencies."""

    return f"perdura plugin-deps install {plugin_name}"


def requirement_spec(dependency: PluginPythonDependency) -> str:
    """The installer requirement for one declared dependency."""

    return f"{dependency.package}{dependency.version}"


def activate_plugin_python_site(instance_dir: Path) -> Path:
    """Make the Instance's installed Plugin dependencies importable.

    The directory is appended, so a package the runtime ships always wins over
    an installed copy of the same name. It is also published through
    ``PYTHONPATH`` so the Host's own child interpreters (admission, probes)
    resolve the same dependencies. Nothing happens until something was
    installed there.
    """

    root = instance_plugin_python_root(instance_dir)
    if instance_replaced_plugin_python_root(instance_dir).is_dir():
        # A killed installation left replaced packages behind; a running one
        # is mid-swap and finishes or removes them itself.
        with suppress(PluginDependencyInstallError), _one_installation(instance_dir):
            pass
    if not root.is_dir():
        return root
    text = str(root)
    if text not in sys.path:
        sys.path.append(text)
    existing = os.environ.get("PYTHONPATH", "")
    entries = existing.split(os.pathsep) if existing else []
    if text not in entries:
        os.environ["PYTHONPATH"] = os.pathsep.join([*entries, text])
    importlib.invalidate_caches()
    return root


@contextmanager
def _one_installation(instance_dir: Path) -> Iterator[None]:
    """Keep every other installer of this Instance out, in any process.

    The lock is the operating system's, so a process that dies gives it back.
    Packages such a process had moved aside to publish a copy are restored if
    the replacement never landed, or removed if it did.
    """

    root = instance_plugin_python_root(instance_dir)
    replaced = instance_replaced_plugin_python_root(instance_dir)
    root.parent.mkdir(parents=True, exist_ok=True)
    with root.with_name(f"{root.name}.lock").open("w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise PluginDependencyInstallError(
                "another installation of Plugin dependencies is running in this "
                "Instance; start this one when that one has finished"
            ) from error
        if replaced.is_dir():
            if root.is_dir():
                shutil.rmtree(replaced)
            else:
                replaced.rename(root)
        yield


@contextmanager
def _published_whole(instance_dir: Path) -> Iterator[Path]:
    """Give a copy of the installed packages that replaces them once it is whole.

    An installer that is killed leaves its staging copy under the Instance cache
    area `plugin-python`, which the next Host start reclaims, and `root` intact.
    """

    root = instance_plugin_python_root(instance_dir)
    replaced = instance_replaced_plugin_python_root(instance_dir)
    try:
        staging = hold_staging_directory(
            instance_cache_root(instance_dir), "plugin-python", "install"
        )
        with staging as copy:
            try:
                try:
                    if root.is_dir():
                        shutil.copytree(root, copy, symlinks=True)
                    else:
                        copy.mkdir(parents=True)
                except (OSError, shutil.Error) as error:
                    raise PluginDependencyInstallError(
                        f"preparing a copy of Plugin dependencies failed: {error}"
                    ) from error
                yield copy
                moved_aside = False
                try:
                    if root.is_dir():
                        root.rename(replaced)
                        moved_aside = True
                    copy.rename(root)
                except OSError as error:
                    if moved_aside and not root.exists() and replaced.is_dir():
                        replaced.rename(root)
                    raise PluginDependencyInstallError(
                        f"publishing installed Plugin dependencies failed: {error}"
                    ) from error
            finally:
                shutil.rmtree(copy, ignore_errors=True)
    except OSError as error:
        raise PluginDependencyInstallError(
            f"preparing a copy of Plugin dependencies failed: {error}"
        ) from error
    shutil.rmtree(replaced, ignore_errors=True)


def install_plugin_python_dependencies(
    *,
    instance_dir: Path,
    plugin: PluginManifest,
    run: CommandRunner = subprocess.run,
    on_provisioning: Callable[[], object] | None = None,
) -> PluginDependencyInstallResult:
    """Install every Python dependency `plugin` declares into the Instance.

    Uses the uv the Host already requires, targeting the running interpreter so
    the wheels match it. `on_provisioning` hears that the packages are in place
    and what they need beyond them is being fetched. Raises
    `PluginDependencyInstallError` naming what failed or that another
    installation is running; the Instance directory holds only what uv completed.
    """

    dependencies = plugin.python_dependencies
    if not dependencies:
        raise PluginDependencyInstallError(
            f"Plugin {plugin.name!r} declares no Python dependencies to install"
        )
    uv = shutil.which("uv")
    if uv is None:
        raise PluginDependencyInstallError(
            "uv is not on PATH; install uv, then run "
            f"`{install_command_for(plugin.name)}` again"
        )
    root = instance_plugin_python_root(instance_dir)
    requirements = tuple(requirement_spec(dependency) for dependency in dependencies)
    provisioned: list[str] = []
    with _one_installation(instance_dir):
        with _published_whole(instance_dir) as target:
            _run_checked(
                run,
                (
                    uv,
                    "--no-config",
                    "pip",
                    "install",
                    "--python",
                    sys.executable,
                    "--target",
                    str(target),
                    "--",
                    *requirements,
                ),
                what=f"installing {', '.join(requirements)}",
                env=None,
            )
        activate_plugin_python_site(instance_dir)
        for dependency in dependencies:
            provisioning = _PROVISIONING_COMMANDS.get(dependency.package)
            if provisioning is None:
                continue
            if on_provisioning is not None:
                on_provisioning()
            _run_checked(
                run,
                (sys.executable, *provisioning),
                what=f"provisioning {dependency.package} "
                f"({' '.join(provisioning[2:])})",
                env=dict(os.environ),
            )
            provisioned.append(dependency.package)
    return PluginDependencyInstallResult(
        root=root,
        requirements=requirements,
        provisioned=tuple(provisioned),
    )


def _run_checked(
    run: CommandRunner,
    argv: Sequence[str],
    *,
    what: str,
    env: Mapping[str, str] | None,
) -> None:
    try:
        completed = run(
            list(argv),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_INSTALL_TIMEOUT_SECONDS,
            env=None if env is None else dict(env),
        )
    except (TimeoutError, subprocess.TimeoutExpired) as error:
        raise PluginDependencyInstallError(
            f"{what} did not finish within {_INSTALL_TIMEOUT_SECONDS / 60:g} minutes "
            "and was stopped. Check the network connection, then install again."
        ) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise PluginDependencyInstallError(
            sanitize_diagnostic_text(f"{what} failed: {error}")
        ) from error
    if completed.returncode != 0:
        # An installer names its package index, which may carry a password.
        detail = sanitize_diagnostic_text(
            completed.stderr or completed.stdout or ""
        ).strip()
        raise PluginDependencyInstallError(
            f"{what} failed with exit code {completed.returncode}: "
            f"{detail[-_STDERR_TAIL_CHARS:]}"
        )


__all__ = [
    "PluginDependencyInstallError",
    "PluginDependencyInstallResult",
    "activate_plugin_python_site",
    "install_command_for",
    "install_plugin_python_dependencies",
    "requirement_spec",
]
