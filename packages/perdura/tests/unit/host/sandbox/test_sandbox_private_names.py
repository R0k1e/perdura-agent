from __future__ import annotations

import builtins
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

from helpers.python_values import encoded_python_value
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.context import ContextRevision
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.visible_handles import UserChannelHandle
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    render_agent_data_plane_namespace_sections,
)
from perdura.kernel.execution.handle_introspection import is_handle_value
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_generation import NamespacePath
from perdura.kernel.execution.namespace_state import (
    StepContextBinding,
    StepDashboardBinding,
    StepRuntimeBinding,
    StepRuntimePreparation,
    StepRuntimeWorkItemBinding,
)
from perdura.plugins.builtin.im.im import IMConfiguredProfileHandle
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)

HANDLE_CLASS_REGISTRY.register_class(WorkItemHandle)
HANDLE_CLASS_REGISTRY.register_class(AgentHandle)
HANDLE_CLASS_REGISTRY.register_class(UserChannelHandle)
HANDLE_CLASS_REGISTRY.register_class(PackagesHandle)


class _RuntimeModule:
    _is_module = True


def _preparation(tmp_path: Path, *, step: int) -> StepRuntimePreparation:
    return StepRuntimePreparation(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        step_id=StepId(f"step-{step}"),
        endpoint_id=EndpointId("context:context-1"),
        step=StepSeq(step),
        user_root=tmp_path,
        workdir=tmp_path,
        shared=tmp_path.parent / "shared",
        started_at=OccurredAt(9.5),
        arguments=encoded_python_value({}),
        return_contract=None,
        context=StepContextBinding(
            goal="Ship",
            revision=ContextRevision(context_id=ContextId("context-1"), revision=0),
        ),
        mailbox=(),
        dashboard=StepDashboardBinding(
            session_id="task-1",
            channel_id="dashboard-1",
            context_id=ContextId("context-1"),
            owner_context_id=ContextId("context-1"),
            status="ready",
            display_name="Dashboard",
        ),
    )


def test_sandbox_globals_keeps_single_underscore_top_level_names(
    tmp_path: Path,
) -> None:
    ctx = SandboxProcessContext(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        runtime_identity="runtime-1",
        patch={},
        workdir=str(tmp_path),
    )
    ns = TaskExecutionNamespace(
        ctx,
        kernel_ns={"__builtins__": builtins, "_FinishSignal": object()},
    )

    ns["_scratch"] = 1
    ns["public_state"] = 2

    assert ns["_scratch"] == 1
    assert ns["public_state"] == 2
    assert "_scratch" in ns.public_name_set()
    assert "public_state" in ns.public_name_set()
    assert ns.durable_items()["_scratch"] == 1
    assert ns.durable_items()["public_state"] == 2
    kernel_plumbing = frozenset({"_FinishSignal"})
    assert kernel_plumbing.isdisjoint(ns.public_name_set())
    assert kernel_plumbing.isdisjoint(ns.durable_items())
    observation = ns.observe_data_plane(
        step_id=StepId("step-1"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=2_000,
    )
    assert {variable.public_path for variable in observation.variables} == {
        "_scratch",
        "public_state",
    }
    rendered = render_agent_data_plane_namespace_sections(observation)
    assert "_scratch:" in rendered.variables


def test_checkpoint_snapshot_contains_only_task_owned_durable_names(
    tmp_path: Path,
) -> None:
    ctx = SandboxProcessContext(
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        runtime_identity="runtime-1",
        patch={},
        workdir=str(tmp_path),
    )
    runtime_module = _RuntimeModule()
    ns = TaskExecutionNamespace(
        ctx,
        kernel_ns={"__builtins__": builtins, "file": runtime_module},
    )

    ns["answer"] = {"value": 42}
    ns["_scratch"] = runtime_module
    ns["_kept"] = 7

    assert ns.durable_items() == {"_kept": 7, "answer": {"value": 42}}


def test_prepared_work_item_binding_is_live_and_explicitly_observed(
    tmp_path: Path,
) -> None:
    first = TaskExecutionNamespace(
        SandboxProcessContext(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            runtime_identity="runtime-1",
            patch={},
            workdir=str(tmp_path),
        ),
        kernel_ns={"__builtins__": builtins},
    )
    preparation = _preparation(tmp_path, step=2).model_copy(
        update={
            "work_item_bindings": (
                StepRuntimeWorkItemBinding(
                    public_name="greet",
                    handle_type="WorkItemHandle",
                    data={
                        "work_item_id": "work:greeting",
                        "context_id": "context-1",
                        "goal": "Greet the user.",
                        "done_when": "",
                        "phase": "ready",
                        "availability": "ready",
                        "ref_records": [],
                        "active_wait": None,
                    },
                ),
            )
        }
    )

    first.prepare_step_runtime(preparation)

    dashboard = first["me"].dashboard
    assert isinstance(dashboard, UserChannelHandle)
    assert dashboard.channel_id == preparation.dashboard.channel_id
    assert dashboard.owner_context_id == preparation.context_id

    greet = first["greet"]
    assert isinstance(greet, WorkItemHandle)
    assert greet.work_item_id == "work:greeting"
    assert greet.phase == "ready"
    assert "greet" in first.public_name_set()
    observation = first.observe_data_plane(
        step_id=StepId("step-1"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=2_000,
    )
    assert tuple(handle.public_path for handle in observation.handles) == (
        "me.dashboard",
        "me.context",
        "greet",
    )


def test_missing_work_item_binding_removes_previous_greet(
    tmp_path: Path,
) -> None:
    namespace = TaskExecutionNamespace(
        SandboxProcessContext(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            runtime_identity="runtime-1",
            patch={},
            workdir=str(tmp_path),
        ),
        kernel_ns={"__builtins__": builtins},
    )
    binding = StepRuntimeWorkItemBinding(
        public_name="greet",
        handle_type="WorkItemHandle",
        data={
            "work_item_id": "work:greeting",
            "context_id": "context-1",
            "goal": "Greet the user.",
            "done_when": "",
            "phase": "ready",
            "availability": "ready",
            "ref_records": [],
            "active_wait": None,
        },
    )
    namespace.prepare_step_runtime(
        _preparation(tmp_path, step=1).model_copy(
            update={"work_item_bindings": (binding,)}
        )
    )
    namespace.prepare_step_runtime(_preparation(tmp_path, step=2))

    observation = namespace.observe_data_plane(
        step_id=StepId("step-2"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=2_000,
    )
    assert tuple(handle.public_path for handle in observation.handles) == (
        "me.dashboard",
        "me.context",
    )


def _open_work_item_handle() -> WorkItemHandle:
    return WorkItemHandle(
        work_item_id="work:alpha",
        context_id="context-1",
        goal="Alpha task.",
        phase="ready",
    )


def test_underscore_bind_of_an_open_work_item_is_the_public_name(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    handle = _open_work_item_handle()

    namespace["_work"] = handle

    assert namespace["_work"] is handle
    assert "_work" in namespace.public_name_set()
    observation = namespace.observe_data_plane(
        step_id=StepId("step-1"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=2_000,
    )
    assert tuple(item.public_path for item in observation.handles) == ("_work",)
    rendered = render_agent_data_plane_namespace_sections(observation)
    assert "_work:" in rendered.handles


def test_last_public_delete_of_an_open_work_item_queues_cancel(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    handle = _open_work_item_handle()
    namespace["_work"] = handle

    del namespace["_work"]

    payloads = namespace.take_pending_work_item_cancels()
    assert len(payloads) == 1
    assert payloads[0]["work_item_id"] == "work:alpha"
    assert payloads[0]["result"] == "abandoned"


def test_completed_last_public_delete_does_not_queue_cancel(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    handle = WorkItemHandle(
        work_item_id="work:done",
        context_id="context-1",
        goal="Done task.",
        phase="completed",
    )
    namespace["done_task"] = handle

    del namespace["done_task"]

    assert namespace.take_pending_work_item_cancels() == []


def test_deleting_one_of_two_public_work_item_names_does_not_cancel(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    handle = _open_work_item_handle()
    namespace["_work"] = handle
    namespace["kept"] = handle

    del namespace["_work"]

    assert namespace.take_pending_work_item_cancels() == []
    assert namespace["kept"] is handle


def test_prepare_step_runtime_skips_an_already_bound_underscore_work_item(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    handle = _open_work_item_handle()
    namespace["_work"] = handle
    binding = StepRuntimeWorkItemBinding(
        public_name="work_2",
        handle_type="WorkItemHandle",
        data={
            "work_item_id": "work:alpha",
            "context_id": "context-1",
            "goal": "Alpha task.",
            "done_when": "",
            "phase": "ready",
            "availability": "ready",
            "ref_records": [],
            "active_wait": None,
        },
    )

    namespace.prepare_step_runtime(
        _preparation(tmp_path, step=1).model_copy(
            update={"work_item_bindings": (binding,)}
        )
    )

    assert namespace["_work"] is handle


def test_handle_in_a_list_is_disclosed_at_its_subscript(tmp_path: Path) -> None:
    """MBX-011 (first_contact_disclosure.toml), scenario
    ``a_handle_in_a_list_is_disclosed``: a Handle held inside a list bound to
    a public name is observed like a directly-bound Handle, at the exact
    subscript the Agent would use to reach it.
    """

    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    namespace["profiles"] = [profile]

    observation = _observe(namespace)

    matching = [
        handle
        for handle in observation.handles
        if handle.handle_type == "IMConfiguredProfileHandle"
    ]
    assert [handle.public_path for handle in matching] == ["profiles[0]"]
    # The list itself still renders as an ordinary Variable.
    assert any(variable.public_path == "profiles" for variable in observation.variables)


def test_handle_in_a_tuple_is_disclosed_at_its_subscript(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    namespace["profiles"] = (profile,)

    observation = _observe(namespace)

    matching = [
        handle
        for handle in observation.handles
        if handle.handle_type == "IMConfiguredProfileHandle"
    ]
    assert [handle.public_path for handle in matching] == ["profiles[0]"]


def test_handle_in_a_mapping_is_disclosed_at_its_subscript(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    namespace["profiles"] = {"main": profile}

    observation = _observe(namespace)

    matching = [
        handle
        for handle in observation.handles
        if handle.handle_type == "IMConfiguredProfileHandle"
    ]
    assert [handle.public_path for handle in matching] == ["profiles['main']"]


def test_a_flat_handle_list_is_not_rendered_individually_in_handles_text(
    tmp_path: Path,
) -> None:
    """A list whose every direct element is a Handle no longer needs a
    per-element ``[Handles]`` row: ``[Variables]``'s own aggregate summary
    already states its type and count once, and first-contact disclosure now
    reads the independent, fully-recursive `handle_bindings()`/
    `namespace_handle_types` source, not this display.
    The structured observation itself is unaffected -- it still names
    ``profiles[0]``, exactly as before -- only the rendered `[Handles]` text
    changes.
    """

    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    namespace["profiles"] = [profile]

    observation = _observe(namespace)

    assert [handle.public_path for handle in observation.handles] == ["profiles[0]"]
    assert observation.flat_handle_container_public_paths == frozenset({"profiles"})
    render_agent_data_plane_namespace_sections(observation)


def test_a_flat_handle_tuple_is_not_rendered_individually_in_handles_text(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    namespace["profiles"] = (profile,)

    observation = _observe(namespace)

    assert observation.flat_handle_container_public_paths == frozenset({"profiles"})
    render_agent_data_plane_namespace_sections(observation)


def test_a_flat_handle_mapping_is_not_rendered_individually_in_handles_text(
    tmp_path: Path,
) -> None:
    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    namespace["profiles"] = {"main": profile}

    observation = _observe(namespace)

    assert observation.flat_handle_container_public_paths == frozenset({"profiles"})
    render_agent_data_plane_namespace_sections(observation)


def test_a_mixed_handle_list_is_still_rendered_individually_in_handles_text(
    tmp_path: Path,
) -> None:
    """A container mixing a Handle with a non-Handle element is not "flat":
    it keeps rendering its Handle elements individually in `[Handles]`,
    because that remains the only place their live state is visible.
    """

    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    namespace["profiles"] = [profile, "not-a-handle"]

    observation = _observe(namespace)

    assert observation.flat_handle_container_public_paths == frozenset()
    rendered = render_agent_data_plane_namespace_sections(observation)
    assert "profiles[0]: IMConfiguredProfileHandle" in rendered.handles


def test_handle_in_a_dict_of_tuples_is_found_with_its_path(tmp_path: Path) -> None:
    """A Handle nested two levels deep (dict -> tuple) is found,
    with its exact structural path and the matching rendered subscript chain
    -- not just the one level the display layer's own scan allows."""

    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    namespace["profiles"] = {"main": ("label", profile)}

    bindings = namespace.handle_bindings()

    matching = [
        binding
        for binding in bindings
        if binding.handle_type == "IMConfiguredProfileHandle"
    ]
    assert len(matching) == 1
    assert matching[0].path == ("profiles", "main", 1)
    assert matching[0].public_path == "profiles['main'][1]"


def test_handle_in_a_list_of_lists_is_found_with_its_path(tmp_path: Path) -> None:
    """A Handle nested inside a list of lists is found at depth."""

    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )

    namespace["groups"] = [[profile]]

    bindings = namespace.handle_bindings()

    matching = [
        binding
        for binding in bindings
        if binding.handle_type == "IMConfiguredProfileHandle"
    ]
    assert len(matching) == 1
    assert matching[0].path == ("groups", 0, 0)
    assert matching[0].public_path == "groups[0][0]"


def test_a_name_bound_to_the_namespace_does_not_relist_its_handles(
    tmp_path: Path,
) -> None:
    """``g = globals()`` is the namespace itself, not a container of Handles."""

    namespace = _namespace(tmp_path)
    namespace["profile"] = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )
    namespace["g"] = namespace

    observation = _observe(namespace)

    assert [handle.public_path for handle in observation.handles] == ["profile"]


def test_a_detached_handle_is_reachable_on_me_until_it_is_rebound(
    tmp_path: Path,
) -> None:
    """A restored nested Handle no container placed stays reachable on ``me``.

    Binding it under a durable name retires it from ``me.detached_handles``.
    """

    namespace = _namespace(tmp_path)
    profile = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="main"
    )
    namespace.install_restored_handles(
        ((("profiles", 0), profile),),
        placed_paths=frozenset(),
    )
    namespace.prepare_step_runtime(_preparation(tmp_path, step=1))
    me = namespace["me"]
    assert isinstance(me, StepRuntimeBinding)
    assert dict(me.detached_handles) == {"profiles[0]": profile}
    assert [binding.path for binding in namespace.handle_bindings()] == [
        ("me.detached_handles", "profiles[0]")
    ]

    namespace["kept"] = me.detached_handles["profiles[0]"]

    assert [binding.path for binding in namespace.handle_bindings()] == [("kept",)]
    namespace.prepare_step_runtime(_preparation(tmp_path, step=2))
    rebound_me = namespace["me"]
    assert isinstance(rebound_me, StepRuntimeBinding)
    assert dict(rebound_me.detached_handles) == {}


# ── Handle-binding walk over arbitrary, possibly self-referencing, values ────


def _reference_handle_paths(value: object, path: NamespacePath) -> list[NamespacePath]:
    """The naive recursive Handle-binding walk, valid only for acyclic input."""

    if is_handle_value(value):
        return [path]
    if isinstance(value, Mapping):
        return [
            found
            for key, item in value.items()
            if isinstance(key, (str, int))
            for found in _reference_handle_paths(item, (*path, key))
        ]
    if isinstance(value, (list, tuple)):
        return [
            found
            for index, item in enumerate(value)
            for found in _reference_handle_paths(item, (*path, index))
        ]
    return []


_PROFILE_HANDLES = st.builds(
    IMConfiguredProfileHandle,
    platform=st.just("telegram"),
    name=st.text(alphabet="abcdef", min_size=1, max_size=4),
)
_LEAVES = st.one_of(st.integers(), st.text(max_size=3), st.none(), _PROFILE_HANDLES)
_KEYS = st.one_of(st.text(max_size=3), st.integers(), st.none())
_TREES = st.recursive(
    _LEAVES,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.lists(children, max_size=4).map(tuple),
        st.dictionaries(_KEYS, children, max_size=4),
    ),
    max_leaves=12,
)


def _walk_namespace() -> TaskExecutionNamespace:
    return _namespace(Path(tempfile.gettempdir()))


def _binding_paths(namespace: TaskExecutionNamespace) -> list[NamespacePath]:
    return [binding.path for binding in namespace.handle_bindings()]


@given(tree=_TREES)
def test_handle_bindings_of_an_acyclic_value_match_the_naive_walk(
    tree: object,
) -> None:
    namespace = _walk_namespace()
    namespace["tree"] = tree

    assert _binding_paths(namespace) == _reference_handle_paths(tree, ("tree",))


@given(tree=_TREES)
def test_a_value_referencing_its_own_container_adds_no_binding(tree: object) -> None:
    """A back-edge to a container still on the walk's path is not re-entered."""

    namespace = _walk_namespace()
    looped = [tree]
    looped.append(looped)
    looped.append({"again": looped})
    namespace["looped"] = looped

    assert _binding_paths(namespace) == _reference_handle_paths(tree, ("looped", 0))


@given(tree=_TREES)
def test_a_name_bound_to_the_namespace_itself_adds_no_binding(tree: object) -> None:
    """``g = globals()``: the namespace encloses every name it binds."""

    namespace = _walk_namespace()
    namespace["tree"] = tree
    before = _binding_paths(namespace)
    namespace["g"] = namespace

    assert _binding_paths(namespace) == before


def test_a_container_shared_by_two_paths_is_reported_at_both() -> None:
    namespace = _walk_namespace()
    shared = [
        IMConfiguredProfileHandle(
            owner_context_id=ContextId("context-1"), platform="telegram", name="main"
        )
    ]
    namespace["pair"] = {"left": shared, "right": shared}

    assert _binding_paths(namespace) == [
        ("pair", "left", 0),
        ("pair", "right", 0),
    ]


def test_a_handle_nested_past_the_recursion_limit_is_found() -> None:
    depth = sys.getrecursionlimit() * 3
    nested: object = IMConfiguredProfileHandle(
        owner_context_id=ContextId("context-1"), platform="telegram", name="deep"
    )
    for _ in range(depth):
        nested = [nested]
    namespace = _walk_namespace()
    namespace["deep"] = nested

    assert _binding_paths(namespace) == [("deep", *([0] * depth))]


def _namespace(tmp_path: Path, *, patch: dict[str, object] | None = None):
    return TaskExecutionNamespace(
        SandboxProcessContext(
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            runtime_identity="runtime-1",
            patch=dict(patch or {}),
            workdir=str(tmp_path),
        ),
        kernel_ns={"__builtins__": builtins},
    )


def _observe(namespace: TaskExecutionNamespace, *, value_limit: int = 200):
    return namespace.observe_data_plane(
        step_id=StepId("step-1"),
        hard_limit_bytes=0,
        top_n=5,
        value_limit=value_limit,
    )


@given(tree=_TREES)
def test_a_dump_finds_every_handle_binding_the_whole_walk_finds(tree: object) -> None:
    """The dump walks only what its pickler met a Handle in, and misses nothing."""

    namespace = _walk_namespace()
    namespace["tree"] = tree
    namespace["plain"] = [[1, 2], {"key": "value"}]
    namespace["deep"] = {"inner": [tree]}

    dumped = namespace.durable_value_graph()

    assert [
        binding.path
        for binding in namespace.handle_bindings(dumped.durable_handle_pairs)
    ] == _binding_paths(namespace)


def _rows(observation) -> dict[str, tuple[str, str, str | None]]:
    return {
        variable.public_path: (
            variable.value_type,
            variable.bounded_value_excerpt,
            variable.value_fingerprint,
        )
        for variable in observation.variables
    }


def test_a_variable_row_follows_its_value_however_it_changed(tmp_path: Path) -> None:
    namespace = _namespace(tmp_path)
    rows = [[index] for index in range(2_000)]
    namespace["rows"] = rows
    namespace["kept"] = {"key": list(range(100))}
    namespace["note"] = "first"
    first = _rows(_observe(namespace))

    # A reference held outside the namespace mutates the list in place.
    rows[0].append("changed")
    namespace["note"] = "second"
    second = _rows(_observe(namespace))
    narrow = _rows(_observe(namespace, value_limit=40))

    fresh = _namespace(tmp_path)
    for name in ("rows", "kept", "note"):
        fresh[name] = namespace[name]
    assert second == _rows(_observe(fresh))
    assert narrow == _rows(_observe(fresh, value_limit=40))
    assert second["rows"] != first["rows"]
    assert second["note"] != first["note"]
    assert second["kept"] == first["kept"]
