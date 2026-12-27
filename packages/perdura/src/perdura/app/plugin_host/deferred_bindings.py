"""Deferred, owner-scoped bindings for admitted Plugin declarations."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from inspect import isawaitable, iscoroutinefunction
from pathlib import Path
from threading import Lock
from typing import Protocol, runtime_checkable

import anyio
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.handle_work import (
    EffectDeparture,
    HandleWork,
    PreparedHandleWork,
)
from perdura.abi.execution.syscall import SyscallResult
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.browser import BrowserConfig, project_browser_config_values
from perdura.abi.plugin.config_provider import PluginConfigProvider
from perdura.abi.plugin.configuration import (
    PluginConfigCredentialField,
    PluginConfigCredentialReference,
    PluginConfigEditorKind,
    PluginConfigInheritanceUnit,
    PluginConfigNormalization,
    PluginConfigOperatorOwnedField,
    PluginConfigService,
    PluginConfigSnapshot,
    RegisteredPluginConfigProvider,
)
from perdura.abi.plugin.data_plane import DataPlaneResidentContentRequest
from perdura.abi.plugin.declaration_document import (
    PluginConfigProviderDocument,
    PluginGatewaySurfaceDocument,
    PluginHookDocument,
    PluginKernelRegistrarDocument,
    PluginMemorySurfaceDocument,
    PluginOperationDocument,
    PluginProviderSurfaceDocument,
)
from perdura.abi.plugin.gateway import GatewaySpecSource, IMProviderSpec
from perdura.abi.plugin.hooks import Hook, HookInput, HookResult
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    PermissionTargetEvidence,
    PluginKernelOpContextScope,
    PluginKernelOpProcessScope,
    PluginKernelOpRegistrar,
    PluginKernelOpRunScope,
    PluginKernelOpShutdown,
    PreparedEffectPort,
    effect_needs_its_code,
)
from perdura.abi.plugin.im_config_view import IMPluginConfigView
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.memory_provider import (
    MemoryFileEvidence,
    MemoryFilesystemPort,
    MemoryRuntime,
)
from perdura.abi.plugin.memory_records import (
    MemoryContextSnapshot,
    MemoryRecord,
    MemorySearchFilters,
    MemorySearchHit,
)
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.permission import (
    FilesystemRefusalAliases,
    PermissionDisclosureContext,
    PermissionRequirement,
    RequestDisplay,
)
from perdura.abi.plugin.port import PluginPortContext, PluginPortHandler
from perdura.abi.plugin.provider import (
    ILLMService,
    LLMMessage,
    ModelCompletion,
    ProviderCapability,
    ProviderError,
    ProviderInferenceConfig,
    ProviderSpec,
)
from perdura.abi.plugin.resource_driver import FDResource, HeldResource
from perdura.abi.plugin.runtime_settings import (
    EffectiveMcpServer,
    MCPSettingsView,
    PackageMcpServer,
    ToolRuntimeConfigServicePort,
)
from perdura.abi.plugin.security import SecretBindingMetadataReader
from perdura.abi.plugin.ui import PluginUiResolver
from perdura.abi.plugin.web_search_configuration import project_web_search_config_values
from perdura.abi.tool.handle_status import SessionState
from perdura.app.plugin_host.runtime_context import PluginRuntimeContext
from perdura.app.secret_reads import (
    keeping_secrets,
    off_the_event_loop,
    secrets_at_hand,
    with_secrets,
)
from perdura.kernel.execution.handle_authorities import (
    HeldObjectAuthority,
    HeldSessionAuthority,
)
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import BaseModel
from returns.result import Result


@runtime_checkable
class ProviderImplementation(Protocol):
    """Loads something the first request of a provider needs."""

    def __call__(self) -> object: ...


@runtime_checkable
class _RuntimeFactory(Protocol):
    def __call__(self, context: object) -> object: ...


@runtime_checkable
class _ReferenceCallable(Protocol):
    # Type-boundary rationale: admitted callback references carry the signature
    # of their declaration slot; the resolved runtime object is checked here.
    def __call__(self, *args: object, **kwargs: object) -> object: ...


type SecretReads = Callable[[], tuple[Callable[[], object], ...]]
"""What a package reads of the secret store, one read for each value."""


def with_its_secrets(work: HandleWork) -> HandleWork:
    """The same work, which goes on with the secrets its start had at hand."""

    return replace(work, run=keeping_secrets(work.run))


class _OnceValue[Runtime]:
    """One resource-owned synchronous attempt with success publication and retry."""

    def __init__(
        self, create: Callable[[], Runtime], *, secret_reads: SecretReads
    ) -> None:
        self._create = create
        self.secret_reads = secret_reads
        self._lock = Lock()
        # The attempt that runs, or the one that succeeded.
        self._attempt: Future[Runtime] | None = None
        self._value: Runtime | None = None

    @property
    def acquired(self) -> Runtime | None:
        return self._value

    def get(self) -> Runtime:
        while True:
            attempt = self._attempted()
            error = attempt.exception()
            if error is None or isinstance(error, Exception):
                return attempt.result()
            # It ended for its own caller alone, which may begin it again.

    def _attempted(self) -> Future[Runtime]:
        """The attempt of this caller, which succeeded, or that of another one."""

        with self._lock:
            if self._attempt is not None:
                return self._attempt
            attempt = self._attempt = Future[Runtime]()
        try:
            value = self._create()
        except BaseException as error:
            with self._lock:
                self._attempt = None
            attempt.set_exception(error)
            raise
        self._value = value
        attempt.set_result(value)
        return attempt

    @asynccontextmanager
    async def entered(self) -> AsyncIterator[Runtime]:
        """Give the value to one call, with the secrets its package reads at hand."""

        while True:
            attempt = await with_secrets(self._attempted)
            if attempt.done() and attempt.exception() is None:
                break
            # Another thread creates it, which may take as long as a person does.
            # When it fails, this call makes an attempt of its own.
            with suppress(Exception):
                await asyncio.shield(asyncio.wrap_future(attempt))
        async with secrets_at_hand(*self.secret_reads()):
            yield attempt.result()


class DeferredRuntime[Runtime](_OnceValue[Runtime]):
    """Resolve one admitted factory and retain its owner-scoped runtime object."""

    def __init__(
        self,
        package: PluginModulePackage,
        reference: PluginCallableReference,
        context: PluginRuntimeContext,
        expected: type[Runtime],
        resolve_reference: Callable[
            [PluginModulePackage, PluginCallableReference], object
        ],
    ) -> None:
        def create() -> Runtime:
            factory = resolve_reference(package, reference)
            if not isinstance(factory, _RuntimeFactory):
                raise TypeError(f"Plugin runtime factory is not callable: {reference}")
            value = factory(context)
            if not isinstance(value, expected):
                raise TypeError(
                    f"Plugin runtime factory returned {type(value).__name__}; expected {expected.__name__}"
                )
            if expected is PluginKernelOpRegistrar and not iscoroutinefunction(
                getattr(value, "shutdown", None)
            ):
                raise ValueError(
                    "A published driver requires asynchronous shutdown before its "
                    f"operations are acquired; registrar={type(value).__qualname__!r}"
                )
            return value

        super().__init__(create, secret_reads=context.secret_reads)


class DeferredLLMService:
    """Prepare one provider off-loop before its inference deadline starts."""

    def __init__(
        self, create: Callable[[], ILLMService], *, secret_reads: SecretReads
    ) -> None:
        self._service = _OnceValue(create, secret_reads=secret_reads)

    async def prepare(self) -> None:
        if self._service.acquired is None:
            await off_the_event_loop(self._service.get)

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        model_name: str,
        temperature: float = 0.0,
        request_kwargs: dict[str, object] | None = None,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
    ) -> Result[ModelCompletion, ProviderError]:
        await self.prepare()
        async with self._service.entered() as service:
            return await service.complete(
                messages,
                deadline=deadline,
                stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                model_name=model_name,
                temperature=temperature,
                request_kwargs=request_kwargs,
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
            )


class _DeferredProviderFactory:
    def __init__(self, runtime: DeferredRuntime[ProviderSpec]) -> None:
        self._runtime = runtime

    def __call__(self, config: ProviderInferenceConfig, model_name: str) -> ILLMService:
        return DeferredLLMService(
            lambda: self._runtime.get().factory(config, model_name),
            secret_reads=self._runtime.secret_reads,
        )


class _DeferredCallback:
    """A callback slot selected from the factory's runtime object on demand."""

    def __init__(self, resolve: Callable[[], object], attribute: str) -> None:
        self._resolve = resolve
        self._attribute = attribute

    def __call__(self, *args: object, **kwargs: object) -> object:
        callback = getattr(self._resolve(), self._attribute)
        if not isinstance(callback, _ReferenceCallable):
            raise TypeError(
                f"Plugin runtime callback is not callable: {self._attribute}"
            )
        return callback(*args, **kwargs)


def provider_spec(
    declaration: PluginProviderSurfaceDocument,
    runtime: DeferredRuntime[ProviderSpec],
    call: Callable[[PluginCallableReference], object],
) -> ProviderSpec:
    metadata = declaration.metadata
    capabilities: list[ProviderCapability] = []
    for capability in metadata.capabilities:
        name = capability.provider_name
        values = capability.model_dump(exclude={"runtime_methods"})
        for method in capability.runtime_methods:
            values[method.value] = _DeferredCallback(
                lambda name=name: runtime.get().capability_for(name), method.value
            )
        capabilities.append(ProviderCapability.model_validate(values))
    values = metadata.model_dump(
        exclude={"capabilities", "sandbox_env_mutator", "implementations"}
    )
    values.update(
        capabilities=tuple(capabilities),
        factory=_DeferredProviderFactory(runtime),
        implementations=tuple(
            partial(call, reference) for reference in metadata.implementations
        ),
        sandbox_env_mutator=(
            _DeferredCallback(runtime.get, "sandbox_env_mutator")
            if metadata.sandbox_env_mutator
            else None
        ),
    )
    return ProviderSpec.model_validate(values)


def gateway_spec(
    declaration: PluginGatewaySurfaceDocument, runtime: DeferredRuntime[IMProviderSpec]
) -> IMProviderSpec:
    values = {
        name: getattr(declaration.metadata, name)
        for name in type(declaration.metadata).model_fields
        if name != "runtime_methods"
    }
    values.update(
        {
            method.value: _DeferredCallback(runtime.get, method.value)
            for method in declaration.metadata.runtime_methods
        }
    )
    return IMProviderSpec(**values)


class DeferredHook:
    def __init__(
        self, declaration: PluginHookDocument, runtime: DeferredRuntime[Hook]
    ) -> None:
        self.name = declaration.name
        self._runtime = runtime

    async def run(self, hook_input: HookInput, /) -> HookResult:
        async with self._runtime.entered() as hook:
            return await hook.run(hook_input)


@dataclass(frozen=True)
class _ScopedPreparedEffect:
    prepared: PreparedEffectPort
    entered: Callable[[], AbstractAsyncContextManager[object]]
    open_scopes: Callable[[], Awaitable[None]]

    @property
    def provider_input(self) -> BaseModel:
        return self.prepared.provider_input

    @property
    def requirements(self) -> tuple[PermissionRequirement, ...]:
        return self.prepared.requirements

    @property
    def ownership(self) -> tuple[PermissionRequirement, ...]:
        return self.prepared.ownership

    @property
    def disclosure(self) -> PermissionDisclosureContext:
        return self.prepared.disclosure

    @property
    def refusal_aliases(self) -> FilesystemRefusalAliases:
        return self.prepared.refusal_aliases

    @property
    def needs_its_code(self) -> bool:
        return effect_needs_its_code(self.prepared)

    @property
    def display(self) -> RequestDisplay | None:
        return self.prepared.display

    @property
    def target_evidence(self) -> tuple[PermissionTargetEvidence, ...]:
        return self.prepared.target_evidence

    async def invoke(self, ctx: StepKernelCtx) -> SyscallResult | JsonValue:
        async with self.entered():
            await self.open_scopes()
            return await self.prepared.invoke(ctx)

    def close(self) -> None:
        self.prepared.close()


class DeferredRegistrar:
    """Install metadata now and join the existing scope brackets on first use."""

    def __init__(
        self,
        declaration: PluginKernelRegistrarDocument,
        runtime: DeferredRuntime[PluginKernelOpRegistrar],
    ) -> None:
        self._declaration = declaration
        self._runtime = runtime
        self._contexts: set[ContextId] = set()
        self._opened: set[ContextId] = set()
        self._scope_lock = anyio.Lock()
        self._operations: dict[str, KernelOperationRegistration] | None = None
        self._operation_lock = Lock()

    def _prepared_registrar(self) -> PluginKernelOpRegistrar:
        return self._runtime.get()

    @property
    def acquired_registrar(self) -> PluginKernelOpRegistrar | None:
        return self._runtime.acquired

    def acquire_runtime_registrar(self) -> PluginKernelOpRegistrar:
        registrar = self._runtime.acquired
        return registrar if registrar is not None else self._prepared_registrar()

    def _operation(self, name: str) -> KernelOperationRegistration:
        operations = self._operations
        if operations is None:
            with self._operation_lock:
                operations = self._operations
                if operations is None:
                    collected = self._prepared_registrar().ops()
                    operations = {operation.name: operation for operation in collected}
                    declared_names = {
                        operation.name for operation in self._declaration.operations
                    }
                    if (
                        len(operations) != len(collected)
                        or operations.keys() != declared_names
                    ):
                        raise ValueError(
                            "Plugin runtime operations do not match their admitted declaration"
                        )
                    self._operations = operations
        return operations[name]

    async def _open_scopes(self) -> None:
        if self._runtime.acquired is not None and self._contexts <= self._opened:
            return
        async with self._scope_lock:
            registrar = self._runtime.get()
            pending = self._contexts - self._opened
            if isinstance(registrar, PluginKernelOpContextScope):
                for context_id in pending:
                    await registrar.open_context(context_id)
                    self._opened.add(context_id)
            else:
                self._opened.update(pending)

    def _registration(
        self, declaration: PluginOperationDocument
    ) -> KernelOperationRegistration:
        async def invoke(*args: object, **kwargs: object) -> object:
            async with self._runtime.entered():
                await self._open_scopes()
                return await self._operation(declaration.name).provider(*args, **kwargs)

        def admission(context: object) -> None:
            callback = self._operation(declaration.name).admission
            if callback is None:
                raise ValueError(
                    f"Plugin runtime registrar omitted declared admission: {declaration.name}"
                )
            callback(context)

        async def prepare(
            arguments: JsonObject, context: StepKernelCtx
        ) -> PreparedEffectPort:
            async with self._runtime.entered():
                return await prepared_effect(arguments, context)

        async def prepared_effect(
            arguments: JsonObject, context: StepKernelCtx
        ) -> PreparedEffectPort:
            callback = self._operation(declaration.name).prepare
            if callback is None:
                raise ValueError(
                    "Plugin runtime registrar omitted declared preparation: "
                    f"{declaration.name}"
                )
            prepared = await callback(arguments, context)
            if isinstance(prepared, PreparedHandleWork):
                return self._opened_first(prepared)
            return _ScopedPreparedEffect(
                prepared, self._runtime.entered, self._open_scopes
            )

        return KernelOperationRegistration(
            name=declaration.name,
            prepare=prepare if declaration.has_preparation else None,
            provider=invoke,
            admission=admission if declaration.has_admission else None,
            module=declaration.module,
            ceiling=declaration.ceiling,
            enforcement=declaration.enforcement,
            scope_argument=declaration.scope_argument,
        )

    def _opened_first(self, work: PreparedHandleWork) -> PreparedHandleWork:
        """The same work, whose driver has its scopes open when it is entered."""

        if (queue := work.queue) is not None:

            async def queued(ctx: StepKernelCtx, depart: EffectDeparture) -> HandleWork:
                async with self._runtime.entered():
                    await self._open_scopes()
                    return with_its_secrets(await queue(ctx, depart))

            return replace(work, queue=queued)
        if (begin := work.begin) is not None:

            async def begun(ctx: StepKernelCtx) -> HandleWork:
                async with self._runtime.entered():
                    await self._open_scopes()
                    return with_its_secrets(await begin(ctx))

            return replace(work, begin=begun)
        return work

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            self._registration(operation) for operation in self._declaration.operations
        )

    async def open_context(self, context_id: ContextId) -> None:
        async with self._scope_lock:
            self._contexts.add(context_id)
            registrar = self._runtime.acquired
            if (
                isinstance(registrar, PluginKernelOpContextScope)
                and context_id not in self._opened
            ):
                await registrar.open_context(context_id)
                self._opened.add(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        async with self._scope_lock:
            self._contexts.discard(context_id)
            registrar = self._runtime.acquired
            if (
                isinstance(registrar, PluginKernelOpContextScope)
                and context_id in self._opened
            ):
                await registrar.release_context(context_id)
            self._opened.discard(context_id)

    async def release_run(self, context_id: ContextId, run_id: RunId) -> None:
        registrar = self._runtime.acquired
        if isinstance(registrar, PluginKernelOpRunScope):
            await registrar.release_run(context_id, run_id)

    async def release_process(self, context_id: ContextId) -> None:
        registrar = self._runtime.acquired
        if isinstance(registrar, PluginKernelOpProcessScope):
            await registrar.release_process(context_id)

    async def shutdown(self) -> None:
        registrar = self._runtime.acquired
        if isinstance(registrar, PluginKernelOpShutdown):
            await registrar.shutdown()

    @property
    def held_handle_types(self) -> frozenset[str]:
        return self._declaration.held_handle_types

    def holds(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> bool:
        registrar = self._runtime.acquired
        return isinstance(registrar, HeldObjectAuthority) and registrar.holds(
            identity, context_id=context_id
        )

    def recorded_end(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> SessionState | None:
        registrar = self._runtime.acquired
        if isinstance(registrar, HeldObjectAuthority):
            return registrar.recorded_end(identity, context_id=context_id)
        return None

    def held_by(self, *, context_id: ContextId) -> tuple[HeldResource, ...]:
        registrar = self._runtime.acquired
        if isinstance(registrar, HeldSessionAuthority):
            return registrar.held_by(context_id=context_id)
        return ()

    async def release_held(
        self, resource: HeldResource, *, context_id: ContextId
    ) -> None:
        registrar = self._runtime.acquired
        if isinstance(registrar, HeldSessionAuthority):
            await registrar.release_held(resource, context_id=context_id)


@runtime_checkable
class _ResourcePort(Protocol):
    async def open(
        self, args: dict[str, object], ctx: StepKernelCtx, /
    ) -> FDResource: ...
    async def read(
        self, resource: FDResource, args: dict[str, object], ctx: StepKernelCtx, /
    ) -> object: ...
    async def write(
        self, resource: FDResource, args: dict[str, object], ctx: StepKernelCtx, /
    ) -> object: ...
    async def close(self, resource: FDResource, ctx: StepKernelCtx, /) -> None: ...


@runtime_checkable
class _PluginUiBinding(Protocol):
    def bind_plugin_ui(self, resolver: PluginUiResolver) -> None: ...


class DeferredResourceRegistrar(DeferredRegistrar):
    def recorded_end(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> SessionState | None:
        # A replacement resource driver has no session from its predecessor.
        # Stateless operation registrars make no such resource-lifetime claim.
        if self.acquired_registrar is None:
            return SessionState.CLOSED
        return super().recorded_end(identity, context_id=context_id)

    @property
    def resource_type(self) -> str:
        value = self._declaration.resource_type
        if value is None:
            raise ValueError("A resource registrar declares its resource type")
        return value

    def _driver(self) -> _ResourcePort:
        registrar = self._prepared_registrar()
        if not isinstance(registrar, _ResourcePort):
            raise TypeError(
                "Plugin resource factory did not provide its declared driver"
            )
        return registrar

    async def open(self, args: dict[str, object], ctx: StepKernelCtx, /) -> FDResource:
        await self._open_scopes()
        return await self._driver().open(args, ctx)

    async def read(
        self, resource: FDResource, args: dict[str, object], ctx: StepKernelCtx, /
    ) -> object:
        return await self._driver().read(resource, args, ctx)

    async def write(
        self, resource: FDResource, args: dict[str, object], ctx: StepKernelCtx, /
    ) -> object:
        return await self._driver().write(resource, args, ctx)

    async def close(self, resource: FDResource, ctx: StepKernelCtx, /) -> None:
        await self._driver().close(resource, ctx)


class DeferredBrowserRegistrar(DeferredResourceRegistrar):
    def __init__(
        self,
        declaration: PluginKernelRegistrarDocument,
        runtime: DeferredRuntime[PluginKernelOpRegistrar],
    ) -> None:
        super().__init__(declaration, runtime)
        self._ui_resolver: PluginUiResolver | None = None
        self._ui_bound = False

    def bind_plugin_ui(self, resolver: PluginUiResolver) -> None:
        self._ui_resolver = resolver
        registrar = self._runtime.acquired
        if isinstance(registrar, _PluginUiBinding):
            registrar.bind_plugin_ui(resolver)
            self._ui_bound = True

    def _prepared_registrar(self) -> PluginKernelOpRegistrar:
        registrar = super()._prepared_registrar()
        if self._ui_resolver is not None and not self._ui_bound:
            if not isinstance(registrar, _PluginUiBinding):
                raise TypeError("Plugin browser driver omitted its declared UI binding")
            registrar.bind_plugin_ui(self._ui_resolver)
            self._ui_bound = True
        return registrar


def deferred_registrar(
    declaration: PluginKernelRegistrarDocument,
    runtime: DeferredRuntime[PluginKernelOpRegistrar],
) -> DeferredRegistrar:
    if declaration.binds_plugin_ui:
        return DeferredBrowserRegistrar(declaration, runtime)
    if declaration.resource_type is not None:
        return DeferredResourceRegistrar(declaration, runtime)
    return DeferredRegistrar(declaration, runtime)


class DeferredConfigProvider:
    def __init__(
        self,
        declaration: PluginConfigProviderDocument,
        runtime: DeferredRuntime[RegisteredPluginConfigProvider],
        gateways: GatewaySpecSource,
    ) -> None:
        self._declaration = declaration
        self._runtime = runtime
        self._gateways = gateways

    @property
    def editor_kind(self) -> PluginConfigEditorKind:
        return self._declaration.editor_kind

    def inheritance_units(self) -> tuple[PluginConfigInheritanceUnit, ...]:
        return self._declaration.inheritance_units

    def operator_owned_fields(self) -> tuple[PluginConfigOperatorOwnedField, ...]:
        return self._declaration.operator_owned_fields

    def credential_fields(self) -> tuple[PluginConfigCredentialField, ...]:
        field_name = self._declaration.gateway_credential_field
        if field_name is None:
            return self._declaration.credential_fields
        secret_keys = sorted(
            {
                field.key
                for spec in self._gateways.list_gateway_specs()
                for field in spec.setup_fields
                if field.secret
            }
        )
        return (
            *self._declaration.credential_fields,
            PluginConfigCredentialField(field_name=field_name, member="secret_refs"),
            *(
                PluginConfigCredentialField(
                    field_name=field_name, member=f"fields.{key}"
                )
                for key in secret_keys
            ),
        )

    def apply_credential_references(
        self,
        *,
        payload: JsonObject,
        references: tuple[PluginConfigCredentialReference, ...],
    ) -> JsonObject:
        return self._runtime.get().apply_credential_references(
            payload=payload, references=references
        )

    def snapshot(
        self,
        *,
        manifest: PluginManifest,
        service: PluginConfigService,
        gateway_connections: tuple[dict[str, object], ...] = (),
    ) -> PluginConfigSnapshot:
        if self.editor_kind is PluginConfigEditorKind.IM:
            return IMPluginConfigView(plugin_registry=self._gateways).snapshot(
                manifest=manifest,
                service=service,
                gateway_connections=gateway_connections,
            )
        snapshot = PluginConfigProvider().snapshot(
            manifest=manifest, service=service, gateway_connections=gateway_connections
        )
        if self.editor_kind is PluginConfigEditorKind.WEB_SEARCH:
            return snapshot.model_copy(
                update={
                    "values": project_web_search_config_values(
                        snapshot.values, service.secret_configured
                    ).model_dump(mode="json")
                }
            )
        if self.editor_kind is PluginConfigEditorKind.MCP:
            return snapshot.model_copy(
                update={
                    "values": MCPSettingsView.model_validate(
                        snapshot.values
                    ).model_dump(mode="json")
                }
            )
        if self.editor_kind is PluginConfigEditorKind.BROWSER:
            return snapshot.model_copy(
                update={
                    "values": project_browser_config_values(
                        snapshot.values,
                        location=(
                            "perdura.app.plugin_host.deferred_bindings."
                            "DeferredConfigProvider.snapshot"
                        ),
                        field="tool-browser.backend",
                    )
                }
            )
        return snapshot

    def normalize(
        self, *, manifest: PluginManifest, values: Mapping[str, object]
    ) -> PluginConfigNormalization:
        return self._runtime.get().normalize(manifest=manifest, values=values)


class DeferredMemory:
    def __init__(
        self,
        declaration: PluginMemorySurfaceDocument,
        runtime: _OnceValue[MemoryRuntime],
        *,
        root: Path | None = None,
    ) -> None:
        self.name = declaration.name
        self.injection_rule = declaration.injection_rule
        self._declaration = declaration
        self._runtime = runtime
        self._root = root

    @property
    def root(self) -> Path:
        if self._root is None:
            raise ValueError("Memory runtime requires a Context root binding")
        return self._root

    def is_available(self) -> bool:
        return self._declaration.available

    def with_filesystem(self, filesystem: MemoryFilesystemPort) -> MemoryRuntime:
        return DeferredMemory(
            self._declaration,
            _OnceValue(
                lambda: self._runtime.get().with_filesystem(filesystem),
                secret_reads=self._runtime.secret_reads,
            ),
            root=self._root,
        )

    def with_plugin_configuration(self, values: Mapping[str, object]) -> MemoryRuntime:
        captured = deepcopy(dict(values))
        return DeferredMemory(
            self._declaration,
            _OnceValue(
                lambda: self._runtime.get().with_plugin_configuration(captured),
                secret_reads=self._runtime.secret_reads,
            ),
            root=self._root,
        )

    def bind_runtime(self, *, root: Path, context_id: ContextId) -> MemoryRuntime:
        return DeferredMemory(
            self._declaration,
            _OnceValue(
                lambda: self._runtime.get().bind_runtime(
                    root=root, context_id=context_id
                ),
                secret_reads=self._runtime.secret_reads,
            ),
            root=root,
        )

    async def initialize(self) -> None:
        if self._runtime.acquired is None:
            await off_the_event_loop(self._runtime.get)
        async with self._runtime.entered() as runtime:
            await runtime.initialize()

    async def shutdown(self) -> None:
        runtime = self._runtime.acquired
        if runtime is not None:
            await runtime.shutdown()

    async def upsert(self, record: MemoryRecord) -> str:
        async with self._runtime.entered() as runtime:
            return await runtime.upsert(record)

    async def get(self, path: str) -> MemoryRecord:
        async with self._runtime.entered() as runtime:
            return await runtime.get(path)

    async def delete(self, path: str) -> bool:
        async with self._runtime.entered() as runtime:
            return await runtime.delete(path)

    async def search(
        self,
        query: str,
        *,
        filters: MemorySearchFilters | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> list[MemorySearchHit]:
        async with self._runtime.entered() as runtime:
            return await runtime.search(
                query, filters=filters, limit=limit, offset=offset
            )

    async def build_context_snapshot(self) -> MemoryContextSnapshot:
        async with self._runtime.entered() as runtime:
            return await runtime.build_context_snapshot()

    def shown_root_index_grant(self) -> tuple[str, str] | None:
        runtime = self._runtime.acquired
        return (
            runtime.shown_root_index_grant()
            if isinstance(runtime, MemoryFileEvidence)
            else None
        )

    def mutated_index_names(self) -> tuple[str, ...]:
        runtime = self._runtime.acquired
        return (
            runtime.mutated_index_names()
            if isinstance(runtime, MemoryFileEvidence)
            else ()
        )


class DeferredPort:
    def __init__(self, runtime: DeferredRuntime[PluginPortHandler]) -> None:
        self._runtime = runtime

    async def invoke(self, context: PluginPortContext) -> BaseModel:
        async with self._runtime.entered() as port:
            return await port.invoke(context)


class DeferredContent:
    def __init__(
        self,
        package: PluginModulePackage,
        reference: PluginCallableReference,
        resolve_reference: Callable[
            [PluginModulePackage, PluginCallableReference], object
        ],
    ) -> None:
        self._package = package
        self._reference = reference
        self._resolve_reference = resolve_reference

    async def __call__(self, request: DataPlaneResidentContentRequest) -> str | None:
        callback = self._resolve_reference(self._package, self._reference)
        if not isinstance(callback, _ReferenceCallable):
            raise TypeError("Plugin data-plane provider is not callable")
        pending = callback(request)
        if not isawaitable(pending):
            raise TypeError("Plugin data-plane provider must return an awaitable")
        result = await pending
        if result is not None and not isinstance(result, str):
            raise TypeError("Plugin data-plane provider must return text or None")
        return result


class DeferredBrowserReader:
    def __init__(
        self,
        package: PluginModulePackage,
        reference: PluginCallableReference,
        resolve_reference: Callable[
            [PluginModulePackage, PluginCallableReference], object
        ],
    ) -> None:
        self._package = package
        self._reference = reference
        self._resolve_reference = resolve_reference

    def __call__(self, service: ToolRuntimeConfigServicePort) -> BrowserConfig:
        callback = self._resolve_reference(self._package, self._reference)
        if not isinstance(callback, _ReferenceCallable):
            raise TypeError("Plugin browser configuration reader is not callable")
        result = callback(service)
        if not isinstance(result, BrowserConfig):
            raise TypeError(
                "Plugin browser configuration reader must return BrowserConfig"
            )
        return result


class DeferredMcpReader:
    def __init__(
        self,
        package: PluginModulePackage,
        reference: PluginCallableReference,
        resolve_reference: Callable[
            [PluginModulePackage, PluginCallableReference], object
        ],
    ) -> None:
        self._package = package
        self._reference = reference
        self._resolve_reference = resolve_reference

    def __call__(
        self,
        service: ToolRuntimeConfigServicePort,
        package_servers: tuple[PackageMcpServer, ...],
        *,
        secret_bindings: SecretBindingMetadataReader,
    ) -> tuple[EffectiveMcpServer, ...]:
        callback = self._resolve_reference(self._package, self._reference)
        if not isinstance(callback, _ReferenceCallable):
            raise TypeError("Plugin MCP configuration reader is not callable")
        result = callback(service, package_servers, secret_bindings=secret_bindings)
        if not isinstance(result, tuple):
            raise TypeError("Plugin MCP configuration reader must return a tuple")
        servers: list[EffectiveMcpServer] = []
        for server in result:
            if not isinstance(server, EffectiveMcpServer):
                raise TypeError(
                    "Plugin MCP configuration reader must return EffectiveMcpServer values"
                )
            servers.append(server)
        return tuple(servers)
