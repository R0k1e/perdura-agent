"""Reject tracked paths that collide on a case-insensitive filesystem.

Linux is case-sensitive, so `EventsTimeline.tsx` and `eventsTimeline.ts` are two
distinct modules there and every check passes. macOS and Windows are not: the
two names denote one filesystem entry, TypeScript resolves `./EventsTimeline` to
whichever file it finds first, and the build fails with an error that names a
missing export rather than the collision. A Linux-only CI cannot observe this,
so the constraint has to be enforced on the path names themselves.

Comparison ignores the module extension, because that is how a module specifier
resolves: `./x` matches `x.ts`, `x.tsx`, and `x.js` alike.
"""

from __future__ import annotations

import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Annotated

    from tools.perdura_development.scripts.validation.local_launch_contract import (
        LaunchEffect,
        local_launch_effect,
    )

from pydantic import TypeAdapter

_MODULE_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py"})
_INVENTORY_PATHS = TypeAdapter(tuple[str, ...])
_INVENTORY_SCRIPT = (
    Path(__file__).resolve().parents[3]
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
            "location=check_case_collisions._repository_paths "
            f"cause=Git inventory failed context=stderr={completed.stderr.strip()!r} "
            "expected=repository inventory command succeeds"
        )
    return _INVENTORY_PATHS.validate_json(completed.stdout)


def _resolution_key(path: str) -> str:
    candidate = Path(path)
    stem = (
        candidate.with_suffix("") if candidate.suffix in _MODULE_SUFFIXES else candidate
    )
    return str(stem).lower()


def find_collisions(paths: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for path in paths:
        grouped[_resolution_key(path)].append(path)
    return tuple(
        tuple(sorted(members))
        for members in grouped.values()
        if len({member.lower() for member in members}) < len(members)
        or len({Path(member).with_suffix("").name for member in members}) > 1
    )


def main() -> int:
    repo_root = Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            check=True,
        )
        .stdout.decode("utf-8")
        .strip()
    )
    collisions = find_collisions(_repository_paths(repo_root))
    if not collisions:
        print("[check_case_collisions] OK: no case-insensitive path collisions.")
        return 0
    for members in collisions:
        joined = "\n    ".join(members)
        print(
            "check_case_collisions: location=repository tree; "
            "reason=these tracked paths are one entry on a case-insensitive "
            f"filesystem (macOS, Windows);\n    {joined}\n"
            "  context=rename one so the names differ by more than case",
            file=sys.stderr,
        )
    print(
        f"check_case_collisions: {len(collisions)} collision group(s)",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
