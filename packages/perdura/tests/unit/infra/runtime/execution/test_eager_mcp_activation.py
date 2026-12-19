"""Behavior contracts for eager MCP activation at a root Run's first Step.

MCP-EAGER-001/002/004/005. Drives ``activate_eager_mcp_servers`` directly with a
scriptable ``EagerMcpKernelPort`` double, and ``LiveAgentStepExecution`` with the
same double to prove the wiring that threads its result into
``StepRuntimePreparation`` before ``sandbox.prepare_step`` -- or fails the Step
cleanly on a config-shape error, without ever reaching the sandbox.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

import pytest
from helpers.declared_waker_fixtures import CONTEXT_ID, RUN_ID, state_with_active_step
from helpers.python_values import encoded_python_value, python_value_ref
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import SyscallRequest, SyscallResult
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_stdio_endpoint
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall, UsageMetrics
from perdura.abi.plugin.runtime_settings import MCPServerConfig
from perdura.infra.runtime.execution.eager_mcp_activation import (
    EagerMcpConfigShapeError,
    activate_eager_mcp_servers,
    bound_mcp_handles,
)
from perdura.infra.runtime.execution.live_step_execution import LiveAgentStepExecution
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.goal import ContextGoalCreator
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import StepExecutionReport
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepCompletedExit,
    StepExitKind,
    StepFailedExit,
    StepOutput,
)
from perdura.kernel.execution.namespace_generation import NamespacePayloadChecksum
from perdura.kernel.execution.namespace_state import (
    StepContextBinding,
    StepDashboardBinding,
    StepRuntimePreparation,
)
from perdura.kernel.execution.opening_bound_mcp import with_bound_mcp_handles
from perdura.kernel.execution.opening_brief import (
    MCP_TOOLS_CONTRIBUTOR_ID,
    RUN_OPENING_BRIEF,
)
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
    RunOpeningBriefStatements,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.commands import RunContinue, RunFail
from perdura.kernel.run.models import RunRecord
from perdura.plugins.builtin.mcp.driver import MCPDriver, MCPSessionResource
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from pydantic import ValidationError

_TOOL_MCP_PLUGIN = "tool-mcp"


@dataclass
class _FakeMcpConfigService:
    """Doubles as both the fake StepKernelCtx and the config service it
    resolves: `activate_eager_mcp_servers` only calls
    `ctx.resolve_runtime_config("tool-mcp")` on the former and
    `service.read_plugin_config_payload("tool-mcp")` on the latter, so one
    object satisfies both without needing to reproduce the real
    `StepKernelCtx` Protocol's full surface."""

    payload: dict[str, object]

    async def resolve_runtime_config(self, plugin_name: str) -> _FakeMcpConfigService:
        assert plugin_name == _TOOL_MCP_PLUGIN
        return self

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == _TOOL_MCP_PLUGIN
        return self.payload

    def read_secret_values(self) -> dict[str, str]:
        return {}


@dataclass
class FakeEagerMcpKernel:
    """A scriptable `EagerMcpKernelPort` double.

    `outcomes` maps a syscall name (``mcp.connect``/``mcp.list``) to a queue of
    per-call outcomes, each either a JSON-serializable result value or an
    exception instance to raise; queues are consumed in the same
    connect-then-list, server-by-server order `activate_eager_mcp_servers`
    dispatches them in.
    """

    mcp_eager_activation: bool
    servers: list[dict[str, object]]
    outcomes: dict[str, list[object]] = field(default_factory=dict)
    dispatched: list[str] = field(default_factory=list)

    async def build_context(self, **kwargs: object) -> _FakeMcpConfigService:
        del kwargs
        return _FakeMcpConfigService(
            {
                "servers": self.servers,
                "credentials": [],
                "mcp_eager_activation": self.mcp_eager_activation,
            }
        )

    async def dispatch_unrecorded(
        self,
        request: SyscallRequest,
        **kwargs: object,
    ) -> SyscallResult:
        del kwargs
        name = str(request.name)
        self.dispatched.append(name)
        queue = self.outcomes.get(name)
        if not queue:
            raise AssertionError(
                f"FakeEagerMcpKernel: no scripted outcome left for {name!r}"
            )
        outcome = queue.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return SyscallResult(value=outcome)


def _kernel(
    *,
    eager: bool = True,
    servers: list[dict[str, object]] | None = None,
    connect: list[object] | None = None,
    list_: list[object] | None = None,
) -> FakeEagerMcpKernel:
    resolved_servers = (
        servers
        if servers is not None
        else [{"name": "release", "command": "stub", "args": [], "env": {}}]
    )
    outcomes: dict[str, list[object]] = {}
    if connect is not None:
        outcomes["mcp.connect"] = list(connect)
    if list_ is not None:
        outcomes["mcp.list"] = list(list_)
    return FakeEagerMcpKernel(
        mcp_eager_activation=eager, servers=resolved_servers, outcomes=outcomes
    )


async def _activation(kernel: FakeEagerMcpKernel):
    return await activate_eager_mcp_servers(
        kernel,
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
        step_id=StepId("step-1"),
        deadline=create_local_deadline(60.0),
    )


async def _activate(kernel: FakeEagerMcpKernel):
    return (await _activation(kernel)).bindings


# --- activate_eager_mcp_servers: direct behavior -----------------------------


@pytest.mark.anyio
async def test_disabled_flag_returns_no_bindings_without_dispatching() -> None:
    kernel = _kernel(eager=False, connect=[{"session_id": "unused"}])

    bindings = await _activate(kernel)

    assert bindings == ()
    assert kernel.dispatched == []


@pytest.mark.anyio
async def test_no_configured_servers_returns_no_bindings() -> None:
    kernel = _kernel(servers=[])

    bindings = await _activate(kernel)

    assert bindings == ()
    assert kernel.dispatched == []


@pytest.mark.anyio
async def test_reachable_server_binds_a_connected_handle_with_tool_names() -> None:
    kernel = _kernel(
        connect=[{"session_id": "session-abc"}],
        list_=[[{"name": "release_status", "description": "Read release status."}]],
    )

    bindings = await _activate(kernel)

    assert len(bindings) == 1
    binding = bindings[0]
    assert binding.public_name == "mcp_release"
    assert binding.handle_type == "MCPHandle"
    data = binding.object_data()
    assert data["server_name"] == "release"
    assert data["session_id"] == "session-abc"
    assert data["mcp_tools"] == [
        {"name": "release_status", "description": "Read release status."}
    ]
    assert kernel.dispatched == ["mcp.connect", "mcp.list"]


_PRICE_TOOL: dict[str, object] = {
    "name": "get_stock_price",
    "description": "Look up a stock price.",
    "inputSchema": {
        "type": "object",
        "properties": {"symbol": {"type": "string"}},
        "required": ["symbol"],
    },
    "outputSchema": {
        "type": "object",
        "properties": {"price": {"type": "number"}},
        "required": ["price"],
    },
}
_TIME_TOOL: dict[str, object] = {
    "name": "get_local_time",
    "description": "Return the local time.",
    "inputSchema": {"type": "object"},
}


async def _listed_tool(tool: dict[str, object]) -> dict[str, object]:
    """Read the production MCP row through the public driver boundary."""

    class Session(MCPSessionResource):
        def __init__(self):
            self.tool = tool

        async def list_tools(self, *, authorize=None):
            return [self.tool]

    class Implementations:
        def resolve(self, reference, **kwargs):
            raise AssertionError(
                "Reading a supplied session needs no implementation lookup"
            )

    driver = MCPDriver(implementations=Implementations())
    rows = await driver.read(Session(), {}, _kernel())
    assert len(rows) == 1
    return rows[0]


async def _bound_binding(*tools: dict[str, object]):
    kernel = _kernel(
        connect=[{"session_id": "session-abc"}],
        list_=[[await _listed_tool(tool) for tool in tools]],
    )
    (binding,) = await _activate(kernel)
    return binding


def _reserved_item() -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId("brief-mcp-tools"),
            name=RUN_OPENING_BRIEF,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:brief"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data=RunOpeningBriefStatements(
            statements=(
                RunOpeningBriefStatement(
                    contributor_id=MCP_TOOLS_CONTRIBUTOR_ID, statement="Nothing."
                ),
            )
        ).model_dump(mode="json"),
    )


@pytest.mark.anyio
async def test_a_driver_row_with_an_output_schema_is_stated_with_it() -> None:
    """MCP-TOOLS-ITEM-008: the brief reads the row the driver wrote."""

    binding = await _bound_binding(_PRICE_TOOL, _TIME_TOOL)
    (handle,) = bound_mcp_handles((binding,))

    (item,) = with_bound_mcp_handles((_reserved_item(),), (handle,))

    priced, timed = handle.rows
    assert priced.structured is not None
    assert timed.structured is None
    (stated,) = RunOpeningBriefStatements.model_validate(item.data).statements
    priced_subject, timed_subject = stated.subjects
    assert priced_subject.startswith(repr(priced.name))
    assert priced_subject.endswith(priced.structured)
    assert timed_subject.startswith(repr(timed.name))
    assert timed_subject.endswith(timed.description)


@pytest.mark.anyio
async def test_a_bound_handles_rows_are_the_rows_the_driver_listed() -> None:
    """MCP-TOOLS-ITEM-009: one row definition from the driver to the brief."""

    binding = await _bound_binding(_PRICE_TOOL, _TIME_TOOL)

    (handle,) = bound_mcp_handles((binding,))

    assert [row.model_dump() for row in handle.rows] == [
        await _listed_tool(_PRICE_TOOL),
        await _listed_tool(_TIME_TOOL),
    ]
    assert binding.object_data()["mcp_tools"] == [
        await _listed_tool(_PRICE_TOOL),
        await _listed_tool(_TIME_TOOL),
    ]


@pytest.mark.anyio
async def test_a_row_with_an_unknown_key_is_refused_at_the_boundary() -> None:
    """MCP-TOOLS-ITEM-009: a row that is not the driver's row is an error."""

    kernel = _kernel(
        connect=[{"session_id": "session-abc"}],
        list_=[[{**(await _listed_tool(_TIME_TOOL)), "input_schema": {}}]],
    )
    (binding,) = await _activate(kernel)

    with pytest.raises(ValueError) as refused:
        bound_mcp_handles((binding,))

    assert isinstance(refused.value.__cause__, ValidationError)


@pytest.mark.anyio
async def test_connect_id_mismatch_is_a_config_shape_failure() -> None:
    """MCPDriver.open raises ValueError with zero I/O when connect_id does not
    resolve to exactly one configured server (driver.py:686-698)."""
    kernel = _kernel(connect=[ValueError("expected exactly one configured MCP server")])

    with pytest.raises(EagerMcpConfigShapeError, match="config-shape"):
        await _activate(kernel)


@pytest.mark.anyio
async def test_live_io_connect_failure_names_the_server_as_failed() -> None:
    kernel = _kernel(connect=[TimeoutError("connect timed out")])

    activation = await _activation(kernel)

    assert activation.bindings == ()
    assert [server.server_name for server in activation.failed] == ["release"]


@pytest.mark.anyio
async def test_object_permission_denied_on_connect_degrades_rather_than_fails() -> None:
    """Current object denial leaves the eager server unconnected."""
    denied = PermissionDeniedError(
        (
            PermissionRequirement(
                object=McpServerPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    owner=IMProfileOwner.context(CONTEXT_ID),
                    name="release",
                    endpoint_identity=prepare_mcp_stdio_endpoint(
                        MCPServerConfig(name="release", command="stub")
                    ),
                ),
                level=PermissionLevel.READ_WRITE,
            ),
        )
    )
    kernel = _kernel(connect=[denied])

    activation = await _activation(kernel)

    assert activation.bindings == ()
    assert [server.server_name for server in activation.failed] == ["release"]


@pytest.mark.anyio
async def test_list_failure_after_successful_connect_names_the_server_as_failed() -> (
    None
):
    kernel = _kernel(
        connect=[{"session_id": "session-abc"}],
        list_=[RuntimeError("list_tools failed")],
    )

    activation = await _activation(kernel)

    assert activation.bindings == ()
    assert [server.server_name for server in activation.failed] == ["release"]


@pytest.mark.anyio
async def test_one_unreachable_server_does_not_block_a_reachable_one() -> None:
    kernel = FakeEagerMcpKernel(
        mcp_eager_activation=True,
        servers=[
            {"name": "release", "command": "stub", "args": [], "env": {}},
            {"name": "broken", "command": "stub", "args": [], "env": {}},
        ],
        outcomes={
            "mcp.connect": [{"session_id": "session-1"}, TimeoutError("down")],
            "mcp.list": [[{"name": "release_status"}]],
        },
    )

    activation = await _activation(kernel)

    assert [binding.public_name for binding in activation.bindings] == ["mcp_release"]
    assert [server.server_name for server in activation.failed] == ["broken"]


@pytest.mark.parametrize(
    ("name", "expected"),
    (
        ("release", "mcp_release"),
        ("my-server", "mcp_my_server"),
        ("2fast", "mcp__2fast"),
        ("linear/cloud", "mcp_linear_cloud"),
    ),
)
@pytest.mark.anyio
async def test_eager_public_name_sanitizes_server_names(
    name: str, expected: str
) -> None:
    kernel = _kernel(
        servers=[{"name": name, "command": "stub", "args": [], "env": {}}],
        connect=[{"session_id": "session"}],
        list_=[[]],
    )
    if "/" in name:
        with pytest.raises(ValidationError):
            await _activate(kernel)
        assert kernel.dispatched == []
        return
    bindings = await _activate(kernel)
    assert len(bindings) == 1
    assert bindings[0].public_name == expected


# --- LiveAgentStepExecution wiring --------------------------------------------


def _execution(
    *,
    source_run_id: str | None = None,
    step_index: StepSeq | None = None,
) -> CommittedStepExecution:
    state = state_with_active_step()
    run = state.run(RUN_ID)
    run = RunRecord.model_validate(
        run.model_dump()
        | {
            "started_at": OccurredAt(9.5),
            "admitted_message_id": MessageId("run-admitted"),
            "driver": LlmDriverSpec(
                kind=DriverKind.LLM, model_id="provider/model", description=""
            ),
        }
    )
    resolved_step_index = StepSeq(0) if step_index is None else step_index
    return CommittedStepExecution(
        goal_signature=state.record.goal_signature.model_copy(
            update={
                "arguments": python_value_ref("run-fixture"),
                "creator": None
                if source_run_id is None
                else ContextGoalCreator(
                    context_id=ContextId("parent-context"),
                    execution_id=RunId(source_run_id),
                    operation_id=OperationId("create-child"),
                ),
            }
        ),
        run=run,
        attempt=AttemptOrdinal(1),
        step_id=state.steps[0].step_id,
        step_index=resolved_step_index,
        step_started_message_id=state.steps[0].started_message_id,
        agent_context=AgentContext(
            definition=AgentDefinition(base_instructions=("Do the task.",)),
            data_plane=AgentDataPlane(
                context=AgentDataPlaneContext(context_id=CONTEXT_ID, goal="Research"),
                skills=(),
                timezone_policy=TimezonePolicy(),
            ),
            visible_messages=(),
        ),
        settings=ExecutionSettings(default_model_id="provider/model"),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=8,
            code_context_keep_steps=8,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        mode=StepMode.NORMAL,
        code_history_compaction=None,
        occurred_at=1.0,
    )


def _completion() -> ModelCompletion:
    return ModelCompletion(
        content="Returning the computed result.",
        finish_reason="tool_calls",
        tool_calls=(
            ModelToolCall(
                call_id="call-test",
                name="execute_python",
                arguments={"code": "result = 42\n"},
            ),
        ),
        usage=UsageMetrics(input_tokens=1, output_tokens=1, total_tokens=2),
    )


class _PreparationResolver:
    def resolve(self, execution: CommittedStepExecution) -> StepRuntimePreparation:
        run = execution.run
        context_id = run.invocation.context_id
        run_id = run.invocation.run_id
        return StepRuntimePreparation(
            context_id=context_id,
            run_id=run_id,
            step_id=execution.step_id,
            endpoint_id=EndpointId(f"context:{context_id}"),
            step=execution.step_index,
            user_root=Path("/job/task"),
            workdir=Path("/job/task"),
            shared=Path("/job/shared"),
            started_at=OccurredAt(9.5),
            arguments=encoded_python_value({}),
            return_contract=None,
            context=StepContextBinding(
                goal="Research",
                revision=ContextRevision(context_id=context_id, revision=0),
            ),
            mailbox=execution.agent_context.visible_messages,
            dashboard=StepDashboardBinding(
                session_id=str(run_id),
                channel_id="dashboard-1",
                context_id=context_id,
                owner_context_id=context_id,
                status="ready",
                display_name="Dashboard",
            ),
        )


@dataclass
class _InputResolver:
    completion: ModelCompletion

    async def resolve(self, execution, snapshot, deadline, execution_deadline):
        del execution, snapshot, deadline, execution_deadline
        return self.completion

    async def prepare(self, execution: object) -> None:
        del execution

    async def resolve_recorded_if_present(self, execution):
        del execution
        return None


@dataclass
class _Sandbox:
    start_calls: int = 0
    prepared: list[StepRuntimePreparation] = field(default_factory=list)
    observation: ClassVar[AgentDataPlaneNamespaceObservation] = (
        AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        )
    )

    async def start(self) -> None:
        self.start_calls += 1

    async def execute(self, **kwargs: object) -> StepExecutionReport:
        del kwargs
        return StepExecutionReport(
            exit=StepCompletedExit(
                kind=StepExitKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
            ),
            transition=RunContinue(),
        )

    async def dump_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        del held_buffers
        return b"namespace"

    async def restore_namespace(self, payload: bytes) -> None:
        del payload

    async def prepare_step(
        self, preparation: StepRuntimePreparation
    ) -> AgentDataPlaneNamespaceObservation:
        self.prepared.append(preparation)
        return self.observation

    async def close(self) -> None:
        pass


async def _syscall_handler(request: object) -> object:
    raise AssertionError(f"unexpected syscall request: {request!r}")


@dataclass
class _ContextStateReader:
    state: ContextState

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id:
            raise ValueError("Foreign Context")
        return self.state


def _runtime(
    sandbox: _Sandbox,
    kernel: FakeEagerMcpKernel | None,
    execution: CommittedStepExecution,
) -> LiveAgentStepExecution:
    return LiveAgentStepExecution(
        approval_grants=HostApprovalGrants(),
        run=execution.run,
        handle_classes=HandleClassRegistry(),
        input_resolver=_InputResolver(_completion()),
        sandbox=sandbox,
        syscall_handler=_syscall_handler,
        step_runtime_preparation=_PreparationResolver(),
        context_state=_ContextStateReader(state_with_active_step()),
        handle_authorities={},
        resource_authority_index=RuntimeDriverRegistry(None, browser_driver=None),
        clock=lambda: OccurredAt(1.0),
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
        eager_mcp_kernel=kernel,
    )


async def _run(runtime: LiveAgentStepExecution, execution: CommittedStepExecution):
    return await runtime.run(
        execution,
        execution_deadline=create_local_deadline(60.0),
    )


@pytest.mark.anyio
async def test_root_run_first_step_threads_eager_bindings_into_preparation() -> None:
    kernel = _kernel(
        connect=[{"session_id": "session-abc"}],
        list_=[[await _listed_tool({"name": "release_status"})]],
    )
    sandbox = _Sandbox()
    execution = _execution()
    runtime = _runtime(sandbox, kernel, execution)

    report = await _run(runtime, execution)

    assert isinstance(report.exit, StepCompletedExit)
    assert len(sandbox.prepared) == 1
    bound = sandbox.prepared[0].mcp_eager_handle_bindings
    assert len(bound) == 1
    assert bound[0].public_name == "mcp_release"
    assert bound[0].object_data()["session_id"] == "session-abc"


@pytest.mark.anyio
async def test_config_shape_failure_fails_the_step_before_sandbox_preparation() -> None:
    kernel = _kernel(connect=[ValueError("expected exactly one configured MCP server")])
    sandbox = _Sandbox()
    execution = _execution()
    runtime = _runtime(sandbox, kernel, execution)

    report = await _run(runtime, execution)

    assert isinstance(report.exit, StepFailedExit)
    assert isinstance(report.transition, RunFail)
    # The Step never reached sandbox preparation or execution at all.
    assert sandbox.prepared == []


@pytest.mark.anyio
async def test_live_io_failure_still_starts_the_step_normally() -> None:
    kernel = _kernel(connect=[TimeoutError("connect timed out")])
    sandbox = _Sandbox()
    execution = _execution()
    runtime = _runtime(sandbox, kernel, execution)

    report = await _run(runtime, execution)

    assert isinstance(report.exit, StepCompletedExit)
    assert len(sandbox.prepared) == 1
    assert sandbox.prepared[0].mcp_eager_handle_bindings == ()


@pytest.mark.anyio
async def test_no_eager_kernel_leaves_preparation_unmodified() -> None:
    sandbox = _Sandbox()
    execution = _execution()
    runtime = _runtime(sandbox, None, execution)

    report = await _run(runtime, execution)

    assert isinstance(report.exit, StepCompletedExit)
    assert len(sandbox.prepared) == 1
    assert sandbox.prepared[0].mcp_eager_handle_bindings == ()


@pytest.mark.anyio
async def test_later_step_of_the_root_run_never_triggers_eager_activation() -> None:
    kernel = _kernel(connect=[{"session_id": "session-abc"}], list_=[[]])
    sandbox = _Sandbox()
    execution = _execution(step_index=StepSeq(1))
    runtime = _runtime(sandbox, kernel, execution)

    await _run(runtime, execution)

    assert kernel.dispatched == []
    assert sandbox.prepared[0].mcp_eager_handle_bindings == ()


@pytest.mark.anyio
async def test_a_delegated_runs_first_step_never_triggers_eager_activation() -> None:
    kernel = _kernel(connect=[{"session_id": "session-abc"}], list_=[[]])
    sandbox = _Sandbox()
    execution = _execution(source_run_id="parent-run")
    runtime = _runtime(sandbox, kernel, execution)

    await _run(runtime, execution)

    assert kernel.dispatched == []
    assert sandbox.prepared[0].mcp_eager_handle_bindings == ()


pytestmark = pytest.mark.contract_family("runtime.execution")
