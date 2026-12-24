"""A tool name an MCP session does not have is refused where it is called.

The server here is a real stdio MCP server that writes down every request it
receives, so "the call was not sent" is read from the server's own record
rather than inferred. Each scenario is a real Agent run whose code catches what
``server.call`` raised and returns it, so what is asserted is what the Agent's
code was given.

How the rows a Handle holds judge a name -- never fetched, fetched by
``list()``, fetched at eager activation, or fetched before the server gained a
tool -- is decided by the Handle and held by the MCP driver's unit tests. This
file keeps one session that refuses a name and never sends it, and the
catalog reads a session's owner may make under each declared permission.
"""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import NamedTuple

import anyio
import httpx
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.grounded_work_prelude import CLOSE_GROUNDED_WORK_PROGRAM, grounded_programs
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_state,
    read_test_context_step_detail,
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
from helpers.tool_sandbox_lane_support import (
    json_object,
    patch_context_permission_rules,
    read_written_json_object,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_stdio_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    RuntimeResourcePermissionObject,
)
from perdura.abi.plugin.runtime_settings import MCPServerConfig as NativeMCPServerConfig
from perdura.api.http.deps import HostServerState
from perdura.contracts.dashboard.code_runs import DashboardCodeRunDetailView
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    AddressableChannelInteractionRequestData,
    ChannelId,
    Client,
    ConfirmationResponse,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
    InteractionRequestLifecycleState,
    OwnerScopeKind,
    PermissionLevel,
)
from perdura.sdk import ContextId as SDKContextIdentity
from perdura.sdk._generated.models import MCPServerConfig, McpTransport
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.mcp")

_RECORDING_SERVER = (
    Path(__file__).resolve().parents[2] / "fixtures" / "recording_mcp_server.py"
)
_SERVER_NAME = "recording"
_MISSPELLED = "ecoh"
_ECHOED = "hello"

# What the Agent's code keeps of one call: the exception it caught at call(),
# or -- when call() returned a Handle -- what get() then did.
_ATTEMPT = """
async def attempt(server, tool, *args, **arguments):
    try:
        handle = await server.call(tool, *args, **arguments).handle()
    except Exception as exc:
        return {"refused_at_call": True, "is_type_error": type(exc) is TypeError}
    try:
        blocks = await handle
    except Exception as exc:
        return {"refused_at_call": False, "get_raised": type(exc).__name__}
    return {"refused_at_call": False, "blocks": blocks}
"""

_RETURN_REPORT = execute_python_turn(
    "Returning what the calls did.", written_report_return("report")
)


def _refusal(tool: str, *, listed: list[str], nearest: list[str]) -> JsonObject:
    del tool, listed, nearest
    return {"refused_at_call": True, "is_type_error": True}


_ECHO_RESULT: JsonObject = {
    "refused_at_call": False,
    "blocks": {"content": [{"type": "text", "text": _ECHOED}]},
}


class _Observed(NamedTuple):
    """One run, and what its MCP server and its Job recorded of it."""

    report: JsonObject
    listings: int
    called: list[str]
    call_operation_tools: set[str]
    step_details: tuple[DashboardCodeRunDetailView, ...]


def _call_operation_tool(arguments: JsonObject) -> str:
    """The tool one recorded ``mcp.call`` Operation names.

    Both the request that starts a call and the Operation that settles it are
    recorded under ``mcp.call``; each names its tool.
    """

    identity = arguments.get("identity")
    if isinstance(identity, dict):
        return str(identity["tool_name"])
    return str(arguments["tool"])


class _Scenario(NamedTuple):
    """One Run: its programs and public request identity."""

    programs: Sequence[ExecutePythonTurn]
    key: str


def _server_declaration(requests_path: Path) -> MCPServerConfig:
    return MCPServerConfig(
        name=_SERVER_NAME,
        transport=McpTransport.STDIO,
        command=sys.executable,
        args=[str(_RECORDING_SERVER), str(requests_path)],
    )


@asynccontextmanager
async def _mcp_host(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: Sequence[ExecutePythonTurn],
) -> AsyncIterator[
    tuple[Client, httpx.AsyncClient, QueuedInferenceServer, HostServerState]
]:
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        AsyncExitStack() as resources,
    ):
        app = create_test_http_app(store_root)
        await resources.enter_async_context(app.router.lifespan_context(app))
        transport = httpx.ASGITransport(app=app)
        token = http_app_token(app)
        client = await resources.enter_async_context(
            Client.connect("http://perdura.test", transport=transport, token=token)
        )
        operator = await resources.enter_async_context(
            httpx.AsyncClient(
                base_url="http://perdura.test",
                transport=transport,
                headers={"Authorization": f"Bearer {token}"},
            )
        )
        yield client, operator, inference, host_server_state(app)


async def _create_mcp_context(
    client: Client,
    operator: httpx.AsyncClient,
    inference: QueuedInferenceServer,
    declaration: MCPServerConfig,
    key: str,
) -> tuple[ContextCreated, ObjectPermissionRuleDraft]:
    endpoint = prepare_mcp_stdio_endpoint(
        NativeMCPServerConfig.model_validate(declaration.model_dump(mode="json"))
    )
    inference.hold_first_response()
    try:
        created = (
            await client.contexts.create(
                ContextCreateRequest(
                    instructions="call tools on the configured MCP server",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID, mcp_servers=[declaration]
                    ),
                ),
                idempotency_key=IdempotencyKey(key),
            )
        ).unwrap()
        rule = ObjectPermissionRuleDraft(
            object=McpServerPermissionObject(
                instance_id=str(LOCAL_INSTANCE_ID),
                owner=IMProfileOwner(
                    scope=OwnerScopeKind.CONTEXT, owner_id=str(created.context_id)
                ),
                name=_SERVER_NAME,
                endpoint_identity=endpoint,
            ),
            level=PermissionLevel.READ_WRITE,
            lifetime=PermissionRuleLifetime.TASK,
        )
        await patch_context_permission_rules(
            operator,
            str(created.context_id),
            PermissionRulesDraft(rules=[rule]),
            idempotency_key=f"{key}:authority",
        )
        return created, rule
    finally:
        inference.release_first_response()


async def _observe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenarios: Sequence[_Scenario],
) -> tuple[_Observed, ...]:
    """Observe each scenario on its own Host and prepared server declaration."""

    observed: list[_Observed] = []
    for index, scenario in enumerate(scenarios):
        store_root = tmp_path / f"instance-{index}"
        responses = (*scenario.programs, _RETURN_REPORT)
        async with _mcp_host(store_root, monkeypatch, responses) as (
            client,
            operator,
            inference,
            _state,
        ):
            requests_path = tmp_path / f"requests-{len(observed)}.jsonl"
            requests_path.write_text("", encoding="utf-8")
            declaration = _server_declaration(requests_path)
            created, _rule = await _create_mcp_context(
                client, operator, inference, declaration, scenario.key
            )
            result = await wait_for_store_completion(
                store_root, SDKContextIdentity(created.context_id)
            )
            assert isinstance(result, Success), result
            run = result.unwrap()
            assert run.status is RunOutcomeStatus.RETURNED, run
            state = await read_test_context_state(store_root, ContextId(run.context_id))
            requests = [
                json.loads(line)
                for line in requests_path.read_text(encoding="utf-8").splitlines()
            ]
            steps = await read_test_context_steps(store_root, ContextId(run.context_id))
            step_details = tuple(
                [
                    await read_test_context_step_detail(
                        store_root, ContextId(run.context_id), step.step_id
                    )
                    for step in steps
                ]
            )
            observed.append(
                _Observed(
                    step_details=step_details,
                    report=await read_written_json_object(
                        store_root,
                        ContextId(run.context_id),
                        context="MCP unknown tool name run output",
                    ),
                    listings=sum(
                        1 for request in requests if request["request"] == "list"
                    ),
                    called=[
                        str(request["name"])
                        for request in requests
                        if request["request"] == "call"
                    ],
                    call_operation_tools={
                        _call_operation_tool(
                            json_object(
                                operation.request.arguments,
                                context="mcp.call request",
                            )
                        )
                        for operation in state.operations.operations
                        if str(operation.request.name) == "mcp.call"
                    },
                )
            )
    return tuple(observed)


@pytest.mark.anyio
async def test_a_misspelled_tool_name_is_refused_at_the_call_and_never_sent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session opened with ``mcp.connect`` holds no rows until it is asked;
    the refused name is never sent, and uncaught it fails its CodeRun with the
    TypeError."""

    uncaught_step = 1
    (observed,) = await _observe(
        tmp_path,
        monkeypatch,
        (
            _Scenario(
                programs=(
                    execute_python_turn(
                        "Calling a misspelled tool, then the tool that exists.",
                        f"""{_ATTEMPT}
server = await mcp.connect({_SERVER_NAME!r})
report = {{
    "misspelled": await attempt(server, {_MISSPELLED!r}, message={_ECHOED!r}),
    "correct": await attempt(server, "echo", {_ECHOED!r}),
}}""",
                    ),
                    execute_python_turn(
                        "Calling a misspelled tool without catching the refusal.",
                        f"""await server.call({_MISSPELLED!r}, message={_ECHOED!r})""",
                    ),
                ),
                key="run:mcp-unknown-tool-name",
            ),
        ),
    )

    assert observed.report["misspelled"] == _refusal(
        _MISSPELLED, listed=["echo", "reveal"], nearest=["echo"]
    )
    # The rows the refusal fetched are the ones the next call binds against:
    # its positional argument is the tool's first parameter.
    assert observed.report["correct"] == _ECHO_RESULT
    assert observed.called == ["echo"], "the refused name was never sent"
    assert observed.call_operation_tools == {"echo"}
    # Each refused call asks the server for one fresh listing.
    assert observed.listings == 2
    uncaught = observed.step_details[uncaught_step]
    assert uncaught.code_run.status == "failed"
    assert uncaught.error is not None
    assert uncaught.error.exception_type == "TypeError"


_CATALOG_START = execute_python_turn(
    "Acquire the server and stop at a real operator checkpoint.",
    f"""server = await mcp.connect({_SERVER_NAME!r})
async def read_catalog(candidate):
    try:
        return {{"allowed": True, "names": [row["name"] for row in await candidate.list()]}}
    except Exception as exc:
        cause = exc.__cause__ or exc
        error = getattr(cause, "error", None)
        return {{"allowed": False, "kind": type(cause).__name__,
            "category": error.category.value if error is not None else None,
            "code": error.code if error is not None else None,
            "requirements": error.details.get("requirements") if error is not None else None}}
async def operator_checkpoint():
    pending = me.dashboard.request_confirmation(
        question="Continue the MCP scenario?", body="Update access before the next operation.")
    return pending
unknown = type(server)(server_name=server.server_name, session_id="never-acquired")
report = {{"before": await read_catalog(server), "unknown": await read_catalog(unknown)}}
checkpoint = await operator_checkpoint()
None""",
)
_CATALOG_DENIED = execute_python_turn(
    "Observe current server NONE without closing the held session.",
    """await checkpoint
report["blocked_catalog"] = await read_catalog(server)
checkpoint = await operator_checkpoint()
None""",
)
_CLOSE_DENIED = execute_python_turn(
    "Read the restored catalog and observe current session NONE.",
    """await checkpoint
report["restored_catalog"] = await read_catalog(server)
try:
    await server.close()
    report["blocked_close"] = {"allowed": True}
except Exception as exc:
    cause = exc.__cause__ or exc
    error = getattr(cause, "error", None)
    report["blocked_close"] = {"allowed": False, "kind": type(cause).__name__,
        "category": error.category.value if error is not None else None,
        "code": error.code if error is not None else None,
        "requirements": error.details.get("requirements") if error is not None else None}
checkpoint = await operator_checkpoint()
None""",
)
_CLOSE_RESTORED = execute_python_turn(
    "Remove session NONE and close the actual held session.",
    """await checkpoint
report["after_close_refusal"] = await read_catalog(server)
retained = type(server)(server_name=server.server_name, session_id=server.session_id)
await server.close()
report["closed"] = True
report["retained"] = await read_catalog(retained)""",
)


async def _catalog_checkpoint(
    state: HostServerState, client: Client, created: ContextCreated
) -> tuple[str, str]:
    subscription = state.services.runtime.subscribe(ContextId(created.context_id))
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                snapshot = state.services.runtime.resident_state(
                    ContextId(created.context_id)
                )
                failures = [
                    settled
                    for settled in snapshot.code_runs.settled
                    if settled.outcome is not CodeRunOutcome.SUCCEEDED
                ]
                assert not failures, failures
                messages = (
                    await client.channels.list_messages(
                        SDKContextIdentity(created.context_id),
                        ChannelId(created.channel_id),
                        kind="interaction_request",
                    )
                ).unwrap()
                for message in messages.messages:
                    data = message.data
                    if (
                        isinstance(data, AddressableChannelInteractionRequestData)
                        and data.request.intent is InteractionIntent.CONFIRMATION
                        and data.lifecycle.state
                        is InteractionRequestLifecycleState.AWAITING_RESPONSE
                    ):
                        return str(message.channel), str(message.message_id)
                await subscription.receive()
    finally:
        await subscription.aclose()


async def _resume_catalog(
    client: Client, created: ContextCreated, checkpoint: tuple[str, str], key: str
) -> None:
    answered = await client.interactions.respond(
        SDKContextIdentity(created.context_id),
        InteractionReply(
            channel_id=checkpoint[0],
            reply_to_message_id=checkpoint[1],
            response=ConfirmationResponse(
                intent=InteractionIntent.CONFIRMATION, confirmed=True
            ),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(answered, Success), answered


@pytest.mark.anyio
async def test_owned_mcp_catalog_reads_use_the_registered_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    requests_path = tmp_path / "catalog-requests.jsonl"
    requests_path.write_text("", encoding="utf-8")
    programs = grounded_programs(
        _CATALOG_START,
        _CATALOG_DENIED,
        _CLOSE_DENIED,
        _CLOSE_RESTORED,
        CLOSE_GROUNDED_WORK_PROGRAM,
        _RETURN_REPORT,
    )
    async with _mcp_host(store_root, monkeypatch, programs) as (
        client,
        operator,
        inference,
        state,
    ):
        created, granted = await _create_mcp_context(
            client,
            operator,
            inference,
            _server_declaration(requests_path),
            "owned-mcp-catalog",
        )
        first = await _catalog_checkpoint(state, client, created)
        initial = await read_test_context_state(
            store_root, ContextId(created.context_id)
        )
        connections = [
            operation
            for operation in initial.operations.operations
            if str(operation.request.name) == "mcp.connect"
            and operation.result is not None
        ]
        (connection,) = connections
        assert connection.result is not None
        connected = json_object(
            connection.result.value, context="committed MCP connection"
        )
        session_id = connected["session_id"]
        assert isinstance(session_id, str)
        before_requests = [
            json.loads(line) for line in requests_path.read_text().splitlines()
        ]
        # A stored refusal of the server object itself now denies the server
        # (covered by the background-traffic revocation test); this scenario
        # keeps the server granted and varies only the held session's object.
        await patch_context_permission_rules(
            operator,
            str(created.context_id),
            PermissionRulesDraft(rules=[granted]),
            idempotency_key="mcp-catalog-unchanged",
        )
        await _resume_catalog(client, created, first, "mcp-catalog-blocked")
        second = await _catalog_checkpoint(state, client, created)
        assert (
            len([json.loads(line) for line in requests_path.read_text().splitlines()])
            == len(before_requests) + 1
        )
        session_none = ObjectPermissionRuleDraft(
            object=RuntimeResourcePermissionObject(
                instance_id=str(LOCAL_INSTANCE_ID),
                context_id=str(created.context_id),
                resource_kind="mcp_session",
                resource_identity=session_id,
            ),
            level=PermissionLevel.NONE,
            lifetime=PermissionRuleLifetime.TASK,
        )
        await patch_context_permission_rules(
            operator,
            str(created.context_id),
            PermissionRulesDraft(rules=[granted, session_none]),
            idempotency_key="mcp-session-none",
        )
        await _resume_catalog(client, created, second, "mcp-close-blocked")
        third = await _catalog_checkpoint(state, client, created)
        await patch_context_permission_rules(
            operator,
            str(created.context_id),
            PermissionRulesDraft(rules=[granted]),
            idempotency_key="mcp-session-restored",
        )
        await _resume_catalog(client, created, third, "mcp-close-restored")
        result = await wait_for_store_completion(
            store_root, SDKContextIdentity(created.context_id)
        )
        if not isinstance(result, Success):
            snapshot = await read_test_context_state(
                store_root, ContextId(created.context_id)
            )
            raise AssertionError(
                (
                    result,
                    [
                        (fact.phase.value, repr(fact.error))
                        for fact in inference_read_facts(snapshot)
                    ],
                    [
                        (
                            str(operation.request.name),
                            operation.phase.value,
                            repr(operation.error),
                        )
                        for operation in snapshot.operations.operations
                    ],
                    [repr(settled) for settled in snapshot.code_runs.settled],
                )
            )
        run = result.unwrap()
        assert run.status is RunOutcomeStatus.RETURNED, run
        report = await read_written_json_object(
            store_root,
            ContextId(created.context_id),
            context="MCP current object permissions",
        )
    assert report["before"] == {"allowed": True, "names": ["echo", "reveal"]}
    assert report["blocked_catalog"] == report["before"]
    assert report["restored_catalog"] == report["before"]
    assert report["blocked_close"] == {"allowed": True}
    assert report["after_close_refusal"]["allowed"] is False
    assert report["closed"] is True
    assert json_object(report["unknown"], context="unheld catalog")["allowed"] is False
    assert json_object(report["retained"], context="closed catalog")["allowed"] is False
    requests = [json.loads(line) for line in requests_path.read_text().splitlines()]
    assert not [request for request in requests if request["request"] == "call"]
