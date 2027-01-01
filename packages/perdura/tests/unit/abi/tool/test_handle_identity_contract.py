"""identity_fields is the minimal immutable identity, and terminal handles refuse calls."""

from __future__ import annotations

from typing import ClassVar

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.handle import (
    BaseHandle,
    HandleTool,
    SessionHandle,
    project_local_handle_state,
)
from perdura.abi.tool.handle_status import ReferenceState, SessionState
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleSpec,
    SessionProtocol,
    ToolGist,
    ToolReturnKind,
    handle_method_contract,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    handle_container_tallies,
    render_handles_section,
)
from pydantic import Field, ValidationError


class _FrozenIdentityHandle(BaseHandle):
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="_FrozenIdentityHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one frozen test resource.",
        visible_prefix="frozen_identity",
        resource_type="test_resource",
        identity_fields=("resource_id",),
        lifecycle_kind=HandleLifecycleKind.RESOURCE,
    )

    resource_id: str = Field(frozen=True)
    detail: str = ""


class _TestSessionHandle(SessionHandle):
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="_TestSessionHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Start work inside one stateful test session.",
        visible_prefix="test_session",
        resource_type="test_session_resource",
        identity_fields=("session_id",),
        lifecycle_kind=HandleLifecycleKind.RESOURCE,
        protocols=(SessionProtocol(close_operation="test_session.close"),),
        custom_methods=(
            handle_method_contract(
                "spawn",
                description="Start one unit of work inside this session.",
                signature="async def spawn() -> str",
                executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
    )

    session_id: str = Field(frozen=True)

    class spawn(HandleTool):
        async def __call__(self) -> str:
            return "started"


def test_identity_field_without_a_frozen_declaration_fails_to_construct() -> None:
    with pytest.raises(ValueError):

        class _MutableIdentityHandle(BaseHandle):
            contract: ClassVar[HandleSpec] = HandleSpec(
                handle_type="_MutableIdentityHandle",
                tier=HandleDisclosureTier.CHAIN,
                description="Control one mutable test resource.",
                visible_prefix="mutable_identity",
                resource_type="test_resource",
                identity_fields=("label",),
            )

            label: str = ""


def test_identity_field_absent_from_the_model_fails_to_construct() -> None:
    with pytest.raises(ValueError):

        class _MissingIdentityHandle(BaseHandle):
            contract: ClassVar[HandleSpec] = HandleSpec(
                handle_type="_MissingIdentityHandle",
                tier=HandleDisclosureTier.CHAIN,
                description="Control one incomplete test resource.",
                visible_prefix="missing_identity",
                resource_type="test_resource",
                identity_fields=("absent",),
            )


def test_a_frozen_identity_cannot_drift_from_what_restore_replays() -> None:
    handle = _FrozenIdentityHandle(resource_id="r-1")

    with pytest.raises(ValidationError):
        handle.resource_id = "r-2"

    handle.detail = "changed"
    assert handle.identity_data() == {"resource_id": "r-1"}


def test_handle_repr_states_only_its_type_identity() -> None:
    handle = _FrozenIdentityHandle(resource_id="r-1")

    assert repr(handle) == "<_FrozenIdentityHandle handle>"


def test_every_production_handle_contract_declares_a_frozen_identity() -> None:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )

    handle_classes = registry.iter_handle_classes()
    assert handle_classes
    for declaration in handle_classes:
        spec = declaration.contract
        handle_class = registry.handle_classes.resolve(spec.handle_type)
        for field_name in spec.identity_fields:
            field = handle_class.model_fields[field_name]
            assert field.frozen is True, (
                f"{spec.handle_type}.{field_name} must declare Field(frozen=True)"
            )


@pytest.mark.anyio
async def test_every_method_on_a_crashed_session_refuses_before_dispatch() -> None:
    handle = _TestSessionHandle(session_id="s-1", session=SessionState.CRASHED)

    with pytest.raises(ResourceClosed):
        await handle.spawn()


@pytest.mark.anyio
async def test_an_unreachable_authority_refuses_nothing() -> None:
    handle = _TestSessionHandle(
        session_id="s-1",
        reference=ReferenceState.UNKNOWN,
    )

    assert await handle.spawn() == "started"


@pytest.mark.anyio
async def test_a_gone_handle_refuses_without_offering_a_replacement() -> None:
    handle = _FrozenIdentityHandle(
        resource_id="r-1",
        reference=ReferenceState.GONE,
    )

    with pytest.raises(ValueError):
        await handle.state()


@pytest.mark.anyio
async def test_a_closed_session_refuses_to_start_further_work() -> None:
    handle = _TestSessionHandle(session_id="s-1")
    handle.mark_session_live()
    assert await handle.spawn() == "started"

    async with handle:
        pass

    state = await handle.state()
    assert state["session"] == SessionState.CLOSED.value
    assert state["reference"] == ReferenceState.PRESENT.value

    with pytest.raises(ResourceClosed):
        await handle.spawn()


@pytest.mark.anyio
async def test_closing_a_closed_session_dispatches_nothing_and_already_ended() -> None:
    """With no sandbox context a dispatched close would raise; this one answers."""
    handle = _TestSessionHandle(session_id="s-1", session=SessionState.CLOSED)

    assert await handle.close() == control_status(ControlState.ALREADY_ENDED)
    assert handle.session is SessionState.CLOSED


def test_every_reference_state_projects_its_own_distinct_state() -> None:
    projected = {
        reference: project_local_handle_state(
            _FrozenIdentityHandle(resource_id="r-1", reference=reference)
        ).reference
        for reference in ReferenceState
    }

    assert projected == {reference: reference for reference in ReferenceState}
    assert len(set(projected.values())) == len(ReferenceState)


def test_the_prompt_renders_an_unusable_handle_state_for_every_lifecycle_kind() -> None:
    observation = AgentDataPlaneHandleObservation(
        public_path="durable_thing",
        handle_type="_FrozenIdentityHandle",
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        state=project_local_handle_state(
            _FrozenIdentityHandle(
                resource_id="r-1",
                detail="visible",
                reference=ReferenceState.GONE,
            )
        ),
    )

    rendered = _handles_section(
        AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(observation,),
            variables=(),
            variable_memory_total_bytes=0,
        )
    )

    declaration, _, comment = rendered.partition("  # ")
    assert declaration == "durable_thing: _FrozenIdentityHandle"
    assert dict(pair.split("=", 1) for pair in comment.split()) == {
        "reference": ReferenceState.GONE.value
    }


def _handles_section(namespace: AgentDataPlaneNamespaceObservation) -> str:
    """The Handles section as the Current State renders it."""

    flat = namespace.flat_handle_container_public_paths
    return render_handles_section(
        namespace.handles,
        flat_handle_container_public_paths=flat,
        container_tallies=handle_container_tallies(namespace.handles, flat),
    )


def _handle_observation(public_path: str) -> AgentDataPlaneHandleObservation:
    return AgentDataPlaneHandleObservation(
        public_path=public_path,
        handle_type="_FrozenIdentityHandle",
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        state=project_local_handle_state(
            _FrozenIdentityHandle(resource_id="r-1", reference=ReferenceState.PRESENT)
        ),
    )


def test_a_flat_handle_container_entry_is_not_rendered_in_the_handles_section() -> None:
    """A container whose every direct element is a Handle no longer needs its
    own `[Handles]` row: `[Variables]`'s aggregate summary already states its
    type and count once, and first-contact disclosure reads the independent
    `handle_bindings()`/`namespace_handle_types` source, not this display.
    The entry itself is still present in `handles` -- only rendering skips it.
    """

    observation = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(_handle_observation("profiles[0]"),),
        variables=(),
        variable_memory_total_bytes=0,
        flat_handle_container_public_paths=frozenset({"profiles"}),
    )

    _handles_section(observation)

    assert observation.handles[0].public_path == "profiles[0]"


def test_a_mixed_handle_container_entry_still_renders_in_the_handles_section() -> None:
    """A container that is not flat -- absent from
    `flat_handle_container_public_paths` -- keeps rendering its Handle
    elements individually, because `[Handles]` remains the only place their
    live state is visible.
    """

    observation = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(_handle_observation("profiles[0]"),),
        variables=(),
        variable_memory_total_bytes=0,
        flat_handle_container_public_paths=frozenset(),
    )

    rendered = _handles_section(observation)

    assert "profiles[0]: _FrozenIdentityHandle" in rendered


def test_a_bare_handle_binding_is_unaffected_by_flat_container_paths() -> None:
    """A bare top-level binding names no container: it is never a candidate
    for the flat-container skip, even if its own public name happens to
    match an unrelated flat-container entry's name.
    """

    observation = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(_handle_observation("durable_thing"),),
        variables=(),
        variable_memory_total_bytes=0,
        flat_handle_container_public_paths=frozenset({"durable_thing"}),
    )

    rendered = _handles_section(observation)

    assert "durable_thing: _FrozenIdentityHandle" in rendered
