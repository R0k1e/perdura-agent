"""A kernel operation belongs to the owner that contributed it.

Every Context in an admitted ancestry may bind a package that
contributes kernel operations, and a syscall reaches the nearest bound owner.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.config_service import build_test_runtime_config
from helpers.granted_objects import granted
from helpers.host_context_observation import PARK_PROGRAM, wait_for_parked
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.agent_signal import AgentSignal
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import SyscallName, SyscallRequest, SyscallResult
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    PreparedEffect,
    kernel_op,
)
from perdura.abi.plugin.ownership import (
    ContributionOwnerChain,
    OwnerScopeKind,
    PluginInstanceKey,
    contribution_owner_chain,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
)
from perdura.abi.plugin.provider import (
    ILLMService,
    LLMMessage,
    ModelCompletion,
    ModelListSource,
    ProviderCapability,
    ProviderError,
    ProviderModelListRequest,
    ProviderModelListResult,
    ProviderModelOption,
    ProviderSpec,
    UsageMetrics,
    WireProtocol,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.contracts.dashboard.context_plugins import DashboardContextPluginListView
from perdura.infra.runtime.inference.registry import LLMRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    OperationId,
    ResourceId,
    RunId,
    StepId,
)
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from pydantic import BaseModel, ConfigDict
from returns.result import Result, Success

_KERNEL_OPERATION_PACKAGE = "tool-file"
_KERNEL_OPERATION_PACKAGES = frozenset(
    {
        "email",
        "im",
        "llm-wiki",
        "plugin",
        "primitives",
        "skill",
        "tool-browser",
        "tool-file",
        "tool-mcp",
        "tool-shell",
        "tool-context",
        "tool-web",
    }
)
_KERNEL_OPERATION_VERSION = "0.1.0"

_PROVIDER_PACKAGES = frozenset(
    {
        "claude-code-provider",
        "litellm",
        "openai-codex-provider",
    }
)

_SCOPED_OPERATION = "scoped.version"
_SCOPED_OPERATION_MODULE = "scoped_ops"
_SCOPED_PROVIDER_PACKAGE = "scoped_provider"
_SCOPED_PROVIDER_NAME = "scoped-provider"
_SCOPED_MODEL_ID = "scoped-model"
_PARENT_CONTEXT_ID = "parent-with-an-override"
_CHILD_CONTEXT_ID = "child-inside-that-parent"


def _lineage(parent: str, child: str) -> tuple[ContextId, ...]:
    return (ContextId("root-context"), ContextId(parent), ContextId(child))


@asynccontextmanager
async def _opened_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[LaneHost, str, str]]:
    root = tmp_path / "instance"
    async with scripted_inference(
        root,
        monkeypatch,
        # The Context parks: a returned workspace nothing uses is reclaimed.
        (execute_python_turn("Open the native Context.", PARK_PROGRAM),),
    ):
        async with open_lane_host(root) as host:
            personal = await host.http.get("/ui-api/v1/personal-context")
            assert personal.status_code == 200, personal.text
            result_created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Open a Context for scoped operations",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("scoped-operations-context"),
            )
            assert isinstance(result_created, Success), result_created
            child = str(result_created.unwrap().context_id)
            await wait_for_parked(host_server_state(host.app), context_id=child)
            yield host, personal.json()["context_id"], child


async def _binding(
    host: LaneHost,
    context_id: str,
    name: str,
    *,
    key: str,
    bind: bool = True,
    version: str = _KERNEL_OPERATION_VERSION,
) -> DashboardContextPluginListView:
    path = f"/ui-api/v1/contexts/{context_id}/plugins"
    listed = await host.http.get(path)
    assert listed.status_code == 200, listed.text
    body: dict[str, object] = {
        "expected_revision": listed.json()["revision"],
        "decision": "bind" if bind else "release",
    }
    if bind:
        body["version"] = version
    response = await host.http.patch(
        f"{path}/{name}/binding",
        json=body,
        headers={"Idempotency-Key": key},
    )
    assert response.status_code == 200, response.text
    return DashboardContextPluginListView.model_validate(response.json())


@pytest.mark.anyio
async def test_each_scope_binds_and_releases_the_packages_the_instance_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One Host: the instance holds the package first, the parent and then the
    child Context bind it, the child releases and rebinds it, and finally every
    instance-bound package binds at the child's scope."""

    async with _opened_context(tmp_path, monkeypatch) as (host, parent, child):
        response = await host.http.get("/ui-api/v1/plugins/catalog")
        assert response.status_code == 200, response.text
        catalog = response.json()
        assert _KERNEL_OPERATION_PACKAGE in {
            binding["name"] for binding in catalog["bindings"]["instance"]
        }, "the instance holds the package before any lower scope"
        assert set(catalog["bindings"]) == {"instance"}

        parent_view = await _binding(
            host, parent, _KERNEL_OPERATION_PACKAGE, key="parent-bind"
        )
        held = next(
            item
            for item in parent_view.bindings
            if item.name == _KERNEL_OPERATION_PACKAGE
        )
        assert held.local_binding is not None, "the parent Context binds it"
        assert held.local_binding.version == _KERNEL_OPERATION_VERSION
        assert held.origin.context_id == parent

        child_view = await _binding(
            host, child, _KERNEL_OPERATION_PACKAGE, key="child-bind"
        )
        held = next(
            item
            for item in child_view.bindings
            if item.name == _KERNEL_OPERATION_PACKAGE
        )
        assert held.local_binding is not None, "the child Context binds it"
        assert held.local_binding.version == _KERNEL_OPERATION_VERSION
        assert held.origin.context_id == child
        assert [item.context_id for item in child_view.lineage] == [parent, child]

        released = await _binding(
            host, child, _KERNEL_OPERATION_PACKAGE, key="child-release", bind=False
        )
        held = next(
            item for item in released.bindings if item.name == _KERNEL_OPERATION_PACKAGE
        )
        assert held.local_binding is None, "a released scope holds no binding"
        rebound = await _binding(
            host, child, _KERNEL_OPERATION_PACKAGE, key="child-rebind"
        )
        bindings = [
            item for item in rebound.bindings if item.name == _KERNEL_OPERATION_PACKAGE
        ]
        assert len(bindings) == 1, "a rebound scope holds one binding"
        assert bindings[0].local_binding is not None
        assert bindings[0].local_binding.version == _KERNEL_OPERATION_VERSION
        await _binding(
            host,
            child,
            _KERNEL_OPERATION_PACKAGE,
            key="child-release-before-every",
            bind=False,
        )

        bindings = catalog["bindings"]["instance"]
        names = {str(binding["name"]) for binding in bindings}
        assert _KERNEL_OPERATION_PACKAGES <= names
        assert _PROVIDER_PACKAGES <= names
        refused: set[str] = set()
        for binding in bindings:
            name = str(binding["name"])
            path = f"/ui-api/v1/contexts/{child}/plugins"
            listed = await host.http.get(path)
            assert listed.status_code == 200, listed.text
            response = await host.http.patch(
                f"{path}/{name}/binding",
                json={
                    "expected_revision": listed.json()["revision"],
                    "decision": "bind",
                    "version": binding["version"],
                },
                headers={"Idempotency-Key": f"every-{name}"},
            )
            if response.status_code != 200:
                assert response.status_code == 409, response.text
                problem = response.json()["detail"]
                assert problem["code"] == "conflict"
                assert problem["detail"]["phase"] != "unknown"
                assert problem["message"] != "The application operation failed."
                refused.add(name)
                continue
            view = DashboardContextPluginListView.model_validate(response.json())
            held = next(item for item in view.bindings if item.name == name)
            assert held.local_binding is not None, name
            assert held.local_binding.version == binding["version"], name
        assert _PROVIDER_PACKAGES.isdisjoint(refused), refused
        assert {_KERNEL_OPERATION_PACKAGE}.isdisjoint(refused), refused


class _UnexpectedRunOwnedOperations:
    def __init__(self, context: _Context) -> None:
        self.context = context

    async def require_callable_availability(
        self, name: str, *, provider_owner: str
    ) -> None:
        context = self.context
        request = context.request
        if request is None or str(request.name) != name:
            raise PermissionError("Availability must name the dispatched operation")
        if context.registry is None:
            raise ValueError("Availability requires the selected runtime registry")
        condition = context.registry.resolve_syscall_availability(
            name, provider_owner=provider_owner
        )
        if condition is None:
            # This registered internal version read has no public callable.
            # Its typed Context target is still authorized by the dispatcher.
            return
        if not isinstance(request.arguments, dict) or not condition.allows(
            context.layer,
            caller=context.context_id,
            arguments=request.arguments,
        ):
            raise PermissionError("Registered callable is unavailable to this caller")

    async def secret_replacements(
        self,
        arguments: JsonObject,
    ) -> tuple[tuple[str, str], ...]:
        del arguments
        return ()


@dataclass
class _Context:
    """The Run-bound Context kernel context a syscall carries into dispatch."""

    run_id: RunId
    context_id: ContextId
    context_lineage: tuple[ContextId, ...]
    layer: AgentRole = AgentRole.WORKSPACE
    workdir: Path | None = None
    shared_dir: Path | None = None
    deadline: LocalDeadline = field(default_factory=lambda: create_local_deadline(30.0))
    settings: ExecutionSettings = field(default_factory=ExecutionSettings)
    instance_id: InstanceId = field(
        default_factory=lambda: InstanceId("scoped-operation-fixture")
    )
    input_resource_ids: tuple[ResourceId, ...] = ()
    readonly_resource_roots: tuple[Path, ...] = ()
    request: SyscallRequest | None = None
    registry: PluginRegistry | None = None
    operation_id: OperationId = field(
        default_factory=lambda: OperationId("operation-1")
    )
    step_id: StepId = field(default_factory=lambda: StepId("step-1"))
    work_item_id: str = ""
    effective_sandbox_profile: SandboxProfile = field(
        default_factory=lambda: SandboxProfile(profile_id="test")
    )
    pending_signals: set[AgentSignal] = field(default_factory=set)

    async def lineage(self, context_id):
        if context_id != self.context_id:
            raise ValueError("Scoped query belongs to another Context")
        return ContextLineage(
            nodes=tuple(
                ContextRecord(
                    context_id=owner,
                    parent_context_id=None
                    if index == 0
                    else self.context_lineage[index - 1],
                    layer=(AgentRole.PERSONAL, AgentRole.WORKSPACE, AgentRole.CHILD)[
                        min(index, 2)
                    ],
                    instructions="Read the selected scoped version",
                )
                for index, owner in enumerate(self.context_lineage)
            )
        )

    async def require_permissions(
        self,
        requirements,
        *,
        reason="",
        ownership=(),
        disclosure=None,
        refusal_aliases=(),
        display=None,
    ):
        decision = await ContextLivePermissions(self.context_id, self).resolve(
            requirements, ownership=ownership, refusal_aliases=refusal_aliases
        )
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionUnavailableError(decision.missing)
        return granted(requirements)

    @property
    def run_owned_operations(self) -> _UnexpectedRunOwnedOperations:
        return _UnexpectedRunOwnedOperations(self)


class _VersionRead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    version: str
    context_id: ContextId
    run_id: RunId


class _VersionRegistrar:
    """One scoped immutable version read under its caller's Context authority."""

    def __init__(self, version: str) -> None:
        self._version = version

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        async def provider(arguments: JsonObject, context: object) -> JsonValue:
            raise ValueError("Version queries require their registered prepared effect")

        async def prepare(arguments, ctx):
            if arguments:
                raise ValueError("Version query takes no arguments")
            read = PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=ctx.instance_id, context_id=ctx.context_id
                ),
                level=PermissionLevel.READ,
            )
            intent = _VersionRead(
                version=self._version, context_id=ctx.context_id, run_id=ctx.run_id
            )

            async def execute(value, current):
                if (current.context_id, current.run_id) != (
                    value.context_id,
                    value.run_id,
                ):
                    raise PermissionError(
                        "Prepared version query belongs to another caller"
                    )
                return value.version

            return PreparedEffect(
                intent, execute, requirements=(read,), ownership=(read,)
            )

        return (
            kernel_op(
                _SCOPED_OPERATION,
                provider,
                prepare=prepare,
                module=_SCOPED_OPERATION_MODULE,
            ),
        )

    async def shutdown(self) -> None:
        return None


def _load_version(
    dispatcher: VFSDispatcher,
    registry: PluginRegistry,
    *,
    owner_kind: OwnerScopeKind,
    owner_id: str,
    version: str,
) -> None:
    del registry
    instance = PluginInstanceKey(
        owner_kind=owner_kind,
        owner_id=owner_id,
        name="scoped_ops",
        plugin_version=version,
    )
    drivers = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    drivers.install_execution_registrar(
        _VersionRegistrar(version),
        owner=instance.registry_key,
        scope=instance.contribution_owner,
    )


async def _dispatch(
    dispatcher: VFSDispatcher,
    registry: PluginRegistry,
    *,
    parent_context_id: str,
    context_id: str,
) -> JsonValue:
    request = SyscallRequest(
        name=SyscallName(_SCOPED_OPERATION),
        result_authority=MessageAuthority.RUNTIME,
        arguments={},
    )
    result = await dispatcher.dispatch(
        request,
        _Context(
            run_id=RunId("run-1"),
            context_id=ContextId(context_id),
            context_lineage=_lineage(parent_context_id, context_id),
            request=request,
            registry=registry,
        ),
    )
    assert isinstance(result, SyscallResult)
    return result.value


@pytest.mark.anyio
async def test_a_parent_override_answers_its_descendants_and_leaves_others_on_the_root() -> (
    None
):
    dispatcher = VFSDispatcher()
    registry = PluginRegistry()
    _load_version(
        dispatcher,
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="root-context",
        version="1.0.0",
    )
    _load_version(
        dispatcher,
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id=_PARENT_CONTEXT_ID,
        version="2.0.0",
    )

    assert (
        await _dispatch(
            dispatcher,
            registry,
            parent_context_id=_PARENT_CONTEXT_ID,
            context_id=_CHILD_CONTEXT_ID,
        )
        == "2.0.0"
    )
    assert (
        await _dispatch(
            dispatcher,
            registry,
            parent_context_id="another-parent",
            context_id="another-child",
        )
        == "1.0.0"
    )


@pytest.mark.anyio
async def test_a_child_override_wins_over_its_parent_and_over_the_root() -> None:
    dispatcher = VFSDispatcher()
    registry = PluginRegistry()
    _load_version(
        dispatcher,
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="root-context",
        version="1.0.0",
    )
    _load_version(
        dispatcher,
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id=_PARENT_CONTEXT_ID,
        version="2.0.0",
    )
    _load_version(
        dispatcher,
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id=_CHILD_CONTEXT_ID,
        version="3.0.0",
    )

    assert (
        await _dispatch(
            dispatcher,
            registry,
            parent_context_id=_PARENT_CONTEXT_ID,
            context_id=_CHILD_CONTEXT_ID,
        )
        == "3.0.0"
    )
    assert (
        await _dispatch(
            dispatcher,
            registry,
            parent_context_id=_PARENT_CONTEXT_ID,
            context_id="sibling-context",
        )
        == "2.0.0"
    )


@pytest.mark.anyio
async def test_an_unprovided_operation_names_the_chain_that_was_walked() -> None:
    dispatcher = VFSDispatcher()
    registry = PluginRegistry()
    _load_version(
        dispatcher,
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="root-context",
        version="1.0.0",
    )

    with pytest.raises(KeyError) as failure:
        await dispatcher.dispatch(
            SyscallRequest(
                name=SyscallName("absent.operation"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            _Context(
                run_id=RunId("run-1"),
                context_id=ContextId(_CHILD_CONTEXT_ID),
                context_lineage=_lineage(_PARENT_CONTEXT_ID, _CHILD_CONTEXT_ID),
            ),
        )

    message = str(failure.value)
    assert "absent.operation" in message
    assert f"context:{_CHILD_CONTEXT_ID}" in message
    assert f"context:{_PARENT_CONTEXT_ID}" in message
    assert "context:root-context" in message


class _ScopedLLMService(ILLMService):
    """An inference service that reports which package version produced it."""

    def __init__(self, version: str) -> None:
        self.version = version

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
        del (
            messages,
            deadline,
            stream_idle_timeout_seconds,
            model_name,
            temperature,
            request_kwargs,
            context_id,
            run_id,
            step_id,
        )
        return Success(
            ModelCompletion(
                content=self.version,
                usage=UsageMetrics(),
                finish_reason="stop",
            )
        )


def _declare_provider_version(
    registry: PluginRegistry,
    *,
    owner_kind: OwnerScopeKind,
    owner_id: str,
    version: str,
) -> None:
    """Register one version of a provider package through the real Plugin path."""

    instance = PluginInstanceKey(
        owner_kind=owner_kind,
        owner_id=owner_id,
        name=_SCOPED_PROVIDER_PACKAGE,
        plugin_version=version,
    )
    registry.provider_registry.register(
        ProviderSpec(
            name=_SCOPED_PROVIDER_PACKAGE,
            provider_names=(_SCOPED_PROVIDER_NAME,),
            capabilities=(
                ProviderCapability(
                    provider_name=_SCOPED_PROVIDER_NAME,
                    wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
                    model_lister=lambda request, version=version: (
                        ProviderModelListResult(
                            source=ModelListSource.DYNAMIC,
                            models=(
                                ProviderModelOption(
                                    model_name=f"scoped-model-{version}"
                                ),
                            ),
                        )
                    ),
                ),
            ),
            description=f"{_SCOPED_PROVIDER_PACKAGE} {version}",
            factory=lambda config, model_name, version=version: _ScopedLLMService(
                version
            ),
        ),
        owner=instance.registry_key,
        scope=instance.contribution_owner,
    )


def _scoped_inference_config() -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id=_SCOPED_MODEL_ID,
        models={
            _SCOPED_MODEL_ID: ModelConfig(
                model_name=_SCOPED_MODEL_ID,
                provider=_SCOPED_PROVIDER_NAME,
            )
        },
    )


async def _resolved_version(
    llm_registry: LLMRegistry,
    *,
    parent_context_id: str,
    context_id: str,
) -> str:
    service = llm_registry.get(
        _SCOPED_MODEL_ID,
        chain=contribution_owner_chain(
            context_lineage=_lineage(parent_context_id, context_id)
        ),
    )
    completion = await service.complete(
        [LLMMessage(role="user", content="hello")],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=60.0,
        model_name=_SCOPED_MODEL_ID,
    )
    assert isinstance(completion, Success)
    return str(completion.unwrap().content)


@pytest.mark.anyio
async def test_inference_resolves_the_provider_package_the_scope_bound() -> None:
    registry = PluginRegistry()
    _declare_provider_version(
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="root-context",
        version="1.0.0",
    )
    _declare_provider_version(
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id=_PARENT_CONTEXT_ID,
        version="2.0.0",
    )
    llm_registry = LLMRegistry(
        _scoped_inference_config,
        registry.provider_registry,
        dict,
    )

    assert (
        await _resolved_version(
            llm_registry,
            parent_context_id=_PARENT_CONTEXT_ID,
            context_id=_CHILD_CONTEXT_ID,
        )
        == "2.0.0"
    )
    assert (
        await _resolved_version(
            llm_registry, parent_context_id="another-parent", context_id="another-child"
        )
        == "1.0.0"
    )


@pytest.mark.anyio
async def test_a_child_binding_wins_over_its_parent_for_inference() -> None:
    registry = PluginRegistry()
    _declare_provider_version(
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="root-context",
        version="1.0.0",
    )
    _declare_provider_version(
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id=_PARENT_CONTEXT_ID,
        version="2.0.0",
    )
    _declare_provider_version(
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id=_CHILD_CONTEXT_ID,
        version="3.0.0",
    )
    llm_registry = LLMRegistry(
        _scoped_inference_config,
        registry.provider_registry,
        dict,
    )

    assert (
        await _resolved_version(
            llm_registry,
            parent_context_id=_PARENT_CONTEXT_ID,
            context_id=_CHILD_CONTEXT_ID,
        )
        == "3.0.0"
    )
    assert (
        await _resolved_version(
            llm_registry,
            parent_context_id=_PARENT_CONTEXT_ID,
            context_id="sibling-context",
        )
        == "2.0.0"
    )


@pytest.mark.anyio
async def test_the_inference_service_cache_does_not_leak_across_scopes() -> None:
    """One model id, two packages: the cache must not answer the wrong one."""

    registry = PluginRegistry()
    _declare_provider_version(
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="root-context",
        version="1.0.0",
    )
    _declare_provider_version(
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id=_PARENT_CONTEXT_ID,
        version="2.0.0",
    )
    llm_registry = LLMRegistry(
        _scoped_inference_config,
        registry.provider_registry,
        dict,
    )

    first = await _resolved_version(
        llm_registry, parent_context_id="another-parent", context_id="another-child"
    )
    second = await _resolved_version(
        llm_registry, parent_context_id=_PARENT_CONTEXT_ID, context_id=_CHILD_CONTEXT_ID
    )
    third = await _resolved_version(
        llm_registry, parent_context_id="another-parent", context_id="another-child"
    )

    assert (first, second, third) == ("1.0.0", "2.0.0", "1.0.0")
    assert llm_registry.get(
        _SCOPED_MODEL_ID,
        chain=contribution_owner_chain(
            context_lineage=_lineage(_PARENT_CONTEXT_ID, _CHILD_CONTEXT_ID)
        ),
    ) is llm_registry.get(
        _SCOPED_MODEL_ID,
        chain=contribution_owner_chain(
            context_lineage=_lineage(_PARENT_CONTEXT_ID, "sibling-context")
        ),
    )


@pytest.mark.anyio
async def test_model_listing_resolves_the_provider_package_the_scope_bound() -> None:
    """The agent-visible model list follows the same chain as inference.

    Listing a child Context's models from the root Context's package would show an Agent a
    catalog its own binding never produced.
    """

    registry = PluginRegistry()
    _declare_provider_version(
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="root-context",
        version="1.0.0",
    )
    _declare_provider_version(
        registry,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id=_PARENT_CONTEXT_ID,
        version="2.0.0",
    )

    def _listed(chain: ContributionOwnerChain) -> tuple[str, ...]:
        capability = registry.provider_registry.resolve_capability(
            _SCOPED_PROVIDER_NAME,
            chain=chain,
        )
        assert capability is not None
        assert capability.model_lister is not None
        return tuple(
            option.model_name
            for option in capability.model_lister(
                ProviderModelListRequest(provider=_SCOPED_PROVIDER_NAME)
            ).models
        )

    assert _listed(
        contribution_owner_chain(
            context_lineage=_lineage(_PARENT_CONTEXT_ID, _CHILD_CONTEXT_ID)
        )
    ) == ("scoped-model-2.0.0",)
    assert _listed(
        contribution_owner_chain(
            context_lineage=_lineage("another-parent", "another-child")
        )
    ) == ("scoped-model-1.0.0",)


pytestmark = pytest.mark.contract_family("runtime.plugins")
