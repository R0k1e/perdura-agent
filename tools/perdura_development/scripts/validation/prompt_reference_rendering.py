"""Render prompt reference fixtures using the production builders.

Each case renders the native inference prompt of one role and phase, and
the names a CodeRun of that role reaches: the modules its sandbox namespace
binds and the `me` it binds.
"""

import inspect
import re
import sqlite3
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_type_hints

from helpers.builtin_plugins import builtin_plugin_package_snapshot, builtin_registry
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneFilesystem,
    AgentDataPlaneSkill,
    TimezonePolicy,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.info_doc import InfoDoc
from perdura.app.plugin_host.code_run_tool_surface import (
    code_run_capabilities,
    code_run_tool_docs,
)
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.released_upgrade.object_tables import (
    create_object_tables,
)
from perdura.infra.plugin.package_archive import read_plugin_package_contents
from perdura.infra.runtime.sandbox.bootstrap import (
    TaskExecutionNamespace,
    build_system_namespace,
)
from perdura.infra.runtime.sandbox.bootstrap_commands import build_tools
from perdura.infra.runtime.sandbox.code_run_me import CodeRunMe
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceExecution,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.models import ContextMetadata, ContextRecord
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
    resolve_context,
)
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.execution.agent_prompt_sections import PromptEntry
from perdura.kernel.execution.inference_prompt import (
    InferenceFacts,
    render_inference_prompt,
)
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    StepParentBinding,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.plugins.tool.docs import ToolDocProvider
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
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


def _rows_of(record: ContextRecord) -> RowReader:
    """The rows of a Context nothing has happened in yet."""

    connection = sqlite3.connect(":memory:")
    create_object_tables(connection)
    store = SQLiteRows(connection, LogPosition(0))
    ContextTransaction(store, LogPosition(0)).put(
        ContextMetadata.model_validate(
            record.model_dump(include=set(ContextMetadata.model_fields))
        )
    )
    return RowReader(store)


# The catalog order the Host gives a CodeRun.
MODULE_ORDER = ("workspace", "agents", "comms")
PERMISSIONS = tuple(
    PromptEntry(name=name, text=f"# {name}: {verdict}")
    for name, verdict in (
        ("write", "me.workspace allowed; me.agentdir allowed; me.userdir allowed"),
        ("read", "files on this computer allowed"),
        ("network", "allowed"),
    )
)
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
    namespace: TaskExecutionNamespace, modules: tuple[str, ...], me: CodeRunMe
) -> tuple[str, ...]:
    """The names a CodeRun reaches from `me` and the modules it binds."""

    objects = deque((("me", me, 0),))
    objects.extend(
        (name, namespace[name], 0)
        for name in modules
        if "." not in name and namespace.resolve_public_name(name) is not None
    )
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
    me_paths = code_run_me_paths()
    manual_cache: dict[str, tuple[dict[str, InfoDoc], tuple[str, ...]]] = {}
    inventory_seconds = render_seconds = 0.0
    for level in LEVELS:
        registry = builtin_registry()
        lineage: list[ContextRecord] = []
        for role, layer, goal in LAYERS:
            context_id = ContextId(f"reference-{role}")
            parent = lineage[-1].context_id if lineage else None
            opened = MessageId(f"reference-{role}-opened")
            record = ContextRecord(
                context_id=context_id,
                parent_context_id=parent,
                layer=layer,
                instructions=goal,
                creation_message_id=opened,
            )
            lineage.append(record)
            configuration = resolve_context(ContextLineage(nodes=tuple(lineage)))
            # The native prompt and `man` describe what a CodeRun can call.
            snapshot = code_run_tool_docs(registry, configuration)
            process = SandboxProcessContext(
                patch={
                    "tool_docs_snapshot": snapshot,
                    "builtin_module_specs": [
                        spec.model_dump(mode="json")
                        for spec in registry.sandbox_modules(snapshot.tool_specs)
                    ],
                    "top_level_tool_specs": [
                        spec.model_dump(mode="json")
                        for spec in registry.sandbox_top_level_tools(
                            snapshot.tool_specs
                        )
                    ],
                    "sandbox_ctx_setter_spec": {
                        "module": "perdura.abi.execution.current_context",
                        "callable": "set_sandbox_ctx",
                    },
                },
                context_id=context_id,
                run_id=None,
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
            me = CodeRunMe(
                CodeRunContextBinding(
                    context_id=context_id,
                    instructions=goal,
                    workspace=root,
                    agentdir=root,
                    userdir=root,
                    dashboard_channel_id=ChannelId(f"reference-{role}-dashboard"),
                    parent=None
                    if parent is None
                    else StepParentBinding(
                        channel_id=ChannelId(f"reference-{role}-parent"),
                        owner_context_id=context_id,
                    ),
                )
            )
            paths = tuple(
                sorted({*collect_paths(namespace, module_names, me), *me_paths})
            )
            inventory_seconds += time.monotonic() - inventory_started
            rows = _rows_of(record)
            admission = InferenceAdmission(
                context_id=context_id,
                origin=ContextInferenceOrigin(
                    operation_id=OperationId(f"reference-{role}"),
                    input_message_id=opened,
                ),
                admission_message_id=MessageId(f"reference-{role}-admission"),
                admitted_at=OccurredAt(1),
                request_message_id=MessageId(f"reference-{role}-request"),
                configuration_ref=RunConfigurationRef(sha256="0" * 64, size=1),
                request_flags=RequestFlags(),
                permission_goal_epoch=0,
                goal_revision=0,
                responsible_endpoint_id=context_endpoint_id(context_id),
            )
            execution = InferenceExecution(admission, BuiltContext(configuration))
            for index, phase in enumerate(PHASES):
                render_started = time.monotonic()
                # A Skill activated by the first phase's code is active after it.
                facts = InferenceFacts(
                    capabilities=code_run_capabilities(
                        snapshot, module_order=MODULE_ORDER
                    ),
                    plane=AgentDataPlane(
                        context=AgentDataPlaneContext(
                            context_id=context_id, instructions=goal
                        ),
                        skills=(active_skill,) if index else (),
                        filesystem=AgentDataPlaneFilesystem(
                            workdir=str(root), shared=str(root), user_root=str(root)
                        ),
                        timezone_policy=TimezonePolicy(),
                    ),
                    permissions=PERMISSIONS,
                )
                prompt = render_inference_prompt(
                    rows,
                    execution,
                    admission.origin,
                    now=OccurredAt(2) if phase == "woken" else None,
                    facts=facts,
                ).snapshot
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
                            for message in prompt.provider_messages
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
