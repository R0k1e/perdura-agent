"""Recovered activation and session projection for one Context-owned Run.

Every test drives the real live namespace object that the sandbox installs
(`TaskExecutionNamespace`) and the real serializable activation payload
(`StepRuntimePreparation`). No projection is re-implemented here.
"""

from __future__ import annotations

import builtins
import math
from enum import Enum, unique
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.python_values import encoded_python_value
from helpers.resource_authorities import NO_RESOURCE_AUTHORITIES
from helpers.run_canonical_code import CanonicalStateReader
from helpers.runtime_context import runtime_context
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.handle_status import ReferenceState
from perdura.abi.tool.visible_handles import UserChannelHandle
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
    plan_handle_recovery,
)
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_state import StepRuntimePreparation
from perdura.kernel.execution.namespace_value_graph import load_value_graph
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.primitive.identities import (
    MessageId,
    RunId,
    RuntimeComponentId,
    StepId,
)

_RESERVED_RUNTIME_NAMES = frozenset({"me"})
_CONTEXT_ID = LONG_CONTEXT_ID
_RUN_ID = RunId("run-0")
_RUNTIME_HANDLE_PATHS = frozenset({"me.dashboard", "me.context"})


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


@unique
class NamespaceValueKind(Enum):
    """The value shapes an Agent can bind to a public namespace name."""

    PLAIN = "plain"
    HANDLE = "handle"
    FUNCTION = "function"
    MODULE = "module"


def _user_function(value: int) -> int:
    """Module-level user function that survives source recovery."""

    return value + 1


def _namespace(workdir: Path) -> TaskExecutionNamespace:
    kernel: dict[str, object] = {"__builtins__": builtins}
    return TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir=str(workdir),
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            runtime_identity=derive_run_runtime_identity(_CONTEXT_ID, _RUN_ID, 1),
        ),
        kernel_ns=kernel,
    )


def _preparation(
    workdir: Path, *, step: int, **overrides: object
) -> StepRuntimePreparation:
    native = runtime_context(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=StepId(f"run-0:step-{step}"),
        step_index=step,
    ).decode()
    preparation = StepRuntimePreparation.from_context(
        native,
        user_root=workdir,
        workdir=workdir,
        shared=workdir / "shared",
        arguments=encoded_python_value({"topic": "risk"}),
        return_contract=None,
    )
    payload = preparation.model_dump(mode="python")
    payload.update(overrides)
    return StepRuntimePreparation.model_validate(payload)


def _session_handle(session_id: str) -> IMSessionHandle:
    return IMSessionHandle(
        platform="dashboard",
        name="default",
        session_id=session_id,
        channel_id=f"ui:{session_id}",
        owner_context_id=_CONTEXT_ID,
        status="attached",
        title="Dashboard",
        display_name="Dashboard",
    )


def _work_item_handle(
    *,
    reference: ReferenceState = ReferenceState.PRESENT,
) -> WorkItemHandle:
    handle = WorkItemHandle(
        work_item_id="work:greeting",
        context_id=_CONTEXT_ID,
        goal="Greet the user.",
        done_when=None,
        phase="ready",
    )
    handle.reference = reference
    return handle


def _visible_message(
    message_id: str, *, reply_to: str | None = None
) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(message_id),
            name=MessageName("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId(f"actor:context:{_CONTEXT_ID}"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
            reply_to=MessageId(reply_to) if reply_to is not None else None,
        ),
        data={},
    )


def _build_value(kind: NamespaceValueKind) -> object:
    if kind is NamespaceValueKind.PLAIN:
        return {"value": 123}
    if kind is NamespaceValueKind.HANDLE:
        return _session_handle("session-property")
    if kind is NamespaceValueKind.FUNCTION:
        return _user_function
    return math


async def test_fresh_and_resumed_activation_expose_the_same_public_names(
    tmp_path: Path,
) -> None:
    fresh = _namespace(tmp_path)
    fresh.prepare_step_runtime(_preparation(tmp_path, step=0))
    fresh["answer"] = {"value": 42}
    fresh["live"] = _session_handle("session-1")
    fresh["helper"] = _user_function

    resumed = _namespace(tmp_path)
    reader = CanonicalStateReader(
        long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    )
    plan = await plan_handle_recovery(
        fresh.handle_bindings(),
        handle_classes=HANDLE_CLASS_REGISTRY,
        authorities=context_state_durable_control_authorities(
            reader, _CONTEXT_ID, _RUN_ID, messages=reader
        ),
        resource_authority_index=NO_RESOURCE_AUTHORITIES,
        context_id=_CONTEXT_ID,
        chain=contribution_owner_chain(context_lineage=(_CONTEXT_ID,)),
    )
    handles = resumed.build_restored_handles(plan.handles)
    restored = load_value_graph(
        fresh.durable_value_graph().dump.skeleton,
        current_namespace=resumed,
        restored_handles=dict(handles),
    )
    resumed.restore_durable_items(restored.items)
    resumed.install_restored_handles(handles, placed_paths=restored.placed_paths)
    resumed.prepare_step_runtime(_preparation(tmp_path, step=1))

    assert resumed.public_name_set() == fresh.public_name_set()
    assert "me" in resumed.public_name_set()
    assert set(resumed.durable_items()) == set(fresh.durable_items())
    assert resumed["answer"] == {"value": 42}
    helper = resumed["helper"]
    assert callable(helper)
    assert helper(41) == 42
    session = resumed["live"]
    assert isinstance(session, IMSessionHandle)
    assert (session.platform, session.name, session.session_id) == (
        "dashboard",
        "default",
        "session-1",
    )
    assert session.owner_context_id == _CONTEXT_ID
    assert session.reference is ReferenceState.UNKNOWN
    observed = resumed.observe_data_plane(
        step_id=StepId("run-0:step-1"),
        value_limit=200,
        hard_limit_bytes=0,
        top_n=8,
    )
    assert {row.public_path for row in observed.functions} == {"helper"}
    by_path = {row.public_path: row for row in observed.handles}
    assert by_path["live"].state.reference is ReferenceState.UNKNOWN
    assert by_path["live"].handle_type == "IMSessionHandle"
    assert by_path["me.dashboard"].handle_type == "UserChannelHandle"
    assert by_path["me.context"].handle_type == "AgentHandle"


def test_mailbox_snapshot_round_trips_through_json_safe_state(tmp_path: Path) -> None:
    preparation = _preparation(
        tmp_path,
        step=3,
        mailbox=(_visible_message("message-1"), _visible_message("message-2")),
    )

    restored = StepRuntimePreparation.model_validate(
        preparation.model_dump(mode="json")
    )

    assert restored.mailbox == preparation.mailbox
    assert tuple(message.meta.message_id for message in restored.mailbox) == (
        MessageId("message-1"),
        MessageId("message-2"),
    )


def test_underscore_bindings_are_included_and_runtime_names_are_not(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["answer"] = {"value": 42}
    namespace["_scratch"] = "run scoped"

    durable = namespace.durable_items()
    observation = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        value_limit=200,
        hard_limit_bytes=0,
        top_n=8,
    )
    observed = {row.public_path for row in observation.variables}

    assert set(durable) == {"_scratch", "answer"}
    assert observed == {"_scratch", "answer"}
    assert durable["_scratch"] == "run scoped"


@given(
    entries=st.lists(
        st.tuples(
            st.text(
                alphabet=st.characters(whitelist_categories=("Ll", "Lu")),
                min_size=1,
                max_size=8,
            ).filter(lambda name: name not in _RESERVED_RUNTIME_NAMES),
            st.sampled_from(tuple(NamespaceValueKind)),
        ),
        min_size=0,
        max_size=8,
        unique_by=lambda pair: pair[0],
    ),
)
def test_every_visible_namespace_entry_lands_in_exactly_one_bucket(
    entries: list[tuple[str, NamespaceValueKind]],
) -> None:
    with TemporaryDirectory(prefix="namespace-buckets-") as temporary_root:
        workdir = Path(temporary_root)
        namespace = _namespace(workdir)
        namespace.prepare_step_runtime(_preparation(workdir, step=0))
        for name, kind in entries:
            namespace[name] = _build_value(kind)

        observation = namespace.observe_data_plane(
            step_id=StepId("step-1"),
            value_limit=200,
            hard_limit_bytes=0,
            top_n=8,
        )
        placed = [
            *(row.public_path for row in observation.functions),
            *(row.public_path for row in observation.handles),
            *(row.public_path for row in observation.variables),
        ]

        assert len(placed) == len(set(placed))
        assert set(placed) - _RUNTIME_HANDLE_PATHS == set(namespace.durable_items())
        assert _RUNTIME_HANDLE_PATHS <= set(placed)
        for name, kind in entries:
            expected_bucket = {
                NamespaceValueKind.FUNCTION: {
                    row.public_path for row in observation.functions
                },
                NamespaceValueKind.HANDLE: {
                    row.public_path for row in observation.handles
                },
                NamespaceValueKind.PLAIN: {
                    row.public_path for row in observation.variables
                },
                NamespaceValueKind.MODULE: {
                    row.public_path for row in observation.variables
                },
            }[kind]
            assert name in expected_bucket


def _observed_handle_paths(namespace: TaskExecutionNamespace) -> frozenset[str]:
    observation = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        value_limit=200,
        hard_limit_bytes=0,
        top_n=8,
    )
    return frozenset(row.public_path for row in observation.handles)


def test_a_gone_handle_is_listed_as_gone(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["finished_work"] = _work_item_handle(reference=ReferenceState.GONE)

    observation = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        value_limit=200,
        hard_limit_bytes=0,
        top_n=8,
    )
    by_path = {row.public_path: row for row in observation.handles}

    assert by_path["finished_work"].state.reference is ReferenceState.GONE


@pytest.mark.anyio
async def test_a_released_handle_is_not_listed(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["kept_work"] = _work_item_handle()
    released = _work_item_handle()
    namespace["released_work"] = released
    while_held = _observed_handle_paths(namespace)

    await released.release()

    assert _observed_handle_paths(namespace) == while_held - {"released_work"}
    assert {"kept_work", "released_work"} <= while_held


def test_running_handle_remains_in_the_live_handle_bucket(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=0))
    namespace["running_work"] = _work_item_handle()

    observation = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        value_limit=200,
        hard_limit_bytes=0,
        top_n=8,
    )
    by_path = {row.public_path: row for row in observation.handles}

    assert "running_work" in by_path
    assert by_path["running_work"].state.reference is ReferenceState.PRESENT
    assert by_path["running_work"].state.session is None
    assert by_path["running_work"].state.result is None
    assert by_path["running_work"].state.details == {
        "phase": "ready",
        "goal": "Greet the user.",
    }


def test_activation_projection_does_not_mutate_its_input(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    namespace.prepare_step_runtime(_preparation(tmp_path, step=1))
    namespace["answer"] = {"value": 42}
    namespace["live"] = _session_handle("session-1")

    names_before = namespace.public_name_set()
    durable_before = namespace.durable_items()

    first = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        value_limit=200,
        hard_limit_bytes=0,
        top_n=8,
    )
    second = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        value_limit=200,
        hard_limit_bytes=0,
        top_n=8,
    )

    assert namespace.public_name_set() == names_before
    assert namespace.durable_items() == durable_before
    assert second == first
