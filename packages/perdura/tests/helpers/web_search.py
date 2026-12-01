"""Observe web search lifecycle seams; these fixtures do not prove native policy."""

from __future__ import annotations

import asyncio
from typing import Protocol, runtime_checkable

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.search_admission import (
    ConfiguredSearchAdmission,
    ModelSearchAdmission,
    SearchAdmission,
    SearchImplementationPin,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.ownership import IMProfileOwner, PluginBinding
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    PermissionDisclosureContext,
    PermissionRequirement,
    ServicePermissionObject,
)
from perdura.abi.plugin.provider_search import (
    PreparedProviderSearchPort,
    ProviderSearchExecutor,
    ProviderSearchRequest,
    ProviderSearchRow,
    WebSearchProvider,
)
from perdura.abi.plugin.security import SecretBindingMetadata, SecretResolverPort
from perdura.abi.plugin.selected_model import SelectedProviderModelMetadata
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
    HandleOperationSubmission,
)
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.plugins.builtin.web.driver import WebSearchDriver
from perdura.primitive.identities import (
    InstanceId,
    MessageId,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    SecretBindingId,
    SecretName,
)

_TEST_SEARCH_BOUND_S = 30.0


class RecordingSearchPermissions:
    """Record prepared-boundary calls for lifecycle tests, never prove policy."""

    def __init__(self) -> None:
        self.calls: list[
            tuple[
                tuple[PermissionRequirement, ...],
                tuple[PermissionRequirement, ...],
                PermissionDisclosureContext,
                str,
                FilesystemRefusalAliases,
            ]
        ] = []

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str = "Permission required for this effect",
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display=None,
    ) -> None:
        self.calls.append(
            (requirements, ownership, disclosure, reason, refusal_aliases)
        )


class _SearchLifecycle:
    """Test-owned completion and exact-ID observations, without a policy engine."""

    def __init__(self) -> None:
        self.completed = asyncio.Event()
        self.completions: list[HandleCompletion] = []
        self.admissions: dict[OperationId, SearchAdmission] = {}

    def submit(
        self, submission: HandleOperationSubmission, admission: SearchAdmission
    ) -> None:
        assert submission.operation_id not in self.admissions
        self.admissions[submission.operation_id] = admission

    async def complete(self, completion: HandleCompletion) -> None:
        assert completion.operation_id in self.admissions
        self.completions.append(completion)
        self.completed.set()


def _implementation(spec_name: str | None) -> SearchImplementationPin:
    return SearchImplementationPin(
        owner=IMProfileOwner.instance(),
        spec_name=spec_name,
        binding=PluginBinding(
            name=PluginName("search-lifecycle-fixture"),
            version=PluginVersion("1.0.0"),
            content_digest=PluginContentDigest("a" * 64),
            binding_message_id=MessageId("search-fixture-plugin-bound"),
        ),
    )


class PreparedSearchFixture:
    """One prepared service for driver lifecycle tests, without policy evaluation."""

    def __init__(
        self,
        provider: WebSearchProvider,
        key: str,
        provider_fixture: PreparedProviderSearchFixture | None = None,
    ) -> None:
        self.provider_fixture = provider_fixture
        self.lifecycle = _SearchLifecycle()
        credential = SecretBindingMetadata(
            name=SecretName("search_fixture_key"),
            owner=IMProfileOwner.instance(),
            binding_identity=SecretBindingId("search-fixture-binding"),
        )
        self.host_admission = ConfiguredSearchAdmission(
            provider=provider,
            service=ServicePermissionObject(
                instance_id=InstanceId("search-fixture-instance"),
                owner=IMProfileOwner.instance(),
                service_identity=f"search-fixture:{provider.value}",
                endpoint_identity=f"search-fixture-endpoint:{provider.value}",
            ),
            bindings=(credential,),
            implementation=_implementation(None),
        )
        self._resolver: SecretResolverPort = SecretResolver(
            resolve_instance_secret=lambda name: key
            if name == credential.name
            else None,
            binding_metadata=lambda name: credential
            if name == credential.name
            else None,
        )

    async def prepare_provider_search(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        assert self.provider_fixture is not None
        return await self.provider_fixture.prepare_provider_search(
            selected, host_egress
        )

    @property
    def completed(self) -> asyncio.Event:
        return self.lifecycle.completed

    @property
    def completions(self) -> list[HandleCompletion]:
        return self.lifecycle.completions

    async def prepare_search_service(
        self, provider: WebSearchProvider
    ) -> ConfiguredSearchAdmission:
        assert provider is self.host_admission.provider
        return self.host_admission

    async def submit_search_handle(
        self, submission: HandleOperationSubmission, admission: SearchAdmission
    ) -> None:
        assert admission == self.host_admission
        self.lifecycle.submit(submission, admission)

    async def materialize_search_handle(
        self, operation_id: OperationId
    ) -> SecretResolverPort:
        assert self.lifecycle.admissions[operation_id] == self.host_admission
        return self._resolver

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        await self.lifecycle.complete(completion)


class PreparedProviderSearchFixture:
    """Strict selected-model lifecycle seam; it does not evaluate permissions."""

    def __init__(
        self, selected: SelectedProviderModelMetadata, executor: ProviderSearchExecutor
    ) -> None:
        self.selected = selected
        self._executor = executor
        self.lifecycle = _SearchLifecycle()

    async def prepare_provider_search(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        assert selected == self.selected
        return _PreparedProviderPort(
            selected, self._executor, host_egress, self.lifecycle
        )

    @property
    def completed(self) -> asyncio.Event:
        return self.lifecycle.completed

    @property
    def completions(self) -> list[HandleCompletion]:
        return self.lifecycle.completions

    async def submit_search_handle(
        self, submission: HandleOperationSubmission, admission: SearchAdmission
    ) -> None:
        assert isinstance(admission, ModelSearchAdmission)
        assert admission.model_id == self.selected.model_id
        assert admission.definition_message_id == self.selected.definition_message_id
        assert admission.provider_name == self.selected.configuration.provider
        assert admission.service.owner == self.selected.owner
        assert admission.implementation == _implementation("fixture-provider")
        self.lifecycle.submit(submission, admission)

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        await self.lifecycle.complete(completion)


class _PreparedProviderPort:
    def __init__(
        self,
        selected: SelectedProviderModelMetadata,
        executor: ProviderSearchExecutor,
        host_egress: HostConfiguredEgressFactory,
        lifecycle: _SearchLifecycle,
        operation_id: OperationId | None = None,
    ) -> None:
        self._lifecycle = lifecycle
        self._operation_id = operation_id
        self._selected = selected
        self._executor = executor
        self._host_egress = host_egress
        self.target = ServicePermissionObject(
            instance_id=InstanceId("provider-search-fixture-instance"),
            owner=selected.owner,
            service_identity=f"provider-search-fixture:{selected.model_id}",
            endpoint_identity="provider-search-fixture-endpoint",
        )

    @property
    def host_admission(self) -> ModelSearchAdmission:
        return ModelSearchAdmission(
            model_id=self._selected.model_id,
            definition_message_id=self._selected.definition_message_id,
            provider_name=self._selected.configuration.provider,
            service=self.target,
            bindings=(),
            implementation=_implementation("fixture-provider"),
        )

    def bind(self, operation_id: OperationId) -> PreparedProviderSearchPort:
        assert self._lifecycle.admissions[operation_id] == self.host_admission
        return _PreparedProviderPort(
            self._selected,
            self._executor,
            self._host_egress,
            self._lifecycle,
            operation_id,
        )

    async def invoke(
        self, query: str, num_results: int, deadline: LocalDeadline | None
    ) -> tuple[ProviderSearchRow, ...]:
        assert self._operation_id is not None
        assert self._lifecycle.admissions[self._operation_id] == self.host_admission
        return await self._executor(
            ProviderSearchRequest(
                query=query,
                num_results=num_results,
                deadline=deadline,
                egress=self._host_egress,
                model=self._selected.configuration.model_name,
                api_base=self._selected.configuration.api_base,
            )
        )


class SearchHandleFailure(Exception):
    """A test observation of the real Handle's typed failed completion."""

    def __init__(self, completion: HandleCompletionWithError) -> None:
        self.completion = completion
        super().__init__(completion.error.developer.summary)


class _SearchCompletionObservation(Protocol):
    @property
    def completed(self) -> asyncio.Event: ...

    @property
    def completions(self) -> list[HandleCompletion]: ...


@runtime_checkable
class _SearchObservationContext(Protocol):
    @property
    def run_owned_operations(self) -> _SearchCompletionObservation: ...


async def search_envelope(
    driver: WebSearchDriver,
    arguments: dict[str, object],
    ctx: StepKernelCtx,
) -> dict[str, object]:
    """Observe an actual driver start and owned lifecycle completion, not policy proof."""
    if not isinstance(ctx, _SearchObservationContext):
        raise TypeError("Search tests require their owned completion observation")
    observations = ctx.run_owned_operations
    observations.completed.clear()
    started = await driver.web_search_start(
        {"timeout": _TEST_SEARCH_BOUND_S, **arguments}, ctx
    )
    await observations.completed.wait()
    completion = next(
        item
        for item in observations.completions
        if str(item.operation_id) == started["operation_id"]
    )
    if isinstance(completion, HandleCompletionWithError):
        raise SearchHandleFailure(completion)
    value = completion.result.value
    if not isinstance(value, dict):
        raise TypeError("Search completion must return its results object")
    return {str(key): item for key, item in value.items()}
