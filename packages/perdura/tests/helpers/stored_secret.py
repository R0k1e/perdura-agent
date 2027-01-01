"""What a test finds in a secret store, read the way the product reads it."""

from functools import partial

from perdura.app.secret_operations import SecretBindingKey, SecretOperationPort
from perdura.app.secret_reads import with_secrets
from perdura.primitive.identities import SecretRevision


async def stored_secret(
    backend: SecretOperationPort, key: SecretBindingKey, revision: SecretRevision
) -> str | None:
    return await with_secrets(partial(backend.resolve, key, revision))
