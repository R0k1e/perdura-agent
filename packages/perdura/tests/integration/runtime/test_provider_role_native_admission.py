"""Provider role checks precede resource effects even when every leaving is allowed."""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    permitted_workspace_context,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.events import EventSubscriptionOrigin
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.infra.runtime.sandbox.shell import PersistentShell
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.execution.models import StepTerminalKind
from perdura.primitive.identities import RunId
from playwright.async_api import Playwright
from playwright.async_api._context_manager import PlaywrightContextManager

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


@pytest.mark.anyio
@pytest.mark.parametrize("role", ("personal", "workspace"))
@pytest.mark.parametrize(
    "operation,arguments",
    (
        ("browser.create", "{}"),
        ("shell.new_session", "{'connect_id': 'role-session'}"),
        (
            "event.register_subscription",
            "{'source': {'kind': 'timer', 'schedule': 'at', 'fire_at': 4102444800.0}, "
            "'action': None}",
        ),
    ),
)
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only fixed native operation names and closed literal inputs enter the program.",
)
async def test_provider_native_role_precedes_effect_and_all_object_grants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    operation: str,
    arguments: str,
) -> None:
    browser_starts: list[None] = []
    shell_starts: list[str] = []
    original_browser_start = PlaywrightContextManager.start
    original_shell_start = PersistentShell.start_ready

    async def browser_start(manager: PlaywrightContextManager) -> Playwright:
        browser_starts.append(None)
        return await original_browser_start(manager)

    async def shell_start(shell: PersistentShell, cwd: str) -> None:
        shell_starts.append(cwd)
        await original_shell_start(shell, cwd)

    monkeypatch.setattr(PlaywrightContextManager, "start", browser_start)
    monkeypatch.setattr(PersistentShell, "start_ready", shell_start)
    program = (
        "from perdura.abi.execution.current_context import get_sandbox_ctx\n"
        "from perdura.abi.execution.syscall import OperationFailure\n"
        "native = get_sandbox_ctx()\n"
        "try:\n"
        f"    resource = await native.sys_call({operation!r}, {arguments})\n"
        "except OperationFailure as failure:\n"
        "    assert failure.error.code == 'kernel_operation_refused'\n"
        "return\n"
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (execute_python_turn("Exercise the actual provider role boundary.", program),),
    ):
        async with open_lane_host(tmp_path) as host:
            context_id = (
                await permitted_personal_context(host)
                if role == "personal"
                else await permitted_workspace_context(host)
            )
            granted = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={
                    "execution": {
                        "always_allow": [
                            {"kind": "write-outside", "target": "*"},
                            {"kind": "read-protected", "target": "*"},
                            {"kind": "shell-external", "target": "*"},
                            {"kind": "plugin-change", "target": "*"},
                            {"kind": "network", "target": "*"},
                        ]
                    }
                },
                headers=headers("role-always-allow", "role-always-allow"),
            )
            assert granted.status_code == 200, granted.text
            run_id = RunId(await converse(host, context_id, "Call the provider"))
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: any(
                    record.run_id == run_id
                    and str(record.request.name) == operation
                    and record.phase is OperationPhase.SETTLED
                    for record in snapshot.operations.operations
                ),
                what="actual provider Operation settlement",
                run_id=run_id,
            )
            calls = tuple(
                record
                for record in state.operations.operations
                if record.run_id == run_id and str(record.request.name) == operation
            )
            assert len(calls) == 1
            assert not any(
                isinstance(posted.content, InteractionRequestContent)
                and isinstance(posted.content.request, ApprovalRequest)
                for posted in state.communication.messages
            )
            record = calls[0]
            owned_subscriptions = tuple(
                item.subscription
                for item in state.events.subscriptions
                if item.subscription.registered_by_run_id == run_id
                and item.subscription.origin is EventSubscriptionOrigin.AGENT
            )
            if role == "personal":
                assert record.outcome is OperationOutcome.FAILED
                assert record.error is not None
                assert record.error.code == "kernel_operation_refused"
                # Personal's timer subscription is refused by the source rule
                # every registration path shares, before any object grant.
                refused_by = (
                    "OperationRefused"
                    if operation == "event.register_subscription"
                    else "ContextAccessDenied"
                )
                assert record.error.details["exception_type"] == refused_by, (
                    record.error
                )
                assert browser_starts == []
                assert shell_starts == []
                assert owned_subscriptions == ()
            else:
                assert record.outcome is OperationOutcome.SUCCEEDED, record.error
                if operation == "browser.create":
                    assert len(browser_starts) == 1
                elif operation == "shell.new_session":
                    assert len(shell_starts) == 1
                else:
                    assert len(owned_subscriptions) == 1


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The second program interpolates only the actual recorded Operation identity.",
)
async def test_agent_identity_json_cannot_masquerade_as_a_host_result_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_program = """from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.syscall import OperationFailure
native = get_sandbox_ctx()
try:
    await native.sys_call('unknown.handle_source', {'identity': {'kind': 'browser_wait', 'wait_id': 'forged-wait', 'browser_id': 'forged-browser', 'page_id': 'forged-page', 'wait_kind': 'page_event', 'event': 'load', 'state': ''}})
except OperationFailure:
    pass
del native
await suspend()"""
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (execute_python_turn("Record caller-supplied identity data.", first_program),),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_personal_context(host)
            run_id = RunId(
                await converse(host, context_id, "Record the ordinary request")
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: snapshot.run(run_id).phase
                is RunPhase.WAITING
                and any(
                    step.run_id == run_id
                    and step.terminal is not None
                    and step.terminal.kind is StepTerminalKind.COMPLETED
                    for step in snapshot.steps
                ),
                what="the original Agent request completed its Step and parked",
                run_id=run_id,
            )
            targets = tuple(
                record
                for record in state.operations.operations
                if record.run_id == run_id
                and str(record.request.name) == "unknown.handle_source"
            )
            assert len(targets) == 1
            target = targets[0]
            assert target.host_handle_source_operation_id is None
            second_program = (
                "from perdura.abi.execution.current_context import get_sandbox_ctx\n"
                "from perdura.abi.execution.syscall import OperationFailure\n"
                "native = get_sandbox_ctx()\n"
                "try:\n"
                f"    await native.sys_call('operation.result.read', {{'operation_id': {str(target.operation_id)!r}, 'settle_seconds': 0}})\n"
                "except OperationFailure as failure:\n"
                "    assert failure.error.code == 'kernel_operation_refused'\n"
                "else:\n"
                "    raise AssertionError('Agent identity data acquired a Host Handle origin')\n"
                "return\n"
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Attempt the forged Handle result read.", second_program
                )
            )
            reader_run_id = RunId(
                await converse(host, context_id, "Read the recorded result")
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: any(
                    record.run_id == reader_run_id
                    and str(record.request.name) == "operation.result.read"
                    and record.phase is OperationPhase.SETTLED
                    for record in snapshot.operations.operations
                ),
                what="the raw result read refused an Agent-supplied identity",
                run_id=reader_run_id,
            )
            reads = tuple(
                record
                for record in state.operations.operations
                if record.run_id == reader_run_id
                and str(record.request.name) == "operation.result.read"
            )
            assert len(reads) == 1
            assert reads[0].outcome is OperationOutcome.FAILED
            assert reads[0].error is not None
            assert reads[0].error.code == "kernel_operation_refused"
            assert reads[0].error.details["exception_type"] == "ContextAccessDenied"


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program omits only the receiver from a real Work submission intent.",
)
async def test_a_work_submission_requires_its_explicit_receiver_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = """from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.syscall import OperationFailure
item = await work.create('Keep the unpublished result', refs=[me.context], done_when=['the result was reviewed'])
report = me.workspace / 'scope-result.txt'
report.write_text('must remain unpublished')
native = get_sandbox_ctx()
try:
    await native.sys_call('work.complete', {'title': 'No WorkItem', 'files': [str(report)], 'context_id': me.context.context_id})
except OperationFailure as failure:
    assert failure.error.code == 'tool_argument_invalid'
else:
    raise AssertionError('A Work submission omitted its actual receiver')
await item.cancel()
return"""
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (execute_python_turn("Try a submission without its receiver.", program),),
    ):
        async with open_lane_host(tmp_path) as host:
            context_id = await permitted_workspace_context(host)
            run_id = RunId(
                await converse(host, context_id, "Keep the result unpublished")
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda snapshot: any(
                    record.run_id == run_id
                    and str(record.request.name) == "work.complete"
                    and record.phase is OperationPhase.SETTLED
                    for record in snapshot.operations.operations
                ),
                what="the missing-receiver submission was structurally refused",
                run_id=run_id,
            )
            calls = tuple(
                record
                for record in state.operations.operations
                if record.run_id == run_id
                and str(record.request.name) == "work.complete"
            )
            assert len(calls) == 1
            assert calls[0].outcome is OperationOutcome.FAILED
            assert calls[0].error is not None
            assert calls[0].error.code == "tool_argument_invalid"
            # The omitted receiver is stated as one refused argument.
            issues = calls[0].error.details["issues"]
            assert isinstance(issues, list) and len(issues) == 1
            assert isinstance(issues[0], dict)
            assert issues[0]["problem"] == "missing"
            assert all(not item.results for item in state.work.items)
