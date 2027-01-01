"""What release 0.1.4 saved or imported by name is still found under that name."""

from __future__ import annotations

import pytest
from perdura.abi.execution import context_operation_names, operation_names
from perdura.abi.notice import data_plane_observation
from perdura.abi.plugin import access_level, interaction_intent
from perdura.abi.tool import handle_status, surface_reachability
from perdura.kernel.execution.namespace_generation import load_namespace

_HELD_IN_THE_RELEASE_BY = {
    "perdura.abi.execution.context_operations": (
        context_operation_names,
        ("ContextHostOperation",),
    ),
    "perdura.abi.execution.run_owned_operations": (
        operation_names,
        ("OperationOperation",),
    ),
    "perdura.abi.notice.agent_context": (
        data_plane_observation,
        (
            "AgentDataPlaneBufferOverLimitOmission",
            "AgentDataPlaneCheckpointOmission",
            "AgentDataPlaneFunction",
            "AgentDataPlaneHandleObservation",
            "AgentDataPlaneHandleOperation",
            "AgentDataPlaneNamespaceObservation",
            "AgentDataPlaneUnserializableOmission",
            "AgentDataPlaneVariable",
            "CheckpointOmissionKind",
        ),
    ),
    "perdura.abi.plugin.capability": (access_level, ("AccessScope",)),
    "perdura.abi.plugin.interaction_protocol": (
        interaction_intent,
        ("INTERACTION_REQUEST_HANDLE_TYPES", "InteractionIntent"),
    ),
    "perdura.abi.plugin.permission": (
        access_level,
        ("FilesystemObjectExtent", "PermissionLevel"),
    ),
    "perdura.abi.tool.catalog": (surface_reachability, ("reachable_handle_specs",)),
    "perdura.abi.tool.handle_ready": (handle_status, ("HandleIdentityKind",)),
}


@pytest.mark.parametrize("module", _HELD_IN_THE_RELEASE_BY)
def test_a_saved_name_is_found_where_the_release_had_it(module: str) -> None:
    home, names = _HELD_IN_THE_RELEASE_BY[module]
    for name in names:
        # A pickle that holds nothing but this name, as a saved value names its class.
        assert load_namespace(f"c{module}\n{name}\n.".encode()) is getattr(home, name)
