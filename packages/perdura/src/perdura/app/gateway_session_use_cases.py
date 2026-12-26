"""Application boundary for InstanceActor-owned gateway sessions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.json import JsonObject
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    GatewaySession,
    GatewaySessionId,
    GatewaySessionLifecyclePort,
    im_profile_status,
)
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
    GatewayProfileRuntimeStopped,
)
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.kernel.instance.gateway_profile_generations import (
    MARK_GATEWAY_PROFILE_RUNTIME_FAILED,
    MARK_GATEWAY_PROFILE_RUNTIME_READY,
    MARK_GATEWAY_PROFILE_RUNTIME_STOPPED,
    MarkGatewayProfileRuntimeFailed,
    MarkGatewayProfileRuntimeReady,
    MarkGatewayProfileRuntimeStopped,
)
from perdura.kernel.instance.gateways import (
    REGISTER_GATEWAY_PROFILE,
    REGISTER_GATEWAY_SESSION,
    REMOVE_GATEWAY_SESSION,
    UPDATE_GATEWAY_SESSION,
    RegisterGatewayProfile,
    RegisterGatewaySession,
    RemoveGatewaySession,
    UpdateGatewaySession,
)
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import CommandId, OccurredAt, OperationId


class BackendGatewayCommandAccess(Protocol):
    """Exact InstanceActor capability required by gateway tool executors."""

    @property
    def state(self) -> InstanceRows: ...

    def command_time(self) -> OccurredAt: ...

    async def submit_instance(self, command: Command) -> AppendReceipt: ...


class GatewayProfileActivationCancelled(Exception):
    """Activation stopped because its owner Context is no longer open.

    The Context closing is the cause of whatever the activation then failed on
    (a retired credential binding, a released runtime), so the setup it served
    is cancelled, not failed.
    """


class GatewayProfileTransportPort(Protocol):
    async def connect(self, profile: GatewayProfile) -> None: ...


class GatewayProfileActivationPort(Protocol):
    async def activate(
        self,
        profile: GatewayProfile,
        *,
        owner: IMProfileOwner,
        operation_id: OperationId,
    ) -> None: ...


@dataclass(frozen=True)
class GatewaySessionUseCases(GatewaySessionLifecyclePort):
    """Commit connection lifecycle to the InstanceActor MessageLog."""

    runtime: BackendGatewayCommandAccess

    def profiles(self) -> tuple[GatewayProfile, ...]:
        return self.runtime.state.gateways.profiles

    def profile_runtime(self, profile_id: GatewayProfileId) -> JsonObject:
        """Project one committed profile's usability for the Agent surface.

        Committed profiles reach this state only through setup finalization,
        which refuses to activate a profile whose required fields are missing,
        so ``configured`` holds for every profile this query can see.
        """
        failure = self.runtime.state.gateways.runtime_failure(profile_id)
        ready = self.runtime.state.gateways.ready_runtime(profile_id)
        status = im_profile_status(
            failed=failure is not None,
            runtime_ready=ready is not None,
            configured=True,
        )
        if failure is not None:
            return {
                "status": status.value,
                "generation_id": str(failure.generation_id),
                "failure_stage": failure.stage.value,
                "last_error_type": failure.error_type,
                "last_error": failure.error_message,
                "guide": (
                    "Correct the reported cause. A connection that failed after "
                    "it was ready reconnects in the background; otherwise "
                    "reconnect this profile explicitly."
                ),
            }
        return {
            "status": status.value,
            "generation_id": "" if ready is None else str(ready.generation_id),
            "failure_stage": "",
            "last_error_type": "",
            "last_error": "",
            "guide": "",
        }

    async def register_profile(
        self, profile: GatewayProfile, *, operation_id: OperationId
    ) -> None:
        existing = self.runtime.state.gateways.profile(profile.profile_id)
        if existing == profile:
            return
        if existing is not None:
            raise ValueError(
                "GatewaySessionUseCases.register_profile: profile identity conflicts; "
                f"profile_id={profile.profile_id!r}"
            )
        command_id = _command_id(operation_id, "register-profile")
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=REGISTER_GATEWAY_PROFILE,
                data=RegisterGatewayProfile(
                    profile=profile,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )

    def sessions(
        self,
        *,
        platform: str | None = None,
        connection_name: str | None = None,
    ) -> tuple[GatewaySession, ...]:
        return tuple(
            session
            for session in self.runtime.state.gateways.sessions
            if (platform is None or session.platform == platform)
            and (connection_name is None or session.connection_name == connection_name)
        )

    async def register(
        self,
        session: GatewaySession,
        *,
        operation_id: OperationId,
    ) -> None:
        existing = self.runtime.state.gateways.session(session.session_id)
        if existing == session:
            return
        if existing is not None:
            if (
                existing.profile_id != session.profile_id
                or existing.platform != session.platform
                or existing.connection_name != session.connection_name
            ):
                raise ValueError(
                    "GatewaySessionUseCases.register: session identity conflicts with "
                    f"InstanceActor state; session_id={session.session_id!r}"
                )
            enriched = existing.model_copy(
                update={
                    "title": session.title.strip() or existing.title,
                    "display_name": session.display_name.strip()
                    or existing.display_name,
                }
            )
            if enriched == existing:
                return
            command_id = _command_id(operation_id, "update")
            await self.runtime.submit_instance(
                Command(
                    command_id=command_id,
                    name=UPDATE_GATEWAY_SESSION,
                    data=UpdateGatewaySession(
                        session=enriched,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self.runtime.command_time(),
                    ),
                )
            )
            return
        command_id = _command_id(operation_id, "register")
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=REGISTER_GATEWAY_SESSION,
                data=RegisterGatewaySession(
                    session=session,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )

    async def remove(
        self,
        session_id: GatewaySessionId,
        *,
        operation_id: OperationId,
    ) -> None:
        if self.runtime.state.gateways.session(session_id) is None:
            return
        command_id = _command_id(operation_id, "remove")
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=REMOVE_GATEWAY_SESSION,
                data=RemoveGatewaySession(
                    session_id=session_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )


@dataclass(frozen=True)
class StandardGatewayProfileActivator(GatewayProfileActivationPort):
    runtime: BackendGatewayCommandAccess
    transport: GatewayProfileTransportPort

    async def activate(
        self,
        profile: GatewayProfile,
        *,
        owner: IMProfileOwner,
        operation_id: OperationId,
    ) -> None:
        if profile.owner != owner:
            raise ValueError("Profile activation must use its committed exact owner")
        if owner.scope is not OwnerScopeKind.INSTANCE:
            raise ValueError(
                "StandardGatewayProfileActivator owns Instance profiles only; "
                f"scope={owner.scope.value!r} owner_id={owner.owner_id!r}"
            )
        sessions = GatewaySessionUseCases(self.runtime)
        await sessions.register_profile(profile, operation_id=operation_id)
        committed_profile = self.runtime.state.gateways.profile(profile.profile_id)
        if committed_profile != profile:
            raise RuntimeError(
                "StandardGatewayProfileActivator.activate: committed Profile "
                "is not observable before transport startup; "
                f"profile_id={profile.profile_id!r}"
            )
        await self.transport.connect(profile)


@dataclass(frozen=True)
class StandardGatewayProfileFailureReporter:
    runtime: BackendGatewayCommandAccess

    async def ready(self, ready: GatewayProfileRuntimeReady) -> None:
        command_id = CommandId(f"gateway-runtime:{ready.generation_id}:ready")
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=MARK_GATEWAY_PROFILE_RUNTIME_READY,
                data=MarkGatewayProfileRuntimeReady(
                    runtime=ready,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )

    async def stopped(self, stopped: GatewayProfileRuntimeStopped) -> None:
        command_id = CommandId(f"gateway-runtime:{stopped.generation_id}:stopped")
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=MARK_GATEWAY_PROFILE_RUNTIME_STOPPED,
                data=MarkGatewayProfileRuntimeStopped(
                    stopped=stopped,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )

    async def report(self, failure: GatewayProfileRuntimeFailure) -> None:
        command_id = CommandId(f"gateway-runtime:{failure.generation_id}:failed")
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=MARK_GATEWAY_PROFILE_RUNTIME_FAILED,
                data=MarkGatewayProfileRuntimeFailed(
                    failure=failure,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )


async def end_runtimes_of_an_earlier_host(runtime: BackendGatewayCommandAccess) -> None:
    """State as stopped every account that an earlier Host held to its end."""

    facts = StandardGatewayProfileFailureReporter(runtime)
    gateways = runtime.state.gateways
    for held in gateways.runtime_ready:
        if gateways.profile(held.profile_id) is None:
            continue
        await facts.stopped(
            GatewayProfileRuntimeStopped(
                profile_id=held.profile_id,
                platform=held.platform,
                connection_name=held.connection_name,
                generation_id=held.generation_id,
            )
        )


def _command_id(operation_id: OperationId, action: str) -> CommandId:
    return CommandId(f"gateway-session:{operation_id}:{action}")


__all__ = [
    "BackendGatewayCommandAccess",
    "GatewayProfileActivationCancelled",
    "GatewayProfileActivationPort",
    "GatewayProfileTransportPort",
    "GatewaySessionUseCases",
    "StandardGatewayProfileActivator",
    "StandardGatewayProfileFailureReporter",
    "end_runtimes_of_an_earlier_host",
]
