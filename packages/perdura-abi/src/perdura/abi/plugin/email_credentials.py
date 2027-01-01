"""Freeze Email credential classification before privately resolving values."""

from base64 import b64encode
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretBindingMetadata,
    SecretMask,
    SecretResolverPort,
    secret_mask,
)
from pydantic import BaseModel, ConfigDict, Field


class EmailCredentialKind(StrEnum):
    LITERAL = "literal"
    REFERENCE = "reference"


class EmailLiteralCredential(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    kind: Literal[EmailCredentialKind.LITERAL] = EmailCredentialKind.LITERAL
    value: str = Field(min_length=1, repr=False)


class EmailReferencedCredential(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    kind: Literal[EmailCredentialKind.REFERENCE] = EmailCredentialKind.REFERENCE
    binding: SecretBindingMetadata


type EmailCredential = Annotated[
    EmailLiteralCredential | EmailReferencedCredential, Field(discriminator="kind")
]


class EmailCredentials(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    username: EmailCredential
    password: EmailCredential

    @property
    def bindings(self) -> tuple[SecretBindingMetadata, ...]:
        return _bindings(self.username, self.password)

    @property
    def fully_referenced(self) -> bool:
        return isinstance(self.username, EmailReferencedCredential) and isinstance(
            self.password, EmailReferencedCredential
        )


MICROSOFT_SIGN_IN_KIND = "microsoft"
MICROSOFT_SIGN_IN_FIELD = "microsoft_sign_in"
MICROSOFT_REFRESH_FIELD = "microsoft_refresh"
MICROSOFT_MAIL_SEND_PERMISSION = "Mail.Send"


class MicrosoftSignInRecord(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, hide_input_in_errors=True)

    account: str
    signed_in_at: datetime
    tenant_id: UUID
    sign_in_name: str | None = Field(default=None, repr=False)
    requested_mail_send: bool = False


class MicrosoftSignInRequired(PermissionError):
    def __init__(self, *, missing_permission: str | None = None) -> None:
        self.missing_permission = missing_permission
        message = "Sign in to the Microsoft mailbox again."
        if missing_permission is not None:
            message += (
                " Start setup for the same profile with force_new_login=True"
                f" and grant Microsoft Graph's {missing_permission} permission to send mail."
            )
        super().__init__(message)

    def syscall_error(self, details: JsonObject) -> SyscallError:
        if self.missing_permission is not None:
            details = {**details, "missing_permission": self.missing_permission}
        return expected_syscall_error(
            str(self),
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("microsoft_sign_in_required"),
            summary=str(self),
            details=details,
        )


class MicrosoftEmailCredentials(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    sign_in: EmailReferencedCredential
    refresh: EmailReferencedCredential

    @property
    def bindings(self) -> tuple[SecretBindingMetadata, ...]:
        bindings = _bindings(self.sign_in, self.refresh)
        if len(bindings) != 2:
            raise ValueError("Microsoft sign-in requires separate secret bindings")
        return bindings

    @property
    def fully_referenced(self) -> bool:
        return True


def _bindings(*credentials: EmailCredential) -> tuple[SecretBindingMetadata, ...]:
    selected: dict[str, SecretBindingMetadata] = {}
    for credential in credentials:
        if isinstance(credential, EmailReferencedCredential):
            binding = credential.binding
            previous = selected.get(str(binding.name))
            if previous is not None and previous != binding:
                raise ValueError(
                    "Email credentials select conflicting binding identities"
                )
            selected[str(binding.name)] = binding
    return tuple(selected.values())


def prepare_email_credentials(
    profile: Mapping[str, object],
    bindings: Mapping[str, SecretBindingMetadata],
) -> EmailCredentials | MicrosoftEmailCredentials:
    def select(key: str) -> EmailLiteralCredential | EmailReferencedCredential:
        raw = profile.get(key)
        if isinstance(raw, OpaqueSecretRef):
            reference = raw
        elif isinstance(raw, dict):
            reference = OpaqueSecretRef.model_validate(raw)
        elif isinstance(raw, str) and raw.strip():
            value = raw.strip()
            # The historical bare-string form is classified using names only.
            if value not in bindings:
                return EmailLiteralCredential(value=value)
            reference = OpaqueSecretRef(name=value)
        else:
            raise ValueError(
                f"Email configuration requires a non-empty credential for {key}"
            )
        binding = bindings.get(str(reference.name))
        if binding is None or binding.name != reference.name:
            raise ValueError(f"Email {key} reference has no actual binding metadata")
        return EmailReferencedCredential(binding=binding)

    if profile.get("sign_in_kind") == MICROSOFT_SIGN_IN_KIND:
        try:
            sign_in = select(MICROSOFT_SIGN_IN_FIELD)
            refresh = select(MICROSOFT_REFRESH_FIELD)
        except ValueError:
            raise MicrosoftSignInRequired() from None
        if not isinstance(sign_in, EmailReferencedCredential) or not isinstance(
            refresh, EmailReferencedCredential
        ):
            raise MicrosoftSignInRequired()
        return MicrosoftEmailCredentials(sign_in=sign_in, refresh=refresh)
    return EmailCredentials(username=select("username"), password=select("password"))


@dataclass(frozen=True, repr=False)
class EmailRefreshGrant:
    load: Callable[[], Awaitable[str]]
    rotate: Callable[[str, str], Awaitable[None]]
    invalidate: Callable[[str], Awaitable[None]]
    sign_in_name: str | None = field(default=None, repr=False)


@dataclass(frozen=True, repr=False)
class ResolvedEmailCredentials:
    username: str = field(repr=False)
    password: str = field(repr=False)
    mask: SecretMask


def resolve_email_credential(
    credential: EmailCredential,
    resolver: SecretResolverPort,
) -> str:
    if isinstance(credential, EmailLiteralCredential):
        return credential.value
    binding = credential.binding
    if resolver.binding_metadata(str(binding.name)) != binding:
        raise PermissionError(
            "Email credential binding changed before adapter construction"
        )
    return resolver.resolve_persisted_secret_arg(OpaqueSecretRef(name=binding.name))


def _wire_credential_encodings(username: str, password: str) -> tuple[str, ...]:
    """Return SMTP/IMAP SASL and Basic wire base64 encodings carrying credentials."""
    encoded: list[str] = []
    if password:
        encoded.append(b64encode(password.encode("utf-8")).decode("ascii"))
    if username and password:
        encoded.append(
            b64encode(f"\x00{username}\x00{password}".encode()).decode("ascii")
        )
        encoded.append(
            b64encode(f"{username}\x00{username}\x00{password}".encode()).decode(
                "ascii"
            )
        )
        encoded.append(b64encode(f"{username}:{password}".encode()).decode("ascii"))
    return tuple(encoded)


def resolve_email_credentials(
    credentials: EmailCredentials,
    resolver: SecretResolverPort,
) -> ResolvedEmailCredentials:
    username = resolve_email_credential(credentials.username, resolver)
    password = resolve_email_credential(credentials.password, resolver)
    return ResolvedEmailCredentials(
        username,
        password,
        secret_mask(
            (username, password),
            derived=_wire_credential_encodings(username, password),
        ),
    )
