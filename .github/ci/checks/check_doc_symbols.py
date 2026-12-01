"""Verify every backticked ``perdura.*`` assertion in docs matches real source.

Docs are load-bearing here: the ADRs and ARCHITECTURE.md ground the ratified
architecture in concrete code symbols. A symbol that has drifted (renamed, moved,
deleted) turns documentation into a lie that reads as truth. An ordinary
backticked ``perdura.<dotted>`` token in ``docs/**/*.md`` must resolve to a module,
package, or top-level/class-member attribute under one of the four physical
``perdura`` namespace portions. An explicit enforcement bullet that says no
production symbol may remain states the inverse contract: every symbol it names
must be absent. A span that is exactly a quoted string literal
(``` `"perdura.context.get"` ```) is a value the code carries rather than a path
into the package, and is read as neither claim -- see
``QUOTED_LITERAL_SPAN_RE`` for what that excludes and why.

Resolution is purely static — the package is never imported. Module and package
existence is a filesystem check; attribute existence is an AST check over the
owning module (top-level defs/classes/assignments and names bound by imports, plus
one level of class-body members). Importing the tree would pull the whole runtime
into a docs linter; static resolution keeps the gate cheap and side-effect free.

Run with uv:  ``uv run python .github/ci/checks/check_doc_symbols.py``
Exit 0 = all presence and absence assertions hold. Exit 1 = at least one symbol
assertion is false (each reported with its file, line, symbol, and the exact
resolution step that failed).
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOTS = (
    REPO_ROOT / "apps" / "perdura-cli" / "src",
    REPO_ROOT / "packages" / "perdura" / "src",
    REPO_ROOT / "packages" / "perdura-abi" / "src",
    REPO_ROOT / "packages" / "perdura-sdk" / "src",
)
DOCS_ROOT = REPO_ROOT / "docs"
ROOT_PACKAGE = "perdura"

# Planning docs are proposals, not code references: they deliberately name target
# symbols that do not exist yet. The gate guards the authoritative docs under
# docs/, where a backticked perdura symbol must be real. Anything under these
# top-level doc subdirectories is excluded.
EXCLUDED_DOC_DIRS = frozenset({"plans"})

# A dotted perdura path: perdura followed by one or more dotted identifiers. The
# lookbehind stops mid-identifier matches: `notperdura.foo` is not a perdura symbol.
SYMBOL_RE = re.compile(r"(?<![A-Za-z0-9_.])perdura(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
# Inline code spans: `...` (single line). Fenced blocks are handled separately.
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
# A backtick span that is exactly a quoted string literal names a *value* the
# code carries, not a dotted path into the package. What it excludes: the
# Dashboard bridge's postMessage protocol spells its message types
# ``"perdura.context.get"`` and ``"perdura.port.call"`` -- strings the host and the
# embedded frame agree on, defined in
# ``apps/dashboard-web/src/dashboard/DashboardFrame.tsx`` and mirrored by the
# bridge asset template in
# ``packages/perdura/src/perdura/api/http/bridge/job_plugin_assets.py``. Why: no Python
# module of either name has ever existed, so resolving them as symbols asserts
# something that was never true instead of catching drift. The quotes must be
# the whole span, so ``import_module("perdura.infra.retired")`` still cites the
# symbol it names and only a span an author wrote as one literal is exempt.
QUOTED_LITERAL_SPAN_RE = re.compile(r"""^"[^"]*"$|^'[^']*'$""")
FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
# A block tagged `text` quotes output rather than naming symbols: an ADR that
# records the traceback a defect produced is stating what a machine printed at
# the time, not referring to a module. Holding it to resolvability would force
# the quote to be rewritten whenever a module moves, which falsifies the record
# instead of preserving the accepted decision. Every other fence -- tagged
# `python`, or untagged -- is still checked.
QUOTED_OUTPUT_FENCE_RE = re.compile(r"^```text\b", re.MULTILINE)
# An accepted decision can enforce the removal of a former symbol. That exact
# bullet is an absence assertion, not a current-source citation. Its wrapped
# continuation lines belong to the assertion until the next bullet or paragraph.
ABSENT_SYMBOL_ASSERTION_RE = re.compile(
    r"^-\s+No production import or symbol may remain for\b.*?"
    r"(?=^-\s+|\n\s*\n|\Z)",
    re.DOTALL | re.MULTILINE,
)


class SymbolRequirement(Enum):
    PRESENT = auto()
    ABSENT = auto()


@dataclass(frozen=True)
class SymbolRef:
    file: Path
    line: int
    symbol: str
    requirement: SymbolRequirement


@dataclass(frozen=True)
class Failure:
    ref: SymbolRef
    reason: str


def iter_markdown_files(docs_root: Path) -> list[Path]:
    if not docs_root.is_dir():
        raise FileNotFoundError(
            f"[check_doc_symbols] docs root not found: {docs_root} "
            f"(cause: expected a directory at REPO_ROOT/docs; "
            f"context: REPO_ROOT={REPO_ROOT})"
        )
    return sorted(
        path
        for path in docs_root.rglob("*.md")
        if not _is_excluded(path.relative_to(docs_root))
    )


def _is_excluded(relative: Path) -> bool:
    return len(relative.parts) > 1 and relative.parts[0] in EXCLUDED_DOC_DIRS


def extract_symbol_refs(path: Path) -> list[SymbolRef]:
    """Collect every distinct perdura symbol occurrence inside code spans.

    Inline spans and every fenced block except ``text`` are scanned; prose
    outside backticks is ignored because the contract is specifically about
    *backticked* symbols, and a ``text`` block quotes output rather than
    naming one.
    """
    text = path.read_text(encoding="utf-8")
    line_starts = _line_start_offsets(text)
    refs: list[SymbolRef] = []
    seen: set[tuple[int, str, SymbolRequirement]] = set()

    for match in FENCE_RE.finditer(text):
        if QUOTED_OUTPUT_FENCE_RE.match(match.group(0)):
            continue
        _collect_from_span(
            text,
            match.start(),
            match.group(0),
            line_starts,
            path,
            refs,
            seen,
            (),
        )

    text_without_fences = FENCE_RE.sub(lambda m: " " * len(m.group(0)), text)
    absence_intervals = tuple(
        (match.start(), match.end())
        for match in ABSENT_SYMBOL_ASSERTION_RE.finditer(text_without_fences)
    )
    for match in INLINE_CODE_RE.finditer(text_without_fences):
        if QUOTED_LITERAL_SPAN_RE.match(match.group(1)):
            continue
        _collect_from_span(
            text,
            match.start(1),
            match.group(1),
            line_starts,
            path,
            refs,
            seen,
            absence_intervals,
        )
    return refs


def _collect_from_span(
    text: str,
    span_offset: int,
    span_text: str,
    line_starts: list[int],
    path: Path,
    refs: list[SymbolRef],
    seen: set[tuple[int, str, SymbolRequirement]],
    absence_intervals: tuple[tuple[int, int], ...],
) -> None:
    for sym_match in SYMBOL_RE.finditer(span_text):
        symbol = sym_match.group(0)
        absolute_offset = span_offset + sym_match.start()
        line = _line_of_offset(line_starts, absolute_offset)
        requirement = _requirement_at(absence_intervals, absolute_offset)
        key = (line, symbol, requirement)
        if key in seen:
            continue
        seen.add(key)
        refs.append(
            SymbolRef(
                file=path,
                line=line,
                symbol=symbol,
                requirement=requirement,
            )
        )


def _requirement_at(
    absence_intervals: tuple[tuple[int, int], ...], offset: int
) -> SymbolRequirement:
    if any(start <= offset < end for start, end in absence_intervals):
        return SymbolRequirement.ABSENT
    return SymbolRequirement.PRESENT


def _line_start_offsets(text: str) -> list[int]:
    offsets = [0]
    for index, char in enumerate(text):
        if char == "\n":
            offsets.append(index + 1)
    return offsets


def _line_of_offset(line_starts: list[int], offset: int) -> int:
    low, high = 0, len(line_starts) - 1
    while low < high:
        mid = (low + high + 1) // 2
        if line_starts[mid] <= offset:
            low = mid
        else:
            high = mid - 1
    return low + 1


_MODULE_AST_CACHE: dict[Path, ast.Module] = {}


def _parse_module(path: Path) -> ast.Module:
    cached = _MODULE_AST_CACHE.get(path)
    if cached is not None:
        return cached
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    _MODULE_AST_CACHE[path] = tree
    return tree


def _module_bound_names(tree: ast.Module) -> set[str]:
    return _bound_names(tree.body)


def _bound_names(body: list[ast.stmt]) -> set[str]:
    names: set[str] = set()
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_assign_target_names(target))
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            names.update(_assign_target_names(node.target))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.asname or alias.name)
        elif isinstance(node, ast.If):
            names.update(_bound_names(node.body))
            names.update(_bound_names(node.orelse))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            names.update(_assign_target_names(node.target))
            names.update(_bound_names(node.body))
            names.update(_bound_names(node.orelse))
        elif isinstance(node, ast.While):
            names.update(_bound_names(node.body))
            names.update(_bound_names(node.orelse))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    names.update(_assign_target_names(item.optional_vars))
            names.update(_bound_names(node.body))
        elif isinstance(node, ast.Try):
            names.update(_bound_names(node.body))
            for handler in node.handlers:
                if handler.name is not None:
                    names.add(handler.name)
                names.update(_bound_names(handler.body))
            names.update(_bound_names(node.orelse))
            names.update(_bound_names(node.finalbody))
    return names


def _has_star_import(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and any(alias.name == "*" for alias in node.names)
        for node in ast.walk(tree)
    )


def _assign_target_names(target: ast.expr) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        collected: set[str] = set()
        for element in target.elts:
            collected.update(_assign_target_names(element))
        return collected
    return set()


def _class_member_names(tree: ast.Module, class_name: str) -> set[str] | None:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return _bound_names(node.body)
    return None


def resolve_symbol(symbol: str) -> str | None:
    """Return a failure reason string, or None when the symbol resolves.

    Walks the dotted path across the filesystem to find the owning module or
    package, then resolves any trailing attribute chain against that module's AST.
    """
    parts = symbol.split(".")
    if parts[0] != ROOT_PACKAGE:
        return f"symbol does not start with '{ROOT_PACKAGE}'"

    reasons = tuple(
        _resolve_symbol_from_root(symbol, parts, root) for root in SRC_ROOTS
    )
    if any(reason is None for reason in reasons):
        return None
    return "not found in any perdura namespace portion"


def check_symbol_requirement(ref: SymbolRef) -> Failure | None:
    reason = resolve_symbol(ref.symbol)
    if ref.requirement is SymbolRequirement.PRESENT:
        if reason is not None:
            return Failure(ref=ref, reason=reason)
        return None
    if reason is None:
        return Failure(
            ref=ref,
            reason="symbol must be absent but still resolves to current source",
        )
    return None


def _resolve_symbol_from_root(
    symbol: str,
    parts: list[str],
    src_root: Path,
) -> str | None:
    current_dir = src_root / ROOT_PACKAGE
    if not current_dir.is_dir():
        return f"source root missing: {current_dir}"

    index = 1
    while index < len(parts):
        part = parts[index]
        sub_dir = current_dir / part
        module_file = current_dir / f"{part}.py"
        if sub_dir.is_dir():
            current_dir = sub_dir
            index += 1
            continue
        if module_file.is_file():
            attrs = parts[index + 1 :]
            return _resolve_attrs(module_file, symbol, attrs, src_root)
        init_file = current_dir / "__init__.py"
        if init_file.is_file():
            # Neither a subpackage nor a module: try the current package's
            # __init__.py exports (e.g. `perdura.configure_default_logging`).
            attrs = parts[index:]
            return _resolve_attrs(init_file, symbol, attrs, src_root)
        return (
            f"no package dir '{sub_dir.name}/', no module '{module_file.name}', "
            f"and no __init__.py exports under {current_dir.relative_to(src_root)}"
        )

    # Consumed every part landing on a directory: a package reference.
    return None


def _resolve_attrs(
    module_file: Path,
    symbol: str,
    attrs: list[str],
    src_root: Path,
) -> str | None:
    if not attrs:
        return None
    tree = _parse_module(module_file)
    top_names = _module_bound_names(tree)
    head = attrs[0]
    if head not in top_names:
        if _has_star_import(tree):
            # A `from x import *` makes the binding set statically unknowable;
            # accept rather than reject a possibly-real re-export (best effort).
            return None
        return (
            f"attribute '{head}' not found at top level of "
            f"{module_file.relative_to(src_root)}"
        )
    if len(attrs) == 1:
        return None
    members = _class_member_names(tree, head)
    if members is None:
        # `head` is bound but not defined as a class in this module (an import
        # re-export, a variable, an alias): member depth is not statically
        # resolvable, so accept — this gate must never reject a real symbol.
        return None
    if attrs[1] not in members:
        return (
            f"member '{attrs[1]}' not found on class '{head}' in "
            f"{module_file.relative_to(src_root)}"
        )
    if len(attrs) > 2:
        # Deeper chains (Class.member.sub) are beyond static reach; the first
        # two hops were verified above, accept the remainder.
        return None
    return None


def main() -> int:
    md_files = iter_markdown_files(DOCS_ROOT)
    failures: list[Failure] = []
    checked = 0
    for md_file in md_files:
        for ref in extract_symbol_refs(md_file):
            checked += 1
            failure = check_symbol_requirement(ref)
            if failure is not None:
                failures.append(failure)

    if failures:
        print(
            f"[check_doc_symbols] {len(failures)} invalid symbol assertion(s) "
            f"out of {checked} checked across {len(md_files)} file(s):\n"
        )
        for failure in failures:
            location = failure.ref.file.relative_to(REPO_ROOT)
            print(
                f"  {location}:{failure.ref.line}: `{failure.ref.symbol}` "
                f"-> {failure.reason}"
            )
        return 1

    print(
        f"[check_doc_symbols] OK: {checked} perdura symbol assertion(s) across "
        f"{len(md_files)} doc file(s) all hold."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
