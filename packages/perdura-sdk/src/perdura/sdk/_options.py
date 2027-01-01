"""Request options every Public capability stamps on its calls."""

from __future__ import annotations

from uuid import uuid4

from perdura.sdk._generated.client_types import (
    ClientCallOptions,
    IdempotencyKey,
    RequestId,
)


def stamped_options(configured: ClientCallOptions | None) -> ClientCallOptions:
    return (
        configured
        if configured is not None
        else ClientCallOptions(request_id=RequestId(str(uuid4())))
    )


def keyed_options(
    configured: ClientCallOptions | None, key: IdempotencyKey
) -> ClientCallOptions:
    return stamped_options(configured).model_copy(update={"idempotency_key": key})
