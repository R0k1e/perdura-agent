"""Refuse test access to private production names without importing test code.

Local test helpers may keep private state. Python's double-underscore protocol
names are public protocols. Everything else must use a public collaborator or
boundary; there is deliberately no baseline or private-access allowlist.
"""

from __future__ import annotations

import argparse
import ast
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

if __package__:
    from .repository_inventory import repository_inventory
else:
    from repository_inventory import repository_inventory

REPO_ROOT = Path(__file__).resolve().parents[4]


def parse_source(source: str, *, filename: str) -> ast.Module:
    """Parse source without emitting interpreter escape-sequence diagnostics."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        warnings.simplefilter("ignore", DeprecationWarning)
        return ast.parse(source, filename=filename)


def private(name: str) -> bool:
    """Single-underscore names are private; language protocols are not."""
    return name.startswith("_") and not (name.startswith("__") and name.endswith("__"))


def test_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if (
        len(parts) >= 5
        and parts[2] == "tests"
        and parts[3] == "fixtures"
        and parts[4] == "v0_1_4_plugins"
    ):
        return False
    return (
        len(parts) >= 4
        and parts[0] in {"packages", "apps"}
        and parts[2] == "tests"
        and parts[-1].endswith(".py")
    )


@dataclass(frozen=True, order=True)
class Finding:
    """One source location and its forbidden private target."""

    path: str
    line: int
    column: int
    name: str


class TestPrivateAccess(ast.NodeVisitor):
    """Check imports, attributes and literal reflection/patch targets.

    A helper's own fields are recognized from its declarations, rather than
    assuming every object called ``self`` belongs to the test. Aliases of
    imported test helpers and locally constructed test doubles stay test-owned.
    Unknown objects are checked conservatively.
    """

    def __init__(
        self,
        path: str,
        tree: ast.Module,
        helper_members: dict[str, set[str]] | None = None,
    ) -> None:
        self.path = path
        self.tree = tree
        self.findings: set[Finding] = set()
        self.local_classes = {
            node.name: node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
        }
        self.local_instances: dict[str, str] = {}
        self.classes: list[ast.ClassDef] = []
        self.helper_modules = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and node.module in {"helpers", "tests", "support"}
            for alias in node.names
        } | {
            alias.asname or alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name.startswith(("helpers.", "tests.", "support."))
        }
        self.literal_values: dict[str, ast.expr] = {
            target.id: node.value
            for node in ast.walk(tree)
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
            for target in (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
            if isinstance(target, ast.Name)
        }
        self.call_aliases = {
            alias.asname or alias.name: alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if alias.name in {"getattr", "setattr", "delattr", "hasattr", "patch"}
        }
        self.local_members = {
            name: {
                node.attr
                for node in ast.walk(cls)
                if isinstance(node, ast.Attribute)
                and isinstance(node.ctx, ast.Store)
                and isinstance(node.value, ast.Name)
                and node.value.id in {"self", "cls"}
            }
            | {
                node.name
                for node in cls.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            | {
                target.id
                for node in cls.body
                if isinstance(node, (ast.Assign, ast.AnnAssign))
                for target in (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                if isinstance(target, ast.Name)
            }
            for name, cls in self.local_classes.items()
        }
        self.local_members.update(helper_members or {})
        # Inherit only members proven to belong to test code. A production
        # base's private methods remain forbidden even on a local subclass.
        for _ in self.local_classes:
            for name, cls in self.local_classes.items():
                for base in cls.bases:
                    if isinstance(base, ast.Name):
                        self.local_members[name].update(
                            self.local_members.get(base.id, set())
                        )
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
                    for target in targets:
                        if isinstance(target, ast.Name):
                            self.local_instances[target.id] = value.func.id
            elif isinstance(node, ast.arg) and isinstance(node.annotation, ast.Name):
                self.local_instances[node.arg] = node.annotation.id

    def report(self, node: ast.expr | ast.stmt, name: str) -> None:
        self.findings.add(Finding(self.path, node.lineno, node.col_offset + 1, name))

    def owned(self, node: ast.expr, member: str) -> bool:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "super"
            and not node.args
            and self.classes
        ):
            return any(
                isinstance(base, ast.Name)
                and member in self.local_members.get(base.id, set())
                for base in self.classes[-1].bases
            )
        if not isinstance(node, ast.Name):
            return False
        if node.id in self.helper_modules:
            return True
        if node.id in {"self", "cls"} and self.classes:
            return member in self.local_members[self.classes[-1].name]
        cls = self.local_instances.get(node.id, node.id)
        return member in self.local_members.get(cls, set())

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.classes.append(node)
        self.generic_visit(node)
        self.classes.pop()

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        helper = module.startswith(("helpers", "tests", "conftest"))
        if not helper:
            for alias in node.names:
                if private(alias.name):
                    self.report(node, f"{module}.{alias.name}")

    def visit_Assign(self, node: ast.Assign) -> None:
        value = node.value
        cls = None
        if self.classes:
            if isinstance(value, ast.Name) and value.id in {"self", "cls"}:
                cls = self.classes[-1].name
            elif (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Attribute)
                and value.func.attr == "__new__"
                and value.args
                and isinstance(value.args[0], ast.Name)
                and value.args[0].id == "cls"
            ):
                cls = self.classes[-1].name
        if cls is not None:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.local_instances[target.id] = cls
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if private(node.attr) and not self.owned(node.value, node.attr):
            self.report(node, ast.unparse(node))
        self.generic_visit(node)

    def literal(self, node: ast.expr, seen: frozenset[str] = frozenset()) -> str | None:
        """Resolve literal aliases and concatenation without executing source."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name) and node.id not in seen:
            value = self.literal_values.get(node.id)
            if value is not None:
                return self.literal(value, seen | {node.id})
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self.literal(node.left, seen)
            right = self.literal(node.right, seen)
            if left is not None and right is not None:
                return left + right
        return None

    def visit_Call(self, node: ast.Call) -> None:
        function = node.func
        name = (
            function.id
            if isinstance(function, ast.Name)
            else function.attr
            if isinstance(function, ast.Attribute)
            else ""
        )
        name = self.call_aliases.get(name, name)
        targets: list[tuple[ast.expr, ast.expr | None]] = []
        if name in {"getattr", "setattr", "delattr", "hasattr", "object"}:
            if node.args:
                first = node.args[0]
                if self.literal(first) is not None:
                    targets.append((first, None))
                elif len(node.args) > 1:
                    targets.append((node.args[1], first))
                for keyword in node.keywords:
                    if keyword.arg in {"name", "attribute"}:
                        targets.append((keyword.value, first))
        elif name == "patch":
            if node.args:
                targets.append((node.args[0], None))
            targets.extend(
                (keyword.value, None)
                for keyword in node.keywords
                if keyword.arg == "target"
            )
        for argument, receiver in targets:
            target = self.literal(argument)
            if target is None:
                continue
            if target.startswith(("helpers.", "tests.", "support.", "conftest.")):
                continue
            if any(private(part) for part in target.split(".")) and not (
                receiver is not None and self.owned(receiver, target)
            ):
                self.report(argument, target)
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        # Executed sandbox/sitecustomize programs are still test code. Parse
        # their source as data; never import or execute the submitted program.
        if not isinstance(node.value, str) or "\n" not in node.value:
            return
        try:
            embedded = parse_source(node.value, filename=self.path)
        except SyntaxError:
            return
        ast.increment_lineno(embedded, node.lineno - 1)
        visitor = TestPrivateAccess(self.path, embedded)
        visitor.visit(embedded)
        self.findings.update(visitor.findings)


def helper_class_members(
    repository: Path,
    path: str,
    tree: ast.Module,
    active: frozenset[str] = frozenset(),
) -> dict[str, set[str]]:
    """Resolve imported helper classes from test source, without importing it."""
    members: dict[str, set[str]] = {}
    roots = (
        repository.joinpath(*PurePosixPath(path).parts[:3]),
        repository / "packages/perdura/tests",
    )
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level:
            continue
        module = node.module or ""
        if not module.startswith(("helpers.", "tests.")):
            continue
        for root in roots:
            source = root.joinpath(*module.split(".")).with_suffix(".py")
            if not source.is_file():
                continue
            relative = source.relative_to(repository).as_posix()
            if relative in active:
                break
            imported_tree = parse_source(
                source.read_text(encoding="utf-8"), filename=relative
            )
            inherited = helper_class_members(
                repository, relative, imported_tree, active | {relative}
            )
            imported = TestPrivateAccess(relative, imported_tree, inherited)
            for alias in node.names:
                declared = imported.local_members.get(alias.name)
                if declared is not None:
                    members[alias.asname or alias.name] = set(declared)
            break
    return members


def audit(repository: Path, paths: tuple[str, ...]) -> tuple[Finding, ...]:
    """Read each selected test and return stable source diagnostics."""
    findings: set[Finding] = set()
    for path in paths:
        if not test_path(path):
            continue
        tree = parse_source(
            (repository / path).read_text(encoding="utf-8"), filename=path
        )
        visitor = TestPrivateAccess(
            path, tree, helper_class_members(repository, path, tree)
        )
        visitor.visit(tree)
        findings.update(visitor.findings)
    return tuple(sorted(findings))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--repository", type=Path, default=REPO_ROOT)
    args = parser.parse_args()
    paths = tuple(args.paths) if args.paths else repository_inventory(args.repository)
    findings = audit(args.repository, paths)
    for finding in findings:
        print(
            f"{finding.path}:{finding.line}:{finding.column}: private test access: "
            f"{finding.name}; use a public boundary or injected collaborator",
            file=sys.stderr,
        )
    print(f"[check_test_private_access] found={len(findings)} allowlisted=0")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
