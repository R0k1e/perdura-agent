"""Instance secret consumption reads from the owner-scoped operation backend.

These tests pin the consumption contract: once an instance secret is committed
to the owner-scoped ``SecretOperationBackend`` under an INSTANCE binding, every
consumer path (the standalone resolver helper, ``SecretResolver``, and
``ConfigService``) reads the exact-revision plaintext from that single store.
There is no flat name-keyed catalog anymore.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.config_service import build_test_config_service
from perdura.app.config.service import (
    resolve_instance_secret_value,
    resolve_instance_secret_values,
)
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.instance.settings_models import (
    InstanceSecretBinding,
    InstanceSettingsState,
)
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import CommandId, SecretName

SECRET_NAME = "release_api_key"  # pragma: allowlist secret
SECRET_VALUE = "sk-instance-plaintext"  # pragma: allowlist secret


def _committed_instance_secret(
    tmp_path: Path,
    *,
    name: str = SECRET_NAME,
    value: str = SECRET_VALUE,
) -> tuple[SecretOperationBackend, InstanceState]:
    secrets_dir = tmp_path / "instance" / "secrets"
    secrets_dir.mkdir(parents=True)
    backend = SecretOperationBackend(
        secrets_dir / "operations.json",
        LocalSecretBackend(secrets_dir / "secrets.json"),
    )
    binding_key = SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.INSTANCE,
        owner_id=str(LOCAL_INSTANCE_ID),
        name=name,
    )
    receipt = backend.set(CommandId("cmd-instance-secret"), binding_key, value)
    backend.mark_committed(CommandId("cmd-instance-secret"))
    revision = receipt.revision
    if revision is None:
        raise AssertionError("SecretOperationBackend.set must return a revision")
    state = InstanceState(
        settings=InstanceSettingsState(
            secret_bindings=(
                InstanceSecretBinding(
                    binding_identity=derive_secret_binding_id(
                        CommandId(
                            "snapshot-fixture:test_instance_secret_consumption.py"
                        ),
                        SecretName(name),
                    ),
                    name=SecretName(name),
                    revision=revision,
                ),
            ),
        )
    )
    return backend, state


def test_resolve_instance_secret_value_reads_owner_scoped_store(tmp_path):
    backend, state = _committed_instance_secret(tmp_path)

    resolved = resolve_instance_secret_value(
        backend=backend,
        instance_state=state,
        name=SECRET_NAME,
    )

    assert resolved == SECRET_VALUE


def test_resolve_instance_secret_values_maps_all_bindings(tmp_path):
    backend, state = _committed_instance_secret(tmp_path)

    assert resolve_instance_secret_values(
        backend=backend,
        instance_state=state,
    ) == {SECRET_NAME: SECRET_VALUE}


def test_unbound_name_resolves_to_none(tmp_path):
    backend, state = _committed_instance_secret(tmp_path)

    assert (
        resolve_instance_secret_value(
            backend=backend,
            instance_state=state,
            name="absent_secret",
        )
        is None
    )


def test_secret_resolver_resolves_instance_secret_by_name(tmp_path):
    backend, state = _committed_instance_secret(tmp_path)
    resolver = SecretResolver(
        resolve_instance_secret=lambda name: resolve_instance_secret_value(
            backend=backend,
            instance_state=state,
            name=name,
        )
    )

    assert resolver.resolve(SECRET_NAME) == SECRET_VALUE


def test_secret_resolver_raises_for_unbound_name(tmp_path):
    backend, state = _committed_instance_secret(tmp_path)
    resolver = SecretResolver(
        resolve_instance_secret=lambda name: resolve_instance_secret_value(
            backend=backend,
            instance_state=state,
            name=name,
        )
    )

    with pytest.raises(ValueError, match=r"no committed owner binding"):
        resolver.resolve("absent_secret")


def test_config_service_read_secret_values_reads_owner_scoped_store(tmp_path):
    backend, state = _committed_instance_secret(tmp_path)
    service = build_test_config_service(
        tmp_path,
        secret_backend=backend,
        instance_state=lambda: state,
    )

    assert service.read_secret_values() == {SECRET_NAME: SECRET_VALUE}
    assert service.resolve_secret_value(SECRET_NAME) == SECRET_VALUE
    assert service.secret_configured(SECRET_NAME) is True
    assert service.resolve_secret_value("absent_secret") is None
