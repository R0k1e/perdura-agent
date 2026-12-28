"""Gather what one inference reads from outside its Context's own sections."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import NamedTuple

from anyio import to_thread
from perdura.abi.execution.reference_input import StepReferenceInput
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, GrantExtent
from perdura.abi.execution.workdir import attachment_absolute_path
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDataPlaneContribution,
    AgentDataPlaneFilesystem,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message_transform import (
    AgentVisibleMessageMemoryHit,
    MediaRefBlock,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.data_plane import HOST_DATA_PLANE_OWNER
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    PermissionObject,
    PermissionRequirement,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.context_memory_access import NativeMemoryCaller
from perdura.app.context_reference_delivery import version_delivery
from perdura.app.plugin_host.code_run_tool_surface import (
    code_run_capabilities,
    code_run_tool_docs,
)
from perdura.app.plugin_host.registry_contracts import PluginPackage
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.infra.coderun.host_services import CodeHostServices
from perdura.infra.coderun.source_checks import (
    HostFileAuthority,
    host_file_authority_held,
)
from perdura.infra.plugin.message_guides import GuideInputs, PluginMessageGuides
from perdura.infra.plugin.run_bound_capabilities import format_mcp_server_lines
from perdura.infra.runtime.execution.attachment_materialization import (
    HeldAttachment,
    context_attachments,
    materialize_attachments,
)
from perdura.infra.runtime.execution.data_plane_resolution import (
    inference_data_plane_declarations,
    resolve_data_plane_content,
)
from perdura.infra.runtime.execution.eager_mcp_activation import (
    mcp_connected_ahead_lines,
    mcp_servers_connected_ahead,
)
from perdura.infra.runtime.execution.memory_runtimes import BoundMemory
from perdura.infra.runtime.sandbox.boundary_notice import agent_boundary_notice
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.infra.runtime.sandbox.workdir_traversal import list_workdir
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import InferenceExecution
from perdura.kernel.context.context_sections import PromptChange
from perdura.kernel.context.flag_rows import limit_beside_running_code
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.namespace_rows import namespace_lineage
from perdura.kernel.context.rows import INPUT, MESSAGE, RESOURCE, context_of
from perdura.kernel.execution.agent_prompt_instruction_entries import (
    instruction_section,
    skill_instruction_entry,
)
from perdura.kernel.execution.agent_prompt_sections import (
    PromptEntry,
    changes,
    named_entries,
)
from perdura.kernel.execution.inference_prompt import (
    InferenceFacts,
    is_first_inference,
)
from perdura.kernel.execution.namespace_generation import NamespaceGenerationUnreadable
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.execution.workdir_listing import WorkdirListing
from perdura.kernel.inbox.claims import is_opening_input, sound_input
from perdura.kernel.memory.message_recall import recall_text_memory
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.run.failure import InferenceRequestFailed
from perdura.kernel.run.generation_recovery import (
    namespace_checkpoint_notes,
    read_latest_namespace_generation,
)
from perdura.kernel.run.runtime_projection import instance_flags
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
)

# What a Provider reads as an image. Another file is named with its path, and
# code opens it.
_IMAGE_TYPES = frozenset({"image/gif", "image/jpeg", "image/png", "image/webp"})
# A host no rule names: what the policy says of it, it says of any other.
_ANY_HOST = "any-host.invalid"
_MODULE_ORDER = ("workspace", "agents", "comms")


def _verdict(
    authority: HostFileAuthority, target: PermissionObject, level: PermissionLevel
) -> str:
    """The answer the check itself gives a call that needs ``target``."""

    decision = authority.policy.resolve(
        (PermissionRequirement(object=target, level=level),),
        ownership=authority.compiled.ownership,
    )
    if decision.permits_effect:
        return "allowed"
    return "refused" if decision.denied else "needs approval"


def permission_lines(authority: HostFileAuthority) -> tuple[PromptEntry, ...]:
    """What code may write, read and connect to, each asked of the check."""

    def files(path: Path, level: PermissionLevel) -> str:
        return _verdict(
            authority,
            authority.compiled.sources.object_at(
                path, extent=FilesystemObjectExtent.DIRECTORY
            ),
            level,
        )

    root = Path(authority.filesystem.workdir.anchor)
    home = authority.policy.home or Path.home()
    folders = (
        ("me.workspace", authority.filesystem.workdir),
        ("me.agentdir", authority.filesystem.shared_root),
        ("me.userdir", authority.filesystem.user_root),
        ("any other folder", root),
    )
    write = "; ".join(
        f"{name} {files(path, PermissionLevel.READ_WRITE)}" for name, path in folders
    )
    read = "; ".join(
        f"{name} {files(path, PermissionLevel.READ)}"
        for name, path in (
            ("files on this computer", root),
            ("key and credential files", home / ".ssh"),
        )
    )
    network = _verdict(
        authority,
        NetworkEndpointPermissionObject(
            instance_id=authority.policy.instance_id,
            namespace=NetworkNamespace.TASK,
            host=_ANY_HOST,
            port=443,
        ),
        PermissionLevel.READ_WRITE,
    )
    return tuple(
        PromptEntry(name=name, text=f"# {name}: {verdict}")
        for name, verdict in (("write", write), ("read", read), ("network", network))
    )


def _granted_line(entry: AlwaysAllowEntry) -> PromptEntry:
    below = " and what is under it" if entry.extent is GrantExtent.CONTAINING else ""
    name = f"{entry.kind.value}: {entry.target}{below}"
    return PromptEntry(name=name, text=f"# {name}")


@dataclass(frozen=True)
class ContextInferenceFacts:
    """Read files, permissions, memory and deliveries as they are now."""

    runtime: CodeHostServices
    holds_process: Callable[[ContextId], bool]
    guides: PluginMessageGuides = field(default_factory=PluginMessageGuides)

    async def __call__(
        self,
        context_id: ContextId,
        inference: InferenceExecution,
        input_message_id: MessageId,
        *,
        anchor: MessageId | None,
        maintenance: bool,
        now: OccurredAt,
    ) -> InferenceFacts:
        runtime = self.runtime
        async with runtime.coordinator.hold():
            # A permission may change after the inference was dispatched. What
            # its code may do is read from the Context as it is now.
            current = await runtime.contexts.now(context_id)
            requested = inference.admission.request_flags
            limit = await runtime.contexts.read(
                context_id,
                partial(
                    limit_beside_running_code,
                    flags=requested,
                    instance=instance_flags(
                        await runtime.configurations.runtime_file_policy(current)
                    ),
                ),
            )
            security = requested if limit is None else limit.flags
            authority = await host_file_authority_held(
                runtime, current, security=security
            )
            references = await runtime.authorities.references.deliver_held(
                current.record.context_id, delivery=version_delivery
            )
        registry = runtime.configurations.runtime_for(authority.configuration).registry
        packages = registry.list_plugin_packages()
        tool_docs = code_run_tool_docs(registry, authority.configuration)
        mcp_config = project_context_runtime_config(
            PluginName("tool-mcp"),
            configuration=authority.configuration,
            registry=registry,
            secret_backend=runtime.secret_backend,
        )
        effective_mcp = runtime.capabilities.effective_mcp_servers(
            authority.configuration, runtime_config=mcp_config
        )
        callable_mcp = frozenset(
            item.connect_id for item in effective_mcp if item.can_be_called
        )
        servers = {
            public_name: server
            for public_name, server in mcp_servers_connected_ahead(mcp_config).items()
            if server in callable_mcp
        }
        mcp_descriptions = {
            item.connect_id: " ".join(item.description.split())
            for item in effective_mcp
            if item.description
        }
        effective_mcp_servers = format_mcp_server_lines(
            effective_mcp, exclude=frozenset(servers.values())
        )
        held = await runtime.contexts.read(
            context_id,
            partial(
                _held_facts,
                input_message_id=input_message_id,
                anchor=None if maintenance else anchor,
                beside=() if maintenance else inference.admission.additional_input_ids,
                servers=servers,
                mcp_descriptions=mcp_descriptions,
                inference_id=inference.admission.origin.operation_id,
                guide_inputs=(
                    ()
                    if maintenance
                    else (
                        anchor,
                        input_message_id,
                        *inference.admission.additional_input_ids,
                    )
                ),
                guides=self.guides,
                packages=packages,
            ),
        )
        initial_workspace: WorkdirListing | None = None
        if not maintenance and held.first_inference:
            initial_workspace = await to_thread.run_sync(
                list_workdir, str(authority.filesystem.workdir)
            )
        await to_thread.run_sync(
            partial(
                materialize_attachments,
                held.attachments,
                instance_root=runtime.instance_root,
                context_id=context_id,
                private_root=authority.filesystem.shared_root,
            )
        )
        policy = authority.policy
        memory = await runtime.memory.native_binding(
            NativeMemoryCaller(
                context_id=inference.admission.context_id,
                configuration=inference.configuration,
                permission_goal_epoch=inference.admission.permission_goal_epoch,
                security=security,
                inference=inference.admission,
            )
        )
        plane = await self._plane(
            current.record, inference, authority, references, tool_docs, memory
        )
        return InferenceFacts(
            capabilities=code_run_capabilities(tool_docs, module_order=_MODULE_ORDER),
            plane=plane,
            permissions=permission_lines(authority),
            granted=tuple(
                _granted_line(entry)
                for entry in dict.fromkeys(
                    (
                        *policy.lineage.always_allow,
                        *policy.lineage.workspace_grants,
                    )
                )
            ),
            recalled=()
            if maintenance
            else await self._recalled(memory, held.queries, now=now),
            guides=()
            if maintenance
            else await self.guides.for_inference(
                packages,
                held.guides,
                context=current.record,
                tool_docs=tool_docs,
                user_timezone=authority.configuration.settings.user_timezone,
            ),
            media=()
            if maintenance
            else tuple(self._images(context_id, authority, held.images)),
            inactive_skills=runtime.capabilities.inactive_skill_lines(
                inference.configuration, inference.admission.effective_skills
            ),
            mcp_servers=effective_mcp_servers,
            mcp_connected_ahead=held.connected_ahead,
            initial_workspace=initial_workspace,
            recovery=await self._recovery(context_id),
        )

    async def _recovery(self, context_id: ContextId) -> tuple[str, ...]:
        """What the committed generation can restore before the first code starts."""
        if self.holds_process(context_id):
            return ()
        runtime = self.runtime
        lineage = await runtime.contexts.read(
            context_id,
            partial(
                namespace_lineage,
                keep=runtime.bootstrap.runtime.residency.namespace_generation_keep,
            ),
        )
        if not lineage:
            return ()
        store = FilesystemNamespaceGenerationStore(runtime.instance_root)
        try:
            checkpoint = await read_latest_namespace_generation(
                store.read_observation, context_id, lineage
            )
        except NamespaceGenerationUnreadable as error:
            return (str(error),)
        return namespace_checkpoint_notes(lineage, checkpoint)

    def skill_update(
        self,
        inference: InferenceExecution,
        previous: tuple[ExecutionSkillPin, ...],
        current: tuple[ExecutionSkillPin, ...],
    ) -> tuple[PromptChange, ...]:
        def entries(pins: tuple[ExecutionSkillPin, ...]) -> dict[str, str]:
            skills = self.runtime.capabilities.skills_for_configuration(
                configuration=inference.configuration, pins=pins
            )
            section = instruction_section(
                tuple(
                    skill_instruction_entry(name=item.name, content=item.content)
                    for item in skills
                )
            )
            return named_entries((section,))

        before = {name: sha256_hex(text) for name, text in entries(previous).items()}
        return changes(before, entries(current))

    async def _plane(
        self,
        context: ContextRecord,
        inference: InferenceExecution,
        authority: HostFileAuthority,
        references: tuple[StepReferenceInput, ...],
        tool_docs: ToolDocsSnapshot,
        memory: BoundMemory | None,
    ) -> AgentDataPlane:
        """``me``, instruction files, Skills, memory index and Plugin content.

        Subscriptions, names and history have their own entries in the
        Context's sections, so they are not repeated here.
        """

        filesystem = authority.filesystem
        registry = self.runtime.configurations.runtime_for(
            inference.configuration
        ).registry
        content = await resolve_data_plane_content(
            (
                *inference_data_plane_declarations(memory),
                *registry.list_data_plane_surface_declarations(),
            ),
            context_shared_root=filesystem.shared_root,
            run_workdir_root=filesystem.workdir,
            context_id=context.context_id,
            run_id=RunId(str(inference.admission.origin.operation_id)),
            continued_by=lambda path: f"open({path!r}).read()",
        )
        return AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=context.context_id,
                instructions=context.instructions,
                reference_inputs=references,
            ),
            filesystem=AgentDataPlaneFilesystem(
                workdir=str(filesystem.workdir),
                shared=str(filesystem.shared_root),
                user_root=str(filesystem.user_root),
            ),
            contributions=(
                AgentDataPlaneContribution(
                    kind="execution_boundary",
                    title="Execution Boundary",
                    owner=HOST_DATA_PLANE_OWNER,
                    body=agent_boundary_notice(authority.boundary),
                    source="host-runtime",
                    scope="run",
                    placement=SectionPlacement.DEFINITION,
                ),
                *content.contributions,
            ),
            skills=self.runtime.capabilities.skills_for_configuration(
                configuration=inference.configuration,
                pins=inference.admission.effective_skills,
                tool_docs=tool_docs,
            ),
            timezone_policy=TimezonePolicy(
                user_timezone=authority.configuration.settings.user_timezone
            ),
        )

    async def _recalled(
        self, memory: BoundMemory | None, queries: tuple[str, ...], *, now: OccurredAt
    ) -> tuple[AgentVisibleMessageMemoryHit, ...]:
        if memory is None:
            return ()
        at = datetime.fromtimestamp(float(now), UTC)
        hits: list[AgentVisibleMessageMemoryHit] = []
        for query in queries:
            try:
                found = await recall_text_memory(
                    query, runtimes=memory.runtimes, policy=memory.recall_policy, now=at
                )
            except PermissionError as error:
                # A refusal is a result even if a concurrent stop closed the
                # resource. A resource lost to the stop raises ProviderRequestStopped.
                raise InferenceRequestFailed(
                    f"Memory recall failed: {error}",
                    agent_sentence="This Agent could not read its memory.",
                    model_failure=None,
                ) from error
            hits.extend(found)
        return tuple(hits)

    def _images(
        self,
        context_id: ContextId,
        authority: HostFileAuthority,
        images: tuple[HeldAttachment, ...],
    ) -> Iterator[MediaRefBlock]:
        stored = self.runtime.authorities.resources(context_id)
        for attachment, record in images:
            yield MediaRefBlock(
                path=stored.content_path(record),
                filename=attachment.name,
                media_type=str(record.media_type),
                sha256=str(record.digest),
                source_path=str(
                    attachment_absolute_path(
                        authority.filesystem.shared_root,
                        str(attachment.resource_id),
                        attachment.name,
                    )
                ),
                resource_id=str(attachment.resource_id),
            )


class _HeldFacts(NamedTuple):
    """What the Context's own rows give one inference beside its sections."""

    attachments: tuple[HeldAttachment, ...]
    images: tuple[HeldAttachment, ...]
    queries: tuple[str, ...]
    connected_ahead: tuple[PromptEntry, ...]
    first_inference: bool
    guides: GuideInputs


def _held_facts(
    rows: RowReader,
    *,
    input_message_id: MessageId,
    anchor: MessageId | None,
    beside: tuple[MessageId, ...],
    servers: dict[str, str],
    mcp_descriptions: dict[str, str],
    inference_id: OperationId,
    guide_inputs: tuple[MessageId | None, ...],
    guides: PluginMessageGuides,
    packages: tuple[PluginPackage, ...],
) -> _HeldFacts:
    claimed = _input_messages(rows, input_message_id, beside)
    messages = claimed
    if anchor is not None and all(message.message_id != anchor for message in claimed):
        original = rows.get(MESSAGE, str(anchor))
        if original is not None:
            messages = (original, *claimed)
    return _HeldFacts(
        attachments=context_attachments(rows),
        images=tuple(
            (attachment, record)
            for message in messages
            for attachment in message.attachments
            if (record := rows.get(RESOURCE, str(attachment.resource_id))) is not None
            and str(record.media_type) in _IMAGE_TYPES
        ),
        queries=_input_texts(rows, input_message_id, claimed),
        connected_ahead=mcp_connected_ahead_lines(rows, servers, mcp_descriptions),
        first_inference=is_first_inference(rows, inference_id),
        guides=guides.read_inputs(rows, guide_inputs, packages),
    )


def _input_messages(
    rows: RowReader,
    input_message_id: MessageId,
    beside: tuple[MessageId, ...],
) -> tuple[PostedCommunicationMessage, ...]:
    """The messages claimed as inputs, once each in claim order."""

    taken = (sound_input(rows, input_id) for input_id in beside)
    named = (
        input_message_id,
        *(entry.source_message_id for entry in taken if entry is not None),
    )
    return tuple(
        message
        for message_id in dict.fromkeys(named)
        if message_id is not None
        and (message := rows.get(MESSAGE, str(message_id))) is not None
    )


def _input_texts(
    rows: RowReader,
    input_message_id: MessageId,
    messages: tuple[PostedCommunicationMessage, ...],
) -> tuple[str, ...]:
    """What the input says, in its author's words."""

    said = tuple(
        message.content.text
        for message in messages
        if isinstance(message.content, TextMessageContent)
    )
    if said:
        return said
    if is_opening_input(rows, input_message_id):
        return (context_of(rows).instructions,)
    entry = rows.sound_row(INPUT, str(input_message_id))
    if entry is None or not isinstance(entry.body, dict):
        return ()
    for key in ("text", "content"):
        value = entry.body.get(key)
        if isinstance(value, str) and value.strip():
            return (value,)
    return ()


__all__ = ["ContextInferenceFacts", "permission_lines"]
