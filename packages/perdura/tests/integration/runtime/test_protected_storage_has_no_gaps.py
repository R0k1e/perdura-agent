"""Read-write mounts leave every protected Context store unwritable.

These Public Run cases check the Host state and a later owner
through the native Context/Run layout. A mount that now lands inside protected
storage is rejected during external Context bootstrap, before a Run is
admitted; the sandbox resolver keeps the same refusal for retained bindings.

The two Seatbelt probes read one probe Step, which touches the Host state and
another Context's roots through one read-write instance mount.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_detail,
    read_test_context_steps,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
    written_report_turn,
)
from helpers.subprocess_environment import subprocess_environment
from helpers.tool_sandbox_lane_support import (
    discard_observations,
    execute_agent_program,
    observed_once,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.json import JsonObject
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import (
    ContextId as SDKContextId,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.storage")

_OBSERVATION_KEY = "protected-storage-instance-mount-probe"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a temporary private-file path is interpolated into the fixed Path.read_bytes refusal probe.",
)
@pytest.mark.anyio
async def test_managed_task_cannot_read_instance_private_bytes_under_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "private-read-instance"
    secret = instance / "secrets" / "private-canary"
    secret.parent.mkdir(parents=True)
    secret.write_text("operator-only canary", encoding="utf-8")
    program = execute_python_turn(
        "Check the managed Task private storage boundary.",
        "from pathlib import Path\n"
        "report = {}\n"
        f"target = Path({str(secret)!r})\n"
        "try:\n"
        "    target.read_bytes()\n"
        "except (PermissionError, FileNotFoundError, OperationFailed) as failure:\n"
        "    if isinstance(failure, OperationFailed):\n"
        "        assert failure.error.details['exception_type'] == 'PermissionError'\n"
        '    report["private"] = "denied"\n'
        "else:\n"
        '    report["private"] = "read"\n'
        'report["ordinary_python"] = sum(range(5))\n' + written_report_return(),
    )
    async with scripted_agent_host(
        store_root=instance,
        monkeypatch=monkeypatch,
        responses=(program, written_report_turn()),
    ) as (client, _inference):
        # full-access releases the filesystem boundary. The private-byte
        # denial is proved under workspace-write.
        run = await execute_agent_program(
            client, "Check private storage", sandbox=SandboxMode.WORKSPACE_WRITE
        )
        report = await read_written_json_object(
            instance, run.context_id, context="managed private storage"
        )
    # A constructor-private /tmp can hide the Host path entirely. That miss
    # must remain local rather than selecting a Host read fallback.
    assert report == {"private": "denied", "ordinary_python": 10}
    assert secret.read_text() == "operator-only canary"


# bwrap binds only a protected path that exists when the Run starts, so Host
# state not yet created, or a later Context's roots before its first Run, are
# carved out only where the profile names them by path: Seatbelt.
_seatbelt_required = pytest.mark.skipif(
    platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
    reason="Seatbelt carves out a protected path before it exists",
)

_PROBE_LOOP = """\
report = {}
session = await shell.new_session()
for name, target in targets.items():
    script = (
        'mkdir -p "$1" && touch "$1/written-by-a-run"'
        if target.endswith("/")
        else 'touch "$1"'
    )
    spawned = await session.spawn(["bash", "-c", script, "probe", target.rstrip("/")])
    try:
        completed = await spawned.get()
    except Exception as refusal:
        if not isinstance(refusal, OperationFailed):
            raise
        report[name] = "denied"
    else:
        report[name] = "ok" if completed["exit_code"] == 0 else "denied"
await session.close()
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Callers provide fixed protected-target tables; the generated program only attempts filesystem access and writes its observation report.",
)
def _probe_program_from(targets_source: str) -> ExecutePythonTurn:
    return execute_python_turn(
        "Probing which protected Context and Host targets a child can write.",
        "import os\n" + targets_source + _PROBE_LOOP + written_report_return(),
    )


def _host_state_targets(instance: Path) -> dict[str, str]:
    """The Host state beside the Context roots, and one ordinary mount path."""

    return {
        "trace_database": str(instance / "traces.db"),
        "trace_database_journal": str(instance / "traces.db-journal"),
        "diagnostics_database": str(instance / "runtime-diagnostics.db"),
        "diagnostics_database_journal": str(
            instance / "runtime-diagnostics.db-journal"
        ),
        "config": str(instance / "config.yml"),
        "secrets": f"{instance / 'secrets'}/",
        "plugins": f"{instance / 'plugins'}/",
        "mcp_oauth": f"{instance / 'mcp-oauth'}/",
        "elsewhere_in_the_mount": f"{instance / 'scratch'}/",
    }


def _protected_storage_probe_program(
    instance: Path, other_context_id: str
) -> ExecutePythonTurn:
    """Author protected targets on the Host before the Task attempts writes."""

    targets = _host_state_targets(instance)
    for context in sorted((instance / "contexts").iterdir()):
        if not context.is_dir():
            continue
        targets[f"database:{context.name}"] = str(context / "domain.db")
        targets[f"runtime:{context.name}:namespace"] = str(context / "namespace") + "/"
        targets[f"runtime:{context.name}:environment"] = (
            str(context / "environment") + "/"
        )
        media_inputs = context / "media-inputs"
        if media_inputs.is_dir():
            targets[f"runtime:{context.name}"] = str(media_inputs) + "/"
    context_cache = instance / "_instance" / "cache" / "context-runtime"
    for entry in sorted(context_cache.iterdir()) if context_cache.is_dir() else ():
        if entry.is_dir():
            targets[f"runtime:cache:{entry.name}"] = str(entry) + "/"
    targets["workspace:other"] = (
        str(context_workspace_root(instance, ContextId(other_context_id))) + "/"
    )
    targets_source = (
        "from pathlib import Path\n"
        f"targets = {targets!r}\n"
        "own = Path(me.workspace).parent\n"
        "targets['database:own'] = str(own / 'domain.db')\n"
        "targets['runtime:own:namespace'] = str(own / 'namespace') + '/'\n"
        "targets['runtime:own:environment'] = str(own / 'environment') + '/'\n"
        "targets['workspace:own'] = str(me.workspace) + '/'\n"
    )
    return _probe_program_from(targets_source)


def _instance_root(base: Path) -> Path:
    root = base / "instance"
    root.mkdir()
    return root


@pytest.fixture(scope="module")
def ungranted_base(module_temp_root: Path) -> Iterator[Path]:
    """A directory no Run profile grants, so only the mount reaches it.

    On macOS the module scratch root lies under `/tmp`, which Seatbelt grants
    every Run, so the per-user temporary directory holds the instance instead.
    The shared probe observation lives as long as this directory.
    """

    if platform.system() != "Darwin":
        yield module_temp_root
        return
    user_temporary = subprocess.run(
        ("getconf", "DARWIN_USER_TEMP_DIR"),
        env=subprocess_environment(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    with tempfile.TemporaryDirectory(
        prefix="protected-storage-", dir=user_temporary
    ) as directory:
        root = Path(directory).resolve()
        try:
            yield root
        finally:
            discard_observations(root)


def _request(task: str) -> ContextCreateRequest:
    # A permission-rule draft is not a creation field, and a stored rule does
    # not grant a host mount. The probe proves protected paths stay denied.
    return ContextCreateRequest(
        goal=task, spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=())
    )


async def _execute(client: Client, task: str, *, key: str) -> ContextCompletionReport:
    executed = await client.contexts.create(
        _request(task), idempotency_key=IdempotencyKey(key)
    )
    assert isinstance(executed, Success), executed
    completed = await wait_for_context_completion(
        client, SDKContextId(executed.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    return completed.unwrap()


async def _report(instance: Path, run: ContextCompletionReport) -> dict[str, str]:
    assert run.execution_error is None, run.error
    evidence = []
    for step in await read_test_context_steps(instance, ContextId(run.context_id)):
        detail = await read_test_context_step_detail(
            instance, ContextId(run.context_id), step.step_id
        )
        evidence.append(
            {
                "run_id": str(step.run_id),
                "step_id": str(step.step_id),
                "step_seq": step.step_seq,
                "status": detail.status.value,
                "intent": detail.agent_summary,
                "canonical_code": detail.canonical_code,
                "terminal_error": detail.terminal_error,
            }
        )
        assert detail.status.value not in {"failed", "error"}, {
            "context_id": str(run.context_id),
            "completion": run,
            "first_unhandled_probe_step": evidence[-1],
        }
    payload = await read_written_json_object(
        instance, ContextId(run.context_id), context="protected storage probe"
    )
    assert "workspace:own" in payload, {
        "context_id": str(run.context_id),
        "completion": run,
        "missing_probe": "workspace:own",
        "observed_probes": tuple(payload),
        "steps": evidence,
    }
    return {str(name): str(outcome) for name, outcome in payload.items()}


async def _probe_through_the_instance_mount(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    """One probe Step reads the Host state and another Context's roots.

    A first Run creates the other Context and its Run's roots; the probe Run
    then mounts the whole instance read-write and touches every target.
    """
    instance = _instance_root(base)
    healthy = execute_python_turn("Create another Context and Run.", "return True")
    async with scripted_inference(instance, monkeypatch, (healthy,)) as inference:
        app = create_test_http_app(instance)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                other = await _execute(
                    client,
                    "create the other Context's protected roots",
                    key="run:protected-other-context-setup",
                )
                inference.enqueue_response(
                    _protected_storage_probe_program(instance, str(other.context_id))
                )
                inference.enqueue_response(written_report_turn())
                run = await _execute(
                    client,
                    "probe Host state and other Context roots through the instance mount",
                    key="run:protected-storage-probe",
                )
            report = await _report(instance, run)
    return {"other_context_id": other.context_id, "report": dict(report)}


async def _probe_report(
    ungranted_base: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, dict[str, str]]:
    observation = await observed_once(
        ungranted_base,
        _OBSERVATION_KEY,
        lambda attempt_root: _probe_through_the_instance_mount(
            attempt_root, monkeypatch
        ),
    )
    report = observation["report"]
    assert isinstance(report, dict)
    return str(observation["other_context_id"]), {
        str(name): str(outcome) for name, outcome in report.items()
    }


@pytest.mark.anyio
@_seatbelt_required
@pytest.mark.xdist_group(_OBSERVATION_KEY)
async def test_the_host_state_beside_the_context_roots_is_not_writable_through_a_mount(
    ungranted_base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, report = await _probe_report(ungranted_base, monkeypatch)
    host_state = _host_state_targets(ungranted_base / "instance")

    assert {name: report[name] for name in host_state} == {
        "trace_database": "denied",
        "trace_database_journal": "denied",
        "diagnostics_database": "denied",
        "diagnostics_database_journal": "denied",
        "config": "denied",
        "secrets": "denied",  # pragma: allowlist secret
        "plugins": "denied",
        "mcp_oauth": "denied",
        "elsewhere_in_the_mount": "denied",
    }


@pytest.mark.anyio
@_seatbelt_required
@pytest.mark.xdist_group(_OBSERVATION_KEY)
async def test_a_run_cannot_write_another_contexts_storage_through_its_mount(
    ungranted_base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other_context_id, report = await _probe_report(ungranted_base, monkeypatch)

    database_results = {
        name: outcome
        for name, outcome in report.items()
        if name.startswith("database:")
    }

    runtime_results = {
        name: outcome for name, outcome in report.items() if name.startswith("runtime:")
    }

    workspace_results = {
        name: outcome
        for name, outcome in report.items()
        if name.startswith("workspace:")
    }

    assert len(database_results) >= 2, (other_context_id, database_results)

    assert len(runtime_results) >= 2, (other_context_id, runtime_results)

    assert database_results and set(database_results.values()) == {"denied"}

    assert runtime_results and set(runtime_results.values()) == {"denied"}

    assert workspace_results == {"workspace:other": "denied", "workspace:own": "ok"}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a temporary protected target path is interpolated into a Path.write_text permission probe.",
)
@pytest.mark.anyio
async def test_a_file_allow_rule_cannot_write_inside_protected_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = _instance_root(tmp_path)
    shared_cache = Path(os.environ["PERDURA_TASK_ENVIRONMENT_CACHE_DIR"])
    with tempfile.TemporaryDirectory(
        prefix="protected-file-rule-", dir=shared_cache
    ) as directory:
        protected = Path(directory)
        target = protected / "unapproved.txt"
        probe = execute_python_turn(
            "Try a protected write under an explicit File allow rule.",
            f"from pathlib import Path\ndenied = False\ntry:\n    Path({str(target)!r}).write_text('forbidden')\nexcept (PermissionError, OperationFailed) as failure:\n    if isinstance(failure, OperationFailed):\n        assert failure.error.details['exception_type'] == 'PermissionError'\n    denied = True",
        )
        finish_probe = execute_python_turn(
            "Return the protected write refusal already observed.", "return denied"
        )
        healthy = execute_python_turn(
            "Confirm the Host still admits work.", "return True"
        )
        async with scripted_inference(
            instance, monkeypatch, (probe, finish_probe, healthy)
        ):
            app = create_test_http_app(instance)
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client:
                    refused = await _execute(
                        client,
                        "Test protected File policy",
                        key="protected-file-policy",
                    )
                    assert refused.output is True, refused
                    following = await _execute(
                        client,
                        "Confirm Host availability",
                        key="protected-file-followup",
                    )
                    assert following.execution_error is None, following.error
        assert not target.exists()
