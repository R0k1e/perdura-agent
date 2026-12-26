"""Host secret backend factory.

Maps a SecretBackendKind to a concrete ISecretBackend, keeping backend
selection a configuration concern (dictionary dispatch, no branching).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from perdura.infra.config.paths import KEYRING_INDEX_FILENAME
from perdura.infra.persistence.security.secrets.backend import (
    ISecretBackend,
    LocalSecretBackend,
)
from perdura.infra.persistence.security.secrets.keyring_backend import (
    KeyringSecretBackend,
)
from perdura.primitive.secrets import SecretBackendKind

LOCAL_SECRETS_FILENAME = "secrets.json"

_BUILDERS: dict[SecretBackendKind, Callable[[Path], ISecretBackend]] = {
    SecretBackendKind.LOCAL: lambda secrets_dir: LocalSecretBackend(
        secrets_dir / LOCAL_SECRETS_FILENAME
    ),
    SecretBackendKind.KEYRING: lambda secrets_dir: KeyringSecretBackend(
        secrets_dir / KEYRING_INDEX_FILENAME
    ),
}


def build_secret_backend(kind: SecretBackendKind, secrets_dir: Path) -> ISecretBackend:
    """Construct the configured secret backend rooted at secrets_dir."""
    return _BUILDERS[kind](secrets_dir)


__all__ = [
    "build_secret_backend",
]
