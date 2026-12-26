"""Shared test-process decisions for every controlled Perdura test root."""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import socket
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import settings as hypothesis_settings
from loguru import logger
from perdura.abi.execution.process_environment import PERDURA_DASHBOARD_PORT_ENV
from perdura.infra import update_surface
from perdura.infra.config.sdk_environment import configure_host_sdk_environment
from perdura.infra.plugin.builtin_declaration_documents import (
    write_builtin_declaration_documents,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.sandbox.spare_sandbox import SpareSandboxProcesses
from perdura.primitive.identity_span import CROSS_CHECK_INCREMENTAL_STATE_ENV

configure_host_sdk_environment()

_KEYRING_ISOLATION_EXEMPT_MARKERS = frozenset({"network"})
_INTEGRATION_PATH_PARTS = ("tests", "integration")
_ASSET_REPORT_ENV = "PERDURA_INTEGRATION_ASSET_REPORT_DIR"

collect_ignore = [
    "tools/perdura_development/scripts/validation/test_gate.py",
    "tools/perdura_development/scripts/validation/test_dependence.py",
]

REPOSITORY_ROOT = Path(__file__).parent
_RELEASE_INPUT_AUTHORITY = (
    REPOSITORY_ROOT
    / "tools"
    / "perdura_development"
    / "scripts"
    / "validation"
    / "dashboard_release_input.py"
)
_VALIDATION_SCRIPT_ROOT = _RELEASE_INPUT_AUTHORITY.parent
if str(_VALIDATION_SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(_VALIDATION_SCRIPT_ROOT))

pytest_plugins = ("waiting_stacks",)


def _load_release_input_authority():
    """Load the module that owns when the Dashboard release input is current.

    Loaded by path rather than imported: a conftest is read before the paths
    pytest configures are in place, and this authority is also the one the
    validation gate and `worktree-prepare` call, so it cannot live in the test
    tree either.

    It lives in *this* conftest rather than in a test root's, because both
    controlled roots need it: `apps/perdura-cli/tests` seeds real Task environments
    too, and a fixture defined under `packages/perdura/tests` cannot be reached
    from there.
    """
    spec = importlib.util.spec_from_file_location(
        "perdura_tests_dashboard_release_input", _RELEASE_INPUT_AUTHORITY
    )
    if spec is None or spec.loader is None:
        raise ImportError(
            "location=conftest.py "
            "cause=the Dashboard release-input authority is unloadable "
            f"context=path={_RELEASE_INPUT_AUTHORITY} expected=an importable module"
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_release_input = _load_release_input_authority()
# Before any fixture runs: this process and every child it launches use a home
# of their own, so no test can read the developer's logins or Keychain.
importlib.import_module("isolated_user_home").isolate_test_process_home(os.environ)
# Nor can one start the installed Tailscale, whatever path names it.
importlib.import_module("installed_tailscale").refuse_to_start_installed_tailscale(
    os.environ
)
# Nor does any of them leave this machine, unless the test says so by its marker.
sys.path.insert(0, str(_VALIDATION_SCRIPT_ROOT / "outside_network"))
_refuse_outside = importlib.import_module("refuse_outside")
_OUTSIDE_RECORD = Path(os.environ["HOME"]) / "outside-attempts.jsonl"
_refuse_outside.hold_processes_to_this_machine(os.environ, _OUTSIDE_RECORD)
_refuse_outside.refuse_to_go_outside()
_OUTSIDE_MARKERS = ("network", "environment_install", "platform_package_manager")
# The gate's prebuild links the same run root, so both use one authority.
_schedule_weights = importlib.import_module("schedule_weights")
_SCHEDULE_WEIGHTS_INI = "schedule_weights"
_PRIORITY_NODES_OPTION = "--priority-nodes"
_SELECTED_NODES_OPTION = "--selected-nodes-report"
_scratch_tree_deletion = importlib.import_module("scratch_tree_deletion")
_store_connection_release = importlib.import_module("store_connection_release")

# How many of one worker's scratch trees may wait for removal at once. A Task
# environment clone costs about 24 MB of APFS metadata whether the volume is RAM
# or disk (its data blocks are shared with the cache entry), so two waiting
# trees per worker hold well under a gigabyte across twelve workers even for a
# test that materialized several clones -- far inside the 16 GiB integration
# volume. A worker finishes about one clone-heavy test a minute and removes
# one in 3-15 s, so the backlog rarely reaches two; when it does, the next
# teardown removes its own tree, and usage cannot grow past this.
_MAX_PENDING_SCRATCH_TREES_PER_WORKER = 2
_PHASE_PASSED = pytest.StashKey[dict[str, bool]]()


def _is_integration_item(item: pytest.Item) -> bool:
    parts = item.path.parts
    return any(
        parts[index : index + len(_INTEGRATION_PATH_PARTS)] == _INTEGRATION_PATH_PARTS
        for index in range(len(parts) - len(_INTEGRATION_PATH_PARTS) + 1)
    )


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addini(
        _SCHEDULE_WEIGHTS_INI,
        "rootdir-relative weight table that orders a --dist loadgroup run "
        "heaviest scheduling unit first; unset, units go most tests first",
        type="string",
        default="",
    )
    parser.addoption(
        _PRIORITY_NODES_OPTION,
        dest="priority_nodes",
        default=None,
        help="node list file whose nodes in this selection are dispatched first",
    )
    parser.addoption(
        _SELECTED_NODES_OPTION,
        dest="selected_nodes_report",
        default=None,
        help="directory where each collecting process lists the selected node ids",
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if os.environ.get("PERDURA_LOCAL_TEST_POLICY") == "1":
        with (
            REPOSITORY_ROOT / "tools/perdura_development/config/test-gates.toml"
        ).open("rb") as handle:
            policy = tomllib.load(handle)
        jobs = policy["ci_only_jobs"]
        deselected: list[pytest.Item] = []
        explicit: list[str] = []
        for argument in config.args:
            path, separator, selection = argument.partition("::")
            if separator:
                selected_path = Path(path)
                if selected_path.is_absolute():
                    path = selected_path.relative_to(REPOSITORY_ROOT).as_posix()
                explicit.append(f"{path}::{selection}")
        for item in items:
            owned = tuple(
                marker
                for marker in policy["dedicated_markers"]
                if item.get_closest_marker(marker) is not None
            )
            if owned and any(
                item.nodeid == target
                or item.nodeid.startswith((target + "[", target + "@"))
                for target in explicit
            ):
                raise pytest.UsageError(
                    f"Local execution refuses CI-only node {item.nodeid}; "
                    f"owning CI job: {', '.join(jobs[marker] for marker in owned)}"
                )
            if owned:
                deselected.append(item)
        if deselected:
            excluded = set(deselected)
            items[:] = [item for item in items if item not in excluded]
            config.hook.pytest_deselected(items=deselected)
    # Run after pytest has grouped parametrized fixtures, or that grouping
    # would replace the measured dispatch order.
    # xdist sets `loadgroup` on each worker of a `--dist loadgroup` run, whose
    # collection is the one the controller dispatches from; it resets the
    # worker's own `dist` to "no".
    if config.getoption("loadgroup", default=False):
        items[:] = _heaviest_unit_first(config, items)
    priority = config.getoption("priority_nodes")
    if priority is not None:
        items[:] = _priority_units_first(Path(priority), items)


def _priority_units_first(path: Path, items: list[pytest.Item]) -> list[pytest.Item]:
    """Dispatch the listed nodes' scheduling units before the rest.

    Ordering only: every item stays selected. Every worker reads the same file
    and computes the same order, as xdist requires of a worker collection.
    """

    try:
        listed = _schedule_weights.load_node_list(path)
    except ValueError as error:
        raise pytest.UsageError(str(error)) from error
    if not listed:
        return items
    units: list[tuple[str, str, pytest.Item]] = []
    for item in items:
        unit = _schedule_weights.scheduling_unit(item.nodeid, _xdist_group_names(item))
        # xdist may already have appended its group; priority names retain the
        # original pytest node id that the gate reports to the engine.
        node_id = item.nodeid.removesuffix(f"@{unit}")
        units.append((unit, node_id, item))
    return _schedule_weights.priority_first(units, listed)


def _heaviest_unit_first(
    config: pytest.Config, items: list[pytest.Item]
) -> list[pytest.Item]:
    """Hand `--dist loadgroup` its heaviest scheduling unit first.

    The gate passes `--no-loadscope-reorder`, so xdist dispatches units in the
    order collected here. Every worker computes the same order from the same
    collection and table, which is what xdist requires of a worker collection.
    """

    table = str(config.getini(_SCHEDULE_WEIGHTS_INI))
    try:
        weights = (
            _schedule_weights.load_weights(config.rootpath / table) if table else {}
        )
    except ValueError as error:
        raise pytest.UsageError(str(error)) from error
    units = [
        (_schedule_weights.scheduling_unit(item.nodeid, _xdist_group_names(item)), item)
        for item in items
    ]
    return _schedule_weights.heaviest_first(units, weights)


def _xdist_group_names(item: pytest.Item) -> list[str]:
    # Read as xdist reads them when it names a test's group.
    return [
        str(marker.args[0] if marker.args else marker.kwargs.get("name", "default"))
        for marker in item.iter_markers("xdist_group")
    ]


def pytest_collection_finish(session: pytest.Session) -> None:
    selected_root = session.config.getoption("selected_nodes_report")
    distributing = session.config.getoption("dist", default="no") != "no"
    if selected_root is not None and not (
        distributing and not hasattr(session.config, "workerinput")
    ):
        # Every collecting process writes its own file; under xdist each
        # worker collects the same selection and the controller, which
        # collects nothing, writes none.
        worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
        (Path(selected_root) / f"selected-{worker}-{os.getpid()}.json").write_text(
            json.dumps([item.nodeid for item in session.items]), encoding="utf-8"
        )
    report_root = os.environ.get(_ASSET_REPORT_ENV)
    if report_root is None:
        return
    inventory = []
    for item in session.items:
        if not _is_integration_item(item):
            continue
        inventory.append({"node_id": item.nodeid})
    destination = Path(report_root) / f"inventory-{os.getpid()}.jsonl"
    destination.write_text(
        "".join(json.dumps(item, sort_keys=True) + "\n" for item in inventory),
        encoding="utf-8",
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[object]):
    outcome = yield
    report = outcome.get_result()
    item.stash.setdefault(_PHASE_PASSED, {})[report.when] = report.passed
    report_root = os.environ.get(_ASSET_REPORT_ENV)
    if report_root is None or report.when != "call" or not _is_integration_item(item):
        return
    group = next(item.iter_markers("xdist_group"), None)
    payload = {
        "node_id": item.nodeid,
        "group": None if group is None else str(group.args[0]),
        "seconds": report.duration,
    }
    destination = Path(report_root) / f"worker-{os.getpid()}.jsonl"
    with destination.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """End the store connections this process's tests left open.

    Session fixtures are torn down with the last test, so nothing that owns a
    connection is still running here. A connection that is still open belongs
    to a test that failed before it closed its store, and its worker thread
    would keep this process from exiting after the failure was reported.
    """

    released = _store_connection_release.release_store_connections_left_open()
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if released and reporter is not None:
        reporter.write_line(
            f"store-connections-left-open released={released} "
            "(a test did not close a store it opened)"
        )


@pytest.fixture(scope="session", autouse=True)
def builtin_declaration_documents() -> None:
    """Write digest-keyed Builtin declaration documents for this checkout."""

    write_builtin_declaration_documents()


@pytest.fixture(scope="session")
def dashboard_release_input() -> None:
    """Make the Dashboard release input match the front-end sources.

    The bundle is gitignored, so no checkout carries it, and two
    unrelated-looking failures follow from its absence: nothing to serve for
    anything that opens the Dashboard, and no buildable `perdura` wheel for
    anything that seeds a Task environment. Before this was a declared
    dependency it was a chore, and the worktrees that skipped it read the second
    failure as a false red.

    Freshness is a fingerprint of the sources, not the presence of `index.html`:
    computing it costs about 30 ms, so a checkout that already holds a current
    bundle pays nothing.
    """
    _release_input.DashboardReleaseInput(
        checkout_root=REPOSITORY_ROOT
    ).require_current()


# Hypothesis fails an example that exceeds a per-example deadline. Run eight
# workers wide, that deadline measures contention for the machine rather than
# the code: one filesystem-touching example took 441ms on its first call and
# 0.45ms on the next, and the shard reported it as a defect. Every test that
# met this disabled the deadline where it happened to bite, which is why the
# rule existed in twenty-nine places and held wherever nobody had been bitten
# yet. It is one decision, so it is stated once.
hypothesis_settings.register_profile("perdura", deadline=None)
hypothesis_settings.load_profile("perdura")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Let a test whose marker says that its work is outside leave this machine."""

    if any(item.get_closest_marker(name) for name in _OUTSIDE_MARKERS):
        os.environ[_refuse_outside.ALLOWED_ENV] = "1"


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown() -> Iterator[None]:
    """Fail a test that tried to leave this machine.

    Read after every fixture has ended: a fixture may attempt it as well, and
    what a test replaced, such as a function of `os`, is itself again.
    """

    try:
        return (yield)
    finally:
        os.environ.pop(_refuse_outside.ALLOWED_ENV, None)
        attempts = _refuse_outside.take_attempts(_OUTSIDE_RECORD)
        if attempts:
            pytest.fail(
                "a test may not go outside this machine:\n"
                + "\n".join(json.dumps(attempt, indent=1) for attempt in attempts),
                pytrace=False,
            )


class _NothingPublished:
    """GitHub's answer for a product without a release, given on this machine."""

    status = 404

    def __init__(self, _host: str, timeout: int) -> None:
        del timeout

    def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
        del method, path, headers

    def getresponse(self) -> _NothingPublished:
        return self

    def read(self) -> bytes:
        return b"{}"

    def close(self) -> None:
        return None


@pytest.fixture(scope="session", autouse=True)
def _release_lookup_stays_here() -> Iterator[None]:
    """Every opened Dashboard page asks its Host for the latest release.

    A test about releases replaces this answer with its own.
    """

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(update_surface, "HTTPSConnection", _NothingPublished)
        yield


@pytest.fixture(autouse=True)
def _isolate_perdura_instance_dir(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    if any(
        marker.name in _KEYRING_ISOLATION_EXEMPT_MARKERS
        for marker in request.node.iter_markers()
    ):
        return
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / ".perdura"))


@pytest.fixture(autouse=True)
def _process_logging_ends_with_its_test() -> Iterator[None]:
    """Give the next test the logging that stood before this one.

    A CLI call inside the test process sets up the logging of a whole process:
    it binds Loguru to this test's stderr, which is closed afterwards, changes
    the shape of every record, and sends the libraries' records to Loguru. The
    handlers pytest keeps on the root logger are its own and stay.
    """

    root = logging.getLogger()
    level = root.level
    libraries = [
        (named, list(named.handlers), named.level, named.propagate)
        for named in tuple(root.manager.loggerDict.values())
        if isinstance(named, logging.Logger)
    ]
    yield
    installed = [
        handler
        for handler in root.handlers
        if type(handler).__module__.startswith("perdura.")
    ]
    if not installed:
        return
    # Loguru starts with one plain handler on stderr and an unchanged record.
    logger.configure(handlers=[{"sink": sys.stderr}], patcher=lambda _record: None)
    for handler in installed:
        root.removeHandler(handler)
    root.setLevel(level)
    for named, handlers, named_level, propagate in libraries:
        named.handlers[:] = handlers
        named.setLevel(named_level)
        named.propagate = propagate


_SHIPPED_SPARES = SpareSandboxProcesses.__init__


@pytest.fixture(autouse=True)
def _no_sandbox_spares(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test Host keeps no spare sandbox unless its test asks for one.

    A spare is one more interpreter per Host, and a test that finds, counts or
    kills a Task's sandbox must see only that sandbox. `sandbox_spares` gives a
    test the shipped capacity.
    """

    def without_spares(
        self: SpareSandboxProcesses, *, registry: ProcessRegistry, capacity: int
    ) -> None:
        del capacity
        _SHIPPED_SPARES(self, registry=registry, capacity=0)

    monkeypatch.setattr(SpareSandboxProcesses, "__init__", without_spares)


@pytest.fixture
def sandbox_spares(monkeypatch: pytest.MonkeyPatch, _no_sandbox_spares: None) -> None:
    """Host spares at the shipped capacity for this test."""
    monkeypatch.setattr(SpareSandboxProcesses, "__init__", _SHIPPED_SPARES)


def _run_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The root every worker of this run shares, on the filesystem of each.

    Under xdist `getbasetemp()` is this worker's own `popen-gw<n>` directory and
    its parent is the run's root; without xdist there is no worker directory to
    climb out of, and climbing anyway would reach a location pytest reuses
    across runs.
    """

    basetemp = tmp_path_factory.getbasetemp()
    return basetemp.parent if basetemp.name.startswith("popen-gw") else basetemp


@pytest.fixture(scope="session")
def scratch_tree_deleter(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[_scratch_tree_deletion.BackgroundTreeDeleter]:
    """This worker's one owner of removing scratch trees once they are used.

    Its pending directory sits beside the workers' own directories rather than
    inside one, so a tree waiting for removal is never reported as a test that
    did not tear down. Draining at session end, before the worker exits, is
    what lets the gate remove its root and unmount its volume with nothing
    still being removed.
    """

    deleter = _scratch_tree_deletion.BackgroundTreeDeleter(
        _run_root(tmp_path_factory) / "pending-deletion" / str(os.getpid()),
        max_pending_trees=_MAX_PENDING_SCRATCH_TREES_PER_WORKER,
    )
    try:
        yield deleter
    finally:
        deleter.drain()


@pytest.fixture
def tmp_path(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    scratch_tree_deleter: _scratch_tree_deletion.BackgroundTreeDeleter,
) -> Iterator[Path]:
    """Pytest's `tmp_path`, whose teardown does not wait for the removal.

    Its name is given once in this worker, unlike pytest's own. Which trees are
    kept is pytest's choice: a tree is reclaimed exactly when `tmp_path_retention_policy` would
    have removed it, and a failed test's tree stays where it was.
    """

    name = scratch_tree_deleter.unused_name(re.sub(r"[\W]", "_", request.node.name))
    path = tmp_path_factory.mktemp(name, numbered=False)
    yield path
    phases = request.node.stash.get(_PHASE_PASSED, {})
    if _scratch_tree_deletion.reclaims_test_tree(
        retention_policy=request.config.getini("tmp_path_retention_policy"),
        call_passed=phases.get("call", True),
    ):
        scratch_tree_deleter.discard(path)


@pytest.fixture(scope="session")
def shared_task_environment_cache_root() -> Path:
    """Use the gate's explicitly prepared runtime without repairing its cache.

    Tests about construction or mutation use an independent cache under their
    own scratch root; ordinary Hosts share this already proven immutable input.
    """

    preparation = importlib.import_module("prepared_environment")
    override = os.environ.get("PERDURA_TASK_ENVIRONMENT_CACHE_DIR", "").strip()
    root = (
        Path(override)
        if override
        else preparation.preparation_root(REPOSITORY_ROOT) / "task-environments"
    )
    if not root.is_dir():
        raise pytest.UsageError(
            "Prepared runtime cache is absent; run mise exec -- just prepare"
        )
    return root


@pytest.fixture(autouse=True)
def _share_one_task_environment_cache(
    monkeypatch: pytest.MonkeyPatch,
    shared_task_environment_cache_root: Path,
) -> None:
    """Point every composed Host at the one run-wide cache root."""

    monkeypatch.setenv(
        "PERDURA_TASK_ENVIRONMENT_CACHE_DIR",
        str(shared_task_environment_cache_root),
    )


@pytest.fixture(scope="session")
def held_dashboard_port() -> Iterator[int]:
    """A loopback port this test process holds bound and never serves.

    It is every test Host's default listener port. A Host a test starts without
    choosing a port, or falls back to starting, fails to bind it rather than
    reaching the product default, where the operator's own Host listens.
    """

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        yield held.getsockname()[1]


@pytest.fixture(autouse=True)
def _default_hosts_to_the_held_port(
    monkeypatch: pytest.MonkeyPatch,
    held_dashboard_port: int,
) -> None:
    """Point every composed Host's default port at the held one."""

    monkeypatch.setenv(PERDURA_DASHBOARD_PORT_ENV, str(held_dashboard_port))


@pytest.fixture(autouse=True)
def _cross_check_incremental_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every commit a test drives prove its incremental decisions.

    The commit planner and the replaced-node validator decide what changed by
    identity. With this set, each of them also computes the full answer and
    refuses to proceed when the two differ, so every scenario in the suite is
    an equivalence check, including the Hosts a test starts as a subprocess.
    """

    monkeypatch.setenv(CROSS_CHECK_INCREMENTAL_STATE_ENV, "1")
