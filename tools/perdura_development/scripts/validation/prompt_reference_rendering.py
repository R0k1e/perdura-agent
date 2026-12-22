"""Render prompt reference fixtures using the production projection and bootstrap."""

import inspect
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_type_hints

from helpers.builtin_plugins import builtin_plugin_package_snapshot, builtin_registry
from perdura.abi.context import ContextRevision
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.notice.agent_context import (
    AgentContext,
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneFilesystem,
    AgentDataPlaneSkill,
    AgentPromptWindowPolicy,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
    AgentVisibleMessageProjection,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.events import (
    FireOrdinal,
    SubscriptionId,
    TimerEventValue,
)
from perdura.abi.temporal import AgentVisibleTimestamp, render_iso_timestamp
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.info_doc import InfoDoc
from perdura.app.plugin_host.code_run_tool_surface import code_run_tool_docs
from perdura.app.plugin_host.tool_links import link_map_for_tools
from perdura.infra.plugin.package_archive import read_plugin_package_contents
from perdura.infra.runtime.sandbox.bootstrap import (
    TaskExecutionNamespace,
    build_system_namespace,
)
from perdura.infra.runtime.sandbox.bootstrap_commands import build_tools
from perdura.infra.runtime.sandbox.code_run_me import CodeRunMe
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.communication.context_opening import context_endpoint_id
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.events.visibility import EventFiredNoticePresentation
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.agent_projection import (
    load_agent_definition,
    project_agent_definition,
)
from perdura.kernel.execution.agent_prompt import (
    render_agent_prompt,
    render_agent_provider_messages,
)
from perdura.kernel.execution.agent_prompt_segments import AgentGenerationTurn
from perdura.kernel.execution.capability_listing import BoundSkill
from perdura.kernel.execution.namespace_state import StepRuntimePreparation
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    SKILLS_CONTRIBUTOR_ID,
    WORKDIR_CONTRIBUTOR_ID,
    RunOpeningBrief,
    RunOpeningBriefPresentation,
    run_opening_brief_guide,
)
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
    fit_opening_brief_statements,
)
from perdura.kernel.execution.runtime_context import (
    StepContextBinding,
    StepDashboardBinding,
    StepParentBinding,
)
from perdura.kernel.execution.step_prompt_record import (
    recorded_definition_segment,
    recorded_state_segment,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.plugins.tool.docs import ToolDocProvider
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    ScheduleId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict

LEVELS = ("default",)
type Role = Literal["root", "child", "Personal"]
type Phase = Literal["first", "ordinary", "woken"]
ROLES: tuple[Role, ...] = ("root", "child", "Personal")
PHASES: tuple[Phase, ...] = ("first", "ordinary", "woken")


@dataclass(frozen=True, order=True)
class CaseKey:
    level: str
    role: str
    phase: str


class NamespaceCapture(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    role: Role
    phase: Phase
    step: int
    context_id: str
    docs: dict[str, InfoDoc]
    paths: tuple[str, ...]
    modules: tuple[str, ...]


@dataclass(frozen=True)
class RenderCase:
    key: CaseKey
    capture: NamespaceCapture
    prompt: tuple[str, ...]


MAN_TARGET = re.compile(r"\bman\([\"']([^\"'<>]+)[\"']\)")
ROOT_GOAL = "Reference check workspace"
CHILD_GOAL = "Reference check child"


def reference_probe() -> None:
    pass


LAYERS: tuple[tuple[Role, AgentRole, str], ...] = (
    ("Personal", AgentRole.PERSONAL, "Personal"),
    ("root", AgentRole.WORKSPACE, ROOT_GOAL),
    ("child", AgentRole.CHILD, CHILD_GOAL),
)


def collect_manuals(
    provider: ToolDocProvider,
) -> tuple[dict[str, InfoDoc], tuple[str, ...]]:
    root = provider.render(None)
    # The index introduces ambient concepts and protocols alongside its
    # structured modules, tools and Handles.
    ambient = next(
        line for line in root.text.splitlines() if line.startswith("Concepts:")
    )
    targets = deque(
        ambient.replace("Concepts:", "")
        .replace("Handle protocols:", "")
        .replace(".", ",")
        .replace(",", " ")
        .split()
    )
    targets.appendleft("ROOT")
    docs: dict[str, InfoDoc] = {}
    while targets:
        target = targets.popleft()
        if target in docs:
            continue
        doc = root if target == "ROOT" else provider.render(target)
        docs[target] = doc
        targets.extend(doc.related)
        for handle in doc.handles:
            targets.append(handle.name)
            targets.extend(f"{handle.name}.{method.name}" for method in handle.methods)
        if doc.kind == "index":
            targets.extend(tool.name for tool in doc.tools)
        targets.extend(match[1] for match in MAN_TARGET.finditer(doc.text))
    modules = tuple(name for name in root.related if docs[name].kind != "unknown")
    return docs, modules


def code_run_me_paths() -> frozenset[str]:
    """The names a native CodeRun reaches from `me`, read from its classes.

    A CodeRun binds `me` to `CodeRunMe`; its properties are resolved over
    syscalls, so the reference index walks their declared return types.
    """

    paths: set[str] = set()
    owners: deque[tuple[str, type, int]] = deque(((("me", CodeRunMe, 0)),))
    while owners:
        prefix, owner, depth = owners.popleft()
        # Instance attributes are declared as class annotations.
        for name in (*dir(owner), *inspect.get_annotations(owner)):
            if name.startswith("_"):
                continue
            path = f"{prefix}.{name}"
            paths.add(path)
            member = inspect.getattr_static(owner, name, None)
            if depth < 5 and isinstance(member, property) and member.fget is not None:
                returned = get_type_hints(member.fget).get("return")
                if isinstance(returned, type) and returned.__module__.startswith(
                    "perdura."
                ):
                    owners.append((path, returned, depth + 1))
    return frozenset(paths)


def collect_paths(
    namespace: TaskExecutionNamespace, modules: tuple[str, ...]
) -> tuple[str, ...]:
    roots = [("me", namespace["me"], 0)]
    roots.extend(
        (name, namespace[name], 0)
        for name in modules
        if "." not in name and namespace.resolve_public_name(name) is not None
    )
    objects = deque(roots)
    paths: set[str] = set()
    while objects:
        prefix, value, depth = objects.popleft()
        paths.add(prefix)
        if depth > 5:
            continue
        for name in dir(value):
            if name.startswith("_"):
                continue
            try:
                member = getattr(value, name)
            except Exception:  # noqa: S112 - a descriptor may be unavailable in this role
                continue
            path = f"{prefix}.{name}"
            paths.add(path)
            if (
                not isinstance(value, (Path, BaseException))
                and not callable(member)
                and not isinstance(
                    member,
                    (str, bytes, int, float, bool, list, tuple, dict, set, type(None)),
                )
            ):
                objects.append((path, member, depth + 1))
    return tuple(sorted(paths))


def runtime_meta(
    message_id: MessageId, name: MessageName, at: OccurredAt
) -> MessageMeta:
    return MessageMeta(
        id=message_id,
        name=name,
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            component_id=RuntimeComponentId("actor:context:run"),
            content_authority=MessageAuthority.RUNTIME,
        ),
        at=at,
    )


def visible_runtime_message(
    message: Message,
    projection: AgentVisibleMessageProjection,
    guide: tuple[str, ...] = (),
) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=message.meta.id,
            name=message.meta.name,
            source=message.meta.source,
            authority=MessageAuthority.RUNTIME,
            at=AgentVisibleTimestamp(
                render_iso_timestamp(float(message.meta.at), timezone_name=None)
            ),
        ),
        data=projection.data,
        guide=guide,
    )


def opening_messages(
    run_id: RunId, skill: BoundSkill, view: AgentViewContext
) -> tuple[AgentVisibleMessage, ...]:
    # This reference renders historical opening records, not a live Step writer.
    subject = (
        f"{skill.name}: {' '.join(skill.description.split())}"
        if skill.description
        else skill.name
    )
    briefs = (
        RunOpeningBrief(
            run_id=run_id,
            statements=fit_opening_brief_statements(
                (
                    RunOpeningBriefStatement(
                        contributor_id=WORKDIR_CONTRIBUTOR_ID,
                        statement="me.workspace currently has no listed paths.",
                    ),
                )
            ),
        ),
        RunOpeningBrief(
            run_id=run_id,
            statements=fit_opening_brief_statements(
                (
                    RunOpeningBriefStatement(
                        contributor_id=SKILLS_CONTRIBUTOR_ID,
                        statement="These Skills are effective for this Context and none of them is active yet. An active Skill's text is in [Instructions]; skill.list() lists the Skills again after your first Step.",
                        subjects=(subject,),
                    ),
                )
            ),
        ),
    )
    messages = []
    for index, brief in enumerate(briefs):
        message = Message(
            meta=runtime_meta(
                MessageId(f"reference-opening-{index}"),
                RUN_OPENING_BRIEF,
                OccurredAt(1),
            ),
            data=brief,
        )
        messages.append(
            visible_runtime_message(
                message,
                RunOpeningBriefPresentation()(message, view),
                run_opening_brief_guide(message, view),
            )
        )
    return tuple(messages)


def _render_matrix(root: Path) -> tuple[RenderCase, ...]:
    cases: list[RenderCase] = []
    skill_package = next(
        p for p in builtin_plugin_package_snapshot() if p.manifest.name == "plugin"
    )
    if skill_package.content is None or skill_package.content_digest is None:
        raise ValueError(
            "The reference fixture requires the admitted builtin Skill package"
        )
    contents = read_plugin_package_contents(
        skill_package.content, expected_digest=skill_package.content_digest
    )
    skill = next(
        skill
        for skill in contents.skills().declarations
        if skill.name == "plugin-authoring"
    )
    skill_body = contents.member(skill.entrypoint).decode("utf-8")
    opening_skill = BoundSkill(name=skill.name, description=skill.description)
    manual_cache: dict[str, tuple[dict[str, InfoDoc], tuple[str, ...]]] = {}
    inventory_seconds = render_seconds = 0.0
    loaded = load_agent_definition(step_compute_seconds=60)
    for level in LEVELS:
        registry = builtin_registry()
        lineage: list[ContextRecord] = []
        for role, layer, goal in LAYERS:
            context_id = ContextId(f"reference-{role}")
            parent = lineage[-1].context_id if lineage else None
            lineage.append(
                ContextRecord(
                    context_id=context_id,
                    parent_context_id=parent,
                    layer=layer,
                    instructions=goal,
                )
            )
            configuration = resolve_context(ContextLineage(nodes=tuple(lineage)))
            # The native prompt and `man` describe what a CodeRun can call.
            snapshot = code_run_tool_docs(registry, configuration)
            links = link_map_for_tools(snapshot.tool_specs)
            definition = project_agent_definition(
                base_instructions=loaded.base_instructions,
                capability_instruction=loaded.capability_instruction,
                tool_docs_snapshot=snapshot,
                module_order=loaded.module_order,
                taught_passages=loaded.taught_passages,
            )
            context = AgentContext(
                definition=definition,
                data_plane=AgentDataPlane(
                    context=AgentDataPlaneContext(
                        context_id=context_id, instructions=goal
                    ),
                    skills=(),
                    filesystem=AgentDataPlaneFilesystem(
                        workdir=str(root), shared=str(root), user_root=str(root)
                    ),
                    timezone_policy=TimezonePolicy(),
                ),
                visible_messages=(),
            )
            run_id = RunId(f"reference-{role}")
            endpoint_id = context_endpoint_id(context_id)
            run = RunRecord(
                invocation=RunInvocation(
                    context_id=context_id,
                    run_id=run_id,
                    operation_id=OperationId("reference-admission"),
                ),
                responsible_endpoint_id=endpoint_id,
                driver=LlmDriverSpec(description=goal),
                configuration=configuration,
                permission_goal_epoch=0,
                system_recovery_ceiling=0,
            )
            process = SandboxProcessContext(
                patch={
                    "tool_docs_snapshot": snapshot,
                    "builtin_module_specs": [
                        spec.model_dump(mode="json")
                        for spec in registry.build_module_specs_for(links)
                    ],
                    "top_level_tool_specs": registry.build_top_level_tool_specs_for(
                        links
                    ),
                    "sandbox_ctx_setter_spec": {
                        "module": "perdura.abi.execution.current_context",
                        "callable": "set_sandbox_ctx",
                    },
                },
                context_id=context_id,
                run_id=run_id,
                runtime_identity="prompt-reference-render",
                workdir=str(root),
            )
            tools, modules = build_tools(process)
            namespace = TaskExecutionNamespace(
                process, build_system_namespace(process, tools, modules)
            )
            process.namespace_ref = namespace
            active_skill = AgentDataPlaneSkill(
                name=skill.name,
                content=registry.taught_skill_body(
                    owner=skill_package.manifest.name,
                    skill=skill.name,
                    body=skill_body,
                    snapshot=snapshot,
                ),
                source=skill.entrypoint,
            )
            identity = snapshot.model_dump_json()
            inventory_started = time.monotonic()
            if identity not in manual_cache:
                manual_cache[identity] = collect_manuals(ToolDocProvider(snapshot))
            docs, module_names = manual_cache[identity]
            inventory_seconds += time.monotonic() - inventory_started
            view = AgentViewContext(viewer_role=layer, tool_docs_snapshot=snapshot)
            opening = opening_messages(run_id, opening_skill, view)
            wake = Message(
                meta=runtime_meta(
                    MessageId("reference-wake"), EVENT_FIRED, OccurredAt(2)
                ),
                data=EventFired(
                    subscription_id=SubscriptionId("reference-timer"),
                    source=TimerEventValue(
                        schedule_id=ScheduleId("event:reference-timer:1"),
                        fired_at=OccurredAt(2),
                        fire_ordinal=FireOrdinal(1),
                    ),
                    last_firing=True,
                ),
            )
            wake_message = visible_runtime_message(
                wake, EventFiredNoticePresentation()(wake, view)
            )
            prior_turns: tuple[AgentGenerationTurn, ...] = ()
            for index, phase in enumerate(PHASES):
                step = StepSeq(index)
                started_at = OccurredAt(2 if phase == "woken" else 1)
                if phase == "woken":
                    run_id = RunId(f"reference-{role}-wake")
                    run = run.model_copy(
                        update={
                            "invocation": RunInvocation(
                                context_id=context_id,
                                run_id=run_id,
                                operation_id=OperationId("reference-wake-admission"),
                                wake_message_id=wake.meta.id,
                            ),
                        }
                    )
                    process.run_id = run_id
                messages = (
                    opening
                    if phase == "first"
                    else (wake_message,)
                    if phase == "woken"
                    else ()
                )
                namespace.prepare_step_runtime(
                    StepRuntimePreparation(
                        context_id=context_id,
                        run_id=run_id,
                        step_id=StepId(f"reference-{index}"),
                        endpoint_id=endpoint_id,
                        step=step,
                        workdir=root,
                        shared=root,
                        user_root=root,
                        started_at=started_at,
                        context=StepContextBinding(
                            revision=ContextRevision(context_id=context_id, revision=0),
                            instructions=goal,
                            opened_message_id=MessageId("reference-goal"),
                        ),
                        mailbox=messages,
                        dashboard=StepDashboardBinding(
                            session_id="reference-dashboard",
                            channel_id="reference-dashboard",
                            context_id=context_id,
                            owner_context_id=context_id,
                            status="ready",
                            display_name="Reference dashboard",
                        ),
                        parent=None
                        if parent is None
                        else StepParentBinding(
                            channel_id=ChannelId("reference-parent"),
                            owner_context_id=context_id,
                        ),
                    )
                )
                inventory_started = time.monotonic()
                # The rendered matrix still states the retained Step `me`; a
                # live CodeRun binds the native one.
                # The Step half goes with the Step executor deletion (group 8).
                paths = tuple(
                    sorted(
                        {*collect_paths(namespace, module_names), *code_run_me_paths()}
                    )
                )
                inventory_seconds += time.monotonic() - inventory_started
                render_started = time.monotonic()
                if index:
                    namespace["reference_probe"] = reference_probe
                    namespace["fixture_value"] = 1
                    namespace["fixture_context"] = namespace["me"].context
                step_context = AgentContext(
                    definition=context.definition,
                    data_plane=context.data_plane.model_copy(
                        update={"skills": (active_skill,) if index else ()}
                    ),
                    visible_messages=messages,
                )
                prompt = render_agent_prompt(
                    context=step_context,
                    run=run,
                    step_index=step,
                    prior_turns=prior_turns,
                    window_policy=AgentPromptWindowPolicy.for_recorded_window(
                        RetainedTurnWindow.unbounded(),
                        replay_retained_calls=True,
                    ),
                    namespace=namespace.observe_data_plane(
                        step_id=StepId(f"reference-{index}"),
                        value_limit=1000,
                        hard_limit_bytes=1_000_000,
                        top_n=20,
                    ),
                )
                prior_turns += (
                    AgentGenerationTurn(
                        step_id=StepId(f"reference-{index}"),
                        step_index=step,
                        mailbox_content=prompt.current_mailbox_content,
                        completion=None,
                        definition=recorded_definition_segment(prompt),
                        state=recorded_state_segment(prompt),
                    ),
                )
                cases.append(
                    RenderCase(
                        CaseKey(level, role, phase),
                        NamespaceCapture(
                            role=role,
                            phase=phase,
                            step=index,
                            context_id=context_id,
                            docs=docs,
                            paths=paths,
                            modules=module_names,
                        ),
                        tuple(
                            str(message.content)
                            for message in render_agent_provider_messages(prompt)
                            if message.role in {"system", "user"}
                        ),
                    )
                )
                render_seconds += time.monotonic() - render_started
    print(
        f"prompt-references inventory_seconds={inventory_seconds:.3f} "
        f"render_seconds={render_seconds:.3f} manual_inputs={len(manual_cache)}",
        flush=True,
    )
    return tuple(cases)


def render_matrix(root: Path) -> tuple[RenderCase, ...]:
    try:
        return _render_matrix(root)
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)
