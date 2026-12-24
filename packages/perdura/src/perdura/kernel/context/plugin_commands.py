"""Native Plugin declarations with explicit inheritance release and masking."""

from dataclasses import dataclass
from typing import Self

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.security import (
    SecretLocalDecision,
    substitute_secret_references,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextPluginConfiguration,
    retain_definition_pins,
)
from perdura.kernel.context.operation_source import (
    operation_source,
    validate_live_operation_permission_origin,
)
from perdura.kernel.context.resolution import ResolvedContext, with_builtin_bindings
from perdura.kernel.context.security_commands import (
    ContextSecretChanged,
    apply_context_secret_declaration,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.definition_publication_names import CONTEXT_PLUGIN_BOUND
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.kernel.syscall.commands import RecordSyscallSuccess, decide_record_success
from perdura.kernel.syscall.messages import SYSCALL_SUCCEEDED
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    SchemaVersion,
)
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

CONTEXT_PLUGIN_RELEASED = parse_message_name("context.plugin_released")
CONTEXT_PLUGIN_DISABLED = parse_message_name("context.plugin_disabled")
CONTEXT_PLUGIN_CONFIGURED = parse_message_name("context.plugin_configured")
CONTEXT_BUILTIN_PLUGINS_UPGRADED = parse_message_name(
    "context.builtin_plugins_upgraded"
)
CONTEXT_PLUGIN_CONFIGURATION_RELEASED = parse_message_name(
    "context.plugin_configuration_released"
)


class ContextPluginEdit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)


class ContextPluginBound(ContextPluginEdit):
    binding: PluginBinding


class ContextPluginReleased(ContextPluginEdit):
    name: PluginName


class ContextPluginDisabled(ContextPluginEdit):
    name: PluginName


class ContextPluginConfigured(ContextPluginEdit):
    configuration: ContextPluginConfiguration
    secret_changes: tuple[ContextSecretChanged, ...] = ()


class ContextPluginConfigurationReleased(ContextPluginEdit):
    name: PluginName


class ContextBuiltinPluginUpgrade(BaseModel):
    """One explicitly selected exact replacement and revalidated configuration.

    `refusal` is why the new content does not accept the saved configuration.
    It then stays stored for the content it was saved for and is not in effect.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    old_binding: PluginBinding
    new_binding: PluginBinding
    configuration: ContextPluginConfiguration | None = None
    refusal: str | None = None


class RunBuiltinReplacement(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    old_binding: PluginBinding
    new_binding: PluginBinding


class RunBuiltinPluginUpgrade(BaseModel):
    """The Builtins one unfinished Run uses from the running release on.

    The Run keeps its other Plugins at the exact packages it was admitted with.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    upgrades: tuple[RunBuiltinReplacement, ...] = ()
    releases: tuple[PluginBinding, ...] = ()

    @model_validator(mode="after")
    def _require_a_change(self) -> Self:
        if not (self.upgrades or self.releases):
            raise ValueError("Run Builtin upgrade changes no binding")
        return self


class InferenceBuiltinPluginUpgrade(BaseModel):
    """The Builtins the unfinished Inference uses from the running release on.

    It keeps its other Plugins at the exact packages it was admitted with.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    inference_id: OperationId
    upgrades: tuple[RunBuiltinReplacement, ...] = ()
    releases: tuple[PluginBinding, ...] = ()

    @model_validator(mode="after")
    def _require_a_change(self) -> Self:
        if not (self.upgrades or self.releases):
            raise ValueError("Inference Builtin upgrade changes no binding")
        return self


class ContextBuiltinPluginsUpgraded(ContextPluginEdit):
    expected_log_position: int = Field(ge=0)
    upgrades: tuple[ContextBuiltinPluginUpgrade, ...] = ()
    # Local bindings nothing in the running Host answers: a Builtin it no
    # longer ships or a Catalog package it refuses. Each is released with its
    # configuration.
    releases: tuple[PluginBinding, ...] = ()
    inherited_configurations: tuple[ContextPluginConfiguration, ...] = ()
    runs: tuple[RunBuiltinPluginUpgrade, ...] = ()
    inference: InferenceBuiltinPluginUpgrade | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def changes_declarations(self) -> bool:
        return bool(self.upgrades or self.releases or self.inherited_configurations)

    @model_validator(mode="after")
    def _require_a_change(self) -> Self:
        if not (self.changes_declarations or self.runs or self.inference):
            raise ValueError("Builtin Plugin upgrade changes no binding")
        return self


class UpgradeContextBuiltinPlugins(ContextBuiltinPluginsUpgraded):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class BindContextPlugin(ContextPluginBound):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ReleaseContextPlugin(ContextPluginReleased):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class DisableContextPlugin(ContextPluginDisabled):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ConfigureContextPlugin(ContextPluginConfigured):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
    lifecycle_operation_id: OperationId | None = None
    lifecycle_session_id: str | None = None

    @model_validator(mode="after")
    def _require_lifecycle_pair(self):
        if (self.lifecycle_operation_id is None) != (self.lifecycle_session_id is None):
            raise ValueError(
                "IM setup continuation requires both lifecycle operation and session"
            )
        if (
            self.lifecycle_session_id is not None
            and not self.lifecycle_session_id.strip()
        ):
            raise ValueError("IM setup continuation session identity is empty")
        return self


class ReleaseContextPluginConfiguration(ContextPluginConfigurationReleased):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


def _state(state: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.plugin.state"
    )


def _editing_lifecycle(
    record_lifecycle: ContextLifecycle, payload: ContextPluginEdit
) -> bool:
    return record_lifecycle is ContextLifecycle.OPEN or isinstance(
        payload, ContextBuiltinPluginsUpgraded
    )


def apply_context_plugin_edit(
    context: ContextState, payload: ContextPluginEdit, message_id: MessageId
) -> ContextState:
    record = context.record
    if (
        payload.context_id != record.context_id
        or payload.expected_revision != record.revision
    ):
        raise ContextCommandRefused(
            "Context Plugin declaration owner or revision is stale"
        )
    if record.opened_message_id is None or not _editing_lifecycle(
        record.lifecycle, payload
    ):
        raise ContextCommandRefused("Context is not open for Plugin edits")
    declarations = record.declarations
    changes_declarations = True
    if isinstance(payload, ContextBuiltinPluginsUpgraded):
        changes_declarations = payload.changes_declarations
        if payload.expected_log_position != context.log_position:
            raise ContextCommandRefused("Builtin Plugin upgrade log position is stale")
        changed = _upgraded_builtin_declarations(context, payload, message_id)
    elif isinstance(payload, ContextPluginBound):
        binding = payload.binding
        if binding.binding_message_id != message_id:
            raise ContextCommandRefused(
                "Plugin binding must cite its exact canonical Message"
            )
        changed = declarations.model_copy(
            update={
                "plugin_bindings": (
                    *(
                        item
                        for item in declarations.plugin_bindings
                        if item.name != binding.name
                    ),
                    binding,
                ),
                "disabled_plugins": tuple(
                    name
                    for name in declarations.disabled_plugins
                    if name != binding.name
                ),
            }
        )
    elif isinstance(payload, ContextPluginConfigured):
        configuration = payload.configuration
        if configuration.configuration_message_id != message_id:
            raise ContextCommandRefused(
                "Plugin configuration must cite its canonical Message"
            )
        referenced_names: set[str] = set()

        def observe_reference(name: str) -> str:
            referenced_names.add(name)
            return name

        # Reuse the canonical reference grammar without accessing plaintext.
        substitute_secret_references(
            configuration.config.values, resolve=observe_reference
        )
        prepared_names = tuple(change.name for change in payload.secret_changes)
        if len(prepared_names) != len(frozenset(prepared_names)):
            raise ContextCommandRefused(
                "Plugin configuration repeats a prepared secret"
            )
        for change in payload.secret_changes:
            if (
                change.context_id != payload.context_id
                or change.expected_revision != payload.expected_revision
                or change.decision is not SecretLocalDecision.BIND
                or change.name not in referenced_names
            ):
                raise ContextCommandRefused(
                    "Plugin prepared secrets require the exact owner, revision, "
                    "bind decision and referenced name"
                )
            declarations = apply_context_secret_declaration(declarations, change)
        changed = declarations.model_copy(
            update={
                "plugin_configurations": (
                    *(
                        item
                        for item in declarations.plugin_configurations
                        if item.name != configuration.name
                    ),
                    configuration,
                ),
            }
        )
    elif isinstance(payload, ContextPluginConfigurationReleased):
        changed = declarations.model_copy(
            update={
                "plugin_configurations": tuple(
                    item
                    for item in declarations.plugin_configurations
                    if item.name != payload.name
                ),
            }
        )
    elif isinstance(payload, ContextPluginReleased | ContextPluginDisabled):
        disabled = tuple(
            name for name in declarations.disabled_plugins if name != payload.name
        )
        changed = declarations.model_copy(
            update={
                "plugin_bindings": tuple(
                    item
                    for item in declarations.plugin_bindings
                    if item.name != payload.name
                ),
                "disabled_plugins": (*disabled, payload.name)
                if isinstance(payload, ContextPluginDisabled)
                else disabled,
            }
        )
    else:
        raise ValueError("Unregistered Context Plugin edit")
    validated = revalidate_replaced_nodes(
        changed,
        previous=declarations,
        model_type=ContextDeclarations,
        location="context.plugin.declarations",
    )
    if isinstance(payload, ContextBuiltinPluginsUpgraded):
        context = _with_run_builtins(context, payload.runs, message_id)
        if payload.inference is not None:
            context = _with_inference_builtins(context, payload.inference, message_id)
    return context.model_copy(
        update={
            "definition_pins": retain_definition_pins(
                context.definition_pins,
                tuple(
                    item.new_binding
                    for upgrades in (
                        payload.upgrades,
                        *(run.upgrades for run in payload.runs),
                        () if payload.inference is None else payload.inference.upgrades,
                    )
                    for item in upgrades
                )
                if isinstance(payload, ContextBuiltinPluginsUpgraded)
                else (payload.binding,)
                if isinstance(payload, ContextPluginBound)
                else (),
            ),
            "record": record.model_copy(
                update={
                    # Closing and closed revisions identify the archive cascade
                    # and its reclaim receipt until the Context is reopened.
                    "revision": record.revision
                    + (
                        changes_declarations
                        and record.lifecycle is ContextLifecycle.OPEN
                    ),
                    "declarations": validated,
                }
            ),
        }
    )


def _with_run_builtins(
    context: ContextState,
    upgrades: tuple[RunBuiltinPluginUpgrade, ...],
    message_id: MessageId,
) -> ContextState:
    """Give each named unfinished Run the reviewed Builtin bindings."""

    if not upgrades:
        return context
    by_run = {item.run_id: item for item in upgrades}
    if len(by_run) != len(upgrades) or any(
        run_by_id(context, run_id).phase in SETTLED_RUN_PHASES for run_id in by_run
    ):
        raise ContextCommandRefused(
            "Builtin Plugin upgrade requires distinct unfinished Runs"
        )
    changed: dict[RunId, ResolvedContext] = {}
    for run_id, item in by_run.items():
        changed[run_id] = _replaced_builtins(
            run_by_id(context, run_id).configuration,
            item.upgrades,
            item.releases,
            message_id,
        )
    return context.with_run_configurations(changed)


def _replaced_builtins(
    configuration: ResolvedContext,
    upgrades: tuple[RunBuiltinReplacement, ...],
    releases: tuple[PluginBinding, ...],
    message_id: MessageId,
) -> ResolvedContext:
    """`configuration` with the reviewed Builtins, if it holds the old ones."""

    bound = {
        plugin.name: plugin.binding
        for plugin in configuration.plugins
        if plugin.binding is not None
    }
    replaced = (*(entry.old_binding for entry in upgrades), *releases)
    if (
        len({binding.name for binding in replaced}) != len(replaced)
        or any(bound.get(binding.name) != binding for binding in replaced)
        or any(
            entry.new_binding.name != entry.old_binding.name
            or entry.new_binding.binding_message_id != message_id
            for entry in upgrades
        )
    ):
        raise ContextCommandRefused(
            "Run Builtin upgrade does not match its exact bindings"
        )
    return with_builtin_bindings(
        configuration,
        replacements={entry.old_binding: entry.new_binding for entry in upgrades},
        released=frozenset(binding.name for binding in releases),
    )


def _with_inference_builtins(
    context: ContextState,
    upgrade: InferenceBuiltinPluginUpgrade,
    message_id: MessageId,
) -> ContextState:
    """Give the unfinished Inference the reviewed Builtin bindings.

    Its new configuration is stored beside the admitted one, which the
    admission fact still names.
    """

    active = context.code_runs.active_inference()
    if active is None or active.origin.operation_id != upgrade.inference_id:
        raise ContextCommandRefused(
            "Builtin Plugin upgrade requires the unfinished Inference"
        )
    configuration = _replaced_builtins(
        context.inference_configuration(active.configuration_ref.sha256),
        upgrade.upgrades,
        upgrade.releases,
        message_id,
    )
    context = context.with_inference_configuration(configuration)
    return context.model_copy(
        update={
            "code_runs": context.code_runs.with_inference_configuration_ref(
                upgrade.inference_id, configuration_ref(configuration)
            )
        }
    )


def _upgraded_builtin_declarations(
    context: ContextState,
    payload: ContextBuiltinPluginsUpgraded,
    message_id: MessageId,
) -> ContextDeclarations:
    """Replace the reviewed local pins without changing any other declaration."""

    names = (
        *(item.old_binding.name for item in payload.upgrades),
        *(item.name for item in payload.releases),
        *(item.name for item in payload.inherited_configurations),
    )
    if len(names) != len(frozenset(names)):
        raise ContextCommandRefused("Builtin Plugin upgrade repeats a Plugin name")
    declarations = context.record.declarations
    existing = {item.name: item for item in declarations.plugin_bindings}
    configurations = {item.name: item for item in declarations.plugin_configurations}
    replacements: dict[PluginName, PluginBinding] = {}
    replaced_configurations: dict[PluginName, ContextPluginConfiguration] = {}
    for replacement in payload.inherited_configurations:
        name = replacement.name
        previous = configurations.get(name)
        if (
            (
                name in existing
                and existing[name].content_digest != replacement.config.content_digest
            )
            or name in declarations.disabled_plugins
            or previous is None
            or previous.config.content_digest == replacement.config.content_digest
            or not _same_repinned_configuration(previous, replacement, message_id)
        ):
            raise ContextCommandRefused(
                "Inherited Builtin upgrade must preserve its exact configuration"
            )
        replaced_configurations[name] = replacement

    for item in payload.upgrades:
        old, new = item.old_binding, item.new_binding
        if (
            existing.get(old.name) != old
            or new.name != old.name
            or new.binding_message_id != message_id
            or (new.version, new.content_digest) == (old.version, old.content_digest)
        ):
            raise ContextCommandRefused(
                "Builtin Plugin upgrade does not match its exact preview"
            )
        previous = configurations.get(old.name)
        replacement = item.configuration
        if previous is None:
            if replacement is not None:
                raise ContextCommandRefused(
                    "Builtin Plugin upgrade cannot add configuration"
                )
        elif replacement is None:
            if (
                item.refusal is None
                and previous.config.content_digest == old.content_digest
            ):
                raise ContextCommandRefused(
                    "Builtin Plugin upgrade must state why it leaves a configuration"
                )
        elif (
            item.refusal is not None
            or replacement.config.content_digest != new.content_digest
            or not _same_repinned_configuration(previous, replacement, message_id)
        ):
            raise ContextCommandRefused(
                "Builtin Plugin upgrade must preserve its exact configuration"
            )
        if replacement is not None:
            replaced_configurations[old.name] = replacement
        replacements[old.name] = new
    released = frozenset(item.name for item in payload.releases)
    if any(existing.get(item.name) != item for item in payload.releases):
        raise ContextCommandRefused(
            "Builtin Plugin release does not match its exact binding"
        )
    return declarations.model_copy(
        update={
            "plugin_bindings": tuple(
                replacements.get(item.name, item)
                for item in declarations.plugin_bindings
                if item.name not in released
            ),
            "plugin_configurations": tuple(
                replaced_configurations.get(item.name, item)
                for item in declarations.plugin_configurations
                if item.name not in released
            ),
        }
    )


def _same_repinned_configuration(
    previous: ContextPluginConfiguration,
    replacement: ContextPluginConfiguration,
    message_id: MessageId,
) -> bool:
    return (
        replacement.name == previous.name
        and replacement.configuration_message_id == message_id
        and canonical_json(replacement.config.values)
        == canonical_json(previous.config.values)
        and replacement.config.removals == previous.config.removals
        and replacement.credential_admissions == previous.credential_admissions
    )


@dataclass(frozen=True)
class _Specification:
    command_name: CommandName
    input_model: (
        type[BindContextPlugin]
        | type[ReleaseContextPlugin]
        | type[DisableContextPlugin]
        | type[ConfigureContextPlugin]
        | type[ReleaseContextPluginConfiguration]
        | type[UpgradeContextBuiltinPlugins]
    )
    message_name: MessageName
    payload_model: (
        type[ContextPluginBound]
        | type[ContextPluginReleased]
        | type[ContextPluginDisabled]
        | type[ContextPluginConfigured]
        | type[ContextPluginConfigurationReleased]
        | type[ContextBuiltinPluginsUpgraded]
    )

    def authorize(self, data: BaseModel, state: BaseModel) -> bool:
        request = require_closed_frozen_model_instance(
            data, model_type=self.input_model, location="context.plugin.input"
        )
        context = _state(state)
        return (
            request.context_id == context.record.context_id
            and context.record.opened_message_id is not None
            and _editing_lifecycle(context.record.lifecycle, request)
        )

    def decide(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        request = require_closed_frozen_model_instance(
            data, model_type=self.input_model, location="context.plugin.input"
        )
        payload = self.payload_model.model_validate(
            request.model_dump(
                mode="python",
                exclude={
                    "message_id",
                    "occurred_at",
                    "source",
                    "lifecycle_operation_id",
                    "lifecycle_session_id",
                },
            )
        )
        context = _state(state)
        apply_context_plugin_edit(context, payload, request.message_id)
        messages = [
            Message(
                meta=MessageMeta(
                    id=request.message_id,
                    name=self.message_name,
                    at=request.occurred_at,
                    source=request.source,
                ),
                data=payload,
            )
        ]
        if isinstance(request, ConfigureContextPlugin) and (
            request.lifecycle_operation_id is not None
        ):
            _validate_im_setup_lifecycle_completion(context, request)
            success_command_id = derive_downstream_command_id(
                request.message_id,
                CommandName("context.configure_plugin.complete_im_setup"),
            )
            success_command = RecordSyscallSuccess(
                operation_id=request.lifecycle_operation_id,
                message_id=derive_message_id(success_command_id, 0),
                occurred_at=request.occurred_at,
                result=SyscallResult(value={}),
            )
            messages.extend(decide_record_success(success_command, context.operations))
        return tuple(messages)

    def reduce(self, state: BaseModel, message: Message) -> BaseModel:
        if message.meta.name != self.message_name:
            raise ValueError("Context Plugin reducer received another fact")
        payload = require_closed_frozen_model_instance(
            message.data, model_type=self.payload_model, location="context.plugin.fact"
        )
        return apply_context_plugin_edit(_state(state), payload, message.meta.id)


_SPECIFICATIONS = (
    _Specification(
        CommandName("context.upgrade_builtin_plugins"),
        UpgradeContextBuiltinPlugins,
        CONTEXT_BUILTIN_PLUGINS_UPGRADED,
        ContextBuiltinPluginsUpgraded,
    ),
    _Specification(
        CommandName("context.configure_plugin"),
        ConfigureContextPlugin,
        CONTEXT_PLUGIN_CONFIGURED,
        ContextPluginConfigured,
    ),
    _Specification(
        CommandName("context.release_plugin_configuration"),
        ReleaseContextPluginConfiguration,
        CONTEXT_PLUGIN_CONFIGURATION_RELEASED,
        ContextPluginConfigurationReleased,
    ),
    _Specification(
        CommandName("context.bind_plugin"),
        BindContextPlugin,
        CONTEXT_PLUGIN_BOUND,
        ContextPluginBound,
    ),
    _Specification(
        CommandName("context.release_plugin"),
        ReleaseContextPlugin,
        CONTEXT_PLUGIN_RELEASED,
        ContextPluginReleased,
    ),
    _Specification(
        CommandName("context.disable_plugin"),
        DisableContextPlugin,
        CONTEXT_PLUGIN_DISABLED,
        ContextPluginDisabled,
    ),
)


def plugin_command_definitions() -> tuple[CommandDefinition, ...]:
    return tuple(
        CommandDefinition(
            name=spec.command_name,
            actor_scope=ActorScope.CONTEXT,
            input_model=spec.input_model,
            fingerprint_projector=default_fingerprint_projector(spec.input_model),
            authorizer=spec.authorize,
            decision=spec.decide,
            emitted_message_names=(
                (spec.message_name, SYSCALL_SUCCEEDED)
                if spec.command_name == CommandName("context.configure_plugin")
                else (spec.message_name,)
            ),
        )
        for spec in _SPECIFICATIONS
    )


def _validate_im_setup_lifecycle_completion(
    context: ContextState, request: ConfigureContextPlugin
) -> None:
    """Keep the plugin write and its admitted lifecycle in one kernel decision."""

    operation_id = request.lifecycle_operation_id
    session_id = request.lifecycle_session_id
    if operation_id is None or session_id is None:
        raise ContextCommandRefused("IM setup continuation identity is incomplete")
    lifecycle = context.operations.get(operation_id)
    if lifecycle is None:
        raise ContextCommandRefused(
            "IM profile write requires its exact executing setup lifecycle"
        )
    lifecycle_arguments = lifecycle.request.arguments
    if not isinstance(lifecycle_arguments, dict):
        raise ContextCommandRefused("IM setup lifecycle arguments are not an object")
    if (
        lifecycle.context_id != request.context_id
        # A Step's setup has its Run; one code started has none.
        or (
            lifecycle.run_id is None
            and not isinstance(lifecycle.origin, CodeRunOperationOrigin)
        )
        or lifecycle.phase is not OperationPhase.EXECUTING
        or lifecycle.request.name != SyscallName("im.setup.lifecycle")
        or lifecycle_arguments.get("kind") != "im_setup_lifecycle"
        or lifecycle_arguments.get("session_id") != session_id
    ):
        raise ContextCommandRefused(
            "IM profile write requires its exact executing setup lifecycle"
        )
    source_identity = lifecycle_arguments.get("source_operation_id")
    source = (
        context.operations.get(OperationId(source_identity))
        if isinstance(source_identity, str)
        else None
    )
    if (
        source is None
        or source.context_id != request.context_id
        or source.run_id != lifecycle.run_id
        or source.origin != lifecycle.origin
        or context.operations.origin_step_id(source)
        != context.operations.origin_step_id(lifecycle)
        or source.request.name
        not in {SyscallName("im.setup.begin"), SyscallName("im.setup.refresh")}
        or source.outcome not in {None, OperationOutcome.SUCCEEDED}
    ):
        raise ContextCommandRefused(
            "IM profile write does not match its admitted setup operation"
        )
    source_tool = source.request.tool_name or ""
    lifecycle_tool = lifecycle.request.tool_name or ""
    source_arguments = source.request.arguments
    if not isinstance(source_arguments, dict):
        raise ContextCommandRefused("IM setup source arguments are not an object")
    suffix = (
        ".setup.begin"
        if source.request.name == SyscallName("im.setup.begin")
        else ".setup.refresh"
    )
    expected_scope = (
        source_arguments.get("scope")
        if source.request.name == SyscallName("im.setup.begin")
        else "context"
    )
    if (
        source_tool != lifecycle_tool
        or not source_tool.startswith("comms.")
        or not source_tool.endswith(suffix)
        or expected_scope != "context"
        or (
            source.request.name == SyscallName("im.setup.refresh")
            and source_arguments.get("session_id") != session_id
        )
    ):
        raise ContextCommandRefused(
            "IM profile write is outside its original native Context setup Tool"
        )
    profile_name = lifecycle_arguments.get("name")
    if not isinstance(profile_name, str) or not profile_name.strip():
        raise ContextCommandRefused("IM setup lifecycle has no exact profile identity")
    if source.request.name == SyscallName("im.setup.begin"):
        source_profile_name = source_arguments.get("name") or "main"
        if source_profile_name != profile_name:
            raise ContextCommandRefused(
                "IM setup profile does not match its admitted begin operation"
            )
    try:
        im_configuration = IMPluginConfig.model_validate(
            request.configuration.config.values
        )
    except ValidationError as error:
        raise ContextCommandRefused(
            "IM profile write does not contain a valid profile configuration"
        ) from error
    profile_matches = tuple(
        profile for profile in im_configuration.profiles if profile.name == profile_name
    )
    if len(profile_matches) != 1:
        raise ContextCommandRefused(
            "IM profile write does not match its admitted profile identity"
        )
    raw_binding = lifecycle_arguments.get("provider_binding")
    if not isinstance(raw_binding, dict):
        raise ContextCommandRefused("IM setup lifecycle has no provider binding")
    binding_name = raw_binding.get("name")
    binding_digest = raw_binding.get("content_digest")
    if binding_name != str(request.configuration.name) or binding_digest != str(
        request.configuration.config.content_digest
    ):
        raise ContextCommandRefused(
            "IM profile write does not match its admitted provider binding"
        )
    if lifecycle.run_id is None:
        # Code started it: it goes on while its Context is open, after the
        # code ended.
        validate_live_operation_permission_origin(
            operation_source(
                context, lifecycle, goal_epoch=context.record.permission_goal_epoch
            ),
            context,
            require_interactive=False,
        )
        return
    run = run_by_id(context, lifecycle.run_id)
    step_id = context.operations.origin_step_id(source)
    step = None if step_id is None else legacy_steps.find_step(context, step_id)
    if (
        run.phase not in {RunPhase.RUNNING, RunPhase.WAITING}
        or run.attempt is None
        or step is None
        or step.run_id != lifecycle.run_id
        or step.attempt != run.attempt
    ):
        raise ContextCommandRefused(
            "IM setup lifecycle is outside its live source Run attempt"
        )


def plugin_message_definitions() -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=spec.message_name,
            scope=MessageScope.CONTEXT,
            payload=spec.payload_model,
            schema_version=SchemaVersion(1),
            reducer=spec.reduce,
        )
        for spec in _SPECIFICATIONS
    )
