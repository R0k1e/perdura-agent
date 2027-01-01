"""A Host killed inside a secret rotation leaves exactly one secret in force.

A rotation stores its value, commits the command naming it, then deletes the
value it replaced. The Host is killed after each of the first two; the next one
resolves the committed secret, deletes the other value and accepts the same
request again.
"""

from __future__ import annotations

import asyncio
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.stored_secret import stored_secret
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.config.paths import (
    instance_secrets_dir,
    instance_secrets_operations_path,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_NAME = "SCOPED_TOKEN"  # pragma: allowlist secret
_FIRST = "first-fake-credential-value"
_SECOND = "second-fake-credential-value"


async def _create_context(host: LaneHost) -> ContextId:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": "secret-owner"},
        headers=headers("create-owner", "create-owner"),
    )
    assert created.status_code == 200, created.text
    return ContextId(created.json()["context_id"])


async def _write(
    host: LaneHost, context_id: ContextId, value: str, revision: int, key: str
) -> int:
    response = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/{_NAME}",
        json={"expected_revision": revision, "decision": "bind", "value": value},
        headers=headers(key, key),
    )
    assert response.status_code == 200, response.text
    return response.json()["revision"]


def _rotating_host(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        async with open_lane_host(root) as host:
            context_id = await _create_context(host)
            settings = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/settings", headers=headers("read")
            )
            before = settings.json()["revision"]
            revision = await _write(host, context_id, _FIRST, before, "first-write")
            method = "set" if cut == "value-stored" else "delete"
            original = getattr(SecretOperationBackend, method)

            def cut_the_host(self: SecretOperationBackend, *arguments: object) -> None:
                if cut == "value-stored":
                    original(self, *arguments)
                hold_host_at_cut(
                    connection, f"{context_id} {before} {revision}".encode()
                )

            setattr(SecretOperationBackend, method, cut_the_host)
            await _write(host, context_id, _SECOND, revision, "second-write")

    asyncio.run(run())


def _stored_values(root: Path) -> set[str]:
    store = LocalSecretBackend(instance_secrets_dir(root) / "secrets.json")
    return {
        value
        for name in store.list_names()
        if name.startswith("perdura-operation:")
        and (value := store.get(name)) is not None
    }


async def _committed_value(host: LaneHost, root: Path, context_id: ContextId) -> str:
    state = await view_context(
        host_server_state(host.app).services.runtime.contexts, context_id
    )
    (binding,) = state.record.declarations.secret_bindings
    value = await stored_secret(
        SecretOperationBackend(
            LocalSecretBackend(instance_secrets_dir(root) / "secrets.json")
        ),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=str(context_id),
            name=_NAME,
        ),
        binding.revision,
    )
    assert value is not None
    return value


@pytest.mark.parametrize(
    ("cut", "in_force"), (("value-stored", _FIRST), ("committed", _SECOND))
)
async def test_a_killed_rotation_keeps_the_committed_secret_and_drops_the_other(
    tmp_path: Path, cut: str, in_force: str
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    evidence = await kill_host_at_cut(_rotating_host, root, cut)
    owner, before, revision = evidence.decode().split()
    context_id = ContextId(owner)
    assert _stored_values(root) == {_FIRST, _SECOND}
    receipts = instance_secrets_operations_path(root)
    receipts.write_text("{}")

    async with open_lane_host(root) as host:
        assert await _committed_value(host, root, context_id) == in_force
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while receipts.exists():
                await anyio.sleep(0.02)
        assert _stored_values(root) == {in_force}
        assert await _committed_value(host, root, context_id) == in_force

        for _attempt in range(2):
            await _write(host, context_id, _SECOND, int(revision), "second-write")
            assert _stored_values(root) == {_SECOND}
            assert await _committed_value(host, root, context_id) == _SECOND
        await _write(host, context_id, _FIRST, int(before), "first-write")
        assert _stored_values(root) == {_SECOND}

    secrets_dir = instance_secrets_dir(root)
    disclosed = [
        path
        for path in root.rglob("*")
        if path.is_file()
        and not path.is_relative_to(secrets_dir)
        and any(value.encode() in path.read_bytes() for value in (_FIRST, _SECOND))
    ]
    assert disclosed == []
