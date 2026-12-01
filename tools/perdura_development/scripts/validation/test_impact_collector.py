"""Observe which repository functions each test file executes.

The root conftest registers this plugin only when the gate names an output
directory in `PERDURA_TEST_IMPACT_DIR`, which a complete unit partition does.
Every pytest process (each xdist worker) writes one JSON observation there;
`test_impact.publish_map` combines them into the commit's execution map.

An observation is a set of `path::qualname` keys per test file. Code a
higher-scoped fixture ran during its setup counts for every test that uses the
fixture. Code that ran outside any test, or while a module was being imported,
is recorded separately: a change to it may reach any test. A test file that
started a process, or opened a repository Python file, is opaque: what it
depends on was not observed in this process.

With `PERDURA_TEST_LINES_DIR` set instead, a recording run of the integration
partition observes source lines: `LineCollector` records, per test file, the
repository lines it executed and the repository files it opened, and when the
product processes its tests started were alive; `test_execution_record`
combines that with what those processes observed themselves.
"""

from __future__ import annotations

import builtins
import hashlib
import io
import json
import multiprocessing.util
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import CodeType, FrameType

import psutil
import pytest
from test_impact import IMPACT_DIR_ENV, LINES_DIR_ENV
from test_line_child import OBSERVER_MODULE, launched_kind

OBSERVATION_SCHEMA = 1
# sys.monitoring reserves 0 (debugger), 1 (coverage), 2 (profiler) and 5
# (optimizer); 3 is free, so this observer never displaces coverage.py.
_TOOL_ID = 3
_IMPORT_FRAME_PREFIX = "<frozen importlib"


class ImpactCollector:
    """One pytest process's execution observation."""

    def __init__(self, output: Path, root: Path) -> None:
        self._output = output
        # Code objects name the path a module was imported by, which may reach
        # the checkout through a symbolic link; every path is compared resolved.
        resolved = root.resolve()
        self._root = str(resolved) + os.sep
        self._excluded = tuple(
            str(resolved / name) + os.sep for name in (".venv", "node_modules")
        )
        self._resolved: dict[str, str] = {}
        self._keys: dict[tuple[str, str], int] = {}
        self._names: list[str] = []
        self._current: set[int] | None = None
        self._outside: set[int] = set()
        self._import_time: set[int] = set()
        self._fixtures: dict[int, set[int]] = {}
        self._files: dict[str, set[int]] = {}
        self._opaque: set[str] = set()
        self._current_file: str | None = None
        self._unavailable: str | None = None
        self._restore: list[Callable[[], None]] = []

    # -- monitoring ---------------------------------------------------------

    def _key(self, filename: str, qualname: str) -> int:
        identity = (filename, qualname)
        key = self._keys.get(identity)
        if key is None:
            key = len(self._names)
            self._keys[identity] = key
            relative = filename[len(self._root) :].replace(os.sep, "/")
            self._names.append(f"{relative}::{qualname}")
        return key

    def _resolve(self, filename: str) -> str:
        resolved = self._resolved.get(filename)
        if resolved is None:
            try:
                resolved = os.path.realpath(filename)
            except Exception:
                # A test under observation may patch os.lstat or os.stat to
                # forbid filesystem access; the collector must never raise
                # into it. Use the name as given and resolve it next time.
                return filename
            self._resolved[filename] = resolved
        return resolved

    def _observe(self, code: CodeType) -> None:
        filename = self._resolve(code.co_filename)
        if (
            code.co_name != "<module>"
            and filename.startswith(self._root)
            and not filename.startswith(self._excluded)
        ):
            key = self._key(filename, code.co_qualname)
            if self._current is None:
                self._outside.add(key)
            else:
                self._current.add(key)
                if _under_import(sys._getframe(2)):
                    self._import_time.add(key)

    def _returned(self, code: CodeType, _offset: int, _value: object) -> object:
        self._observe(code)
        return sys.monitoring.DISABLE

    def _unwound(self, code: CodeType, _offset: int, _exception: object) -> None:
        self._observe(code)

    def _start_monitoring(self) -> None:
        monitoring = sys.monitoring
        try:
            monitoring.use_tool_id(_TOOL_ID, "perdura-test-impact")
        except ValueError as error:
            self._unavailable = f"monitoring tool id unavailable: {error}"
            return
        # Observed when a frame returns, yields or unwinds rather than when it
        # starts: a start callback adds a LINE event at the entered instruction
        # for every other tool, which perturbs the work counters tests use.
        events = monitoring.events
        monitoring.register_callback(_TOOL_ID, events.PY_RETURN, self._returned)
        monitoring.register_callback(_TOOL_ID, events.PY_YIELD, self._returned)
        monitoring.register_callback(_TOOL_ID, events.PY_UNWIND, self._unwound)
        monitoring.set_events(
            _TOOL_ID, events.PY_RETURN | events.PY_YIELD | events.PY_UNWIND
        )

    def _stop_monitoring(self) -> None:
        if self._unavailable is None:
            sys.monitoring.set_events(_TOOL_ID, 0)
            sys.monitoring.free_tool_id(_TOOL_ID)

    # -- opaque effects -----------------------------------------------------

    def _mark_opaque(self) -> None:
        if self._current_file is not None:
            self._opaque.add(self._current_file)

    def _wrap(self, owner: object, name: str, observe: Callable[..., bool]) -> None:
        original = getattr(owner, name)

        def wrapper(*arguments: object, **keywords: object) -> object:
            if observe(*arguments, **keywords):
                self._mark_opaque()
            return original(*arguments, **keywords)

        setattr(owner, name, wrapper)
        self._restore.append(lambda: setattr(owner, name, original))

    def _reads_source(
        self, file: object, *_arguments: object, **_keywords: object
    ) -> bool:
        if self._current_file is None:
            return False
        if isinstance(file, Path):
            path = str(file)
        elif isinstance(file, str):
            path = file
        else:
            return False
        if not path.endswith(".py"):
            return False
        absolute = self._resolve(os.path.abspath(path))
        return absolute.startswith(self._root) and not absolute.startswith(
            self._excluded
        )

    def _install_effect_observers(self) -> None:
        always = lambda *_arguments, **_keywords: True  # noqa: E731
        self._wrap(subprocess.Popen, "_execute_child", always)
        for name in ("fork", "posix_spawn", "posix_spawnp", "system"):
            if hasattr(os, name):
                self._wrap(os, name, always)
        self._wrap(multiprocessing.util, "spawnv_passfds", always)
        self._wrap(builtins, "open", self._reads_source)
        self._wrap(io, "open", self._reads_source)

    # -- pytest hooks -------------------------------------------------------

    def pytest_sessionstart(self) -> None:
        self._start_monitoring()
        self._install_effect_observers()

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Iterator[None]:
        executed: set[int] = set()
        self._current = executed
        self._current_file = item.nodeid.split("::", 1)[0]
        if self._unavailable is None:
            sys.monitoring.restart_events()
        try:
            yield
        finally:
            self._current = None
            file = self._current_file
            self._current_file = None
            fixture_info = getattr(item, "_fixtureinfo", None)
            definitions = fixture_info.name2fixturedefs.values() if fixture_info else ()
            for chain in definitions:
                for definition in chain:
                    executed |= self._fixtures.get(id(definition), set())
            self._files.setdefault(file, set()).update(executed)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_fixture_setup(
        self, fixturedef: pytest.FixtureDef[object]
    ) -> Iterator[None]:
        parent = self._current
        if parent is None or fixturedef.scope == "function":
            yield
            return
        own: set[int] = set()
        self._current = own
        if self._unavailable is None:
            sys.monitoring.restart_events()
        try:
            yield
        finally:
            self._current = parent
            self._fixtures.setdefault(id(fixturedef), set()).update(own)
            parent |= own

    def pytest_sessionfinish(self) -> None:
        self._stop_monitoring()
        for restore in reversed(self._restore):
            restore()
        self._output.mkdir(parents=True, exist_ok=True)
        document = {
            "schema_version": OBSERVATION_SCHEMA,
            "unavailable": self._unavailable,
            "names": self._names,
            "files": {file: sorted(keys) for file, keys in self._files.items()},
            "outside": sorted(self._outside),
            "import_time": sorted(self._import_time),
            "opaque": sorted(self._opaque),
        }
        target = self._output / f"observation-{os.getpid()}.json"
        staging = target.with_suffix(".partial")
        staging.write_text(json.dumps(document), encoding="utf-8")
        staging.replace(target)


def _under_import(frame: FrameType | None) -> bool:
    """Whether a module body that the import system is executing is on the stack."""
    while frame is not None:
        if frame.f_code.co_name == "<module>":
            caller = frame.f_back
            if caller is not None and caller.f_code.co_filename.startswith(
                _IMPORT_FRAME_PREFIX
            ):
                return True
        frame = frame.f_back
    return False


LINE_OBSERVATION_SCHEMA = 2
# Tool 3 observes functions for the unit partition; lines use their own id.
_LINE_TOOL_ID = 4
# A repository interpreter started for one of these modules runs only a fixed
# helper (the process broker, the browser runtime probe), not the product a
# test drives; it is not required to leave an observation. Lines only such a
# helper runs are never recorded, so a change to them falls back to import
# selection.
_UNOBSERVED_MODULES = frozenset(
    {
        "perdura.infra.process.broker_server",
        "perdura.infra.setup.playwright_runtime_probe",
    }
)


def _ranges(mask: int) -> list[int]:
    """Bit `n` set for line `n`, as flat inclusive `[start, end, ...]` runs."""
    runs: list[int] = []
    bits = bin(mask)[:1:-1]
    line = bits.find("1")
    while line != -1:
        end = bits.find("0", line)
        end = len(bits) if end == -1 else end
        runs.extend((line, end - 1))
        line = bits.find("1", end)
    return runs


def _content_source(path: str) -> str | None:
    """`@<sha256>@<path>` for a product copy outside the repository."""
    if not path.endswith(".py") or path.startswith(_STANDARD_ROOTS):
        return None
    site = f"{os.sep}site-packages{os.sep}"
    if site in path and f"{site}perdura{os.sep}" not in path:
        return None
    try:
        # Not through `open`, which this collector observes for test reads.
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            content = os.read(descriptor, os.fstat(descriptor).st_size)
        finally:
            os.close(descriptor)
    except OSError:
        return None
    return f"@{hashlib.sha256(content).hexdigest()}@{path}"


_STANDARD_ROOTS = tuple(
    {
        os.path.realpath(sys.base_prefix) + os.sep,
        os.path.realpath(sys.base_exec_prefix) + os.sep,
    }
)


class LineCollector:
    """One pytest process's observation of the repository lines tests execute.

    Every line event is disabled after its first report and re-enabled when a
    test or a higher-scoped fixture starts, so each test file sees every line
    it runs. A higher-scoped fixture's setup counts for every test using it.
    Function lines run while no test runs are recorded as outside; module and
    class bodies run at import and are not. Code run from a copy outside the
    repository, such as a Plugin's cache entry, is recorded by its content.

    The product processes a test starts observe themselves
    (`test_line_child`). This process records when each test ran, which of
    its descendant processes were alive when each test started and ended, and
    which product interpreters it started, so the publication can add a
    product process's lines to every test file that ran while it lived. A
    started interpreter that left no observation makes its test file opaque,
    as does a fork of this process.
    """

    def __init__(self, output: Path, root: Path) -> None:
        self._output = output
        resolved = root.resolve()
        self._root = str(resolved) + os.sep
        self._raw_root = str(root.absolute()) + os.sep
        self._excluded = tuple(
            str(resolved / name) + os.sep for name in (".venv", "node_modules", ".git")
        )
        self._interpreter = sys.executable
        self._sources_by_file: dict[str, int | None] = {}
        self._sources: list[str] = []
        self._source_index: dict[str, int] = {}
        self._current: dict[int, set[int]] | None = None
        self._current_reads: set[int] | None = None
        self._current_file: str | None = None
        self._outside: dict[int, set[int]] = {}
        self._outside_reads: set[int] = set()
        self._fixtures: dict[int, tuple[dict[int, set[int]], set[int]]] = {}
        self._files: dict[str, dict[int, int]] = {}
        self._reads: dict[str, set[int]] = {}
        self._opaque: set[str] = set()
        self._timeline: list[tuple[str, float, float]] = []
        self._spawned_processes: list[tuple[int, str, str]] = []
        self._samples: list[tuple[float, list[tuple[int, float]]]] = []
        self._process = psutil.Process()
        self._unavailable: str | None = None
        self._restore: list[Callable[[], None]] = []

    # -- paths ---------------------------------------------------------------

    def _relative(self, filename: str) -> str | None:
        try:
            resolved = os.path.realpath(filename)
        except Exception:
            # A test may patch os.stat or os.lstat to forbid filesystem access;
            # the collector must never raise into it.
            return None
        if resolved.startswith(self._root):
            if resolved.startswith(self._excluded):
                return None
            return resolved[len(self._root) :].replace(os.sep, "/")
        return None

    def _index(self, relative: str) -> int:
        index = self._source_index.get(relative)
        if index is None:
            index = len(self._sources)
            self._source_index[relative] = index
            self._sources.append(relative)
        return index

    # -- monitoring ----------------------------------------------------------

    def _line(self, code: CodeType, line: int) -> object:
        # Keyed by file name: a code object's hash covers its constants, which
        # for a large literal table costs more than the event itself.
        filename = code.co_filename
        source = self._sources_by_file.get(filename, -1)
        if source == -1:
            relative = self._relative(filename)
            if relative is None:
                try:
                    relative = _content_source(os.path.realpath(filename))
                except Exception:
                    relative = None
            source = None if relative is None else self._index(relative)
            self._sources_by_file[filename] = source
        if source is not None:
            current = self._current
            if current is not None:
                current.setdefault(source, set()).add(line)
            elif code.co_flags & 0x1:
                self._outside.setdefault(source, set()).add(line)
        return sys.monitoring.DISABLE

    def _start_monitoring(self) -> None:
        monitoring = sys.monitoring
        try:
            monitoring.use_tool_id(_LINE_TOOL_ID, "perdura-test-lines")
        except ValueError as error:
            self._unavailable = f"monitoring tool id unavailable: {error}"
            return
        monitoring.register_callback(_LINE_TOOL_ID, monitoring.events.LINE, self._line)
        monitoring.set_events(_LINE_TOOL_ID, monitoring.events.LINE)

    def _stop_monitoring(self) -> None:
        if self._unavailable is None:
            sys.monitoring.set_events(_LINE_TOOL_ID, 0)
            sys.monitoring.register_callback(
                _LINE_TOOL_ID, sys.monitoring.events.LINE, None
            )
            sys.monitoring.free_tool_id(_LINE_TOOL_ID)

    def _restart(self) -> None:
        if self._unavailable is None:
            sys.monitoring.restart_events()

    # -- effects -------------------------------------------------------------

    def _wrap(self, owner: object, name: str, observe: Callable[..., None]) -> None:
        original = getattr(owner, name)

        def wrapper(*arguments: object, **keywords: object) -> object:
            try:
                observe(*arguments, **keywords)
            except Exception:  # noqa: S110 -- observation never fails a test
                pass
            return original(*arguments, **keywords)

        setattr(owner, name, wrapper)
        self._restore.append(lambda: setattr(owner, name, original))

    def _wrap_after(
        self, owner: object, name: str, observe: Callable[..., None]
    ) -> None:
        original = getattr(owner, name)

        def wrapper(*arguments: object, **keywords: object) -> object:
            result = original(*arguments, **keywords)
            try:
                observe(result, *arguments, **keywords)
            except Exception:  # noqa: S110 -- observation never fails a test
                pass
            return result

        setattr(owner, name, wrapper)
        self._restore.append(lambda: setattr(owner, name, original))

    def _opened(self, file: object, *_arguments: object, **_keywords: object) -> None:
        if isinstance(file, Path):
            path = str(file)
        elif isinstance(file, str):
            path = file
        else:
            return
        relative = self._relative(os.path.abspath(path))
        if relative is None:
            return
        source = self._index(relative)
        if self._current_reads is not None:
            self._current_reads.add(source)
        else:
            self._outside_reads.add(source)

    def _runs_product_python(self, program: object, argv: object) -> bool:
        listed: list[object] = list(argv) if isinstance(argv, (list, tuple)) else [argv]
        values = [_text(value) for value in listed]
        if any(value in _UNOBSERVED_MODULES for value in values):
            return False
        executable = _text(program) or (values[0] if values else "")
        absolute = os.path.abspath(executable) if os.sep in executable else executable
        name = os.path.basename(absolute)
        if name in {"uv", "perdura"} or absolute == self._interpreter:
            return True
        # The repository's interpreters and the sealed runtime a sandbox runs,
        # which lives under the Git common directory.
        return name.startswith("python") and absolute.startswith(
            (self._root, self._raw_root)
        )

    def _spawned(self, pid: object, program: object, argv: object) -> None:
        if (
            self._current_file is not None
            and isinstance(pid, int)
            and self._runs_product_python(program, argv)
        ):
            kind = launched_kind(program, argv)
            if kind is not None:
                self._spawned_processes.append((pid, self._current_file, kind))

    def _forked(self, *_arguments: object, **_keywords: object) -> None:
        if self._current_file is not None:
            self._opaque.add(self._current_file)

    def _install_effect_observers(self) -> None:
        def popen(
            _result: object,
            process: subprocess.Popen[bytes],
            args: object,
            executable: object,
            *_rest: object,
            **_kw: object,
        ) -> None:
            self._spawned(process.pid, executable, args)

        def spawn(
            pid: object, path: object, argv: object, *_rest: object, **_kw: object
        ) -> None:
            self._spawned(pid, path, argv)

        self._wrap_after(subprocess.Popen, "_execute_child", popen)
        for name in ("posix_spawn", "posix_spawnp"):
            if hasattr(os, name):
                self._wrap_after(os, name, spawn)
        self._wrap_after(multiprocessing.util, "spawnv_passfds", spawn)
        if hasattr(os, "fork"):
            self._wrap(os, "fork", self._forked)
        self._wrap(builtins, "open", self._opened)
        self._wrap(io, "open", self._opened)

    # -- pytest hooks --------------------------------------------------------

    def _sample(self) -> None:
        """Record which descendant processes are alive now."""
        alive: list[tuple[int, float]] = []
        try:
            for child in self._process.children(recursive=True):
                try:
                    alive.append((child.pid, child.create_time()))
                except psutil.Error:
                    continue
        except psutil.Error:
            pass
        self._samples.append((time.time(), alive))

    def pytest_sessionstart(self) -> None:
        self._start_monitoring()
        self._install_effect_observers()

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Iterator[None]:
        executed: dict[int, set[int]] = {}
        reads: set[int] = set()
        self._current = executed
        self._current_reads = reads
        self._current_file = item.nodeid.split("::", 1)[0]
        self._sample()
        started = time.time()
        self._restart()
        try:
            yield
        finally:
            self._sample()
            self._current = None
            self._current_reads = None
            file = self._current_file
            self._current_file = None
            self._timeline.append((file, started, time.time()))
            fixture_info = getattr(item, "_fixtureinfo", None)
            definitions = fixture_info.name2fixturedefs.values() if fixture_info else ()
            for chain in definitions:
                for definition in chain:
                    own = self._fixtures.get(id(definition))
                    if own is not None:
                        _merge(executed, own[0])
                        reads |= own[1]
            masks = self._files.setdefault(file, {})
            for source, lines in executed.items():
                mask = masks.get(source, 0)
                for line in lines:
                    mask |= 1 << line
                masks[source] = mask
            self._reads.setdefault(file, set()).update(reads)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_fixture_setup(
        self, fixturedef: pytest.FixtureDef[object]
    ) -> Iterator[None]:
        parent = self._current
        parent_reads = self._current_reads
        if parent is None or parent_reads is None or fixturedef.scope == "function":
            yield
            return
        own: dict[int, set[int]] = {}
        own_reads: set[int] = set()
        self._current = own
        self._current_reads = own_reads
        self._restart()
        try:
            yield
        finally:
            self._current = parent
            self._current_reads = parent_reads
            stored = self._fixtures.setdefault(id(fixturedef), ({}, set()))
            _merge(stored[0], own)
            stored[1].update(own_reads)
            _merge(parent, own)
            parent_reads |= own_reads

    def pytest_sessionfinish(self) -> None:
        self._stop_monitoring()
        for restore in reversed(self._restore):
            restore()
        self._output.mkdir(parents=True, exist_ok=True)
        document = {
            "schema_version": LINE_OBSERVATION_SCHEMA,
            "unavailable": self._unavailable,
            "sources": self._sources,
            "files": {
                file: {str(source): _ranges(mask) for source, mask in masks.items()}
                for file, masks in self._files.items()
            },
            "reads": {file: sorted(reads) for file, reads in self._reads.items()},
            "outside": {
                str(source): _ranges(sum(1 << line for line in set(lines)))
                for source, lines in self._outside.items()
            },
            "outside_reads": sorted(self._outside_reads),
            "opaque": sorted(self._opaque),
            "worker": os.getpid(),
            "timeline": [list(entry) for entry in self._timeline],
            "samples": [
                [moment, [list(entry) for entry in alive]]
                for moment, alive in self._samples
            ],
            "spawned": [list(entry) for entry in self._spawned_processes],
        }
        target = self._output / f"lines-{os.getpid()}.json"
        staging = target.with_suffix(".partial")
        staging.write_text(json.dumps(document), encoding="utf-8")
        staging.replace(target)


def _text(value: object) -> str:
    """A launch argument as text, or empty for anything that is not a path."""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return os.fsdecode(value)
    if isinstance(value, Path):
        return str(value)
    return ""


def _merge(target: dict[int, set[int]], source: dict[int, set[int]]) -> None:
    for key, lines in source.items():
        target.setdefault(key, set()).update(lines)


def register(config: pytest.Config) -> None:
    """Register a collector when the gate asked for an observation."""
    output = os.environ.get(IMPACT_DIR_ENV)
    if output:
        config.pluginmanager.register(
            ImpactCollector(Path(output), config.rootpath), "perdura-test-impact"
        )
    lines = os.environ.get(LINES_DIR_ENV)
    if lines:
        # The environment's start hook observes every interpreter of a
        # recording run, this one included; the collector observes it instead.
        observer = sys.modules.get(OBSERVER_MODULE)
        current = getattr(observer, "current", None)
        started = current() if callable(current) else None
        abandon = getattr(started, "abandon", None)
        if callable(abandon):
            abandon()
        config.pluginmanager.register(
            LineCollector(Path(lines), config.rootpath), "perdura-test-lines"
        )
