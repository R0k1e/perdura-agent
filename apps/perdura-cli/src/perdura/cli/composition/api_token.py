"""Bind owner CLI commands to the one Instance API credential authority."""

from pathlib import Path
from uuid import uuid4

import anyio
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.instance_lock import (
    instance_lock_path,
    read_instance_lock_holder,
)
from perdura.sdk import Client, IdempotencyKey
from returns.result import Failure


def ensure_api_token_path(*, instance_root: Path) -> Path:
    authority = InstanceApiToken(instance_root)
    authority.ensure()
    return authority.path


def rotate_api_token(*, instance_root: Path) -> Path:
    authority = InstanceApiToken(instance_root)
    holder = read_instance_lock_holder(instance_lock_path(instance_root))
    if holder is None or holder.listen_origin is None:
        raise ValueError("Start the Instance Host before rotating its credential.")
    anyio.run(_rotate_on_host, holder.listen_origin, authority.read())
    return authority.path


async def _rotate_on_host(origin: str, token: str) -> None:
    async with Client.connect(origin, token=token, timeout=30) as client:
        result = await client.rotate_api_token(
            idempotency_key=IdempotencyKey(uuid4().hex)
        )
    if isinstance(result, Failure):
        raise ValueError("The running Host could not rotate its credential.")
