"""Mail server defaults for address-based onboarding."""

from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from threading import Lock

from perdura.abi.execution.agent_failure import TOOL_ARGUMENT_INVALID
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.syscall import (
    OperationFailed,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.email import EmailSecurity
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
)
from pydantic import BaseModel, ConfigDict


@dataclass(frozen=True)
class _Provider:
    imap_host: str
    smtp_host: str
    password_hint: str
    imap_port: int = 993
    imap_security: EmailSecurity = EmailSecurity.TLS
    smtp_port: int = 587
    smtp_security: EmailSecurity = EmailSecurity.STARTTLS

    def fields(self, address: str) -> dict[str, object]:
        return {
            "imap_host": self.imap_host,
            "imap_port": self.imap_port,
            "imap_security": self.imap_security.value,
            "smtp_host": self.smtp_host,
            "smtp_port": self.smtp_port,
            "smtp_security": self.smtp_security.value,
            "username": address,
        }


class _UsernameForm(StrEnum):
    ADDRESS = "%EMAILADDRESS%"
    LOCAL_PART = "%EMAILLOCALPART%"


class _SnapshotServer(BaseModel):
    model_config = ConfigDict(frozen=True)

    host: str
    port: int
    security: EmailSecurity
    username: _UsernameForm


class _SnapshotProvider(BaseModel):
    model_config = ConfigDict(frozen=True)

    imap: _SnapshotServer
    smtp: _SnapshotServer

    def fields(self, address: str) -> dict[str, object]:
        return {
            "imap_host": self.imap.host,
            "imap_port": self.imap.port,
            "imap_security": self.imap.security.value,
            "smtp_host": self.smtp.host,
            "smtp_port": self.smtp.port,
            "smtp_security": self.smtp.security.value,
            "username": address.rpartition("@")[0]
            if self.imap.username == _UsernameForm.LOCAL_PART
            else address,
        }


class _Snapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    domains: dict[str, _SnapshotProvider]


_SNAPSHOT_LOCK = Lock()


@cache
def _load_snapshot() -> _Snapshot:
    resource = Path(__file__).with_name("ispdb_snapshot.json")
    return _Snapshot.model_validate_json(resource.read_bytes())


_GOOGLE = _Provider(
    "imap.gmail.com",
    "smtp.gmail.com",
    "Create an app password in your Google Account after enabling 2-Step Verification.",
)
_QQ = _Provider(
    "imap.qq.com", "smtp.qq.com", "Get an authorization code from QQ Mail settings."
)
_ICLOUD = _Provider(
    "imap.mail.me.com",
    "smtp.mail.me.com",
    "Create an app-specific password in your Apple Account.",
)
_MAILBOX_CODE = "Get an authorization code from your mailbox settings."

_PROVIDERS = {
    "gmail.com": _GOOGLE,
    "googlemail.com": _GOOGLE,
    "qq.com": _QQ,
    "foxmail.com": _QQ,
    "163.com": _Provider(
        "imap.163.com",
        "smtp.163.com",
        _MAILBOX_CODE,
        smtp_port=465,
        smtp_security=EmailSecurity.TLS,
    ),
    "126.com": _Provider(
        "imap.126.com",
        "smtp.126.com",
        _MAILBOX_CODE,
        smtp_port=465,
        smtp_security=EmailSecurity.TLS,
    ),
    "icloud.com": _ICLOUD,
    "me.com": _ICLOUD,
    "mac.com": _ICLOUD,
    "yahoo.com": _Provider(
        "imap.mail.yahoo.com",
        "smtp.mail.yahoo.com",
        "Create an app password in Yahoo account security.",
    ),
}
_MICROSOFT_ADDRESSES = frozenset({"outlook.com", "hotmail.com", "live.com", "msn.com"})
_MICROSOFT_HOSTS = ("office365.com", "outlook.com", "outlook.office.com")


def is_microsoft_mail_host(value: object) -> bool:
    if not isinstance(value, str):
        return False
    host = value.strip().lower().rstrip(".")
    return any(
        host == domain or host.endswith(f".{domain}") for domain in _MICROSOFT_HOSTS
    )


def _invalid_setup(sentence: str, *, details: JsonObject) -> OperationFailed:
    return OperationFailed(
        expected_syscall_error(
            sentence,
            category=SyscallErrorCategory.VALIDATION,
            code=SyscallErrorCode(TOOL_ARGUMENT_INVALID),
            summary=sentence,
            details=details,
        )
    )


def _mailbox_domain(address: object) -> str:
    return (
        address.strip().lower().rpartition("@")[2] if isinstance(address, str) else ""
    )


def is_microsoft_mailbox(fields: dict[str, object]) -> bool:
    return _mailbox_domain(fields.get("email_address")) in (
        _MICROSOFT_ADDRESSES
    ) or is_microsoft_mail_host(fields.get("imap_host"))


def email_setup_fields(fields: dict[str, object]) -> dict[str, object]:
    fields = {
        key: value
        for key, value in fields.items()
        if key not in ("sign_in_kind", MICROSOFT_SIGN_IN_FIELD, MICROSOFT_REFRESH_FIELD)
    }
    address = fields.get("email_address")
    domain = _mailbox_domain(address)
    if is_microsoft_mailbox(fields):
        return {
            key: fields[key] for key in ("email_address", "imap_host") if key in fields
        }
    provider = _PROVIDERS.get(domain)
    if not isinstance(address, str) or not domain:
        return fields
    if provider is None:
        # Serialize cache misses. A failed load is retried on the next lookup.
        with _SNAPSHOT_LOCK:
            snapshot_provider = _load_snapshot().domains.get(domain)
        # The setup descriptor uses one username for both servers.
        if (
            snapshot_provider is None
            or snapshot_provider.imap.username != snapshot_provider.smtp.username
        ):
            return fields
        return {**snapshot_provider.fields(address.strip()), **fields}
    if "password" not in fields:
        raise _invalid_setup(
            f"A mailbox password is required. {provider.password_hint}",
            details={"field": "password", "hint": provider.password_hint},
        )
    return {**provider.fields(address.strip()), **fields}
