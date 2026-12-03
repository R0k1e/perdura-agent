"""Unit test selection by observed execution, and the local records it reads.

A complete passing unit partition publishes an execution map for its commit:
which repository functions each unit test file executed. Between that commit
and the judged tree, a change that only edits function bodies reaches the test
files that executed those functions. Every other change in a governed source
(module structure, a decorated or cached function, a function run at import or
outside every test, an added, deleted or non-Python file) is left to the
dependence selection of its path. A change to a global path, a declared
whole-shard path or test support (helpers, conftest, fixtures) narrows nothing.

A test file the map does not name, or one whose observed run started a process
or opened a repository Python file, is always kept. Without a current map
nothing is narrowed. Maps and pass records live under the Git common directory
keyed by commit; they are local selection inputs, never committed and never
validation receipts.
"""

from __future__ import annotations

import ast
import copy
import gzip
import hashlib
import json
import platform
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import TypeVar

from pydantic import BaseModel, ConfigDict

IMPACT_DIR_ENV = "PERDURA_TEST_IMPACT_DIR"
"""Names the directory a complete unit partition's observations are written to."""
LINES_DIR_ENV = "PERDURA_TEST_LINES_DIR"
"""Names the directory a recording integration run's line observations go to."""
MAP_SCHEMA = 1
PASS_SCHEMA = 1
# How far back from the judged tree a map is looked for.
_MAP_SEARCH_DEPTH = 400
# Inputs that decide how a test behaves beyond the source it executes; a map or
# pass record from a different identity says nothing about this tree.
_IDENTITY_INPUTS = (
    "conftest.py",
    "pyproject.toml",
    "uv.lock",
    "tools/perdura_development/config/test-gates.toml",
    "tools/perdura_development/scripts/validation/test_impact_collector.py",
)
_CACHE_DECORATORS = frozenset({"cache", "lru_cache", "cached", "memoize"})


class ImpactSelection(BaseModel):
    """What the execution map says a change since its commit may reach.

    With `full` set nothing may be narrowed and `reasons` say why. Otherwise a
    unit file may be affected only if it is in `kept` (it executed a function
    whose body changed, the map does not name it, its observed run was opaque
    or it changed itself) or the dependence selection of `reach_paths` (every
    other changed input) selects it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    map_commit: str | None
    full: bool
    kept: frozenset[str] = frozenset()
    reach_paths: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(  # noqa: S603 -- fixed Git argv, no shell
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def impact_root(repository: Path) -> Path:
    common = _git(
        repository, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).strip()
    return Path(common) / "perdura" / "test-impact"


def impact_identity(repository: Path, commit: str) -> str:
    """Digest of the committed inputs and interpreter a test outcome depends on."""
    digest = hashlib.sha256(
        f"{MAP_SCHEMA}:{platform.python_version()}:{platform.machine()}".encode()
    )
    for path in _IDENTITY_INPUTS:
        try:
            content = _git(repository, "show", f"{commit}:{path}").encode()
        except subprocess.CalledProcessError:
            content = b""
        digest.update(path.encode() + b"\0" + content + b"\0")
    return digest.hexdigest()


def _atomic_write(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as staging:
        staging.write(content)
    Path(staging.name).replace(target)


class SelectionRoots(BaseModel):
    """The manifest roots the selector classifies changed paths by."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_roots: tuple[str, ...]
    python_sources: tuple[str, ...]
    test_roots: tuple[str, ...]
    global_paths: tuple[str, ...]
    whole_shard_paths: tuple[str, ...]


# -- execution map --------------------------------------------------------


class ExecutionMap(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    commit: str
    identity: str
    names: tuple[str, ...]
    files: dict[str, tuple[int, ...]]
    reach_all: tuple[int, ...]
    opaque: tuple[str, ...]


def publish_map(repository: Path, observations: Path) -> Path | None:
    """Combine one complete passing partition's observations for HEAD.

    Returns None, publishing nothing, when the tree is not exactly its commit
    or any process could not observe.
    """
    if _git(repository, "status", "--porcelain", "--untracked-files=normal").strip():
        return None
    commit = _git(repository, "rev-parse", "HEAD").strip()
    names: dict[str, int] = {}
    files: dict[str, set[int]] = {}
    reach_all: set[int] = set()
    opaque: set[str] = set()
    documents = sorted(observations.glob("observation-*.json"))
    if not documents:
        return None
    for path in documents:
        document = json.loads(path.read_text(encoding="utf-8"))
        if document.get("schema_version") != 1 or document.get("unavailable"):
            return None
        local = [names.setdefault(name, len(names)) for name in document["names"]]
        for file, keys in document["files"].items():
            files.setdefault(file, set()).update(local[key] for key in keys)
        reach_all.update(local[key] for key in document["outside"])
        reach_all.update(local[key] for key in document["import_time"])
        opaque.update(document["opaque"])
    execution = ExecutionMap(
        schema_version=MAP_SCHEMA,
        commit=commit,
        identity=impact_identity(repository, commit),
        names=tuple(names),
        files={file: tuple(sorted(keys)) for file, keys in sorted(files.items())},
        reach_all=tuple(sorted(reach_all)),
        opaque=tuple(sorted(opaque)),
    )
    target = impact_root(repository) / "maps" / f"{commit}.json.gz"
    _atomic_write(target, gzip.compress(execution.model_dump_json().encode()))
    return target


def _nearest_map(
    repository: Path, head: str, identity: str
) -> tuple[ExecutionMap | None, str]:
    maps = impact_root(repository) / "maps"
    if not maps.is_dir():
        return None, "no_execution_map"
    available = {path.name.removesuffix(".json.gz") for path in maps.iterdir()}
    for commit in _git(
        repository, "rev-list", f"--max-count={_MAP_SEARCH_DEPTH}", head
    ).split():
        if commit not in available:
            continue
        try:
            execution = ExecutionMap.model_validate_json(
                gzip.decompress((maps / f"{commit}.json.gz").read_bytes())
            )
        except (OSError, ValueError, EOFError):
            return None, f"unreadable_execution_map:{commit}"
        if execution.commit != commit or execution.identity != identity:
            return None, f"stale_execution_map:{commit}"
        return execution, ""
    return None, "no_execution_map"


# -- what changed ------------------------------------------------------------


def _decorated_with_cache(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = (
            target.attr
            if isinstance(target, ast.Attribute)
            else target.id
            if isinstance(target, ast.Name)
            else ""
        )
        if name in _CACHE_DECORATORS:
            return True
    return False


_FUNCTION_PLACEHOLDER = "function:"
_Node = TypeVar("_Node", bound=ast.AST)


class _Shape(BaseModel):
    """A module split into what runs at import and what runs when called."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    skeleton: tuple[str, ...]
    bodies: dict[str, str]
    cached: frozenset[str]
    bound: frozenset[str]


def _module_names(statements: list[ast.stmt]) -> set[str]:
    names: set[str] = set()
    for statement in statements:
        for node in ast.walk(statement):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.add(node.id)
            elif isinstance(node, ast.alias):
                names.add((node.asname or node.name).split(".", 1)[0])
    return names


def _shape(tree: ast.Module) -> _Shape:
    """Split a module into its import-time skeleton and its function bodies.

    An undecorated function is a named placeholder in the skeleton, and its
    signature belongs to its body: only a call evaluates either. A decorated
    function keeps its signature and decorators in the skeleton, since a
    decorator runs at import and may read them. Nested functions belong to the
    outermost function that defines them; class bodies stay in the skeleton.
    """
    bodies: dict[str, str] = {}
    cached: set[str] = set()

    def replaced(node: _Node, **fields: object) -> _Node:
        stub = copy.copy(node)
        for name, value in fields.items():
            setattr(stub, name, value)
        return stub

    def strip(statements: list[ast.stmt], prefix: str) -> list[ast.stmt]:
        kept: list[ast.stmt] = []
        for statement in statements:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = prefix + statement.name
                if statement.decorator_list:
                    body = "\n".join(ast.dump(item) for item in statement.body)
                    kept.append(replaced(statement, body=[ast.Pass()]))
                else:
                    body = ast.dump(replaced(statement, name=""))
                    kept.append(
                        ast.Expr(ast.Constant(_FUNCTION_PLACEHOLDER + statement.name))
                    )
                bodies[qualname] = bodies.get(qualname, "") + body
                if _decorated_with_cache(statement):
                    cached.add(qualname)
            elif isinstance(statement, ast.ClassDef):
                kept.append(
                    replaced(
                        statement,
                        body=strip(statement.body, f"{prefix}{statement.name}."),
                    )
                )
            else:
                fields: dict[str, object] = {}
                for name in ("body", "orelse", "finalbody"):
                    value = getattr(statement, name, None)
                    if (
                        isinstance(value, list)
                        and value
                        and isinstance(value[0], ast.stmt)
                    ):
                        fields[name] = strip(value, prefix)
                if isinstance(statement, (ast.Try, ast.TryStar)):
                    fields["handlers"] = [
                        replaced(handler, body=strip(handler.body, prefix))
                        for handler in statement.handlers
                    ]
                if isinstance(statement, ast.Match):
                    fields["cases"] = [
                        replaced(case, body=strip(case.body, prefix))
                        for case in statement.cases
                    ]
                kept.append(replaced(statement, **fields) if fields else statement)
        return kept

    return _Shape(
        skeleton=tuple(ast.dump(statement) for statement in strip(tree.body, "")),
        bodies=bodies,
        cached=frozenset(cached),
        bound=frozenset(_module_names(tree.body)),
    )


def _only_added_functions(old: _Shape, new: _Shape) -> bool:
    """Whether the new skeleton is the old one plus new module-level functions.

    An added undecorated function that binds a name the module did not bind
    runs only when something calls it, and a caller is itself a change.
    """
    remaining = iter(new.skeleton)
    for statement in old.skeleton:
        for candidate in remaining:
            if candidate == statement:
                break
            if not _added_function(candidate, old.bound):
                return False
        else:
            return False
    return all(_added_function(candidate, old.bound) for candidate in remaining)


def _added_function(dump: str, bound: frozenset[str]) -> bool:
    prefix = f"Expr(value=Constant(value='{_FUNCTION_PLACEHOLDER}"
    if not dump.startswith(prefix):
        return False
    name = dump[len(prefix) :].split("'", 1)[0]
    return not name.startswith("__") and name not in bound


def changed_functions(before: bytes, after: bytes) -> frozenset[str] | None:
    """Qualnames whose bodies alone changed, or None for any other change."""
    try:
        old = _shape(ast.parse(before))
        new = _shape(ast.parse(after))
    except (SyntaxError, ValueError):
        return None
    if old.skeleton != new.skeleton and not _only_added_functions(old, new):
        return None
    changed = {
        name
        for name in old.bodies.keys() & new.bodies.keys()
        if old.bodies[name] != new.bodies[name]
    }
    if changed & (old.cached | new.cached):
        return None
    return frozenset(changed)


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def select_by_impact(
    repository: Path,
    head: str,
    unit_files: Iterable[str],
    roots: SelectionRoots,
) -> ImpactSelection:
    """Classify every path changed between the nearest current map and `head`."""
    identity = impact_identity(repository, head)
    execution, reason = _nearest_map(repository, head, identity)
    if execution is None:
        return ImpactSelection(map_commit=None, full=True, reasons=(reason,))
    units = frozenset(unit_files)
    reach_all = {execution.names[key] for key in execution.reach_all}
    kept: set[str] = {file for file in units if file not in execution.files}
    kept.update(set(execution.opaque) & units)
    reach_paths: list[str] = []
    reasons: list[str] = []
    affected: set[str] = set()
    for line in _git(
        repository, "diff", "--name-status", "--no-renames", execution.commit, head
    ).splitlines():
        status, _, path = line.partition("\t")
        if not path:
            continue
        if path in units:
            kept.add(path)
        elif any(_within(path, root) for root in roots.global_paths) or any(
            _within(path, root) for root in roots.whole_shard_paths
        ):
            reasons.append(f"whole_shard_input:{path}")
        elif any(_within(path, root) for root in roots.test_roots):
            # Another shard's test module reaches no unit test; a helper,
            # conftest or fixture may reach any.
            if not PurePosixPath(path).name.startswith("test_") or not path.endswith(
                ".py"
            ):
                reasons.append(f"test_support:{path}")
        elif not any(_within(path, root) for root in roots.source_roots):
            continue
        elif (
            status != "M"
            or not path.endswith(".py")
            or not any(_within(path, root) for root in roots.python_sources)
        ):
            reach_paths.append(path)
        else:
            functions = changed_functions(
                _git(repository, "show", f"{execution.commit}:{path}").encode(),
                _git(repository, "show", f"{head}:{path}").encode(),
            )
            keys = {f"{path}::{function}" for function in functions or ()}
            if functions is None or any(
                name == key or name.startswith(key + ".<locals>.")
                for name in reach_all
                for key in keys
            ):
                reach_paths.append(path)
            else:
                affected.update(keys)
    if reasons:
        return ImpactSelection(
            map_commit=execution.commit, full=True, reasons=tuple(reasons)
        )
    executed = {
        index
        for index, name in enumerate(execution.names)
        if name.split("::", 1)[0] in {key.split("::", 1)[0] for key in affected}
        and any(name == key or name.startswith(key + ".<locals>.") for key in affected)
    }
    kept.update(
        file
        for file, keys in execution.files.items()
        if file in units and not executed.isdisjoint(keys)
    )
    return ImpactSelection(
        map_commit=execution.commit,
        full=False,
        kept=frozenset(kept),
        reach_paths=tuple(sorted(reach_paths)),
    )


# -- pass records --------------------------------------------------------------


class PassRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    shard: str
    commit: str
    tree: str
    base: str
    identity: str


def record_pass(repository: Path, shard: str, base: str) -> None:
    """Record that `shard` passed for the clean committed tree at HEAD."""
    if _git(repository, "status", "--porcelain", "--untracked-files=normal").strip():
        return
    commit = _git(repository, "rev-parse", "HEAD").strip()
    record = PassRecord(
        schema_version=PASS_SCHEMA,
        shard=shard,
        commit=commit,
        tree=_git(repository, "rev-parse", f"{commit}^{{tree}}").strip(),
        base=base,
        identity=impact_identity(repository, commit),
    )
    _atomic_write(
        impact_root(repository) / "passes" / shard / f"{commit}.json",
        record.model_dump_json().encode(),
    )


def nearest_pass(repository: Path, shard: str, base: str) -> str | None:
    """The nearest first-parent commit after `base` this shard passed at."""
    head = _git(repository, "rev-parse", "HEAD").strip()
    identity = impact_identity(repository, head)
    records = impact_root(repository) / "passes" / shard
    if not records.is_dir():
        return None
    for commit in _git(
        repository, "rev-list", "--first-parent", f"{base}..{head}"
    ).split():
        path = records / f"{commit}.json"
        if not path.is_file():
            continue
        try:
            record = PassRecord.model_validate_json(path.read_bytes())
        except (OSError, ValueError):
            return None
        tree = _git(repository, "rev-parse", f"{commit}^{{tree}}").strip()
        if (
            record.commit != commit
            or record.tree != tree
            or record.base != base
            or record.identity != identity
        ):
            return None
        return commit
    return None


def paths_since(repository: Path, commit: str) -> frozenset[str]:
    return frozenset(
        _git(repository, "diff", "--name-only", "--no-renames", commit, "HEAD").split(
            "\n"
        )
    ) - {""}
