"""An abnormal end of Agent code stays the end of that code, observed end to end.

Every test drives the public Context API against a real instance, a real
inference peer and a real sandbox subprocess. A CPU ceiling or an abort ends
the process running the code, which leaves a core dump naming that CodeRun,
and the inference continues in a new process; the diagnosis archive the Host
builds carries the dump redacted. Code that raises `SystemExit` or an ordinary
exception fails in place, leaves no dump, and the process that raised it runs
the next code.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from zipfile import ZipFile

import anyio
import pytest
import yaml
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.http_app import (
    open_test_http_client,
    read_test_context_state,
)
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.execution.agent_signal import AgentSignal
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.bootstrap import application_host
from perdura.infra.config.paths import instance_config_path
from perdura.infra.diagnostics.bundle import (
    DiagnosticManifest,
    DiagnosticRedactionStatus,
    build_diagnostic_bundle,
    write_diagnostic_bundle,
)
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    context_workspace_root,
)
from perdura.infra.plugin.manager import PluginPackage
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.sandbox.code_run_protocol import CODE_RUN_FILENAME_PREFIX
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.execution.termination import CoreDump, core_dumps_root
from perdura.primitive.identities import ContextId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

_CPU_CEILING_SECONDS = 8
_OPEN_BUILTIN_PLUGIN_PACKAGE_SNAPSHOT = (
    application_host.open_builtin_plugin_package_snapshot
)

_PLAINTEXT_CREDENTIAL = "core-dump-plaintext-credential"  # pragma: allowlist secret

# Burning CPU past the ceiling makes the OS terminate the sandbox with SIGXCPU
# while agent code is on the stack -- the one death the dying process can still
# observe from inside. The block never reaches its last statement, so the value
# it would have handed back is written as a bare display rather than a return:
# a return is its own block, and a body that both spins
# and returns fails at its return, which would kill the death this test
# is about. The spin yields to the event loop now and then: code that holds
# the loop is told to the model, which ends the waiting call early, and this
# test is about the ceiling alone.
_BURN_CPU_CODE = execute_python_turn(
    "Burning CPU past the ceiling.",
    f"""import asyncio
import time
await man()
api_key = "{_PLAINTEXT_CREDENTIAL}"
survey_marker = "cpu-ceiling-marker"
wall_deadline = time.time() + 120.0
spins = 0
while time.time() < wall_deadline:
    spins += 1
    if spins % 100_000 == 0:
        await asyncio.sleep(0)
{{"spins": spins}}""",
)

# The CPU ceiling interrupts its CodeRun and the inference continues in a new
# process; it settles only after this later return.
_AFTER_CPU_CEILING_RETURN = execute_python_turn(
    "Returning after the CPU ceiling.",
    """"after-cpu-ceiling"  # perdura-test: report returned""",
)
# SIGABRT is catchable, so the dying process still observes its own death. The
# signal ends the process on the line that raises it, so nothing after it is
# reached.
_ABORT_CODE = execute_python_turn(
    "Aborting the sandbox process.",
    f"""import signal
api_key = "{_PLAINTEXT_CREDENTIAL}"
survey_marker = "abort-marker"
signal.raise_signal(signal.SIGABRT)
{{"survey_marker": survey_marker}}""",
)

# The signal is raised by a callback in an empty context while the code waits, so
# it always lands where the event loop's own work runs: between two turns of the
# code. A CPU ceiling reaches the same point whenever it expires there.
_DIE_BETWEEN_TURNS_CODE = execute_python_turn(
    "Dying while the event loop does its own work.",
    """import asyncio
import contextvars
import signal
await man()
survey_marker = "between-turns-marker"
asyncio.get_running_loop().call_soon(
    signal.raise_signal, signal.SIGXCPU, context=contextvars.Context()
)
await asyncio.Event().wait()""",
)

# The abort interrupts its CodeRun and the inference continues in a new
# process; it settles only after this later return.
_AFTER_ABORT_RETURN = execute_python_turn(
    "Returning after the sandbox death.",
    """"after-abort"  # perdura-test: report returned""",
)

# An Agent-raised BaseException is an ordinary CodeRun failure, not a death: the
# process that raised it runs the next CodeRun. The process id is compared
# rather than trusted to the namespace alone, because a restarted runtime may
# restore bindings but cannot keep its process.
_AGENT_SYSTEM_EXIT_CODE = execute_python_turn(
    "Ending the program the way a script would.",
    """import os
survey_marker = "system-exit-marker"
exiting_pid = os.getpid()
raise SystemExit(1)""",
)

_AFTER_SYSTEM_EXIT_CODE = execute_python_turn(
    "Observing what the same process still holds.",
    """import json
import os
from pathlib import Path

after_exit_report = {
    "survey_marker": survey_marker,
    "same_process": os.getpid() == exiting_pid,
}
(Path(me.workspace) / "after_exit.json").write_text(
    json.dumps(after_exit_report), encoding="utf-8"
)""",
)

_ORDINARY_FAILURE_CODE = execute_python_turn(
    "Failing the ordinary way.",
    """survey_marker = "ordinary-failure-marker"
raise ValueError("an ordinary failure")""",
)

_ORDINARY_SUCCESS_CODE = execute_python_turn(
    "Succeeding the ordinary way.",
    """survey_marker = "ordinary-success-marker"
True  # perdura-test: report returned""",
)


def _write_runtime_overlay(store_root: Path, runtime: dict[str, object]) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump({"runtime": runtime}, sort_keys=True),
        encoding="utf-8",
    )


def _cpu_ceiling_overlay() -> dict[str, object]:
    return {
        "security": {"rlimit_as_mb": 0.0, "rlimit_cpu_seconds": _CPU_CEILING_SECONDS}
    }


def _no_system_restart_overlay() -> dict[str, object]:
    """Keep system recovery restarts off, so each turn is the next CodeRun."""
    return {"execution": {"max_system_recovery_restarts": 0}}


@contextmanager
def _builtin_packages_without_email(
    package_roots: PluginPackageRootStore,
    sources: tuple[CanonicalPluginPackage, ...],
) -> Iterator[tuple[PluginPackage, ...]]:
    """Keep an unrelated Context email binding out of this core-dump fixture."""

    with _OPEN_BUILTIN_PLUGIN_PACKAGE_SNAPSHOT(package_roots, sources) as packages:
        yield tuple(package for package in packages if package.manifest.name != "email")


async def _run(client: Client, task: str):
    result_created = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result_created, Success), result_created
    result = await wait_for_context_completion(
        client, SDKContextIdentity(result_created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


@asynccontextmanager
async def _execute(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    responses: tuple[str, ...],
    runtime: dict[str, object],
    task: str,
) -> AsyncIterator[RunOutcome]:
    monkeypatch.setattr(
        application_host,
        "open_builtin_plugin_package_snapshot",
        _builtin_packages_without_email,
    )
    async with scripted_inference(store_root, monkeypatch, responses):
        _write_runtime_overlay(store_root, runtime)
        async with open_test_http_client(store_root) as client:
            yield await _run(client, task)


def _core_dumps(store_root: Path, context_id: ContextId) -> list[CoreDump]:
    """Every dump the Context's dying processes left, in the order they died."""

    root = core_dumps_root(
        context_runtime_artifacts_root(store_root.resolve(), context_id)
    )
    return sorted(
        (
            CoreDump.model_validate_json(path.read_text(encoding="utf-8"))
            for path in root.glob("*/*.core-dump.json")
        ),
        key=lambda dump: dump.timestamp,
    )


@pytest.mark.anyio
async def test_a_cpu_ceiling_death_interrupts_only_its_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"

    async with _execute(
        store_root,
        monkeypatch,
        responses=(_BURN_CPU_CODE, _AFTER_CPU_CEILING_RETURN),
        runtime=_cpu_ceiling_overlay(),
        task="exceed the sandbox CPU ceiling",
    ) as exhausted:
        # The ceiling interrupts the code that burned the CPU; the Agent goes on.
        assert exhausted.status is RunOutcomeStatus.RETURNED, exhausted.error
        assert exhausted.output == "after-cpu-ceiling"
        state = await read_test_context_state(
            store_root, ContextId(exhausted.context_id)
        )
        burned = state.code_runs.settlement(state.code_runs.records[0].code_run_id)
        assert burned is not None
        assert burned.outcome is CodeRunOutcome.INTERRUPTED, burned
        assert "SIGXCPU" in burned.detail, burned.detail

        # The dying process dumped the frame of the code that burned the CPU.
        dumps = _core_dumps(store_root, ContextId(exhausted.context_id))
        assert len(dumps) == 1, dumps
        (dump,) = dumps
        assert dump.context_id == exhausted.context_id
        assert dump.code_run_id == state.code_runs.records[0].code_run_id
        assert dump.exit_signal is AgentSignal.SIGXCPU
        assert "SIGXCPU" in dump.reason
        assert dump.timestamp > 0.0
        assert dump.traceback is not None
        assert CODE_RUN_FILENAME_PREFIX in dump.traceback
        assert dump.locals_snapshot["survey_marker"] == "'cpu-ceiling-marker'"
        assert "spins" in dump.locals_snapshot
        assert dump.last_syscalls
        assert all(entry.operation_id for entry in dump.last_syscalls)
        assert len(dump.last_syscalls) <= 20


@pytest.mark.anyio
async def test_a_death_between_the_turns_of_waiting_code_leaves_its_dump(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with _execute(
        store_root,
        monkeypatch,
        responses=(_DIE_BETWEEN_TURNS_CODE, _AFTER_CPU_CEILING_RETURN),
        runtime=_no_system_restart_overlay(),
        task="die while the event loop does its own work",
    ) as died:
        assert died.status is RunOutcomeStatus.RETURNED, died.error
        context_id = ContextId(died.context_id)
        state = await read_test_context_state(store_root, context_id)
        code_run_id = state.code_runs.records[0].code_run_id
        settled = state.code_runs.settlement(code_run_id)
        assert settled is not None
        assert settled.outcome is CodeRunOutcome.INTERRUPTED, settled

        dumps = _core_dumps(store_root, context_id)
        assert len(dumps) == 1, dumps
        (dump,) = dumps
        assert dump.code_run_id == code_run_id
        assert dump.exit_signal is AgentSignal.SIGXCPU
        assert dump.locals_snapshot["survey_marker"] == "'between-turns-marker'"
        assert dump.last_syscalls
        # The stack is the code's own, down to what it was waiting for.
        assert dump.traceback is not None
        assert CODE_RUN_FILENAME_PREFIX in dump.traceback
        assert "in wait" in dump.traceback


async def _no_death_observation(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    """One Run: an Agent-raised SystemExit, then an ordinary failure, then success."""
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with _execute(
        store_root,
        monkeypatch,
        responses=(
            _AGENT_SYSTEM_EXIT_CODE,
            _AFTER_SYSTEM_EXIT_CODE,
            _ORDINARY_FAILURE_CODE,
            _ORDINARY_SUCCESS_CODE,
        ),
        runtime=_no_system_restart_overlay(),
        task="exit from agent code, fail the ordinary way, and then carry on",
    ) as completed:
        state = await read_test_context_state(
            store_root, ContextId(completed.context_id)
        )
        settled = [
            state.code_runs.settlement(record.code_run_id)
            for record in state.code_runs.records
        ]
        return {
            "status": completed.status.value,
            "error": None if completed.error is None else repr(completed.error),
            "output": completed.output,
            "code_runs": [
                {
                    "outcome": None if item is None else item.outcome.value,
                    "error": None
                    if item is None
                    else f"{item.exception_type}: {item.detail}",
                }
                for item in settled
            ],
            "after_exit": json.loads(after_exit.read_text(encoding="utf-8"))
            if (
                after_exit := context_workspace_root(store_root, completed.context_id)
                / "after_exit.json"
            ).is_file()
            else None,
            "core_dumps": len(_core_dumps(store_root, ContextId(completed.context_id))),
        }


async def _no_death(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        "agent-core-dump-no-death",
        lambda attempt_root: _no_death_observation(attempt_root, monkeypatch),
    )
    assert observation["status"] == RunOutcomeStatus.RETURNED.value, (
        observation["error"],
        observation["code_runs"],
    )
    return observation


@pytest.mark.anyio
@pytest.mark.xdist_group("agent-core-dump-no-death")
async def test_an_agent_raised_system_exit_is_an_ordinary_failure(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _no_death(module_temp_root, monkeypatch)
    assert observation["after_exit"] == {
        "survey_marker": "system-exit-marker",
        "same_process": True,
    }, observation["code_runs"]
    code_runs = observation["code_runs"]
    assert isinstance(code_runs, list)
    exited = code_runs[0]
    assert isinstance(exited, dict)
    assert exited["outcome"] == CodeRunOutcome.FAILED.value, exited
    error = exited["error"]
    assert isinstance(error, str)
    assert "SystemExit" in error, error
    assert observation["core_dumps"] == 0


@pytest.mark.anyio
@pytest.mark.xdist_group("agent-core-dump-no-death")
async def test_ordinary_outcomes_fail_and_succeed_in_place(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _no_death(module_temp_root, monkeypatch)
    code_runs = observation["code_runs"]
    assert isinstance(code_runs, list)
    # The ordinary failure fails its own CodeRun; the code after it succeeds.
    assert [item["outcome"] for item in code_runs[2:]] == [
        CodeRunOutcome.FAILED.value,
        CodeRunOutcome.SUCCEEDED.value,
    ], code_runs
    assert observation["output"] is True
    assert observation["core_dumps"] == 0


async def _abort_observation(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with _execute(
        store_root,
        monkeypatch,
        responses=(_ABORT_CODE, _AFTER_ABORT_RETURN),
        runtime=_no_system_restart_overlay(),
        task="abort the sandbox process and hand it to the diagnosis archive",
    ) as aborted:
        context_id = ContextId(aborted.context_id)
        state = await read_test_context_state(store_root, context_id)
        aborted_code_run = state.code_runs.records[0].code_run_id
        (execution,) = (fact.inference_id for fact in inference_read_facts(state))
        dumps = _core_dumps(store_root, context_id)
        assert len(dumps) == 1, dumps
        output = root / "diagnosis.zip"
        bundle = await anyio.to_thread.run_sync(
            lambda: build_diagnostic_bundle(
                store_root=store_root,
                context_id=str(context_id),
                run_id=str(execution),
            )
        )
        write_diagnostic_bundle(bundle, output)
    with ZipFile(output) as archive:
        members = sorted(archive.namelist())
        core_dumps_bytes = archive.read("core-dumps.json")
        manifest = validate_json_object_projection(
            json.loads(archive.read("manifest.json").decode("utf-8")),
            location="diagnostic bundle manifest",
        )
    return validate_json_object_projection(
        {
            "execution": str(execution),
            "code_run_id": str(aborted_code_run),
            "status": aborted.status.value,
            "output": aborted.output,
            "dump": dumps[0].model_dump(mode="json"),
            "members": members,
            "manifest": manifest,
            "core_dumps_size": len(core_dumps_bytes),
            "credential_in_core_dumps": _PLAINTEXT_CREDENTIAL.encode("utf-8")
            in core_dumps_bytes,
            "core_dumps": json.loads(core_dumps_bytes.decode("utf-8")),
        },
        location="core dump observation",
    )


async def _abort(module_temp_root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "agent-core-dump-abort",
        lambda attempt_root: _abort_observation(attempt_root, monkeypatch),
    )


@pytest.mark.anyio
@pytest.mark.xdist_group("agent-core-dump-abort")
async def test_abort_signal_death_leaves_a_core_dump(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _abort(module_temp_root, monkeypatch)
    assert observation["status"] == RunOutcomeStatus.RETURNED.value, observation[
        "output"
    ]
    assert observation["output"] == "after-abort"
    dump = CoreDump.model_validate(observation["dump"])
    assert dump.code_run_id == observation["code_run_id"]
    assert dump.exit_signal is AgentSignal.SIGABRT
    assert "SIGABRT" in dump.reason
    assert dump.traceback is not None
    assert CODE_RUN_FILENAME_PREFIX in dump.traceback
    assert dump.locals_snapshot["survey_marker"] == "'abort-marker'"


@pytest.mark.anyio
@pytest.mark.xdist_group("agent-core-dump-abort")
async def test_core_dump_joins_the_diagnostics_bundle_redacted(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _abort(module_temp_root, monkeypatch)
    members = observation["members"]
    assert isinstance(members, list)
    assert "core-dumps.json" in members
    manifest = DiagnosticManifest.model_validate(observation["manifest"])
    indexed = {entry.relative_path: entry for entry in manifest.files}
    assert (
        indexed["core-dumps.json"].redaction_status
        is DiagnosticRedactionStatus.REDACTED
    )
    assert indexed["core-dumps.json"].byte_size == observation["core_dumps_size"]

    # The same redaction the other members use removes the credential the agent
    # held, and leaves a member that still parses.
    assert observation["credential_in_core_dumps"] is False
    archived = observation["core_dumps"]
    assert isinstance(archived, dict)
    dumps = archived["core_dumps"]
    assert len(dumps) == 1
    assert dumps[0]["run_id"] == observation["execution"]
    assert dumps[0]["code_run_id"] == observation["code_run_id"]
    locals_snapshot = dumps[0]["dump"]["locals_snapshot"]
    assert locals_snapshot["api_key"] == "<redacted:credential>"
    assert locals_snapshot["survey_marker"] == "'abort-marker'"


pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]
