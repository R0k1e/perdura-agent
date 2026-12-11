"""Public shell Tool and Handle behavior observed from Agent programs.

Scenarios: TOOL-SHELL-001-SESSION-JOB-LIFECYCLE, TOOL-ASK-001, TOOL-ASK-002.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import platform
import shutil
import socket
import tarfile
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

import anyio
import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import GROUNDED_WORK_PRELUDE_STEPS, grounded_programs
from helpers.host_context_observation import (
    describe_context_progress,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    json_field,
    json_object,
    observed_once,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from loguru import logger
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    TaskSessionControlledEgressRoute,
    TaskSessionNetworkRoutes,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.api.http.deps import HostServerState
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.config.scoped_settings_document import ScopedSettingsPatch
from perdura.app.config.sections.execution import ExecutionSettingsPatch
from perdura.infra.runtime.sandbox.shell import PersistentShell
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.execution.directives import RunActivation
from perdura.primitive.idempotency import IdempotencyKey as RuntimeIdempotencyKey
from perdura.primitive.identities import (
    ContextId as RuntimeContextId,
)
from perdura.primitive.identities import PrincipalId, RequestId
from perdura.sdk import (
    ApprovalDecision,
    ApprovalResponse,
    ChannelId,
    Client,
    ContextCompletionReport,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    ContextId,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
)
from perdura.sdk._generated.models import (
    AddressableChannelInteractionRequestData,
    ApprovalRequest,
    ChannelMessageDataKind,
    ChannelMessageView,
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    FilesystemNamespace,
    FilesystemObjectExtent,
    InteractionRequestLifecycleState,
    NetworkEndpointPermissionObject,
    PermissionLevel,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

# An allowlisted Host name. A Task shell receives the environment allowlist,
# and every LC_* name is on it; a name outside that list does not arrive.
_HOST_ENV_PROBE = "LC_PERDURA_PROBE"


def _runtime_context_id(context_id: ContextId) -> RuntimeContextId:
    return RuntimeContextId(str(context_id))


# KEEP: named_wake — wait then suspend(); the next Provider turn is a new Step.
_SHELL_LIFECYCLE_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """session = await shell.new_session()
session_state_before = await session.state()
stdout_job = await session.spawn(["bash", "-c", "printf out"])
stderr_job = await session.spawn(["bash", "-c", "printf err >&2"])
nonzero_job = await session.spawn(["bash", "-c", "exit 7"])
job_state = await stdout_job.state()
env_job = await session.spawn(
    ["bash", "-c", "printf '%s' \\"${LC_PERDURA_PROBE-unset}\\""]
)
control_env_job = await session.spawn(
    ["bash", "-c", "printf '%s' \\"${PERDURA_INSTANCE_DIR-unset}\\""]
)
# The sleep is what keeps this Job running long enough to be observed mid-flight,
# so it has to outlast spawn returning plus the observe round trip. One second did
# not: under a loaded machine the Job reached "completed" before observe() was
# answered, and the assertion below read a terminal status instead of a pending
# one. Five seconds is slack for that scheduling, not a guess about how long the
# command takes.
stream_job = await session.spawn(
    ["bash", "-c", "printf started; sleep 5; printf done"]
)
observation = await stream_job.observe()
await scenario_work.wait([
    stdout_job,
    stderr_job,
    nonzero_job,
    env_job,
    control_env_job,
    stream_job,
])
await suspend()""",
)

# KEEP: named_wake — this park consumes the early Handle notices; the next Provider turn is a new Step.
_SHELL_LIFECYCLE_FAILURE_OBSERVED_PROGRAM = execute_python_turn(
    "Consume the early Handle notifications while the batch is still pending.",
    """await suspend()""",
)

# KEEP: named_wake — denied spawn parks; the next Provider turn is a new Step.
_SHELL_LIFECYCLE_CONTINUATION_PROGRAM = execute_python_turn(
    "Continue after the stream Handle is ready.",
    """stdout_result = await stdout_job.get()
stderr_result = await stderr_job.get()
nonzero_result = await nonzero_job.get()
env_result = await env_job.get()
control_env_result = await control_env_job.get()
stream_result = await stream_job.get()
try:
    await session.spawn("printf bad")
    string_command = {"rejected": False}
except BaseException as exc:
    string_command = {
        "rejected": True,
        "type": type(exc).__name__,
        "message": str(exc)[:200],
    }
# `/etc` is part of the approved read-only host baseline. Keep the denial
# fixture outside that baseline so this test exercises the boundary-request
# lifecycle rather than system configuration access.
denied_job = await session.spawn(
    ["bash", "-c", "cat /home/perdura-unreachable/secret"]
)
await scenario_work.wait(denied_job)
await suspend()""",
)

# The last Step: it closes the session, writes the report and returns. The
# close it made is read from this Step's own recorded calls.
_SHELL_LIFECYCLE_DENIAL_PROGRAM = execute_python_turn(
    "Continue after the denied Handle is terminal.",
    """try:
    await denied_job.get()
    denied = {"raised": None}
except OperationFailed as exc:
    denied = {
        "raised": type(exc).__name__,
        "code": str(exc.error.code),
        "category": exc.error.category.value,
        "details": exc.error.details,
    }
session_id = session.session_id
await session.close()
session_state_after = await session.state()
try:
    await session.spawn(["bash", "-c", "printf after-close"])
    after_close = {"rejected": False}
except BaseException as exc:
    after_close = {
        "rejected": True,
        "type": type(exc).__name__,
        "message": str(exc)[:200],
    }
observation_report = {
    "session_reference": session_state_before["reference"],
    "session_state_before": str(session_state_before["session"]),
    "session_state_after": str(session_state_after["session"]),
    "session_id": session_id,
    "invocation_operation_ids": [str(job.operation_id) for job in (
        stdout_job, stderr_job, nonzero_job, env_job, control_env_job,
        stream_job, denied_job)],
    "job_reference": job_state["reference"],
    "job_detail_command": list(job_state["command"]),
    "job_session_id": stdout_job.session_id,
    "stdout": str(stdout_result["stdout"]),
    "stdout_stderr": str(stdout_result["stderr"]),
    "stdout_exit_code": str(stdout_result["exit_code"]),
    "stderr": str(stderr_result["stderr"]),
    "nonzero_exit_code": str(nonzero_result["exit_code"]),
    "host_env": str(env_result["stdout"]),
    "host_control_env": str(control_env_result["stdout"]),
    "observation_keys": sorted(str(key) for key in observation),
    "observation_status": str(observation["status"]),
    "stream_stdout": str(stream_result["stdout"]),
    "string_command": string_command,
    "denied": denied,
    "after_close": after_close,
}
await scenario_work.complete()
"""
    + written_report_return("observation_report"),
)

# KEEP: next-Step mailbox of ShellInvocationHandle.get is the unique assertion.
_SHELL_REPORT_PROGRAM = execute_python_turn(
    "Executing the requested step.", """return observation_report"""
)

# KEEP: the next Step verifies the synchronous result is not reposted to Mailbox.
_READ_A_DENIAL_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """from pathlib import Path
session = await shell.new_session()
denied_target = Path(me.context.args["boundary-input"])
denied_job = await session.spawn(
    ["bash", "-c", 'cat "$1/readable"; printf refused > "$1/proof"', "probe", str(denied_target)]
)
try:
    await denied_job.get()
    denied = {"raised": None}
except OperationFailed as exc:
    denied = {
        "raised": type(exc).__name__,
        "code": str(exc.error.code),
        "category": exc.error.category.value,
        "details": exc.error.details,
        # The shell documentation promises these on the caught exception.
        "read": {
            "exit_code": exc.exit_code,
            "stdout": exc.stdout,
            "stderr": exc.stderr,
            "permission_refusals": [
                refusal.model_dump(mode="json") for refusal in exc.permission_refusals
            ],
        },
    }
invocation_operation_id = str(denied_job.operation_id)
await session.close()

observation_report = {
    "denied": denied,
    "invocation_operation_id": invocation_operation_id,
}""",
)

# KEEP: named_wake — wait then suspend(); the next Provider turn is a new Step.
_EXTENDED_LIFECYCLE_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """session = await shell.new_session()
mkdir_job = await session.spawn(["mkdir", "-p", "nested"])
await mkdir_job.get()
cd_job = await session.spawn(["cd", "nested"])
await cd_job.get()
pwd_job = await session.spawn(["pwd"])
pwd_result = await pwd_job.get()
export_job = await session.spawn(["export", "PERSISTED_VALUE=session-value"])
await export_job.get()
overlay_job = await session.spawn(
    ["bash", "-c", "printf '%s|%s' \\"$PERSISTED_VALUE\\" \\"$ONE_SHOT_VALUE\\""],
    env={"ONE_SHOT_VALUE": "overlay-value"})
overlay_result = await overlay_job.get()
persisted_job = await session.spawn(
    ["bash", "-c", "printf '%s|%s' \\"$PERSISTED_VALUE\\" \\"${ONE_SHOT_VALUE-unset}\\""],)
persisted_result = await persisted_job.get()
stdin_job = await session.spawn([
    "bash", "-c", "printf 'alpha\\nbeta\\n' | { read first; read second; printf '%s:%s' \\"$first\\" \\"$second\\"; }",
])
stdin_result = await stdin_job.get()
timeout_job = await session.spawn(
    ["bash", "-c", "sleep 60 & echo $! > grandchild.pid; wait"], timeout=1
)
queued_behind_timeout_job = await session.spawn(["bash", "-c", "printf queued"])
slow_unbounded_job = await session.spawn(["bash", "-c", "sleep 2"], timeout=None)
bounded_behind_slow_job = await session.spawn(["true"], timeout=1)
grandchild_probe = await session.spawn([
    "bash", "-c",
    "p=$(cat grandchild.pid); for i in 1 2 3 4 5 6 7 8 9 10; do kill -0 $p 2>/dev/null || { printf gone; break; }; sleep 0.2; done",
])
await scenario_work.wait([
    mkdir_job,
    cd_job,
    pwd_job,
    export_job,
    overlay_job,
    persisted_job,
    stdin_job,
    timeout_job,
    queued_behind_timeout_job,
    slow_unbounded_job,
    bounded_behind_slow_job,
    grandchild_probe,
])
await suspend()""",
)

# KEEP: named_wake — this park consumes earlier ready notifications; the next Provider turn is a new Step.
_EXTENDED_LIFECYCLE_PENDING_PROGRAM = execute_python_turn(
    "Consume earlier Handle notifications while the timeout Handle is still pending.",
    """await suspend()""",
)

# KEEP: named_wake — unbounded timeout parks; the next Provider turn is a new Step.
_EXTENDED_LIFECYCLE_AFTER_TIMEOUT_PROGRAM = execute_python_turn(
    "Continue after the bounded timeout.",
    """try:
    await timeout_job.get()
    timeout_observed = False
except BaseException as exc:
    timeout_observed = str(getattr(getattr(exc, "error", None), "code", "")) == "shell_invocation_timed_out"
grandchild_probe_result = await grandchild_probe.get()
try:
    queued_result = await queued_behind_timeout_job.get()
    queued_behind_timeout = queued_result["stdout"]
except BaseException as exc:
    queued_behind_timeout = f"{type(exc).__name__}: {str(exc)[:300]}"
try:
    late_result = await bounded_behind_slow_job.get()
    bounded_behind_slow = late_result["exit_code"] == 0
except BaseException as exc:
    bounded_behind_slow = f"{type(exc).__name__}: {str(exc)[:300]}"
try:
    after_job = await session.spawn(["bash", "-c", "printf after"])
    after_result = await after_job.get()
    after_timeout_in_same_session = after_result["stdout"]
except BaseException as exc:
    after_timeout_in_same_session = f"{type(exc).__name__}: {str(exc)[:300]}"
await session.close()
none_timeout_session = await shell.new_session()
none_timeout_job = await none_timeout_session.spawn(
    ["bash", "-c", "sleep 3"], timeout=None)
await scenario_work.wait(none_timeout_job)
await suspend()""",
)

# KEEP: named_wake — this park consumes closed-session notifications; the next Provider turn is a new Step.
_EXTENDED_LIFECYCLE_NONE_PENDING_PROGRAM = execute_python_turn(
    "Consume the closed session's final notifications while the unbounded Handle remains pending.",
    """await suspend()""",
)

_EXTENDED_LIFECYCLE_AFTER_NONE_TIMEOUT_PROGRAM = execute_python_turn(
    "Finish after the unbounded command.",
    """try:
    none_timeout_result = await none_timeout_job.get()
    none_timeout_survived = none_timeout_result["exit_code"] == 0
except BaseException as exc:
    none_timeout_survived = f"{type(exc).__name__}: {str(exc)[:300]}"
await none_timeout_session.close()
await scenario_work.complete()
observation_report = {
    "cwd_basename": pwd_result["stdout"].rsplit("/", 1)[-1],
    "overlay_stdout": overlay_result["stdout"],
    "persisted_stdout": persisted_result["stdout"],
    "stdin_stdout": stdin_result["stdout"],
    "timeout_observed": timeout_observed,
    "timed_out_tree_is_gone": grandchild_probe_result["stdout"] == "gone",
    "queued_behind_timeout": queued_behind_timeout,
    "bounded_behind_slow": bounded_behind_slow,
    "after_timeout_in_same_session": after_timeout_in_same_session,
    "none_timeout_survived": none_timeout_survived,
}
"""
    + written_report_return("observation_report"),
)


async def _lifecycle_facet(
    client: Client,
    store_root: Path,
    inference: QueuedInferenceServer,
    dashboard: httpx.AsyncClient,
) -> JsonObject:
    del inference
    run = await execute_agent_program(
        client,
        "exercise the public shell lifecycle",
        permissions=owned_context_permissions(),
    )
    context_id = _runtime_context_id(run.context_id)
    report = await read_written_json_object(
        store_root, context_id, context="shell lifecycle report"
    )
    run_steps = await read_test_context_steps(store_root, context_id)
    step_contexts = [
        await read_test_context_step_context(store_root, context_id, step.step_id)
        for step in run_steps
    ]
    if any(context.mailbox_items is None for context in step_contexts):
        raise AssertionError(
            "shell lifecycle observation requires the recorded structured mailbox"
        )
    mailbox_messages = tuple(
        item.message
        for context in step_contexts
        for item in context.mailbox_items or ()
    )
    report["mailbox_has_handle_ready"] = any(
        str(message.meta.name) == "handle.ready" for message in mailbox_messages
    )
    # A succeeded readiness delivers the value its get() returns, so it owes
    # no call and carries no guide (READY-DELIVERS-THE-RESULT and
    # READY-GUIDES-ONLY-TO-A-REMAINING-CALL).
    report["mailbox_has_delivered_result"] = any(
        str(message.meta.name) == "handle.ready"
        and message.data.get("status") == "succeeded"
        and isinstance(message.data.get("result"), dict)
        and message.guide == ()
        for message in mailbox_messages
    )
    # The Step that closed the session records the close among its own calls.
    report["closing_step_recorded_close"] = ("shell.session.close", "succeeded") in {
        (call.name, call.status) for call in run_steps[-1].tool_calls
    }
    # MBX-004 replaced handle.ready's internal `identity` (a session_id an
    # Agent cannot act on) with the Handle's own `operation_id`. Preserving
    # identity now means each ready item names one Handle by an id no other
    # ready item of this session shares, not a session_id round trip.
    ready_operation_ids = [
        message.data.get("operation_id")
        for message in mailbox_messages
        if str(message.meta.name) == "handle.ready"
    ]
    invocation_operation_ids = report.pop("invocation_operation_ids")
    if not isinstance(invocation_operation_ids, list):
        raise AssertionError("shell lifecycle report requires invocation operation ids")
    # The command that exits 7 answered with its exit status: its readiness
    # states the succeeded outcome its Operation recorded.
    report["nonzero_ready_statuses"] = [
        message.data.get("status")
        for message in mailbox_messages
        if str(message.meta.name) == "handle.ready"
        and message.data.get("operation_id") == invocation_operation_ids[2]
    ]
    report["mailbox_preserves_session_identity"] = (
        len(ready_operation_ids) == 7
        and set(ready_operation_ids)
        == {str(operation_id) for operation_id in invocation_operation_ids}
        and all(
            isinstance(operation_id, str) and operation_id
            for operation_id in ready_operation_ids
        )
        and len(set(ready_operation_ids)) == len(ready_operation_ids)
    )
    report["step_count"] = run.step_count
    return report


def _host_file_permissions(path: Path, level: PermissionLevel) -> PermissionRulesDraft:
    """Grant the allocated Host directory, with no Tool or wildcard authority."""
    return PermissionRulesDraft(
        rules=[
            ObjectPermissionRuleDraft(
                object=FilesystemPermissionObject(
                    instance_id=str(LOCAL_INSTANCE_ID),
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path=str(path.resolve()),
                    extent=FilesystemObjectExtent.DIRECTORY,
                ),
                level=level,
                lifetime=PermissionRuleLifetime.TASK,
            )
        ]
    )


async def _denial_read_facet(
    client: Client,
    store_root: Path,
    inference: QueuedInferenceServer,
    dashboard: httpx.AsyncClient,
) -> JsonObject:
    del inference
    temporary_parent = Path("/var/tmp")
    if platform.system() == "Darwin":
        discovered = await anyio.run_process(
            ("getconf", "DARWIN_USER_TEMP_DIR"), env=subprocess_environment()
        )
        temporary_parent = Path(discovered.stdout.decode().strip())
    with tempfile.TemporaryDirectory(
        prefix="shell-ro-", dir=temporary_parent
    ) as directory:
        read_only_input = Path(directory).resolve()
        (read_only_input / "readable").write_text("visible", encoding="utf-8")
        executed = await client.contexts.create(
            ContextCreateRequest(
                args={"boundary-input": str(str(read_only_input))},
                goal="read the result of a denied command",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    mcp_servers=[],
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey("run:read-denied-shell-result"),
        )
        assert isinstance(executed, Success), executed
        completed = await wait_for_context_completion(
            client, ContextId(executed.unwrap().context_id)
        )
        assert isinstance(completed, Success), completed
        run = completed.unwrap()
        assert run.execution_error is None, run.error
        assert sorted(path.name for path in read_only_input.iterdir()) == ["readable"]
        assert (read_only_input / "readable").read_text(encoding="utf-8") == "visible"
        interaction_requests = await _interaction_requests_for_context(
            client, ContextId(run.context_id)
        )
        report = json_object(run.output, context="shell denial read run output")
        steps = await read_test_context_steps(
            store_root, _runtime_context_id(run.context_id)
        )
        read_guides: list[JsonValue] = []
        for step in steps:
            context = await read_test_context_step_context(
                store_root, _runtime_context_id(run.context_id), step.step_id
            )
            read_guides.extend(
                list(item.message.guide)
                for item in context.mailbox_items or ()
                if item.message.data.get("tool") == "ShellInvocationHandle.get"
            )
        return {
            "report": report,
            "read_guides": read_guides,
            "interaction_request_count": len(interaction_requests),
            "refused_directory": str(read_only_input.resolve()),
        }


async def _history_facet(
    client: Client,
    store_root: Path,
    inference: QueuedInferenceServer,
    dashboard: httpx.AsyncClient,
) -> JsonObject:
    requests_before = inference.request_count
    outcome = await execute_agent_program(
        client,
        "exercise shell history readback",
        permissions=owned_context_permissions(),
    )
    return {
        "report": await read_written_json_object(
            store_root,
            _runtime_context_id(outcome.context_id),
            context="shell history readback report",
        ),
        "provider_requests": inference.request_count - requests_before,
    }


async def _pre_authorized_external_facet(
    client: Client,
    store_root: Path,
    inference: QueuedInferenceServer,
    dashboard: httpx.AsyncClient,
    *,
    state: HostServerState,
) -> JsonObject:
    # The approval answer is retained mailbox output, read before the return Step.
    inference.enqueue_response(
        execute_python_turn(
            "Return the original call result.",
            written_report_return("observation_report"),
        )
    )
    # No stored object rule authorizes this crossing; answer its original call.
    started = await client.contexts.create(
        _shell_context_request("ask before an external shell command"),
        idempotency_key=IdempotencyKey("external-original-call"),
    )
    assert isinstance(started, Success), started
    created = started.unwrap()
    card = await _wait_for_shell_approval(state, created, client)
    await _respond_shell_approval(
        client,
        created,
        card,
        idempotency_key="external-deny",
        decision=ApprovalDecision.DENY,
    )
    run = await _wait_for_shell_terminal_context(state, created, client)
    snapshot = state.services.runtime.resident_state(
        _runtime_context_id(run.context_id)
    )
    interaction_requests = tuple(
        message
        for message in snapshot.communication.messages
        if isinstance(message.content, InteractionRequestContent)
        and message.content.request.intent.value == "approval"
    )
    assert len(interaction_requests) == 1
    assert str(interaction_requests[0].message_id) == str(card.message_id)
    request = card
    return {
        "report": await read_written_json_object(
            store_root,
            _runtime_context_id(run.context_id),
            context="external ask report",
        ),
        "interaction_request_count": len(interaction_requests),
        "request": None if request is None else request.model_dump(mode="json"),
    }


async def _nested_sandbox_external_facet(
    client: Client,
    store_root: Path,
    inference: QueuedInferenceServer,
    dashboard: httpx.AsyncClient,
    *,
    state: HostServerState,
) -> JsonObject:
    inference.enqueue_response(
        execute_python_turn(
            "Return the original nested-shell result.",
            written_report_return("observation_report"),
        )
    )
    started = await client.contexts.create(
        ContextCreateRequest(
            goal="compare the refused external command with the sandboxed one",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey("nested-original-call"),
    )
    assert isinstance(started, Success), started
    created = started.unwrap()
    card = await _wait_for_shell_approval(state, created, client)
    await _respond_shell_approval(
        client,
        created,
        card,
        idempotency_key="nested-deny",
        decision=ApprovalDecision.DENY,
    )
    run = await _wait_for_shell_terminal_context(state, created, client)
    return {
        "report": await read_written_json_object(
            store_root,
            _runtime_context_id(run.context_id),
            context="nested sandbox external report",
        ),
    }


# A read-only File grant admits reads and not writes. Seatbelt refuses the
# write, so the proof runs where that profile is the boundary.
_REFUSED_WRITE_APPLIES = (
    platform.system() == "Darwin" and shutil.which("sandbox-exec") is not None
)


async def _refused_write_facet(
    client: Client,
    store_root: Path,
    inference: QueuedInferenceServer,
    dashboard: httpx.AsyncClient,
) -> JsonObject:
    """Write a file in a directory the Task may read and may not write."""

    del inference
    temporary_parent = Path("/var/tmp")
    if platform.system() == "Darwin":
        discovered = await anyio.run_process(
            ("getconf", "DARWIN_USER_TEMP_DIR"), env=subprocess_environment()
        )
        temporary_parent = Path(discovered.stdout.decode().strip())
    with tempfile.TemporaryDirectory(
        prefix="shell-ro-write-", dir=temporary_parent
    ) as directory:
        read_admitted = Path(directory).resolve()
        executed = await client.contexts.create(
            ContextCreateRequest(
                args={"read-admitted": str(read_admitted)},
                goal="write where reads are admitted",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    mcp_servers=[],
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey("run:write-where-reads-are-admitted"),
        )
        assert isinstance(executed, Success), executed
        completed = await wait_for_context_completion(
            client, ContextId(executed.unwrap().context_id)
        )
        assert isinstance(completed, Success), completed
        run = completed.unwrap()
        assert run.execution_error is None, run.error
        return {
            "report": await read_written_json_object(
                store_root,
                _runtime_context_id(run.context_id),
                context="refused write report",
            ),
            "written": (read_admitted / "probe").exists(),
            "read_admitted": str(read_admitted),
        }


_ShellFacet = Callable[
    [Client, Path, QueuedInferenceServer, httpx.AsyncClient], Awaitable[JsonObject]
]


def _shell_lifecycle_scenarios() -> tuple[
    tuple[str, tuple[ExecutePythonTurn, ...], _ShellFacet], ...
]:
    """Every scenario that needs no setting of its own, in the order it runs.

    One Run each, on the Host the shell-lifecycle observation opens.
    """

    return (
        (
            "lifecycle",
            grounded_programs(
                _SHELL_LIFECYCLE_PROGRAM,
                _SHELL_LIFECYCLE_FAILURE_OBSERVED_PROGRAM,
                _SHELL_LIFECYCLE_CONTINUATION_PROGRAM,
                _SHELL_LIFECYCLE_DENIAL_PROGRAM,
            ),
            _lifecycle_facet,
        ),
        (
            "denial_read",
            (_READ_A_DENIAL_PROGRAM, _SHELL_REPORT_PROGRAM),
            _denial_read_facet,
        ),
        ("history", (_HISTORY_READBACK_PROGRAM,), _history_facet),
        (
            "pre_authorized_external",
            (_PREAUTHORIZED_EXTERNAL_PROGRAM,),
            _pre_authorized_external_facet,
        ),
        *(
            (
                ("refused_write", (_a_refused_write_program(),), _refused_write_facet),
                (
                    "nested_sandbox_external",
                    (_NESTED_SANDBOX_EXTERNAL_PROGRAM,),
                    _nested_sandbox_external_facet,
                ),
            )
            if _REFUSED_WRITE_APPLIES
            else ()
        ),
    )


async def _shell_lifecycle_observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    """Each scenario's facet, from one Run each on one Host."""

    monkeypatch.setenv(_HOST_ENV_PROBE, "host-value")
    store_root = module_temp_root / "shell-lifecycle" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    scenarios = _shell_lifecycle_scenarios()
    async with scripted_inference(store_root, monkeypatch, ()) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with (
                Client.connect(
                    "http://perdura.test",
                    token=http_app_token(app),
                    transport=transport,
                ) as client,
                httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard,
            ):
                observed: JsonObject = {}
                for name, programs, facet in scenarios:
                    # A later scenario that grants authority before its first
                    # code must arm the first-response hold. That hold is
                    # refused once any earlier scenario has claimed a turn, so
                    # each scenario starts from its own unclaimed script.
                    programs = tuple(
                        program.replacing(
                            "/home/perdura-unreachable/secret",
                            str(store_root / "_instance" / "db" / "domain.db"),
                        )
                        for program in programs
                    )
                    inference.load(programs)
                    if facet in {
                        _pre_authorized_external_facet,
                        _nested_sandbox_external_facet,
                    }:
                        observed[name] = await facet(
                            client,
                            store_root,
                            inference,
                            dashboard,
                            state=host_server_state(app),
                        )
                    else:
                        observed[name] = await facet(
                            client, store_root, inference, dashboard
                        )
                return observed


# Tests that share the shell-lifecycle observation declare that xdist_group.
# Independent Host runs declare nothing.
pytestmark = pytest.mark.contract_family("runtime.shell")


async def _observed_shell_lifecycle(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> JsonObject:
    observed = await observed_once(
        module_temp_root,
        "shell-lifecycle",
        lambda attempt_root: _shell_lifecycle_observation(attempt_root, monkeypatch),
    )
    return json_field(observed, scenario, context="shell lifecycle scenarios")


@pytest.mark.xdist_group("shell-lifecycle")
@pytest.mark.anyio
async def test_public_shell_session_and_job_lifecycle_is_observable(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = await _observed_shell_lifecycle(module_temp_root, monkeypatch, "lifecycle")

    # The prelude opens the WorkItem the waits are registered on; four
    # scenario Steps follow it, the last of which returns.
    assert report["step_count"] == GROUNDED_WORK_PRELUDE_STEPS + 4

    # Documented public session/job state shapes.
    assert report["session_reference"] == "present"
    assert report["session_state_before"] == "open"
    assert report["session_state_after"] == "closed"
    assert report["job_reference"] == "present"
    assert report["job_detail_command"] == ["bash", "-c", "printf out"]
    assert report["job_session_id"] == report["session_id"]

    # A job result preserves stdout, stderr and the process exit status.
    assert report["stdout"] == "out"
    assert report["stdout_stderr"] == ""
    assert report["stdout_exit_code"] == "0"
    assert report["stderr"] == "err"
    assert report["nonzero_exit_code"] == "7"
    assert report["nonzero_ready_statuses"] == ["succeeded"]

    # A command string is rejected where an argv sequence is required.
    string_command = json_field(report, "string_command", context="shell lifecycle")
    assert string_command["rejected"] is True

    # A Shell session inherits the allowlisted Host environment from the
    # startup snapshot. LC_PERDURA_PROBE is one of those names. A Host-only
    # control name names this instance and stays out of the Task.
    assert report["host_env"] == "host-value"
    assert report["host_control_env"] == "unset"

    # Job streams stay observable through the public job Handle.
    assert report["observation_keys"] == [
        "exit_code",
        "note",
        "outcome",
        "running_as",
        "status",
        "stderr_tail",
        "stdout_tail",
    ]
    assert report["observation_status"] == "pending"
    assert report["stream_stdout"] == "starteddone"

    # Closing a session leaves exact structured identity, and a succeeded
    # readiness delivers its result.
    assert report["mailbox_has_handle_ready"] is True
    assert report["mailbox_has_delivered_result"] is True
    assert report["closing_step_recorded_close"] is True
    assert report["mailbox_preserves_session_identity"] is True

    after_close = json_field(report, "after_close", context="shell lifecycle")
    assert after_close["rejected"] is True

    # SHELL-BOUNDARY-IS-A-TYPED-FAILURE: a command the sandbox refused is a
    # failure get() raises. Process output and any live approval cards are
    # fields of the syscall error, and stderr does not mint a permission.
    denied = json_field(report, "denied", context="shell lifecycle")
    details = _assert_structural_shell_boundary(denied)
    assert "_instance/db/domain.db" in str(details["stderr"])


def _pending_approval_ids(details: object) -> list[str]:
    """Request ids retained on a shell boundary, in refusal order.

    A structural refusal has none. A live card keeps its own id and a
    filesystem read_write requirement, which is a different level from a
    read grant.
    """

    if not isinstance(details, dict):
        raise AssertionError(f"shell boundary details must be an object: {details!r}")
    refusals = details["permission_refusals"]
    if not isinstance(refusals, list):
        raise AssertionError(f"permission_refusals must be a list: {refusals!r}")
    identifiers: list[str] = []
    for refusal in refusals:
        if not isinstance(refusal, dict) or refusal.get("kind") != "required":
            continue
        pending = refusal.get("pending_approvals")
        if not isinstance(pending, list):
            raise AssertionError(f"pending approvals must be a list: {pending!r}")
        for card in pending:
            if not isinstance(card, dict):
                raise AssertionError(f"pending approval must be an object: {card!r}")
            request_id = card.get("request_message_id")
            requirement = card.get("requirement")
            if not isinstance(request_id, str) or not request_id:
                raise AssertionError(f"pending approval id is missing: {card!r}")
            if not isinstance(requirement, dict):
                raise AssertionError(f"pending requirement is missing: {card!r}")
            permission_object = requirement.get("object")
            if (
                not isinstance(permission_object, dict)
                or permission_object.get("kind") != "filesystem"
                or requirement.get("level") != "read_write"
            ):
                raise AssertionError(
                    "a retained shell card must name filesystem read_write: "
                    f"{requirement!r}"
                )
            identifiers.append(request_id)
    return identifiers


def _assert_structural_shell_boundary(denied: object) -> JsonObject:
    """A stderr-classified shell refusal: typed policy failure, no minted card."""

    assert isinstance(denied, dict)
    assert denied["raised"] == "ShellBoundaryDenied"
    assert denied["category"] == "policy"
    assert denied["code"] == "shell_boundary_denied"
    details = denied["details"]
    assert isinstance(details, dict)
    assert details["exit_code"] != 0
    assert details["permission_refusals"] == []
    assert _pending_approval_ids(details) == []
    return cast(JsonObject, details)


@pytest.mark.xdist_group("shell-lifecycle")
@pytest.mark.anyio
async def test_reading_a_denial_raises_it_and_guides_the_lift(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SHELL-BOUNDARY-IS-A-TYPED-FAILURE: get() raises the refusal it records.

    The read that surfaces a refused write creates no approval interaction.
    The exception and the read's row publish the same authority: none, unless
    live authorization already retained a filesystem read_write card and its id.
    """

    observed = await _observed_shell_lifecycle(
        module_temp_root, monkeypatch, "denial_read"
    )
    report = json_field(observed, "report", context="shell denial read")
    read_guides = observed["read_guides"]
    assert isinstance(read_guides, list)

    denied = json_field(report, "denied", context="shell denial read")
    details = _assert_structural_shell_boundary(denied)
    assert denied["read"] == {
        "exit_code": details["exit_code"],
        "stdout": details["stdout"],
        "stderr": details["stderr"],
        "permission_refusals": details["permission_refusals"],
    }
    assert details["stdout"] == "visible"
    assert str(details["denied_path"]).startswith(str(observed["refused_directory"]))
    assert str(details["denied_path"]).endswith("/proof")

    assert read_guides == []
    assert observed["interaction_request_count"] == 0


def _a_refused_write_program() -> ExecutePythonTurn:
    """A Step that writes a readable directory from a shell and keeps the refusal."""

    return execute_python_turn(
        "Executing the requested step.",
        """from pathlib import Path
session = await shell.new_session()
target_directory = Path(me.context.args["read-admitted"])
target = target_directory / "probe"
writer = await session.spawn(["bash", "-c", 'echo x > "$1"', "probe", str(target)])
try:
    await writer.get()
    refusal = {"raised": None}
except OperationFailed as exc:
    refusal = {
        "raised": type(exc).__name__,
        "code": str(exc.error.code),
        "category": exc.error.category.value,
        "details": exc.error.details,
    }
await session.close()
observation_report = refusal
"""
        + written_report_return("observation_report"),
    )


@pytest.mark.xdist_group("shell-lifecycle")
@pytest.mark.anyio
@pytest.mark.skipif(
    not _REFUSED_WRITE_APPLIES,
    reason="Seatbelt is the boundary that refuses a write outside the writable roots",
)
async def test_a_refused_write_where_reads_are_admitted_asks_for_write(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read grant does not admit a write. The refusal stays a write, names
    the probe path, and does not mint a file permission or replay the command."""

    observed = await _observed_shell_lifecycle(
        module_temp_root, monkeypatch, "refused_write"
    )
    assert observed["written"] is False
    details = _assert_structural_shell_boundary(observed["report"])
    assert str(details["denied_path"]).startswith(str(observed["read_admitted"]))
    assert str(details["denied_path"]).endswith("/probe")


@pytest.mark.anyio
async def test_public_shell_state_and_timeout_behaviors_have_one_scenario_owner(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawn = PersistentShell.spawn_with_env
    unbounded: list[int | None] = []

    async def observe_timeout(shell, command, timeout, **arguments):
        if tuple(command) in (("bash", "-c", "sleep 2"), ("bash", "-c", "sleep 3")):
            unbounded.append(timeout)
        return await spawn(shell, command, timeout, **arguments)

    monkeypatch.setattr(PersistentShell, "spawn_with_env", observe_timeout)
    store_root = module_temp_root / "shell-extended" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=grounded_programs(
            _EXTENDED_LIFECYCLE_PROGRAM,
            _EXTENDED_LIFECYCLE_PENDING_PROGRAM,
            _EXTENDED_LIFECYCLE_AFTER_TIMEOUT_PROGRAM,
            _EXTENDED_LIFECYCLE_NONE_PENDING_PROGRAM,
            _EXTENDED_LIFECYCLE_AFTER_NONE_TIMEOUT_PROGRAM,
        ),
    ) as (client, inference):
        lifecycle = await execute_agent_program(
            client,
            "exercise extended shell state",
            permissions=owned_context_permissions(),
        )

        assert await read_written_json_object(
            store_root,
            _runtime_context_id(lifecycle.context_id),
            context="extended shell lifecycle report",
        ) == {
            "cwd_basename": "nested",
            "overlay_stdout": "session-value|overlay-value",
            "persisted_stdout": "session-value|unset",
            "stdin_stdout": "alpha:beta",
            "timeout_observed": True,
            "timed_out_tree_is_gone": True,
            "queued_behind_timeout": "queued",
            "bounded_behind_slow": True,
            "after_timeout_in_same_session": "after",
            "none_timeout_survived": True,
        }

        steps = await read_test_context_steps(
            store_root, _runtime_context_id(lifecycle.context_id)
        )

        operations = {
            (tool.name, tool.status) for step in steps for tool in step.tool_calls
        }

        assert ("shell.session.spawn", "succeeded") in operations

        assert ("shell.invocation.get", "succeeded") in operations

        assert inference.request_count == 7
        assert unbounded == [None, None]

    # One Step consumes earlier ready notifications while the timeout remains
    # pending; the two operation waits then resume their real continuations.


_HISTORY_READBACK_PROGRAM = execute_python_turn(
    "Executing the requested step.",
    """session = await shell.new_session()
spawned = await session.spawn(["bash", "-c", "printf ok"])
result = await spawned.get()
try:
    session_history = await session.history()
    session_history_error = None
except BaseException as exc:
    session_history = []
    session_history_error = f"{type(exc).__name__}: {str(exc)[:200]}"
try:
    invocation_history = await spawned.history()
    invocation_history_error = None
except BaseException as exc:
    invocation_history = []
    invocation_history_error = f"{type(exc).__name__}: {str(exc)[:200]}"
await session.close()
observation_report = {
    "exit_code": result["exit_code"],
    "session_history_error": session_history_error,
    "session_history_len": len(session_history),
    "session_history_first_command": (
        list(session_history[0]["command"]) if session_history else []
    ),
    "session_history_first_status": (
        session_history[0]["status"] if session_history else ""
    ),
    "invocation_history_error": invocation_history_error,
    "invocation_history_len": len(invocation_history),
    "invocation_history_first_stream": (
        invocation_history[0]["stream"] if invocation_history else ""
    ),
}
"""
    + written_report_return("observation_report"),
)


@pytest.mark.xdist_group("shell-lifecycle")
@pytest.mark.anyio
async def test_public_shell_session_and_invocation_history_read_back_as_structured_records(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session and invocation history cross the syscall boundary as structured records.

    ``ShellSessionHandle.history()`` and ``ShellInvocationHandle.history()`` each
    call a kernel op that returns a list of Pydantic model instances, validate
    each item on the sandbox side, and hand the Agent each row as its plain
    JSON dict (read by key). If the reply crosses
    the boundary as anything other than each model's own JSON projection (for
    example a Pydantic model iterated into field/value pairs) that validation
    raises, so a successful readback of both is the observable contract. Each
    read is wrapped so a boundary failure surfaces as a reported field instead
    of forcing the scripted Agent program to a second self-correction turn.
    """
    observed = await _observed_shell_lifecycle(module_temp_root, monkeypatch, "history")

    assert observed["report"] == {
        "exit_code": 0,
        "session_history_error": None,
        "session_history_len": 1,
        "session_history_first_command": ["bash", "-c", "printf ok"],
        "session_history_first_status": "succeeded",
        "invocation_history_error": None,
        "invocation_history_len": 1,
        "invocation_history_first_stream": "stdout",
    }

    assert observed["provider_requests"] == 1


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The operation selects external or sudo around one fixed printf command; timeout and justification are approval data, not installer argv.",
)
def _shell_approval_request_program(
    operation: str, *, timeout: int | None = 120
) -> ExecutePythonTurn:
    return execute_python_turn(
        "Wait for the original shell invocation's approval and read its result.",
        f"""requested_operation = {operation!r}
requested_arguments = {{
    "command": ["bash", "-c", "printf {"external" if operation == "external" else "elevated"}"],
    "justification": "Run this exact maintenance command.",
    "timeout": {timeout!r},
}}
try:
    handle = await getattr(shell, requested_operation)(**requested_arguments)
    result = await handle.get()
    observation_report = {{"exit_code": result["exit_code"], "stdout": result["stdout"]}}
except OperationFailed as error:
    assert error.error.code == "object_permission_denied", error
    observation_report = {{"error_type": type(error).__name__, "error_code": error.error.code,
                          "call": "shell." + requested_operation, "decision": "deny"}}
"""
        + written_report_return("observation_report"),
    )


# product-budget: the timeout the Agent states as approval data, read back from the card
_SUDO_REQUEST_PROGRAM = _shell_approval_request_program("sudo", timeout=240)
_SUDO_REQUEST_NO_TIMEOUT_PROGRAM = _shell_approval_request_program("sudo", timeout=None)
_EXTERNAL_REQUEST_PROGRAM = _shell_approval_request_program("external")

_PREAUTHORIZED_EXTERNAL_PROGRAM = execute_python_turn(
    "Asking before a host command.",
    """try:
    external = await shell.external(
        ["bash", "-c", "printf external"],
        justification="Run this exact host command.")
    result = await external.get()
    observation_report = {
        "ran": True,
        "exit_code": result["exit_code"],
        "stdout": result["stdout"],
    }
except OperationFailed as error:
    observation_report = {
        "ran": False,
        "error_type": type(error).__name__,
        "error_code": error.error.code,
    }
"""
    + written_report_return("observation_report"),
)

# The command installs its own Seatbelt profile. Seatbelt refuses a nested
# sandbox_apply, so it succeeds only where nothing already sandboxed it.
_NESTED_SANDBOX_EXTERNAL_PROGRAM = execute_python_turn(
    "Running a command that installs its own sandbox, outside and inside the Task.",
    """nested = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/bin/echo", "nested"]
try:
    external = await shell.external(
        nested,
        justification="Run this exact command that establishes its own sandbox.")
    external_result = await external.get()
    external_exit = external_result["exit_code"]
    external_stdout = external_result["stdout"]
    external_asked = False
except OperationFailed:
    external_exit = None
    external_stdout = ""
    external_asked = True
session = await shell.new_session()
inside_job = await session.spawn(nested)
try:
    inside_result = await inside_job.get()
    inside_exit = inside_result["exit_code"]
except OperationFailed:
    inside_exit = "refused"
await session.close()
observation_report = {
    "external_exit": external_exit,
    "external_stdout": external_stdout,
    "external_asked": external_asked,
    "inside_exit": inside_exit,
}
"""
    + written_report_return("observation_report"),
)

_DANGEROUS_SKIP_EXTERNAL_PROGRAM = execute_python_turn(
    "Asking before a host command under full-access.",
    """try:
    external = await shell.external(
        ["bash", "-c", "printf external"],
        justification="Run this host command.")
    result = await external.get()
    observation_report = {
        "ran": True,
        "exit_code": result["exit_code"],
        "stdout": result["stdout"],
    }
except OperationFailed as error:
    observation_report = {
        "ran": False,
        "error_type": type(error).__name__,
        "error_code": error.error.code,
    }
"""
    + written_report_return("observation_report"),
)


def _shell_context_request(
    task: str, *, permissions: PermissionRulesDraft | None = None
) -> ContextCreateRequest:
    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
    del permissions
    return ContextCreateRequest(
        goal=task,
        spec=ContextCreateSpec(
            model_id="fake-model",
            mcp_servers=[],
            sandbox=SandboxMode.FULL_ACCESS,
        ),
    )


async def _wait_for_shell_terminal_context(
    state: HostServerState, started: ContextCreated, client: Client
) -> ContextCompletionReport:
    await wait_for_context_state(
        state,
        context_id=started.context_id,
        predicate=lambda snapshot: bool(snapshot.runs)
        and all(
            item.assigned_run_id is not None for item in snapshot.conversation_inputs
        )
        and snapshot.runs[-1].phase
        in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
        what="the Context's current shell execution finished",
    )
    result = await client.contexts.completion(ContextId(started.context_id))
    if not isinstance(result, Success):
        raise AssertionError(f"Context completion failed: result={result!r}")
    return result.unwrap()


async def _wait_for_shell_approval(
    state: HostServerState,
    started: ContextCreated,
    client: Client,
    *,
    on_canonical_request: Callable[[], None] | None = None,
) -> ChannelMessageView:
    context_id = ContextId(started.context_id)
    channel_id = ChannelId(started.channel_id)
    runtime_context_id = _runtime_context_id(started.context_id)
    subscription = state.services.runtime.subscribe(runtime_context_id)
    found: ChannelMessageView | None = None
    try:
        with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while found is None:
                messages = await client.channels.list_messages(
                    context_id,
                    channel_id,
                    kind=ChannelMessageDataKind.INTERACTION_REQUEST.value,
                )
                if not isinstance(messages, Success):
                    raise AssertionError(
                        f"shell interaction listing failed: {messages!r}"
                    )
                requests = tuple(
                    message
                    for message in messages.unwrap().messages
                    if isinstance(
                        message.data, AddressableChannelInteractionRequestData
                    )
                    and message.data.request.intent is InteractionIntent.APPROVAL
                    and message.data.lifecycle.state
                    is InteractionRequestLifecycleState.AWAITING_RESPONSE
                )
                if len(requests) > 1:
                    raise AssertionError(
                        "expected one awaiting shell approval request; "
                        f"requests={requests!r}"
                    )
                if requests:
                    # Arm before the subscription close yields. The shell call
                    # has posted this card and has not returned to the Agent yet.
                    if on_canonical_request is not None:
                        on_canonical_request()
                    found = requests[0]
                else:
                    await subscription.receive()
    finally:
        await subscription.aclose()
    if found is None:
        snapshot = state.services.runtime.resident_state(runtime_context_id)
        raise AssertionError(
            "no awaiting shell approval request reached Context "
            f"{describe_context_progress(snapshot)}"
        )
    return found


async def _interaction_requests_for_context(
    client: Client, context_id: ContextId
) -> tuple[ChannelMessageView, ...]:
    channels = await client.channels.list_channels(context_id)
    if not isinstance(channels, Success):
        raise AssertionError(f"Context channel listing failed: {channels!r}")
    default = next((item for item in channels.unwrap().root if item.is_default), None)
    if default is None:
        raise AssertionError(f"Context has no default channel: context_id={context_id}")
    messages = await client.channels.list_messages(
        context_id,
        ChannelId(default.channel_id),
        kind=ChannelMessageDataKind.INTERACTION_REQUEST.value,
    )
    if not isinstance(messages, Success):
        raise AssertionError(f"Context interaction listing failed: {messages!r}")
    return tuple(
        item
        for item in messages.unwrap().messages
        if isinstance(item.data, AddressableChannelInteractionRequestData)
        and item.data.context_id == str(context_id)
    )


def _assert_shell_approval_request(
    message: ChannelMessageView,
    *,
    operation: str,
    argv: list[str] | None = None,
    justification: str | None = None,
) -> None:
    data = message.data
    assert isinstance(data, AddressableChannelInteractionRequestData)
    request = data.request
    assert isinstance(request, ApprovalRequest)
    requirements = tuple(
        item for permission in request.permissions for item in permission.requirements
    )
    execution = tuple(
        item
        for item in requirements
        if isinstance(item.object, ExecutionEnvironmentPermissionObject)
    )
    (selected,) = execution
    assert selected.level is PermissionLevel.READ_WRITE
    assert selected.object.context_id == data.context_id
    assert selected.object.instance_id == str(LOCAL_INSTANCE_ID)
    assert selected.object.boundary is (
        ExecutionEnvironmentBoundary.HOST
        if operation == "external"
        else ExecutionEnvironmentBoundary.ELEVATED
    )
    # The card carries the command the Host froze: its argv, directory, the
    # identity it runs as and the Agent's justification, and its leaving
    # names that same command.
    (action,) = (
        permission.action
        for permission in request.permissions
        if permission.action is not None
    )
    if argv is not None:
        assert action.argv == argv
    if justification is not None:
        assert action.justification == justification
    assert action.justification.strip()
    # Root exactly when this Host's identity is root: shell.external runs as the
    # Host identity, and shell.sudo has an elevated credential only on a root
    # Host. On an ordinary Host both cards name the person.
    assert action.runs_as.value == ("root" if os.geteuid() == 0 else "person")
    assert selected.object.cwd is not None
    assert action.cwd == selected.object.cwd.root
    assert selected.object.argv == action.argv
    # A command run as root is offered only once; a program that runs any
    # code is offered once or for this task, never stored.
    assert request.allow_task is (operation == "external")
    assert request.allow_always is (
        operation == "external" and not action.runs_any_code
    )


def _shell_invocation_count(state: HostServerState, started: ContextCreated) -> int:
    snapshot = state.services.runtime.resident_state(
        _runtime_context_id(started.context_id)
    )
    return len(
        [
            operation
            for operation in snapshot.operations.operations
            if str(operation.request.name) == "shell.invocation"
        ]
    )


async def _respond_shell_approval(
    client: Client,
    started: ContextCreated,
    request: ChannelMessageView,
    *,
    idempotency_key: str,
    decision: ApprovalDecision,
) -> None:
    response = await client.interactions.respond(
        ContextId(started.context_id),
        InteractionReply(
            channel_id=request.channel,
            reply_to_message_id=request.message_id,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=decision
            ),
        ),
        idempotency_key=IdempotencyKey(idempotency_key),
    )
    assert isinstance(response, Success), response


@pytest.mark.xdist_group("shell-lifecycle")
@pytest.mark.anyio
async def test_public_external_on_request_asks(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """shell.external is a leaving. on-request asks, and the command does not run.

    A stored host rule used to count as pre-authorization. It does not grant.
    """

    observed = await _observed_shell_lifecycle(
        module_temp_root, monkeypatch, "pre_authorized_external"
    )
    report = observed["report"]
    assert isinstance(report, dict), report
    assert report["ran"] is False
    assert report["error_type"] == "OperationFailed"
    assert report["error_code"] == "object_permission_denied"
    assert observed["interaction_request_count"] == 1
    _assert_shell_approval_request(
        ChannelMessageView.model_validate(observed["request"]), operation="external"
    )


@pytest.mark.xdist_group("shell-lifecycle")
@pytest.mark.anyio
@pytest.mark.skipif(
    not _REFUSED_WRITE_APPLIES,
    reason="Seatbelt is the Task boundary that refuses a nested sandbox",
)
async def test_external_command_may_install_its_own_sandbox(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inside the Task, Seatbelt still refuses a nested sandbox.

    shell.external is a leaving, so on-request asks and this turn does not run
    the outside command. A stored host rule does not grant that leaving.
    The outside success after an approval is the external approval flow.
    """

    observed = await _observed_shell_lifecycle(
        module_temp_root, monkeypatch, "nested_sandbox_external"
    )
    report = observed["report"]
    assert isinstance(report, dict), report
    assert report["external_asked"] is True, report
    assert report["inside_exit"] != 0, report


@pytest.mark.anyio
async def test_public_full_access_external_still_asks_on_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """full-access does not skip the shell.external ask and grants no capability.

    dangerous_skip used to run the command with no interaction. on-request asks
    for that leaving. A stored host rule does not grant it.
    """

    store_root = tmp_path / "full-access-external-instance"
    async with scripted_inference(
        store_root, monkeypatch, (_DANGEROUS_SKIP_EXTERNAL_PROGRAM,)
    ) as inference:
        inference.enqueue_response(
            execute_python_turn(
                "Return the original call result.",
                written_report_return("observation_report"),
            )
        )
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            operator = MutationCallContext(
                call=BoundaryCallContext(
                    request_id=RequestId("full-access-external"),
                    principal_id=PrincipalId("local-cli"),
                    capabilities=frozenset(),
                    source_plane=BoundarySourcePlane.LOCAL_CLI,
                    trace_context=BoundaryTraceContext(),
                ),
                idempotency_key=RuntimeIdempotencyKey("full-access-external"),
            )
            configured = await state.services.settings.dashboard_patch_instance(
                operator,
                state.services.runtime,
                ScopedSettingsPatch(
                    execution=ExecutionSettingsPatch(sandbox=SandboxMode.FULL_ACCESS)
                ),
            )
            assert isinstance(configured, Success), configured
            async with Client.connect(
                "http://perdura.test",
                token=http_app_token(app),
                transport=httpx.ASGITransport(app=app),
            ) as client:
                started = await client.contexts.create(
                    _shell_context_request(
                        "ask before an external shell command under full-access"
                    ),
                    idempotency_key=IdempotencyKey("full-access-original-call"),
                )
                assert isinstance(started, Success), started
                created = started.unwrap()
                card = await _wait_for_shell_approval(state, created, client)
                await _respond_shell_approval(
                    client,
                    created,
                    card,
                    idempotency_key="full-access-deny",
                    decision=ApprovalDecision.DENY,
                )
                run = await _wait_for_shell_terminal_context(state, created, client)
                snapshot = state.services.runtime.resident_state(
                    _runtime_context_id(run.context_id)
                )
                interaction_requests = tuple(
                    message
                    for message in snapshot.communication.messages
                    if isinstance(message.content, InteractionRequestContent)
                    and message.content.request.intent.value == "approval"
                )
                assert len(interaction_requests) == 1
                assert str(interaction_requests[0].message_id) == str(card.message_id)
                report = await read_written_json_object(
                    store_root,
                    _runtime_context_id(run.context_id),
                    context="full-access external ask report",
                )
                assert report["ran"] is False
                assert report["error_type"] == "OperationFailed"
                assert report["error_code"] == "object_permission_denied"
                assert len(interaction_requests) == 1
                _assert_shell_approval_request(card, operation="external")


# Each approval flow: its request program, the operation and timeout its
# request names, and the decision the test answers it with. They run in this
# order, one Run each, on one Host.
_APPROVAL_FLOWS: dict[
    str, tuple[ExecutePythonTurn, str, int | None, ApprovalDecision]
] = {
    "sudo_denial": (_SUDO_REQUEST_PROGRAM, "sudo", 240, ApprovalDecision.DENY),
    "sudo_approval": (_SUDO_REQUEST_PROGRAM, "sudo", 240, ApprovalDecision.APPROVE),
    "external_approval": (
        _EXTERNAL_REQUEST_PROGRAM,
        "external",
        120,
        ApprovalDecision.APPROVE,
    ),
    "sudo_unbounded": (
        _SUDO_REQUEST_NO_TIMEOUT_PROGRAM,
        "sudo",
        None,
        ApprovalDecision.APPROVE,
    ),
}


def _require_script_covers_requests(inference: QueuedInferenceServer) -> None:
    """Keep an earlier unscripted turn visible. A later load would drop it."""

    if not inference.exhausted_requests:
        return
    raise AssertionError(
        "location=shell approval answer barrier "
        f"cause=the agent asked for {inference.exhausted_requests} turn(s) "
        "the script does not enqueue "
        f"context=requests={inference.request_count}, "
        f"enqueued={inference.request_count - inference.exhausted_requests} "
        "expected=each shell approval flow to finish inside its two programs"
    )


async def _approval_flows_observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    """Each approval flow's canonical request, invocation count and report.

    One Run per flow, on one Host. A flow's request program runs first. Its
    shell call posts the canonical card. The decision-reading program stays
    held until that request step has recovered the card and the test has
    answered it, so ``approval.get()`` observes the committed decision.
    """

    store_root = module_temp_root / "shell-approval" / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    flows = tuple(_APPROVAL_FLOWS.items())
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            flows[0][1][0],
            execute_python_turn(
                "Return the observed original call result after reading its mailbox.",
                written_report_return("observation_report"),
            ),
        ),
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test", transport=transport, token=http_app_token(app)
            ) as client:
                observed: JsonObject = {}

                for position, (
                    name,
                    (program, _operation, _timeout, decision),
                ) in enumerate(flows):
                    _require_script_covers_requests(inference)
                    if position > 0:
                        inference.enqueue_response(program)
                        inference.enqueue_response(
                            execute_python_turn(
                                "Return the original call result after reading its mailbox.",
                                written_report_return("observation_report"),
                            )
                        )
                    started_result = await client.contexts.create(
                        _shell_context_request(
                            f"answer the exact shell request of {name}",
                            permissions=owned_context_permissions(),
                        ),
                        idempotency_key=IdempotencyKey(f"run:{name}"),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    request = await _wait_for_shell_approval(state, started, client)
                    try:
                        if name == "sudo_denial":
                            async with httpx.AsyncClient(
                                transport=transport,
                                base_url="http://perdura.test",
                                headers={
                                    "Authorization": f"Bearer {http_app_token(app)}"
                                },
                            ) as raw:
                                wrong = await raw.post(
                                    f"/api/v1/contexts/{started.context_id}/channels/messages/respond",
                                    json={
                                        "channel_id": str(request.channel),
                                        "reply_to_message_id": str(request.message_id),
                                        "response": {
                                            "intent": "confirmation",
                                            "confirmed": True,
                                        },
                                    },
                                    headers={"Idempotency-Key": "wrong-intent"},
                                )
                                current = await raw.get(
                                    f"/api/v1/contexts/{started.context_id}/channels/{request.channel}/messages"
                                )
                            assert current.status_code == 200, current.text
                            assert wrong.status_code == 400, wrong.text
                        blocked = state.services.runtime.resident_state(
                            _runtime_context_id(started.context_id)
                        )
                        assert blocked.steps[-1].terminal is None
                        await _respond_shell_approval(
                            client,
                            started,
                            request,
                            idempotency_key=f"{name}-response",
                            decision=decision,
                        )
                    finally:
                        inference.release_first_response()
                    run = await _wait_for_shell_terminal_context(state, started, client)
                    observed[name] = {
                        "request": request.model_dump(mode="json"),
                        "invocations": _shell_invocation_count(state, started),
                        "outcome": run.execution_status.value,
                        "error": None if run.error is None else str(run.error),
                        "report": await read_written_json_object(
                            store_root,
                            _runtime_context_id(run.context_id),
                            context=f"{name} report",
                        )
                        if run.execution_error is None
                        else None,
                    }
                return observed


async def _observed_approval_flow(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, flow: str
) -> tuple[JsonObject, int]:
    """One flow's report, once its request named the exact call and it settled."""

    observed = await observed_once(
        module_temp_root,
        "shell-approval",
        lambda attempt_root: _approval_flows_observation(attempt_root, monkeypatch),
    )
    facet = json_field(observed, flow, context="shell approval flows")
    _program, operation, _timeout, _decision = _APPROVAL_FLOWS[flow]
    _assert_shell_approval_request(
        ChannelMessageView.model_validate(facet["request"]),
        operation=operation,
        argv=[
            "bash",
            "-c",
            f"printf {'external' if operation == 'external' else 'elevated'}",
        ],
        justification="Run this exact maintenance command.",
    )
    assert facet["outcome"] == ContextExecutionStatus.IDLE.value, (flow, facet["error"])
    invocations = facet["invocations"]
    assert isinstance(invocations, int), (flow, invocations)
    return json_field(facet, "report", context=f"{flow} report"), invocations


@pytest.mark.xdist_group("shell-approval")
@pytest.mark.anyio
async def test_public_sudo_denial_resolves_without_launch(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output, invocations = await _observed_approval_flow(
        module_temp_root, monkeypatch, "sudo_denial"
    )

    assert invocations == 0

    assert output["error_type"] == "OperationFailed"

    assert output["call"] == "shell.sudo"

    assert output["error_code"] == "object_permission_denied"

    assert output["decision"] == "deny"


@pytest.mark.xdist_group("shell-approval")
@pytest.mark.anyio
async def test_public_sudo_approval_runs_one_sessionless_command(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output, invocations = await _observed_approval_flow(
        module_temp_root, monkeypatch, "sudo_approval"
    )

    assert invocations == 1

    assert output == {"exit_code": 0, "stdout": "elevated"}


@pytest.mark.xdist_group("shell-approval")
@pytest.mark.anyio
async def test_public_external_approval_runs_outside_task_sandbox(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output, invocations = await _observed_approval_flow(
        module_temp_root, monkeypatch, "external_approval"
    )

    assert invocations == 1

    assert output == {"exit_code": 0, "stdout": "external"}


@pytest.mark.xdist_group("shell-approval")
@pytest.mark.anyio
async def test_public_sudo_forwards_none_timeout_as_unbounded(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output, invocations = await _observed_approval_flow(
        module_temp_root, monkeypatch, "sudo_unbounded"
    )

    assert invocations == 1

    assert output == {"exit_code": 0, "stdout": "elevated"}


def _apt_host_address() -> str:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        return str(probe.getsockname()[0])
    finally:
        probe.close()


class _AptRepository:
    def __init__(
        self,
        root: Path,
        *,
        redirect_port: int | None = None,
        redirect_suffix: str = "Packages",
        bind_host: str | None = None,
        redirect_host: str | None = None,
    ) -> None:
        self._root = root
        self._redirect_port = redirect_port
        self._redirect_suffix = redirect_suffix
        self._server: asyncio.AbstractServer | None = None
        self.host = bind_host or _apt_host_address()
        self._redirect_host = redirect_host or self.host
        self.port = 0
        self.requests: list[str] = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, self.host, 0)
        sockets = self._server.sockets
        if sockets is None or len(sockets) != 1:
            raise RuntimeError("controlled apt repository exposed no socket")
        self.port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        await self._server.wait_closed()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        request = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        path = request.split(b" ", 2)[1].decode("ascii")
        self.requests.append(path)
        if path.endswith(self._redirect_suffix) and self._redirect_port is not None:
            location = f"http://{self._redirect_host}:{self._redirect_port}{path}"
            response = (
                "HTTP/1.1 302 Found\r\n"
                f"Location: {location}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
        else:
            candidate = self._root / path.lstrip("/")
            if candidate.is_file():
                body = candidate.read_bytes()
                response = (
                    f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii") + body
            else:
                response = b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        writer.write(response)
        await writer.drain()
        writer.close()
        await writer.wait_closed()


def _build_apt_repository(root: Path) -> None:
    package_root = root / "package"
    control = package_root / "DEBIAN" / "control"
    executable = package_root / "usr" / "bin" / "perdura-apt-proof"
    control.parent.mkdir(parents=True)
    executable.parent.mkdir(parents=True)
    control.write_text(
        "Package: perdura-apt-proof\nVersion: 1.0\nArchitecture: all\n"
        "Maintainer: Perdura Tests <tests@example.invalid>\nDescription: controlled apt proof\n",
        encoding="utf-8",
    )
    executable.write_text("#!/bin/sh\nprintf installed\n", encoding="utf-8")
    executable.chmod(0o755)
    package = root / "perdura-apt-proof.deb"
    control_archive = io.BytesIO()
    with tarfile.open(
        fileobj=control_archive, mode="w:gz", format=tarfile.USTAR_FORMAT
    ) as archive:
        archive.add(control, arcname="./control")
    data_archive = io.BytesIO()
    with tarfile.open(
        fileobj=data_archive, mode="w:gz", format=tarfile.USTAR_FORMAT
    ) as archive:
        archive.add(package_root / "usr", arcname="./usr")
    members = (
        ("debian-binary", b"2.0\n"),
        ("control.tar.gz", control_archive.getvalue()),
        ("data.tar.gz", data_archive.getvalue()),
    )
    package_body = bytearray(b"!<arch>\n")
    for name, payload in members:
        header = (
            f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{0o100644:<8o}{len(payload):<10}`\n"
        ).encode("ascii")
        package_body.extend(header)
        package_body.extend(payload)
        if len(payload) % 2:
            package_body.extend(b"\n")
    package.write_bytes(package_body)
    body = package.read_bytes()
    (root / "Packages").write_text(
        "Package: perdura-apt-proof\nVersion: 1.0\nArchitecture: all\n"
        f"Filename: {package.name}\nSize: {len(body)}\n"
        f"SHA256: {hashlib.sha256(body).hexdigest()}\n"
        "Description: controlled apt proof\n",
        encoding="utf-8",
    )


_APT_SETUP_CODE = 'apt_root = str(me.workspace / "apt-root")\napt_options = [\n    "-o", f"Dir={apt_root}",\n    "-o", f"Dir::Etc::sourcelist={apt_root}/sources.list",\n    "-o", "Dir::Etc::sourceparts=-",\n    "-o", "APT::Get::List-Cleanup=0",\n    "-o", "APT::Sandbox::User=root",\n    "-o", "Acquire::Languages=none",\n    "-o", "Acquire::CompressionTypes::Order::=uncompressed",\n]\nsession = await shell.new_session()\nsetup = await session.spawn([\n    "bash", "-c",\n    \'set -eu; root=$1; sources=$2; \'\n    \'mkdir -p "$root/etc/apt" "$root/var/lib/apt/lists/partial" \'\n    \'"$root/var/cache/apt/archives/partial" "$root/var/lib/dpkg" "$root/var/log/apt"; \'\n    \'printf "%s" "$sources" >"$root/sources.list"; \'\n    \': >"$root/var/lib/dpkg/status"\',\n    "apt-fixture", apt_root, __APT_SOURCES__,\n])\nsetup_result = await setup.get()\nif setup_result["exit_code"] != 0:\n    diagnostic = await session.spawn(["bash", "-c", \'id; namei -l "$1"; stat -c "%a %u %g %n" .; true\', "apt-diagnostic", apt_root])\n    try:\n        diagnostic_result = await diagnostic.get()\n    except OperationFailed as error:\n        diagnostic_result = error.error.details\n    raise RuntimeError(f"controlled apt setup failed: {setup_result[\'stderr\']}; {diagnostic_result}")\n'


_LIFT_THE_READ_DENIAL = execute_python_turn(
    "Wait for the answer to the endpoint card the refused apt invocation created.",
    """await suspend()""",
)


async def _build_brew_fixture(
    prefix: Path, repository: Path, *, bottle_root_url: str
) -> tuple[str, str]:
    logger.info("[controlled-package] stage=brew-copy-library phase=begin")
    (prefix / "bin").mkdir(parents=True)
    fixture_brew = prefix / "bin" / "brew"
    shutil.copy2(Path("/opt/homebrew/bin/brew"), fixture_brew)
    fixture_brew.chmod(fixture_brew.stat().st_mode & ~0o222)
    shutil.copytree(Path("/opt/homebrew/Library"), prefix / "Library", symlinks=True)
    logger.info("[controlled-package] stage=brew-copy-library phase=end")
    source_root = repository / "source" / "perdura-brew-proof-1.0"
    executable = source_root / "perdura-brew-proof"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nprintf installed\n", encoding="utf-8")
    executable.chmod(0o755)
    archive_path = repository / "perdura-brew-proof-1.0.tar.gz"
    with tarfile.open(archive_path, mode="w:gz") as archive:
        archive.add(source_root, arcname="perdura-brew-proof-1.0")
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    formula = (
        prefix
        / "Library"
        / "Taps"
        / "perdura"
        / "homebrew-controlled"
        / "Formula"
        / "perdura-brew-proof.rb"
    )
    formula.parent.mkdir(parents=True)
    source_url = archive_path.as_uri()
    source_formula = (
        "class PerduraBrewProof < Formula\n"
        '  desc "Controlled Perdura Homebrew proof"\n'
        '  homepage "https://perdura.local"\n'
        f'  url "{source_url}"\n'
        f'  sha256 "{digest}"\n'
        '  version "1.0"\n'
        "  def install\n"
        '    bin.install "perdura-brew-proof"\n'
        "  end\n"
    )
    formula.write_text(source_formula + "end\n", encoding="utf-8")
    brew_environment = {
        **os.environ,
        "HOMEBREW_NO_AUTO_UPDATE": "1",
        "HOMEBREW_NO_INSTALL_FROM_API": "1",
        "HOMEBREW_NO_ANALYTICS": "1",
        "HOMEBREW_CACHE": str(repository / "build-cache"),
        "HOME": str(repository / "build-home"),
        "HOMEBREW_TEMP": str(repository / "build-temp"),
        # The Agent's Homebrew reads its trust from this same configuration.
        "XDG_CONFIG_HOME": str(prefix / "config"),
    }
    Path(brew_environment["HOME"]).mkdir()
    Path(brew_environment["HOMEBREW_TEMP"]).mkdir()
    brew = prefix / "bin" / "brew"
    # Homebrew refuses to load a formula from a tap nobody trusted for every
    # command except an install that names it, so the Agent's fetch needs the
    # controlled tap trusted as its owner would have trusted it.
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await anyio.run_process(
            [str(brew), "trust", "--tap", "perdura/controlled"],
            env=brew_environment,
            check=True,
        )
    logger.info("[controlled-package] stage=brew-build-bottle-source phase=begin")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        built = await anyio.run_process(
            [
                str(brew),
                "install",
                "--build-bottle",
                "perdura/controlled/perdura-brew-proof",
            ],
            env=brew_environment,
            check=False,
        )
    if built.returncode != 0:
        raise RuntimeError(
            "controlled brew fixture source install failed: "
            f"exit={built.returncode} stderr={built.stderr.decode('utf-8')}"
        )
    logger.info("[controlled-package] stage=brew-build-bottle-source phase=end")
    logger.info("[controlled-package] stage=brew-bottle-tag phase=begin")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        tag_result = await anyio.run_process(
            [str(brew), "ruby", "-e", "puts Utils::Bottles.tag"],
            env=brew_environment,
            check=True,
        )
    bottle_tag = tag_result.stdout.decode("utf-8").strip()
    logger.info("[controlled-package] stage=brew-bottle-tag phase=end")
    cellar_formula = prefix / "Cellar" / "perdura-brew-proof"
    bottle_name = f"perdura-brew-proof-1.0.{bottle_tag}.bottle.tar.gz"
    bottle = repository / bottle_name
    with tarfile.open(bottle, mode="w:gz") as archive:
        archive.add(cellar_formula / "1.0", arcname="perdura-brew-proof/1.0")
    bottle_digest = hashlib.sha256(bottle.read_bytes()).hexdigest()
    formula.write_text(
        source_formula
        + "  bottle do\n"
        + f'    root_url "{bottle_root_url}"\n'
        + "    sha256 cellar: :any_skip_relocation, "
        + f'{bottle_tag}: "{bottle_digest}"\n'
        + "  end\nend\n",
        encoding="utf-8",
    )
    logger.info("[controlled-package] stage=brew-formula-info phase=begin")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        formula_info = await anyio.run_process(
            [
                str(brew),
                "info",
                "--json=v2",
                "perdura/controlled/perdura-brew-proof",
            ],
            env=brew_environment,
            check=True,
        )
    parsed_formula = formula_info.stdout.decode("utf-8")
    logger.info("[controlled-package] stage=brew-formula-info phase=end")
    for expected in (bottle_root_url, bottle_tag, bottle_digest):
        if expected not in parsed_formula:
            raise AssertionError(
                "controlled brew fixture formula metadata mismatch; "
                f"expected={expected!r} output={parsed_formula!r}"
            )
    shutil.rmtree(cellar_formula)
    installed_link = prefix / "bin" / "perdura-brew-proof"
    if installed_link.exists() or installed_link.is_symlink():
        installed_link.unlink()
    return bottle_name, bottle_digest


_BREW_SETUP_CODE = 'brew_prefix = str(me.context.args["controlled-brew"])\nbrew = f"{brew_prefix}/bin/brew"\nformula = "perdura/controlled/perdura-brew-proof"\nbrew_env = {\n    "HOMEBREW_NO_AUTO_UPDATE": "1",\n    "HOMEBREW_NO_INSTALL_FROM_API": "1",\n    "HOMEBREW_NO_ANALYTICS": "1",\n    "HOMEBREW_CURL_RETRIES": "0",\n    "HOMEBREW_CURL_VERBOSE": "1",\n    "HOME": f"{brew_prefix}/home",\n    "HOMEBREW_CACHE": f"{brew_prefix}/cache",\n    "HOMEBREW_TEMP": f"{brew_prefix}/temp",\n    "HOMEBREW_DEVELOPER": "1",\n    "XDG_CONFIG_HOME": f"{brew_prefix}/config",\n}\nsession = await shell.new_session()\nprepared_job = await session.spawn([\n    "mkdir", "-p", brew_env["HOME"], brew_env["HOMEBREW_TEMP"]\n])\nprepared = await prepared_job.get()\nif prepared["exit_code"] != 0:\n    raise RuntimeError(f"controlled Homebrew setup failed: {prepared[\'stderr\']}")\n'


def _approval_endpoints(message: ChannelMessageView) -> set[tuple[str, int]]:
    data = message.data
    if not isinstance(data, AddressableChannelInteractionRequestData):
        raise AssertionError(f"expected interaction request data, got {data!r}")
    request = data.request
    if not isinstance(request, ApprovalRequest):
        raise AssertionError(f"expected approval request, got {request!r}")
    endpoints: set[tuple[str, int]] = set()
    for permission in request.permissions:
        for requirement in permission.requirements:
            endpoint = requirement.object
            if not isinstance(endpoint, NetworkEndpointPermissionObject):
                raise AssertionError(
                    f"expected an exact Network endpoint, got {endpoint!r}"
                )
            endpoints.add((endpoint.host, endpoint.port))
    return endpoints


async def _approve_request(
    client: Client,
    started: ContextCreated,
    message: ChannelMessageView,
    *,
    idempotency_key: str,
    decision: ApprovalDecision = ApprovalDecision.APPROVE,
) -> None:
    response = await client.interactions.respond(
        ContextId(started.context_id),
        InteractionReply(
            channel_id=message.channel,
            reply_to_message_id=message.message_id,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=decision
            ),
        ),
        idempotency_key=IdempotencyKey(idempotency_key),
    )
    assert isinstance(response, Success), response


async def _wait_for_package_terminal(
    client: Client, state: HostServerState, *, started: ContextCreated, stage: str
) -> ContextCompletionReport:
    logger.info(
        "[controlled-package] stage={} phase=begin context={}",
        stage,
        started.context_id,
    )
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            result = await _wait_for_shell_terminal_context(state, started, client)
            logger.info(
                "[controlled-package] stage={} phase=end outcome={}",
                stage,
                result.execution_status.value,
            )
            return result
    except TimeoutError as error:
        logger.info("[controlled-package] stage={} phase=timeout", stage)
        snapshot = state.services.runtime.resident_state(
            _runtime_context_id(started.context_id)
        )
        raise AssertionError(
            "controlled package-manager run did not settle; "
            f"stage={stage!r} {describe_context_progress(snapshot)}"
        ) from error


async def _next_controlled_approval(
    client: Client, state: HostServerState, started: ContextCreated
) -> ChannelMessageView:
    subscription = state.services.runtime.subscribe(
        _runtime_context_id(started.context_id)
    )
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                messages = await client.channels.list_messages(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    kind=ChannelMessageDataKind.INTERACTION_REQUEST.value,
                )
                assert isinstance(messages, Success), messages
                for message in messages.unwrap().messages:
                    if (
                        isinstance(
                            message.data, AddressableChannelInteractionRequestData
                        )
                        and message.data.request.intent is InteractionIntent.APPROVAL
                        and message.data.lifecycle.state
                        is InteractionRequestLifecycleState.AWAITING_RESPONSE
                    ):
                        return message
                current = state.services.runtime.resident_state(
                    _runtime_context_id(started.context_id)
                )
                assert current.record.goal_outcome is None, describe_context_progress(
                    current
                )
                await subscription.receive()
    finally:
        await subscription.aclose()


async def _approve_original_package_calls(
    client: Client,
    state: HostServerState,
    started: ContextCreated,
    *,
    endpoints: dict[tuple[str, int], _AptRepository],
    operation: str,
    before_install: Callable[[], None],
) -> int:
    approved: set[tuple[str, int]] = set()
    answered: set[str] = set()
    epoch = state.services.runtime.resident_state(
        _runtime_context_id(started.context_id)
    ).record.permission_goal_epoch
    while True:
        card = await _next_controlled_approval(client, state, started)
        assert str(card.message_id) not in answered
        answered.add(str(card.message_id))
        data = card.data
        assert isinstance(data, AddressableChannelInteractionRequestData)
        assert isinstance(data.request, ApprovalRequest)
        assert data.request.goal_epoch == epoch
        requirements = tuple(
            item
            for permission in data.request.permissions
            for item in permission.requirements
        )
        assert requirements
        if all(
            isinstance(item.object, NetworkEndpointPermissionObject)
            for item in requirements
        ):
            targets = _approval_endpoints(card)
            assert targets <= endpoints.keys()
            assert targets.isdisjoint(approved)
            # No request reaches any endpoint before its own canonical answer.
            for endpoint, server in endpoints.items():
                if endpoint not in approved:
                    assert server.requests == [], (endpoint, server.requests)
            before_install()
            await _approve_request(
                client,
                started,
                card,
                idempotency_key=f"network:{card.message_id}",
                decision=ApprovalDecision.ALWAYS,
            )
            approved.update(targets)
            continue
        assert approved == endpoints.keys()
        assert all(server.requests for server in endpoints.values())
        _assert_shell_approval_request(card, operation=operation)
        before_install()
        invocations = _shell_invocation_count(state, started)
        snapshot = state.services.runtime.resident_state(
            _runtime_context_id(started.context_id)
        )
        assert snapshot.steps[-1].terminal is None
        assert snapshot.record.declarations.permissions.rules == ()
        # Repeating an answer is idempotent; the waiting call itself continues.
        for _ in range(2):
            await _respond_shell_approval(
                client,
                started,
                card,
                idempotency_key=f"install:{card.message_id}",
                decision=ApprovalDecision.APPROVE,
            )
        return invocations


def _controlled_apt_program(sources: str) -> ExecutePythonTurn:
    setup = _APT_SETUP_CODE.replace("__APT_SOURCES__", repr(sources))
    return execute_python_turn(
        "Update once and install through the original approved sudo call.",
        setup
        + """update_job = await session.spawn(["apt-get", *apt_options, "update"], timeout=20)
updated = await update_job.get()
assert updated["exit_code"] == 0, updated
sudo_arguments = {
    "command": ["apt-get", *apt_options, "-o", f"DPkg::Options::=--root={apt_root}", "install", "-y", "perdura-apt-proof"],
    "justification": "Install the exact controlled apt package in the Task sandbox.",
    "env": {"DEBIAN_FRONTEND": "noninteractive"}, "timeout": 30,
}
elevated = await shell.sudo(**sudo_arguments)
installed = await elevated.get()
assert installed["exit_code"] == 0, installed
verification_job = await session.spawn(["bash", "-c", 'id -u; exec "$1"', "apt-verification", f"{apt_root}/usr/bin/perdura-apt-proof"])
verification = await verification_job.get()
lines = verification["stdout"].splitlines()
observation_report = {"install_exit": installed["exit_code"], "ordinary_uid": lines[0], "proof": lines[1]}
await session.close()
"""
        + written_report_return("observation_report"),
    )


def _controlled_brew_program() -> ExecutePythonTurn:
    setup = _BREW_SETUP_CODE
    return execute_python_turn(
        "Fetch once and install through the original approved external call.",
        setup
        + """fetch_job = await session.spawn(["bash", "-c", '\"$1\" fetch --force-bottle \"$2\" && \"$1\" --cache --force-bottle \"$2\"', "brew-fetch", brew, formula], env=brew_env, timeout=30)
fetched = await fetch_job.get()
assert fetched["exit_code"] == 0, fetched
bottle_path = fetched["stdout"].splitlines()[-1]
installed_job = await shell.external(command=[brew, "install", "--formula", bottle_path], justification="Install this verified local bottle with Homebrew's own sandbox.", env=brew_env, timeout=30)
installed = await installed_job.get()
assert installed["exit_code"] == 0, installed
verification_job = await session.spawn(["bash", "-c", 'id -u; exec "$1"', "brew-verification", f"{brew_prefix}/bin/perdura-brew-proof"])
verification = await verification_job.get()
lines = verification["stdout"].splitlines()
observation_report = {"install_exit": installed["exit_code"], "ordinary_uid": lines[0], "proof": lines[1]}
await session.close()
"""
        + written_report_return("observation_report"),
    )


def _require_ordinary_credential_traversal(root: Path) -> None:
    """Make the gate-owned fixture ancestry traversable before sandbox startup."""

    for fixture_root in (root.parent.parent, root.parent, root):
        fixture_root.chmod(fixture_root.stat().st_mode | 0o111)
        if fixture_root.stat().st_mode & 0o111 != 0o111:
            raise AssertionError(
                "controlled package fixture root must be traversable by ordinary "
                f"credential; path={fixture_root} mode={fixture_root.stat().st_mode:o}"
            )


@pytest.mark.platform_package_manager
@pytest.mark.skipif(
    shutil.which("apt-get") is None,
    reason="the controlled apt traversal requires a host apt-get executable",
)
@pytest.mark.anyio
@pytest.mark.environment_install
async def test_controlled_apt_uses_endpoint_grants_and_sessionless_sudo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logger.info("[controlled-package] stage=apt-fixture phase=begin")
    _require_ordinary_credential_traversal(tmp_path)
    repository_root = tmp_path / "controlled-apt-repository"
    repository_root.mkdir()
    _build_apt_repository(repository_root)
    redirected = _AptRepository(repository_root)
    await redirected.start()
    primary = _AptRepository(repository_root, redirect_port=redirected.port)
    secondary = _AptRepository(repository_root)
    await primary.start()
    await secondary.start()
    host_install = Path("/usr/bin/perdura-apt-proof")
    assert not host_install.exists()
    sources = (
        f"deb [trusted=yes] http://{primary.host}:{primary.port}/ ./\n"
        f"deb [trusted=yes] http://{secondary.host}:{secondary.port}/ ./\n"
    )
    store_root = tmp_path / "controlled-apt-instance"
    request = ContextCreateRequest(
        goal="install from controlled apt endpoints",
        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=[]),
    )
    logger.info("[controlled-package] stage=apt-fixture phase=end")
    try:
        async with scripted_inference(
            store_root,
            monkeypatch,
            (
                _controlled_apt_program(sources),
                execute_python_turn(
                    "Return the completed installation after reading approval notifications.",
                    written_report_return("observation_report"),
                ),
            ),
        ):
            app = create_test_http_app(store_root)
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    configured = await dashboard.patch(
                        "/ui-api/v1/settings/instance",
                        headers={"Idempotency-Key": "apt-network-off"},
                        json={
                            "execution": {"network": False, "approval": "on-request"}
                        },
                    )
                    assert configured.status_code == 200, configured.text
                async with Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client:
                    created = await client.contexts.create(
                        request, idempotency_key=IdempotencyKey("run:controlled-apt")
                    )
                    assert isinstance(created, Success), created
                    started = created.unwrap()

                    def before_install() -> None:
                        assert not host_install.exists()
                        # The controlled package is not installed until sudo is approved.
                        assert not any(
                            path.name == "perdura-apt-proof"
                            for path in store_root.glob(
                                "**/apt-root/usr/bin/perdura-apt-proof"
                            )
                        )

                    count = await _approve_original_package_calls(
                        client,
                        state,
                        started,
                        endpoints={
                            (server.host, server.port): server
                            for server in (primary, secondary, redirected)
                        },
                        operation="sudo",
                        before_install=before_install,
                    )
                    run = await _wait_for_package_terminal(
                        client, state, started=started, stage="apt-install-visible"
                    )
                    assert _shell_invocation_count(state, started) == count + 2
                    assert await read_written_json_object(
                        store_root,
                        _runtime_context_id(run.context_id),
                        context="controlled apt install report",
                    ) == {
                        "install_exit": 0,
                        "ordinary_uid": "1000",
                        "proof": "installed",
                    }
    except Exception:
        for directory in (
            store_root,
            *store_root.glob("contexts/*"),
            *store_root.glob("contexts/*/workspace"),
            *store_root.glob("contexts/*/shared"),
            *store_root.glob("contexts/*/runs/*/private"),
        ):
            if directory.is_dir():
                metadata = directory.stat()
                logger.info(
                    "[controlled-package] path={} mode={:o} uid={} gid={}",
                    directory,
                    metadata.st_mode,
                    metadata.st_uid,
                    metadata.st_gid,
                )
        raise
    finally:
        await primary.stop()
        await secondary.stop()
        await redirected.stop()

    assert run.execution_error is None, run.error
    assert not host_install.exists()
    assert primary.requests
    assert secondary.requests
    assert redirected.requests


@pytest.mark.platform_package_manager
@pytest.mark.anyio
@pytest.mark.environment_install
async def test_controlled_brew_uses_endpoint_grants_and_explicit_external_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logger.info("[controlled-package] stage=brew-fixture phase=begin")
    repository_root = tmp_path / "controlled-brew-repository"
    repository_root.mkdir()
    primary_name = "brew-primary.perdura.test"
    redirected_name = "brew-redirect.perdura.test"
    redirected = _AptRepository(repository_root, bind_host="127.0.0.1")
    await redirected.start()
    primary = _AptRepository(
        repository_root,
        redirect_port=redirected.port,
        redirect_suffix=".bottle.tar.gz",
        bind_host="127.0.0.1",
        redirect_host=redirected_name,
    )
    await primary.start()
    fixture_prefix = tmp_path / "controlled-brew-prefix"
    bottle_name, bottle_digest = await _build_brew_fixture(
        fixture_prefix,
        repository_root,
        bottle_root_url=f"http://{primary_name}:{primary.port}",
    )
    logger.info("[controlled-package] stage=brew-fixture phase=end")
    assert (
        bottle_digest
        == hashlib.sha256((repository_root / bottle_name).read_bytes()).hexdigest()
    )
    assert not (fixture_prefix / "Cellar" / "perdura-brew-proof").exists()
    assert not (fixture_prefix / "bin" / "perdura-brew-proof").exists()

    def controlled_routes(*, activation: RunActivation) -> TaskSessionNetworkRoutes:
        del activation
        return TaskSessionNetworkRoutes(
            controlled=(
                TaskSessionControlledEgressRoute(
                    task_destination=NetworkDestinationRequirement(
                        host=primary_name, port=primary.port
                    ),
                    host_source=NetworkDestinationRequirement(
                        host="127.0.0.1", port=primary.port
                    ),
                ),
                TaskSessionControlledEgressRoute(
                    task_destination=NetworkDestinationRequirement(
                        host=redirected_name, port=redirected.port
                    ),
                    host_source=NetworkDestinationRequirement(
                        host="127.0.0.1", port=redirected.port
                    ),
                ),
            )
        )

    host_brew = Path("/opt/homebrew/bin/brew")
    host_brew_before = host_brew.stat()
    host_brew_digest = hashlib.sha256(host_brew.read_bytes()).hexdigest()
    store_root = tmp_path / "controlled-brew-instance"
    request = ContextCreateRequest(
        args={"controlled-brew": str(fixture_prefix)},
        goal="install from controlled Homebrew endpoints",
        spec=ContextCreateSpec(
            model_id="fake-model", mcp_servers=[], folder=str(fixture_prefix)
        ),
    )
    try:
        async with scripted_inference(
            store_root,
            monkeypatch,
            (
                _controlled_brew_program(),
                execute_python_turn(
                    "Return the completed installation after reading approval notifications.",
                    written_report_return("observation_report"),
                ),
            ),
        ):
            app = create_test_http_app(
                store_root, task_session_network_route_resolver=controlled_routes
            )
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    configured = await dashboard.patch(
                        "/ui-api/v1/settings/instance",
                        headers={"Idempotency-Key": "brew-network-off"},
                        json={
                            "execution": {"network": False, "approval": "on-request"}
                        },
                    )
                    assert configured.status_code == 200, configured.text
                async with Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client:
                    created = await client.contexts.create(
                        request, idempotency_key=IdempotencyKey("run:controlled-brew")
                    )
                    assert isinstance(created, Success), created
                    started = created.unwrap()

                    def before_install() -> None:
                        assert not (
                            fixture_prefix / "bin" / "perdura-brew-proof"
                        ).exists()
                        assert not (
                            fixture_prefix / "Cellar" / "perdura-brew-proof"
                        ).exists()

                    count = await _approve_original_package_calls(
                        client,
                        state,
                        started,
                        endpoints={
                            (primary_name, primary.port): primary,
                            (redirected_name, redirected.port): redirected,
                        },
                        operation="external",
                        before_install=before_install,
                    )
                    (downloaded_bottle,) = tuple(
                        path
                        for path in (fixture_prefix / "cache").rglob("*")
                        if path.is_file() and path.name.endswith(bottle_name)
                    )
                    assert (
                        downloaded_bottle.is_absolute()
                        and downloaded_bottle.is_relative_to(fixture_prefix / "cache")
                    )
                    assert (
                        hashlib.sha256(downloaded_bottle.read_bytes()).hexdigest()
                        == bottle_digest
                    )
                    run = await _wait_for_package_terminal(
                        client, state, started=started, stage="brew-install-visible"
                    )
                    assert _shell_invocation_count(state, started) == count + 2
                    output = await read_written_json_object(
                        store_root,
                        _runtime_context_id(run.context_id),
                        context="controlled brew install report",
                    )
    finally:
        await primary.stop()
        await redirected.stop()

    assert run.execution_error is None, run.error
    assert output["install_exit"] == 0
    assert output["ordinary_uid"] == str(os.getuid())
    assert (
        fixture_prefix / "Cellar" / "perdura-brew-proof" / "1.0"
    ).stat().st_uid == os.getuid()
    assert output["proof"] == "installed"
    host_brew_after = host_brew.stat()
    assert host_brew_after.st_size == host_brew_before.st_size
    assert host_brew_after.st_mtime_ns == host_brew_before.st_mtime_ns
    assert hashlib.sha256(host_brew.read_bytes()).hexdigest() == host_brew_digest
    assert primary.requests
    assert redirected.requests


# Seatbelt has no Task network namespace; a session's HTTP leaves through the
# Host's egress proxy on a loopback port, which network off must still reach.
_NETWORK_OFF_PROXY_APPLIES = (
    platform.system() == "Darwin"
    and shutil.which("sandbox-exec") is not None
    and shutil.which("curl") is not None
)

_NETWORK_OFF_REQUEST_PROGRAM = execute_python_turn(
    "Fetch the routed endpoint and try one direct connection.",
    """session = await shell.new_session()
routed_job = await session.spawn(
    ["curl", "--fail", "--silent", "--show-error", me.context.args["routed"]],
    timeout=None,
)
routed = await routed_job.get()
direct_job = await session.spawn(
    ["curl", "--verbose", "--silent", "--show-error", "--noproxy", "*", me.context.args["direct"]],
    timeout=None,
)
try:
    direct_result = await direct_job.get()
    direct = {"raised": None, "exit_code": direct_result["exit_code"]}
except OperationFailed as exc:
    direct = {
        "raised": type(exc).__name__,
        "exit_code": exc.exit_code,
        "denied_path": exc.denied_path,
        "permission_refusals": len(exc.permission_refusals),
    }
await session.close()
observation_report = {
    "routed_exit": routed["exit_code"],
    "routed_stdout": routed["stdout"],
    "direct": direct,
}
"""
    + written_report_return("observation_report"),
)


@pytest.mark.skipif(
    not _NETWORK_OFF_PROXY_APPLIES,
    reason="the loopback HTTP egress proxy is the Seatbelt Shell's route out",
)
@pytest.mark.anyio
async def test_network_off_asks_for_an_endpoint_through_the_egress_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With Network off a Shell request reaches only the egress proxy.

    The proxy raises the endpoint's approval, the approved request succeeds,
    and a direct connection to the same server is refused by the boundary as a
    socket refusal without asking anyone.
    """

    repository_root = tmp_path / "network-off-origin"
    repository_root.mkdir()
    (repository_root / "proof").write_text("reached", encoding="utf-8")
    origin = _AptRepository(repository_root, bind_host="127.0.0.1")
    await origin.start()
    routed_name = "network-off-origin.perdura.test"

    def controlled_routes(*, activation: RunActivation) -> TaskSessionNetworkRoutes:
        del activation
        return TaskSessionNetworkRoutes(
            controlled=(
                TaskSessionControlledEgressRoute(
                    task_destination=NetworkDestinationRequirement(
                        host=routed_name, port=origin.port
                    ),
                    host_source=NetworkDestinationRequirement(
                        host="127.0.0.1", port=origin.port
                    ),
                ),
            )
        )

    store_root = tmp_path / "network-off-instance"
    request = ContextCreateRequest(
        args={
            "routed": f"http://{routed_name}:{origin.port}/proof",
            "direct": f"http://127.0.0.1:{origin.port}/proof",
        },
        goal="fetch an endpoint with network off",
        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=[]),
    )
    try:
        async with scripted_inference(
            store_root,
            monkeypatch,
            (
                _NETWORK_OFF_REQUEST_PROGRAM,
                execute_python_turn(
                    "Return the report after reading the approval notification.",
                    written_report_return("observation_report"),
                ),
            ),
        ):
            app = create_test_http_app(
                store_root, task_session_network_route_resolver=controlled_routes
            )
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard:
                    configured = await dashboard.patch(
                        "/ui-api/v1/settings/instance",
                        headers={"Idempotency-Key": "network-off-proxy"},
                        json={
                            "execution": {"network": False, "approval": "on-request"}
                        },
                    )
                    assert configured.status_code == 200, configured.text
                async with Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client:
                    created = await client.contexts.create(
                        request, idempotency_key=IdempotencyKey("run:network-off")
                    )
                    assert isinstance(created, Success), created
                    started = created.unwrap()
                    card = await _next_controlled_approval(client, state, started)
                    assert _approval_endpoints(card) == {(routed_name, origin.port)}
                    assert origin.requests == []
                    await _approve_request(
                        client,
                        started,
                        card,
                        idempotency_key=f"network:{card.message_id}",
                    )
                    run = await _wait_for_package_terminal(
                        client, state, started=started, stage="network-off-proxy"
                    )
                    # The refused direct connection asked no one.
                    interaction_requests = await client.channels.list_messages(
                        ContextId(started.context_id),
                        ChannelId(started.channel_id),
                        kind=ChannelMessageDataKind.INTERACTION_REQUEST.value,
                    )
                    assert isinstance(interaction_requests, Success)
                    output = await read_written_json_object(
                        store_root,
                        _runtime_context_id(run.context_id),
                        context="network-off proxy report",
                    )
    finally:
        await origin.stop()

    assert run.execution_error is None, run.error
    assert output["routed_exit"] == 0
    assert output["routed_stdout"] == "reached"
    assert output["direct"] == {
        "raised": "ShellBoundaryDenied",
        "exit_code": 7,
        "denied_path": None,
        "permission_refusals": 0,
    }
    assert origin.requests == ["/proof"]
    assert [
        message.message_id for message in interaction_requests.unwrap().messages
    ] == [card.message_id]
