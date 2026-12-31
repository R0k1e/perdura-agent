"""Structured-concurrency coordinator for live IM adapter resources."""

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from types import TracebackType
from typing import Final, NamedTuple, Protocol, Self, runtime_checkable
from uuid import uuid4

import anyio
from anyio.abc import TaskGroup
from loguru import logger
from perdura.abi.json import JsonObject
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    DeliveryPolicy,
    ProviderDeliveryError,
    ProviderDeliveryFailure,
)
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    im_session_endpoint_id,
    parse_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    AcknowledgingIMAdapter,
    CommunicationIngressResult,
    GatewayProfile,
    GatewayProfileId,
    GatewaySession,
    GatewaySessionId,
    GatewaySessionLifecyclePort,
    IMAccountIdentityAdapter,
    IMAccountPermissionIdentity,
    IMAdapter,
    IMDirectConversation,
    IMEvent,
    IMMessageRef,
    IMOperationPort,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    IMSetupSessionStartRequest,
    IMSetupSessionStatus,
    InboundEventRefused,
    IngressQueuesConfig,
    InteractionRenderingAdapter,
    SetupPersonGreetingAdapter,
    TypingCapableAdapter,
    gateway_profile_id,
    im_profile_status,
)
from perdura.abi.plugin.gateway_catalog import build_restored_im_adapter
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileFailureKind,
    GatewayProfileFailureStage,
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
    GatewayProfileRuntimeStatus,
    GatewayProfileRuntimeStopped,
    RuntimeGenerationId,
)
from perdura.abi.plugin.im_presence import (
    BotIdentityAdapter,
    IMConnectionPresence,
    IMInboundActivity,
    IMInboundActivityRecorder,
    InboundActivityAdapter,
)
from perdura.abi.plugin.im_profile import IMPluginConfig, IMPluginProfileConfig
from perdura.abi.plugin.implementation import PluginImplementationLoadError
from perdura.abi.plugin.interaction import (
    ApprovalInteraction,
    ApprovalKind,
    Interaction,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.provider_stream_liveness import (
    HostIsStopping,
    ends_with_provider_stop,
    provider_stop_marked,
    wait_for_provider_stop,
)
from perdura.abi.plugin.security import SecretResolverPort
from perdura.app.gateway_session_use_cases import GatewayProfileActivationCancelled
from perdura.app.im_delivery_use_cases import IMDeliveryAuthorizer
from perdura.app.im_ingress_envelope import AnswerNotTaken
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.prepared_communication_targets import (
    approval_location,
    approval_review_notice,
)
from perdura.app.provider_request import SendAttempt
from perdura.app.secret_reads import with_secrets
from perdura.app.source_retries import SourceNotices
from perdura.app.source_supervision import SupervisedSource
from perdura.infra.plugin.validation_rules import check_python_dependencies
from perdura.infra.runtime.gateway.account_connection import (
    open_account,
    received_until_stop,
)
from perdura.infra.runtime.gateway.im_connection_retry import (
    INITIAL_CONNECT_ATTEMPTS,
    transient_connection_failure,
)
from perdura.infra.runtime.gateway.im_operation_port import IMTransportControlPort
from perdura.kernel.instance.im_discovery_models import IMDiscoveryRecord
from perdura.primitive.backoff import SOURCE_RETRY_BACKOFF
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    OperationId,
    PluginName,
    RunId,
)
from perdura.primitive.text_redaction import sanitize_diagnostic_text
from transitions import Machine


class IMAdapterConfigPort(Protocol):
    def restored_config(self, profile: GatewayProfile) -> dict[str, object]: ...

    def account_identity(
        self, profile: GatewayProfile
    ) -> IMAccountPermissionIdentity | None: ...

    def missing_configuration(self, profile: GatewayProfile) -> str | None: ...

    def prohibition(self, profile: GatewayProfile) -> str | None: ...

    def is_profile_enabled(self, profile: GatewayProfile) -> bool: ...

    def credential_fingerprint(self, profile: GatewayProfile) -> str: ...

    @property
    def secret_resolver(self) -> SecretResolverPort: ...


class IMAccountCannotConnect(ValueError):
    """An account is recorded, but only a person's change can connect it."""


class IMAccountLacksDependencies(RuntimeError):
    """The Plugin of an account needs packages that are not installed."""


class IMIngressPort(Protocol):
    async def ingest_provider_event(
        self, profile: GatewayProfile, event: IMEvent
    ) -> CommunicationIngressResult | None: ...


class ScopedProfileActivator(Protocol):
    async def activate(
        self,
        profile: GatewayProfile,
        *,
        owner: IMProfileOwner,
        operation_id: OperationId,
    ) -> None: ...


class IMAdapterBuilder(Protocol):
    def build(self, profile: GatewayProfile) -> IMAdapter: ...


@runtime_checkable
class GatewayProfileIdentityPort(Protocol):
    def expected_account_identity(
        self, profile: GatewayProfile
    ) -> IMAccountPermissionIdentity | None: ...


@runtime_checkable
class GatewayProfileCredentialPort(Protocol):
    """Optional builder capability: name the credentials a profile would use.

    The fingerprint derives from committed secret binding revisions and the
    account identity, never from secret values. A builder without this
    capability reports no credential fact, so connecting a live profile stays
    a no-op.
    """

    def credential_fingerprint(self, profile: GatewayProfile) -> str: ...


@runtime_checkable
class GatewayProfileRefusalPort(Protocol):
    """Optional builder capability: why only a person can let a profile connect."""

    def refusal(self, profile: GatewayProfile) -> str | None: ...


@runtime_checkable
class GatewayProfileSettingsPort(Protocol):
    """Optional builder capability: what a profile would be started with."""

    def saved_settings(self, profile: GatewayProfile) -> object: ...


@runtime_checkable
class GatewayProfileEnablementPort(Protocol):
    """Optional builder capability: consult committed configuration truth.

    A builder that implements this reports whether a profile's committed
    plugin configuration is enabled before `IMAdapterRuntime.connect` starts
    any transport; a builder without this capability (test doubles with no
    configuration source) always allows connect, unchanged from before.
    """

    def is_enabled(self, profile: GatewayProfile) -> bool: ...


@runtime_checkable
class IMSourceFailurePort(Protocol):
    """Where an IM connection that fails as a whole is stated to its Contexts.

    The source supervision contract's third handling: the Contexts the
    connection routes to are told it is unavailable and, after a background
    reconnect, that it is restored.
    """

    def source(self, profile: GatewayProfile) -> SupervisedSource: ...


class GatewayProfileFailureReporter(Protocol):
    async def ready(self, ready: GatewayProfileRuntimeReady) -> None: ...

    async def stopped(self, stopped: GatewayProfileRuntimeStopped) -> None: ...

    async def report(self, failure: GatewayProfileRuntimeFailure) -> None: ...


class _ProfileLifecycle:
    def __init__(self) -> None:
        self._machine = Machine(
            model=self,
            states=tuple(status.value for status in GatewayProfileRuntimeStatus),
            initial=GatewayProfileRuntimeStatus.STARTING.value,
            auto_transitions=False,
        )
        self._machine.add_transition(
            "mark_ready",
            GatewayProfileRuntimeStatus.STARTING.value,
            GatewayProfileRuntimeStatus.READY.value,
        )
        self._machine.add_transition(
            "mark_failed",
            [
                GatewayProfileRuntimeStatus.STARTING.value,
                GatewayProfileRuntimeStatus.READY.value,
            ],
            GatewayProfileRuntimeStatus.FAILED.value,
        )
        self._machine.add_transition(
            "mark_stopping",
            [
                GatewayProfileRuntimeStatus.STARTING.value,
                GatewayProfileRuntimeStatus.READY.value,
                GatewayProfileRuntimeStatus.FAILED.value,
            ],
            GatewayProfileRuntimeStatus.STOPPING.value,
        )
        self._machine.add_transition(
            "mark_closed",
            GatewayProfileRuntimeStatus.STOPPING.value,
            GatewayProfileRuntimeStatus.CLOSED.value,
        )

    @property
    def status(self) -> GatewayProfileRuntimeStatus:
        return GatewayProfileRuntimeStatus(
            str(self._machine.get_model_state(self).name)
        )

    def ready(self) -> None:
        self._machine.dispatch("mark_ready")

    def fail(self) -> None:
        self._machine.dispatch("mark_failed")

    def stop(self) -> None:
        self._machine.dispatch("mark_stopping")

    def close(self) -> None:
        self._machine.dispatch("mark_closed")


@dataclass(frozen=True)
class RestoredIMAdapterBuilder(IMAdapterBuilder):
    registry: PluginRegistry
    config: IMAdapterConfigPort
    ingress_queues: IngressQueuesConfig
    public_base_url: str

    def build(self, profile: GatewayProfile) -> IMAdapter:
        try:
            return build_restored_im_adapter(
                self.registry,
                profile.platform,
                self.config.restored_config(profile),
                secret_resolver=self.config.secret_resolver,
                ingress_queues=self.ingress_queues,
                public_base_url=self.public_base_url,
                connection_name=profile.connection_name,
            )
        except (ImportError, PluginImplementationLoadError) as error:
            if any(
                check_python_dependencies(package.manifest)
                for package in self.registry.list_plugin_packages()
                if package.manifest.name == profile.platform
            ):
                raise IMAccountLacksDependencies(str(error)) from error
            raise

    def refusal(self, profile: GatewayProfile) -> str | None:
        """It has no configuration, or a stored rule forbids it."""

        return self.config.missing_configuration(profile) or self.config.prohibition(
            profile
        )

    def saved_settings(self, profile: GatewayProfile) -> object:
        if self.config.missing_configuration(profile) is not None:
            return None
        return (
            self.config.credential_fingerprint(profile),
            self.config.restored_config(profile),
        )

    def is_enabled(self, profile: GatewayProfile) -> bool:
        return self.config.is_profile_enabled(profile)

    def expected_account_identity(
        self, profile: GatewayProfile
    ) -> IMAccountPermissionIdentity | None:
        return self.config.account_identity(profile)

    def credential_fingerprint(self, profile: GatewayProfile) -> str:
        return self.config.credential_fingerprint(profile)


# How long the Host or a Context opens with a saved account before it goes on.
_OPENER_WAIT_SECONDS: Final = 5.0


@dataclass(frozen=True)
class _Reconnect:
    """One start of a saved connection, or its reconnect after it failed as a whole."""

    profile: GatewayProfile
    settings: object
    cancel_scope: anyio.CancelScope
    waiters: dict[ContextId, Callable[[], None]] = field(default_factory=dict)

    def wake_senders(self) -> None:
        for wake in self.waiters.values():
            wake()
        self.waiters.clear()


@dataclass(frozen=True)
class _LiveAdapter:
    profile: GatewayProfile
    adapter: IMAdapter
    cancel_scope: anyio.CancelScope
    started: anyio.Event
    finished: anyio.Event
    generation_id: RuntimeGenerationId
    lifecycle: _ProfileLifecycle
    activity: IMInboundActivityRecorder
    permission_identity: IMAccountPermissionIdentity | None
    credentials: str | None = None


# How many notices about untaken answers a Host remembers as told.
_TOLD_UNTAKEN_KEPT = 1_024


class _UntakenNotice(NamedTuple):
    """What a chat is told of the answers to one card that had no effect."""

    profile_id: GatewayProfileId
    chat_id: str
    card: str
    told: str


class IMAdapterRuntime(IMTransportControlPort):
    """One RAII owner for every live IM adapter and its ingress consumer."""

    def __init__(
        self,
        *,
        builder: IMAdapterBuilder,
        ingress: IMIngressPort,
        failure_reporter: GatewayProfileFailureReporter | None = None,
        source_failures: IMSourceFailurePort | None = None,
        task_group: TaskGroup | None = None,
        dashboard_base_url: str = "",
    ) -> None:
        self._builder = builder
        self._ingress = ingress
        self._failure_reporter = failure_reporter
        self._source_failures = source_failures
        self._dashboard_base_url = dashboard_base_url.rstrip("/")
        self._told_untaken: dict[_UntakenNotice, None] = {}
        self._reconnects: dict[GatewayProfileId, _Reconnect] = {}
        # Kept from one reconnect of a connection to the next. A person who
        # connects or disconnects one starts its retries afresh.
        self._source_notices: dict[GatewayProfileId, SourceNotices] = {}
        # The accounts a person disconnected, with the settings each had.
        self._disconnected: dict[GatewayProfileId, object] = {}
        # Accounts whose optional SDK was absent in this Host process; only a
        # restarted Host loads newly installed Plugin dependencies.
        self._missing_dependency: set[GatewayProfileId] = set()
        self._profile_locks: dict[tuple[str, str], anyio.Lock] = {}
        self._closing = False
        self._task_group_manager = anyio.create_task_group()
        self._task_group = task_group
        self._owns_task_group = task_group is None
        self._live: dict[GatewayProfileId, _LiveAdapter] = {}
        self._statuses: dict[GatewayProfileId, GatewayProfileRuntimeStatus] = {}
        # Why an account may not connect until a person changes something.
        self._refused: dict[GatewayProfileId, tuple[GatewayProfile, str]] = {}

    def replace_builder_for_future_connections(self, builder: IMAdapterBuilder) -> None:
        """Use fresh configuration when this runtime connects another profile.

        Already connected adapters keep their existing transport and lifecycle.
        """

        self._builder = builder

    def profile_runtime(self, profile_id: GatewayProfileId) -> JsonObject:
        status = self._statuses.get(profile_id)
        live = self._live.get(profile_id)
        ready = status is GatewayProfileRuntimeStatus.READY
        failed = status is GatewayProfileRuntimeStatus.FAILED
        _, refused = self._refused.get(profile_id, (None, ""))
        return {
            "status": im_profile_status(
                failed=failed,
                runtime_ready=ready,
                configured=True,
            ).value,
            "generation_id": "" if live is None else str(live.generation_id),
            "failure_stage": "",
            "last_error_type": "",
            "last_error": refused,
            "guide": (
                (
                    "It connects again by itself once that is changed."
                    if refused
                    else "It reconnects in the background; correct the reported cause, "
                    "or disconnect it to stop reconnecting."
                    if profile_id in self._reconnects
                    else "Correct the reported cause and explicitly reconnect this profile."
                )
                if failed
                else ""
            ),
        }

    async def __aenter__(self) -> "IMAdapterRuntime":
        if self._task_group is not None:
            raise RuntimeError("IMAdapterRuntime is already started")
        if not self._owns_task_group:
            raise RuntimeError(
                "IMAdapterRuntime uses a Host-owned task group and cannot be entered"
            )
        self._task_group = await self._task_group_manager.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            with anyio.CancelScope(shield=True):
                await self.aclose()
        finally:
            if self._task_group is not None and self._owns_task_group:
                self._task_group = None
                await self._task_group_manager.__aexit__(exc_type, exc, traceback)

    async def connect(self, profile: GatewayProfile) -> None:
        """Connect a profile now; an explicit connect replaces a background one."""

        self._stop_reconnect(profile.profile_id)
        self._notices(profile).start_afresh()
        self._missing_dependency.discard(profile.profile_id)
        async with self._profile_lock(profile.platform, profile.connection_name):
            self._disconnected.pop(profile.profile_id, None)
            await self._connect_serialized(profile, attempts=INITIAL_CONNECT_ATTEMPTS)
            if (refused := self._refused.get(profile.profile_id)) is not None:
                raise IMAccountCannotConnect(refused[1])
        self._tell_the_end(profile)

    def _tell_the_end(self, profile: GatewayProfile) -> None:
        """Tell who was told of an outage, by an earlier Host too, that it is over."""

        if profile.profile_id in self._live:
            self._start_reconnect(profile, "")

    async def restore(self, profile: GatewayProfile) -> None:
        """Start a saved account that the Host or its Context opens with.

        A failure is stated on the account and left to the background
        reconnect, so it holds back neither the opener nor other accounts. One
        that takes longer than ``_OPENER_WAIT_SECONDS``, as when its credential
        is in a store that asks a person, goes on without the opener. An
        account that was disconnected stays so while its settings are the same.
        """

        if profile.profile_id in self._missing_dependency:
            return
        pending = self._reconnects.get(profile.profile_id)
        if pending is not None:
            if pending.settings == self._saved_settings(profile):
                return
            # A person changed what is saved; it is tried without the delay.
            self._stop_reconnect(profile.profile_id)
        started = _Reconnect(
            profile=profile,
            settings=self._saved_settings(profile),
            cancel_scope=anyio.CancelScope(),
        )
        self._reconnects[profile.profile_id] = started
        ended = anyio.Event()
        errors: list[Exception] = []
        opener_left = False

        async def go_on() -> None:
            try:
                with started.cancel_scope, ends_with_provider_stop():
                    await self._restore_now(profile)
            except Exception as error:
                errors.append(error)
                if opener_left:
                    logger.exception(
                        "[gateway-runtime] account not restored platform={!r} "
                        "profile={!r}",
                        profile.platform,
                        profile.connection_name,
                    )
            finally:
                if self._reconnects.get(profile.profile_id) is started:
                    del self._reconnects[profile.profile_id]
                    started.wake_senders()
                ended.set()

        self._require_task_group().start_soon(go_on)
        try:
            with anyio.move_on_after(_OPENER_WAIT_SECONDS):
                await ended.wait()
        except anyio.get_cancelled_exc_class():
            started.cancel_scope.cancel()
            with anyio.CancelScope(shield=True):
                await ended.wait()
            raise
        opener_left = not ended.is_set()
        if errors:
            raise errors[0]

    async def _restore_now(self, profile: GatewayProfile) -> None:
        try:
            async with self._profile_lock(profile.platform, profile.connection_name):
                if profile.profile_id in self._disconnected:
                    settings = self._disconnected[profile.profile_id]
                    if settings == self._saved_settings(profile):
                        return
                    del self._disconnected[profile.profile_id]
                was_live = profile.profile_id in self._live
                await self._connect_serialized(profile, attempts=1)
            if not was_live:
                self._tell_the_end(profile)
        except HostIsStopping:
            return
        except Exception as error:
            if self.profile_status(profile.profile_id) is not (
                GatewayProfileRuntimeStatus.FAILED
            ):
                raise
            if isinstance(error, IMAccountLacksDependencies):
                self._missing_dependency.add(profile.profile_id)
                logger.warning(
                    "[gateway-runtime] account not restored because an optional "
                    "dependency is missing; platform={!r} profile={!r} "
                    "exception_type={!r} detail={}",
                    profile.platform,
                    profile.connection_name,
                    type(error).__qualname__,
                    error,
                )
                reason = "packages that its Plugin needs are not installed"
            else:
                logger.warning(
                    "[gateway-runtime] account not restored; reconnecting in the "
                    "background platform={!r} profile={!r} exception_type={!r}",
                    profile.platform,
                    profile.connection_name,
                    type(error).__qualname__,
                )
                reason = f"connecting it failed ({type(error).__name__})"
            self._start_reconnect(profile, reason)

    def _saved_settings(self, profile: GatewayProfile) -> object:
        return (
            self._builder.saved_settings(profile)
            if isinstance(self._builder, GatewayProfileSettingsPort)
            else None
        )

    def _profile_lock(self, platform: str, name: str) -> anyio.Lock:
        # One lock per connection for this runtime lifetime: a released one may
        # still have waiters, and every start, reconnect and stop passes it.
        return self._profile_locks.setdefault((platform, name), anyio.Lock())

    async def _connect_serialized(
        self, profile: GatewayProfile, *, attempts: int
    ) -> None:
        refusal = (
            self._builder.refusal(profile)
            if isinstance(self._builder, GatewayProfileRefusalPort)
            else None
        )
        if refusal is not None:
            # Only a person can change this, so it is stated on the account
            # and holds back neither the Host nor other accounts.
            await self._state_refused(profile, refusal)
            return
        self._refused.pop(profile.profile_id, None)
        credentials = (
            self._builder.credential_fingerprint(profile)
            if isinstance(self._builder, GatewayProfileCredentialPort)
            else None
        )
        running = self._live.get(profile.profile_id)
        if running is not None:
            if credentials is None or credentials == running.credentials:
                return
            # New credentials replace the receiver under this profile lock: the
            # old one is fully closed before the new one starts.
            logger.info(
                "[gateway-runtime] credentials changed; replacing receiver "
                "platform={!r} profile={!r}",
                profile.platform,
                profile.connection_name,
            )
            await self._close_live(running)
        if isinstance(
            self._builder, GatewayProfileEnablementPort
        ) and not self._builder.is_enabled(profile):
            logger.info(
                "[gateway-runtime] profile disabled by configuration; skip "
                "connect platform={!r} profile={!r}",
                profile.platform,
                profile.connection_name,
            )
            return
        task_group = self._require_task_group()
        generation_id = RuntimeGenerationId(uuid4().hex)
        lifecycle = _ProfileLifecycle()
        self._statuses[profile.profile_id] = lifecycle.status
        logger.info(
            "[gateway-runtime] profile start begin platform={!r} profile={!r} generation={!r}",
            profile.platform,
            profile.connection_name,
            generation_id,
        )
        adapter: IMAdapter | None = None
        live: _LiveAdapter | None = None
        try:
            expected_identity = (
                self._builder.expected_account_identity(profile)
                if isinstance(self._builder, GatewayProfileIdentityPort)
                else None
            )
            activity = IMInboundActivityRecorder()
            for attempt in range(1, attempts + 1):
                built = await with_secrets(partial(self._builder.build, profile))
                if isinstance(built, InboundActivityAdapter):
                    built.record_inbound_activity(activity)
                try:
                    adapter = await open_account(built)
                except Exception as error:
                    if attempt == attempts or not transient_connection_failure(error):
                        raise
                    await wait_for_provider_stop(SOURCE_RETRY_BACKOFF.delay(attempt))
                else:
                    break
            if adapter is None:
                raise RuntimeError("IM acquisition requires at least one attempt")
            actual_identity = (
                adapter.permission_identity
                if isinstance(adapter, IMAccountIdentityAdapter)
                else None
            )
            if expected_identity is not None and actual_identity != expected_identity:
                raise PermissionError(
                    "Authenticated IM adapter differs from its selected account identity"
                )
            lifecycle.ready()
            self._statuses[profile.profile_id] = lifecycle.status
            await self._report_ready_safely(
                profile=profile,
                generation_id=generation_id,
            )
            logger.info(
                "[gateway-runtime] transport ready platform={!r} profile={!r} generation={!r}",
                profile.platform,
                profile.connection_name,
                generation_id,
            )
            live = _LiveAdapter(
                profile=profile,
                adapter=adapter,
                cancel_scope=anyio.CancelScope(),
                started=anyio.Event(),
                finished=anyio.Event(),
                generation_id=generation_id,
                lifecycle=lifecycle,
                activity=activity,
                permission_identity=actual_identity,
                credentials=credentials,
            )
            self._live[profile.profile_id] = live
            if (pending := self._reconnects.get(profile.profile_id)) is not None:
                pending.wake_senders()
            task_group.start_soon(self._consume, live)
            await live.started.wait()
        except BaseException as error:
            with anyio.CancelScope(shield=True):
                if live is not None:
                    live.cancel_scope.cancel()
                    await live.finished.wait()
                    self._live.pop(profile.profile_id, None)
                if provider_stop_marked():
                    lifecycle.stop()
                    lifecycle.close()
                elif lifecycle.status in {
                    GatewayProfileRuntimeStatus.STARTING,
                    GatewayProfileRuntimeStatus.READY,
                }:
                    lifecycle.fail()
                self._statuses[profile.profile_id] = lifecycle.status
                try:
                    if adapter is not None:
                        await adapter.disconnect()
                except Exception as cleanup_error:
                    raise BaseExceptionGroup(
                        "IM adapter acquisition and cleanup failed",
                        [error, cleanup_error],
                    ) from None
                if lifecycle.status is GatewayProfileRuntimeStatus.CLOSED:
                    raise
                await self._report_failure_safely(
                    profile=profile,
                    generation_id=generation_id,
                    stage=GatewayProfileFailureStage.CONNECT,
                    error=(
                        error
                        if isinstance(error, Exception)
                        else RuntimeError("IM adapter acquisition was cancelled")
                    ),
                )
            raise

    async def _state_refused(self, profile: GatewayProfile, refusal: str) -> None:
        # Every visit of an open Context asks again; the same answer is known.
        if self._refused.get(profile.profile_id) == (profile, refusal):
            return
        running = self._live.get(profile.profile_id)
        if running is not None:
            await self._close_live(running)
        self._statuses[profile.profile_id] = GatewayProfileRuntimeStatus.FAILED
        self._refused[profile.profile_id] = (profile, refusal)
        logger.warning(
            "[gateway-runtime] profile may not connect "
            "platform={!r} profile={!r} cause={!r}",
            profile.platform,
            profile.connection_name,
            refusal,
        )
        await self._report_failure_safely(
            profile=profile,
            generation_id=RuntimeGenerationId(uuid4().hex),
            stage=GatewayProfileFailureStage.CONNECT,
            error=IMAccountCannotConnect(refusal),
        )

    async def disconnect(self, *, platform: str, name: str) -> JsonObject:
        async with self._profile_lock(platform, name):
            return await self._disconnect_serialized(platform=platform, name=name)

    async def _disconnect_serialized(self, *, platform: str, name: str) -> JsonObject:
        reconnecting = tuple(
            profile_id
            for profile_id, pending in self._reconnects.items()
            if pending.profile.platform == platform
            and pending.profile.connection_name == name
        )
        for profile_id in reconnecting:
            # A person's disconnect ends the background reconnect.
            self._disconnected[profile_id] = self._reconnects[profile_id].settings
            self._notices(self._reconnects[profile_id].profile).start_afresh()
            self._stop_reconnect(profile_id)
            if profile_id not in self._live:
                self._statuses.pop(profile_id, None)
        if reconnecting and self._single_live(platform=platform, name=name) is None:
            return {"platform": platform, "name": name, "status": "disconnected"}
        matches = tuple(
            live
            for live in self._live.values()
            if live.profile.platform == platform
            and live.profile.connection_name == name
        )
        if len(matches) != 1:
            raise ValueError(
                "IMAdapterRuntime.disconnect requires exactly one live adapter; "
                f"platform={platform!r} name={name!r} matches={len(matches)}"
            )
        live = matches[0]
        self._disconnected[live.profile.profile_id] = self._saved_settings(live.profile)
        self._notices(live.profile).start_afresh()
        await self._close_live(live)
        return {"platform": platform, "name": name, "status": "disconnected"}

    async def greet_setup_person(
        self, *, platform: str, name: str, person: str, text: str
    ) -> IMDirectConversation | None:
        live = self._single_live(platform=platform, name=name)
        if live is None or not isinstance(live.adapter, SetupPersonGreetingAdapter):
            return None
        return await live.adapter.greet_setup_person(person, text)

    def presence(
        self, awaiting_first_message: Callable[[GatewayProfile], bool]
    ) -> tuple[IMConnectionPresence, ...]:
        """Each live connection, and each refused one with the reason."""

        refused = tuple(
            IMConnectionPresence(
                platform=profile.platform,
                name=profile.connection_name,
                owner=profile.owner,
                identity=None,
                awaiting_first_message=False,
                activity=IMInboundActivity(),
                refusal=refusal,
            )
            for profile, refusal in self._refused.values()
        )
        return refused + tuple(
            IMConnectionPresence(
                platform=live.profile.platform,
                name=live.profile.connection_name,
                owner=live.profile.owner,
                identity=(
                    live.adapter.bot_identity()
                    if isinstance(live.adapter, BotIdentityAdapter)
                    else None
                ),
                awaiting_first_message=awaiting_first_message(live.profile),
                activity=live.activity.snapshot(),
            )
            for live in self._live.values()
        )

    def _single_live(self, *, platform: str, name: str) -> _LiveAdapter | None:
        matches = tuple(
            live
            for live in self._live.values()
            if live.profile.platform == platform
            and live.profile.connection_name == name
        )
        return matches[0] if len(matches) == 1 else None

    def bound_account_permission_identity(
        self, *, profile_id: GatewayProfileId, owner: IMProfileOwner
    ) -> IMAccountPermissionIdentity:
        live = self._live.get(profile_id)
        if (
            live is None
            or live.profile.owner != owner
            or live.permission_identity is None
        ):
            raise PermissionError(
                "The exact connected IM account identity is unavailable"
            )
        return live.permission_identity

    def _approval_notice(
        self,
        interaction: ApprovalInteraction,
        context_id: ContextId,
        request_message_id: str,
    ) -> str:
        return (
            f"{interaction.title}\n\n{interaction.body}\n\n"
            + approval_review_notice(
                approval_location(self._dashboard_base_url, context_id),
                request_message_id,
            )
            + "This carrier has no approval buttons. A chat reply does not grant authority."
        )

    def defer_delivery(
        self,
        profile_id: GatewayProfileId,
        context_id: ContextId,
        wake: Callable[[], None],
    ) -> bool:
        """Join the connection in progress without starting a provider attempt."""
        pending = self._reconnects.get(profile_id)
        if (
            pending is None
            or profile_id in self._missing_dependency
            or self._ready_adapter(profile_id) is not None
        ):
            return False
        pending.waiters[context_id] = wake
        return True

    def _ready_adapter(self, profile_id: GatewayProfileId) -> _LiveAdapter | None:
        live = self._live.get(profile_id)
        if (
            live is None
            or live.lifecycle.status is not GatewayProfileRuntimeStatus.READY
        ):
            return None
        return live

    async def send_delivery(
        self,
        request: IMSendRequest,
        *,
        context_id: ContextId,
        endpoint_id: str,
        profile_id: GatewayProfileId,
        profile_owner: IMProfileOwner,
        expected_account: MessagingAccountPermissionObject | None,
        interaction: Interaction | None,
        request_message_id: str,
        native_delivery: SendAttempt | None = None,
        authorize: IMDeliveryAuthorizer | None = None,
    ) -> IMSendResult:
        parsed = parse_endpoint_id(endpoint_id)
        if parsed is None or parsed.kind is not EndpointKind.IM:
            raise ValueError(
                "IMAdapterRuntime.send_delivery requires an IM EndpointId; "
                f"endpoint_id={endpoint_id!r}"
            )
        live = self._ready_adapter(profile_id)
        if (
            live is None
            or live.profile.owner != profile_owner
            or live.profile.platform != parsed.platform
            or live.profile.connection_name != parsed.connection
        ):
            raise ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                    detail="IM delivery profile is unavailable or does not match its captured owner and endpoint",
                    possibly_delivered=False,
                )
            )
        if expected_account is not None and (
            expected_account.owner != profile_owner
            or expected_account.platform != live.profile.platform
            or expected_account.profile_name != live.profile.connection_name
            or live.permission_identity is None
            or live.permission_identity.principal != expected_account.account_identity
            or live.permission_identity.service != expected_account.service_identity
        ):
            raise ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.AUTHENTICATION,
                    detail="Frozen IM delivery account or service does not match the connected adapter",
                    possibly_delivered=False,
                )
            )
        if parsed.session != request.chat_id:
            raise ValueError("IM delivery request differs from its frozen counterpart")
        if expected_account is not None:
            if authorize is None:
                raise ProviderDeliveryError(
                    ProviderDeliveryFailure(
                        category=DeliveryErrorCategory.AUTHENTICATION,
                        detail="Prepared IM delivery has no current Context authority",
                        possibly_delivered=False,
                    )
                )
            try:
                await authorize(
                    context_id,
                    expected_account,
                    request.setup_person or request.chat_id,
                    native_delivery,
                )
            except PermissionError as error:
                raise ProviderDeliveryError(
                    ProviderDeliveryFailure(
                        category=DeliveryErrorCategory.AUTHENTICATION,
                        detail=f"Prepared IM delivery authority refused: {error}",
                        possibly_delivered=False,
                    )
                ) from error
            # Current lineage acquisition may await. A replacement transport
            # cannot inherit the original adapter's authenticated identity.
            if self._ready_adapter(profile_id) is not live:
                raise ProviderDeliveryError(
                    ProviderDeliveryFailure(
                        category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                        detail="Prepared IM adapter changed before delivery",
                        possibly_delivered=False,
                    )
                )
        adapter = live.adapter
        if (
            self._dashboard_base_url
            and isinstance(adapter, InteractionRenderingAdapter)
            and isinstance(interaction, ApprovalInteraction)
            and interaction.approval_kind is ApprovalKind.APPROVAL
        ):
            interaction = interaction.model_copy(
                update={
                    "body": (
                        f"{interaction.body}\n\nReview this request on its Dashboard card: "
                        f"{approval_location(self._dashboard_base_url, context_id)}\nRequest: {request_message_id}"
                    )
                }
            )
        if request.setup_person:
            if not isinstance(adapter, SetupPersonGreetingAdapter):
                return IMSendResult(
                    status=IMSendStatus.UNSUPPORTED,
                    message_ref=IMMessageRef(chat_id=request.chat_id),
                    raw={},
                )
            opened = await adapter.greet_setup_person(
                request.setup_person,
                self._approval_notice(interaction, context_id, request_message_id)
                if isinstance(interaction, ApprovalInteraction)
                and interaction.approval_kind is ApprovalKind.APPROVAL
                else request.text,
                idempotency_key=request.idempotency_key,
            )
            if opened is None:
                return IMSendResult(
                    status=IMSendStatus.UNSUPPORTED,
                    message_ref=IMMessageRef(chat_id=request.chat_id),
                    raw={},
                )
            result = IMSendResult(
                status=IMSendStatus.SENT,
                message_ref=IMMessageRef(
                    chat_id=opened.chat_id, message_id=opened.message_id
                ),
                raw={},
            )
        elif interaction is None:
            result = await adapter.send(request)
        elif isinstance(adapter, InteractionRenderingAdapter):
            result = await adapter.send_interaction(
                request.chat_id,
                request_message_id,
                interaction,
            )
        elif (
            isinstance(interaction, ApprovalInteraction)
            and interaction.approval_kind is ApprovalKind.APPROVAL
        ):
            # A text-only carrier cannot collect an approval. Keep the canonical
            # Dashboard card answerable and deliver its exact facts and location.
            result = await adapter.send(
                request.model_copy(
                    update={
                        "text": self._approval_notice(
                            interaction, context_id, request_message_id
                        )
                    }
                )
            )
        else:
            return IMSendResult(
                status=IMSendStatus.UNSUPPORTED,
                message_ref=IMMessageRef(
                    platform=parsed.platform,
                    connection_name=parsed.connection,
                    chat_id=request.chat_id,
                ),
                raw={},
            )
        if self._ready_adapter(profile_id) is not live:
            raise ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                    detail="Prepared IM adapter ended during delivery",
                    possibly_delivered=True,
                )
            )
        return result

    def require_interaction_supported(
        self,
        *,
        endpoint_id: EndpointId,
        interaction: Interaction,
    ) -> None:
        parsed = parse_endpoint_id(endpoint_id)
        if parsed is None or parsed.kind is not EndpointKind.IM:
            raise ValueError(
                "IMAdapterRuntime.require_interaction_supported requires an IM "
                f"EndpointId; endpoint_id={endpoint_id!r}"
            )
        matches = tuple(
            live
            for live in self._live.values()
            if live.profile.platform == parsed.platform
            and live.profile.connection_name == parsed.connection
        )
        if len(matches) != 1:
            raise RuntimeError(
                "IMAdapterRuntime.require_interaction_supported requires exactly one "
                f"live adapter; endpoint_id={endpoint_id!r} matches={len(matches)}"
            )
        adapter = matches[0].adapter
        if not isinstance(adapter, InteractionRenderingAdapter):
            if (
                isinstance(interaction, ApprovalInteraction)
                and interaction.approval_kind is ApprovalKind.APPROVAL
            ):
                return
            raise ValueError(
                "IMAdapterRuntime.require_interaction_supported: adapter has no "
                f"interaction renderer; endpoint_id={endpoint_id!r}"
            )
        adapter.require_interaction_supported(interaction)

    async def aclose(self) -> None:
        self._closing = True
        for profile_id in tuple(self._reconnects):
            self._stop_reconnect(profile_id)
        live_adapters = tuple(self._live.values())
        for live in live_adapters:
            live.cancel_scope.cancel()
        for live in live_adapters:
            await self._close_live(live)

    def profile_status(
        self, profile_id: GatewayProfileId
    ) -> GatewayProfileRuntimeStatus | None:
        return self._statuses.get(profile_id)

    async def _consume(self, live: _LiveAdapter) -> None:
        try:
            with live.cancel_scope:
                await self._consume_in_scope(live)
        finally:
            live.finished.set()

    async def _consume_in_scope(self, live: _LiveAdapter) -> None:
        live.started.set()
        logger.info(
            "[gateway-runtime] consumer started platform={!r} profile={!r} "
            "generation={!r} task={!r}",
            live.profile.platform,
            live.profile.connection_name,
            live.generation_id,
            "IMAdapterRuntime._consume",
        )
        try:
            async for event in received_until_stop(live.adapter.events()):
                live.activity.received()
                try:
                    result = await self._ingress.ingest_provider_event(
                        live.profile,
                        event.model_copy(
                            update={"source_account_identity": live.permission_identity}
                        ),
                    )
                except InboundEventRefused as refusal:
                    # The event is inadmissible and the system is not
                    # failing: drop it, record why, keep the connection.
                    _record_refused_event(live, event, refusal)
                    live.activity.dropped(refusal.kind.value)
                    if isinstance(refusal, AnswerNotTaken):
                        self.tell_untaken_answer(live.profile, event.chat_id, refusal)
                    if isinstance(live.adapter, AcknowledgingIMAdapter):
                        await live.adapter.acknowledge(event)
                    continue
                except Exception as error:
                    await self._fail_live(
                        live,
                        stage=GatewayProfileFailureStage.INGRESS,
                        error=error,
                    )
                    return
                if result is None:
                    # Ingress refused it by policy and logged why.
                    live.activity.dropped(_REFUSED_BY_POLICY)
                elif result.route_count == 0 and not result.preserved:
                    live.activity.dropped(_NO_DESTINATION)
                if isinstance(live.adapter, AcknowledgingIMAdapter):
                    await live.adapter.acknowledge(event)
                if (
                    result is not None
                    and result.submitted_effect_count > 0
                    and isinstance(live.adapter, TypingCapableAdapter)
                ):
                    live.adapter.begin_typing(event.chat_id)
            if not live.cancel_scope.cancel_called and not provider_stop_marked():
                raise ConnectionError("The inbound chat stream ended unexpectedly")
        except Exception as error:
            logger.opt(exception=error).critical(
                "[gateway-runtime] consumer escaped platform={!r} profile={!r} "
                "generation={!r} task={!r} exception_type={!r}",
                live.profile.platform,
                live.profile.connection_name,
                live.generation_id,
                "IMAdapterRuntime._consume",
                type(error).__qualname__,
            )
            await self._fail_live(
                live,
                stage=GatewayProfileFailureStage.CONSUME,
                error=error,
            )

    def tell_untaken_answer(
        self, profile: GatewayProfile, chat_id: str, refusal: AnswerNotTaken
    ) -> None:
        """Answer in the chat a press that had no effect; nobody waits for it.

        Once for each card and answer: a chat reads what its members press.
        """

        live = self._live.get(profile.profile_id)
        if live is None or self._task_group is None:
            logger.warning(
                "[gateway-runtime] a refused answer was not told; no live "
                "connection platform={!r} profile={!r}",
                profile.platform,
                profile.connection_name,
            )
            return
        notice = _UntakenNotice(
            profile.profile_id, chat_id, refusal.request_reference, refusal.told
        )
        if notice in self._told_untaken:
            return
        self._told_untaken[notice] = None
        if len(self._told_untaken) > _TOLD_UNTAKEN_KEPT:
            del self._told_untaken[next(iter(self._told_untaken))]
        self._task_group.start_soon(self._tell, live, notice)

    async def _tell(self, live: _LiveAdapter, notice: _UntakenNotice) -> None:
        told = notice.told
        if self._dashboard_base_url:
            told += (
                " Open requests are on your Dashboard: "
                f"{self._dashboard_base_url}/dashboard/ui"
            )
        try:
            await live.adapter.send(IMSendRequest(chat_id=notice.chat_id, text=told))
        except Exception as error:
            # The next press may tell it.
            self._told_untaken.pop(notice, None)
            logger.warning(
                "[gateway-runtime] a refused answer was not told platform={!r} "
                "profile={!r} exception_type={!r}",
                live.profile.platform,
                live.profile.connection_name,
                type(error).__qualname__,
            )

    async def _fail_live(
        self,
        live: _LiveAdapter,
        *,
        stage: GatewayProfileFailureStage,
        error: Exception,
    ) -> None:
        live.lifecycle.fail()
        self._statuses[live.profile.profile_id] = live.lifecycle.status
        try:
            await live.adapter.disconnect()
        except Exception as disconnect_error:
            logger.opt(exception=disconnect_error).critical(
                "[gateway-runtime] failed profile disconnect escaped "
                "platform={!r} profile={!r} generation={!r} exception_type={!r}",
                live.profile.platform,
                live.profile.connection_name,
                live.generation_id,
                type(disconnect_error).__qualname__,
            )
        self._live.pop(live.profile.profile_id, None)
        await self._report_failure_safely(
            profile=live.profile,
            generation_id=live.generation_id,
            stage=stage,
            error=error,
        )
        # The reason is composed, never the provider error's text: a
        # provider URL can carry the connection's credential.
        what = (
            "its inbound stream failed"
            if stage is GatewayProfileFailureStage.CONSUME
            else "accepting an inbound message failed"
        )
        self._start_reconnect(live.profile, f"{what} ({type(error).__name__})")

    def _start_reconnect(self, profile: GatewayProfile, reason: str) -> None:
        if self._closing or self._task_group is None:
            return
        self._stop_reconnect(profile.profile_id)
        pending = _Reconnect(
            profile=profile,
            settings=self._saved_settings(profile),
            cancel_scope=anyio.CancelScope(),
        )
        self._reconnects[profile.profile_id] = pending
        self._task_group.start_soon(self._reconnect, pending, reason)

    def _stop_reconnect(self, profile_id: GatewayProfileId) -> None:
        pending = self._reconnects.pop(profile_id, None)
        if pending is not None:
            pending.cancel_scope.cancel()
            pending.wake_senders()

    async def _reconnect(self, pending: _Reconnect, reason: str) -> None:
        """Reconnect a failed connection with the shared backoff, telling its Contexts.

        The routed Contexts are told once that the connection is unavailable, if
        that lasts, and once that it is restored when a reconnect becomes ready
        (`SourceNotices`). An explicit connect or
        disconnect, a disabled profile, `aclose` or the Host's stop ends it. One
        whose Plugin lacks packages is only told of: the next Host connects it.
        """

        profile = pending.profile
        try:
            with pending.cancel_scope, ends_with_provider_stop():
                notices = self._notices(profile)
                while profile.profile_id not in self._live:
                    delay = await notices.failed(reason)
                    await anyio.sleep(delay)
                    if profile.profile_id in self._missing_dependency:
                        continue
                    try:
                        async with self._profile_lock(
                            profile.platform, profile.connection_name
                        ):
                            await self._connect_serialized(profile, attempts=1)
                    except HostIsStopping:
                        return
                    except Exception as error:
                        logger.warning(
                            "[gateway-runtime] background reconnect failed "
                            "platform={!r} profile={!r} attempt={} exception_type={!r}",
                            profile.platform,
                            profile.connection_name,
                            notices.retries.failures,
                            type(error).__qualname__,
                        )
                        continue
                    if profile.profile_id not in self._live:
                        # Its configuration was disabled, or the new connection
                        # failed too and has a reconnect of its own.
                        return
                await notices.restored()
        finally:
            if self._reconnects.get(profile.profile_id) is pending:
                del self._reconnects[profile.profile_id]
                pending.wake_senders()

    def _notices(self, profile: GatewayProfile) -> SourceNotices:
        notices = self._source_notices.get(profile.profile_id)
        if notices is None:
            port = self._source_failures
            notices = SourceNotices(None if port is None else port.source(profile))
            self._source_notices[profile.profile_id] = notices
        return notices

    async def _close_live(self, live: _LiveAdapter) -> None:
        live.cancel_scope.cancel()
        await live.finished.wait()
        if live.lifecycle.status is GatewayProfileRuntimeStatus.CLOSED:
            return
        live.lifecycle.stop()
        self._statuses[live.profile.profile_id] = live.lifecycle.status
        await live.adapter.disconnect()
        live.lifecycle.close()
        self._statuses[live.profile.profile_id] = live.lifecycle.status
        self._live.pop(live.profile.profile_id, None)
        await self._report_stopped_safely(
            profile=live.profile,
            generation_id=live.generation_id,
        )

    async def _report_failure_safely(
        self,
        *,
        profile: GatewayProfile,
        generation_id: RuntimeGenerationId,
        stage: GatewayProfileFailureStage,
        error: Exception,
    ) -> None:
        reporter = self._failure_reporter
        if reporter is None:
            return
        failure = GatewayProfileRuntimeFailure(
            profile_id=profile.profile_id,
            platform=profile.platform,
            connection_name=profile.connection_name,
            generation_id=generation_id,
            stage=stage,
            kind=(
                GatewayProfileFailureKind.MISSING_DEPENDENCY
                if isinstance(error, IMAccountLacksDependencies)
                else GatewayProfileFailureKind.OTHER
            ),
            error_type=type(error).__qualname__,
            error_message=sanitize_diagnostic_text(str(error)),
        )
        try:
            await reporter.report(failure)
        except Exception as reporter_error:
            logger.opt(exception=reporter_error).critical(
                "[gateway-runtime] failure fact commit failed "
                "platform={!r} profile={!r} generation={!r} stage={!r} "
                "exception_type={!r}",
                profile.platform,
                profile.connection_name,
                generation_id,
                stage,
                type(reporter_error).__qualname__,
            )

    async def _report_stopped_safely(
        self,
        *,
        profile: GatewayProfile,
        generation_id: RuntimeGenerationId,
    ) -> None:
        reporter = self._failure_reporter
        # The next Host states what ended with this one: a stopping Instance
        # takes no new Command, and a killed one never could.
        if reporter is None or provider_stop_marked():
            return
        stopped = GatewayProfileRuntimeStopped(
            profile_id=profile.profile_id,
            platform=profile.platform,
            connection_name=profile.connection_name,
            generation_id=generation_id,
        )
        try:
            await reporter.stopped(stopped)
        except Exception as reporter_error:
            logger.opt(exception=reporter_error).critical(
                "[gateway-runtime] stop fact commit failed "
                "platform={!r} profile={!r} generation={!r} exception_type={!r}",
                profile.platform,
                profile.connection_name,
                generation_id,
                type(reporter_error).__qualname__,
            )

    async def _report_ready_safely(
        self,
        *,
        profile: GatewayProfile,
        generation_id: RuntimeGenerationId,
    ) -> None:
        reporter = self._failure_reporter
        if reporter is None:
            return
        ready = GatewayProfileRuntimeReady(
            profile_id=profile.profile_id,
            platform=profile.platform,
            connection_name=profile.connection_name,
            generation_id=generation_id,
        )
        try:
            await reporter.ready(ready)
        except Exception as reporter_error:
            logger.opt(exception=reporter_error).critical(
                "[gateway-runtime] readiness fact commit failed "
                "platform={!r} profile={!r} generation={!r} exception_type={!r}",
                profile.platform,
                profile.connection_name,
                generation_id,
                type(reporter_error).__qualname__,
            )

    def _require_task_group(self) -> TaskGroup:
        if self._task_group is not None:
            return self._task_group
        raise RuntimeError("IMAdapterRuntime must be entered before connect")


# Why the runtime discarded an inbound event it consumed, beside the
# InboundEventRefusalKind values a refused event records.
_REFUSED_BY_POLICY = "refused_by_policy"
_NO_DESTINATION = "no_destination"


def _record_refused_event(
    live: _LiveAdapter,
    event: IMEvent,
    refusal: InboundEventRefused,
) -> None:
    """State one refused inbound event in the operator log.

    The record is bound with the refusal kind so a reader selects refusals by
    that field instead of by the sentence.
    """

    logger.bind(inbound_event_refusal=refusal.kind.value).warning(
        "[gateway-runtime] inbound event refused and dropped; the connection "
        "stays up kind={!r} platform={!r} profile={!r} generation={!r} "
        "chat={!r} provider_key={!r} request={!r} detail={!r}",
        refusal.kind.value,
        live.profile.platform,
        live.profile.connection_name,
        live.generation_id,
        event.chat_id,
        event.provider_key,
        refusal.request_reference,
        sanitize_diagnostic_text(refusal.detail),
    )


@dataclass
class RuntimeGatewaySessionProjection(GatewaySessionLifecyclePort):
    """Volatile session/readiness projection owned by one scoped runtime."""

    profiles_by_id: dict[GatewayProfileId, GatewayProfile] = field(default_factory=dict)
    sessions_by_id: dict[GatewaySessionId, GatewaySession] = field(default_factory=dict)
    runtime: IMAdapterRuntime | None = None

    def profiles(self) -> tuple[GatewayProfile, ...]:
        return tuple(self.profiles_by_id.values())

    def profile_runtime(self, profile_id: GatewayProfileId) -> JsonObject:
        if profile_id not in self.profiles_by_id:
            raise ValueError(
                "RuntimeGatewaySessionProjection.profile_runtime requires a local "
                f"profile; profile_id={profile_id!r}"
            )
        runtime = self.runtime
        if runtime is None:
            raise RuntimeError("RuntimeGatewaySessionProjection runtime is not bound")
        return runtime.profile_runtime(profile_id)

    def sessions(
        self,
        *,
        platform: str | None = None,
        connection_name: str | None = None,
    ) -> tuple[GatewaySession, ...]:
        return tuple(
            session
            for session in self.sessions_by_id.values()
            if (platform is None or session.platform == platform)
            and (connection_name is None or session.connection_name == connection_name)
        )

    async def register_profile(
        self,
        profile: GatewayProfile,
        *,
        operation_id: OperationId,
    ) -> None:
        del operation_id
        existing = self.profiles_by_id.get(profile.profile_id)
        if existing is not None and existing != profile:
            raise ValueError(
                "RuntimeGatewaySessionProjection profile identity conflicts; "
                f"profile_id={profile.profile_id!r}"
            )
        self.profiles_by_id[profile.profile_id] = profile

    async def register(
        self,
        session: GatewaySession,
        *,
        operation_id: OperationId,
    ) -> None:
        del operation_id
        existing = self.sessions_by_id.get(session.session_id)
        if existing is not None and (
            existing.profile_id != session.profile_id
            or existing.platform != session.platform
            or existing.connection_name != session.connection_name
        ):
            raise ValueError(
                "RuntimeGatewaySessionProjection session identity conflicts; "
                f"session_id={session.session_id!r}"
            )
        self.sessions_by_id[session.session_id] = session

    async def remove(
        self,
        session_id: GatewaySessionId,
        *,
        operation_id: OperationId,
    ) -> None:
        del operation_id
        self.sessions_by_id.pop(session_id, None)


@dataclass(frozen=True)
class _ScopedIMRuntimeHolder:
    owner: IMProfileOwner
    sessions: RuntimeGatewaySessionProjection
    transport: IMAdapterRuntime
    registry: PluginRegistry


@dataclass(frozen=True)
class EffectiveIMProfileOwner:
    platform: str
    name: str
    owner: IMProfileOwner


def _selected_profile_owner(
    selection: tuple[EffectiveIMProfileOwner, ...], platform: str, name: str
) -> IMProfileOwner | None:
    matches = tuple(
        item.owner
        for item in selection
        if item.platform == platform and item.name == name
    )
    if len(matches) > 1:
        raise ValueError("An effective IM profile has multiple declaration owners")
    return None if not matches else matches[0]


type _ScopedSupervisor = ScopedIMRuntimeSupervisor


@dataclass(frozen=True)
class EffectiveGatewaySessionProjection(GatewaySessionLifecyclePort):
    supervisor: _ScopedSupervisor
    context_id: ContextId
    run_id: RunId | None
    selection: tuple[EffectiveIMProfileOwner, ...]

    def profiles(self) -> tuple[GatewayProfile, ...]:
        return tuple(profile for profile, _sessions in self.supervisor._effective(self))

    def profile_runtime(self, profile_id: GatewayProfileId) -> JsonObject:
        matches = tuple(
            sessions
            for profile, sessions in self.supervisor._effective(self)
            if profile.profile_id == profile_id
        )
        if len(matches) != 1:
            raise ValueError(
                "EffectiveGatewaySessionProjection requires one effective runtime; "
                f"context_id={self.context_id!r} run_id={self.run_id!r} "
                f"profile_id={profile_id!r} matches={len(matches)}"
            )
        return matches[0].profile_runtime(profile_id)

    def sessions(
        self,
        *,
        platform: str | None = None,
        connection_name: str | None = None,
    ) -> tuple[GatewaySession, ...]:
        # One owner's lifecycle holds the sessions of all its profiles, so each
        # effective profile contributes only the sessions it owns.
        effective = self.supervisor._effective(self)
        visible = tuple(
            session
            for profile, sessions in effective
            for session in sessions.sessions(
                platform=platform,
                connection_name=connection_name,
            )
            if session.profile_id == profile.profile_id
        )
        known = {item.session_id for item in visible}
        recovered = []
        for record in self.supervisor._discovery_records():
            if record.packet_resource_id is None:
                continue
            header = record.header
            profile = next(
                (
                    profile
                    for profile, _ in effective
                    if profile.profile_id == header.profile_id
                ),
                None,
            )
            if (
                profile is None
                or (platform is not None and profile.platform != platform)
                or (
                    connection_name is not None
                    and profile.connection_name != connection_name
                )
            ):
                continue
            identity = self.supervisor.bound_account_permission_identity(
                profile_id=profile.profile_id, owner=profile.owner
            )
            if (identity.principal, identity.service) != (
                header.account.account_identity,
                header.account.service_identity,
            ):
                continue
            session_id = GatewaySessionId(
                str(
                    im_session_endpoint_id(
                        profile.platform, profile.connection_name, header.chat_id
                    )
                )
            )
            if session_id in known:
                continue
            recovered.append(
                GatewaySession(
                    session_id=session_id,
                    profile_id=profile.profile_id,
                    platform=profile.platform,
                    connection_name=profile.connection_name,
                )
            )
            known.add(session_id)
        return (*visible, *recovered)

    async def register_profile(
        self,
        profile: GatewayProfile,
        *,
        operation_id: OperationId,
    ) -> None:
        owner = self.supervisor._effective_owner(
            selection=self.selection,
            platform=profile.platform,
            name=profile.connection_name,
        )
        if owner is None:
            raise ValueError(
                "EffectiveGatewaySessionProjection cannot register an unconfigured "
                f"profile; platform={profile.platform!r} name={profile.connection_name!r}"
            )
        sessions = self.supervisor._sessions_for_owner(owner)
        await sessions.register_profile(profile, operation_id=operation_id)

    async def register(
        self,
        session: GatewaySession,
        *,
        operation_id: OperationId,
    ) -> None:
        owner = self.supervisor._effective_owner(
            selection=self.selection,
            platform=session.platform,
            name=session.connection_name,
        )
        if owner is None:
            raise ValueError(
                "EffectiveGatewaySessionProjection cannot register a session for "
                f"an unconfigured profile; session_id={session.session_id!r}"
            )
        await self.supervisor._sessions_for_owner(owner).register(
            session,
            operation_id=operation_id,
        )

    async def remove(
        self,
        session_id: GatewaySessionId,
        *,
        operation_id: OperationId,
    ) -> None:
        matches = tuple(
            sessions
            for profile, sessions in self.supervisor._effective(self)
            if any(
                item.session_id == session_id and item.profile_id == profile.profile_id
                for item in sessions.sessions()
            )
        )
        if len(matches) > 1:
            raise ValueError(
                "EffectiveGatewaySessionProjection session identity is ambiguous; "
                f"session_id={session_id!r} matches={len(matches)}"
            )
        if matches:
            await matches[0].remove(session_id, operation_id=operation_id)


@dataclass(frozen=True)
class EffectiveIMOperationPort(IMOperationPort):
    """Task-bound IM operations over the same effective owner projection."""

    supervisor: _ScopedSupervisor
    setup_operations: IMOperationPort
    context_id: ContextId
    run_id: RunId | None
    selection: tuple[EffectiveIMProfileOwner, ...]

    def bound_account_permission_identity(
        self, *, profile_id: GatewayProfileId, owner: IMProfileOwner
    ) -> IMAccountPermissionIdentity:
        return self.supervisor.bound_account_permission_identity(
            profile_id=profile_id, owner=owner
        )

    def account_permission_identity(
        self,
        *,
        platform: str,
        profile: IMPluginProfileConfig,
        secrets: Mapping[str, str],
    ) -> IMAccountPermissionIdentity:
        return self.setup_operations.account_permission_identity(
            platform=platform, profile=profile, secrets=secrets
        )

    def require_interaction_supported(
        self,
        *,
        endpoint_id: EndpointId,
        interaction: Interaction,
    ) -> None:
        parsed = parse_endpoint_id(endpoint_id)
        if parsed is None or parsed.kind is not EndpointKind.IM:
            raise ValueError(
                "EffectiveIMOperationPort requires an IM endpoint; "
                f"endpoint_id={endpoint_id!r}"
            )
        transport = self.supervisor._effective_transport(
            context_id=self.context_id,
            run_id=self.run_id,
            selection=self.selection,
            platform=parsed.platform,
            name=parsed.connection,
        )
        transport.require_interaction_supported(
            endpoint_id=endpoint_id,
            interaction=interaction,
        )

    async def disconnect(self, *, platform: str, name: str) -> JsonObject:
        return await self.supervisor._effective_transport(
            context_id=self.context_id,
            run_id=self.run_id,
            selection=self.selection,
            platform=platform,
            name=name,
        ).disconnect(platform=platform, name=name)

    async def greet_setup_person(
        self, *, platform: str, name: str, person: str, text: str
    ) -> IMDirectConversation | None:
        return await self.supervisor._effective_transport(
            context_id=self.context_id,
            run_id=self.run_id,
            selection=self.selection,
            platform=platform,
            name=name,
        ).greet_setup_person(platform=platform, name=name, person=person, text=text)

    async def reserve_setup_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus:
        return await self.setup_operations.reserve_setup_session(
            request,
            owner_private_root=owner_private_root,
        )

    async def start_setup_session(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus:
        return await self.setup_operations.start_setup_session(
            session_id,
            lifecycle_operation_id,
            owner_private_root=owner_private_root,
        )

    async def reserve_setup_refresh(
        self,
        session_id: str,
        owner: IMProfileOwner,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus:
        return await self.setup_operations.reserve_setup_refresh(
            session_id,
            owner,
            owner_private_root=owner_private_root,
        )

    async def start_setup_refresh(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
        *,
        owner_private_root: str | None,
    ) -> IMSetupSessionStatus:
        return await self.setup_operations.start_setup_refresh(
            session_id,
            lifecycle_operation_id,
            owner_private_root=owner_private_root,
        )

    def watch_setup_session(
        self, session_id: str
    ) -> AsyncIterator[IMSetupSessionStatus]:
        return self.setup_operations.watch_setup_session(session_id)

    def cancel_setup_session(self, session_id: str) -> IMSetupSessionStatus:
        return self.setup_operations.cancel_setup_session(session_id)

    async def cancel_setup_session_and_wait(
        self, session_id: str
    ) -> IMSetupSessionStatus:
        """Stop the provider worker and wait until that worker has left.

        The synchronous cancel only requests the stop. Waiting is what lets
        a startup that still holds the owner lock release it before the Host
        closes that owner.
        """

        return await self.setup_operations.cancel_setup_session_and_wait(session_id)

    def get_setup_session(self, session_id: str) -> IMSetupSessionStatus:
        return self.setup_operations.get_setup_session(session_id)

    def get_setup_session_owner(self, session_id: str) -> IMProfileOwner:
        return self.setup_operations.get_setup_session_owner(session_id)


class ScopedIMRuntimeSupervisor:
    """Own Context adapters under one Host-bracketed structured task group."""

    def __init__(
        self,
        *,
        registry: PluginRegistry,
        registry_factory: Callable[[IMProfileOwner], Awaitable[PluginRegistry]],
        ingress_queues: IngressQueuesConfig,
        public_base_url: str,
        instance_activator: ScopedProfileActivator,
        instance_transport: IMAdapterRuntime,
        instance_sessions: GatewaySessionLifecyclePort,
        config_factory: Callable[[IMProfileOwner], Awaitable[IMAdapterConfigPort]],
        ingress_factory: Callable[
            [IMProfileOwner, GatewaySessionLifecyclePort], IMIngressPort
        ],
        replay_configs: Callable[
            [ContextId],
            Awaitable[tuple[tuple[IMProfileOwner, PluginName, object], ...]],
        ],
        effective_profiles: Callable[
            [ContextId, RunId | None], Awaitable[tuple[EffectiveIMProfileOwner, ...]]
        ],
        delivery_authorizer: IMDeliveryAuthorizer,
        discovery_records: Callable[[], tuple[IMDiscoveryRecord, ...]],
        context_is_open: Callable[[ContextId], bool],
        wake_context: Callable[[ContextId], None],
    ) -> None:
        self._registry = registry
        self._context_is_open = context_is_open
        self._wake_context = wake_context
        self._registry_factory = registry_factory
        self._ingress_queues = ingress_queues
        self._public_base_url = public_base_url
        self._instance_activator = instance_activator
        self._instance_transport = instance_transport
        self._instance_sessions = instance_sessions
        self._config_factory = config_factory
        self._ingress_factory = ingress_factory
        self._replay_configs = replay_configs
        self._effective_profiles = effective_profiles
        self._delivery_authorizer = delivery_authorizer
        self._discovery_records = discovery_records
        self._holders: dict[tuple[OwnerScopeKind, str], _ScopedIMRuntimeHolder] = {}
        self._owner_locks: dict[tuple[OwnerScopeKind, str], anyio.Lock] = {}
        self._task_group_manager = anyio.create_task_group()
        self._task_group: TaskGroup | None = None
        self._closed = False

    async def __aenter__(self) -> Self:
        if self._task_group is not None or self._closed:
            raise RuntimeError(
                "ScopedIMRuntimeSupervisor.__aenter__: manager already entered or closed"
            )
        self._task_group = await self._task_group_manager.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        task_group = self._task_group
        if task_group is None:
            return
        try:
            with anyio.CancelScope(shield=True):
                self._closed = True
                await self.aclose()
        finally:
            self._task_group = None
            await self._task_group_manager.__aexit__(exc_type, exc_value, traceback)

    async def aclose(self) -> None:
        failures: list[Exception] = []
        for key in tuple(self._owner_locks):
            try:
                await self._release_owner(key)
            except Exception as error:
                failures.append(error)
        if failures:
            raise ExceptionGroup("Scoped IM runtime holder cleanup failed", failures)

    async def _release_owner(self, key: tuple[OwnerScopeKind, str]) -> None:
        async with self._owner_lock(key):
            holder = self._holders.get(key)
            if holder is not None:
                await holder.transport.aclose()
                del self._holders[key]

    async def activate(
        self,
        profile: GatewayProfile,
        *,
        owner: IMProfileOwner,
        operation_id: OperationId,
        restoring: bool = False,
    ) -> None:
        """Register and start one account.

        A person's start reports its failure to the caller. `restoring` starts
        a saved account with its Context, which goes on without it.
        """

        if profile.owner != owner:
            raise ValueError("IM activation requires the exact committed profile owner")
        if owner.scope is OwnerScopeKind.INSTANCE:
            if restoring:
                await self._instance_sessions.register_profile(
                    profile, operation_id=operation_id
                )
                await self._instance_transport.restore(profile)
                return
            await self._instance_activator.activate(
                profile,
                owner=owner,
                operation_id=operation_id,
            )
            return
        try:
            async with self._owner_lock(_runtime_owner_key(owner)):
                await self._instance_sessions.register_profile(
                    profile, operation_id=operation_id
                )
                holder = await self._holder(owner)
                await holder.sessions.register_profile(
                    profile, operation_id=operation_id
                )
                if restoring:
                    await holder.transport.restore(profile)
                else:
                    await holder.transport.connect(profile)
        except Exception as error:
            # A closing Context retires the bindings and runtime this start
            # reads; whichever of those it hit first, the close is the cause.
            if not self._context_is_open(ContextId(owner.owner_id)):
                raise GatewayProfileActivationCancelled(
                    "IM activation ended because its owner Context is closing"
                ) from error
            raise

    def _owner_lock(self, key: tuple[OwnerScopeKind, str]) -> anyio.Lock:
        # Keep the lock for this Host lifetime: a released owner may have waiters.
        return self._owner_locks.setdefault(key, anyio.Lock())

    async def open(
        self,
        *,
        context_id: ContextId,
        state: object,
    ) -> None:
        del state
        for owner, plugin_name, values in await self._replay_configs(context_id):
            await self._reconcile_config(
                owner=owner,
                plugin_name=plugin_name,
                values=values,
            )

    def presence(self) -> tuple[IMConnectionPresence, ...]:
        """Every live connection, Instance and Context owned."""

        def awaiting(
            sessions: GatewaySessionLifecyclePort,
        ) -> Callable[[GatewayProfile], bool]:
            return lambda profile: not sessions.sessions(
                platform=profile.platform, connection_name=profile.connection_name
            )

        return (
            *self._instance_transport.presence(awaiting(self._instance_sessions)),
            *(
                row
                for holder in tuple(self._holders.values())
                for row in holder.transport.presence(awaiting(holder.sessions))
            ),
        )

    async def release(self, context_id: ContextId) -> None:
        key = (OwnerScopeKind.CONTEXT, str(context_id))
        if key in self._owner_locks:
            await self._release_owner(key)

    def sessions_for(self, owner: IMProfileOwner) -> GatewaySessionLifecyclePort:
        holder = self._holders.get(_runtime_owner_key(owner))
        if holder is None:
            raise ValueError(
                "ScopedIMRuntimeSupervisor has no live owner runtime; "
                f"owner={owner.model_dump(mode='json')!r}"
            )
        return holder.sessions

    async def effective_sessions(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
    ) -> GatewaySessionLifecyclePort:
        return EffectiveGatewaySessionProjection(
            supervisor=self,
            context_id=context_id,
            run_id=run_id,
            selection=await self._effective_profiles(context_id, run_id),
        )

    async def effective_operations(
        self,
        *,
        setup_operations: IMOperationPort,
        context_id: ContextId,
        run_id: RunId | None,
    ) -> IMOperationPort:
        return EffectiveIMOperationPort(
            supervisor=self,
            setup_operations=setup_operations,
            context_id=context_id,
            run_id=run_id,
            selection=await self._effective_profiles(context_id, run_id),
        )

    def bound_account_permission_identity(
        self, *, profile_id: GatewayProfileId, owner: IMProfileOwner
    ) -> IMAccountPermissionIdentity:
        transport = (
            self._instance_transport
            if owner.scope is OwnerScopeKind.INSTANCE
            else self._holder_for_owner(owner).transport
        )
        return transport.bound_account_permission_identity(
            profile_id=profile_id, owner=owner
        )

    def defer_delivery(
        self, context_id: ContextId, profile_id: GatewayProfileId, owner: IMProfileOwner
    ) -> bool:
        transport = self._delivery_transport(owner)
        return transport is not None and transport.defer_delivery(
            profile_id, context_id, partial(self._wake_context, context_id)
        )

    def _delivery_transport(self, owner: IMProfileOwner) -> IMAdapterRuntime | None:
        if owner.scope is OwnerScopeKind.INSTANCE:
            return self._instance_transport
        holder = self._holders.get(_runtime_owner_key(owner))
        return None if holder is None else holder.transport

    async def send_delivery(
        self,
        request: IMSendRequest,
        *,
        context_id: ContextId,
        endpoint_id: str,
        profile_id: GatewayProfileId,
        profile_owner: IMProfileOwner,
        expected_account: MessagingAccountPermissionObject | None,
        interaction: Interaction | None,
        request_message_id: str,
        native_delivery: SendAttempt | None = None,
    ) -> IMSendResult:
        parsed = parse_endpoint_id(endpoint_id)
        if parsed is None or parsed.kind is not EndpointKind.IM:
            raise ValueError(
                "ScopedIMRuntimeSupervisor.send_delivery requires an IM endpoint; "
                f"endpoint_id={endpoint_id!r}"
            )
        transport = self._delivery_transport(profile_owner)
        if transport is None:
            raise ProviderDeliveryError(
                ProviderDeliveryFailure(
                    category=DeliveryErrorCategory.TRANSPORT_UNAVAILABLE,
                    detail="The IM profile owner has no live transport",
                    possibly_delivered=False,
                )
            )
        return await transport.send_delivery(
            request,
            context_id=context_id,
            endpoint_id=endpoint_id,
            profile_id=profile_id,
            profile_owner=profile_owner,
            expected_account=expected_account,
            interaction=interaction,
            request_message_id=request_message_id,
            native_delivery=native_delivery,
            authorize=self._delivery_authorizer,
        )

    def tell_untaken_answer(
        self, profile: GatewayProfile, chat_id: str, refusal: AnswerNotTaken
    ) -> None:
        """Answer in the chat a press that had no effect, by its own connection."""

        if profile.owner.scope is OwnerScopeKind.INSTANCE:
            self._instance_transport.tell_untaken_answer(profile, chat_id, refusal)
            return
        holder = self._holders.get(_runtime_owner_key(profile.owner))
        if holder is not None:
            holder.transport.tell_untaken_answer(profile, chat_id, refusal)

    def _effective(
        self,
        projection: EffectiveGatewaySessionProjection,
    ) -> tuple[tuple[GatewayProfile, GatewaySessionLifecyclePort], ...]:
        sources: list[tuple[GatewayProfile, GatewaySessionLifecyclePort]] = []
        lifecycles = (
            self._instance_sessions,
            *(holder.sessions for holder in self._holders.values()),
        )
        for sessions in lifecycles:
            for profile in sessions.profiles():
                if profile.retired:
                    continue
                owner = self._effective_owner(
                    selection=projection.selection,
                    platform=profile.platform,
                    name=profile.connection_name,
                )
                if owner is None:
                    continue
                effective_sessions = self._optional_sessions_for_owner(owner)
                if effective_sessions is not None and sessions is effective_sessions:
                    sources.append((profile, sessions))
        return tuple(sources)

    def _effective_owner(
        self,
        *,
        selection: tuple[EffectiveIMProfileOwner, ...],
        platform: str,
        name: str,
    ) -> IMProfileOwner | None:
        return _selected_profile_owner(selection, platform, name)

    def _sessions_for_owner(
        self,
        owner: IMProfileOwner,
    ) -> GatewaySessionLifecyclePort:
        if owner.scope is OwnerScopeKind.INSTANCE:
            return self._instance_sessions
        return self.sessions_for(owner)

    def _effective_transport(
        self,
        *,
        context_id: ContextId,
        run_id: RunId | None,
        platform: str,
        name: str,
        selection: tuple[EffectiveIMProfileOwner, ...],
    ) -> IMTransportControlPort:
        owner = self._effective_owner(
            selection=selection,
            platform=platform,
            name=name,
        )
        if owner is None:
            raise ValueError(
                "ScopedIMRuntimeSupervisor has no effective profile; "
                f"context_id={context_id!r} run_id={run_id!r} "
                f"platform={platform!r} name={name!r}"
            )
        if owner.scope is OwnerScopeKind.INSTANCE:
            return self._instance_transport
        return self._holder_for_owner(owner).transport

    def _holder_for_owner(self, owner: IMProfileOwner) -> _ScopedIMRuntimeHolder:
        holder = self._holders.get(_runtime_owner_key(owner))
        if holder is None:
            raise ValueError(
                "ScopedIMRuntimeSupervisor has no live owner transport; "
                f"owner={owner.model_dump(mode='json')!r}"
            )
        return holder

    def _optional_sessions_for_owner(
        self,
        owner: IMProfileOwner,
    ) -> GatewaySessionLifecyclePort | None:
        if owner.scope is OwnerScopeKind.INSTANCE:
            return self._instance_sessions
        holder = self._holders.get(_runtime_owner_key(owner))
        return None if holder is None else holder.sessions

    def delivery_policy(
        self, provider: str, *, profile: GatewayProfile | None
    ) -> DeliveryPolicy:
        """Use the exact profile's active transport provider registration."""
        if profile is None:
            if provider != "dashboard":
                raise ValueError("A non-Dashboard delivery requires its exact profile")
            return self._registry.resolve_delivery_policy(provider)
        if profile.retired or profile.platform != provider:
            raise ValueError("Delivery profile is retired or names another provider")
        if profile.owner.scope is OwnerScopeKind.INSTANCE:
            if profile not in self._instance_sessions.profiles():
                raise ValueError(
                    "Delivery profile is not an admitted Instance transport"
                )
            return self._registry.resolve_delivery_policy(provider)
        holder = self._holders.get(_runtime_owner_key(profile.owner))
        if holder is None or profile not in holder.sessions.profiles():
            raise ValueError("Delivery profile has no active Context transport")
        return holder.registry.resolve_delivery_policy(provider)

    async def _holder(self, owner: IMProfileOwner) -> _ScopedIMRuntimeHolder:
        task_group = self._require_task_group("create owner runtime")
        owner_key = _runtime_owner_key(owner)
        existing = self._holders.get(owner_key)
        if existing is not None:
            config = await self._config_factory(owner)
            existing.transport.replace_builder_for_future_connections(
                RestoredIMAdapterBuilder(
                    registry=existing.registry,
                    config=config,
                    ingress_queues=self._ingress_queues,
                    public_base_url=self._public_base_url,
                )
            )
            return existing
        sessions = RuntimeGatewaySessionProjection()
        config = await self._config_factory(owner)
        selected_registry = await self._registry_factory(owner)
        if owner.scope is not OwnerScopeKind.CONTEXT:
            raise ValueError(
                "ScopedIMRuntimeSupervisor requires Context identity for scoped owner; "
                f"owner={owner.model_dump(mode='json')!r}"
            )
        ingress = self._ingress_factory(owner, sessions)
        transport = IMAdapterRuntime(
            builder=RestoredIMAdapterBuilder(
                registry=selected_registry,
                config=config,
                ingress_queues=self._ingress_queues,
                public_base_url=self._public_base_url,
            ),
            ingress=ingress,
            source_failures=(
                ingress if isinstance(ingress, IMSourceFailurePort) else None
            ),
            task_group=task_group,
            dashboard_base_url=self._public_base_url,
        )
        sessions.runtime = transport
        holder = _ScopedIMRuntimeHolder(
            owner=owner,
            sessions=sessions,
            transport=transport,
            registry=selected_registry,
        )
        self._holders[owner_key] = holder
        return holder

    def _require_task_group(self, operation: str) -> TaskGroup:
        task_group = self._task_group
        if task_group is None or self._closed:
            raise RuntimeError(
                "ScopedIMRuntimeSupervisor requires an open Host task group; "
                f"operation={operation!r}"
            )
        return task_group

    async def _reconcile_config(
        self,
        *,
        owner: IMProfileOwner,
        plugin_name: PluginName,
        values: object,
    ) -> None:
        if not isinstance(values, dict):
            raise TypeError(
                "ScopedIMRuntimeSupervisor requires object config values; "
                f"owner={owner.model_dump(mode='json')!r} "
                f"plugin_name={plugin_name!r} values_type={type(values).__name__!r}"
            )
        config = IMPluginConfig.model_validate(values)
        for profile in config.profiles:
            if not profile.enabled:
                continue
            await self.activate(
                GatewayProfile(
                    profile_id=gateway_profile_id(
                        owner, str(plugin_name), profile.name
                    ),
                    owner=owner,
                    platform=str(plugin_name),
                    connection_name=profile.name,
                ),
                owner=owner,
                operation_id=OperationId(
                    f"scoped-im-reconcile:{owner.scope.value}:"
                    f"{owner.owner_id}:{plugin_name}:{profile.name}"
                ),
                restoring=True,
            )


def _runtime_owner_key(owner: IMProfileOwner) -> tuple[OwnerScopeKind, str]:
    return (owner.scope, owner.owner_id)


__all__ = [
    "GatewayProfileFailureReporter",
    "IMAdapterBuilder",
    "IMAdapterConfigPort",
    "IMAdapterRuntime",
    "IMIngressPort",
    "IMSourceFailurePort",
    "RestoredIMAdapterBuilder",
    "RuntimeGatewaySessionProjection",
    "ScopedIMRuntimeSupervisor",
]
