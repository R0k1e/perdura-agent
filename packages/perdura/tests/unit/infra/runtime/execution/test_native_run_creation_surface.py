"""Native Context creation uses real Context writers, SQLite and filesystem capabilities.

The existing external fixture isolates model execution and provider ports; it is
not a Host. These calls exercise the actual Agent admission application boundary.
"""

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_plugin_services import _call
from helpers.native_creation_scenario import native_creation_scenario as _scenario
from helpers.native_external_runs import native_external_runs
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.context_operations import (
    ContextCreateOptions,
    ContextHostOperation,
)
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SandboxSyscallRequest,
    SyscallName,
)
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.tool_outcome import ToolOutcomeReport
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.app.context_actor_access import ContextAccessDenied, ContextLineageNotOpen
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_lifecycle_use_cases import ContextLifecycleUseCases
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_workspace_root,
)
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.kernel.context.security_commands import ChangeContextResourceGrants
from perdura.kernel.messaging.command import Command
from perdura.plugins.builtin.context.tools import AgentCreateTool
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL


async def test_creation_refuses_an_undeclared_option_before_admission(tmp_path):
    async with _scenario(tmp_path) as scenario:
        await scenario.projection()
        tool = AgentCreateTool()
        tool.setup(_InputSandbox(scenario))
        before = scenario.opened.instance.state.contexts
        removed_option: dict[str, object] = {"fork": True}
        with pytest.raises(TypeError):
            await tool("Continue", **removed_option)
        assert scenario.opened.instance.state.contexts == before


async def test_descendant_operations_use_the_exact_authorized_context(tmp_path):
    async with _scenario(tmp_path) as scenario:
        _, receipt, _ = await scenario.invoke(scenario.requested())
        source_before = await scenario.opened.contexts.snapshot(scenario.context_id)
        result = await scenario.cancel(receipt)
        target = await scenario.opened.contexts.snapshot(receipt.context_id)
        source_after = await scenario.opened.contexts.snapshot(scenario.context_id)
        assert result == {
            "context_id": receipt.context_id,
            "paused": False,
        }
        assert target.record.control_revision == 1
        assert source_after.code_runs == source_before.code_runs


async def test_agent_controls_commit_in_actor_order_without_an_observed_revision(
    tmp_path,
):
    async with _scenario(tmp_path) as scenario:
        _, receipt, _ = await scenario.invoke(scenario.requested())
        await scenario.cancel(receipt)
        before = await scenario.opened.contexts.snapshot(receipt.context_id)
        await scenario.cancel(receipt)
        after = await scenario.opened.contexts.snapshot(receipt.context_id)
        assert after.record.control_revision == before.record.control_revision + 1
        assert after.record.instructions == before.record.instructions


async def test_context_control_rechecks_a_revoked_target_grant(tmp_path):
    async with _scenario(tmp_path) as scenario:
        _, receipt, _ = await scenario.invoke(scenario.requested())
        target = await scenario.opened.contexts.snapshot(receipt.context_id)
        await scenario.opened.commands.submit(
            receipt.context_id,
            Command(
                command_id=CommandId("revoke-child-control"),
                name=CommandName("context.change_resource_grants"),
                data=ChangeContextResourceGrants(
                    context_id=receipt.context_id,
                    expected_revision=target.record.revision,
                    resource_grants=(),
                    message_id=MessageId("child-control-revoked"),
                    occurred_at=OccurredAt(10),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test:revoke-target-grant"),
                    ),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        before = await scenario.opened.contexts.snapshot(receipt.context_id)
        with pytest.raises(ContextAccessDenied):
            await scenario.cancel(receipt)
        assert await scenario.opened.contexts.snapshot(receipt.context_id) == before


class _InputProcess(SandboxProcessContext):
    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.reports.append(report)


class _InputSandbox(SandboxCtxBus):
    """The calls of the scenario's claimed CodeRun; its wire token is the claim."""

    def __init__(self, scenario, *, context_id=None, run_id=None):
        self.scenario = scenario
        bound_context_id = scenario.context_id if context_id is None else context_id
        self.token = StepId(str(scenario.claim.claim_id))
        process = _InputProcess(
            patch={},
            workdir=str(scenario.root),
            context_id=bound_context_id,
            run_id=run_id,
            runtime_identity=f"code:{bound_context_id}:{scenario.claim.claim_id}",
        )
        process.reports = []
        process.begin_step_identity(
            step_id=self.token,
            step_index=StepSeq(0),
            first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
        )
        super().__init__(process)
        self.normalizer = IdentitySandboxSyscallArgumentNormalizer()

    async def sys_call(self, op: str, args=None):
        operation_id = OperationId(f"tool:{self.scenario.counter + 1}")
        raw = SandboxSyscallRequest(
            operation_id=operation_id,
            step_id=self.token,
            code_run_origin=CodeRunOperationOrigin(
                claim_message_id=self.scenario.claim.claim_id
            ),
            deadline_at=None,
            name=SyscallName(op),
            arguments=args or {},
        )
        normalized = await self.normalizer.normalize(raw, admit=True)
        assert isinstance(normalized.arguments, dict)
        caller = await self.scenario.record(
            op, normalized.arguments, operation_id=operation_id
        )
        bound = caller.model_copy(
            update={"context_id": self.context_id, "run_id": self.run_id}
        )
        if op == ContextHostOperation.CANCEL.value:
            return await self.scenario.control.control(
                bound,
                context_id=ContextId(normalized.arguments["context_id"]),
                action=ContextControlAction.CANCEL,
            )
        requested = ContextCreateOptions.model_validate(normalized.arguments)
        return (
            await self.scenario.admission(bound, requested, ContextHostOperation.CREATE)
        ).model_dump(mode="json")


@pytest.mark.parametrize("owner", ["context", "run"])
async def test_creation_refuses_a_foreign_runtime_owner(tmp_path, owner):
    async with _scenario(tmp_path) as scenario:
        await scenario.projection()
        _, child, _ = await scenario.invoke(scenario.requested())
        sandbox = _InputSandbox(
            scenario,
            context_id=child.context_id if owner == "context" else None,
            run_id=None if owner == "context" else RunId("foreign"),
        )
        tool = AgentCreateTool()
        tool.setup(sandbox)
        before = scenario.opened.instance.state.contexts
        with pytest.raises(ContextAccessDenied):
            await tool("Read inputs")
        assert scenario.opened.instance.state.contexts == before


async def _unrelated(scenario):
    response = await scenario.opened.client.post(
        "/api/v1/contexts",
        headers={"Idempotency-Key": "unrelated-source"},
        json={
            "instructions": "Unrelated",
            "spec": {"model_id": "model", "mcp_servers": []},
        },
    )
    assert response.status_code == 200, response.text
    return AgentHandle(context_id=ContextId(response.json()["context_id"]))


async def test_unrelated_context_control_fails_without_a_target_write(tmp_path):
    async with _scenario(tmp_path) as scenario:
        unrelated = await _unrelated(scenario)
        before = await scenario.opened.contexts.snapshot(unrelated.context_id)
        with pytest.raises(ContextAccessDenied):
            await scenario.cancel(unrelated)
        assert await scenario.opened.contexts.snapshot(unrelated.context_id) == before


async def test_created_contexts_keep_isolated_directories_and_user_bytes_after_restart(
    tmp_path,
):
    async with _scenario(tmp_path) as scenario:
        first = await scenario.invoke(scenario.requested())
        second = await scenario.invoke(scenario.requested())
        first_id, second_id = first[1].context_id, second[1].context_id
        assert first_id != second_id
        instructions = {}
        for context_id, work_bytes, private_bytes in (
            (first_id, b"first-workspace", b"first-private"),
            (second_id, b"second-workspace", b"second-private"),
        ):
            state = await scenario.opened.contexts.snapshot(context_id)
            instructions[context_id] = state.record.instructions
            workspace = context_workspace_root(tmp_path, context_id)
            private_root = context_shared_root(tmp_path, context_id)
            workspace.mkdir(parents=True, exist_ok=True)
            private_root.mkdir(parents=True, exist_ok=True)
            (workspace / "user.txt").write_bytes(work_bytes)
            (private_root / "user.bin").write_bytes(private_bytes)
    async with native_external_runs(tmp_path, recover=True) as recovered:
        for context_id, work_bytes, private_bytes in (
            (first_id, b"first-workspace", b"first-private"),
            (second_id, b"second-workspace", b"second-private"),
        ):
            state = await recovered.contexts.snapshot(context_id)
            assert state.record.instructions == instructions[context_id]
            assert (
                context_workspace_root(tmp_path, context_id) / "user.txt"
            ).read_bytes() == work_bytes
            assert (
                context_shared_root(tmp_path, context_id) / "user.bin"
            ).read_bytes() == private_bytes


@pytest.fixture(autouse=True)
def _visible_handle_calls():
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_tool_invoker(None)
    set_sandbox_ctx(None)


@pytest.mark.parametrize("plane", ["secrets"])
async def test_search_rejects_an_undocumented_plane_before_querying(tmp_path, plane):
    async with _scenario(tmp_path) as scenario:
        tool = AgentHandle(context_id=ContextId("search-owner")).search
        sandbox = _InputSandbox(scenario)
        set_sandbox_ctx(sandbox)
        before = scenario.counter
        with pytest.raises(ValueError):
            await tool("searchable", plane=plane)
        assert scenario.counter == before


async def _close_settled_target(scenario, receipt):
    current = await scenario.opened.contexts.snapshot(receipt.context_id)
    result = await ContextLifecycleUseCases(
        scenario.opened.bootstrap.runtime, wait_timeout_seconds=1
    ).request_close(
        _call("close-agent-target"),
        receipt.context_id,
        current.record.revision,
    )
    closing = result.unwrap()
    await ContextCloseCompletion(
        contexts=scenario.opened.contexts,
        directory=lambda: scenario.opened.instance.state.contexts,
        commands=scenario.opened.commands,
        coordinator=scenario.opened.coordinator,
        deadline=actor_test_deadline,
        clock=scenario.opened.instance.command_time,
        begin_settlement=_no_run_settlement,
        closed=_no_run_settlement,
    ).finalize(receipt.context_id, closing.revision)
    return await scenario.opened.contexts.snapshot(receipt.context_id)


async def _no_run_settlement(_context_id: ContextId) -> None:
    return None


async def test_closed_target_refuses_context_control_without_a_write(tmp_path):
    async with _scenario(tmp_path) as scenario:
        _, receipt, _ = await scenario.invoke(scenario.requested())
        closed = await _close_settled_target(scenario, receipt)
        with pytest.raises(ContextLineageNotOpen):
            await scenario.cancel(receipt)
        assert await scenario.opened.contexts.snapshot(receipt.context_id) == closed


pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]
