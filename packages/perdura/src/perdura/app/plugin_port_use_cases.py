"""Application owner for host-bridge plugin port dispatch."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from anyio import fail_after
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginInstanceKey
from perdura.abi.plugin.port import (
    PluginPort,
    PluginPortActivationPolicy,
    PluginPortBinding,
    PluginPortContext,
    PluginPortProvider,
)
from perdura.abi.plugin.ui import PluginUiRegistration
from perdura.app.app_command_ports import (
    AppCommandDispatcher,
    AppPortProblem,
    app_port_boundary_error,
)
from perdura.app.application_boundary import (
    BoundaryAuthorization,
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    ForbiddenBoundaryError,
    NotFoundBoundaryError,
    boundary_result_passthrough,
)
from perdura.app.command_app_assets import read_command_app_asset
from perdura.app.context_applications import effective_context_applications
from perdura.app.context_runtime_queries import ContextRuntimeView
from perdura.app.plugin_asset_access import PluginAssetGrantAuthority, PluginAssetReader
from perdura.contracts.dashboard.plugins import PluginAssetContent
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.resolution import BuiltContext, ResolvedContext
from perdura.primitive.identities import (
    CapabilityToken,
    ContextId,
    InferenceAddress,
    PluginContentDigest,
    PluginName,
    PrincipalId,
)
from pydantic import TypeAdapter
from returns.result import Failure, Result, Success

_JSON_OBJECT = TypeAdapter(JsonObject)


class PluginPortApplicationService(Protocol):
    async def authenticate_bridge(
        self,
        bridge_token: CapabilityToken,
    ) -> Result[BoundaryAuthorization, BoundaryError]: ...

    async def authenticate_context_asset(
        self,
        *,
        bridge_token: CapabilityToken,
        context_id: ContextId,
        plugin_name: str,
    ) -> Result[BoundaryAuthorization, BoundaryError]: ...

    async def dispatch_bridge_call(
        self,
        context: BoundaryCallContext,
        *,
        bridge_token: CapabilityToken,
        port_name: str,
        request: JsonObject,
    ) -> Result[JsonValue, BoundaryError]: ...

    async def read_context_asset(
        self,
        context: BoundaryCallContext,
        *,
        bridge_token: CapabilityToken,
        context_id: ContextId,
        plugin_name: str,
        file_path: str,
    ) -> Result[PluginAssetContent, BoundaryError]: ...


class PluginPortRegistry(Protocol):
    def list_plugin_ui_contributions(self) -> tuple[PluginUiRegistration, ...]: ...

    def resolve_system_plugin_instance(
        self, plugin_name: str
    ) -> PluginInstanceKey | None: ...

    def resolve_plugin_port(self, owner: str, port_name: str) -> PluginPort | None: ...

    def resolve_plugin_port_provider(
        self,
        owner: str,
        port_name: str,
    ) -> PluginPortProvider | None: ...

    def resolve_plugin_port_binding(
        self,
        binding_id: str,
    ) -> PluginPortBinding | None: ...


class PluginPortRuntime(Protocol):
    def runtime_for(self, configuration: BuiltContext) -> ContextRuntimeView: ...

    async def require_context_access(self, context_id: ContextId) -> None: ...

    @property
    def state(self) -> InstanceState: ...

    async def plugin_configuration(
        self, context_id: ContextId, inference_id: InferenceAddress | None
    ) -> BuiltContext:
        """Read an available Context or its exact frozen Run configuration."""
        ...


@dataclass(frozen=True)
class _ResolvedPluginPort:
    instance_key: PluginInstanceKey
    port: PluginPort
    provider: PluginPortProvider
    context_id: ContextId | None
    inference_id: InferenceAddress | None
    data_dir: Path | None = None


@dataclass(frozen=True)
class _ResolvedAppPort:
    registration: PluginUiRegistration
    binding: PluginPortBinding
    digest: PluginContentDigest


class AppPortCallRefused(ValueError):
    def __init__(self, problem: AppPortProblem) -> None:
        self.problem = problem
        super().__init__(problem.message)


class PluginPortUseCases:
    def __init__(
        self,
        registry: PluginPortRegistry,
        asset_grants: PluginAssetGrantAuthority,
        runtime: PluginPortRuntime,
        asset_reader: PluginAssetReader,
        app_data_dir: Callable[[ContextId, str], Path],
        app_commands: AppCommandDispatcher | None = None,
    ) -> None:
        self._registry = registry
        self._asset_grants = asset_grants
        self._runtime = runtime
        self._asset_reader = asset_reader
        self._app_data_dir = app_data_dir
        self._app_commands = (
            app_commands if app_commands is not None else AppCommandDispatcher()
        )

    async def authenticate_bridge(
        self,
        bridge_token: CapabilityToken,
    ) -> Result[BoundaryAuthorization, BoundaryError]:
        binding = self._registry.resolve_plugin_port_binding(bridge_token)
        if binding is None:
            plugin_name = self._asset_grants.resolve(bridge_token)
            if plugin_name is not None:
                return Success(
                    BoundaryAuthorization(
                        principal_id=PrincipalId(f"plugin-bridge-system:{plugin_name}"),
                        capabilities=frozenset({bridge_token}),
                    )
                )
            return Failure(
                NotFoundBoundaryError(
                    problem=BoundaryProblem(
                        message="Plugin bridge binding was not found."
                    )
                )
            )
        return Success(
            BoundaryAuthorization(
                principal_id=PrincipalId(f"plugin-bridge:{binding.binding_id}"),
                capabilities=frozenset({bridge_token}),
            )
        )

    async def authenticate_context_asset(
        self,
        *,
        bridge_token: CapabilityToken,
        context_id: ContextId,
        plugin_name: str,
    ) -> Result[BoundaryAuthorization, BoundaryError]:
        binding = self._registry.resolve_plugin_port_binding(bridge_token)
        if (
            binding is None
            or binding.context_id != context_id
            or binding.instance_key.name != plugin_name
        ):
            return Failure(
                NotFoundBoundaryError(
                    problem=BoundaryProblem(
                        message="Plugin asset binding was not found."
                    )
                )
            )
        return Success(
            BoundaryAuthorization(
                principal_id=PrincipalId(f"plugin-bridge:{binding.binding_id}"),
                capabilities=frozenset({bridge_token}),
            )
        )

    async def read_context_asset(
        self,
        context: BoundaryCallContext,
        *,
        bridge_token: CapabilityToken,
        context_id: ContextId,
        plugin_name: str,
        file_path: str,
    ) -> Result[PluginAssetContent, BoundaryError]:
        authorization = await self.authenticate_context_asset(
            bridge_token=bridge_token,
            context_id=context_id,
            plugin_name=plugin_name,
        )
        if isinstance(authorization, Failure):
            return Failure(authorization.failure())
        expected = authorization.unwrap()
        if (
            context.principal_id != expected.principal_id
            or bridge_token not in context.capabilities
        ):
            return Failure(
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message="Plugin asset context does not match capability.",
                    )
                )
            )

        async def read() -> Result[PluginAssetContent, BoundaryError]:
            binding = self._registry.resolve_plugin_port_binding(bridge_token)
            if binding is None:
                raise LookupError("Plugin asset capability no longer exists")
            configuration = await self._runtime.plugin_configuration(
                context_id, binding.inference_id
            )
            self._require_activation(binding, self._runtime.state, configuration)
            matches = tuple(
                item
                for item in self._runtime.runtime_for(
                    configuration
                ).registry.list_plugin_ui_contributions()
                if item.instance_key == binding.instance_key
            )
            if len(matches) != 1 or matches[0].plugin_root is None:
                raise LookupError("Plugin asset registration is unavailable")
            root = matches[0].plugin_root
            if root is None:
                raise LookupError("Plugin asset root is unavailable")
            command_app = matches[0].view.command_app
            if command_app is not None:
                return read_command_app_asset(
                    command_app, file_path, lambda name: self._asset_reader(root, name)
                )
            return self._asset_reader(root, file_path)

        return await boundary_result_passthrough(read)

    async def dispatch_bridge_call(
        self,
        context: BoundaryCallContext,
        *,
        bridge_token: CapabilityToken,
        port_name: str,
        request: JsonObject,
    ) -> Result[JsonValue, BoundaryError]:
        return await self._authorize_and_dispatch(
            context,
            bridge_token=bridge_token,
            operation=lambda: self.dispatch_call(
                bridge_token=bridge_token,
                port_name=port_name,
                request=request,
            ),
        )

    async def _authorize_and_dispatch(
        self,
        context: BoundaryCallContext,
        *,
        bridge_token: CapabilityToken,
        operation: Callable[[], Awaitable[JsonValue]],
    ) -> Result[JsonValue, BoundaryError]:
        authorization_result = await self.authenticate_bridge(bridge_token)
        if isinstance(authorization_result, Failure):
            return Failure(authorization_result.failure())
        authorization = authorization_result.unwrap()
        if (
            context.principal_id != authorization.principal_id
            or bridge_token not in context.capabilities
        ):
            return Failure(
                ForbiddenBoundaryError(
                    problem=BoundaryProblem(
                        message="Plugin Bridge context does not match capability."
                    )
                )
            )

        async def dispatch() -> Result[JsonValue, BoundaryError]:
            try:
                return Success(await operation())
            except AppPortCallRefused as error:
                return Failure(app_port_boundary_error(error.problem))

        return await boundary_result_passthrough(dispatch)

    async def dispatch_call(
        self,
        *,
        bridge_token: CapabilityToken,
        port_name: str,
        request: JsonObject,
    ) -> JsonValue:
        resolved = await self._resolve_port(
            bridge_token=bridge_token,
            port_name=port_name,
        )
        if isinstance(resolved, _ResolvedAppPort):
            result = await self._app_commands.dispatch(
                registration=resolved.registration,
                binding=resolved.binding,
                digest=resolved.digest,
                port_name=port_name,
                request=request,
            )
            if isinstance(result, Failure):
                raise AppPortCallRefused(result.failure())
            return result.unwrap()
        return await _invoke_port(resolved, request)

    async def _resolve_port(
        self,
        *,
        bridge_token: CapabilityToken,
        port_name: str,
    ) -> _ResolvedPluginPort | _ResolvedAppPort:
        binding = self._registry.resolve_plugin_port_binding(bridge_token)
        if binding is None:
            return self._resolve_system_port(
                bridge_token=bridge_token,
                port_name=port_name,
            )
        configuration = None
        if binding.context_id is not None:
            await self._runtime.require_context_access(binding.context_id)
            configuration = await self._runtime.plugin_configuration(
                binding.context_id, None
            )
            self._require_activation(binding, self._runtime.state, configuration)
            current_registry = self._runtime.runtime_for(configuration).registry
            if any(
                ui.instance_key == binding.instance_key
                and ui.view.command_app is not None
                for ui in current_registry.list_plugin_ui_contributions()
            ):
                application = next(
                    (
                        app
                        for app in effective_context_applications(
                            current_registry,
                            context_id=binding.context_id,
                            configuration=configuration,
                        )
                        if app.key == binding.instance_key
                    ),
                    None,
                )
                if application is None:
                    raise LookupError("The command App binding is unavailable.")
                return _ResolvedAppPort(
                    application.registration,
                    binding,
                    application.binding.content_digest,
                )
            if binding.inference_id is not None:
                configuration = await self._runtime.plugin_configuration(
                    binding.context_id,
                    binding.inference_id,
                )
        registry = (
            self._registry
            if configuration is None
            else self._runtime.runtime_for(configuration).registry
        )
        owner = binding.instance_key.registry_key
        port = registry.resolve_plugin_port(owner, port_name)
        provider = registry.resolve_plugin_port_provider(owner, port_name)
        if port is None or provider is None:
            raise ValueError(
                "PluginPortUseCases.dispatch: port/provider mismatch; "
                f"owner={owner!r} "
                f"port_name={port_name!r}"
            )
        self._require_activation(binding, self._runtime.state, configuration)
        return _ResolvedPluginPort(
            instance_key=binding.instance_key,
            port=port,
            provider=provider,
            context_id=binding.context_id,
            inference_id=binding.inference_id,
            data_dir=(
                None
                if binding.context_id is None
                else self._app_data_dir(binding.context_id, binding.instance_key.name)
            ),
        )

    def _resolve_system_port(
        self,
        *,
        bridge_token: CapabilityToken,
        port_name: str,
    ) -> _ResolvedPluginPort:
        plugin_name = self._asset_grants.resolve(bridge_token)
        if plugin_name is None:
            raise ValueError(
                "PluginPortUseCases._resolve_system_port: endpoint binding not found"
            )
        port = self._registry.resolve_plugin_port(plugin_name, port_name)
        provider = self._registry.resolve_plugin_port_provider(
            plugin_name,
            port_name,
        )
        if port is None or provider is None:
            raise ValueError(
                "PluginPortUseCases._dispatch_system: port/provider mismatch; "
                f"plugin_name={plugin_name!r} port_name={port_name!r}"
            )
        if port.activation_policy is not PluginPortActivationPolicy.SYSTEM:
            raise ValueError(
                "PluginPortUseCases._dispatch_system: non-system port requires binding"
            )
        instance_key = self._registry.resolve_system_plugin_instance(plugin_name)
        if instance_key is None:
            raise ValueError(
                "PluginPortUseCases._dispatch_system: package identity was not found; "
                f"plugin_name={plugin_name!r}"
            )
        return _ResolvedPluginPort(
            instance_key=instance_key,
            port=port,
            provider=provider,
            context_id=None,
            inference_id=None,
        )

    @staticmethod
    def _require_activation(
        binding: PluginPortBinding,
        instance_state: InstanceState,
        configuration: ResolvedContext | None,
    ) -> None:
        if binding.instance_key.owner_kind is OwnerScopeKind.INSTANCE:
            name = PluginName(binding.instance_key.name)
            active = instance_state.plugins.binding(name)
            if active is not None and (
                active.binding_message_id == binding.activation_message_id
                and str(active.version) == binding.instance_key.plugin_version
            ):
                return
            raise ValueError(
                "PluginPortUseCases.dispatch: instance Plugin is inactive; "
                f"name={name!r}"
            )
        if configuration is None:
            raise ValueError("Context Plugin activation requires its configuration")
        selected = next(
            (
                item
                for item in configuration.plugins
                if item.name == binding.instance_key.name
            ),
            None,
        )
        current_binding = None if selected is None else selected.binding
        current = (
            None if current_binding is None else current_binding.binding_message_id
        )
        if current_binding is not None and (
            str(current_binding.version) != binding.instance_key.plugin_version
            or selected is None
            or str(selected.origin.context_id) != binding.instance_key.owner_id
        ):
            raise ValueError("Plugin Bridge package owner or version is stale")
        if current != binding.activation_message_id:
            raise ValueError(
                "PluginPortUseCases.dispatch: stale activation Message identity; "
                f"expected={current!r} "
                f"received={binding.activation_message_id!r}"
            )


async def _invoke_port(
    resolved: _ResolvedPluginPort, request: JsonObject
) -> JsonObject:
    context = PluginPortContext(
        instance_key=resolved.instance_key,
        port_name=resolved.port.name,
        context_id=resolved.context_id,
        inference_id=resolved.inference_id,
        request=request,
        data_dir=resolved.data_dir,
    )
    with fail_after(resolved.provider.timeout_ms / 1000):
        result = await resolved.provider.provider.invoke(context)
    return _JSON_OBJECT.validate_python(result.model_dump(mode="json"))


async def dispatch_context_plugin_port(
    registry: PluginPortRegistry,
    *,
    instance_key: PluginInstanceKey,
    context_id: ContextId,
    inference_id: InferenceAddress | None,
    port_name: str,
    request: JsonObject,
    data_dir: Path,
) -> JsonObject:
    """Dispatch a port under a caller's already verified exact Context binding."""
    owner = instance_key.registry_key
    port = registry.resolve_plugin_port(owner, port_name)
    provider = registry.resolve_plugin_port_provider(owner, port_name)
    if port is None or provider is None:
        raise LookupError("Context Plugin port is unavailable")
    return await _invoke_port(
        _ResolvedPluginPort(
            instance_key, port, provider, context_id, inference_id, data_dir
        ),
        request,
    )


__all__ = [
    "PluginPortApplicationService",
    "PluginPortRegistry",
    "PluginPortRuntime",
    "PluginPortUseCases",
    "dispatch_context_plugin_port",
]
