"""Reject two test files pytest would import under one module name.

pytest's default `prepend` import mode imports a test file that is not inside a
package by its base name, after putting its directory first on `sys.path`. Two
such files named alike in different directories therefore claim one module
name: whichever is collected second fails with `import file mismatch`, but only
in a run that collects both. A member that runs only its own file passes, and
the full run at final is the first to see it. A file inside packages is named
by its dotted path from the outermost package directory, so only equal dotted
names collide.

With paths, this judges those test files against every test file; without,
it judges every test file.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Annotated

    from tools.perdura_development.scripts.validation.local_launch_contract import (
        LaunchEffect,
        local_launch_effect,
    )

from pydantic import TypeAdapter

REPO_ROOT = Path(__file__).resolve().parents[3]
_INVENTORY_PATHS = TypeAdapter(tuple[str, ...])
_INVENTORY_SCRIPT = (
    REPO_ROOT
    / "tools"
    / "perdura_development"
    / "scripts"
    / "validation"
    / "repository_inventory.py"
)


def _repository_paths(
    repo_root: Path,
) -> Annotated[
    tuple[str, ...],
    local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="The fixed --no-sync inventory command only reads tracked paths and cannot bootstrap dependencies.",
    ),
]:
    completed = subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "python",
            str(_INVENTORY_SCRIPT),
            "--repository",
            str(repo_root),
            "--view",
            "index",
        ],
        cwd=repo_root,
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "location=check_test_module_names._repository_paths "
            f"cause=Git inventory failed context=stderr={completed.stderr.strip()!r} "
            "expected=repository inventory command succeeds"
        )
    return _INVENTORY_PATHS.validate_json(completed.stdout)


def _pytest_settings(repo_root: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The configured test paths and test file patterns."""
    configuration = tomllib.loads((repo_root / "pyproject.toml").read_text())
    options = configuration["tool"]["pytest"]["ini_options"]
    return tuple(options["testpaths"]), tuple(
        options.get("python_files", ["test_*.py"])
    )


def _is_test_file(path: PurePosixPath, patterns: tuple[str, ...]) -> bool:
    return path.suffix == ".py" and any(path.match(pattern) for pattern in patterns)


def module_name(path: PurePosixPath, packages: frozenset[PurePosixPath]) -> str:
    """The name pytest's prepend import mode gives this file."""
    parts = [path.stem]
    directory = path.parent
    while directory in packages:
        parts.append(directory.name)
        directory = directory.parent
    return ".".join(reversed(parts))


def collisions(
    inventory: tuple[str, ...],
    testpaths: tuple[str, ...],
    patterns: tuple[str, ...],
    judged: tuple[str, ...] | None,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Module names claimed by more than one test file that a judged file holds."""
    paths = tuple(PurePosixPath(entry) for entry in inventory)
    packages = frozenset(path.parent for path in paths if path.name == "__init__.py")
    by_name: dict[str, list[str]] = defaultdict(list)
    for path in paths:
        if not any(
            path == PurePosixPath(root) or PurePosixPath(root) in path.parents
            for root in testpaths
        ):
            continue
        if _is_test_file(path, patterns):
            by_name[module_name(path, packages)].append(path.as_posix())
    selected = None if judged is None else frozenset(judged)
    return tuple(
        (name, tuple(sorted(files)))
        for name, files in sorted(by_name.items())
        if len(files) > 1 and (selected is None or selected.intersection(files))
    )


def main(argv: list[str]) -> int:
    inventory = _repository_paths(REPO_ROOT)
    testpaths, patterns = _pytest_settings(REPO_ROOT)
    found = collisions(inventory, testpaths, patterns, tuple(argv) if argv else None)
    for name, files in found:
        print(
            "location=check_test_module_names "
            f"cause=test files share the pytest module name {name!r} "
            f"context=files={list(files)} "
            "expected=a unique file name, or both directories made packages",
            file=sys.stderr,
        )
    print(f"[check_test_module_names] collisions={len(found)}")
    return int(bool(found))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
