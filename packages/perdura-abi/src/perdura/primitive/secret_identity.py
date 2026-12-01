"""The exact named binding spelling accepted by the secret store."""

from perdura.primitive.identities import SecretName


def canonical_secret_name(value: str) -> SecretName:
    name = value.strip()
    if not name:
        raise ValueError("Secret binding name must be non-empty")
    return SecretName(name)
