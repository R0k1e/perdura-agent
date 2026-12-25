#!/usr/bin/env python3
"""Unused function, method, class and property gate for the source roots.

vulture scores an unused callable at 60 confidence, below the 80 the repository
runs it at for everything else, because a name it cannot see called may still
be reached dynamically. At 80 every uncalled function, method, class and
property is therefore invisible. This check runs vulture at 60 over the
``[tool.perdura.python-paths] source`` roots, with the ``[tool.vulture]``
excludes, keeps only those four kinds, and fails on any that neither the
allowlist nor the shared released public ABI list names. Unused variables and
attributes stay at 80: at 60 they are mostly model fields and enum members read
through serialization.

Framework entry points are recognized by their decorators (routes, Typer
commands and callbacks, pydantic validators and serializers). Dynamic entry
points are listed in ``unused_callables_allowlist.toml`` (where an entry
vulture no longer reports fails the check). Released public ABI symbols without
an in-repo production consumer are listed once in ``released_public_abi.toml``
shared with ``audit_abi_reachability.py``, and every entry there is verified to
still exist in its module's AST.
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from vulture import Vulture  # noqa: E402

from tools.perdura_development.scripts.audits.released_public_abi import (  # noqa: E402
    RELEASED_PUBLIC_ABI_RELPATH,
    load_released_public_abi,
)

ALLOWLIST_RELPATH = Path(".github/ci/checks/unused_callables_allowlist.toml")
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


def _tool_tables(repository: Path) -> tuple[list[str], list[str]]:
    """The source roots and the vulture excludes, as absolute paths."""
    with (repository / "pyproject.toml").open("rb") as handle:
        tool = tomllib.load(handle)["tool"]
    roots = [
        str(repository / path) for path in tool["perdura"]["python-paths"]["source"]
    ]
    excludes = [
        str(repository / path) for path in tool.get("vulture", {}).get("exclude", [])
    ]
    return roots, excludes


def _allowlist(repository: Path) -> set[str]:
    allowlist_path = repository / ALLOWLIST_RELPATH
    if not allowlist_path.exists():
        return set()
    with allowlist_path.open("rb") as handle:
        document = tomllib.load(handle)
    entries: set[str] = set()
    for group in document.get("group", []):
        entries.update(group["names"])
    return entries


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository",
        type=Path,
        default=REPOSITORY_ROOT,
        help="check this checkout instead of the one holding this script",
    )
    args = parser.parse_args()
    repository = args.repository.resolve()

    roots, excludes = _tool_tables(repository)
    scanner = Vulture(ignore_decorators=list(FRAMEWORK_DECORATORS))
    scanner.scavenge(roots, exclude=excludes)
    allowed = _allowlist(repository)
    released = load_released_public_abi(repository)
    released_keys = released.vulture_keys()
    reported: set[str] = set()
    failures: list[str] = list(released.errors)

    for dup in sorted(allowed & released_keys):
        failures.append(
            f"location={ALLOWLIST_RELPATH.as_posix()} "
            f"cause=allowlist entry '{dup}' duplicates {RELEASED_PUBLIC_ABI_RELPATH.as_posix()} "
            "expected=keep released public ABI symbols only in released_public_abi.toml"
        )

    for item in scanner.get_unused_code(min_confidence=MIN_CONFIDENCE):
        if item.typ not in JUDGED_KINDS:
            continue
        relative = Path(item.filename).resolve().relative_to(repository)
        key = f"{relative.as_posix()}:{item.name}"
        reported.add(key)
        if key not in allowed and key not in released_keys:
            failures.append(
                f"location={relative.as_posix()}:{item.first_lineno} "
                f"cause=unused {item.typ} '{item.name}' "
                "expected=delete it, name its dynamic entry point in "
                f"{ALLOWLIST_RELPATH.as_posix()}, or name a released public ABI "
                f"symbol in {RELEASED_PUBLIC_ABI_RELPATH.as_posix()}"
            )
    failures.extend(
        f"location={ALLOWLIST_RELPATH.as_posix()} "
        f"cause=allowlist entry '{key}' is no longer reported "
        "expected=remove the entry"
        for key in sorted(allowed - reported)
    )
    for failure in failures:
        print(failure)
    if failures:
        return 1
    print(
        f"OK: no unused callable outside the allowlist "
        f"({len(allowed)} allowlist, {len(released.entries)} released ABI entries)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
