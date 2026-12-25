"""Secrets the released v0.1.4 bound resolve on the upgraded store."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import anyio
import pytest
from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.config.paths import (
    instance_secrets_dir,
    instance_secrets_operations_path,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.context_residency import ContextResidencyCoordinator
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.secrets")]

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_secrets_1"


async def test_the_upgraded_host_keeps_bound_secrets_and_opens_no_context_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    context_id = ContextId(
        json.loads((_RELEASED / "identities.json").read_text())["context_id"]
    )
    store = LocalSecretBackend(instance_secrets_dir(root) / "secrets.json")

    def stored() -> set[str | None]:
        return {
            store.get(name)
            for name in store.list_names()
            if name.startswith("perdura-operation:")
        }

    assert stored() == {"fixture-context", "fixture-instance", "fixture-uncommitted"}
    receipts = instance_secrets_operations_path(root)
    assert receipts.exists()

    # Residency opens Contexts of its own; without it, only the deletion could.
    monkeypatch.setattr(
        ContextResidencyCoordinator, "run", lambda self: anyio.sleep_forever()
    )
    async with open_lane_host(root) as host:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while receipts.exists():
                await anyio.sleep(0.02)
        services = host_server_state(host.app).services
        runtime = services.runtime
        with pytest.raises(ContextRuntimeUnavailableError):
            await view_context(runtime.contexts, context_id)
        assert stored() == {"fixture-context", "fixture-instance"}

        state = await view_context(runtime.contexts, context_id)
        (bound,) = state.record.declarations.secret_bindings
        assert await runtime.contexts.read_secret_bindings(context_id) == (bound,)
        assert (
            SecretOperationBackend(store).resolve(
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind.CONTEXT,
                    owner_id=str(context_id),
                    name=str(bound.name),
                ),
                bound.revision,
            )
            == "fixture-context"
        )
        assert (
            services.settings.resolve_instance_secret(runtime, "SHARED_TOKEN")
            == "fixture-instance"
        )
