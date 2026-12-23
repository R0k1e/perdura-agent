"""Lane-private harness for executing Agent programs against the public host.

Every helper here drives only public boundaries: the public HTTP app, the
generated Remote SDK client, and the Dashboard read API. The single test double
is the LLM provider HTTP endpoint, which is a true external edge; it is
`helpers.queued_inference`, shared with every other scripted-agent test rather
than reimplemented here.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.json import JsonObject
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.contracts.public.context_creation import (
    ContextCreateRequest as ServerContextCreateRequest,
)
from perdura.contracts.public.context_creation import (
    ContextCreateSpec as ServerContextCreateSpec,
)
from perdura.primitive.identities import ContextId, ModelId
from perdura.sdk import (
    Client,
    ContextCreated,
    IdempotencyKey,
)
from pydantic import TypeAdapter
from returns.result import Success

from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.execution_path import NoNativeEquivalent
from helpers.http_app import (
    open_test_http_client,
    read_test_context_state,
    read_test_context_steps,
    read_test_contextdir_file,
    test_operator_http,
)
from helpers.queued_inference import (
    NATIVE_REPORT_FILE_NAME,
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    ScriptedTurn,
    scripted_inference,
    step_report_file_name,
)

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


def owned_context_permissions() -> PermissionRulesDraft:
    """Add no rules; the sole resolver must prove every owned default."""
    return PermissionRulesDraft()


def network_endpoint_rule(
    *,
    instance_id: str,
    namespace: NetworkNamespace,
    host: str,
    port: int,
    level: PermissionLevel = PermissionLevel.READ_WRITE,
    lifetime: PermissionRuleLifetime = PermissionRuleLifetime.TASK,
) -> ObjectPermissionRuleDraft:
    """Name the actual allocated endpoint, without selector or Tool authority."""
    return ObjectPermissionRuleDraft(
        object=NetworkEndpointPermissionObject(
            instance_id=instance_id,
            namespace=namespace,
            host=host,
            port=port,
        ),
        level=level,
        lifetime=lifetime,
    )


async def patch_context_permission_rules(
    http: httpx.AsyncClient,
    context_id: str,
    permissions: PermissionRulesDraft,
    *,
    idempotency_key: str,
) -> None:
    path = f"/ui-api/v1/contexts/{context_id}/permissions"
    current = await http.get(path)
    assert current.status_code == 200, current.text
    revision = current.json()["revision"]
    updated = await http.patch(
        path,
        headers={"Idempotency-Key": idempotency_key},
        json={
            "expected_revision": revision,
            "permissions": permissions.model_dump(mode="json"),
        },
    )
    assert updated.status_code == 200, updated.text


async def allow_instance_leavings(
    http: httpx.AsyncClient,
    entries: Sequence[tuple[str, str]],
    *,
    idempotency_key: str,
) -> None:
    """Admit these sandbox leavings on the instance.

    A stored permission rule does not admit a leaving. Always-allow does.
    The patch replaces the instance always-allow list.
    """

    response = await http.patch(
        "/ui-api/v1/settings/instance",
        headers={"Idempotency-Key": idempotency_key},
        json={
            "execution": {
                "always_allow": [
                    {"kind": kind, "target": target} for kind, target in entries
                ]
            }
        },
    )
    assert response.status_code == 200, response.text


async def create_agent_context(
    client: Client,
    task: str,
    *,
    sandbox: SandboxMode | None = None,
    approval: ApprovalPolicy | None = None,
    permissions: PermissionRulesDraft | None = None,
    inference: QueuedInferenceServer | None = None,
    configure_created: Callable[[ContextCreated], Awaitable[None]] | None = None,
    idempotency_key: str | None = None,
    operator: httpx.AsyncClient | None = None,
) -> ContextCreated:
    """Create publicly, then finish actual-target setup before the first code.

    ``sandbox`` and ``approval`` apply only to this run. Absent, the instance
    setting stands. An empty permission draft is omitted. A non-empty draft is
    installed with the dashboard patch after create. That patch stores those
    object rules. An account or counterpart rule authorizes that object. A
    rule that names a sandbox leaving does not admit the leaving.
    """
    needs_setup = configure_created is not None or bool(
        permissions is not None and permissions.rules
    )
    if needs_setup:
        if inference is None:
            raise ValueError(
                "Permission-rule or actual-target setup requires the existing inference gate"
            )
        inference.hold_first_response()
    try:
        spec = ServerContextCreateSpec(
            model_id=ModelId(SCRIPTED_MODEL_ID),
            mcp_servers=(),
            sandbox=sandbox,
            approval=approval,
        )
        created = await client.contexts.create(
            ServerContextCreateRequest(instructions=task, spec=spec),
            idempotency_key=IdempotencyKey(idempotency_key or f"run:{task}"),
        )
        assert isinstance(created, Success), created
        result = created.unwrap()
        rules = () if permissions is None else permissions.rules
        if rules:
            dashboard = operator if operator is not None else test_operator_http.get()
            if dashboard is None:
                raise AssertionError(
                    "A permission-rule draft is installed with the dashboard "
                    "patch, which needs open_test_http_client or operator="
                )
            await patch_context_permission_rules(
                dashboard,
                result.context_id,
                permissions,
                idempotency_key=f"permissions:{idempotency_key or task}",
            )
        if configure_created is not None:
            await configure_created(result)
        return result
    finally:
        if needs_setup and inference is not None:
            inference.release_first_response()


async def execute_agent_program(
    client: Client,
    task: str,
    *,
    sandbox: SandboxMode | None = None,
    approval: ApprovalPolicy | None = None,
    permissions: PermissionRulesDraft | None = None,
    inference: QueuedInferenceServer | None = None,
    configure_created: Callable[[ContextCreated], Awaitable[None]] | None = None,
    operator: httpx.AsyncClient | None = None,
) -> RunOutcome:
    """Create one Context and read how its work ended.

    ``sandbox`` is this run's filesystem boundary. full-access does not select
    non-interactive and does not install an all-object grant.
    """
    created = await create_agent_context(
        client,
        task,
        sandbox=sandbox,
        approval=approval,
        permissions=permissions,
        inference=inference,
        configure_created=configure_created,
        operator=operator,
    )
    report = (await wait_for_context_completion(client, created.context_id)).unwrap()
    if report.status is RunOutcomeStatus.FAILED or report.state.record.paused:
        raise AssertionError(
            f"execute_agent_program: task={task!r} Context work failed; context_id={report.context_id} "
            f"status={report.status.value} origin={report.failure_origin} "
            f"error={report.error!r}"
        )
    return report


@asynccontextmanager
async def scripted_agent_host(
    *,
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: Sequence[ScriptedTurn],
    configure_dashboard: Callable[[httpx.AsyncClient], Awaitable[None]] | None = None,
    sandbox: SandboxMode | None = None,
) -> AsyncIterator[tuple[Client, QueuedInferenceServer]]:
    """Open a real host wired to a scripted local provider endpoint."""
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(
            store_root,
            configure_dashboard=configure_dashboard,
            sandbox=sandbox,
        ) as client:
            yield client, inference


async def tool_call_outcomes(
    store_root: Path,
    result: RunOutcome,
) -> frozenset[tuple[str, str | None]]:
    """Project durable (tool name, status) pairs recorded by one Context."""
    steps = await read_test_context_steps(store_root, ContextId(result.context_id))
    return frozenset(
        (tool.name, tool.outcome) for step in steps for tool in step.tool_calls
    )


_OBSERVATIONS: dict[Path, dict[str, JsonObject]] = {}


async def observed_once(
    scratch_root: Path,
    key: str,
    produce: Callable[[Path], Awaitable[JsonObject]],
) -> JsonObject:
    """Share one completed public observation within its scratch-root/key scope.

    Several assertions of the same scenario read different parts of the same
    Agent run. Each of them owns its own test node, so the run itself is
    produced once successfully per scratch root and the resulting plain public
    data is shared. The value does not depend on which node observes it first,
    so test order stays irrelevant.

    An observation names paths inside `scratch_root`, so it lives exactly as
    long as that root: `discard_observations` forgets it when the root is
    removed. A worker that leaves a module and comes back gets a new root and
    runs the Agent program again rather than reading a deleted tree.

    Each producer attempt receives a fresh directory under that root. Failure
    or cancellation propagates to its caller without publishing an observation;
    a later caller starts independently. Attempt directories remain owned by
    the enclosing scratch root, including failed attempts retained for diagnosis.
    """
    observations = _OBSERVATIONS.setdefault(scratch_root, {})
    cached = observations.get(key)
    if cached is not None:
        return cached
    attempt_root = Path(tempfile.mkdtemp(prefix="o-", dir=scratch_root))
    observation = await produce(attempt_root)
    observations[key] = observation
    return observation


def discard_observations(scratch_root: Path) -> None:
    """Forget every observation made under a scratch root that is going away."""
    _OBSERVATIONS.pop(scratch_root, None)


def json_object(value: object, *, context: str) -> JsonObject:
    """Narrow one Agent-visible Run output to a JSON object."""
    if not isinstance(value, dict):
        raise AssertionError(
            f"{context}: expected a JSON object from the Agent program, "
            f"got {type(value).__name__}: {value!r}"
        )
    return _JSON_OBJECT_ADAPTER.validate_python(value)


async def read_written_json_object(
    store_root: Path,
    context_id: ContextId,
    *,
    context: str,
    step_index: int | None = None,
) -> JsonObject:
    """Read a live CodeRun report or an explicitly named retained Step report."""
    name = NATIVE_REPORT_FILE_NAME
    report = "the latest CodeRun"
    if step_index is not None:
        state = await read_test_context_state(store_root, context_id)
        if not any(int(step.seq) == step_index for step in state.steps):
            raise NoNativeEquivalent(
                f"The report of Step {step_index}",
                instead="only the latest CodeRun report is kept; read it without a number",
            )
        name = step_report_file_name(step_index)
        report = f"retained Step {step_index}"
    try:
        content = await read_test_contextdir_file(store_root, context_id, name)
    except httpx.HTTPStatusError as error:
        try:
            state = await read_test_context_state(store_root, context_id)
        except LookupError:
            how = "its CodeRuns are not readable here"
        else:
            how = (
                "; ".join(
                    f"a CodeRun ended {ended.outcome.value}: {ended.traceback}"
                    for ended in state.code_runs.settled
                )
                or "no CodeRun ended"
            )
        raise AssertionError(
            f"{context}: {report} "
            f"wrote no report file {name!r}; {how}; "
            f"status={error.response.status_code} response={error.response.text}"
        ) from error
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as error:
        raise AssertionError(
            f"{context}: report file {name!r} is not JSON: {content!r}"
        ) from error
    return json_object(payload, context=context)


def json_field(payload: JsonObject, key: str, *, context: str) -> JsonObject:
    """Read one nested JSON object out of an Agent-visible Run output."""
    return json_object(payload.get(key), context=f"{context}.{key}")


__all__ = [
    "create_agent_context",
    "discard_observations",
    "execute_agent_program",
    "json_field",
    "json_object",
    "network_endpoint_rule",
    "observed_once",
    "owned_context_permissions",
    "patch_context_permission_rules",
    "read_written_json_object",
    "scripted_agent_host",
    "tool_call_outcomes",
]
