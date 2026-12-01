"""Current File sources for Email TLS, independently of account authority."""

from contextlib import AbstractAsyncContextManager
from typing import Protocol

from perdura.abi.plugin.email import AdmittedEmailCertificate, EmailExecutionOwner


class EmailCertificateSourcePort(Protocol):
    def prepare(
        self, execution: EmailExecutionOwner, path: str
    ) -> AbstractAsyncContextManager[AdmittedEmailCertificate]: ...
