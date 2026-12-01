"""Native Run namespace observations and media references.

Public namespace projections are prepared from the same Context/Run/Step
identity tuple the sandbox enforces. The removed aggregate Task-history rows
are covered by native Run history and recorded-Step query tests instead.
"""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest
from helpers.python_values import encoded_python_value
from helpers.runtime_context import runtime_context
from perdura.abi.plugin.media import MediaPresentationKind
from perdura.abi.plugin.media_capabilities import (
    MediaCapability,
    MediaCapabilityRegistry,
)
from perdura.abi.plugin.media_models import MediaInputRef, MediaPlanningContext
from perdura.abi.plugin.media_planner import MediaPresentationPlanner
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.communication_message import CommunicationMessageHandle
from perdura.abi.tool.handle_status import ReferenceState
from perdura.abi.tool.visible_handles import UserChannelHandle
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_state import (
    StepRuntimePreparation,
    StepRuntimeWorkItemBinding,
)
from perdura.kernel.execution.runtime_context import StepRuntimeContext
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.primitive.identities import ContextId, RunId, StepId

_CONTEXT_ID = ContextId("context-handle-view")
_RUN_ID = RunId("run-handle-view")


@pytest.fixture(autouse=True)
def _declared_handle_classes() -> None:
    for handle_class in (
        AgentHandle,
        UserChannelHandle,
        IMSessionHandle,
        WorkItemHandle,
        PackagesHandle,
    ):
        HANDLE_CLASS_REGISTRY.register_class(handle_class)


def _namespace(workdir: Path) -> TaskExecutionNamespace:
    return TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir=str(workdir),
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            runtime_identity=derive_run_runtime_identity(_CONTEXT_ID, _RUN_ID, 1),
        ),
        kernel_ns={"__builtins__": builtins},
    )


def _preparation(
    workdir: Path,
    *,
    step: int,
    work_item_bindings: tuple[StepRuntimeWorkItemBinding, ...] = (),
) -> StepRuntimePreparation:
    portable = runtime_context(
        step_index=step,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=StepId(f"step-{step}"),
    ).decode()
    assert isinstance(portable, StepRuntimeContext)
    prepared = StepRuntimePreparation.from_context(
        portable,
        user_root=workdir,
        workdir=workdir,
        shared=workdir.parent / "shared",
        arguments=encoded_python_value({}),
        return_contract=None,
    )
    return prepared.model_copy(update={"work_item_bindings": work_item_bindings})


def _greet_binding() -> StepRuntimeWorkItemBinding:
    return StepRuntimeWorkItemBinding(
        public_name="greet",
        handle_type="WorkItemHandle",
        data={
            "work_item_id": "work:greeting",
            "context_id": str(_CONTEXT_ID),
            "goal": "Greet the user.",
            "done_when": [],
            "phase": "ready",
            "availability": "ready",
            "ref_records": [],
            "active_wait": None,
        },
    )


def _keys(value: object) -> set[str]:
    if isinstance(value, dict):
        found: set[str] = set()
        for key, item in value.items():
            found.add(str(key))
            found |= _keys(item)
        return found
    if isinstance(value, list | tuple):
        found: set[str] = set()
        for item in value:
            found |= _keys(item)
        return found
    return set()


def test_media_plan_preserves_file_and_page_references() -> None:
    planner = MediaPresentationPlanner(
        MediaCapabilityRegistry(
            (
                MediaCapability(
                    provider="probe-provider",
                    model="probe-model",
                    media_type="application/pdf",
                    supported_presentations=(MediaPresentationKind.PDF_RENDERED_PAGES,),
                ),
                MediaCapability(
                    provider="probe-provider",
                    model="probe-model",
                    media_type="image/png",
                    supported_presentations=(MediaPresentationKind.DIRECT_IMAGE,),
                ),
            )
        )
    )
    context = MediaPlanningContext(provider="probe-provider", model="probe-model")
    document = MediaInputRef(
        path="/workdir/doc.pdf",
        filename="doc.pdf",
        media_type="application/pdf",
        sha256="deadbeef",
        source_path="doc.pdf",
        page=2,
        page_count=5,
    )
    image = MediaInputRef(
        path="/workdir/shot.png",
        filename="shot.png",
        media_type="image/png",
        sha256="cafebabe",
        source_path="shot.png",
    )

    document_plan = planner.plan(document, context)
    image_plan = planner.plan(image, context)

    assert document_plan.kind is MediaPresentationKind.PDF_RENDERED_PAGES
    assert document_plan.pages == (2,)
    assert document_plan.source == document
    assert document_plan.source.page_count == 5
    assert document_plan.source.source_path == "doc.pdf"
    assert image_plan.kind is MediaPresentationKind.DIRECT_IMAGE
    assert image_plan.paths == ("/workdir/shot.png",)
    assert image_plan.source.filename == "shot.png"


def test_ambient_dashboard_projects_as_context_owned_user_channel_handle(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))

    observation = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    view = next(row for row in observation.handles if row.public_path == "me.dashboard")

    assert view.handle_type == "UserChannelHandle"
    assert type(namespace["me"].dashboard) is UserChannelHandle
    assert view.state.identity["owner_context_id"] == str(_CONTEXT_ID)


def test_handle_view_exposes_useful_public_identity(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["support_channel"] = IMSessionHandle(
        platform="dashboard",
        name="default",
        session_id="session-42",
        channel_id="ui:session-42",
        owner_context_id=_CONTEXT_ID,
        status="attached",
        title="Dashboard",
        display_name="Dashboard",
    )

    observation = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    view = next(
        row for row in observation.handles if row.public_path == "support_channel"
    )

    assert view.handle_type == "IMSessionHandle"
    assert view.state.identity["session_id"] == "session-42"
    assert view.state.details["status"] == "attached"
    assert view.state.reference is ReferenceState.PRESENT


def test_handle_view_hides_store_and_match_internals(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["memory_entry"] = CommunicationMessageHandle(
        message_id="mailbox-view-memory",
    )
    namespace["run_search"] = CommunicationMessageHandle(
        message_id="mailbox-view-1",
    )

    observation = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=2_000,
    )
    " ".join(str(row.model_dump(mode="json")) for row in observation.handles)

    for row in observation.handles:
        assert set(row.model_dump(mode="json")) == {
            "public_path",
            "handle_type",
            "lifecycle_kind",
            "state",
            "operation",
        }


def test_handle_view_clips_large_structures(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["search_results"] = [
        CommunicationMessageHandle(message_id=f"match-id-{index}")
        for index in range(50)
    ]

    observation = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    view = next(
        row for row in observation.variables if row.public_path == "search_results"
    )

    assert "len=50 handles" in view.bounded_value_excerpt
    assert len(view.bounded_value_excerpt) < 4 * 200


def test_handle_view_does_not_flatten_nested_handle_containers(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["download_handles"] = [
        ("mae_v1", CommunicationMessageHandle(message_id="query-mae-v1")),
        ("mae_v2", CommunicationMessageHandle(message_id="query-mae-v2")),
    ]

    observation = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    view = next(
        row for row in observation.variables if row.public_path == "download_handles"
    )

    assert "mae_v1" in view.bounded_value_excerpt


def test_handle_view_summary_names_types_without_recounting_state(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["search_results"] = [
        CommunicationMessageHandle(message_id=f"query-{index}") for index in range(3)
    ]

    observation = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    view = next(
        row for row in observation.variables if row.public_path == "search_results"
    )

    assert view.bounded_value_excerpt == (
        "<len=3 handles types={CommunicationMessageHandle:3}>"
    )


def test_consumed_work_handle_disappears_from_the_next_run_step_view(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(
        _preparation(tmp_path, step=0, work_item_bindings=(_greet_binding(),))
    )
    namespace["answer"] = {"value": 42}

    while_open = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    assert {row.public_path for row in while_open.handles} == {
        "me.context",
        "me.dashboard",
        "greet",
    }

    namespace.prepare_step_runtime(_preparation(tmp_path, step=1))

    after_consumption = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    assert tuple(row.public_path for row in after_consumption.handles) == (
        "me.dashboard",
        "me.context",
    )
    assert {row.public_path for row in after_consumption.variables} == {"answer"}


def test_a_gone_handle_stays_visible_and_states_that_it_is_gone(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    pending = WorkItemHandle(
        work_item_id="work:pending",
        context_id=str(_CONTEXT_ID),
        goal="Still open.",
        done_when=(),
        phase="ready",
    )
    namespace["pending_work"] = pending

    registered = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    registered_view = next(
        row for row in registered.handles if row.public_path == "pending_work"
    )
    assert "pending_work" in namespace.public_name_set()
    assert registered_view.state.reference is ReferenceState.PRESENT

    pending.reference = ReferenceState.GONE
    finished = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    finished_view = next(
        row for row in finished.handles if row.public_path == "pending_work"
    )
    assert finished_view.state.reference is ReferenceState.GONE
    assert {row.public_path for row in finished.handles} == {
        row.public_path for row in registered.handles
    }


def test_read_tracking_is_deduplicated_per_run_step(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["document_count"] = 3
    namespace["unread_variable"] = "never subscripted"

    exec("read_twice = document_count + document_count", namespace)
    assert (
        namespace.observe_data_plane(
            step_id=StepId("step-0"),
            hard_limit_bytes=0,
            top_n=5,
            value_limit=200,
        ).read_public_paths
        == ()
    )

    namespace.flush_memory_accounting(
        hard_limit_bytes=0,
        top_n=5,
        max_depth=4,
        max_nodes=200,
        full_recompute_interval_steps=0,
    )
    after_flush = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    assert after_flush.read_public_paths == ("document_count",)

    namespace.prepare_step_runtime(_preparation(tmp_path, step=1))
    namespace.flush_memory_accounting(
        hard_limit_bytes=0,
        top_n=5,
        max_depth=4,
        max_nodes=200,
        full_recompute_interval_steps=0,
    )
    quiet_step = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    assert quiet_step.read_public_paths == ()


def test_dict_c_level_lookup_bypasses_run_step_read_tracking(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["document_count"] = 3

    assert dict.get(namespace, "document_count") == 3
    assert "document_count" in namespace

    namespace.flush_memory_accounting(
        hard_limit_bytes=0,
        top_n=5,
        max_depth=4,
        max_nodes=200,
        full_recompute_interval_steps=0,
    )
    observation = namespace.observe_data_plane(
        step_id=StepId("step-0"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=200,
    )
    assert observation.read_public_paths == ()
