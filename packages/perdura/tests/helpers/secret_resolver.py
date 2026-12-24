"""A secret resolver over literal values."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.plugin_host.secret_resolver import SecretResolver


def secret_resolver_from_mapping(
    values: Mapping[str, str],
    *,
    bindings: Mapping[str, SecretBindingMetadata] | None = None,
) -> SecretResolver:
    return SecretResolver(
        resolve_instance_secret=values.get,
        binding_metadata=None if bindings is None else bindings.get,
    )
