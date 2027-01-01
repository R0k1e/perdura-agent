"""The host-resident driver behind ``comms.email.connect``.

A connect acquires the live adapter, its inbound consumer and the canonical
connection together or leaves nothing behind. The runtime runs it, cancels it
and records its one end; this driver states only what it does and keeps the
connections it made. The connects of one account that a Context has under way
share one attempt, which stops when the last of them has left.
"""

import asyncio
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from functools import partial

import anyio
from loguru import logger
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.handle_work import (
    HandleWork,
    HandleWorkCancellation,
    HandleWorkFailed,
    PreparedHandleWork,
    handle_token,
)
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.email import (
    EmailCertificateSelection,
    EmailConnection,
    EmailConnectionLifecyclePort,
    EmailOperationContext,
    EmailOperationPort,
    MaterializedEmailTransport,
    PreparedEmailCertificate,
    PreparedEmailTransport,
)
from perdura.abi.plugin.email_credentials import (
    MicrosoftSignInRequired,
    prepare_email_credentials,
)
from perdura.abi.plugin.host_ports import (
    ContextReleaseIntent,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    context_release_intent,
    kernel_op,
)
from perdura.abi.plugin.im_profile import resolve_im_profile
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_account_from_profile,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)
from perdura.abi.plugin.provider_stream_liveness import HostIsStopping
from perdura.abi.plugin.security import SecretMaskedError
from perdura.abi.plugin.upstream_error import upstream_error_text
from perdura.abi.tool.handle_status import ResultState, SessionState
from perdura.plugins.builtin.email.execution_provider import (
    email_access,
    email_operation_context,
)
from perdura.plugins.builtin.email.microsoft_oauth import (
    MicrosoftSignInError,
    MicrosoftSignInStatus,
)
from perdura.plugins.builtin.email.tool import EMAIL_TOOL_MODULE
from perdura.plugins.builtin.email.transport import (
    MailOAuthAuthenticationRefused,
    mail_connect_timeout_seconds,
)
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field

_CONNECT_OPERATION = "email.connect"
_CONNECT_CANCEL_OPERATION = "email.connect_cancel"


class EmailConnectRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: str = Field(min_length=1)


class PreparedEmailConnect(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    transport: PreparedEmailTransport


class EmailConnectCancelRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation_id: OperationId
    connect_id: str = Field(min_length=1)
    name: str = Field(min_length=1)


type _AttemptKey = tuple[IMProfileOwner, ContextId, str]


@dataclass
class _ConnectAttempt:
    """One acquisition of one connection name, and how many calls wait for it."""

    task: asyncio.Task[JsonObject]
    transport: PreparedEmailTransport
    callers: int = 0


@dataclass
class _HeldLease:
    """One live connection this driver still has to settle.

    Departure owes a durable removal. Host exit does not. The lease stays
    until every owed part has finished, so a failed release can retry the
    part that did not.
    """

    connection: EmailConnection
    context: EmailOperationContext
    port: EmailOperationPort
    connections: EmailConnectionLifecyclePort
    durable_owed: bool = False
    durable_removed: bool = False
    released: bool = False


class EmailConnectDriver:
    """Connects accounts, and holds each connection until its Context leaves it."""

    def __init__(self) -> None:
        self._leases: dict[tuple[ContextId, str], _HeldLease] = {}
        self._attempts: dict[_AttemptKey, _ConnectAttempt] = {}

    @property
    def held_handle_types(self) -> frozenset[str]:
        return frozenset({"EmailHandle", "EmailMessageHandle"})

    def adopt(
        self,
        connection: EmailConnection,
        context: EmailOperationContext,
        port: EmailOperationPort,
        connections: EmailConnectionLifecyclePort,
    ) -> None:
        execution = connection.execution
        self._leases[(execution.context_id, connection.name)] = _HeldLease(
            connection,
            context,
            port,
            connections,
        )

    def holds(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> bool:
        name = identity.get("name", identity.get("account_name"))
        connection_id = identity.get("connection_id")
        if not isinstance(name, str) or not isinstance(connection_id, str):
            return False
        if identity.get("owner_context_id") != str(context_id):
            return False
        return any(
            held.connection.connection_id == connection_id
            and held.connection.name == name
            and held.connection.execution.context_id == context_id
            and held.port.holds_connection(held.connection, held.context)
            for held in self._leases.values()
        )

    def recorded_end(
        self, identity: Mapping[str, JsonValue], *, context_id: ContextId
    ) -> SessionState | None:
        return (
            None if self.holds(identity, context_id=context_id) else SessionState.CLOSED
        )

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                _CONNECT_OPERATION,
                cls.email_connect,
                prepare=KernelPreparationBinding(cls.prepare_connect, owner_type=cls),
                module=EMAIL_TOOL_MODULE,
                # Bounds what precedes the Handle; the attempt has its own time.
                ceiling=SyscallCeiling.LOCAL,
            ),
            kernel_op(
                _CONNECT_CANCEL_OPERATION,
                cls.email_connect_cancel,
                prepare=KernelPreparationBinding(cls.prepare_cancel, owner_type=cls),
                module=EMAIL_TOOL_MODULE,
                ceiling=SyscallCeiling.EXTERNAL,
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def open_context(self, context_id: ContextId) -> None:
        """An opened Context holds no connection until it connects one."""

    async def release_context(self, context_id: ContextId) -> None:
        await self._stop_attempts(context_id)
        # Host exit leaves the durable lease for the next Host and lets
        # owner shutdown close the sockets. Archive and every other
        # departure still remove the lease, then release the transport.
        if context_release_intent() is ContextReleaseIntent.HOST_EXIT:
            return
        await self._release_held(context_id, durable=True)

    async def shutdown(self) -> None:
        """Stop attempts and close the sockets this owner still holds.

        The durable connection is not removed here. Context departure does
        that in ``release_context`` before this owner is shut down, so a
        departure finds nothing left to close. A Host exit leaves the lease
        in place and reaches this shutdown with the sockets still held.
        """

        await self._stop_attempts(None)
        await self._release_held(None, durable=False)

    async def _stop_attempts(self, context_id: ContextId | None) -> None:
        """Leave no attempt that could hold a connection after this release."""

        stopping = [
            attempt.task
            for key, attempt in self._attempts.items()
            if context_id is None or key[1] == context_id
        ]
        for task in stopping:
            task.cancel()
        if stopping:
            await asyncio.wait(stopping)

    async def _release_held(
        self, context_id: ContextId | None, *, durable: bool
    ) -> None:
        failures: list[Exception] = []
        for key in tuple(self._leases):
            if context_id is not None and key[0] != context_id:
                continue
            held = self._leases.get(key)
            if held is None:
                continue
            if durable:
                held.durable_owed = True
            if durable and not held.durable_removed:
                try:
                    await held.connections.remove(
                        held.connection.connection_id,
                        operation_id=OperationId(
                            f"email-release:{held.connection.connection_id}"
                        ),
                    )
                except Exception as error:
                    failures.append(error)
                else:
                    held.durable_removed = True
            if not held.released:
                try:
                    await held.port.release(held.connection)
                except Exception as error:
                    failures.append(error)
                else:
                    held.released = True
            if held.released and (not held.durable_owed or held.durable_removed):
                self._leases.pop(key, None)
        if failures:
            raise failures[0]

    async def prepare_connect(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = EmailConnectRequest.model_validate(arguments)
        context = await email_operation_context(ctx, name=request.name)
        profile = resolve_im_profile(
            context.config.read_plugin_config_payload("email"),
            request.name,
            platform="email",
            context=_CONNECT_OPERATION,
        )
        account = email_account_from_profile(
            instance_id=ctx.instance_id,
            owner=context.owner,
            name=request.name,
            profile=profile,
        )
        bindings = await require_run_owned_operations(
            ctx
        ).read_messaging_secret_bindings(account)
        transport = PreparedEmailTransport(
            account=account,
            email_address=account.account_identity,
            service=EmailServiceIdentity.model_validate_json(account.service_identity),
            ca_cert_path=str(profile.get("ca_cert_path") or ""),
            credentials=prepare_email_credentials(profile, bindings),
        )
        certificate = None
        if transport.ca_cert_path:
            target = await ctx.prepare_host_resource_target(
                transport.ca_cert_path, required_access=FileAccess.READ_ONLY
            )
            certificate = PreparedEmailCertificate(
                transport.ca_cert_path, target, target.observe_route()
            )

        async def begin(current: StepKernelCtx) -> HandleWork:
            data = None
            selected = None
            if certificate is not None:
                async with current.admit_filesystem_route(
                    certificate.source, required_access=FileAccess.READ_ONLY
                ) as route:
                    data = certificate.capture(route)
                    selected = certificate.selection
            return await self._begin(
                transport,
                current,
                certificate_selection=selected,
                ca_certificate_data=data,
            )

        return PreparedHandleWork(
            provider_input=PreparedEmailConnect(transport=transport),
            begin=begin,
            # The adapter keeps it, once for every call that shares the attempt.
            kept_timeout_seconds=mail_connect_timeout_seconds(),
            requirements=(
                PermissionRequirement(object=account, level=PermissionLevel.READ_WRITE),
                *((certificate.requirement,) if certificate is not None else ()),
            ),
            refusal_aliases=(
                ((certificate.requirement, certificate.refusal_aliases),)
                if certificate is not None
                else ()
            ),
            release=certificate.source.close if certificate is not None else None,
        )

    async def prepare_cancel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = EmailConnectCancelRequest.model_validate(arguments)
        record = require_run_owned_operations(ctx).handle_operation_record(
            request.operation_id
        )
        if record is None or record.context_id != ctx.context_id:
            raise RuntimeError("Email connection operation belongs to another Context")
        requirement = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                resource_kind="email_connect",
                resource_identity=str(request.operation_id),
            ),
            level=PermissionLevel.READ_WRITE,
        )
        return PreparedEffect(
            provider_input=request,
            _execute=self.email_connect_cancel,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def email_connect(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> JsonObject:
        raise RuntimeError("Email connections begin only as prepared work")

    async def _begin(
        self,
        selection: PreparedEmailTransport,
        ctx: StepKernelCtx,
        *,
        certificate_selection: EmailCertificateSelection | None,
        ca_certificate_data: str | None,
    ) -> HandleWork:
        """Attempt exactly the frozen account, or join the attempt under way."""

        name = selection.account.profile_name
        context = await email_operation_context(ctx, name=name)
        access = email_access(ctx)
        if context.owner != selection.account.owner:
            raise PermissionError("Email account changed after connection preparation")
        resolver = await require_run_owned_operations(ctx).materialize_secrets(
            selection.secret_selection
        )
        transport = MaterializedEmailTransport(
            selection, resolver, certificate_selection, ca_certificate_data
        )
        details: JsonObject = {
            "connect_id": handle_token(ctx.operation_id),
            "name": name,
        }
        key = (context.owner, ctx.context_id, name)
        attempt = self._join(
            key,
            selection,
            partial(
                self._acquire,
                name=name,
                port=access.email_operations,
                connections=access.email_connections,
                context=context,
                operation_id=ctx.operation_id,
                transport=transport,
            ),
        )

        async def run() -> JsonValue:
            try:
                return await self._wait(key, attempt)
            except Exception as failure:
                if isinstance(_cause(failure), TimeoutError):
                    raise TimeoutError from failure
                raise HandleWorkFailed(_refused(failure, details)) from failure

        return HandleWork(
            handle=details,
            run=run,
            stopped=lambda outcome: _stopped(outcome, details),
        )

    async def email_connect_cancel(
        self,
        prepared: EmailConnectCancelRequest,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        """Stop the owning Context's frozen in-flight connection attempt."""
        operations = require_run_owned_operations(ctx)
        record = operations.handle_operation_record(prepared.operation_id)
        if record is None or record.context_id != ctx.context_id:
            raise RuntimeError("Email connection operation belongs to another Context")
        if not isinstance(operations, HandleWorkCancellation):
            raise TypeError("Cancelling a connection requires its running effects")
        answer: JsonObject = {"ok": True, "connect_id": prepared.connect_id}
        if not await operations.cancel_handle_work(prepared.operation_id):
            return {**answer, "cancelled": False}
        return {**answer, "cancelled": True, "status": ResultState.CANCELLED.value}

    def _join(
        self,
        key: _AttemptKey,
        selection: PreparedEmailTransport,
        acquire: Callable[[], Coroutine[object, object, JsonObject]],
    ) -> _ConnectAttempt:
        """Count this call into the one attempt for its account, starting it if new."""

        attempt = self._attempts.get(key)
        if attempt is None or attempt.task.done():
            attempt = _ConnectAttempt(
                task=asyncio.create_task(acquire(), name=f"email-connect:{key[-1]}"),
                transport=selection,
            )
            self._attempts[key] = attempt
        elif attempt.transport != selection:
            raise ValueError(
                "Email profile already has an in-flight connection with another frozen configuration"
            )
        attempt.callers += 1
        return attempt

    async def _wait(self, key: _AttemptKey, attempt: _ConnectAttempt) -> JsonObject:
        """The result of the attempt; the last call to leave stops it."""

        try:
            return await asyncio.shield(attempt.task)
        finally:
            attempt.callers -= 1
            if not attempt.callers:
                if self._attempts.get(key) is attempt:
                    del self._attempts[key]
                attempt.task.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.wait({attempt.task})

    async def _acquire(
        self,
        *,
        name: str,
        port: EmailOperationPort,
        connections: EmailConnectionLifecyclePort,
        context: EmailOperationContext,
        operation_id: OperationId,
        transport: MaterializedEmailTransport,
    ) -> JsonObject:
        """Acquire the adapter, its consumer and the canonical connection as one.

        The port caches the adapter and starts its consumer with no await
        between them; registering the canonical fact is the only step that can
        fail after they are live, so it is the only one with a rollback.
        """

        retained_connections = tuple(
            connection
            for connection in connections.connections(name=name, owner=context.owner)
            if connection.execution.context_id == context.execution.context_id
        )
        if len(retained_connections) > 1:
            raise ValueError(
                "Context has more than one canonical Email connection for an account"
            )
        try:
            result = await port.connect(
                name,
                context,
                acquisition_id=operation_id,
                retained=retained_connections[0] if retained_connections else None,
                transport=transport,
            )
        except HostIsStopping:
            # Interrupted, not refused: the release of its Context ends the call.
            await anyio.sleep_forever()
        try:
            await connections.register(
                result.connection,
                operation_id=operation_id,
            )
            self.adopt(result.connection, context, port, connections)
        except BaseException:
            if result.acquired:
                await self._roll_back(
                    port=port, connection=result.connection, context=context
                )
            raise
        return {**result.output, "connection_id": str(result.connection.connection_id)}

    @staticmethod
    async def _roll_back(
        *,
        port: EmailOperationPort,
        connection: EmailConnection,
        context: EmailOperationContext,
    ) -> None:
        """Undo an acquisition whose canonical registration did not land.

        Shielded, because the failure this repairs is often a cancellation, and
        reported rather than raised, because it must not mask what failed.
        """

        with anyio.CancelScope(shield=True):
            try:
                await port.disconnect(connection, context)
            except Exception as error:
                logger.opt(exception=error).error(
                    "[email-connect] rollback of a failed acquisition did not "
                    "complete name={!r} exception_type={!r}",
                    connection.name,
                    type(error).__qualname__,
                )


def _stopped(outcome: OperationOutcome, details: JsonObject) -> SyscallError:
    if outcome is OperationOutcome.CANCELLED:
        return _connect_error(
            SyscallErrorCategory.EXTERNAL,
            "email_connect_cancelled",
            "Email connection attempt was cancelled",
            details,
        )
    return _connect_error(
        SyscallErrorCategory.TIMEOUT,
        "email_connect_timed_out",
        "Email connection attempt ran out of time after "
        f"{mail_connect_timeout_seconds():g} seconds",
        details,
    )


def _cause(failure: Exception) -> BaseException:
    return failure.error if isinstance(failure, SecretMaskedError) else failure


def _refused(failure: Exception, details: JsonObject) -> SyscallError:
    """Why an account did not connect, in the server's own words when it spoke."""

    cause = _cause(failure)
    if isinstance(cause, MicrosoftSignInRequired):
        return cause.syscall_error(details)
    if (
        isinstance(cause, MicrosoftSignInError)
        and cause.status is MicrosoftSignInStatus.GRANT_REVOKED
    ):
        return MicrosoftSignInRequired().syscall_error(details)
    server_said = ""
    if isinstance(cause, MailOAuthAuthenticationRefused) and cause.reply is not None:
        details = {
            **details,
            "server_reply": cause.reply.model_dump(mode="json", exclude_none=True),
        }
        # The reply is already stripped of the token; the Agent needs the
        # server's own words to tell the refusals apart.
        server_said = (
            f" The server replied {cause.reply.code}: {cause.reply.text.strip()}"
        )
        if cause.user is not None:
            server_said += f" Authenticated as {cause.user}."
        if cause.granted_scope is not None:
            server_said += f" The sign-in grants: {cause.granted_scope}."
    stated = upstream_error_text(
        body=None,
        text=str(cause),
        error_type=type(cause).__name__,
        credentials=failure.mask.forms
        if isinstance(failure, SecretMaskedError)
        else (),
    )
    return _connect_error(
        SyscallErrorCategory.EXTERNAL,
        "email_connect_failed",
        f"Email connection failed: {type(cause).__name__}: "
        f"{stated.message}.{server_said}",
        details,
    )


def _connect_error(
    category: SyscallErrorCategory, code: str, summary: str, details: JsonObject
) -> SyscallError:
    return SyscallError(
        category=category,
        code=SyscallErrorCode(code),
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This call"
        ),
        details=details,
    )


__all__ = ["EmailConnectDriver"]
