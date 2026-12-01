"""ME-PATHS-001: [Me] filesystem roots are excerpts, not Host paths.

The Agent-visible [Me] section names each capability root as an excerpt
assignment. The sandbox still binds those same roots as Path values, so an
Agent that types the printed left-hand path still reaches the capability.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from helpers.long_context_history import long_context
from helpers.python_values import encoded_python_value
from helpers.runtime_context import runtime_context
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneFilesystem,
    AgentDataPlaneNamespaceObservation,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.visible_handles import UserChannelHandle
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.execution.agent_prompt import render_agent_prompt
from perdura.kernel.execution.agent_prompt_data_plane_rendering import (
    build_data_plane_sections,
    render_data_plane_sections,
)
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.namespace_state import (
    StepRuntimePreparation,
)
from perdura.kernel.run.models import RunRecord
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.primitive.identities import OccurredAt, StepSeq

pytestmark = pytest.mark.contract_family("runtime.execution")

_HOST_WORKDIR = "/tmp/host-secret/job/workdir"
_HOST_PRIVATE = "/tmp/host-secret/job/private"
_HOST_SHARED = "/tmp/host-secret/job/shared"
_HOST_MOUNT = "/tmp/host-secret/job/mounts/scratch"
_MOUNT_NAME = "scratch"
_RUN_NAME = "Disclose excerpts"
_RUN_DESCRIPTION = "Name filesystem roots without Host paths."
_STARTED_AT = OccurredAt(100.0)

# Same left-hand grammar PATH-ROUNDTRIP-001 reads from `_render_me_section`.
_ME_PATH_LINE = re.compile(r"^(me(?:\.[A-Za-z_][A-Za-z0-9_]*)+) = ")


def _run() -> RunRecord:
    run = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.runs[-1]
    return run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={"name": _RUN_NAME, "goal": _RUN_DESCRIPTION}
            ),
            "driver": LlmDriverSpec(
                model_id="provider/model", description=_RUN_DESCRIPTION
            ),
            "started_at": _STARTED_AT,
        }
    )


def _context_plane() -> AgentDataPlaneContext:
    record = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.record
    return AgentDataPlaneContext(context_id=record.context_id, goal=record.goal)


def _plane() -> AgentDataPlane:
    return AgentDataPlane(
        context=_context_plane(),
        filesystem=AgentDataPlaneFilesystem(
            user_root=_HOST_WORKDIR,
            workdir=_HOST_WORKDIR,
            shared=_HOST_SHARED,
        ),
        skills=(),
        contributions=(),
        code_history=None,
        timezone_policy=TimezonePolicy(),
    )


def _namespace() -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )


def _me_section() -> str:
    return render_data_plane_sections(
        build_data_plane_sections(
            plane=_plane(),
            run=_run(),
            namespace=AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            ),
            run_started_at=_STARTED_AT,
        )
    )


def _extract_printed_me_paths(me_section: str) -> set[str]:
    return {
        match.group(1)
        for line in me_section.splitlines()
        if (match := _ME_PATH_LINE.match(line)) is not None
    }


def _resolves(binding: object, path: str) -> bool:
    value: object = binding
    for attribute in path.split(".")[1:]:
        try:
            value = getattr(value, attribute)
        except AttributeError:
            return False
    return True


def test_me_filesystem_roots_render_as_excerpts_not_host_paths() -> None:
    me_section = _me_section()
    snapshot = render_agent_prompt(
        run_started_at=_STARTED_AT,
        context=AgentContext(
            definition=AgentDefinition(
                base_instructions=("Follow the committed context.",)
            ),
            data_plane=_plane(),
            visible_messages=(),
        ),
        run=_run(),
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=10,
            code_context_keep_steps=1,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=_namespace(),
    )
    assembled = snapshot.data_plane_content.split("[Me]\n")[1].split("\n\n")[0]
    host_roots = (_HOST_WORKDIR, _HOST_PRIVATE, _HOST_SHARED, _HOST_MOUNT)
    disclosed_host_roots = {root for root in host_roots if root in me_section}
    assembled_disclosed_host_roots = {root for root in host_roots if root in assembled}

    assert disclosed_host_roots == set()
    assert assembled_disclosed_host_roots == set()


def test_printed_me_filesystem_paths_still_resolve_on_the_runtime_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle_classes = HandleClassRegistry()
    handle_classes.register_class(AgentHandle)
    handle_classes.register_class(UserChannelHandle)
    handle_classes.register_class(PackagesHandle)
    monkeypatch.setattr(
        "perdura.kernel.execution.handle_registry.HANDLE_CLASS_REGISTRY", handle_classes
    )
    me_section = render_data_plane_sections(
        build_data_plane_sections(
            plane=AgentDataPlane(
                context=_context_plane(),
                filesystem=AgentDataPlaneFilesystem(
                    user_root=_HOST_WORKDIR,
                    workdir=_HOST_WORKDIR,
                    shared=_HOST_SHARED,
                ),
                skills=(),
                contributions=(),
                code_history=None,
                timezone_policy=TimezonePolicy(),
            ),
            run=_run(),
            namespace=_namespace(),
            run_started_at=_STARTED_AT,
        )
    )
    printed_paths = _extract_printed_me_paths(me_section)
    workdir = Path(_HOST_WORKDIR)
    shared = Path(_HOST_SHARED)
    run = _run()
    context_id = run.invocation.context_id
    run_id = run.invocation.run_id
    portable = runtime_context(
        context_id=context_id, run_id=run_id, step_id=run.step_ids[-1]
    ).decode()
    portable = portable.model_copy(
        update={
            "started_at": _STARTED_AT,
            "context": portable.context.model_copy(
                update={"goal": _context_plane().goal}
            ),
        }
    )
    ctx = SandboxProcessContext(
        patch={},
        workdir=_HOST_WORKDIR,
        context_id=context_id,
        run_id=run_id,
        runtime_identity=derive_run_runtime_identity(context_id, run_id, run.attempt),
    )
    runtime_namespace = TaskExecutionNamespace(
        ctx,
        kernel_ns={"__builtins__": __builtins__},
    )
    preparation = StepRuntimePreparation.from_context(
        portable,
        user_root=workdir,
        workdir=workdir,
        shared=shared,
        arguments=encoded_python_value({}),
        return_contract=None,
    )
    me_binding = runtime_namespace.prepare_step_runtime(preparation)
    resolved_paths = {path for path in printed_paths if _resolves(me_binding, path)}

    assert printed_paths >= {
        "me.workspace",
        "me.agentdir",
    }
    assert resolved_paths == printed_paths
    assert isinstance(me_binding.context, AgentHandle)
    assert me_binding.context.goal == _context_plane().goal
    assert me_binding.workspace == workdir
    assert me_binding.agentdir == shared
    assert me_binding.userdir == workdir
    assert isinstance(me_binding.workspace, Path)
    assert isinstance(me_binding.agentdir, Path)
    with pytest.raises(AttributeError):
        _ = me_binding.workdir
    with pytest.raises(AttributeError):
        _ = me_binding.private
    with pytest.raises(AttributeError):
        _ = me_binding.shared


def test_agent_data_plane_filesystem_keeps_host_field_names() -> None:
    filesystem = AgentDataPlaneFilesystem.model_validate(
        {"workdir": "/w", "shared": "/s"}
    )

    assert filesystem.workdir == "/w"
    assert filesystem.shared == "/s"
    filled = AgentDataPlaneFilesystem(
        user_root="/w",
        workdir="/w",
        shared="/s",
    )
    assert filled.user_root == "/w"
