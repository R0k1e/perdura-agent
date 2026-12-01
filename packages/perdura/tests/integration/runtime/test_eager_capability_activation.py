"""Behavior contracts for eager MCP and Skill activation at Task bootstrap.

These drive the real production machinery -- `MCPDriver`,
`VFSDispatcher`, `BoundVfsSyscallExecutor.dispatch_unrecorded`,
`activate_eager_mcp_servers`, `TaskExecutionNamespace`, and the Handle
projection/rendering pipeline -- against a real local MCP server (a `FastMCP`
app under `uvicorn`, the same technique `test_mcp_oauth_package_runtime.py`
uses for a real MCP-over-HTTP proof), rather than reproducing the full
Job/Task/sandbox-process pipeline: no existing test in this repository drives
`RunApplicationService` through a real actor pipeline into a live sandbox, and
building one from scratch is out of proportion to what these clauses need
proven. `MCP-EAGER-004`'s "the run does not start" (ContextExecutionStatus-level) and
`SKILL-EAGER-001`'s "renders in the first Step's prompt" claims are the two
exceptions that do need the real HTTP + scripted-agent pipeline, and get one
each below.
"""

from __future__ import annotations

import builtins
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from helpers.builtin_plugins import builtin_implementations, builtin_plugin_module
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import read_test_context_steps, read_test_run_step_context
from helpers.mcp_fixture import running_mcp_fixture
from helpers.mcp_sessions import invoke_prepared_mcp
from helpers.plugin_acquisition_context import (
    context as acquisition_context,
)
from helpers.python_values import encoded_python_value
from helpers.queued_inference import SCRIPTED_MODEL_ID, execute_python_turn
from helpers.queued_inference import reserve_local_port as _reserve_local_port
from helpers.runtime_context import runtime_context
from helpers.tool_sandbox_lane_support import (
    scripted_agent_host,
)
from mcp.server.fastmcp import FastMCP
from perdura.abi.context import ContextRevision
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    OperationId,
    OperationOrigin,
    StepOperationOrigin,
    SyscallRequest,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import AgentDataPlaneSectionKind
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.configuration_value_source import PluginConfigValueSource
from perdura.abi.plugin.mcp_endpoint import prepare_mcp_http_endpoint
from perdura.abi.plugin.ownership import (
    IMProfileOwner,
    OwnerScopeKind,
)
from perdura.abi.plugin.permission import (
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.handle import project_local_handle_state
from perdura.abi.tool.visible_handles import UserChannelHandle
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.contracts.dashboard.steps import (
    DashboardStepFullContextView,
)
from perdura.infra.runtime.execution.eager_mcp_activation import (
    EagerMcpConfigShapeError,
    activate_eager_mcp_servers,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    BoundVfsSyscallExecutor,
    StepKernelContextFactory,
)
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    render_agent_data_plane_namespace_sections,
)
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.execution.namespace_state import (
    StepRuntimePreparation,
)
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.mcp.driver import MCPDriver, render_json_schema
from perdura.plugins.builtin.mcp.handles import MCPHandle
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.primitive.identities import ContextId, RunId, StepId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    ContextGoalErrorCode,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk._generated.models import (
    MCPServerConfig,
    MCPTextValue,
    McpTransport,
    PermissionLevel,
)
from perdura.sdk._generated.models import (
    OwnerScopeKind as SdkOwnerScopeKind,
)
from pydantic import BaseModel
from returns.result import Success

_MCP_SERVER_NAME = "release"
_MCP_TOOL_NAME = "release_status"


class _ReleaseStatus(BaseModel):
    """What the fixture's tool returns, and so the output schema it declares."""

    project: str
    released: bool


_RELEASE_STATUS_SCHEMA = render_json_schema(_ReleaseStatus.model_json_schema())
_OPERATOR_PRINCIPAL = "local:operator"


def _declared_server_permissions(
    url: str, idempotency_key: str
) -> PermissionRulesDraft:
    """Grant the exact server object the create request will own.

    The public context id is the creation intent of this principal and key.
    The rule has to name that owner before activation: eager connect runs in
    the first Step, and a missing server object degrades instead of binding.
    """

    endpoint = prepare_mcp_http_endpoint(
        url,
        query_credentials=None,
        userinfo=None,
        instance_id=LOCAL_INSTANCE_ID,
        resolver=None,
    )
    context_id = derive_intent_digest(
        "public.context.create", _OPERATOR_PRINCIPAL, idempotency_key
    )
    return PermissionRulesDraft(
        rules=[
            ObjectPermissionRuleDraft(
                object=McpServerPermissionObject(
                    instance_id=str(LOCAL_INSTANCE_ID),
                    owner=IMProfileOwner(
                        scope=SdkOwnerScopeKind.CONTEXT,
                        owner_id=context_id,
                    ),
                    name=_MCP_SERVER_NAME,
                    endpoint_identity=endpoint.identity,
                ),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.TASK,
            )
        ]
    )


def _mcp_fixture() -> FastMCP:
    mcp = FastMCP("eager-mcp-fixture", stateless_http=True)

    @mcp.tool(name=_MCP_TOOL_NAME)
    def release_status(project: str) -> _ReleaseStatus:
        return _ReleaseStatus(project=project, released=True)

    return mcp


def _server_payload(
    *, url: str, authorization: str = "Bearer fixture-token"
) -> dict[str, object]:
    headers: dict[str, object] = {
        "Authorization": {"kind": "text", "value": authorization}
    }
    return {
        "name": _MCP_SERVER_NAME,
        "transport": McpTransport.STREAMABLE_HTTP.value,
        "url": url,
        "headers": headers,
    }


@asynccontextmanager
async def _kernel_context(*, server_payload: dict[str, object]):
    """Retain a real native view and grant only frozen configured MCP objects."""
    with TemporaryDirectory(prefix="perdura-eager-mcp-") as temporary:
        # acquisition_context creates this root itself and refuses an existing one.
        async with acquisition_context(Path(temporary) / "acquisition") as (
            original,
            source,
        ):
            config = ProjectedRuntimeConfigService(
                payload={
                    "servers": [server_payload],
                    "credentials": [],
                    "mcp_eager_activation": True,
                },
                secret_value_reader=lambda: {},
                value_sources=(
                    PluginConfigValueSource(
                        field_name="servers",
                        entry_key=str(server_payload["name"]),
                        owner_kind=OwnerScopeKind.CONTEXT,
                        context_origin=ContextRevision(
                            context_id=original.context_id, revision=0
                        ),
                    ),
                ),
            )

            async def resolve_runtime_config(_name):
                return config

            context = replace(original, runtime_config_resolver=resolve_runtime_config)
            driver = MCPDriver(implementations=builtin_implementations("tool-mcp"))
            try:
                prepared = await driver.prepare_connect(
                    {"connect_id": _MCP_SERVER_NAME}, context
                )
            except ValueError:
                # Activation itself must report the invalid configuration.
                yield context
                return
            source.grant(*prepared.requirements)
            yield context


def _real_kernel(
    context: StepKernelCtx, *, driver: MCPDriver | None = None
) -> BoundVfsSyscallExecutor:
    """A real `VFSDispatcher` with the real `MCPDriver` registered on it,
    bound through the real `BoundVfsSyscallExecutor` -- the exact production
    chain `activate_eager_mcp_servers` reaches in `LiveAgentStepExecution`,
    minus only the many unrelated fields a full `LiveStepKernelContextFactory`
    would otherwise require.
    """
    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_ops(
        (
            driver
            if driver is not None
            else builtin_plugin_module("tool-mcp", "driver").MCPDriver(
                implementations=builtin_implementations("tool-mcp")
            )
        ).ops(),
        owner=(OwnerScopeKind.CONTEXT, str(context.context_id)),
    )

    def context_factory(
        *,
        request: SyscallRequest,
        operation_id: OperationId,
        operation_origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> StepKernelCtx:
        del request, operation_id, operation_origin, step_id, deadline, step_index
        return context

    factory: StepKernelContextFactory = context_factory
    return BoundVfsSyscallExecutor(dispatcher=dispatcher, context_factory=factory)


async def _activate(kernel: BoundVfsSyscallExecutor, *, context_id: str, run_id: str):
    return (await _activation(kernel, context_id=context_id, run_id=run_id)).bindings


async def _activation(kernel: BoundVfsSyscallExecutor, *, context_id: str, run_id: str):
    return await activate_eager_mcp_servers(
        kernel,
        context_id=ContextId(context_id),
        run_id=RunId(run_id),
        step_id=StepId("step-1"),
        deadline=create_local_deadline(60.0),
    )


# --- MCP-EAGER-001/002: real connect-then-list, real session reuse ----------


@pytest.mark.anyio
async def test_reachable_server_produces_a_connected_handle_binding() -> None:
    async with running_mcp_fixture(_mcp_fixture()) as url:
        async with _kernel_context(server_payload=_server_payload(url=url)) as context:
            kernel = _real_kernel(context)

            bindings = await _activate(kernel, context_id="job-1", run_id="task-1")

            assert len(bindings) == 1
            binding = bindings[0]
            assert binding.public_name == "mcp_release"
            data = binding.object_data()
            assert data["server_name"] == _MCP_SERVER_NAME
            assert isinstance(data["session_id"], str) and data["session_id"]
            tool_names = [tool["name"] for tool in data["mcp_tools"]]
            assert tool_names == [_MCP_TOOL_NAME]


@pytest.mark.anyio
async def test_a_later_model_connect_reattaches_the_same_live_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later connect returns the same identity without opening another peer."""
    sessions = builtin_plugin_module("tool-mcp", "session_opener")
    open_session = sessions.open_external_tool_session
    opened = []

    def open_connection(config, **arguments):
        opened.append(config)
        return open_session(config, **arguments)

    monkeypatch.setattr(sessions, "open_external_tool_session", open_connection)
    async with running_mcp_fixture(_mcp_fixture()) as url:
        async with _kernel_context(server_payload=_server_payload(url=url)) as context:
            driver = builtin_plugin_module("tool-mcp", "driver").MCPDriver(
                implementations=builtin_implementations("tool-mcp")
            )
            kernel = _real_kernel(context, driver=driver)

            bindings = await _activate(kernel, context_id="job-1", run_id="task-1")
            eager_session_id = bindings[0].object_data()["session_id"]

            # The same call category a model-issued mcp.connect() reaches.
            registration = next(
                item for item in driver.ops() if item.name == "mcp.connect"
            )
            reconnected = await invoke_prepared_mcp(
                registration, {"connect_id": _MCP_SERVER_NAME}, context
            )

            assert reconnected["session_id"] == eager_session_id
            assert len(opened) == 1


# --- MCP-EAGER-004: config-shape failures, zero I/O -------------------------


@pytest.mark.anyio
async def test_a_stated_unusable_auth_header_is_a_config_shape_failure() -> None:
    async with running_mcp_fixture(_mcp_fixture()) as url:
        async with _kernel_context(
            server_payload=_server_payload(url=url, authorization="Basic fixture")
        ) as context:
            kernel = _real_kernel(context)

            with pytest.raises(EagerMcpConfigShapeError):
                await _activate(kernel, context_id="job-1", run_id="task-1")


@pytest.mark.anyio
async def test_connect_id_not_resolving_to_one_server_is_a_config_shape_failure() -> (
    None
):
    """The same `ValueError` `MCPDriver.open` raises when `connect_id`
    resolves to zero or more than one configured server, reached the same way
    a bad `ContextCreateSpec.mcp_servers` duplicate name would surface it --
    proven directly against the real driver rather than by constructing a
    duplicate-name `ContextCreateSpec`, which the public contract has no
    validator rejecting up front."""
    async with running_mcp_fixture(_mcp_fixture()) as url:
        async with _kernel_context(server_payload=_server_payload(url=url)) as context:
            kernel = _real_kernel(context)

            origin = StepOperationOrigin(step_id=StepId("step-1"))
            with pytest.raises(
                ValueError, match="MCP connection requires one exact configured server"
            ):
                await kernel.dispatch_unrecorded(
                    SyscallRequest(
                        name="mcp.connect",
                        result_authority=MessageAuthority.RUNTIME,
                        arguments={"connect_id": "unknown"},
                    ),
                    operation_id=OperationId("probe:connect"),
                    origin=origin,
                    step_id=StepId("step-1"),
                    deadline=create_local_deadline(60.0),
                )


# --- MCP-EAGER-005: live-I/O failure degrades, run still starts ------------


@pytest.mark.anyio
async def test_unreachable_server_degrades_without_raising() -> None:
    unreachable_port = _reserve_local_port()
    async with _kernel_context(
        server_payload=_server_payload(url=f"http://127.0.0.1:{unreachable_port}/mcp")
    ) as context:
        kernel = _real_kernel(context)

        activation = await _activation(kernel, context_id="job-1", run_id="task-1")

        assert activation.bindings == ()
        assert [server.server_name for server in activation.failed] == [
            _MCP_SERVER_NAME
        ]


# --- MCP-EAGER-003: the eager Handle renders through the real namespace;
#     [Handles] projects session identity, not remote tool names --------------


@pytest.mark.anyio
async def test_eager_handle_binds_into_namespace_without_tool_name_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running_mcp_fixture(_mcp_fixture()) as url:
        async with _kernel_context(server_payload=_server_payload(url=url)) as context:
            kernel = _real_kernel(context)
            bindings = await _activate(kernel, context_id="job-1", run_id="task-1")

    handle_classes = HandleClassRegistry()
    handle_classes.register_class(AgentHandle)
    handle_classes.register_class(UserChannelHandle)
    handle_classes.register_class(PackagesHandle)
    handle_classes.register_class(MCPHandle)
    monkeypatch.setattr(
        "perdura.kernel.execution.handle_registry.HANDLE_CLASS_REGISTRY", handle_classes
    )
    namespace = TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir=str(tmp_path),
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            runtime_identity=derive_run_runtime_identity(
                ContextId("context-1"), RunId("run-1"), AttemptOrdinal(1)
            ),
        ),
        kernel_ns={"__builtins__": builtins},
    )
    recorded = runtime_context(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        step_id=StepId("step-1"),
    )
    preparation = StepRuntimePreparation.from_context(
        recorded.decode(),
        user_root=tmp_path,
        workdir=tmp_path,
        shared=tmp_path.parent / "shared",
        arguments=encoded_python_value({}),
        return_contract=None,
    ).model_copy(update={"mcp_eager_handle_bindings": bindings})

    namespace.prepare_step_runtime(preparation)

    handle = namespace["mcp_release"]
    assert isinstance(handle, MCPHandle)
    assert handle.session_id
    assert [tool["name"] for tool in handle.mcp_tools] == [_MCP_TOOL_NAME]

    state = project_local_handle_state(handle)
    projected_keys = frozenset(state.details)
    assert "server_name" in projected_keys
    assert projected_keys.isdisjoint(
        {"tools", "tool_count", "inputSchema", "input_schema"}
    )

    observation = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=2_000,
    )
    assert tuple(handle.public_path for handle in observation.handles) == (
        "me.dashboard",
        "me.context",
        "mcp_release",
    )
    rendered = render_agent_data_plane_namespace_sections(observation)
    # No space before the colon: a rendered line is a Python annotation now
    # (every-rendered-line-is-python-or-a-comment), and the readiness facts
    # ride in the trailing comment rather than in the annotation itself.
    assert "mcp_release: MCPHandle" in rendered.handles


# --- MCP-EAGER-004: the full pipeline, proving "the run does not start"
#     really is ContextExecutionStatus.INFRA_FAILURE (the Task's first Step failing
#     cleanly), a mechanism distinct from SKILL-EAGER-002's
#     true boundary-level Failure (proven in test_run_use_case.py instead,
#     since it never reaches a Job at all) ------------------------------------


@pytest.mark.anyio
async def test_eager_mcp_config_shape_failure_fails_the_run_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running_mcp_fixture(_mcp_fixture()) as url:
        store_root = tmp_path / "instance"
        store_root.mkdir(parents=True, exist_ok=True)
        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            # No turn is ever consumed: the config-shape failure fails the
            # Task's first Step before the model is ever asked for a decision.
            responses=(),
        ) as (client, _inference):
            result = await client.contexts.create(
                ContextCreateRequest(
                    goal="use the eager server",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[
                            MCPServerConfig(
                                name=_MCP_SERVER_NAME,
                                transport=McpTransport.STREAMABLE_HTTP,
                                url=url,
                                headers={
                                    "Authorization": MCPTextValue(
                                        kind="text", value="Basic fixture"
                                    )
                                },
                            )
                        ],
                        mcp_eager_activation=True,
                        # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                    ),
                ),
                idempotency_key=IdempotencyKey("run:eager-mcp-config-shape"),
            )
            assert isinstance(result, Success), result
            result = await wait_for_context_completion(
                client, SdkContextId(result.unwrap().context_id)
            )

    assert isinstance(result, Success)
    run = result.unwrap()
    assert run.execution_error is not None
    assert run.execution_error.code is ContextGoalErrorCode.INFRA_FAILURE


# --- SKILL-EAGER-001 and OPENING-MCP-001: one first Step shows an eagerly
#     activated Skill's body with no model action, and an injected server's
#     list() rows in the brief; a configured server that is not connected
#     shows only its reserved statement ---------------------------------------


_EXAMPLE_SKILL_DIR = (
    Path(__file__).resolve().parents[5] / "examples" / "plugins" / "example_skill"
)


async def _first_step_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    url: str,
    eager: bool,
    key: str,
    permissions: PermissionRulesDraft | None = None,
) -> DashboardStepFullContextView:
    """The first Step of one Run; an eager Run also activates the example Skill."""

    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(
            execute_python_turn(
                "Returning the fixed result.", """return {"ok": True}"""
            ),
        ),
    ) as (client, inference):
        result = await client.contexts.create(
            ContextCreateRequest(
                goal="read the release status",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    mcp_servers=[
                        MCPServerConfig(
                            name=_MCP_SERVER_NAME,
                            transport=McpTransport.STREAMABLE_HTTP,
                            url=url,
                            headers={
                                "Authorization": MCPTextValue(
                                    value="Bearer fixture-token"
                                )
                            },
                        )
                    ],
                    mcp_eager_activation=eager,
                    plugins=[_EXAMPLE_SKILL_DIR] if eager else [],
                    skill_eager_activation=["example-skill"] if eager else [],
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey(key),
        )
        assert isinstance(result, Success), result
        result = await wait_for_context_completion(
            client, SdkContextId(result.unwrap().context_id)
        )
        assert isinstance(result, Success)
        run = result.unwrap()
        assert run.execution_status is ContextExecutionStatus.IDLE
        steps = await read_test_context_steps(store_root, run.context_id)
        assert steps
        context = await read_test_run_step_context(
            store_root, run.context_id, steps[0].run_id, steps[0].step_id
        )
        return context


def _opening_items(
    context: DashboardStepFullContextView,
) -> list[list[JsonObject]]:
    """Each opening item of the Step, as the statements it holds."""

    assert context.mailbox_items is not None
    items: list[list[JsonObject]] = []
    for item in context.mailbox_items:
        if str(item.message.meta.name) != "run.opening_brief":
            continue
        statements = item.message.data["statements"]
        assert isinstance(statements, list)
        held: list[JsonObject] = []
        for statement in statements:
            assert isinstance(statement, dict)
            held.append(statement)
        items.append(held)
    return items


def _contributors(items: list[list[JsonObject]]) -> list[list[str]]:
    return [[str(statement["contributor_id"]) for statement in item] for item in items]


@pytest.mark.anyio
async def test_eager_activation_shows_the_skill_body_and_the_server_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SKILL-EAGER-001 and MCP-TOOLS-ITEM-002: the eager Skill's body reaches
    the first Step's prompt with no model action, and the eager server's rows
    are stated in the item reserved for them."""

    assert _EXAMPLE_SKILL_DIR.is_dir(), _EXAMPLE_SKILL_DIR
    async with running_mcp_fixture(_mcp_fixture()) as url:
        context = await _first_step_context(
            tmp_path,
            monkeypatch,
            url=url,
            eager=True,
            key="run:eager-rows",
            permissions=_declared_server_permissions(url, "run:eager-rows"),
        )

    assert context.data_plane_sections is not None
    instructions = tuple(
        section
        for section in context.data_plane_sections
        if section.kind is AgentDataPlaneSectionKind.INSTRUCTIONS
    )
    assert len(instructions) == 1, "the eager Skill is rendered once"
    assert instructions[0].body, "the eager Skill's body is in the first Step"

    items = _opening_items(context)
    assert _contributors(items)[-2:] == [["mcp"], ["bound-mcp"]]
    (bound,) = items[-1]
    subjects = bound["subjects"]
    assert isinstance(subjects, list)
    assert [str(subject).startswith(repr(_MCP_TOOL_NAME)) for subject in subjects] == [
        True
    ] * len(subjects)
    assert [str(subject).endswith(_RELEASE_STATUS_SCHEMA) for subject in subjects] == [
        True
    ]
    assert bound["subjects_not_listed"] == 0


@pytest.mark.anyio
async def test_a_configured_server_that_is_not_connected_shows_the_reserved_statement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP-TOOLS-ITEM-003: with nothing bound the item is as it was committed."""

    async with running_mcp_fixture(_mcp_fixture()) as url:
        context = await _first_step_context(
            tmp_path, monkeypatch, url=url, eager=False, key="run:lazy-rows"
        )

    items = _opening_items(context)
    assert _contributors(items)[-2:] == [["mcp"], ["mcp-tools"]]
    (reserved,) = items[-1]
    assert reserved["subjects"] == []


pytestmark = pytest.mark.contract_family("runtime.plugins")
