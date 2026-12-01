"""Native Context creation uses real Context writers, SQLite and filesystem capabilities.

The existing external fixture isolates model execution and provider ports; it is
not a Host. These calls exercise the actual Agent admission application boundary.
"""

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_plugin_services import _call
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.native_active_run import start_native_run
from helpers.native_creation_scenario import native_creation_scenario as _scenario
from helpers.native_external_runs import native_external_runs
from helpers.python_values import encoded_python_value
from perdura.abi.context import ContextControlAction
from perdura.abi.execution.context_operations import (
    ContextCreateAdmission,
    ContextHostOperation,
)
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.python_value import PythonValueTransfer
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.syscall import (
    OperationFailed,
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
from perdura.abi.tool.handle_ready import HandleReady
from perdura.app.context_actor_access import ContextAccessDenied, ContextLineageNotOpen
from perdura.app.context_close_completion import ContextCloseCompletion
from perdura.app.context_lifecycle_use_cases import ContextLifecycleUseCases
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_workspace_root,
)
from perdura.infra.runtime.execution.python_value_syscall import (
    PythonValueSandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.kernel.context.goal import ContextGoalFailed
from perdura.kernel.context.security_commands import ChangeContextResourceGrants
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.context_goal_completion import (
    plan_context_goal_completion,
)
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.run.commands import (
    RecordStepExit,
    RunFail,
)
from perdura.kernel.run.definitions import (
    RECORD_STEP_EXIT,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.syscall.commands import (
    decide_record_failure,
)
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.kernel.syscall.outcome_lookup import lookup_recorded_outcome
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
        assert source_after.run(scenario.run_id) == source_before.run(scenario.run_id)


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
        assert after.record.goal_signature == before.record.goal_signature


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


async def _fail_goal(scenario, receipt, *, exit_code):
    await scenario.opened.conversation.dispatch_pending_context_conversation(
        receipt.context_id
    )
    target = await scenario.opened.contexts.snapshot(receipt.context_id)
    (execution,) = target.runs
    execution_id = execution.invocation.run_id
    step_id = await start_native_run(scenario.opened, receipt.context_id, execution_id)
    started = await scenario.opened.contexts.snapshot(receipt.context_id)
    source = RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("test:target-terminal"),
    )
    failure = RunFailure(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary="No usable result"),
        agent_sentence="No usable result",
        exit_code=exit_code,
    )
    await scenario.opened.commands.submit(
        receipt.context_id,
        Command(
            command_id=CommandId("target-failed"),
            name=RECORD_STEP_EXIT,
            data=RecordStepExit(
                context_id=receipt.context_id,
                run_id=execution_id,
                step_id=step_id,
                attempt=started.run(execution_id).attempt,
                terminal=StepTerminal(
                    kind=StepTerminalKind.ERROR,
                    output=None,
                    error=StepError(
                        category=failure.category,
                        developer=DeveloperDiagnostic(
                            summary=failure.developer.summary
                        ),
                        agent_sentence=failure.developer.summary,
                        location="test:child-goal-failed",
                    ),
                ),
                transition=RunFail(
                    error=failure, origin=RunFailureClaimOrigin.AGENT_CLAIMED
                ),
                message_id=MessageId("target-failed"),
                occurred_at=OccurredAt(13),
                source=source,
            ),
        ),
        deadline=actor_test_deadline(),
    )


class _InputProcess(SandboxProcessContext):
    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.reports.append(report)


class _InputSandbox(SandboxCtxBus):
    def __init__(self, scenario, *, context_id=None, run_id=None):
        self.scenario = scenario
        bound_context_id = scenario.context_id if context_id is None else context_id
        bound_run_id = scenario.run_id if run_id is None else run_id
        process = _InputProcess(
            patch={},
            workdir=str(scenario.root),
            context_id=bound_context_id,
            run_id=bound_run_id,
            runtime_identity=derive_run_runtime_identity(
                bound_context_id, bound_run_id, 1
            ),
        )
        process.reports = []
        process.begin_step_identity(
            step_id=scenario.step_id,
            step_index=StepSeq(0),
            first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
        )
        super().__init__(process)
        self.transfers: dict[str, PythonValueGraph] = {}
        self.normalizer = PythonValueSandboxSyscallArgumentNormalizer(
            repository=scenario.values,
            transfer_reader=self,
            clock=lambda: OccurredAt(7),
        )

    def export_python_value(self, value: object) -> PythonValueTransfer:
        uid = f"transfer-{len(self.transfers)}"
        self.transfers[uid] = encoded_python_value(value)
        return PythonValueTransfer(shared_memory_uid=uid)

    async def consume_python_value_transfer(self, uid: str) -> PythonValueGraph:
        return self.transfers.pop(uid)

    async def sys_call(self, op: str, args=None):
        operation_id = OperationId(f"tool:{self.scenario.counter + 1}")
        raw = SandboxSyscallRequest(
            operation_id=operation_id,
            step_id=self.scenario.step_id,
            deadline_at=OccurredAt(30),
            name=SyscallName(op),
            arguments=args or {},
        )
        normalized = await self.normalizer.normalize(raw, admit=True)
        assert isinstance(normalized.arguments, dict)
        caller = await self.scenario.record(
            op, normalized.arguments, operation_id=operation_id
        )
        assert self.run_id is not None
        bound = caller.model_copy(
            update={"context_id": self.context_id, "run_id": self.run_id}
        )
        if op == ContextHostOperation.CANCEL.value:
            return await self.scenario.control.control(
                bound,
                context_id=ContextId(normalized.arguments["context_id"]),
                action=ContextControlAction.CANCEL,
            )
        requested = ContextCreateAdmission.model_validate(normalized.arguments)
        return (
            await self.scenario.admission(bound, requested, ContextHostOperation.CREATE)
        ).model_dump(mode="json")


async def test_creation_inputs_are_registered_from_absolute_capability_paths(tmp_path):
    async with _scenario(tmp_path) as scenario:
        projection = await scenario.projection()
        source = projection.workdir / "input.csv"
        source.write_bytes(b"symbol,usd\nBTC,59900\n")
        tool = AgentCreateTool()
        tool.setup(_InputSandbox(scenario))
        handle = await tool("Read the input", files=[str(source)])
        target = await scenario.opened.contexts.snapshot(handle.context_id)
        run = target.record.goal_signature
        assert len(run.inputs) == 1
        resource_id = run.inputs[0]
        assert (
            scenario.resources(handle.context_id).read(resource_id)
            == source.read_bytes()
        )
        assert target.resources.require(resource_id).media_type == "text/csv"


async def test_creation_inputs_refuse_a_path_that_escapes_the_context_projection(
    tmp_path: Path,
) -> None:
    async with _scenario(tmp_path) as scenario:
        await scenario.projection()
        outside = tmp_path / "secret.txt"
        outside.write_text("private")
        tool = AgentCreateTool()
        tool.setup(_InputSandbox(scenario))
        before = scenario.opened.instance.state.contexts
        with pytest.raises((ValueError, PermissionError)):
            await tool("Read the input", files=[str(outside)])
        assert scenario.opened.instance.state.contexts == before


@pytest.mark.parametrize("invalid", ["duplicate", "relative", "empty", "missing"])
async def test_all_input_paths_are_validated_before_a_child_or_resource_is_written(
    tmp_path, invalid
):
    async with _scenario(tmp_path) as scenario:
        projection = await scenario.projection()
        valid = projection.workdir / "valid.txt"
        valid.write_text("valid")
        other = {
            "duplicate": str(valid),
            "relative": "valid.txt",
            "empty": "",
            "missing": str(projection.workdir / "missing.txt"),
        }[invalid]
        tool = AgentCreateTool()
        tool.setup(_InputSandbox(scenario))
        before = scenario.opened.instance.state.contexts
        resources = (
            await scenario.opened.contexts.snapshot(scenario.context_id)
        ).resources
        with pytest.raises((ValueError, PermissionError, FileNotFoundError)):
            await tool("Read inputs", files=[str(valid), other])
        assert scenario.opened.instance.state.contexts == before
        assert (
            await scenario.opened.contexts.snapshot(scenario.context_id)
        ).resources == resources


@pytest.mark.parametrize("source_state", ["changed", "absent"])
async def test_input_order_is_retained_and_exact_retry_reuses_resources(
    tmp_path, source_state
):
    async with _scenario(tmp_path) as scenario:
        projection = await scenario.projection()
        first = projection.workdir / "first.txt"
        second = projection.workdir / "second.txt"
        first.write_text("first")
        second.write_text("second")
        requested = scenario.requested(files=(str(second), str(first)))
        caller, receipt, run = await scenario.invoke(requested)
        target_resources = scenario.resources(receipt.context_id)
        assert [target_resources.read(resource_id) for resource_id in run.inputs] == [
            b"second",
            b"first",
        ]
        before = await scenario.opened.contexts.snapshot(receipt.context_id)
        if source_state == "absent":
            first.unlink()
            second.unlink()
        else:
            first.write_text("changed first")
            second.write_text("changed second")
        assert (
            await scenario.admission(caller, requested, ContextHostOperation.CREATE)
            == receipt
        )
        assert await scenario.opened.contexts.snapshot(receipt.context_id) == before
        assert [target_resources.read(resource_id) for resource_id in run.inputs] == [
            b"second",
            b"first",
        ]
        with pytest.raises(ContextAccessDenied):
            await scenario.admission(
                caller,
                requested.model_copy(
                    update={"files": tuple(reversed(requested.files))}
                ),
                ContextHostOperation.CREATE,
            )
        assert await scenario.opened.contexts.snapshot(receipt.context_id) == before


@pytest.mark.parametrize("owner", ["context", "run"])
async def test_public_input_admission_refuses_a_foreign_runtime_owner(tmp_path, owner):
    async with _scenario(tmp_path) as scenario:
        projection = await scenario.projection()
        valid = projection.workdir / "valid.txt"
        valid.write_text("valid")
        _, child, _ = await scenario.invoke(scenario.requested())
        sandbox = _InputSandbox(
            scenario,
            context_id=child.context_id if owner == "context" else None,
            run_id=scenario.run_id if owner == "context" else RunId("foreign"),
        )
        tool = AgentCreateTool()
        tool.setup(sandbox)
        before = scenario.opened.instance.state.contexts
        with pytest.raises(ContextAccessDenied):
            await tool("Read inputs", files=[str(valid)])
        assert scenario.opened.instance.state.contexts == before


async def _unrelated(scenario):
    response = await scenario.opened.client.post(
        "/api/v1/contexts",
        headers={"Idempotency-Key": "unrelated-source"},
        json={"goal": "Unrelated", "spec": {"model_id": "model", "mcp_servers": []}},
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
        signatures = {}
        for context_id, work_bytes, private_bytes in (
            (first_id, b"first-workspace", b"first-private"),
            (second_id, b"second-workspace", b"second-private"),
        ):
            state = await scenario.opened.contexts.snapshot(context_id)
            signatures[context_id] = state.record.goal_signature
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
            assert state.record.goal_signature == signatures[context_id]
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


async def test_context_goal_failure_retains_the_typed_exit_code_through_its_recorded_wire(
    tmp_path,
):
    async with _scenario(tmp_path) as scenario:
        caller, receipt, signature = await scenario.invoke(scenario.requested())
        await _fail_goal(scenario, receipt, exit_code=9)
        target = await scenario.opened.contexts.snapshot(receipt.context_id)
        failed = target.record.goal_outcome
        assert isinstance(failed, ContextGoalFailed)
        owner = await scenario.opened.contexts.snapshot(caller.context_id)
        operation = owner.operations.require(caller.operation_id)
        completion = plan_context_goal_completion(
            receipt.context_id, signature, failed, operation
        )
        operations = NativeOperationState(operations=(operation,))
        messages = decide_record_failure(
            completion.data,
            operations,
            visible_payload=HandleReady.model_validate(completion.data.visible_payload),
        )
        operations = reduce_syscall_message(operations, messages[0])
        outcome = lookup_recorded_outcome(operations, operation.operation_id)
        context = Mock(spec=ISandboxCtx)
        context.execution_mode = "agent_step"
        context.tool_docs_snapshot = None
        context.sys_call = AsyncMock(return_value=outcome.model_dump(mode="json"))
        set_sandbox_ctx(context)
        set_tool_invoker(direct_tool_invoker())
        try:
            with pytest.raises(OperationFailed) as raised:
                await AgentHandle(**receipt.model_dump()).result()
        finally:
            set_sandbox_ctx(None)
            set_tool_invoker(invoke_visible_tool_async)
        failure = RunFailure.model_validate(raised.value.error.details)
        assert failure == failed.error
        assert failure.exit_code == 9
        assert raised.value.error.code == "run_failure"


pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]
