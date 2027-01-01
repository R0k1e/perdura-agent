"""Live namespace recovery keeps current Context/Run Handle authority."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.handle_classes import hold_handle_class
from helpers.lived_context import LivedContext, open_lived_context
from helpers.resource_authorities import NO_RESOURCE_AUTHORITIES
from helpers.stored_context import StoredContext
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.handle_status import ReferenceState, SessionState
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.context.work.item_rows import CREATE_WORK
from perdura.kernel.context.work.models import CreateWorkItem, WorkItemOrigin
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
    plan_handle_recovery,
)
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationAvailability,
    NamespaceGenerationPayload,
    NamespaceRestorePayload,
    dump_namespace,
    load_namespace,
)
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_generation,
    encode_namespace_restore,
)
from perdura.kernel.execution.namespace_value_graph import load_value_graph
from perdura.plugins.builtin.browser.browser import PageHandle
from perdura.plugins.builtin.browser.input_devices import (
    INPUT_HANDLE_CLASSES,
    KeyboardHandle,
)
from perdura.plugins.builtin.shell.driver import ShellSessionHandle
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    WorkItemId,
)

_CONTEXT_ID = ContextId("handle-recovery")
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
                runtime_identity="handle-recovery",
            ),
        )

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


async def _restore_recorded_generation(
    reader: StoredContext, sandbox: _Sandbox, payload: bytes
) -> None:
    generation = decode_generation(payload)
    recovery = await plan_handle_recovery(
        generation.handle_bindings,
        handle_classes=HANDLE_CLASS_REGISTRY,
        authorities=context_state_durable_control_authorities(
            reader, _CONTEXT_ID, messages=reader
        ),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        chain=contribution_owner_chain(context_lineage=(_CONTEXT_ID,)),
        context_id=_CONTEXT_ID,
    )
    await sandbox.restore_namespace(
        encode_namespace_restore(generation, handles=recovery.handles)
    )


async def _context_with_work(database: Path) -> LivedContext:
    """A Context whose Agent opened one WorkItem while it answered."""

    held = await open_lived_context(database, context_id=_CONTEXT_ID)
    await held.answers(await held.hears("Do it"))
    await held.happens(
        CREATE_WORK,
        CreateWorkItem(
            work_item_id=_WORK_ITEM_ID,
            context_id=_CONTEXT_ID,
            goal="Confirm the saved proposal.",
            initial_refs=(),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("work-created"),
            occurred_at=OccurredAt(held.time),
        ),
    )
    return held


@pytest.fixture(autouse=True)
def _declared_handle_classes() -> None:
    for handle_class in (
        AgentHandle,
        ShellSessionHandle,
        WorkItemHandle,
        PageHandle,
        *INPUT_HANDLE_CLASSES,
    ):
        hold_handle_class(HANDLE_CLASS_REGISTRY, handle_class)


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
            runtime_identity="handle-recovery",
        ),
    )
    first[_WORK_PATH] = WorkItemHandle(
        context_id=_CONTEXT_ID,
        work_item_id=_WORK_ITEM_ID,
        goal="Confirm the old snapshot.",
        phase=WorkPhase.ACTIVE.value,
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

    held = await _context_with_work(tmp_path / "domain.db")
    sandbox = _Sandbox(tmp_path / "runtime-b")
    try:
        await _restore_recorded_generation(held, sandbox, encode_generation(generation))
    finally:
        await held.close()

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
