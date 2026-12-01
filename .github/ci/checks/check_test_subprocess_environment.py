#!/usr/bin/env python3
"""A test subprocess states its environment rather than inheriting the host.

Production hands a child a bounded environment at both launch boundaries
(`SANDBOX_ENV_ALLOWLIST`, `TASK_ENVIRONMENT_SEED_ENV_ALLOWLIST`), so a test that
launches a child with the whole host attached measures its subject through an
instrument the host can move. The sharpest case is a test of isolation itself:
an inherited `PYTHONPATH` makes the child resolve the host's sources, and the
test reports a leak that only its own launch created. That failure was carried
as a known false red for months, which is what a missing gate looks like.

Two things are rejected, because rejecting only the first is satisfiable by
writing the defect back out in full:

1. A launch with no `env=` at all.
2. A launch whose `env=` derives from the whole `os.environ` -- `dict(...)`,
   `.copy()`, `os.environ | {...}`. Naming a mapping does not bound it.

`PENDING_MIGRATION_ROOTS` is residue, not an allowance. A directory listed there
is owned by another phase, and the check fails once that directory holds no
findings, so the entry cannot outlive the migration it describes. An empty tuple
is the finished state. New directories never join it by default -- a file outside
every listed root is judged immediately.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]

TEST_ROOTS = (
    "packages/perdura/tests",
    "apps/perdura-cli/tests",
)

HELPER_MODULE = "packages/perdura/tests/helpers/subprocess_environment.py"

# Directories whose launches still inherit, owned by another phase. Removing an
# entry is the migration; the check demands removal once the entry is empty.
PENDING_MIGRATION_ROOTS: tuple[str, ...] = ()

# Qualified names that start a child process. Resolution follows the importing
# module's own bindings, so an aliased import is judged the same way, and a name
# that merely appears inside a string is not a call at all.
LAUNCHERS = frozenset(
    {
        "subprocess.run",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.Popen",
        "anyio.run_process",
        "anyio.open_process",
        "asyncio.create_subprocess_exec",
        "asyncio.create_subprocess_shell",
    }
)

_LAUNCHER_MODULES = frozenset(name.partition(".")[0] for name in LAUNCHERS) | {"os"}

_NO_ENVIRONMENT = "no env= argument, so the whole host is inherited"
_WHOLE_ENVIRONMENT = "env= derives from the whole os.environ"


class Finding:
    """One launch and what is wrong with it."""

    def __init__(self, relative_path: str, line: int, callee: str, reason: str) -> None:
        self.relative_path = relative_path
        self.line = line
        self.callee = callee
        self.reason = reason


def _module_bindings(tree: ast.Module) -> tuple[dict[str, str], dict[str, str]]:
    """Return local name to module, and local name to qualified attribute."""

    modules: dict[str, str] = {}
    attributes: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _LAUNCHER_MODULES:
                    modules[alias.asname or alias.name] = alias.name
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.module not in _LAUNCHER_MODULES:
            continue
        for alias in node.names:
            qualified = f"{node.module}.{alias.name}"
            if qualified in LAUNCHERS or qualified == "os.environ":
                attributes[alias.asname or alias.name] = qualified
    return modules, attributes


def _qualified_callee(
    node: ast.expr, modules: dict[str, str], attributes: dict[str, str]
) -> str | None:
    if isinstance(node, ast.Name):
        return attributes.get(node.id)
    if not isinstance(node, ast.Attribute):
        return None
    if not isinstance(node.value, ast.Name):
        return None
    module = modules.get(node.value.id)
    if module is None:
        return None
    return f"{module}.{node.attr}"


def _reads_whole_environment(
    expression: ast.expr, modules: dict[str, str], attributes: dict[str, str]
) -> bool:
    for node in ast.walk(expression):
        if isinstance(node, ast.Attribute) and node.attr == "environ":
            if isinstance(node.value, ast.Name) and modules.get(node.value.id) == "os":
                return True
        if isinstance(node, ast.Name) and attributes.get(node.id) == "os.environ":
            return True
    return False


def _findings_for(path: Path, relative_path: str) -> list[Finding]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError as error:
        raise SystemExit(
            f"check_test_subprocess_environment.py: cannot parse "
            f"{relative_path}: {error}"
        ) from error

    modules, attributes = _module_bindings(tree)
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = _qualified_callee(node.func, modules, attributes)
        if callee is None or callee not in LAUNCHERS:
            continue
        stated = next(
            (keyword for keyword in node.keywords if keyword.arg == "env"), None
        )
        if stated is None:
            findings.append(
                Finding(relative_path, node.lineno, callee, _NO_ENVIRONMENT)
            )
            continue
        if _reads_whole_environment(stated.value, modules, attributes):
            findings.append(
                Finding(relative_path, node.lineno, callee, _WHOLE_ENVIRONMENT)
            )
    return findings


def collect(repository_root: Path) -> list[Finding]:
    """Return every non-conforming launch under the declared test roots."""

    findings: list[Finding] = []
    for root in TEST_ROOTS:
        directory = repository_root / root
        if not directory.is_dir():
            raise SystemExit(
                "check_test_subprocess_environment.py: test root is missing; "
                f"root={root!r} repository_root={str(repository_root)!r}"
            )
        for path in sorted(directory.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            findings.extend(
                _findings_for(path, path.relative_to(repository_root).as_posix())
            )
    return findings


def _drained_roots(repository_root: Path, findings: list[Finding]) -> list[str]:
    """Return listed roots that exist and no longer hold a finding."""

    return [
        root
        for root in PENDING_MIGRATION_ROOTS
        if (repository_root / root).is_dir()
        and not any(
            finding.relative_path.startswith(f"{root}/") for finding in findings
        )
    ]


def main() -> int:
    findings = collect(REPOSITORY_ROOT)

    drained = _drained_roots(REPOSITORY_ROOT, findings)
    if drained:
        print(
            "[check_test_subprocess_environment] "
            f"{len(drained)} PENDING_MIGRATION_ROOTS entry/entries now hold no "
            "inheriting launch; delete them so the exemption cannot outlive the "
            "migration:",
            file=sys.stderr,
        )
        for root in drained:
            print(f"  {root}", file=sys.stderr)
        return 1

    judged = [
        finding
        for finding in findings
        if not any(
            finding.relative_path.startswith(f"{root}/")
            for root in PENDING_MIGRATION_ROOTS
        )
    ]
    if not judged:
        print(
            "[check_test_subprocess_environment] OK: every test subprocess states "
            f"its environment ({len(findings)} launch(es) pending migration under "
            f"{len(PENDING_MIGRATION_ROOTS)} listed root(s))."
        )
        return 0

    print(
        f"[check_test_subprocess_environment] {len(judged)} test subprocess "
        "launch(es) inherit the host environment:",
        file=sys.stderr,
    )
    for finding in judged:
        print(
            f"  {finding.relative_path}:{finding.line}  {finding.callee}  "
            f"-- {finding.reason}",
            file=sys.stderr,
        )
    print(
        f"\nPass env=subprocess_environment(...) from {HELPER_MODULE}. A variable "
        "the child genuinely needs is named at the call site; the host is not a "
        "default.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
