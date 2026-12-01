"""Plaintext resolution of config-layer secret references.

Config stores an EnvRef in place of a secret value; only this adapter boundary
turns a reference back into plaintext.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.primitive.secrets import EnvRef


def resolve_optional_env_ref(
    reference: EnvRef | None,
    values: Mapping[str, str],
) -> str | None:
    """Resolve one configured reference only at the plaintext adapter boundary."""

    if reference is None:
        return None
    value = values.get(reference.env_name)
    return value or None
