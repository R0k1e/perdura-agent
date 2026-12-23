from __future__ import annotations

import builtins
from collections.abc import Mapping
from pathlib import Path

from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.visible_handles import ChannelHandle
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.handle_introspection import is_handle_value
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.namespace_generation import NamespacePath
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.primitive.identities import (
    ContextId,
    RunId,
    StepId,
)

HANDLE_CLASS_REGISTRY.register_class(WorkItemHandle)
HANDLE_CLASS_REGISTRY.register_class(AgentHandle)
HANDLE_CLASS_REGISTRY.register_class(ChannelHandle)
HANDLE_CLASS_REGISTRY.register_class(PackagesHandle)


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


def _rows(observation) -> dict[str, tuple[str, str, str | None]]:
    return {
        variable.public_path: (
            variable.value_type,
            variable.bounded_value_excerpt,
            variable.value_fingerprint,
        )
        for variable in observation.variables
    }
