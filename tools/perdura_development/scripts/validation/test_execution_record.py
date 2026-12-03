"""Integration test selection by the source lines each test file executed.

The final gate's complete integration partition publishes a line record for
the tree it ran on, whether or not its tests passed: for every repository line some
integration test file executed, which test files did, in their test process
and in the product processes they started; which repository files each test
file opened; the function lines that ran while no test ran; and the test files
whose product processes could not be observed (opaque).

A member's own changed lines are mapped onto the record's commit through Git's
line diff. A changed function line selects the test files that executed it or
its nearest executable neighbour in the same function; a deletion or an
insertion selects the executors of the neighbours around it. A changed
undecorated signature selects the executors of the body. An added undecorated
function selects the executors of its module's (or class's) definition lines,
which run where the module or class body runs. A changed import selects
nothing: the names it binds are used by other changed lines. Any other module
or class level statement selects the executors of its class, or of its module.
A changed data file selects the test files that opened it. Every other change
of a path is left to import selection and named with its reason: a path the
record cannot map, a decorator change, a line nothing executed, a line that
also ran outside every test, or a cached function.

Records live under the Git common directory keyed by commit; they are local
selection inputs, never committed and never validation receipts.
"""

from __future__ import annotations

import ast
import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sysconfig
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import test_line_child
from pydantic import BaseModel, ConfigDict
from test_impact import impact_root

LINE_RECORD_SCHEMA = 2
_RECORD_DIRECTORY = "line-records"
# How far back from the member's base a record is looked for.
_RECORD_SEARCH_DEPTH = 400
_CACHE_DECORATORS = frozenset(
    {"cache", "lru_cache", "cached", "memoize", "cached_property"}
)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# Inputs that decide how a test behaves beyond the source it executes, and the
# recorder itself; a record from a different identity says nothing here.
_IDENTITY_INPUTS = (
    "conftest.py",
    "pyproject.toml",
    "uv.lock",
    "tools/perdura_development/config/test-gates.toml",
    "tools/perdura_development/scripts/validation/test_impact_collector.py",
    "tools/perdura_development/scripts/validation/test_line_child.py",
    "tools/perdura_development/scripts/validation/test_execution_record.py",
)
# How long after its fork a process may start its observer and still match a
# liveness sample of the same pid.
_START_SLACK_S = 60.0


class LineRecord(BaseModel):
    """Which test files executed each repository line at one commit.

    `files` maps a source to flat `[line, set, ...]` pairs, where `set` indexes
    `sets`, a tuple of indexes into `tests`. `reads` maps an opened file to the
    test indexes that opened it. `outside` holds flat inclusive line runs.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    commit: str
    identity: str
    tests: tuple[str, ...]
    sets: tuple[tuple[int, ...], ...]
    files: dict[str, tuple[int, ...]]
    reads: dict[str, tuple[int, ...]]
    outside: dict[str, tuple[int, ...]]
    outside_reads: tuple[str, ...]
    opaque: tuple[str, ...]


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(  # noqa: S603 -- fixed Git argv, no shell
        ("git", "-C", str(repository), *arguments),
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def line_identity(repository: Path, commit: str) -> str:
    """Digest of the interpreter and committed inputs a record depends on."""
    digest = hashlib.sha256(
        f"{LINE_RECORD_SCHEMA}:{platform.python_version()}:{platform.machine()}".encode()
    )
    for path in _IDENTITY_INPUTS:
        try:
            content = _git(repository, "show", f"{commit}:{path}").encode()
        except subprocess.CalledProcessError:
            content = b""
        digest.update(path.encode() + b"\0" + content + b"\0")
    return digest.hexdigest()


def _expand(runs: Iterable[int]) -> set[int]:
    values = tuple(runs)
    lines: set[int] = set()
    for index in range(0, len(values), 2):
        lines.update(range(values[index], values[index + 1] + 1))
    return lines


def _runs(lines: Iterable[int]) -> tuple[int, ...]:
    runs: list[int] = []
    for line in sorted(set(lines)):
        if runs and runs[-1] == line - 1:
            runs[-1] = line
        else:
            runs.extend((line, line))
    return tuple(runs)


def record_path(repository: Path, commit: str) -> Path:
    return impact_root(repository) / _RECORD_DIRECTORY / f"{commit}.json.gz"


# -- product-process hook -------------------------------------------------------

_CHILD_HOOK_NAME = "perdura_test_lines.pth"


def child_hook(directory: Path) -> str:
    """The start hook that observes an interpreter while `directory` exists.

    It never writes to the process's streams: an interpreter that cannot load
    the observer leaves no observation, which makes its test file opaque.
    """
    # A virtual environment's site directory can be processed twice.
    name = test_line_child.OBSERVER_MODULE
    program = (
        f"d = {str(directory)!r}\n"
        f"if os.path.isdir(d) and {name!r} not in sys.modules:\n"
        " try:\n"
        "  import importlib.util\n"
        f"  s = importlib.util.spec_from_file_location({name!r},"
        " os.path.join(d, 'observer.py'))\n"
        "  m = importlib.util.module_from_spec(s)\n"
        "  sys.modules[s.name] = m\n"
        "  s.loader.exec_module(m)\n"
        "  m.start(d)\n"
        " except Exception:\n"
        "  pass\n"
    )
    return f"import os, sys; exec({program!r})\n"


def environment_site() -> Path:
    """The running interpreter's environment site directory."""
    return Path(sysconfig.get_paths()["purelib"])


def install_child_hook(site: Path, directory: Path) -> Path:
    """Copy the observer into `directory` and hook `site`'s interpreters to it."""
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(test_line_child.__file__, directory / "observer.py")
    target = site / _CHILD_HOOK_NAME
    staging = target.with_name(f".{_CHILD_HOOK_NAME}.{os.getpid()}")
    staging.write_text(child_hook(directory), encoding="utf-8")
    staging.replace(target)
    return target


def remove_child_hook(site: Path) -> None:
    (site / _CHILD_HOOK_NAME).unlink(missing_ok=True)


# -- publication ----------------------------------------------------------------


class _Contents:
    """Repository Python files by content, for code run from a copy."""

    def __init__(self, repository: Path) -> None:
        self._repository = repository
        self._index: dict[str, tuple[str, ...]] | None = None
        self._root = str(repository.resolve()) + os.sep

    def _paths(self, digest: str) -> tuple[str, ...]:
        if self._index is None:
            index: dict[str, list[str]] = {}
            for path in _git(self._repository, "ls-files", "-z", "--", "*.py").split(
                "\0"
            ):
                if not path:
                    continue
                content = (self._repository / path).read_bytes()
                index.setdefault(hashlib.sha256(content).hexdigest(), []).append(path)
            self._index = {key: tuple(value) for key, value in index.items()}
        return self._index.get(digest, ())

    def resolve(self, digest: str, path: str) -> tuple[tuple[str, ...], bool]:
        """The repository files `path` stands for, and whether it is stale.

        A product copy whose bytes match no repository file, such as a sealed
        runtime built from another tree, cannot be attributed: its lines are
        lost to whatever test ran them.
        """
        if path.startswith(self._root):
            relative = path[len(self._root) :].replace(os.sep, "/")
            if not relative.startswith((".venv/", "node_modules/", ".git/")):
                return (relative,), False
        paths = self._paths(digest)
        site = f"{os.sep}site-packages{os.sep}perdura{os.sep}"
        return paths, not paths and site in path

    def source(self, name: str) -> tuple[tuple[str, ...], bool]:
        if not name.startswith("@"):
            return (name,), False
        digest, _, path = name[1:].partition("@")
        return self.resolve(digest, path)


@dataclass(frozen=True)
class _Child:
    """One product process's observation, from `test_line_child`."""

    pid: int
    ancestors: tuple[int, ...]
    started: float
    unavailable: str | None
    files: dict[int, tuple[str, str]]
    lines: tuple[tuple[int, int], ...]
    spawned: tuple[tuple[int, str], ...]


def _read_child(path: Path) -> _Child | None:
    header: dict[str, object] | None = None
    files: dict[int, tuple[str, str]] = {}
    lines: list[tuple[int, int]] = []
    spawned: list[tuple[int, str]] = []
    for raw in path.read_bytes().rstrip(b"\0").splitlines():
        kind, _, rest = raw.decode(errors="replace").partition(" ")
        try:
            if kind == "H":
                header = json.loads(rest)
            elif kind == "F":
                index, digest, source = rest.split(" ", 2)
                files[int(index)] = (digest, source)
            elif kind == "L":
                index, line = rest.split(" ")
                lines.append((int(index), int(line)))
            elif kind == "S":
                pid, launched, _executable = rest.split(" ", 2)
                spawned.append((int(pid), launched))
        except ValueError:
            # A SIGKILL can end a process inside its last record.
            continue
    if header is None:
        return None
    unavailable = header.get("unavailable")
    chain = header.get("ancestors")
    return _Child(
        pid=int(str(header["pid"])),
        ancestors=tuple(int(pid) for pid in chain) if isinstance(chain, list) else (),
        started=float(str(header["started"])),
        unavailable=None if unavailable is None else str(unavailable),
        files=files,
        lines=tuple(lines),
        spawned=tuple(spawned),
    )


@dataclass(frozen=True)
class _Worker:
    """One pytest process: when each test ran, and which processes were alive."""

    timeline: tuple[tuple[str, float, float], ...]
    # (time, {pid: create_time}) at each test's start and end, in time order.
    samples: tuple[tuple[float, dict[int, float]], ...]


def _attributed(child: _Child, worker: _Worker) -> set[str]:
    """The test files that ran in `worker` while `child` may have lived.

    The child lived from its start to at least the last sample that saw it;
    it ended before the next sample that did not.
    """
    seen = [
        moment
        for moment, alive in worker.samples
        if moment >= child.started - _START_SLACK_S
        and child.pid in alive
        and child.started - _START_SLACK_S <= alive[child.pid] <= child.started + 1
    ]
    last = max(seen, default=child.started)
    end = next(
        (moment for moment, _alive in worker.samples if moment > last), float("inf")
    )
    return {
        file
        for file, started, ended in worker.timeline
        if started <= end and ended >= child.started
    }


@dataclass(frozen=True)
class PublishedRecord:
    path: Path
    tests: int
    opaque: int
    children: int
    unattributed: int


def publish_line_record(
    repository: Path,
    observations: Path,
    children: Path,
    target: Path,
    *,
    session_pids: frozenset[int] = frozenset(),
    opaque: frozenset[str] = frozenset(),
) -> PublishedRecord | None:
    """Combine one complete passing partition's observations for HEAD.

    Returns None, publishing nothing, when the tree is not exactly its commit
    or a test process could not observe. A product process's lines are added
    to every test file its worker ran while the process lived; its worker is
    the nearest pytest process in its parent chain. A process descending from
    no worker but from the recording run itself (`session_pids`) is the run's
    own tooling and is ignored; any other, such as one a test detached, is
    attributed to the tests every worker ran while it lived. A test file that
    started a product interpreter which left no observation, or ran a product
    copy matching no repository file, is opaque, as is each file in `opaque`,
    such as one whose run failed or did not finish.
    """
    if _git(repository, "status", "--porcelain", "--untracked-files=normal").strip():
        return None
    loaded = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(observations.glob("lines-*.json"))
    ]
    if not loaded:
        return None
    contents = _Contents(repository)
    tests: dict[str, int] = {}
    masks: dict[str, dict[int, int]] = {}
    reads: dict[str, int] = {}
    outside: dict[str, set[int]] = {}
    outside_reads: set[str] = set()
    unfinished = opaque
    opaque: set[str] = set(unfinished)
    workers: dict[int, _Worker] = {}
    spawned: list[tuple[int, str, str]] = []

    def executed(file: str, source: str, lines: Iterable[int]) -> None:
        bit = 1 << tests.setdefault(file, len(tests))
        target_lines = masks.setdefault(source, {})
        for line in lines:
            target_lines[line] = target_lines.get(line, 0) | bit

    for document in loaded:
        if document.get("schema_version") != 2 or document.get("unavailable"):
            return None
        sources: list[str] = document["sources"]
        for file, ran in document["files"].items():
            tests.setdefault(file, len(tests))
            for source, runs in ran.items():
                paths, stale = contents.source(sources[int(source)])
                if stale:
                    opaque.add(file)
                for resolved in paths:
                    executed(file, resolved, _expand(runs))
        for file, opened in document["reads"].items():
            bit = 1 << tests.setdefault(file, len(tests))
            for source in opened:
                reads[sources[source]] = reads.get(sources[source], 0) | bit
        for source, runs in document["outside"].items():
            for resolved in contents.source(sources[int(source)])[0]:
                outside.setdefault(resolved, set()).update(_expand(runs))
        outside_reads.update(sources[source] for source in document["outside_reads"])
        opaque.update(document["opaque"])
        workers[int(document["worker"])] = _Worker(
            timeline=tuple(
                (str(file), float(start), float(end))
                for file, start, end in document["timeline"]
            ),
            samples=tuple(
                (float(moment), {int(pid): float(created) for pid, created in alive})
                for moment, alive in document["samples"]
            ),
        )
        spawned.extend(
            (int(pid), str(file), str(kind)) for pid, file, kind in document["spawned"]
        )
    observed = [
        child
        for path in sorted(children.glob("c-*.lines"))
        if (child := _read_child(path)) is not None
    ]
    observed_pids = {child.pid for child in observed}
    parents = {pid for child in observed for pid in child.ancestors}

    def unobserved(pid: int, kind: str) -> bool:
        return pid not in (observed_pids if kind == "python" else parents)

    for pid, file, kind in spawned:
        if unobserved(pid, kind):
            opaque.add(file)
    unattributed = 0
    for child in observed:
        owner = next((pid for pid in child.ancestors if pid in workers), None)
        if owner is not None:
            attributed = _attributed(child, workers[owner])
        elif session_pids.intersection(child.ancestors) or child.pid in session_pids:
            continue
        else:
            unattributed += 1
            attributed = set().union(
                *(_attributed(child, worker) for worker in workers.values())
            )
        if child.unavailable is not None or any(
            unobserved(pid, kind) for pid, kind in child.spawned
        ):
            opaque.update(attributed)
        if child.unavailable is not None:
            continue
        resolved: dict[int, tuple[str, ...]] = {}
        for index, (digest, source) in child.files.items():
            paths, stale = contents.resolve(digest, source)
            if stale:
                opaque.update(attributed)
            resolved[index] = paths
        by_source: dict[str, set[int]] = {}
        for index, line in child.lines:
            for source in resolved.get(index, ()):
                by_source.setdefault(source, set()).add(line)
        for name in sorted(attributed):
            for source, lines in by_source.items():
                executed(name, source, lines)
    set_index: dict[int, int] = {}
    sets: list[tuple[int, ...]] = []

    def indexed(mask: int) -> int:
        index = set_index.get(mask)
        if index is None:
            index = len(sets)
            set_index[mask] = index
            sets.append(_members(mask))
        return index

    files = {
        source: tuple(
            value
            for line, mask in sorted(lines.items())
            for value in (line, indexed(mask))
        )
        for source, lines in sorted(masks.items())
    }
    commit = _git(repository, "rev-parse", "HEAD").strip()
    record = LineRecord(
        schema_version=LINE_RECORD_SCHEMA,
        commit=commit,
        identity=line_identity(repository, commit),
        tests=tuple(tests),
        sets=tuple(sets),
        files=files,
        reads={source: _members(mask) for source, mask in sorted(reads.items())},
        outside={source: _runs(lines) for source, lines in sorted(outside.items())},
        outside_reads=tuple(sorted(outside_reads)),
        opaque=tuple(sorted(opaque)),
    )
    write_record(target, record)
    return PublishedRecord(
        path=target,
        tests=len(tests),
        opaque=len(opaque),
        children=len(observed),
        unattributed=unattributed,
    )


def write_record(target: Path, record: LineRecord) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f".{target.name}.{os.getpid()}.partial")
    staging.write_bytes(gzip.compress(record.model_dump_json().encode()))
    staging.replace(target)


def read_record(path: Path) -> LineRecord:
    return LineRecord.model_validate_json(gzip.decompress(path.read_bytes()))


def _members(mask: int) -> tuple[int, ...]:
    bits = bin(mask)[:1:-1]
    return tuple(index for index, bit in enumerate(bits) if bit == "1")


def nearest_line_record(
    repository: Path, base: str, head: str
) -> tuple[LineRecord | None, str]:
    """The record of the newest ancestor of `base`, current for `head`."""
    directory = impact_root(repository) / _RECORD_DIRECTORY
    if not directory.is_dir():
        return None, "no_execution_record"
    available = {
        path.name.removesuffix(".json.gz")
        for path in directory.iterdir()
        if path.name.endswith(".json.gz")
    }
    for commit in _git(
        repository, "rev-list", f"--max-count={_RECORD_SEARCH_DEPTH}", base
    ).split():
        if commit not in available:
            continue
        try:
            record = read_record(record_path(repository, commit))
        except (OSError, ValueError, EOFError):
            return None, f"unreadable_execution_record:{commit}"
        if record.commit != commit or record.identity != line_identity(
            repository, head
        ):
            return None, f"stale_execution_record:{commit}"
        return record, ""
    return None, "no_execution_record"


# -- line mapping ---------------------------------------------------------------


@dataclass(frozen=True)
class _Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int

    @property
    def old_lines(self) -> range:
        return range(self.old_start, self.old_start + self.old_count)

    @property
    def new_lines(self) -> range:
        return range(self.new_start, self.new_start + self.new_count)


def _hunks(repository: Path, old: str, new: str, path: str) -> tuple[_Hunk, ...]:
    hunks: list[_Hunk] = []
    for line in _git(
        repository, "diff", "-U0", "--no-renames", "--no-ext-diff", old, new, "--", path
    ).splitlines():
        match = _HUNK.match(line)
        if match is None:
            continue
        old_start, old_count, new_start, new_count = match.groups()
        hunks.append(
            _Hunk(
                int(old_start),
                1 if old_count is None else int(old_count),
                int(new_start),
                1 if new_count is None else int(new_count),
            )
        )
    return tuple(hunks)


def _to_record(line: int, since: tuple[_Hunk, ...]) -> int | None:
    """A base line's line at the record's commit, or None inside a change."""
    offset = 0
    for hunk in since:
        # A pure deletion leaves the base untouched; it sits after new_start.
        end = hunk.new_start + hunk.new_count
        first = hunk.new_start if hunk.new_count else hunk.new_start + 1
        if hunk.new_count and first <= line < end:
            return None
        if line < first:
            break
        offset += hunk.old_count - hunk.new_count
    return line + offset


def _adjacent_to_change(line: int, since: tuple[_Hunk, ...]) -> bool:
    return any(
        hunk.new_start - 1 <= line <= hunk.new_start + hunk.new_count for hunk in since
    )


# -- source shape ---------------------------------------------------------------


@dataclass(frozen=True)
class _Function:
    name: str
    header: range
    body: range
    cached: bool
    decorated: bool


class _Shape:
    """One module's executable lines and function spans."""

    def __init__(self, source: str) -> None:
        tree = ast.parse(source)
        self.functions: list[_Function] = []
        self.statement_lines: set[int] = set()
        self.module_bound: set[str] = set()
        self._collect(tree)
        self.executable: set[int] = set()
        pending = [compile(tree, "<record>", "exec")]
        while pending:
            code = pending.pop()
            self.executable.update(line for _, _, line in code.co_lines() if line)
            pending.extend(
                constant for constant in code.co_consts if hasattr(constant, "co_lines")
            )
        self.tree = tree

    def _collect(self, tree: ast.Module) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.stmt):
                end = node.end_lineno or node.lineno
                decorators = getattr(node, "decorator_list", ())
                first = min((item.lineno for item in decorators), default=node.lineno)
                self.statement_lines.update(range(first, end + 1))
        pending: list[tuple[ast.AST, str]] = [(tree, "")]
        while pending:
            parent, prefix = pending.pop()
            for node in ast.iter_child_nodes(parent):
                if isinstance(node, ast.ClassDef):
                    pending.append((node, f"{prefix}{node.name}."))
                    continue
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    pending.append((node, prefix))
                    continue
                first = min(
                    (item.lineno for item in node.decorator_list), default=node.lineno
                )
                body = node.body[0].lineno
                self.functions.append(
                    _Function(
                        name=prefix + node.name,
                        header=range(first, body),
                        body=range(body, (node.end_lineno or body) + 1),
                        cached=any(
                            _decorator_name(item) in _CACHE_DECORATORS
                            for item in node.decorator_list
                        ),
                        decorated=bool(node.decorator_list),
                    )
                )
                pending.append((node, f"{prefix}{node.name}.<locals>."))

        for node in tree.body:
            for child in ast.walk(node):
                if isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    self.module_bound.add(child.name)
                elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    self.module_bound.add(child.id)
                elif isinstance(child, ast.alias):
                    self.module_bound.add((child.asname or child.name).split(".")[0])

    def definition_statements(self, lines: set[int]) -> list[ast.stmt]:
        """Module and class level statements, outside functions, on `lines`."""
        found: list[ast.stmt] = []
        pending: list[ast.stmt] = list(self.tree.body)
        while pending:
            statement = pending.pop()
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if isinstance(statement, ast.ClassDef):
                first = min(
                    (item.lineno for item in statement.decorator_list),
                    default=statement.lineno,
                )
                if lines & set(range(first, statement.body[0].lineno)):
                    found.append(statement)
                pending.extend(statement.body)
                continue
            end = statement.end_lineno or statement.lineno
            if lines & set(range(statement.lineno, end + 1)):
                found.append(statement)
        return found

    def class_span(self, line: int) -> range | None:
        spans = [
            range(node.lineno, (node.end_lineno or node.lineno) + 1)
            for node in ast.walk(self.tree)
            if isinstance(node, ast.ClassDef)
            and node.lineno <= line <= (node.end_lineno or node.lineno)
        ]
        return min(spans, key=len, default=None)

    def innermost(self, line: int) -> _Function | None:
        holding = [function for function in self.functions if line in function.body]
        if not holding:
            return None
        return min(holding, key=_body_length)

    def enclosing(self, line: int) -> tuple[_Function, ...]:
        return tuple(function for function in self.functions if line in function.body)

    def header_of(self, line: int) -> _Function | None:
        return next(
            (function for function in self.functions if line in function.header), None
        )

    def module_lines(self) -> set[int]:
        return {
            line
            for line in self.executable
            if not any(line in function.body for function in self.functions)
        }

    def neighbours(self, line: int, scope: _Function | None) -> set[int]:
        """The nearest executable lines above and below `line` in `scope`."""
        candidates = (
            set(scope.body) & self.executable
            if scope is not None
            else self.module_lines()
        )
        found: set[int] = set()
        above = [candidate for candidate in candidates if candidate < line]
        below = [candidate for candidate in candidates if candidate > line]
        if above:
            found.add(max(above))
        if below:
            found.add(min(below))
        return found


def _body_length(function: _Function) -> int:
    return len(function.body)


def _decorator_name(node: ast.expr) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Attribute):
        return target.attr
    if isinstance(target, ast.Name):
        return target.id
    return ""


def _definition_region(
    shape: _Shape,
    after: _Shape,
    old_lines: set[int],
    new_lines: set[int],
    anchor: int,
    executed: Iterable[int],
) -> set[int]:
    """Lines whose executors a module or class level change selects.

    Changed imports bind names that only other changed lines use. Any other
    definition-level statement selects the executors of its class, or of its
    module when it is not in a class; a decorator runs at import and may
    register anything, so it is not decided here.
    """
    statements = [
        *shape.definition_statements(old_lines),
        *after.definition_statements(new_lines),
    ]
    if any(
        isinstance(statement, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and statement.decorator_list
        for statement in statements
    ):
        raise _Fallback("decorator_change")
    if statements and all(
        isinstance(statement, (ast.Import, ast.ImportFrom)) for statement in statements
    ):
        return set()
    container = shape.class_span(anchor)
    lines = (
        set(container) & shape.executable if container is not None else shape.executable
    )
    selected = lines & set(executed)
    if not selected:
        raise _Fallback("no_recorded_execution")
    return selected


def _without_new_functions(
    shape: _Shape, after: _Shape, new_code: set[int]
) -> tuple[set[int], bool]:
    """The hunk's new code lines outside newly added functions, and whether any.

    An added function must be undecorated and must not rebind a module name.
    """
    known = {function.name for function in shape.functions}
    added = [
        function
        for function in after.functions
        if function.name not in known
        and new_code & (set(function.header) | set(function.body))
    ]
    remaining = set(new_code)
    for function in added:
        if function.decorated:
            raise _Fallback("decorator_change")
        if "." not in function.name and function.name in shape.module_bound:
            raise _Fallback("module_level_change")
        remaining -= set(function.header) | set(function.body)
    return remaining, bool(added)


# -- selection ------------------------------------------------------------------


@dataclass(frozen=True)
class LineSelection:
    """Test files the record selects for each mapped path, and the rest."""

    record: str | None
    selected: dict[str, tuple[str, ...]]
    fallbacks: dict[str, str]
    opaque: tuple[str, ...]
    # Every test file the record observed; a file it does not name was added
    # after it or never ran in it, and always runs.
    recorded: frozenset[str] = frozenset()


class _Fallback(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _executors(record: LineRecord, path: str) -> dict[int, tuple[int, ...]]:
    flat = record.files.get(path, ())
    return {
        flat[index]: record.sets[flat[index + 1]] for index in range(0, len(flat), 2)
    }


def _select_source(
    repository: Path,
    record: LineRecord,
    base: str,
    head: str,
    path: str,
) -> set[str]:
    executors = _executors(record, path)
    if not executors:
        raise _Fallback("no_recorded_execution")
    try:
        before = _git(repository, "show", f"{record.commit}:{path}")
        after = _git(repository, "show", f"{head}:{path}")
    except subprocess.CalledProcessError as error:
        raise _Fallback("not_in_record_commit") from error
    try:
        shape = _Shape(before)
        after_shape = _Shape(after)
    except (SyntaxError, ValueError) as error:
        raise _Fallback("unparsable_source") from error
    since = _hunks(repository, record.commit, base, path)
    outside = _expand(record.outside.get(path, ()))
    region: set[int] = set()
    for hunk in _hunks(repository, base, head, path):
        lines = list(hunk.old_lines) or [hunk.old_start]
        if any(_adjacent_to_change(line, since) for line in lines):
            raise _Fallback("changed_since_record")
        mapped = [_to_record(line, since) for line in lines]
        if any(line is None for line in mapped):
            raise _Fallback("changed_since_record")
        old = {line for line in mapped if line is not None and hunk.old_count}
        point = mapped[0] if mapped[0] is not None else 0
        old_code = old & shape.statement_lines
        new_code = set(hunk.new_lines) & after_shape.statement_lines
        if not old_code and not new_code:
            continue
        new_code, added = _without_new_functions(shape, after_shape, new_code)
        if added:
            # A new function runs only when a caller, itself a change, calls it;
            # its definition runs where its module or class body runs.
            container = shape.class_span(point)
            definitions = shape.module_lines()
            if container is not None:
                definitions &= set(container)
            region.update(definitions & executors.keys())
            if not old_code and not new_code:
                continue
        old_definition = {
            line
            for line in old_code
            if shape.innermost(line) is None and shape.header_of(line) is None
        }
        new_definition = {
            line
            for line in new_code
            if after_shape.innermost(line) is None
            and after_shape.header_of(line) is None
        }
        if old_definition or new_definition:
            region |= _definition_region(
                shape,
                after_shape,
                old_definition,
                new_definition,
                min(old_definition, default=point),
                executors.keys(),
            )
        old_code -= old_definition
        new_code -= new_definition
        if not old_code and not new_code:
            continue
        new_headers = {after_shape.header_of(line) for line in new_code} - {None}
        if any(header.decorated for header in new_headers if header is not None):
            raise _Fallback("decorator_change")
        anchors = old_code or {point}
        headers = {shape.header_of(line) for line in anchors} - {None}
        if headers or new_headers:
            if not headers or any(
                header.decorated for header in headers if header is not None
            ):
                raise _Fallback("decorator_change")
            for header in headers:
                if header is not None:
                    region.update(set(header.body) & shape.executable)
            continue
        if any(shape.innermost(line) is None for line in anchors):
            raise _Fallback("module_level_change")
        if any(
            function.cached for line in anchors for function in shape.enclosing(line)
        ):
            raise _Fallback("cached_function")
        if old_code:
            hunk_region = old_code & shape.executable
            for line in (min(old_code), max(old_code)):
                hunk_region |= shape.neighbours(line, shape.innermost(line))
        else:
            # An insertion after `point`: that line and the next one run.
            scope = shape.innermost(point)
            hunk_region = shape.neighbours(point, scope)
            if point in shape.executable and scope is not None and point in scope.body:
                hunk_region = {point, *(line for line in hunk_region if line > point)}
        if hunk_region & outside:
            raise _Fallback("executed_outside_a_test")
        if not hunk_region & executors.keys():
            raise _Fallback("no_recorded_execution")
        region |= hunk_region
    return {record.tests[test] for line in region for test in executors.get(line, ())}


def _select_data(record: LineRecord, path: str) -> set[str]:
    if path in record.outside_reads:
        raise _Fallback("read_outside_a_test")
    readers = record.reads.get(path)
    if not readers:
        raise _Fallback("no_recorded_read")
    return {record.tests[test] for test in readers}


def select_by_lines(
    repository: Path,
    base: str,
    head: str,
    paths: Iterable[str],
    python_roots: tuple[str, ...],
) -> LineSelection:
    """Select test files for each of the member's paths by the nearest record.

    `paths` are the member's own changed paths that no declared impact, global
    input or changed test already decides. Each either selects the record's
    test files or is returned as a fallback with its reason.
    """
    wanted = tuple(sorted(set(paths)))
    record, reason = nearest_line_record(repository, base, head)
    if record is None:
        return LineSelection(
            record=None,
            selected={},
            fallbacks=dict.fromkeys(wanted, reason),
            opaque=(),
        )
    statuses = (
        {
            line.partition("\t")[2]: line.partition("\t")[0]
            for line in _git(
                repository,
                "diff",
                "--name-status",
                "--no-renames",
                base,
                head,
                "--",
                *wanted,
            ).splitlines()
        }
        if wanted
        else {}
    )
    selected: dict[str, tuple[str, ...]] = {}
    fallbacks: dict[str, str] = {}
    for path in wanted:
        status = statuses.get(path)
        try:
            if status is None:
                raise _Fallback("no_change_since_base")
            if status != "M":
                raise _Fallback("added_or_deleted")
            python = path.endswith(".py") and any(
                PurePosixPath(path).is_relative_to(root) for root in python_roots
            )
            files = (
                _select_source(repository, record, base, head, path)
                if python
                else _select_data(record, path)
            )
        except _Fallback as fallback:
            fallbacks[path] = fallback.reason
            continue
        selected[path] = tuple(sorted(files))
    return LineSelection(
        record=record.commit,
        selected=selected,
        fallbacks=fallbacks,
        opaque=record.opaque if selected else (),
        recorded=frozenset((*record.tests, *record.opaque)),
    )
