#!/usr/bin/env python3
"""Unused function, method, class and property gate for the source roots.

vulture scores an unused callable at 60 confidence, below the 80 the repository
runs it at for everything else, because a name it cannot see called may still
be reached dynamically. At 80 every uncalled function, method, class and
property is therefore invisible. This check runs vulture at 60 over the
``[tool.perdura.python-paths] source`` roots, with the ``[tool.vulture]``
excludes, keeps only those four kinds, and fails on any that the allowlist
does not name. Unused variables and attributes stay at 80: at 60 they are
mostly model fields and enum members read through serialization.

Framework entry points are recognized by their decorators (routes, Typer
commands and callbacks, pydantic validators and serializers). Every other
dynamic entry point -- a Protocol member a structural type must declare, a
standard-library or third-party override, a callable named by string -- is
listed in ``unused_callables_allowlist.toml`` under the reason that keeps it.
An allowlist entry vulture no longer reports is itself a failure, so the list
only shrinks with the code it describes.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

from vulture import Vulture

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
ALLOWLIST_PATH = Path(__file__).with_name("unused_callables_allowlist.toml")
MIN_CONFIDENCE = 60
JUDGED_KINDS = frozenset({"function", "method", "class", "property"})
FRAMEWORK_DECORATORS = (
    "@*router.*",
    "@*_router.*",
    "@*app.command",
    "@*app.callback",
    "@*app.exception_handler",
    "@field_validator",
    "@model_validator",
    "@field_serializer",
    "@model_serializer",
    "@computed_field",
    "@overload",
)


def _tool_tables() -> tuple[list[str], list[str]]:
    """The source roots and the vulture excludes, as absolute paths."""
    with (REPOSITORY_ROOT / "pyproject.toml").open("rb") as handle:
        tool = tomllib.load(handle)["tool"]
    roots = [
        str(REPOSITORY_ROOT / path)
        for path in tool["perdura"]["python-paths"]["source"]
    ]
    excludes = [str(REPOSITORY_ROOT / path) for path in tool["vulture"]["exclude"]]
    return roots, excludes


def _allowlist() -> set[str]:
    with ALLOWLIST_PATH.open("rb") as handle:
        document = tomllib.load(handle)
    entries: set[str] = set()
    for group in document["group"]:
        entries.update(group["names"])
    return entries


def main() -> int:
    roots, excludes = _tool_tables()
    scanner = Vulture(ignore_decorators=list(FRAMEWORK_DECORATORS))
    scanner.scavenge(roots, exclude=excludes)
    allowed = _allowlist()
    reported: set[str] = set()
    failures: list[str] = []
    for item in scanner.get_unused_code(min_confidence=MIN_CONFIDENCE):
        if item.typ not in JUDGED_KINDS:
            continue
        relative = Path(item.filename).resolve().relative_to(REPOSITORY_ROOT)
        key = f"{relative.as_posix()}:{item.name}"
        reported.add(key)
        if key not in allowed:
            failures.append(
                f"location={relative.as_posix()}:{item.first_lineno} "
                f"cause=unused {item.typ} '{item.name}' "
                "expected=delete it, or name its dynamic entry point in "
                f"{ALLOWLIST_PATH.relative_to(REPOSITORY_ROOT).as_posix()}"
            )
    failures.extend(
        f"location={ALLOWLIST_PATH.relative_to(REPOSITORY_ROOT).as_posix()} "
        f"cause=allowlist entry '{key}' is no longer reported "
        "expected=remove the entry"
        for key in sorted(allowed - reported)
    )
    for failure in failures:
        print(failure)
    if failures:
        return 1
    print(f"OK: no unused callable outside the allowlist ({len(allowed)} entries)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
