"""Run the search driver without a Host; these fixtures prove no native policy."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.handle_work import (
    HandleWork,
    HandleWorkFailed,
    HandleWorkTimedOut,
    PreparedHandleWork,
)
from perdura.abi.execution.search_admission import (
    WEB_SEARCH_START,
    ConfiguredSearchAdmission,
    ModelSearchAdmission,
    SearchAdmission,
    SearchImplementationPin,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
    SyscallError,
    operation_outcome_certainty,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.ownership import IMProfileOwner, PluginBinding
from perdura.abi.plugin.permission import (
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
from perdura.abi.tool.results import ShellExecutionInterval
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.kernel.vfs.dispatcher import finished_work
from perdura.plugins.builtin.web.driver import WebSearchDriver
from perdura.primitive.identities import (
    InstanceId,
    MessageId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    SecretBindingId,
    SecretName,
)

_TEST_SEARCH_BOUND_S = 30.0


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
        self.search = self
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

    async def prepare_search_service(
        self, provider: WebSearchProvider
    ) -> ConfiguredSearchAdmission:
        assert provider is self.host_admission.provider
        return self.host_admission

    async def running_search_secrets(
        self, admission: SearchAdmission
    ) -> SecretResolverPort:
        assert admission == self.host_admission
        return self._resolver


class PreparedProviderSearchFixture:
    """Strict selected-model lifecycle seam; it does not evaluate permissions."""

    def __init__(
        self, selected: SelectedProviderModelMetadata, executor: ProviderSearchExecutor
    ) -> None:
        self.selected = selected
        self._executor = executor
        self.search = self

    async def prepare_provider_search(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        assert selected == self.selected
        return _PreparedProviderPort(selected, self._executor, host_egress)


class _PreparedProviderPort:
    def __init__(
        self,
        selected: SelectedProviderModelMetadata,
        executor: ProviderSearchExecutor,
        host_egress: HostConfiguredEgressFactory,
    ) -> None:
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

    async def invoke(
        self, query: str, num_results: int, deadline: LocalDeadline | None
    ) -> tuple[ProviderSearchRow, ...]:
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


@dataclass(frozen=True)
class SearchEnd:
    """What the Handle of one search reads, without the row it is written on."""

    handle: JsonObject
    outcome: OperationOutcome
    value: JsonValue = None
    error: SyscallError | None = None


class SearchHandleFailure(Exception):
    """A search whose Handle reads an error."""

    def __init__(self, end: SearchEnd, error: SyscallError) -> None:
        self.end = end
        self.error = error
        super().__init__(error.developer.summary)


class _Unmeasured:
    """The entry of work that runs without a row."""

    async def start(self, work: PreparedHandleWork | None) -> None:
        raise AssertionError("The work has started")

    async def queue(self, work: PreparedHandleWork) -> None:
        raise AssertionError("The work has started")

    def certainty(self, outcome: OperationOutcome) -> OperationOutcomeCertainty:
        return operation_outcome_certainty(
            OperationPhase.SETTLED, outcome, started=True
        )

    def hand_over(self, work: HandleWork) -> None:
        raise AssertionError("The work was handed over")

    def measured(self, interval: ShellExecutionInterval) -> None:
        raise AssertionError("A search runs no shell command")


async def begun_search(
    driver: WebSearchDriver, arguments: JsonObject, ctx: StepKernelCtx
) -> tuple[PreparedHandleWork, HandleWork]:
    """Prepare and start one search through its registration, and run nothing yet."""

    registration = next(item for item in driver.ops() if item.name == WEB_SEARCH_START)
    assert registration.prepare is not None
    prepared = await registration.prepare(arguments, ctx)
    assert isinstance(prepared, PreparedHandleWork) and prepared.begin is not None
    return prepared, await prepared.begin(ctx)


async def end_of(prepared: PreparedHandleWork, work: HandleWork) -> SearchEnd:
    """Run a begun search inside its time, as the dispatcher does."""

    try:
        result = await finished_work(work, prepared.timeout_seconds, _Unmeasured())
    except HandleWorkFailed as failed:
        return SearchEnd(work.handle, failed.outcome, error=failed.error)
    except HandleWorkTimedOut as expiry:
        return SearchEnd(work.handle, OperationOutcome.TIMED_OUT, error=expiry.error)
    return SearchEnd(work.handle, OperationOutcome.SUCCEEDED, value=result.value)


async def search_envelope(
    driver: WebSearchDriver, arguments: JsonObject, ctx: StepKernelCtx
) -> dict[str, object]:
    """What the Agent's `await` returns, or the failure it raises."""

    end = await end_of(
        *await begun_search(driver, {"timeout": _TEST_SEARCH_BOUND_S, **arguments}, ctx)
    )
    if end.error is not None:
        raise SearchHandleFailure(end, end.error)
    if not isinstance(end.value, dict):
        raise TypeError("A search returns its results object")
    return dict(end.value)
