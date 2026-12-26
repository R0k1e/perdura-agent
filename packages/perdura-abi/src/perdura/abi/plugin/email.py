"""Email transport contracts owned by the plugin mechanism layer."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from enum import StrEnum, unique
from hashlib import sha256
from typing import TYPE_CHECKING, NewType, Protocol, runtime_checkable

from perdura.abi.execution.filesystem_identity import FilesystemIdentity
from perdura.abi.execution.verified_route import RouteObservation, VerifiedRoute
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.email_credentials import (
    EmailCredentials,
    MicrosoftEmailCredentials,
)
from perdura.abi.plugin.messaging_identity import EmailServiceIdentity
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.runtime_settings import ToolRuntimeConfigServicePort
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import SecretResolverPort
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.primitive.email_identity import canonical_email_mailbox
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    EmailConnectionId,
    MessageId,
    OperationId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

if TYPE_CHECKING:
    from perdura.abi.execution.context import FilesystemTargetPort


EmailBindingId = NewType("EmailBindingId", str)


class EmailExecutionOwner(BaseModel):
    """Private execution provenance for an Email acquisition or delivery."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    # The Run of a Step that asked; code names none.
    run_id: RunId | None


class EmailCertificateSelection(BaseModel):
    """The exact file source selected for one account acquisition, never PEM."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    path: str
    identity: FilesystemIdentity
    requested_identity: FilesystemIdentity
    alias_identities: tuple[FilesystemIdentity, ...] = ()


class EmailDeliveryRoute(BaseModel):
    """Configuration provenance and admitted execution for an email send attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    owner: IMProfileOwner
    name: str = Field(min_length=1)
    execution: EmailExecutionOwner
    certificate_selection: EmailCertificateSelection | None = None


def email_connection_identity(
    owner: IMProfileOwner,
    name: str,
    execution: EmailExecutionOwner,
    *,
    acquisition_id: OperationId,
) -> EmailConnectionId:
    """Name one admitted account acquisition in its owning Context."""
    if not name.strip():
        raise ValueError("Email connection name cannot be empty")
    return EmailConnectionId(
        sha256(
            f"email\x00{owner.scope.value}\x00{owner.owner_id}\x00{name}"
            f"\x00{execution.context_id}\x00{acquisition_id}".encode()
        ).hexdigest()
    )


class EmailSecurity(StrEnum):
    NONE = "none"
    STARTTLS = "starttls"
    TLS = "tls"


def parse_email_security(value: object, *, location: str) -> EmailSecurity:
    """Resolve one configured transport security value.

    An unrecognised value is refused rather than defaulted: the value decides
    whether a password is transmitted over an encrypted connection, and every
    fallback available here would guess in the direction that transmits it in
    the clear. `EmailSecurity.NONE` is the only way to ask for that, and it has
    to be named.
    """

    permitted = ", ".join(member.value for member in EmailSecurity)
    if not isinstance(value, str):
        raise ValueError(
            f"{location}: expected one of [{permitted}]; "
            f"received_type={type(value).__module__}.{type(value).__qualname__}"
        )
    try:
        return EmailSecurity(value.strip().casefold())
    except ValueError as error:
        raise ValueError(
            f"{location}: expected one of [{permitted}]; received={value!r}"
        ) from error


class EmailAddress(BaseModel):
    model_config = ConfigDict(frozen=True)

    address: str
    name: str = ""

    @field_validator("address")
    @classmethod
    def _canonical_address(cls, value: str) -> str:
        return canonical_email_mailbox(value)


class PreparedEmailTransport(BaseModel):
    """The exact public transport and credential classifications an effect selected."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    account: MessagingAccountPermissionObject
    email_address: str
    service: EmailServiceIdentity
    ca_cert_path: str = ""
    credentials: EmailCredentials | MicrosoftEmailCredentials

    @model_validator(mode="after")
    def require_exact_account(self) -> PreparedEmailTransport:
        if (
            self.account.platform != "email"
            or canonical_email_mailbox(self.email_address)
            != self.account.account_identity
            or self.service.model_dump_json() != self.account.service_identity
        ):
            raise ValueError("Email transport differs from its selected account")
        if isinstance(self.credentials, EmailCredentials):
            parse_email_security(
                self.service.smtp_security, location="email.smtp_security"
            )
        parse_email_security(self.service.imap_security, location="email.imap_security")
        return self

    @property
    def secret_selection(self) -> SecretMaterializationRequest:
        return SecretMaterializationRequest(
            bindings=self.credentials.bindings, account=self.account
        )


@dataclass(frozen=True)
class PreparedEmailCertificate:
    """One held CA source and what its admission observed of the route."""

    path: str
    source: FilesystemTargetPort
    observation: RouteObservation

    @property
    def selection(self) -> EmailCertificateSelection:
        return EmailCertificateSelection(
            path=self.path,
            identity=self.source.identity,
            requested_identity=self.observation.requested_identity,
            alias_identities=self.observation.alias_identities,
        )

    @property
    def requirement(self) -> PermissionRequirement:
        identity = self.source.identity
        return PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=identity.instance_id,
                namespace=identity.namespace,
                owner_context_id=identity.owner_context_id,
                path=identity.path,
            ),
            level=PermissionLevel.READ,
        )

    @property
    def refusal_aliases(self) -> tuple[FilesystemPermissionObject, ...]:
        return tuple(
            FilesystemPermissionObject(
                instance_id=identity.instance_id,
                namespace=identity.namespace,
                owner_context_id=identity.owner_context_id,
                path=identity.path,
            )
            for identity in dict.fromkeys(
                (
                    self.observation.requested_identity,
                    *self.observation.alias_identities,
                )
            )
        )

    def capture(self, route: VerifiedRoute) -> str:
        """Read the PEM through the route that admitted this source for reading."""
        return self.source.read_bytes(route, limit=sys.maxsize).decode("ascii")


@dataclass(frozen=True)
class AdmittedEmailCertificate:
    """A CA source together with the route its owner's admission verified."""

    certificate: PreparedEmailCertificate
    route: VerifiedRoute

    @property
    def selection(self) -> EmailCertificateSelection:
        return self.certificate.selection

    @property
    def requirement(self) -> PermissionRequirement:
        return self.certificate.requirement

    @property
    def refusal_aliases(self) -> tuple[FilesystemPermissionObject, ...]:
        return self.certificate.refusal_aliases

    def capture(self) -> str:
        return self.certificate.capture(self.route)


@dataclass(frozen=True, repr=False)
class MaterializedEmailTransport:
    selection: PreparedEmailTransport
    resolver: SecretResolverPort
    certificate_selection: EmailCertificateSelection | None = None
    ca_certificate_data: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        selected = self.certificate_selection
        if self.selection.ca_cert_path:
            if (
                selected is None
                or selected.path != self.selection.ca_cert_path
                or self.ca_certificate_data is None
                or selected.identity.instance_id != self.selection.account.instance_id
            ):
                raise ValueError(
                    "Email custom CA requires its materialized File source"
                )
        elif selected is not None or self.ca_certificate_data is not None:
            raise ValueError("Email transport has an unselected custom CA")


class EmailConnection(BaseModel):
    """Context-owned connection and its original acquisition evidence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connection_id: EmailConnectionId
    acquisition_id: OperationId
    execution: EmailExecutionOwner
    owner: IMProfileOwner
    name: str = Field(min_length=1)
    email_address: str = Field(min_length=1)
    credential_selection: SecretMaterializationRequest
    certificate_selection: EmailCertificateSelection | None = None

    @property
    def secret_refs(self) -> tuple[str, ...]:
        return tuple(
            str(binding.name) for binding in self.credential_selection.bindings
        )

    @model_validator(mode="after")
    def _require_owner_identity(self) -> EmailConnection:
        if self.connection_id != email_connection_identity(
            self.owner, self.name, self.execution, acquisition_id=self.acquisition_id
        ):
            raise ValueError(
                "Email connection identity disagrees with its actual owner"
            )
        account = self.credential_selection.account
        if (
            account is None
            or account.platform != "email"
            or account.owner != self.owner
            or account.profile_name != self.name
            or account.account_identity != canonical_email_mailbox(self.email_address)
        ):
            raise ValueError("Email connection credentials address another account")
        if (
            EmailServiceIdentity.model_validate_json(
                account.service_identity
            ).model_dump_json()
            != account.service_identity
        ):
            raise ValueError("Email connection service identity is not canonical")
        return self


@dataclass(frozen=True)
class EmailOperationContext:
    """Host-provided runtime configuration for Email operations."""

    config: ToolRuntimeConfigServicePort
    execution: EmailExecutionOwner
    owner: IMProfileOwner
    allow_reconnect: bool = True


class EmailConnectResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    connection: EmailConnection
    acquired: bool
    output: JsonObject


class EmailOperationPort(Protocol):
    async def release(self, connection: EmailConnection) -> None: ...

    async def binding_changed(self, connection: EmailConnection) -> None: ...

    def holds_connection(
        self, connection: EmailConnection, context: EmailOperationContext
    ) -> bool: ...

    async def connect(
        self,
        name: str,
        context: EmailOperationContext,
        *,
        acquisition_id: OperationId,
        retained: EmailConnection | None = None,
        transport: MaterializedEmailTransport | None = None,
    ) -> EmailConnectResult: ...

    async def disconnect(
        self, connection: EmailConnection, context: EmailOperationContext
    ) -> JsonObject: ...

    async def invoke(
        self,
        operation: str,
        arguments: JsonObject,
        context: EmailOperationContext,
        *,
        connection: EmailConnection,
    ) -> JsonValue: ...

    async def fetch_attachment(
        self,
        context: EmailOperationContext,
        *,
        connection: EmailConnection,
        folder: str,
        imap_uid: str,
        index: int,
        max_bytes: int | None,
    ) -> EmailAttachmentContent: ...


@runtime_checkable
class EmailLeaseAdoptionPort(Protocol):
    def adopt(
        self,
        connection: EmailConnection,
        context: EmailOperationContext,
        port: EmailOperationPort,
        connections: EmailConnectionLifecyclePort,
    ) -> None: ...


class EmailBinding(BaseModel):
    """Canonical Context attachment to one Email connection and folder."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    binding_id: EmailBindingId
    connection_id: EmailConnectionId
    channel: str
    folder: str = Field(min_length=1)
    owner_context_id: ContextId


class EmailConnectionLifecyclePort(Protocol):
    """Host-owned durable Email lifecycle available to plugin operations."""

    def connections(
        self, *, name: str | None = None, owner: IMProfileOwner | None = None
    ) -> tuple[EmailConnection, ...]: ...

    def bindings(
        self, *, connection_id: EmailConnectionId | None = None
    ) -> tuple[EmailBinding, ...]: ...

    async def register(
        self, connection: EmailConnection, *, operation_id: OperationId
    ) -> None: ...

    async def remove(
        self, connection_id: EmailConnectionId, *, operation_id: OperationId
    ) -> None: ...

    async def set_binding(
        self, binding: EmailBinding, *, operation_id: OperationId
    ) -> None: ...

    async def remove_binding(
        self, binding_id: EmailBindingId, *, operation_id: OperationId
    ) -> None: ...


class EmailMessageSummary(BaseModel):
    """One listed message; ``unreadable`` says what of it cannot be read."""

    model_config = ConfigDict(frozen=True)

    imap_uid: str
    rfc_message_id: str = ""
    folder: str
    subject: str
    sender: EmailAddress | None
    to: tuple[EmailAddress, ...] = ()
    cc: tuple[EmailAddress, ...] = ()
    received_at: str = ""
    unread: bool | None = True
    has_attachments: bool | None = False
    unreadable: tuple[str, ...] = ()


class EmailAttachmentMeta(BaseModel):
    """One attachment a read lists; its bytes stay on the server until downloaded."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int = Field(ge=0)
    name: str = ""
    content_type: str
    encoded_size_bytes: int = Field(ge=0)


class EmailAttachmentFile(BaseModel):
    """One attachment part the Host decoded and published as a file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    name: str = ""
    content_type: str
    size_bytes: int = Field(ge=0)
    index: int = Field(ge=0)


@dataclass(frozen=True, repr=False)
class EmailAttachmentContent:
    """The decoded bytes of one attachment part; they never leave the Host."""

    index: int
    name: str
    content_type: str
    content: bytes


class EmailMessageDetail(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    imap_uid: str
    rfc_message_id: str = ""
    folder: str
    subject: str
    sender: EmailAddress | None
    to: tuple[EmailAddress, ...] = ()
    cc: tuple[EmailAddress, ...] = ()
    bcc: tuple[EmailAddress, ...] = ()
    text: str = ""
    html: str = ""
    attachments: tuple[EmailAttachmentMeta, ...] = ()
    received_at: str = ""
    unread: bool | None = True
    in_reply_to: str = ""
    references: tuple[str, ...] = ()
    raw_headers: dict[str, str] = Field(default_factory=dict)
    unreadable: tuple[str, ...] = ()


class EmailOutboundMessage(BaseModel):
    model_config = ConfigDict(frozen=True)

    subject: str
    to: tuple[EmailAddress, ...]
    text: str = ""
    html: str = ""
    cc: tuple[EmailAddress, ...] = ()
    bcc: tuple[EmailAddress, ...] = ()
    reply_to: tuple[EmailAddress, ...] = ()
    in_reply_to: str = ""
    references: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_message(self) -> EmailOutboundMessage:
        if not self.subject:
            raise ValueError("EmailOutboundMessage.subject must be non-empty")
        if not self.to:
            raise ValueError("EmailOutboundMessage.to must be non-empty")
        if not self.text and not self.html:
            raise ValueError(
                "EmailOutboundMessage requires at least one of text or html"
            )
        return self


class EmailRecipientsRefusedError(Exception):
    """The SMTP server answered and accepted none of the message's recipients.

    The refusal comes before the server takes the message, so nothing was
    delivered to anyone.
    """


class EmailSendConfirmation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rfc_message_id: str
    accepted_recipients: tuple[str, ...]
    refused_recipients: tuple[str, ...] = ()
    smtp_response: dict[str, str] = Field(default_factory=dict)
    subject: str
    to: tuple[EmailAddress, ...]
    cc: tuple[EmailAddress, ...] = ()
    bcc: tuple[EmailAddress, ...] = ()

    @model_validator(mode="after")
    def _validate_confirmation(self) -> EmailSendConfirmation:
        if not self.rfc_message_id:
            raise ValueError("EmailSendConfirmation.rfc_message_id must be non-empty")
        if not self.accepted_recipients:
            raise ValueError(
                "EmailSendConfirmation.accepted_recipients must be non-empty"
            )
        if not self.subject:
            raise ValueError("EmailSendConfirmation.subject must be non-empty")
        return self


EmailOutboundAttachment = ResourceAttachment


class EmailOutboundIntent(BaseModel):
    """Transport-free task intent; the owning executor mints durable facts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account: MessagingAccountPermissionObject
    credential_selection: SecretMaterializationRequest
    route: EmailDeliveryRoute
    sender: EmailAddress
    subject: str
    to: tuple[EmailAddress, ...]
    text: str = ""
    html: str = ""
    cc: tuple[EmailAddress, ...] = ()
    bcc: tuple[EmailAddress, ...] = ()
    reply_to: tuple[EmailAddress, ...] = ()
    in_reply_to: str = ""
    references: tuple[str, ...] = ()
    attachments: tuple[EmailOutboundAttachment, ...] = ()

    @model_validator(mode="after")
    def _validate_intent(self) -> EmailOutboundIntent:
        if (
            self.credential_selection.account != self.account
            or self.account.owner != self.route.owner
            or self.account.profile_name != self.route.name
            or self.account.platform != "email"
            or self.account.account_identity != self.sender.address
        ):
            raise ValueError(
                "Outbound email account binding disagrees with its route or sender"
            )
        EmailOutboundMessage(
            subject=self.subject,
            to=self.to,
            text=self.text,
            html=self.html,
            cc=self.cc,
            bcc=self.bcc,
            reply_to=self.reply_to,
            in_reply_to=self.in_reply_to,
            references=self.references,
        )
        return self


@unique
class EmailOutboundStatus(StrEnum):
    QUEUED = "queued"


class EmailOutboundQueuedReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: EmailOutboundStatus
    message_id: MessageId
    delivery_id: DeliveryId


class EmailEvent(BaseModel):
    """One watched arrival as its header and BODYSTRUCTURE describe it.

    It carries what deciding whether to read the message needs and none of its
    content: the bodies and attachments stay on the server until
    ``message.get()`` or ``message.download_attachment(index)`` reads them.
    One that names no sender that can be read is not taken in: ``refusal`` says
    why, and ``raw_headers`` holds what its header says. One that is taken in
    says in ``unreadable`` what else of it cannot be read.
    """

    model_config = ConfigDict(frozen=True)

    imap_uid: str = ""
    uidvalidity: str
    folder: str
    subject: str
    sender: EmailAddress | None
    refusal: str = ""
    to: tuple[EmailAddress, ...] = ()
    cc: tuple[EmailAddress, ...] = ()
    received_at: str = ""
    size_bytes: int | None = Field(default=None, ge=0)
    attachments: tuple[EmailAttachmentMeta, ...] = ()
    rfc_message_id: str = ""
    in_reply_to: str = ""
    references: tuple[str, ...] = ()
    raw_headers: dict[str, str] = Field(default_factory=dict)
    unreadable: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_event(self) -> EmailEvent:
        if not self.uidvalidity.isdecimal() or int(self.uidvalidity) <= 0:
            raise ValueError(
                "EmailEvent.uidvalidity must name a positive mailbox generation"
            )
        if not self.folder:
            raise ValueError("EmailEvent.folder must be non-empty")
        if not self.subject:
            raise ValueError("EmailEvent.subject must be non-empty")
        if (self.sender is None) is not bool(self.refusal):
            raise ValueError("EmailEvent has either a sender or a refusal")
        return self
