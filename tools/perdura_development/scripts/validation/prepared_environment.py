"""Offline materialization of explicitly prepared worktree dependencies.

This entry deliberately uses only the standard library: Signetum invokes it
before a detached checkout has its application environment. Manifests are local
build inputs, not validation receipts. Runtime identity remains owned by the
Task-environment seed and Dashboard identity by DashboardReleaseInput.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from .local_launch_contract import LaunchEffect, local_launch_effect
else:
    from local_launch_contract import LaunchEffect, local_launch_effect


class PreparationMissing(ValueError):
    """The explicit preparation action has not supplied current inputs."""


_RUNTIME_IDENTITY_FILE = "perdura-prepared-runtime"


# Type-boundary rationale: this stdlib bootstrap runs before application
# dependencies exist. _manifest validates every field and rejects extras;
# importing Pydantic here would require the environment being materialized.
@dataclass(frozen=True)
class PreparedDependencies:
    identity: str
    source: str
    python: str


def _git(root: Path, *arguments: str) -> str:
    return subprocess.check_output(  # noqa: S603 -- fixed Git operation argv, no shell
        ("git", "-C", str(root), *arguments), text=True
    ).strip()


def preparation_root(root: Path) -> Path:
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return common / "perdura" / "preparation"


@contextmanager
def prepared_runtime_cache_lease(
    root: Path, *, exclusive: bool = False
) -> Iterator[Path]:
    """Cover consumer use or refuse maintenance while consumers are active."""
    preparation = preparation_root(root)
    preparation.mkdir(parents=True, exist_ok=True)
    with (preparation / "task-environments.lock").open("a+b") as stream:
        try:
            fcntl.flock(
                stream.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB if exclusive else fcntl.LOCK_SH,
            )
        except BlockingIOError as error:
            raise PreparationMissing(
                "The preparation runtime cache is in use"
            ) from error
        yield preparation / "task-environments"


def record_prepared_runtime(root: Path, cache_root: Path, entry: Path) -> None:
    """Record the cache identity this worktree actually prepared."""
    destination = _prepared_runtime_marker(root)
    key, _environment = entry.relative_to(cache_root).parts
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(f"{key}\n")
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _prepared_runtime_marker(root: Path) -> Path:
    git_directory = _git(root, "rev-parse", "--absolute-git-dir")
    return Path(git_directory) / _RUNTIME_IDENTITY_FILE


def protected_prepared_runtimes(root: Path, cache_root: Path) -> frozenset[str]:
    """Require proof of the runtime used by every extant Git worktree."""
    worktrees = (
        Path(field.removeprefix("worktree "))
        for field in _git(root, "worktree", "list", "--porcelain", "-z").split("\0")
        if field.startswith("worktree ")
    )
    protected: set[str] = set()
    for worktree in worktrees:
        if not worktree.exists():
            continue
        try:
            key = _prepared_runtime_marker(worktree).read_text(encoding="utf-8").strip()
            if Path(key).name != key or not key or not (cache_root / key).is_dir():
                raise ValueError("the recorded cache entry is unavailable")
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            raise PreparationMissing(
                f"Cannot prove the prepared runtime for {worktree}: {error}"
            ) from error
        protected.add(key)
    return frozenset(protected)


def dependency_identity(root: Path) -> str:
    paths = {
        "uv.lock",
        "pyproject.toml",
        "package.json",
        "package-lock.json",
        ".pre-commit-config.yaml",
        "mise.toml",
        "apps/dashboard-desktop/src-tauri/Cargo.lock",
    }
    tracked = _git(
        root,
        "ls-files",
        "packages/*/pyproject.toml",
        "apps/*/pyproject.toml",
        "**/package.json",
        "**/package-lock.json",
    )
    paths.update(tracked.splitlines())
    digest = hashlib.sha256()
    digest.update(
        f"{sys.version_info[:3]}:{platform.machine()}:{sys.platform}".encode()
    )
    for relative in sorted(paths):
        path = root / relative
        if path.is_file():
            digest.update(relative.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def _manifest(path: Path) -> PreparedDependencies:
    payload: object = json.loads(path.read_text())
    if not isinstance(payload, dict) or set(payload) != {
        "identity",
        "source",
        "python",
    }:
        raise PreparationMissing("Invalid prepared dependency manifest")
    identity, source, python = (
        payload.get("identity"),
        payload.get("source"),
        payload.get("python"),
    )
    if (
        not isinstance(identity, str)
        or not isinstance(source, str)
        or not isinstance(python, str)
    ):
        raise PreparationMissing("Invalid prepared dependency identity types")
    if not identity or not source or not python:
        raise PreparationMissing("Invalid prepared dependency identity fields")
    if not Path(source).is_absolute():
        raise PreparationMissing("Prepared dependency source must be absolute")
    return PreparedDependencies(identity, source, python)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed cp argv copies already prepared bytes into an independent target; neither source nor target is executed.",
)
def copy_prepared_tree(source: Path, target: Path) -> None:
    """Clone independent mutable consumers, using CoW where the OS supports it."""
    if target.exists() or target.is_symlink():
        raise ValueError(f"Prepared target is already occupied: {target}")
    if sys.platform == "darwin":
        command = ("cp", "-cR", str(source), str(target))
    else:
        command = ("cp", "-a", "--reflink=auto", str(source), str(target))
    subprocess.run(command, check=True)  # noqa: S603 -- fixed cp argv, no shell
    # A CoW clone preserves old file times. System scratch cleaners must see
    # these bytes as newly materialized, including modules not imported yet.
    os.utime(target, follow_symlinks=False)
    for directory, directories, files in os.walk(target, followlinks=False):
        for name in (*directories, *files):
            os.utime(Path(directory) / name, follow_symlinks=False)


def _rebind_environment(root: Path, source: str) -> None:
    environment = root / ".venv"
    old = source.encode()
    new = str(root).encode()
    candidates = [environment / "pyvenv.cfg"]
    candidates.extend((environment / "bin").iterdir())
    for site in (environment / "lib").glob("python*/site-packages"):
        candidates.extend(site.glob("*.pth"))
        candidates.extend(site.glob("*.dist-info/direct_url.json"))
    for path in candidates:
        if path.is_symlink() or not path.is_file():
            continue
        content = path.read_bytes()
        if b"\0" not in content and old in content:
            path.write_bytes(content.replace(old, new))


def publish_dependencies(root: Path) -> Path:
    identity = dependency_identity(root)
    destination = preparation_root(root) / "dependencies" / identity
    if (destination / "manifest.json").is_file():
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="prepare-", dir=destination.parent
    ) as directory:
        staging = Path(directory) / "artifact"
        staging.mkdir()
        for relative in (".venv", "node_modules", "apps/dashboard-web/node_modules"):
            source = root / relative
            if source.is_dir() and not source.is_symlink():
                target = staging / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                copy_prepared_tree(source, target)
        manifest = PreparedDependencies(identity, str(root), platform.python_version())
        (staging / "manifest.json").write_text(
            json.dumps(manifest.__dict__, sort_keys=True)
        )
        try:
            staging.rename(destination)
        except OSError as error:
            if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                raise
            if _manifest(destination / "manifest.json").identity != identity:
                raise PreparationMissing(
                    "Concurrent preparation published a different identity"
                ) from None
    return destination


def materialize_dependencies(root: Path) -> Path:
    for relative in (".venv", "node_modules", "apps/dashboard-web/node_modules"):
        if (root / relative).is_symlink():
            raise PreparationMissing(
                f"Prepared dependencies must be independent trees, not symlinks: {relative}"
            )
    identity = dependency_identity(root)
    artifact = preparation_root(root) / "dependencies" / identity
    try:
        manifest = _manifest(artifact / "manifest.json")
    except (OSError, ValueError) as error:
        raise PreparationMissing(
            "Dependency preparation is missing or stale; run mise exec -- just prepare"
        ) from error
    if manifest.identity != identity or manifest.python != platform.python_version():
        raise PreparationMissing(
            "Prepared dependency toolchain does not match this checkout"
        )
    local = root / ".cache" / "prepared-dependencies.json"
    if local.is_file() and (root / ".venv/bin/python").is_file():
        try:
            current = _manifest(local)
        except (OSError, ValueError):
            current = None
        if (
            current is not None
            and current.identity == identity
            and current.source == str(root)
        ):
            return artifact
    if (root / ".venv").exists():
        raise PreparationMissing(
            "Existing worktree dependencies are not qualified; run mise exec -- just prepare"
        )
    for relative in (".venv", "node_modules", "apps/dashboard-web/node_modules"):
        source = artifact / relative
        target = root / relative
        if source.is_dir() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            copy_prepared_tree(source, target)
    _rebind_environment(root, manifest.source)
    mark_dependencies(root)
    return artifact


def require_rebuildable(root: Path) -> None:
    """Refuse to rebuild into a tree whose working files differ from its index.

    A rebuild derives its outputs from the judged sources; a staged merge
    resolution is that source, an unstaged or untracked file is not.
    """
    status = _git(root, "status", "--porcelain=v1", "--untracked-files=normal")
    unjudged = [
        line for line in status.splitlines() if line[:2] == "??" or line[1:2] != " "
    ]
    if unjudged:
        raise PreparationMissing(
            "Stale preparation cannot be rebuilt in a dirty tree; commit or stage "
            f"the changes first: {unjudged[:5]}"
        )


def report_rebuild(part: str, cause: str, started: float) -> None:
    print(
        f"prepare-rebuild part={part} cause={json.dumps(cause)} "
        f"elapsed_seconds={time.monotonic() - started:.3f}",
        file=sys.stderr,
    )


def rebuild_environment(root: Path, cause: str) -> None:
    """Sync the application environment from the tree's own lockfile."""
    require_rebuildable(root)
    started = time.monotonic()
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}
    }
    completed = subprocess.run(  # noqa: S603 -- fixed uv argv, no shell
        (
            "uv",
            "sync",
            "--locked",
            "--all-extras",
            "--dev",
            "--project",
            str(root),
        ),
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )
    if completed.returncode != 0:
        raise PreparationMissing(
            "Rebuilding the stale environment failed: "
            + (completed.stdout + completed.stderr).strip()[-2000:]
        )
    report_rebuild("environment", cause, started)


def materialize_or_rebuild(root: Path) -> Path | None:
    """Materialize prepared dependencies, or rebuild the environment they lack.

    Returns the artifact when one was materialized, and None after a rebuild:
    the gate's prepare check then completes and publishes the dependencies.
    """
    try:
        return materialize_dependencies(root)
    except PreparationMissing as error:
        rebuild_environment(root, str(error))
        return None


def mark_dependencies(root: Path) -> None:
    destination = root / ".cache" / "prepared-dependencies.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    manifest = PreparedDependencies(
        dependency_identity(root), str(root), platform.python_version()
    )
    destination.write_text(json.dumps(manifest.__dict__, sort_keys=True))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("materialize", "publish"))
    parser.add_argument("--worktree", type=Path, default=Path.cwd())
    parser.add_argument(
        "--rebuild-stale",
        action="store_true",
        help="rebuild stale dependencies from the tree's lockfile instead of refusing",
    )
    arguments = parser.parse_args()
    root = arguments.worktree.resolve()
    try:
        if arguments.operation == "publish":
            artifact = publish_dependencies(root)
            mark_dependencies(root)
        elif arguments.rebuild_stale:
            artifact = materialize_or_rebuild(root)
        else:
            artifact = materialize_dependencies(root)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"prepared-environment: {error}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "status": "prepared" if artifact is not None else "rebuilt",
                "artifact": None if artifact is None else str(artifact),
                "worktree": str(root),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
