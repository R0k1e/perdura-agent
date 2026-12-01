"""PATH-ROUNDTRIP-001: every printed ``me.*`` path resolves on the binding.

The durable defense for the RENDERED-PATH-002 class of defect: a prior
regression printed a path that the real sandbox ``me`` binding could not
answer. Every existing prompt test pins its rendered block byte-for-byte and
never asks whether a printed path answers. This test builds the rendered
``[Me]`` section and sandbox binding from the same
Context and Run facts,
extracts each printed path from the rendered text, and resolves each one
against the live binding. A path the renderer adds later is covered without
editing this test; a path the renderer prints that the binding does not answer
to fails here instead of shipping.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from helpers.python_values import encoded_python_value
from perdura.abi.context import ContextRevision
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneFilesystem,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSectionKind,
    AgentDefinition,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindowMode
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.temporal import render_iso_timestamp
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.visible_handles import UserChannelHandle
from perdura.infra.runtime.sandbox.bootstrap import TaskExecutionNamespace
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.agent_prompt import render_agent_prompt
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.invocation_boundary import (
    InvocationBoundary,
    InvocationTrigger,
    InvocationTriggerKind,
)
from perdura.kernel.execution.namespace_state import (
    StepContextBinding,
    StepDashboardBinding,
    StepRuntimePreparation,
    StepSettingsBinding,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.plugins.builtin.primitives.package import PackagesHandle
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)

# Matches one rendered ``me.<path> = <value>`` line's left side. Deliberately
# anchored to the literal ``me.`` prefix and ``=`` grammar the renderer emits,
# not to a hand-picked set of names: later rendered paths remain covered.
_ME_PATH_LINE = re.compile(r"^(me(?:\.[A-Za-z_][A-Za-z0-9_]*)+) = ")


def _extract_printed_me_paths(me_section: str) -> set[str]:
    return {
        match.group(1)
        for line in me_section.splitlines()
        if (match := _ME_PATH_LINE.match(line)) is not None
    }


def _resolves(binding: object, path: str) -> bool:
    """Whether a printed path resolves as attribute access on the binding."""

    value: object = binding
    for attribute in path.split(".")[1:]:
        try:
            value = getattr(value, attribute)
        except AttributeError:
            return False
    return True


def _run_record(
    *,
    context_id: ContextId,
    run_id: RunId,
    context_title: str,
    context_goal: str,
    run_name: str,
    run_goal: str,
    run_description: str,
    arguments_excerpt: str,
) -> RunRecord:
    endpoint_id = context_endpoint_id(str(context_id))
    context = ContextRecord(
        context_id=context_id,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title=context_title,
        goal=context_goal,
        responsible_endpoint_id=endpoint_id,
    )
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId(f"{run_id}:admission"),
        ),
        responsible_endpoint_id=endpoint_id,
        driver=LlmDriverSpec(
            kind=DriverKind.LLM,
            model_id="provider/model",
            description=run_description,
        ),
        configuration=resolve_context(ContextLineage(nodes=(context,))),
        phase=RunPhase.RUNNING,
        admitted_message_id=MessageId(f"{run_id}:admitted"),
        admitted_at=OccurredAt(99.0),
        started_at=OccurredAt(100.0),
        system_recovery_ceiling=3,
    )


def test_every_printed_me_section_path_resolves_on_the_runtime_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handle_classes = HandleClassRegistry()
    handle_classes.register_class(AgentHandle)
    handle_classes.register_class(UserChannelHandle)
    handle_classes.register_class(PackagesHandle)
    monkeypatch.setattr(
        "perdura.kernel.execution.handle_registry.HANDLE_CLASS_REGISTRY", handle_classes
    )
    context_id = ContextId("context-roundtrip")
    run_id = RunId("run-roundtrip")
    context_title = "Roundtrip context"
    context_goal = "Ship the roundtrip test"
    run_name = "Roundtrip run"
    run_goal = "Prove every printed me.* path resolves."
    run_description = "Exercise the path roundtrip contract."
    arguments_excerpt = "{'since': '2026-08-13'}"
    host_workdir = str(tmp_path)
    host_private = str(tmp_path / ".perdura")
    host_shared = str(tmp_path.parent / "shared")
    host_mount = str(tmp_path.parent / "scratch")

    run = _run_record(
        context_id=context_id,
        run_id=run_id,
        context_title=context_title,
        context_goal=context_goal,
        run_name=run_name,
        run_goal=run_goal,
        run_description=run_description,
        arguments_excerpt=arguments_excerpt,
    )
    data_plane = AgentDataPlane(
        context=AgentDataPlaneContext(
            context_id=context_id,
            goal=context_goal,
            arguments_excerpt=arguments_excerpt,
        ),
        filesystem=AgentDataPlaneFilesystem(
            user_root=host_workdir,
            workdir=host_workdir,
            shared=host_shared,
        ),
        skills=(),
        contributions=(),
        code_history=None,
        timezone_policy=TimezonePolicy(user_timezone="Asia/Shanghai"),
    )
    context = AgentContext(
        definition=AgentDefinition(
            base_instructions=("Follow the committed context.",)
        ),
        data_plane=data_plane,
        visible_messages=(),
    )
    namespace = AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=(),
        variable_memory_total_bytes=0,
    )

    snapshot = render_agent_prompt(
        context=context,
        run=run,
        step_index=StepSeq(0),
        prior_turns=(),
        window_policy=AgentPromptWindowPolicy(
            observation_window=10,
            code_context_keep_steps=1,
            retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
            replay_retained_calls=False,
        ),
        namespace=namespace,
        run_started_at=OccurredAt(100.0),
        invocation=InvocationBoundary(
            trigger=InvocationTrigger(kind=InvocationTriggerKind.CALLER)
        ),
    )
    me_section = next(
        section.body
        for section in snapshot.data_plane_sections
        if section.kind is AgentDataPlaneSectionKind.CONTEXT
    )
    printed_paths = _extract_printed_me_paths(me_section)
    disclosed_host_roots = {
        root
        for root in (host_workdir, host_private, host_shared, host_mount)
        if root in me_section
    }

    # A sanity floor on the fixture, not the assertion under test: if this
    # slips to zero the path-resolution assertion below would pass vacuously.
    assert printed_paths >= {
        "me.goal",
        "me.context.args",
        "me.workspace",
        "me.agentdir",
        "me.settings.user_timezone",
    }
    assert disclosed_host_roots == set()

    runtime_namespace = TaskExecutionNamespace(
        SandboxProcessContext(
            patch={},
            workdir=str(tmp_path),
            context_id=context_id,
            run_id=run_id,
            runtime_identity=f"{context_id}:{run_id}",
        ),
        kernel_ns={"__builtins__": __builtins__},
    )
    run_started_at = OccurredAt(100.0)
    preparation = StepRuntimePreparation(
        context_id=context_id,
        run_id=run_id,
        step_id=StepId("step-roundtrip"),
        endpoint_id=context_endpoint_id(str(context_id)),
        step=StepSeq(0),
        user_root=tmp_path,
        workdir=tmp_path,
        shared=tmp_path.parent / "shared",
        started_at=run_started_at,
        arguments=encoded_python_value({"since": "2026-08-13"}),
        return_contract=None,
        context=StepContextBinding(
            revision=ContextRevision(context_id=context_id, revision=0),
            goal=context_goal,
        ),
        settings=StepSettingsBinding(user_timezone="Asia/Shanghai"),
        mailbox=(),
        dashboard=StepDashboardBinding(
            session_id=str(run_id),
            channel_id="dashboard-roundtrip",
            context_id=context_id,
            owner_context_id=context_id,
            status="ready",
            display_name="Dashboard",
        ),
    )
    me_binding = runtime_namespace.prepare_step_runtime(preparation)

    resolved_paths = {path for path in printed_paths if _resolves(me_binding, path)}

    assert resolved_paths == printed_paths

    # The binding retains an aware start time usable with mailbox timestamps.
    started_at = me_binding.started_at
    assert started_at.endswith("+08:00")
    mailbox_at = render_iso_timestamp(160.0, timezone_name="Asia/Shanghai")
    assert datetime.fromisoformat(mailbox_at) - datetime.fromisoformat(
        started_at
    ) == timedelta(seconds=60)
    assert datetime.fromisoformat(started_at).timestamp() == 100.0
