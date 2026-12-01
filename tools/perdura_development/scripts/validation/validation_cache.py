"""Machine-local build artifacts and exact-input successful Bandit checks."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import importlib.metadata
import json
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path

from bandit.core.config import BanditConfig
from bandit.core.utils import ConfigError
from declared_paths import existing_roots
from git_command import git_output
from packaging.requirements import Requirement
from pydantic import BaseModel, ConfigDict, ValidationError

REPO_ROOT = Path(__file__).resolve().parents[4]
_HELPER_ROOT = "tools/perdura_development/scripts/validation"


def validation_cache_root(repository: Path) -> Path:
    """Share disposable artifacts between worktrees without recording host paths."""
    common = git_output(
        repository, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).strip()
    return Path(common).resolve() / "perdura" / "validation" / "cache"


class BanditSuccess(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    digest: str
    stdout: str
    stderr: str


class InputDigest:
    """Length-delimited content, never mtimes or a previous Git tree alone."""

    def __init__(self) -> None:
        self._digest = hashlib.sha256()

    def add(self, name: str, content: bytes) -> None:
        for value in (name.encode(), content):
            self._digest.update(len(value).to_bytes(8, "big"))
            self._digest.update(value)

    def file(self, name: str, path: Path) -> None:
        if path.is_symlink():
            raise ValueError(f"cache input is a symlink: {name}")
        self.add(f"file/{name}", path.read_bytes())

    def hexdigest(self) -> str:
        return self._digest.hexdigest()


def _checker_inputs(digest: InputDigest) -> None:
    pending = ["bandit"]
    seen: set[str] = set()
    for distribution in importlib.metadata.distributions():
        if any(
            entry.group.startswith("bandit.") for entry in distribution.entry_points
        ):
            if distribution.metadata["Name"].lower() != "bandit":
                raise ValueError("external Bandit plugins require uncached execution")
    while pending:
        name = pending.pop()
        distribution = importlib.metadata.distribution(name)
        identity = distribution.metadata["Name"].lower().replace("_", "-")
        if identity in seen:
            continue
        seen.add(identity)
        if distribution.files is None:
            raise ValueError(f"installed checker has no file inventory: {identity}")
        for relative in sorted(distribution.files):
            # Console launchers carry a worktree's shebang; execution below uses
            # this interpreter's module instead. Bytecode is derived from source.
            if ".." in relative.parts or relative.suffix == ".pyc":
                continue
            digest.file(
                f"installed/{identity}/{relative}",
                Path(str(distribution.locate_file(relative))),
            )
        for requirement_text in distribution.requires or ():
            requirement = Requirement(requirement_text)
            if requirement.marker is None or requirement.marker.evaluate({"extra": ""}):
                pending.append(requirement.name)


def _bandit_digest(repository: Path, command: tuple[str, ...]) -> str:
    digest = InputDigest()
    digest.add("format", b"bandit-success-v1")
    digest.add("command", json.dumps(command).encode())
    digest.add(
        "runtime", repr((sys.version, platform.platform(), platform.machine())).encode()
    )
    digest.file("python", Path(sys.executable).resolve())
    # Explicit Python import overrides may change plugin resolution outside the
    # installed distributions whose bytes we can identify here.
    if os.environ.get("PYTHONPATH") or os.environ.get("PYTHONHOME"):
        raise ValueError("custom Python import environment requires uncached execution")
    _checker_inputs(digest)
    roots = existing_roots(("source",), repository)
    if any(not (repository / root).is_dir() for root in roots):
        raise ValueError("non-directory Bandit targets require uncached execution")
    names = (
        "pyproject.toml",
        "uv.lock",
        "mise.toml",
        ".bandit",
        f"{_HELPER_ROOT}/validation_cache.py",
        f"{_HELPER_ROOT}/declared_paths.py",
        f"{_HELPER_ROOT}/git_command.py",
    )
    # No exclude-standard: Bandit walks the actual source directories, including
    # ignored and untracked files. Git still owns path enumeration.
    paths = git_output(
        repository, "ls-files", "--cached", "--others", "-z", "--", *roots
    )
    configuration = BanditConfig(str(repository / "pyproject.toml"))
    included = configuration.get_option("include") or ["*.py"]
    if not isinstance(included, list) or not all(
        isinstance(item, str) for item in included
    ):
        raise ValueError("Bandit include patterns require uncached execution")
    scanned = {
        relative
        for relative in filter(None, paths.split("\0"))
        if Path(relative).name == ".bandit"
        or any(fnmatch.fnmatch(relative, pattern) for pattern in included)
    }
    for relative in sorted(set(names) | scanned):
        path = repository / relative
        if path.is_symlink() or any(
            parent.is_symlink() for parent in path.parents if parent != repository
        ):
            raise ValueError(f"cache input reaches a symlink: {relative}")
        if path.is_file():
            digest.file(relative, path)
        else:
            digest.add(f"absent/{relative}", b"")
    return digest.hexdigest()


def _read_success(path: Path, digest: str) -> BanditSuccess | None:
    try:
        result = BanditSuccess.model_validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return None
    return result if result.digest == digest else None


def atomic_publish(path: Path, payload: bytes) -> None:
    """Publish one complete record. Readers never observe a partial file."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(payload)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _publish_success(path: Path, success: BanditSuccess) -> None:
    atomic_publish(path, success.model_dump_json().encode())


def run_bandit(arguments: tuple[str, ...], repository: Path = REPO_ROOT) -> int:
    roots = existing_roots(("source",), repository)
    if arguments != ("-c", "pyproject.toml", "-r", *roots):
        raise ValueError(
            "cached Bandit requires the gate's declared source roots and policy"
        )
    command = (sys.executable, "-m", "bandit", *arguments)
    try:
        digest = _bandit_digest(repository, arguments)
    except (
        OSError,
        ValueError,
        ConfigError,
        importlib.metadata.PackageNotFoundError,
    ) as error:
        print(f"bandit_cache=bypass reason={error}", file=sys.stderr)
        return subprocess.run(command, cwd=repository, check=False).returncode
    path = validation_cache_root(repository) / "bandit" / f"{digest}.json"
    success = _read_success(path, digest)
    if success is not None:
        print(f"bandit_cache=hit digest={digest}", file=sys.stderr)
        sys.stdout.write(success.stdout)
        sys.stderr.write(success.stderr)
        return 0
    print(f"bandit_cache=miss digest={digest}", file=sys.stderr)
    completed = subprocess.run(
        command, cwd=repository, check=False, capture_output=True, text=True
    )
    sys.stdout.write(completed.stdout)
    sys.stderr.write(completed.stderr)
    if completed.returncode == 0:
        try:
            if _bandit_digest(repository, arguments) == digest:
                _publish_success(
                    path,
                    BanditSuccess(
                        digest=digest, stdout=completed.stdout, stderr=completed.stderr
                    ),
                )
        except (
            OSError,
            ValueError,
            ConfigError,
            importlib.metadata.PackageNotFoundError,
        ) as error:
            print(f"bandit_cache=not-published reason={error}", file=sys.stderr)
    return completed.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=("bandit",))
    parser.add_argument("-c", choices=("pyproject.toml",), required=True)
    parser.add_argument("-r", nargs="+", required=True)
    parsed = parser.parse_args()
    return run_bandit(("-c", parsed.c, "-r", *parsed.r))


if __name__ == "__main__":
    raise SystemExit(main())
