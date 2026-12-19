"""An abnormal agent exit leaves a core dump, observed end to end.

Every test drives the public Context API against a real instance, a real inference
peer and a real sandbox subprocess. A core dump is written by the dying process
itself, so nothing about it is observable through a stand-in: the assertions
read the file the sandbox left in its own Run workspace and the diagnosis archive
the Host later builds from it.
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
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import (
    open_test_http_client,
    read_test_context_state,
    read_test_context_steps,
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
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.kernel.execution.termination import CoreDump, core_dump_path
from perdura.primitive.identities import ContextId, RunId
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalErrorCode,
    ContextGoalStatus,
    IdempotencyKey,
)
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
# is about.
_BURN_CPU_CODE = execute_python_turn(
    "Burning CPU past the ceiling.",
    f"""import time
await man()
api_key = "{_PLAINTEXT_CREDENTIAL}"
survey_marker = "cpu-ceiling-marker"
wall_deadline = time.time() + 120.0
spins = 0
while time.time() < wall_deadline:
    spins += 1
{{"spins": spins}}""",
)

# SIGABRT is catchable, so the dying process still observes its own death. The
# signal ends the process on the line that raises it, so nothing after it is
# reached and the block does not return -- see _BURN_CPU_CODE for why it may
# not.
_ABORT_CODE = execute_python_turn(
    "Aborting the sandbox process.",
    f"""import signal
api_key = "{_PLAINTEXT_CREDENTIAL}"
survey_marker = "abort-marker"
signal.raise_signal(signal.SIGABRT)
{{"survey_marker": survey_marker}}""",
)

# SIGABRT is a sandbox death: the Step fails and the Run CONTINUES on a
# rebound residency. The Run settles only after this later return.
_AFTER_ABORT_RETURN = execute_python_turn(
    "Returning after the sandbox death.",
    '''return "after-abort"''',
)

# An Agent-raised BaseException is an ordinary Step failure, not a death: the
# process that raised it answers the next Step. The process id is compared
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
raise ValueError("an ordinary Step failure")""",
)

_ORDINARY_SUCCESS_CODE = execute_python_turn(
    "Succeeding the ordinary way.",
    """survey_marker = "ordinary-success-marker"
return True""",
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
    """Keep attempt-level replacement off so a SIGABRT is observed as CONTINUE.

    A SIGABRT is a sandbox death. The Step fails and the Task CONTINUES on a
    rebound residency of the same attempt. Attempt replacement is a different
    ceiling; this overlay leaves it at zero so the extra turn is the next
    Step, not a new Task attempt.
    """
    return {"step_execution": {"max_system_recovery_restarts": 0}}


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
            goal=task,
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
) -> AsyncIterator[ContextCompletionReport]:
    monkeypatch.setattr(
        application_host,
        "open_builtin_plugin_package_snapshot",
        _builtin_packages_without_email,
    )
    async with scripted_inference(store_root, monkeypatch, responses):
        _write_runtime_overlay(store_root, runtime)
        async with open_test_http_client(store_root) as client:
            yield await _run(client, task)


def _read_core_dump(store_root: Path, context_id: ContextId, run_id: RunId) -> CoreDump:
    path = _core_dump_file(store_root, context_id, run_id)
    assert path.is_file(), (
        f"no core dump at {path}; "
        f"runtime root holds {sorted(child.name for child in path.parent.iterdir())}"
        if path.parent.is_dir()
        else f"no core dump at {path}; runtime root {path.parent} does not exist"
    )
    return CoreDump.model_validate_json(path.read_text(encoding="utf-8"))


def _core_dump_file(store_root: Path, context_id: ContextId, run_id: RunId) -> Path:
    return core_dump_path(
        context_runtime_artifacts_root(store_root.resolve(), context_id),
        derive_run_runtime_identity(context_id, run_id, 1),
    )


@pytest.mark.anyio
async def test_cpu_ceiling_death_leaves_the_dying_agents_own_frame(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"

    async with _execute(
        store_root,
        monkeypatch,
        responses=(_BURN_CPU_CODE,),
        runtime=_cpu_ceiling_overlay(),
        task="exceed the sandbox CPU ceiling",
    ) as exhausted:
        assert exhausted.execution_error is not None
        assert exhausted.execution_error.code is ContextGoalErrorCode.LIMIT_KILLED, (
            exhausted.output
        )
        execution_id = (
            (await read_test_context_state(store_root, ContextId(exhausted.context_id)))
            .runs[0]
            .invocation.run_id
        )
        dump = _read_core_dump(
            store_root, ContextId(exhausted.context_id), execution_id
        )
        assert dump.run_id == str(execution_id)
        assert dump.exit_signal is AgentSignal.SIGXCPU
        assert dump.step_seq == 0
        assert "SIGXCPU" in dump.reason
        assert dump.timestamp > 0.0
        assert dump.traceback is not None
        assert "<agent>" in dump.traceback
        assert dump.locals_snapshot["survey_marker"] == "'cpu-ceiling-marker'"
        assert "spins" in dump.locals_snapshot
        assert dump.last_syscalls
        assert all(entry.operation_id for entry in dump.last_syscalls)
        assert len(dump.last_syscalls) <= 20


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
        execution_id = (
            (await read_test_context_state(store_root, ContextId(completed.context_id)))
            .runs[0]
            .invocation.run_id
        )
        steps = await read_test_context_steps(store_root, completed.context_id)
        return {
            "status": completed.status.value,
            "error": None if completed.error is None else repr(completed.error),
            "output": completed.output,
            "steps": [
                {
                    "status": step.status,
                    "error": step.error,
                    "attempt": step.attempt,
                }
                for step in steps
            ],
            "after_exit": json.loads(
                (
                    context_workspace_root(store_root, completed.context_id)
                    / "after_exit.json"
                ).read_text(encoding="utf-8")
            ),
            "core_dump_written": _core_dump_file(
                store_root, ContextId(completed.context_id), execution_id
            ).exists(),
        }


async def _no_death(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        "agent-core-dump-no-death",
        lambda attempt_root: _no_death_observation(attempt_root, monkeypatch),
    )
    assert observation["status"] == ContextGoalStatus.RETURNED.value, (
        observation["error"],
        observation["steps"],
    )
    return observation


@pytest.mark.anyio
@pytest.mark.xdist_group("agent-core-dump-no-death")
async def test_an_agent_raised_system_exit_is_an_ordinary_step_failure(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _no_death(module_temp_root, monkeypatch)
    assert observation["after_exit"] == {
        "survey_marker": "system-exit-marker",
        "same_process": True,
    }
    steps = observation["steps"]
    assert isinstance(steps, list)
    exited = steps[0]
    assert isinstance(exited, dict)
    assert exited["status"] == StepTerminalKind.FAILED.value, exited
    error = exited["error"]
    assert isinstance(error, str)
    assert "SystemExit" in error, error
    assert {step["attempt"] for step in steps} == {1}, steps
    assert observation["core_dump_written"] is False


@pytest.mark.anyio
@pytest.mark.xdist_group("agent-core-dump-no-death")
async def test_ordinary_step_outcomes_leave_no_core_dump(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observation = await _no_death(module_temp_root, monkeypatch)
    steps = observation["steps"]
    assert isinstance(steps, list)
    # The ordinary failure fails its own Step; the Step after it succeeds.
    assert [step["status"] for step in steps[2:]] == [
        StepTerminalKind.FAILED.value,
        StepTerminalKind.COMPLETED.value,
    ], steps
    assert observation["output"] is True
    assert observation["core_dump_written"] is False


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
        execution_id = (
            (await read_test_context_state(store_root, ContextId(aborted.context_id)))
            .runs[0]
            .invocation.run_id
        )
        dump = _read_core_dump(store_root, ContextId(aborted.context_id), execution_id)
        output = root / "diagnosis.zip"
        bundle = await anyio.to_thread.run_sync(
            lambda: build_diagnostic_bundle(
                store_root=store_root,
                context_id=str(aborted.context_id),
                run_id=str(execution_id),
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
            "run_id": str(execution_id),
            "status": aborted.status.value,
            "output": aborted.output,
            "dump": dump.model_dump(mode="json"),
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
    assert observation["status"] == ContextGoalStatus.RETURNED.value, observation[
        "output"
    ]
    assert observation["output"] == "after-abort"
    dump = CoreDump.model_validate(observation["dump"])
    assert dump.exit_signal is AgentSignal.SIGABRT
    assert dump.step_seq == 0
    assert "SIGABRT" in dump.reason
    assert dump.traceback is not None
    assert "<agent>" in dump.traceback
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
    assert dumps[0]["run_id"] == observation["run_id"]
    locals_snapshot = dumps[0]["dump"]["locals_snapshot"]
    assert locals_snapshot["api_key"] == "<redacted:credential>"
    assert locals_snapshot["survey_marker"] == "'abort-marker'"


pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]
