"""Live namespace recovery keeps current Context/Run Handle authority."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.resource_authorities import NO_RESOURCE_AUTHORITIES
from helpers.run_canonical_code import CanonicalStateReader
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.handle_status import ReferenceState, SessionState
from perdura.infra.runtime.execution.live_step_execution import LiveAgentStepExecution
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase, WorkState
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
)
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationAvailability,
    NamespaceGenerationPayload,
    NamespaceRestorePayload,
    dump_namespace,
    load_namespace,
)
from perdura.kernel.execution.namespace_transport import encode_generation
from perdura.kernel.execution.namespace_value_graph import load_value_graph
from perdura.plugins.builtin.browser.browser import PageHandle
from perdura.plugins.builtin.browser.input_devices import (
    INPUT_HANDLE_CLASSES,
    KeyboardHandle,
)
from perdura.plugins.builtin.shell.driver import ShellSessionHandle
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.primitive.identities import MessageId, RunId, StepId, WorkItemId

_CONTEXT_ID = LONG_CONTEXT_ID
_RUN_ID = RunId("run-0")
_WORK_ITEM_ID = WorkItemId("work-confirmation")
_SHELL_PATH = "shell_session"
_WORK_PATH = "work_item"


class _Sandbox:
    """The replacement sandbox installs the actual restored namespace objects."""

    def __init__(self, root: Path) -> None:
        self.restored: NamespaceRestorePayload | None = None
        self.namespace = TaskExecutionNamespace(
            SandboxProcessContext(
                patch={},
                workdir=str(root),
                context_id=_CONTEXT_ID,
                run_id=_RUN_ID,
                runtime_identity=derive_run_runtime_identity(_CONTEXT_ID, _RUN_ID, 1),
            ),
        )

    async def start(self) -> None:
        return None

    async def restore_namespace(self, payload: bytes) -> None:
        decoded = load_namespace(payload)
        if not isinstance(decoded, NamespaceRestorePayload):
            raise AssertionError(f"unexpected restore payload={decoded!r}")
        self.restored = decoded
        handles = self.namespace.build_restored_handles(decoded.handles)
        restored = load_value_graph(
            decoded.value_graph or dump_namespace({}),
            current_namespace=self.namespace,
            restored_handles=dict(handles),
        )
        self.namespace.restore_durable_items(restored.items)
        self.namespace.install_restored_handles(
            handles, placed_paths=restored.placed_paths
        )


class _UnusedResolver:
    async def resolve(self, execution, snapshot, deadline):
        raise AssertionError("restore must not resolve a Step input")

    async def prepare(self, execution: object) -> None:
        del execution

    async def resolve_recorded_if_present(self, execution):
        raise AssertionError("restore must not resolve a Step input")


class _UnusedPreparation:
    async def resolve(self, execution):
        raise AssertionError("restore must not prepare a Step runtime")


async def _unused_syscall(request):
    raise AssertionError("restore must not issue a syscall")


def _state() -> ContextState:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    return state.model_copy(
        update={
            "work": WorkState(
                items=(
                    WorkItemRecord(
                        work_item_id=_WORK_ITEM_ID,
                        context_id=_CONTEXT_ID,
                        created_by_run_id=_RUN_ID,
                        created_from_step_id=StepId("run-0:step-0"),
                        goal="Confirm the saved proposal.",
                        phase=WorkPhase.ACTIVE,
                    ),
                )
            )
        }
    )


def _runtime(state: ContextState, sandbox: _Sandbox) -> LiveAgentStepExecution:
    reader = CanonicalStateReader(state)
    return LiveAgentStepExecution(
        goal_grants=GoalApprovalGrants(),
        run=state.run(_RUN_ID),
        handle_classes=HANDLE_CLASS_REGISTRY,
        input_resolver=_UnusedResolver(),
        sandbox=sandbox,
        syscall_handler=_unused_syscall,
        step_runtime_preparation=_UnusedPreparation(),
        context_state=reader,
        handle_authorities=context_state_durable_control_authorities(
            reader, _CONTEXT_ID, _RUN_ID, messages=reader
        ),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        clock=lambda: 1.0,
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
    )


@pytest.fixture(autouse=True)
def _declared_handle_classes() -> None:
    for handle_class in (
        AgentHandle,
        ShellSessionHandle,
        WorkItemHandle,
        PageHandle,
        *INPUT_HANDLE_CLASSES,
    ):
        HANDLE_CLASS_REGISTRY.register_class(handle_class)


@pytest.mark.anyio
async def test_replacement_restores_work_and_resource_handles_without_dropping_values(
    tmp_path: Path,
) -> None:
    first = TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir=str(tmp_path / "runtime-a"),
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            runtime_identity=derive_run_runtime_identity(_CONTEXT_ID, _RUN_ID, 1),
        ),
    )
    first[_WORK_PATH] = WorkItemHandle(
        context_id=_CONTEXT_ID,
        work_item_id=_WORK_ITEM_ID,
        goal="Confirm the old snapshot.",
        phase=WorkPhase.READY.value,
    )
    first[_SHELL_PATH] = ShellSessionHandle(
        session_id="shell-session-1",
        workdir=str(tmp_path / "runtime-a"),
    )
    first["devices"] = {
        "keyboard": PageHandle(browser_id="browser", page_id="page").keyboard
    }
    first["proposal"] = {"path": "draft.html", "saved": True}
    generation = NamespaceGenerationPayload(
        availability=NamespaceGenerationAvailability.AVAILABLE,
        value_graph=first.durable_value_graph().dump.skeleton,
        handle_bindings=first.handle_bindings(),
        observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
    )

    state = _state()
    sandbox = _Sandbox(tmp_path / "runtime-b")
    runtime = _runtime(state, sandbox)
    await runtime.restore_namespace(
        encode_generation(generation),
        MessageId("terminal"),
        expected_step_terminal_message_id=MessageId("terminal"),
        environment_replaced=False,
    )

    assert sandbox.restored is not None
    assert sandbox.restored.value_graph is not None
    work_item = sandbox.namespace[_WORK_PATH]
    assert isinstance(work_item, WorkItemHandle)
    assert work_item.reference is ReferenceState.PRESENT
    assert work_item.phase == WorkPhase.ACTIVE.value
    assert work_item.goal == "Confirm the saved proposal."

    shell = sandbox.namespace[_SHELL_PATH]
    assert isinstance(shell, ShellSessionHandle)
    assert shell.reference is ReferenceState.UNKNOWN
    assert shell.session is SessionState.OPEN
    assert sandbox.namespace["proposal"] == {"path": "draft.html", "saved": True}

    devices = sandbox.namespace["devices"]
    assert isinstance(devices, dict)
    keyboard = devices["keyboard"]
    assert isinstance(keyboard, KeyboardHandle)
    assert keyboard.identity_data() == {"browser_id": "browser", "page_id": "page"}
