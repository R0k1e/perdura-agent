"""The host-resident driver behind ``comms.email.connect``.

One attempt per account in a Context, shared by its callers, acquires
the live adapter, its inbound consumer and the canonical connection together or
leaves nothing behind. Submission, completion, cancellation and Context release are
the shared async Handle mechanisms (``RunOwnedOperationPort`` and
``HandleCompletionTasks``); this driver adds only the attempt. It starts no
timer: the connect's one deadline is enforced by the adapter's own scope over
its worker thread, and stated here as the operation's durable timeout.
"""

import asyncio
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial

import anyio
from loguru import logger
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.run_owned_operations import (
    RunOwnedOperationPort,
    require_run_owned_operations,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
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
from perdura.abi.plugin.security import SecretMaskedError
from perdura.abi.plugin.upstream_error import upstream_error_text
from perdura.abi.tool.handle_ready import (
    EmailConnectIdentity,
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleOperationSubmission,
)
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
from perdura.plugins.tool.handle_completion_tasks import (
    CompletionSettlement,
    HandleCompletionTasks,
    HandleOperationCancelled,
    await_operation_outcome,
)
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field

_CONNECT_OPERATION = "email.connect"
_CONNECT_CANCEL_OPERATION = "email.connect_cancel"
_CONNECT_ID_BYTES = 6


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


@dataclass
class _ConnectAttempt:
    """One acquisition of one connection name, and everyone waiting on it."""

    task: asyncio.Task[JsonObject]
    transport: PreparedEmailTransport
    waiters: dict[OperationId, asyncio.Future[JsonObject]] = field(default_factory=dict)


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
    """Runs each ``comms.email.connect`` as a background attempt on the Handle path."""

    def __init__(self) -> None:
        self._completions = HandleCompletionTasks()
        self._leases: dict[tuple[ContextId, str], _HeldLease] = {}
        self._attempts: dict[
            tuple[IMProfileOwner, ContextId, str], _ConnectAttempt
        ] = {}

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
                # Returns a Handle; the server attempt runs in its own task.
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
        await self._completions.open_context(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        await self._completions.release_context(context_id)
        # Host exit leaves the durable lease for the next Host and lets
        # owner shutdown close the sockets. Archive and every other
        # departure still remove the lease, then release the transport.
        if context_release_intent() is ContextReleaseIntent.HOST_EXIT:
            return
        await self._release_held(context_id, durable=True)

    async def shutdown(self) -> None:
        """Stop attempts and close sockets this owner still holds.

        The durable connection is not removed here. Context departure does
        that in ``release_context`` before this owner is shut down, so a
        departure finds nothing left to close. A Host exit leaves the lease
        in place and reaches this shutdown with the sockets still held.
        """

        failures: list[Exception] = []
        for key in tuple(self._attempts):
            attempt = self._attempts.get(key)
            if attempt is None:
                continue
            attempt.task.cancel()
            try:
                await asyncio.wait({attempt.task})
            except Exception as error:
                failures.append(error)
                continue
            if self._attempts.get(key) is attempt:
                self._attempts.pop(key, None)
        try:
            await self._release_held(None, durable=False)
        except Exception as error:
            failures.append(error)
        if failures:
            raise failures[0]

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

        async def execute(
            prepared: PreparedEmailConnect, current: StepKernelCtx
        ) -> JsonObject:
            data = None
            selected = None
            if certificate is not None:
                async with current.admit_filesystem_route(
                    certificate.source, required_access=FileAccess.READ_ONLY
                ) as route:
                    data = certificate.capture(route)
                    selected = certificate.selection
            return await self.email_connect(
                prepared,
                current,
                certificate_selection=selected,
                ca_certificate_data=data,
            )

        return PreparedEffect(
            provider_input=PreparedEmailConnect(transport=transport),
            _execute=execute,
            requirements=(
                PermissionRequirement(object=account, level=PermissionLevel.READ_WRITE),
                *((certificate.requirement,) if certificate is not None else ()),
            ),
            refusal_aliases=(
                ((certificate.requirement, certificate.refusal_aliases),)
                if certificate is not None
                else ()
            ),
            _close=certificate.source.close if certificate is not None else None,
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
        self,
        prepared: PreparedEmailConnect,
        ctx: StepKernelCtx,
        *,
        certificate_selection: EmailCertificateSelection | None = None,
        ca_certificate_data: str | None = None,
    ) -> JsonObject:
        """Admit exactly the frozen account before starting its background attempt."""
        selection = prepared.transport
        name = selection.account.profile_name
        context = await email_operation_context(ctx, name=name)
        access = email_access(ctx)
        if context.owner != selection.account.owner:
            raise PermissionError("Email account changed after connection preparation")
        operations = require_run_owned_operations(ctx)
        resolver = await operations.materialize_secrets(selection.secret_selection)
        transport = MaterializedEmailTransport(
            selection, resolver, certificate_selection, ca_certificate_data
        )

        connect_id = secrets.token_hex(_CONNECT_ID_BYTES)
        context_id = ctx.context_id
        run_id = ctx.run_id
        operation_id = OperationId(f"handle:email:{context_id}:{connect_id}")
        identity = EmailConnectIdentity(connect_id=connect_id, name=name)
        await operations.submit_handle_operation(
            HandleOperationSubmission(
                operation_id=operation_id,
                identity=identity,
                operation=_CONNECT_OPERATION,
                timeout_seconds=mail_connect_timeout_seconds(),
            )
        )
        try:
            waiter = self._join(
                transport=transport,
                caller_context_id=context_id,
                name=name,
                operation_id=operation_id,
                port=access.email_operations,
                connections=access.email_connections,
                context=context,
            )
        except Exception as error:
            await CompletionSettlement(
                operations=operations, identity=identity, operation=_CONNECT_OPERATION
            ).settle_failed(operation_id, error)
            raise
        # The Handle's own cancel() and a Context release remove this caller the
        # same way, so releasing a Context reuses the one closer.
        self._completions.register_context_work(
            operation_id,
            context_id=context_id,
            run_id=run_id,
            close=partial(self._leave, context.owner, name, context_id, operation_id),
        )
        waiter.add_done_callback(
            lambda finished: self._completions.schedule(
                operation_id,
                partial(
                    self._complete,
                    finished,
                    operations=operations,
                    operation_id=operation_id,
                    identity=identity,
                ),
                context_id=context_id,
                run_id=run_id,
                settlement=CompletionSettlement(
                    operations=operations,
                    identity=identity,
                    operation=_CONNECT_OPERATION,
                ),
            )
        )
        return {
            "operation_id": str(operation_id),
            "connect_id": connect_id,
            "name": name,
        }

    async def email_connect_cancel(
        self,
        prepared: EmailConnectCancelRequest,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        """Stop the owning Context's frozen in-flight connection attempt."""
        operation_id = prepared.operation_id
        connect_id = prepared.connect_id
        name = prepared.name
        record = require_run_owned_operations(ctx).handle_operation_record(operation_id)
        if record is None or record.context_id != ctx.context_id:
            raise RuntimeError("Email connection operation belongs to another Context")
        if record.result is not None or record.error is not None:
            return {"ok": True, "cancelled": False, "connect_id": connect_id}
        await self._leave(
            (await email_operation_context(ctx, name=name)).owner,
            name,
            ctx.context_id,
            operation_id,
        )
        return {
            "ok": True,
            "cancelled": True,
            "status": ResultState.CANCELLED.value,
            "connect_id": connect_id,
        }

    def _join(
        self,
        *,
        name: str,
        caller_context_id: ContextId,
        operation_id: OperationId,
        port: EmailOperationPort,
        connections: EmailConnectionLifecyclePort,
        context: EmailOperationContext,
        transport: MaterializedEmailTransport,
    ) -> asyncio.Future[JsonObject]:
        """Attach this caller to the one attempt for ``name``, starting it if new."""

        key = (context.owner, caller_context_id, name)
        attempt = self._attempts.get(key)
        if (
            attempt is not None
            and not attempt.task.done()
            and attempt.transport != transport.selection
        ):
            raise ValueError(
                "Email profile already has an in-flight connection with another frozen configuration"
            )
        if attempt is None or attempt.task.done():
            task = asyncio.create_task(
                self._acquire(
                    name=name,
                    port=port,
                    connections=connections,
                    context=context,
                    operation_id=operation_id,
                    transport=transport,
                ),
                name=f"email-connect:{name}",
            )
            attempt = _ConnectAttempt(task=task, transport=transport.selection)
            self._attempts[key] = attempt
            task.add_done_callback(partial(self._settle_waiters, key))
        waiter: asyncio.Future[JsonObject] = asyncio.get_running_loop().create_future()
        attempt.waiters[operation_id] = waiter
        return waiter

    async def _leave(
        self,
        owner: IMProfileOwner,
        name: str,
        context_id: ContextId,
        operation_id: OperationId,
    ) -> None:
        """Remove one caller; the attempt stops when its last caller has gone."""

        key = (owner, context_id, name)
        attempt = self._attempts.get(key)
        if attempt is None:
            return
        waiter = attempt.waiters.pop(operation_id, None)
        if waiter is not None and not waiter.done():
            waiter.cancel()
        if attempt.waiters:
            return
        self._attempts.pop(key, None)
        attempt.task.cancel()
        await asyncio.wait({attempt.task})

    def _settle_waiters(
        self,
        key: tuple[IMProfileOwner, ContextId, str],
        finished: asyncio.Task[JsonObject],
    ) -> None:
        attempt = self._attempts.pop(key, None)
        if attempt is None:
            # The last caller left: its own cancellation already answered it,
            # and retrieving the outcome here keeps a failure from surfacing as
            # an unretrieved task exception.
            if not finished.cancelled():
                finished.exception()
            return
        for waiter in attempt.waiters.values():
            if waiter.done():
                continue
            if finished.cancelled():
                waiter.cancel()
                continue
            error = finished.exception()
            if error is None:
                waiter.set_result(finished.result())
                continue
            waiter.set_exception(error)
        attempt.waiters.clear()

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
        result = await port.connect(
            name,
            context,
            acquisition_id=operation_id,
            retained=retained_connections[0] if retained_connections else None,
            transport=transport,
        )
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

    @staticmethod
    async def _complete(
        finished: asyncio.Future[JsonObject],
        *,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: EmailConnectIdentity,
    ) -> None:
        try:
            output = await await_operation_outcome(finished)
        except HandleOperationCancelled:
            status = OperationOutcome.CANCELLED
            error = _connect_error(
                SyscallErrorCategory.EXTERNAL,
                "email_connect_cancelled",
                "Email connection attempt was cancelled",
                identity,
            )
        except TimeoutError:
            status = OperationOutcome.TIMED_OUT
            error = _connect_error(
                SyscallErrorCategory.TIMEOUT,
                "email_connect_timed_out",
                (
                    "Email connection attempt ran out of time after "
                    f"{mail_connect_timeout_seconds():g} seconds"
                ),
                identity,
            )
        except Exception as failure:
            status = OperationOutcome.FAILED
            cause = failure.error if isinstance(failure, SecretMaskedError) else failure
            if isinstance(cause, MicrosoftSignInRequired):
                error = cause.syscall_error(
                    {"connect_id": identity.connect_id, "name": identity.name}
                )
            elif (
                isinstance(cause, MicrosoftSignInError)
                and cause.status is MicrosoftSignInStatus.GRANT_REVOKED
            ):
                error = MicrosoftSignInRequired().syscall_error(
                    {"connect_id": identity.connect_id, "name": identity.name}
                )
            else:
                details: JsonObject = {}
                server_said = ""
                if (
                    isinstance(cause, MailOAuthAuthenticationRefused)
                    and cause.reply is not None
                ):
                    details["server_reply"] = cause.reply.model_dump(
                        mode="json", exclude_none=True
                    )
                    # The reply is already stripped of the token; the Agent
                    # needs the server's own words to tell the refusals apart.
                    server_said = (
                        f" The server replied {cause.reply.code}: "
                        f"{cause.reply.text.strip()}"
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
                error = _connect_error(
                    SyscallErrorCategory.EXTERNAL,
                    "email_connect_failed",
                    f"Email connection failed: {type(cause).__name__}: "
                    f"{stated.message}.{server_said}",
                    identity,
                    details=details,
                )
        else:
            await operations.complete_handle_operation(
                HandleCompletionWithResult(
                    operation_id=operation_id,
                    identity=identity,
                    operation=_CONNECT_OPERATION,
                    status=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value=output),
                )
            )
            return
        await operations.complete_handle_operation(
            HandleCompletionWithError(
                operation_id=operation_id,
                identity=identity,
                operation=_CONNECT_OPERATION,
                status=status,
                error=error,
            )
        )


def _connect_error(
    category: SyscallErrorCategory,
    code: str,
    summary: str,
    identity: EmailConnectIdentity,
    *,
    details: JsonObject | None = None,
) -> SyscallError:
    return SyscallError(
        category=category,
        code=SyscallErrorCode(code),
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This call"
        ),
        details={
            "connect_id": identity.connect_id,
            "name": identity.name,
            **(details or {}),
        },
    )


__all__ = ["EmailConnectDriver"]
