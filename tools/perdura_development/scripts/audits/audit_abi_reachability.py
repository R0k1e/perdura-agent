"""Report ABI public symbols that no in-repo consumer can reach.

Seeds are ABI symbols named anywhere under the production consumer roots.
Edges are ABI-internal references: a symbol's definition body naming another
ABI symbol. Reachability is the transitive closure over those edges, so a type
that is only ever mentioned by another ABI declaration stays live exactly when
that declaration is itself reachable.

Private module-level names participate in the graph even though they are never
reported, because a private TypeAdapter or registry is a legitimate way for a
public union to be consumed.

Exit code is 0 for a report. With --fail-on-findings the run is a gate: any
public symbol no production consumer reaches fails it. The recorded backlog
that used to excuse such a symbol is gone. A member is not judged against the
whole graph directly; `quality_gate.sh` runs this gate under
`ratchet.py`, which compares this tree's findings with the same findings on the
workspace's base, so the excuse is computed from the base rather than committed
to the tree.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.perdura_development.scripts.audits.released_public_abi import (  # noqa: E402
    load_released_public_abi,
)

_ABI_SUBPATH = "packages/perdura-abi/src/perdura/abi"
_CONSUMER_SUBPATHS = (
    "packages/perdura/src",
    "apps",
    "packages/perdura-sdk/src",
    "tools/perdura_development/scripts",
)
_TEST_SUBPATHS = ("packages/perdura/tests",)


@dataclass(frozen=True)
class AuditTree:
    """The checkout being audited, which is not always the one holding this file.

    The gate's own tests need a tree they may write an unreachable symbol into,
    and writing that symbol into this checkout would be visible to everything
    else running against it -- the validation receipt hashes the working tree,
    so a probe module appearing for the duration of one test invalidated
    receipts published by another.
    """

    repository: Path

    @property
    def abi_root(self) -> Path:
        return self.repository / _ABI_SUBPATH

    @property
    def consumer_roots(self) -> tuple[Path, ...]:
        return tuple(self.repository / sub for sub in _CONSUMER_SUBPATHS)

    @property
    def test_roots(self) -> tuple[Path, ...]:
        return tuple(self.repository / sub for sub in _TEST_SUBPATHS)


_IDENTIFIER = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")
_ALL_BLOCK = re.compile(r"__all__\s*=\s*\[[^\]]*\]", re.DOTALL)


@dataclass(frozen=True)
class SymbolDefinition:
    name: str
    path: Path
    line: int
    kind: str
    public: bool


def _module_level_name(node: ast.stmt) -> tuple[str, str] | None:
    if isinstance(node, ast.ClassDef):
        return node.name, "class"
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return node.name, "func"
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id, "const"
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id != "__all__":
                return target.id, "alias"
    return None


def _module_name(path: Path, abi_root: Path) -> str:
    parts = path.relative_to(abi_root).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(("perdura", "abi", *parts))


def _bindings(tree: ast.Module, module: str, *, package: bool) -> dict[str, str]:
    bindings: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = module.split(".") if package else module.split(".")[:-1]
                base = ".".join((*parent[: len(parent) - node.level + 1], base)).rstrip(
                    "."
                )
            for alias in node.names:
                bindings[alias.asname or alias.name] = f"{base}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bindings[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
    return bindings


def _references(source: str, bindings: dict[str, str], universe: set[str]) -> set[str]:
    references: set[str] = set()
    # Include quoted annotations as well as ordinary expressions, but resolve
    # each spelling through this module's own definitions and import bindings.
    for spelling in re.findall(
        r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", source
    ):
        head, _, tail = spelling.partition(".")
        target = bindings.get(head)
        if target is not None:
            qualified = f"{target}.{tail}" if tail else target
            while qualified:
                if qualified in universe:
                    references.add(qualified)
                    break
                qualified = qualified.rpartition(".")[0]
    return references


def collect_definitions(
    tree_under_audit: AuditTree,
) -> tuple[dict[str, SymbolDefinition], dict[str, set[str]]]:
    definitions: dict[str, SymbolDefinition] = {}
    bodies: dict[str, tuple[str, dict[str, str]]] = {}
    imported_edges: dict[str, set[str]] = {}
    abi_root = tree_under_audit.abi_root
    paths = sorted(p for p in abi_root.rglob("*.py") if "__pycache__" not in str(p))
    for path in paths:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        lines = source.splitlines()
        module = _module_name(path, abi_root)
        bindings = _bindings(tree, module, package=path.name == "__init__.py")
        for node in tree.body:
            named = _module_level_name(node)
            if named is not None:
                bindings[named[0]] = f"{module}.{named[0]}"
        for local, target in bindings.items():
            identity = f"{module}.{local}"
            if target.startswith("perdura.abi.") and target != identity:
                definitions[identity] = SymbolDefinition(
                    name=local, path=path, line=1, kind="import", public=False
                )
                imported_edges[identity] = {target}
        for node in tree.body:
            named = _module_level_name(node)
            if named is None:
                continue
            name, kind = named
            identity = f"{module}.{name}"
            definitions[identity] = SymbolDefinition(
                name=name,
                path=path,
                line=node.lineno,
                kind=kind,
                public=not name.startswith("_"),
            )
            end_line = getattr(node, "end_lineno", node.lineno)
            body = "\n".join(lines[node.lineno - 1 : end_line])
            bodies[identity] = body, bindings
    universe = set(definitions)
    edges = {
        identity: _references(body, bindings, universe) - {identity}
        for identity, (body, bindings) in bodies.items()
    }
    edges.update(imported_edges)
    return definitions, edges


def _referenced_symbols(roots: tuple[Path, ...], symbols: set[str]) -> set[str]:
    seen: set[str] = set()
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("*.py"):
            if "__pycache__" in str(path):
                continue
            text = _ALL_BLOCK.sub("", path.read_text(encoding="utf-8"))
            tree = ast.parse(text, filename=str(path))
            bindings = _bindings(tree, "", package=False)
            # An explicit import is itself a production reference, as before.
            seen.update(set(bindings.values()) & symbols)
            seen.update(_references(text, bindings, symbols))
    return seen


def _closure(seeds: set[str], edges: dict[str, set[str]]) -> set[str]:
    reached = set(seeds)
    pending = deque(seeds)
    while pending:
        current = pending.popleft()
        for successor in edges.get(current, frozenset()):
            if successor not in reached:
                reached.add(successor)
                pending.append(successor)
    return reached


def symbol_key(definition: SymbolDefinition, tree_under_audit: AuditTree) -> str:
    """Identify a symbol by ABI-relative path and name, never by line number."""
    relative = definition.path.relative_to(tree_under_audit.abi_root)
    return f"{relative.as_posix()}:{definition.name}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--fail-on-findings",
        action="store_true",
        help="exit non-zero when any public symbol lacks a production consumer",
    )
    parser.add_argument(
        "--repository",
        type=Path,
        default=REPO_ROOT,
        help="audit this checkout instead of the one holding this script",
    )
    args = parser.parse_args()
    tree_under_audit = AuditTree(repository=args.repository.resolve())
    if not tree_under_audit.abi_root.is_dir():
        parser.error(
            f"--repository {args.repository} holds no ABI package at {_ABI_SUBPATH}"
        )

    definitions, body_identifiers = collect_definitions(tree_under_audit)
    universe = set(definitions)
    edges = {name: idents & universe for name, idents in body_identifiers.items()}
    public = {name for name, d in definitions.items() if d.public}

    released = load_released_public_abi(tree_under_audit.repository)
    if released.errors:
        for error in released.errors:
            print(error)
        return 1
    released_seeds = released.abi_module_identities() & universe

    production_seeds = _referenced_symbols(tree_under_audit.consumer_roots, universe)
    test_seeds = _referenced_symbols(tree_under_audit.test_roots, universe)

    live = _closure(production_seeds | released_seeds, edges)
    live_or_test = _closure(production_seeds | released_seeds | test_seeds, edges)

    dead = sorted(public - live_or_test)
    test_only = sorted((live_or_test - live) & public)

    grouped: dict[Path, list[SymbolDefinition]] = defaultdict(list)
    for name in dead:
        grouped[definitions[name].path].append(definitions[name])

    print(f"public ABI symbols: {len(public)}")
    print(f"reachable from production: {len(live & public)}")
    print(f"reachable only via tests: {len(test_only)}")
    print(f"unreachable: {len(dead)}")

    if dead:
        print("\n=== UNREACHABLE ===")
        for path in sorted(grouped, key=lambda p: (-len(grouped[p]), str(p))):
            rel = path.relative_to(tree_under_audit.repository)
            print(f"\n{rel}  ({len(grouped[path])})")
            for definition in sorted(grouped[path], key=lambda d: d.line):
                print(
                    f"  {definition.line:>5}  {definition.kind:<5}  {definition.name}"
                )

    if test_only:
        print("\n=== REACHABLE ONLY VIA TESTS ===")
        for name in test_only:
            definition = definitions[name]
            rel = definition.path.relative_to(tree_under_audit.repository)
            print(f"  {rel}:{definition.line}  {definition.kind:<5}  {definition.name}")

    if not args.fail_on_findings:
        return 0

    if not dead and not test_only:
        print("\nevery public ABI symbol has a production consumer")
        return 0

    print(f"\n=== UNCONSUMED PUBLIC ABI ({len(dead) + len(test_only)}) ===")
    for name in dead:
        print(f"  unreachable {symbol_key(definitions[name], tree_under_audit)}")
    for name in test_only:
        print(f"  test-only {symbol_key(definitions[name], tree_under_audit)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
