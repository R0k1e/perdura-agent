"""A web.request start returns inside INLINE; get() parks on a stalled origin.

SYSCALL-GUARD-002/003/005 used `web.fetch` as the production EXTERNAL HTTP
stall. After `web.request` became a Handle, start is INLINE and HTTP runs in
the background. These runs prove that Handle contract through one real Run
against the public host.

The one test double is the LLM provider endpoint and the origin the Web tool
reaches: both are true external edges. The origin never answers, which is what
The one test double is the LLM provider endpoint and the origin the Web tool
reaches: both are true external edges. The origin never answers, which is what
a stalled request is. One Host serves two Runs against that origin: one Step
starts two requests and goes on, and one reads a request before it is ready.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml
from helpers.http_app import (
    open_test_http_client,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_object,
    observed_once,
)
from perdura.abi.json import JsonObject
from perdura.bootstrap import application_host
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.plugin.manager import PluginPackage
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.plugin.package_root_store import PluginPackageRootStore

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.sandbox"),
    pytest.mark.xdist_group("a-syscall-fails-before-its-step-does"),
]

_OBSERVATION_KEY = "a-syscall-fails-before-its-step-does"
# Start is INLINE. A 25 s Step budget is enough for two starts plus a later
# syscall even when the origin never answers.
_STEP_DEADLINE_SECONDS = 25

_ORIGIN_HOST = "0.0.0.0"

# The deleted EXTERNAL stall sentence. Start must not emit it; uncaught get()
# fails its own Step after the five-second settle.
_STOPPED_SENTENCE = "stopped after 20 s"
_OPEN_BUILTIN_PLUGIN_PACKAGE_SNAPSHOT = (
    application_host.open_builtin_plugin_package_snapshot
)


@contextmanager
def _builtin_packages_for_syscall_tests(
    package_roots: PluginPackageRootStore,
    sources: tuple[CanonicalPluginPackage, ...],
) -> Iterator[tuple[PluginPackage, ...]]:
    """Retain the Host-required builtins while excluding unrelated email setup."""

    with _OPEN_BUILTIN_PLUGIN_PACKAGE_SNAPSHOT(package_roots, sources) as packages:
        yield tuple(package for package in packages if package.manifest.name != "email")


def _exclude_email_from_test_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        application_host,
        "open_builtin_plugin_package_snapshot",
        _builtin_packages_for_syscall_tests,
    )


class _StallingOrigin:
    """An origin that accepts a request and never answers it."""

    def __init__(self) -> None:
        released = threading.Event()
        self._released = released

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                released.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
                self.send_error(504, "the stalling fixture never answers")

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer((_ORIGIN_HOST, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _StallingOrigin:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        del exc
        self._released.set()
        self._server.shutdown()
        self._server.server_close()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed GET against the fixture stalling origin using its integer port and await its handle; the generated program contains no shell or installer operation.",
)
def _uncaught_stall_program(port: int) -> ExecutePythonTurn:
    """Let uncaught get() end its own Step after the five-second settle."""

    return execute_python_turn(
        "Starting a stalled request and reading it before it is ready.",
        f"""handle = await web.request(
    "GET",
    "http://{_ORIGIN_HOST}:{port}/stall",
    timeout=30,
)
await handle.get()""",
    )


_RETURN_CONSTANT_PROGRAM = execute_python_turn(
    "Returning after the Step that failed.",
    """await handle.cancel()
return {"observed": True}""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit two fixed fixture GET requests using the integer origin port, read skill.list, and write a JSON observation report; no process launch or package installation is generated.",
)
def _too_late_program(port: int) -> ExecutePythonTurn:
    """Two INLINE starts against a stalling origin still leave room for a later call."""

    return execute_python_turn(
        "Starting two stalled requests, then reading state.",
        f"""first = await web.request(
    "GET",
    "http://{_ORIGIN_HOST}:{port}/stall",
    timeout=30,
)
second = await web.request(
    "GET",
    "http://{_ORIGIN_HOST}:{port}/stall",
    timeout=30,
)
later = await skill.list()
report = {{
    "first": type(first).__name__,
    "second": type(second).__name__,
    "later_ran": later is not None,
}}
from pathlib import Path
import json
(Path(me.workspace) / "report.json").write_text(
    json.dumps(report), encoding="utf-8"
)
await first.cancel()
await second.cancel()
return True""",
    )


def _set_step_deadline(store_root: Path, seconds: int) -> None:
    """Give the Step's compute deadline one value in this instance's overlay."""

    config_path = instance_config_path(store_root)
    overlay = (
        yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if config_path.exists()
        else None
    ) or {}
    runtime = overlay.setdefault("runtime", {})
    runtime.setdefault("step_execution", {})["runtime_operation_timeout_seconds"] = (
        seconds
    )
    config_path.write_text(yaml.safe_dump(overlay, sort_keys=True), encoding="utf-8")


async def _two_runs(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    _exclude_email_from_test_context(monkeypatch)
    with _StallingOrigin() as origin:
        # Each scenario owns a Host lifetime and its exact script. A completed
        # request can still publish handle.ready after cancellation; closing
        # this Host joins that work before the next scenario has any script.
        store_root = root / "two-starts" / "instance"
        store_root.mkdir(parents=True, exist_ok=True)
        async with scripted_inference(
            store_root, monkeypatch, (_too_late_program(origin.port),)
        ):
            _set_step_deadline(store_root, _STEP_DEADLINE_SECONDS)
            async with open_test_http_client(store_root) as client:
                two_starts = await execute_agent_program(
                    client,
                    "call with no Step left",
                )
                two_start_steps = await read_test_context_steps(
                    store_root, two_starts.context_id
                )
                two_start_errors = [
                    step.error for step in two_start_steps if step.error is not None
                ]
                assert two_start_errors == [], two_start_errors
                report = json_object(
                    json.loads(
                        (
                            context_workspace_root(store_root, two_starts.context_id)
                            / "report.json"
                        ).read_text(encoding="utf-8")
                    ),
                    context="two-start run output",
                )

        store_root = root / "uncaught" / "instance"
        store_root.mkdir(parents=True, exist_ok=True)
        async with scripted_inference(
            store_root,
            monkeypatch,
            (_uncaught_stall_program(origin.port), _RETURN_CONSTANT_PROGRAM),
        ):
            _set_step_deadline(store_root, _STEP_DEADLINE_SECONDS)
            async with open_test_http_client(store_root) as client:
                uncaught = await execute_agent_program(
                    client,
                    "let a stalled read end its own Step",
                )
                uncaught_steps = await read_test_context_steps(
                    store_root, uncaught.context_id
                )
                assert uncaught_steps, "the uncaught get() Step must have been recorded"
                uncaught_context = await read_test_context_step_context(
                    store_root,
                    uncaught.context_id,
                    uncaught_steps[0].step_id,
                )
                assert uncaught_context.mailbox_items is not None
    return {
        "two_starts": {
            "report": report,
            "step_errors": two_start_errors,
        },
        "uncaught": {
            "output": uncaught.output,
            "error": None if uncaught.error is None else repr(uncaught.error),
            "first_step_error": uncaught_steps[0].error,
            "first_step_mailbox": "\n".join(
                item.message.model_dump_json()
                for item in uncaught_context.mailbox_items
            ),
        },
    }


async def _run(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _two_runs(attempt_root, monkeypatch),
    )
    run = observation[name]
    assert isinstance(run, dict), name
    return run


def _two_start_report(run: JsonObject) -> JsonObject:
    report = run["report"]
    assert isinstance(report, dict)
    return report


@pytest.mark.anyio
async def test_a_stalled_syscall_raises_inside_its_step(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SYSCALL-GUARD-002: start returns a Handle and the Step continues."""

    run = await _run(module_temp_root, monkeypatch, "two_starts")
    report = _two_start_report(run)

    # Start returned a Handle inside INLINE; the syscall after it in the same
    # block ran. The origin never answering did not stall the Step.
    assert report["later_ran"] is True, report
    assert report["first"] == "WebRequestHandle", report
    assert run["step_errors"] == [], run["step_errors"]


@pytest.mark.anyio
async def test_a_call_made_too_late_is_refused_before_it_starts(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SYSCALL-GUARD-003: INLINE starts do not consume the old EXTERNAL stall."""

    report = _two_start_report(await _run(module_temp_root, monkeypatch, "two_starts"))

    assert report["first"] == "WebRequestHandle", report
    assert report["second"] == "WebRequestHandle", report
    assert report["later_ran"] is True, report


@pytest.mark.anyio
async def test_an_uncaught_stop_states_one_sentence_on_the_step_report(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SYSCALL-GUARD-005: uncaught get() fails its own Step after the settle."""

    run = await _run(module_temp_root, monkeypatch, "uncaught")

    assert run["output"] == {"observed": True}, run["error"]
    first_step_error = run["first_step_error"]
    assert first_step_error is not None, run
    assert isinstance(first_step_error, str)
    assert _STOPPED_SENTENCE not in first_step_error
    stated = run["first_step_mailbox"]
    assert isinstance(stated, str)
    assert _STOPPED_SENTENCE not in stated, stated
