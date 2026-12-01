"""A Context-returned Handle completes through the production Host composition.

The child Context returns while its Context-owned web.search Operation is pending.
The parent reads that exact Handle result through the normal execution-owned
executor, after the child execution's runtime lease has been released.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.host_context_observation import (
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import configure_local_provider, execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.search_configuration import configured_search_context
from helpers.tool_sandbox_lane_support import (
    patch_context_permission_rules,
)
from perdura.abi.execution.python_value import HandleResultRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    SecretBindingPermissionObject,
    ServicePermissionObject,
)
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    runtime_environment_root,
)
from perdura.kernel.context.goal import ContextGoalReturned
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.run.models import RunRecord
from perdura.plugins.builtin.web.driver import WebClients
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk._generated.models import PermissionLevel
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.handles")

_QUERY = "native Context-owned Host integration"
_PARENT_PROGRAM = execute_python_turn(
    "Starting a child Context and reading its returned Handle.",
    """child = await agents.create(
    "Start one web search and return its Handle without waiting for the search.",
    returns=object,
)
await suspend()""",
)
_PARENT_READ_PROGRAM = execute_python_turn(
    "Reading the child Context result after its completion wakes the parent.",
    """search_handle = await child.result()
results = await search_handle.get()""",
)
_PARENT_RETURN_PROGRAM = execute_python_turn(
    "Returning the search results.",
    "return results",
)
_CHILD_START_SEARCH_PROGRAM = execute_python_turn(
    "Starting the asynchronous search while its backend is pending.",
    f"""search_handle = await web.search("{_QUERY}", num_results=1, timeout=60)""",
)
_CHILD_RETURN_HANDLE_PROGRAM = execute_python_turn(
    "Returning the asynchronous search Handle.",
    "return search_handle",
)


class _HeldSearchBackend:
    def __init__(self) -> None:
        self.requests: list[str] = []
        self.release = anyio.Event()
        self.entered = anyio.Event()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        self.entered.set()
        await self.release.wait()
        return httpx.Response(
            200,
            request=request,
            json={
                "results": [
                    {
                        "title": "Native result",
                        "url": "https://search.example/native-result",
                        "content": "Completed by the Context-owned operation.",
                    }
                ]
            },
        )


def _configure_held_search_backend(
    monkeypatch: pytest.MonkeyPatch, backend: _HeldSearchBackend
) -> None:
    def search_client(
        self: WebClients, egress: object, endpoint: str
    ) -> httpx.AsyncClient:
        del self, egress, endpoint
        return httpx.AsyncClient(transport=httpx.MockTransport(backend.handle))

    monkeypatch.setattr(
        builtin_plugin_module("tool-web", "driver").WebClients,
        "get_search",
        search_client,
    )


@pytest.mark.anyio
async def test_a_context_returned_pending_handle_completes_after_child_owner_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _HeldSearchBackend()
    _configure_held_search_backend(monkeypatch, backend)
    store_root = tmp_path / "instance"
    with GoalRoutedInferenceServer((OBSERVE_INPUT_PROGRAM,)) as inference:
        await configure_local_provider(
            store_root,
            inference.port,
            monkeypatch,
            provider="responses",
            api_key_env="GLOBAL_API_KEY",  # pragma: allowlist secret
            model_name="gpt-5.4",
        )
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                task = "return and read a child Context's pending search Handle"
                async with configured_search_context(
                    app,
                    inference,
                    provider=WebSearchProvider.TAVILY,
                    api_key="fixture-tavily-key",
                ) as authorize:
                    started_result = await client.contexts.create(
                        ContextCreateRequest(
                            goal=task,
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=(),
                            ),
                        ),
                        idempotency_key=IdempotencyKey(f"run:{task}"),
                    )
                    assert isinstance(started_result, Success), started_result
                    started = started_result.unwrap()
                    await authorize(started)
                    configured = await state.services.runtime.snapshot(
                        ContextId(started.context_id)
                    )
                    selected_rules = configured.record.declarations.permissions.rules
                    assert len(selected_rules) == 2
                    assert all(
                        isinstance(
                            rule.object,
                            (ServicePermissionObject, SecretBindingPermissionObject),
                        )
                        and rule.level.value == PermissionLevel.READ.value
                        for rule in selected_rules
                    )
                    # The child uses these same ancestor-owned resources. Task
                    # rules authorize only the parent goal, so the operator
                    # explicitly grants these exact resources to its lineage.
                    inherited = PermissionRulesDraft(
                        rules=[
                            ObjectPermissionRuleDraft.model_validate(
                                {
                                    "object": rule.object.model_dump(mode="json"),
                                    "level": PermissionLevel.READ.value,
                                    "lifetime": PermissionRuleLifetime.CONTINUING.value,
                                }
                            )
                            for rule in selected_rules
                        ]
                    )
                    async with httpx.AsyncClient(
                        transport=transport,
                        base_url="http://perdura.test",
                        headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    ) as dashboard:
                        await patch_context_permission_rules(
                            dashboard,
                            str(started.context_id),
                            inherited,
                            idempotency_key="returned-handle-search-resources",
                        )

                    first_requested = await anyio.to_thread.run_sync(
                        inference.first_response_requested.wait,
                        RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    )
                    assert first_requested, (
                        "The held opening response was not requested"
                    )
                    inference.enqueue_for(task, _PARENT_PROGRAM)
                    inference.enqueue_for(task, _PARENT_READ_PROGRAM)
                    inference.enqueue_for(task, _PARENT_RETURN_PROGRAM)
                    child_goal = "Start one web search and return its Handle without waiting for the search."
                    inference.enqueue_for(child_goal, _CHILD_START_SEARCH_PROGRAM)
                    inference.enqueue_for(child_goal, _CHILD_RETURN_HANDLE_PROGRAM)
                    inference.enqueue_for(
                        child_goal,
                        execute_python_turn(
                            "Complete the child after its returned Handle becomes ready.",
                            "return search_handle",
                        ),
                    )

                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await backend.entered.wait()
                try:
                    observation = await _wait_for_pending_returned_handle(
                        state, started
                    )
                    observed_child = observation[3]
                    child_environment = runtime_environment_root(
                        context_environment_root(
                            store_root, observed_child.invocation.context_id
                        )
                    )
                    child_environment_kept = child_environment.is_dir()
                finally:
                    # Never leave the provider waiting during test teardown.
                    backend.release.set()
                (
                    parent_state,
                    source_operation,
                    child_state,
                    child_run,
                    handle_op,
                    read_op,
                ) = observation
                assert source_operation.outcome is OperationOutcome.SUCCEEDED
                assert source_operation.result is not None
                assert source_operation.context_id == ContextId(started.context_id)
                creator = child_state.record.goal_signature.creator
                assert creator is not None
                assert source_operation.run_id == creator.execution_id
                assert creator.context_id == ContextId(started.context_id)
                assert creator.operation_id == source_operation.operation_id
                returned = HandleResultRef.model_validate(source_operation.result.value)
                assert returned.handle_type == "WebSearchHandle"
                assert returned.owner_context_id == child_run.invocation.context_id
                assert returned.owner_run_id == child_run.invocation.run_id
                returned_identity = {
                    field.name: field.value for field in returned.identity
                }
                assert returned_identity["operation_id"] == str(handle_op.operation_id)
                goal_outcome = child_state.record.goal_outcome
                assert isinstance(goal_outcome, ContextGoalReturned)
                assert goal_outcome.value == returned

                assert child_run.phase is RunPhase.SUCCEEDED
                assert handle_op.context_id == child_run.invocation.context_id
                assert handle_op.run_id == child_run.invocation.run_id
                assert handle_op.phase is OperationPhase.EXECUTING
                assert handle_op.outcome is None

                assert read_op.context_id == ContextId(started.context_id)
                assert read_op.run_id in {
                    run.invocation.run_id for run in parent_state.runs
                }
                assert read_op.run_id != source_operation.run_id
                assert read_op.phase is OperationPhase.EXECUTING
                assert isinstance(read_op.request.arguments, dict)
                assert read_op.request.arguments["operation_id"] == str(
                    handle_op.operation_id
                )
                assert read_op.request.arguments["result_owner_context_id"] == str(
                    child_run.invocation.context_id
                )
                assert read_op.request.arguments["result_owner_run_id"] == str(
                    child_run.invocation.run_id
                )
                assert read_op.request.arguments["result_source_operation_id"] == str(
                    source_operation.operation_id
                )
                assert parent_state.operations.get(source_operation.operation_id) == (
                    source_operation
                )
                assert child_state.operations.get(handle_op.operation_id) == handle_op

                assert child_environment_kept, (
                    "a settled execution leaves its Context environment for the "
                    "Context's next execution"
                )

                await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: snapshot.record.goal_outcome is not None,
                    what="the parent Context goal result",
                )
                result_response = await client.contexts.result(
                    SdkContextId(started.context_id)
                )
                assert isinstance(result_response, Success), result_response
                result = result_response.unwrap()

                final_parent_state = state.services.runtime.resident_state(
                    ContextId(started.context_id)
                )
                final_child_state = state.services.runtime.resident_state(
                    child_run.invocation.context_id
                )
                settled_source = final_parent_state.operations.require(
                    source_operation.operation_id
                )
                settled_handle = final_child_state.operations.require(
                    handle_op.operation_id
                )

    assert result.status is ContextGoalStatus.RETURNED, result.error
    assert result.output == {
        "query": _QUERY,
        "results": [
            {
                "rank": 1,
                "title": "Native result",
                "url": "https://search.example/native-result",
                "snippet": "Completed by the Context-owned operation.",
            }
        ],
    }, {
        "actual_output": result.output,
        "steps": {
            name: [
                {
                    "run_id": str(step.run_id),
                    "seq": int(step.seq),
                    "code": None
                    if step.execution is None
                    else step.execution.canonical_code,
                    "error": None if step.terminal is None else step.terminal.error,
                }
                for step in snapshot.steps
            ]
            for name, snapshot in (
                ("parent", final_parent_state),
                ("child", final_child_state),
            )
        },
    }
    assert settled_source.context_id == ContextId(started.context_id)
    assert settled_source.run_id == source_operation.run_id
    assert settled_source.phase is OperationPhase.SETTLED
    assert settled_source.outcome is OperationOutcome.SUCCEEDED
    assert settled_handle.context_id == child_run.invocation.context_id
    assert settled_handle.run_id == child_run.invocation.run_id
    assert settled_handle.phase is OperationPhase.SETTLED
    assert settled_handle.outcome is OperationOutcome.SUCCEEDED
    assert inference.search_request_count == 0


async def _wait_for_pending_returned_handle(
    state: HostServerState,
    started: ContextCreated,
) -> tuple[
    ContextState,
    OperationRecord,
    ContextState,
    RunRecord,
    OperationRecord,
    OperationRecord,
]:
    await wait_for_context_state(
        state,
        context_id=started.context_id,
        predicate=lambda _snapshot: _pending_returned_handle(state, started)
        is not None,
        what="the parent read waiting on the child Context's pending Handle",
    )
    observation = _pending_returned_handle(state, started)
    assert observation is not None
    return observation


def _pending_returned_handle(
    state: HostServerState,
    started: ContextCreated,
) -> (
    tuple[
        ContextState,
        OperationRecord,
        ContextState,
        RunRecord,
        OperationRecord,
        OperationRecord,
    ]
    | None
):
    parent_context_id = ContextId(started.context_id)
    parent_state = _parent_snapshot(state, started)
    source_operations = tuple(
        operation
        for operation in parent_state.operations.operations
        if str(operation.request.name) == "agents.create"
    )
    if len(source_operations) != 1:
        return None
    source_operation = source_operations[0]

    runtime = state.services.runtime
    for entry in runtime.state.contexts.entries:
        child_context_id = entry.intent.context_id
        if (
            child_context_id == parent_context_id
            or entry.phase is not ContextProvisioningPhase.READY
        ):
            continue
        child_state = runtime.resident_state(child_context_id)
        creator = child_state.record.goal_signature.creator
        if creator is None or (
            creator.context_id,
            creator.execution_id,
            creator.operation_id,
        ) != (
            parent_context_id,
            source_operation.run_id,
            source_operation.operation_id,
        ):
            continue
        goal_outcome = child_state.record.goal_outcome
        if not isinstance(goal_outcome, ContextGoalReturned):
            continue
        child_runs = tuple(
            run
            for run in child_state.runs
            if run.invocation.run_id == goal_outcome.execution_id
        )
        if len(child_runs) != 1:
            continue
        child_run = child_runs[0]
        handle_operations = tuple(
            operation
            for operation in child_state.operations.operations
            if operation.run_id == child_run.invocation.run_id
            and isinstance(operation.request.arguments, dict)
            and isinstance(operation.request.arguments.get("identity"), dict)
            and operation.request.arguments["identity"].get("kind") == "web_search"
        )
        if len(handle_operations) != 1:
            continue
        handle_operation = handle_operations[0]
        if (
            source_operation.outcome is not OperationOutcome.SUCCEEDED
            or source_operation.result is None
            or child_run.phase is not RunPhase.SUCCEEDED
            or handle_operation.phase is not OperationPhase.EXECUTING
        ):
            continue
        reads = tuple(
            operation
            for operation in parent_state.operations.operations
            if str(operation.request.name) == "operation.result.read"
            and operation.phase is OperationPhase.EXECUTING
            and operation.request.arguments.get("operation_id")
            == str(handle_operation.operation_id)
            and operation.request.arguments.get("result_owner_context_id")
            == str(child_context_id)
            and operation.request.arguments.get("result_owner_run_id")
            == str(child_run.invocation.run_id)
            and operation.request.arguments.get("result_source_operation_id")
            == str(source_operation.operation_id)
        )
        if len(reads) == 1:
            return (
                parent_state,
                source_operation,
                child_state,
                child_run,
                handle_operation,
                reads[0],
            )
    return None


def _parent_snapshot(state: HostServerState, started: ContextCreated) -> ContextState:
    return state.services.runtime.resident_state(ContextId(started.context_id))
