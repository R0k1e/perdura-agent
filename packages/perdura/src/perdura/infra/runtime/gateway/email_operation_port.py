"""Production Email operation port backed by ``StandardEmailAdapter``."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import anyio
from loguru import logger
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.email import (
    EmailAttachmentContent,
    EmailConnection,
    EmailConnectResult,
    EmailDeliveryRoute,
    EmailEvent,
    EmailMessageDetail,
    EmailMessageSummary,
    EmailOperationContext,
    EmailOperationPort,
    EmailOutboundMessage,
    EmailSecurity,
    EmailSendConfirmation,
    MaterializedEmailTransport,
    PreparedEmailTransport,
    email_connection_identity,
    parse_email_security,
)
from perdura.abi.plugin.email_credentials import (
    EmailRefreshGrant,
    MicrosoftEmailCredentials,
    ResolvedEmailCredentials,
    resolve_email_credential,
    resolve_email_credentials,
)
from perdura.abi.plugin.gateway import (
    InboundEventRefused,
    IngressQueueConfig,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.im_profile import resolve_im_profile
from perdura.abi.plugin.messaging_identity import resolve_email_account
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import SecretMask, SecretMaskedError, secret_mask
from perdura.abi.plugin.upstream_error import upstream_error_text
from perdura.app.provider_request import SendAttempt
from perdura.app.source_supervision import (
    SourceFailureRuntime,
    state_source_failure,
)
from perdura.infra.runtime.source_retries import SourceRetries
from perdura.kernel.context.events.source_failure import (
    SourceHandling,
    SourceIdentity,
    SourceKind,
)
from perdura.primitive.identities import OperationId
from perdura.primitive.text_redaction import sanitize_diagnostic_text
from pydantic import TypeAdapter

_JSON_VALUE = TypeAdapter(JsonValue)


@dataclass(frozen=True, repr=False)
class CreatedEmailAdapter:
    adapter: EmailAdapterPort
    mask: SecretMask


@dataclass(frozen=True)
class StandardEmailAdapterFactory:
    queue_config: IngressQueueConfig
    egress: HostConfiguredEgressFactory
    adapter_constructor: Callable[[], EmailAdapterConstructor]
    microsoft_grant: (
        Callable[
            [MessagingAccountPermissionObject, MicrosoftEmailCredentials, str],
            EmailRefreshGrant,
        ]
        | None
    ) = None

    def create(
        self,
        *,
        transport: MaterializedEmailTransport,
    ) -> CreatedEmailAdapter:
        selected = transport.selection
        refresh_grant = None
        if isinstance(selected.credentials, MicrosoftEmailCredentials):
            if self.microsoft_grant is None:
                raise RuntimeError("Microsoft mail secret authority is unavailable")
            sign_in = resolve_email_credential(
                selected.credentials.sign_in, transport.resolver
            )
            refresh_grant = self.microsoft_grant(
                selected.account, selected.credentials, sign_in
            )
            credentials = ResolvedEmailCredentials(
                refresh_grant.sign_in_name or selected.email_address,
                "",
                secret_mask(()),
            )
        else:
            credentials = resolve_email_credentials(
                selected.credentials, transport.resolver
            )
        service = selected.service
        try:
            adapter = self.adapter_constructor()(
                email_address=selected.email_address,
                smtp_host=service.smtp_host,
                smtp_port=service.smtp_port,
                imap_host=service.imap_host,
                imap_port=service.imap_port,
                username=credentials.username,
                password=credentials.password,
                smtp_security=(
                    parse_email_security(
                        service.smtp_security, location="email.smtp_security"
                    )
                    if refresh_grant is None
                    else None
                ),
                imap_security=parse_email_security(
                    service.imap_security, location="email.imap_security"
                ),
                ca_certificate_data=transport.ca_certificate_data,
                watch_folders=lambda: ("INBOX",),
                queue_config=self.queue_config,
                egress=self.egress,
                refresh_grant=refresh_grant,
            )
        except Exception as error:
            raise SecretMaskedError(error, credentials.mask) from None
        return CreatedEmailAdapter(adapter, credentials.mask)


class EmailInboundPort(Protocol):
    """The one authority that decides where a watched message goes."""

    async def deliver(
        self,
        *,
        connection_id: str,
        connection_name: str,
        event: EmailEvent,
    ) -> bool: ...


class EmailAdapterPort(Protocol):
    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    def events(self) -> AsyncGenerator[EmailEvent]: ...

    async def acknowledge(self, event: EmailEvent) -> None: ...

    async def list_folders(self) -> list[str]: ...

    async def list_messages(
        self, *, folder: str, limit: int, unread_only: bool
    ) -> tuple[list[EmailMessageSummary], int]: ...

    async def get_message(
        self, *, folder: str, imap_uid: str
    ) -> EmailMessageDetail: ...

    async def fetch_attachment(
        self, *, folder: str, imap_uid: str, index: int, max_bytes: int | None
    ) -> EmailAttachmentContent: ...

    async def mark_read(self, *, folder: str, imap_uid: str) -> None: ...

    async def move(self, *, folder: str, imap_uid: str, target_folder: str) -> None: ...

    async def send(
        self,
        message: EmailOutboundMessage,
        *,
        attachments: list[ResolvedMessageAttachment] | None = None,
    ) -> EmailSendConfirmation: ...


class EmailAdapterFactory(Protocol):
    def create(
        self,
        *,
        transport: MaterializedEmailTransport,
    ) -> CreatedEmailAdapter: ...


@runtime_checkable
class EmailAdapterConstructor(Protocol):
    def __call__(
        self,
        *,
        email_address: str,
        smtp_host: str | None,
        smtp_port: int | None,
        imap_host: str,
        imap_port: int,
        username: str,
        password: str,
        smtp_security: EmailSecurity | None,
        imap_security: EmailSecurity,
        ca_certificate_data: str | None = None,
        watch_folders: Callable[[], tuple[str, ...]],
        queue_config: IngressQueueConfig,
        egress: HostConfiguredEgressFactory,
        refresh_grant: EmailRefreshGrant | None = None,
    ) -> EmailAdapterPort: ...


@dataclass(frozen=True)
class _LiveEmailConnection:
    connection: EmailConnection
    adapter: EmailAdapterPort
    transport: PreparedEmailTransport
    mask: SecretMask


class EmailDeliveryTransportResolver(Protocol):
    async def materialize(
        self,
        *,
        route: EmailDeliveryRoute,
        account: MessagingAccountPermissionObject,
        credential_selection: SecretMaterializationRequest,
        message: EmailOutboundMessage,
        native_delivery: SendAttempt | None = None,
    ) -> MaterializedEmailTransport: ...

    async def authorize(
        self,
        *,
        route: EmailDeliveryRoute,
        account: MessagingAccountPermissionObject,
        credential_selection: SecretMaterializationRequest,
        message: EmailOutboundMessage,
        native_delivery: SendAttempt | None = None,
    ) -> None: ...


class StandardEmailOperationPort(EmailOperationPort):
    """Live adapter cache whose lifecycle truth remains in InstanceActor facts."""

    def __init__(
        self,
        factory: EmailAdapterFactory,
        *,
        inbound: EmailInboundPort | None = None,
        delivery_transport: EmailDeliveryTransportResolver | None = None,
        delivery_configuration: Callable[
            [EmailDeliveryRoute], Awaitable[EmailOperationContext]
        ]
        | None = None,
        retained_transport: Callable[
            [EmailConnection], Awaitable[MaterializedEmailTransport]
        ]
        | None = None,
        source_failures: SourceFailureRuntime | None = None,
    ) -> None:
        self._factory = factory
        self._source_failures = source_failures
        # Held connections whose adapter failed and is being replaced.
        self._unavailable: set[str] = set()
        self._delivery_transport = delivery_transport
        self._retained_transport = retained_transport
        self._delivery_configuration = delivery_configuration
        self._adapters: dict[str, _LiveEmailConnection] = {}
        self._consumers: dict[str, asyncio.Task[None]] = {}
        self._binding_wakes: dict[str, asyncio.Event] = {}
        self._inbound = inbound
        self._stopped = False

    async def _consume(self, connection_id: str, name: str) -> None:
        """Drive one connection's inbound stream, and supervise it while it is held.

        It owns no routing knowledge — every event goes to the one inbound
        authority, which finds the binding that owns the folder it arrived in.
        A stream that fails, or ends while the connection is still held, makes
        the connection unavailable as a whole: its Context is told once, the
        connection is not reported held, and a replacement adapter is acquired
        with `SourceRetries` until one connects, which tells the Context
        it is restored. A release or `aclose` cancels this task and ends it.
        """

        inbound = self._inbound
        if inbound is None or connection_id not in self._adapters:
            return
        retries = SourceRetries()
        while True:
            live = self._adapters.get(connection_id)
            if live is None:
                return
            try:
                await self._drain(connection_id, name, live.adapter, inbound)
                reason = "the inbound mail stream ended"
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.opt(exception=error).critical(
                    "[email-runtime] inbound stream ended name={!r} exception_type={!r}",
                    name,
                    type(error).__qualname__,
                )
                reason = upstream_error_text(
                    body=None,
                    text=str(error),
                    error_type=type(error).__name__,
                    credentials=live.mask.forms,
                ).message
            with anyio.CancelScope(shield=True):
                with contextlib.suppress(Exception):
                    await live.adapter.disconnect()
            self._unavailable.add(connection_id)
            while True:
                delay = retries.failed()
                episode = retries.episode_to_tell()
                if episode is not None:
                    await self._state_source(
                        live.connection,
                        SourceHandling.UNAVAILABLE,
                        episode.episode_id,
                        episode.reason(reason),
                    )
                await anyio.sleep(delay)
                try:
                    replaced = await self._replace_adapter(connection_id, live)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    logger.warning(
                        "[email-runtime] reconnect failed name={!r} exception_type={!r}",
                        name,
                        type(error).__qualname__,
                    )
                    continue
                break
            if not replaced:
                return
            self._unavailable.discard(connection_id)
            episode = retries.started()
            if episode is not None:
                await self._state_source(
                    live.connection, SourceHandling.RESTORED, episode
                )
                retries.told_restored()

    async def _drain(
        self,
        connection_id: str,
        name: str,
        adapter: EmailAdapterPort,
        inbound: EmailInboundPort,
    ) -> None:
        """Deliver every event of one adapter's stream; a transient failure retries."""

        async with contextlib.aclosing(adapter.events()) as stream:
            async for event in stream:
                attempt = 0
                while True:
                    binding_wake = self._binding_wakes[connection_id]
                    try:
                        accepted = await inbound.deliver(
                            connection_id=connection_id,
                            connection_name=name,
                            event=event,
                        )
                    except InboundEventRefused as error:
                        logger.bind(
                            kind=error.kind.value,
                            connection_id=connection_id,
                            folder=event.folder,
                            imap_uid=event.imap_uid,
                            uidvalidity=event.uidvalidity,
                        ).warning("[email-runtime] inbound event refused")
                        accepted = True
                    except Exception:
                        if attempt == 2:
                            raise
                        await anyio.sleep(attempt + 1)
                        attempt += 1
                        continue
                    if accepted:
                        await adapter.acknowledge(event)
                    else:
                        await binding_wake.wait()
                        continue
                    break

    async def _replace_adapter(
        self, connection_id: str, failed: _LiveEmailConnection
    ) -> bool:
        """Connect a new adapter for a held connection; whether it is still held."""

        if self._retained_transport is None:
            raise RuntimeError(
                "Email reconnect requires its canonical acquisition materializer"
            )
        transport = await self._retained_transport(failed.connection)
        created = self._factory.create(transport=transport)
        try:
            await created.adapter.connect()
        except BaseException as error:
            with anyio.CancelScope(shield=True):
                with contextlib.suppress(Exception):
                    await created.adapter.disconnect()
            if isinstance(error, Exception):
                raise SecretMaskedError(error, created.mask) from None
            raise
        if self._stopped or self._adapters.get(connection_id) is not failed:
            with anyio.CancelScope(shield=True):
                await created.adapter.disconnect()
            return False
        self._adapters[connection_id] = _LiveEmailConnection(
            failed.connection, created.adapter, transport.selection, created.mask
        )
        return True

    async def _state_source(
        self,
        connection: EmailConnection,
        handling: SourceHandling,
        episode: str,
        reason: str = "",
    ) -> None:
        runtime = self._source_failures
        if runtime is None:
            return
        try:
            await state_source_failure(
                runtime,
                context_id=connection.execution.context_id,
                source=SourceIdentity(kind=SourceKind.EMAIL, name=connection.name),
                handling=handling,
                occurrence=f"{connection.connection_id}:{episode}",
                reason=reason,
            )
        except Exception as error:
            logger.opt(exception=error).warning(
                "[email-runtime] source fact not committed name={!r} handling={}",
                connection.name,
                handling.value,
            )

    async def binding_changed(self, connection: EmailConnection) -> None:
        live = self._adapters.get(connection.connection_id)
        if live is None or live.connection != connection:
            raise ValueError(
                "Email binding notification targets no live canonical lease"
            )
        wake = self._binding_wakes.get(connection.connection_id)
        if wake is not None:
            self._binding_wakes[connection.connection_id] = asyncio.Event()
            wake.set()

    def _start_consumer(self, connection_id: str, name: str) -> None:
        if self._inbound is None or connection_id in self._consumers:
            return
        self._consumers[connection_id] = asyncio.create_task(
            self._consume(connection_id, name),
            name=f"email-inbound:{name}",
        )

    async def _stop_consumer(self, connection_id: str) -> None:
        consumer = self._consumers.pop(connection_id, None)
        if consumer is None:
            return
        consumer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await consumer

    async def connect(
        self,
        name: str,
        context: EmailOperationContext,
        *,
        acquisition_id: OperationId,
        retained: EmailConnection | None = None,
        transport: MaterializedEmailTransport | None = None,
    ) -> EmailConnectResult:
        if self._stopped:
            raise RuntimeError(
                "Email operation requires a live adapter; port is stopped and "
                f"cannot restart; name={name!r}"
            )
        if transport is None:
            if retained is None or self._retained_transport is None:
                raise RuntimeError(
                    "Email reconnect requires its canonical acquisition materializer"
                )
            transport = await self._retained_transport(retained)
        selected = transport.selection
        if (
            selected.account.owner != context.owner
            or selected.account.profile_name != name
        ):
            raise PermissionError("Email transport selection addresses another account")
        connection_id = (
            retained.connection_id
            if retained is not None
            else email_connection_identity(
                context.owner, name, context.execution, acquisition_id=acquisition_id
            )
        )
        if connection_id in self._unavailable:
            raise RuntimeError(
                "Email connection is unavailable: it is reconnecting in the background"
            )
        existing = self._adapters.get(connection_id)
        consumer = self._consumers.get(connection_id)
        if existing is not None and consumer is not None and consumer.done():
            await self.release(existing.connection)
            existing = None
        requested = EmailConnection(
            connection_id=connection_id,
            acquisition_id=retained.acquisition_id
            if retained is not None
            else acquisition_id,
            execution=context.execution,
            owner=context.owner,
            name=name,
            email_address=selected.email_address,
            credential_selection=selected.secret_selection,
            certificate_selection=transport.certificate_selection,
        )
        if retained is not None and (
            retained.owner != requested.owner
            or retained.execution.context_id != context.execution.context_id
            or retained.name != name
            or retained.email_address != requested.email_address
            or retained.credential_selection != requested.credential_selection
            or retained.certificate_selection != requested.certificate_selection
        ):
            raise ValueError(
                "Retained Email connection differs from current Context configuration"
            )
        connection = requested if retained is None else retained
        if existing is not None and (
            existing.connection != connection or existing.transport != selected
        ):
            raise RuntimeError(
                "Email connection is unavailable: live adapter belongs to another configuration"
            )
        if existing is None:
            created = self._factory.create(transport=transport)
            adapter = created.adapter
            try:
                await adapter.connect()
                if self._stopped:
                    raise RuntimeError(
                        "Email port stopped while connection was starting"
                    )
            except BaseException as error:
                try:
                    await adapter.disconnect()
                except Exception as cleanup_error:
                    logger.error(
                        "[email-runtime] failed connection cleanup; exception_type={} reason={!r}",
                        type(cleanup_error).__qualname__,
                        upstream_error_text(
                            body=None,
                            text=str(cleanup_error),
                            error_type=type(cleanup_error).__name__,
                            credentials=created.mask.forms,
                        ).message,
                    )
                if isinstance(error, Exception):
                    raise SecretMaskedError(error, created.mask) from None
                raise
            self._adapters[connection_id] = _LiveEmailConnection(
                connection, adapter, selected, created.mask
            )
            self._binding_wakes[connection_id] = asyncio.Event()

            self._start_consumer(connection_id, name)
        return EmailConnectResult(
            connection=connection,
            acquired=existing is None,
            output={
                "name": name,
                "email_address": connection.email_address,
                "status": "connected",
            },
        )

    async def disconnect(
        self, connection: EmailConnection, context: EmailOperationContext
    ) -> JsonObject:
        if (
            connection.owner != context.owner
            or connection.execution.context_id != context.execution.context_id
        ):
            raise ValueError("Email operation targets another profile owner")
        if not context.allow_reconnect and not self.holds_connection(
            connection, context
        ):
            raise RuntimeError(
                "Owned Email disconnect requires an already held connection"
            )
        await self.release(connection)
        return {"name": connection.name, "status": "disconnected"}

    async def release(self, connection: EmailConnection) -> None:
        live = self._adapters.get(connection.connection_id)
        if live is None:
            return
        if live.connection != connection:
            raise ValueError("Email release targets another canonical lease")
        self._adapters.pop(connection.connection_id)
        await self._stop_consumer(connection.connection_id)
        self._binding_wakes.pop(connection.connection_id, None)
        self._unavailable.discard(connection.connection_id)
        await live.adapter.disconnect()

    def holds_connection(
        self, connection: EmailConnection, context: EmailOperationContext
    ) -> bool:
        live = self._adapters.get(connection.connection_id)
        account = connection.credential_selection.account
        if account is None:
            return False
        actual_account = resolve_email_account(
            instance_id=account.instance_id,
            context=context,
            name=connection.name,
            email_address=connection.email_address,
        )
        return (
            not self._stopped
            and connection.owner == context.owner
            and connection.execution.context_id == context.execution.context_id
            and live is not None
            and live.connection == connection
            and live.transport.account == actual_account
            and connection.connection_id not in self._unavailable
            and (
                connection.connection_id not in self._consumers
                or not self._consumers[connection.connection_id].done()
            )
        )

    async def invoke(
        self,
        operation: str,
        arguments: JsonObject,
        context: EmailOperationContext,
        *,
        connection: EmailConnection,
    ) -> JsonValue:
        adapter = await self._held_adapter(
            _required(arguments, "name"), context, connection
        )
        folder = str(arguments.get("folder") or "INBOX")
        return await self._invoke_adapter(operation, arguments, adapter, folder)

    async def fetch_attachment(
        self,
        context: EmailOperationContext,
        *,
        connection: EmailConnection,
        folder: str,
        imap_uid: str,
        index: int,
        max_bytes: int | None,
    ) -> EmailAttachmentContent:
        adapter = await self._held_adapter(connection.name, context, connection)
        return await adapter.fetch_attachment(
            folder=folder, imap_uid=imap_uid, index=index, max_bytes=max_bytes
        )

    async def _held_adapter(
        self, name: str, context: EmailOperationContext, connection: EmailConnection
    ) -> EmailAdapterPort:
        if connection.connection_id in self._unavailable:
            raise RuntimeError(
                "Email connection is unavailable: it is reconnecting in the background"
            )
        if not context.allow_reconnect and not self.holds_connection(
            connection, context
        ):
            raise RuntimeError("Owned Email read requires an already held connection")
        connection_id = connection.connection_id
        if (
            connection.name != name
            or connection.owner != context.owner
            or connection.execution.context_id != context.execution.context_id
        ):
            raise ValueError(
                "Email operation does not address the exact canonical connection"
            )
        if connection_id not in self._adapters:
            # A merely disconnected runtime resumes on its next operation; a
            # stopped port (`aclose`) refuses through `connect`'s own gate.
            restored = await self.connect(
                name,
                context,
                acquisition_id=OperationId(f"email-restore:{connection_id}"),
                retained=connection,
            )
            if restored.connection != connection:
                await self.disconnect(restored.connection, context)
                raise RuntimeError(
                    "Email connection is unavailable: configuration differs from retained canonical metadata"
                )
        if not self.holds_connection(connection, context):
            raise RuntimeError(
                "Email connection no longer matches current Context configuration"
            )
        return self._adapter_by_id(connection_id)

    @staticmethod
    async def _invoke_adapter(
        operation: str, arguments: JsonObject, adapter: EmailAdapterPort, folder: str
    ) -> JsonValue:
        if operation == "email.list_folders":
            return _JSON_VALUE.validate_python(await adapter.list_folders())
        if operation == "email.list_messages":
            rows, not_listed = await adapter.list_messages(
                folder=folder,
                limit=_integer(arguments, "limit", default=20),
                unread_only=bool(arguments.get("unread_only", False)),
            )
            payload: dict[str, object] = {
                "messages": [row.model_dump(mode="json") for row in rows]
            }
            if not_listed:
                payload["messages_not_listed"] = not_listed
            return _JSON_VALUE.validate_python(payload)
        if operation == "email.get_message":
            row = await adapter.get_message(
                folder=folder, imap_uid=_required(arguments, "imap_uid")
            )
            return row.model_dump(mode="json")
        if operation == "email.mark_read":
            await adapter.mark_read(
                folder=folder, imap_uid=_required(arguments, "imap_uid")
            )
            return {"status": "read"}
        if operation == "email.move":
            target = str(
                arguments.get("target_folder") or arguments.get("to_folder") or ""
            ).strip()
            if not target:
                raise ValueError("email.move: target_folder must be non-empty")
            await adapter.move(
                folder=folder,
                imap_uid=_required(arguments, "imap_uid"),
                target_folder=target,
            )
            return {"status": "moved", "folder": target}
        raise ValueError(
            f"StandardEmailOperationPort.invoke: unknown operation={operation!r}"
        )

    async def send_delivery(
        self,
        *,
        route: EmailDeliveryRoute,
        account: MessagingAccountPermissionObject,
        credential_selection: SecretMaterializationRequest,
        message: EmailOutboundMessage,
        attachments: tuple[ResolvedMessageAttachment, ...],
        native_delivery: SendAttempt | None = None,
    ) -> EmailSendConfirmation:
        if self._delivery_configuration is None or self._stopped:
            raise RuntimeError("Email delivery configuration is unavailable")
        context = await self._delivery_configuration(route)
        if context.owner != route.owner or context.execution != route.execution:
            raise ValueError("Email delivery configuration addresses another execution")
        profile = resolve_im_profile(
            context.config.read_plugin_config_payload("email"),
            route.name,
            platform="email",
            context="email.delivery",
        )
        actual_account = resolve_email_account(
            instance_id=account.instance_id,
            context=context,
            name=route.name,
            email_address=str(profile.get("email_address") or ""),
        )
        if actual_account != account:
            raise PermissionError(
                "Frozen email delivery account or service was replaced"
            )
        if self._delivery_transport is None:
            raise RuntimeError(
                "Email delivery transport materialization is unavailable"
            )
        transport = await self._delivery_transport.materialize(
            native_delivery=native_delivery,
            route=route,
            account=account,
            credential_selection=credential_selection,
            message=message,
        )
        if (
            transport.selection.account != account
            or transport.selection.secret_selection != credential_selection
        ):
            raise PermissionError(
                "Email delivery transport differs from its frozen intent"
            )
        created = self._factory.create(transport=transport)
        try:
            await self._delivery_transport.authorize(
                native_delivery=native_delivery,
                route=route,
                account=account,
                credential_selection=credential_selection,
                message=message,
            )
            try:
                return await created.adapter.send(
                    message, attachments=list(attachments)
                )
            except Exception as error:
                raise SecretMaskedError(error, created.mask) from None
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await created.adapter.disconnect()
                except Exception as error:
                    logger.warning(
                        "Email delivery cleanup failed; exception_type={} reason={!r}",
                        type(error).__qualname__,
                        sanitize_diagnostic_text(created.mask.text(str(error))),
                    )

    async def aclose(self) -> None:
        self._stopped = True
        for connection_id in tuple(self._consumers):
            await self._stop_consumer(connection_id)
        adapters = tuple(live.adapter for live in self._adapters.values())
        self._adapters.clear()
        self._binding_wakes.clear()
        for adapter in adapters:
            try:
                await adapter.disconnect()
            except Exception as error:
                logger.error(
                    "[email-runtime] adapter cleanup failed; exception_type={} reason={!r}",
                    type(error).__qualname__,
                    sanitize_diagnostic_text(str(error)),
                )

    def _adapter_by_id(self, connection_id: str) -> EmailAdapterPort:
        live = self._adapters.get(connection_id)
        if live is not None:
            return live.adapter
        raise RuntimeError(
            f"Email operation requires a live adapter; connection_id={connection_id!r}"
        )


def _required(values: Mapping[str, object], key: str) -> str:
    value = str(values.get(key) or "").strip()
    if value:
        return value
    raise ValueError(f"email configuration requires non-empty {key!r}")


def _integer(values: Mapping[str, object], key: str, default: int | None = None) -> int:
    raw = values.get(key, default)
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw)
    raise TypeError(f"email configuration requires integer {key!r}; value={raw!r}")


__all__ = [
    "EmailAdapterFactory",
    "EmailAdapterPort",
    "StandardEmailAdapterFactory",
    "StandardEmailOperationPort",
]
