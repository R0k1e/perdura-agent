"""Native Context secret writes are finalized from their committed receipt.

One Instance holds two Contexts. The first Host leaves one Context's secret
write committed but not finalized; while it is down, the other Context gets a
secret write that is prepared but never committed. One restart recovers both.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import anyio
import pytest
from helpers.http_sdk_lane_app import (
    LaneHost,
    headers,
    open_lane_host,
    open_served_lane_host,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import json_object, observed_once
from perdura.abi.json import JsonObject
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.config.paths import (
    instance_secrets_dir,
    instance_secrets_operations_path,
)
from perdura.infra.persistence.security.secrets.factory import build_secret_backend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.secret_operation_recovery import SecretOperationRecovery
from perdura.primitive.identities import CommandId, ContextId
from perdura.primitive.secrets import SecretBackendKind

pytestmark = [
    pytest.mark.contract_family("public.api"),
    pytest.mark.xdist_group("interrupted-secret-write-recovers-at-startup"),
]

_OBSERVATION_KEY = "interrupted-secret-write-recovers-at-startup"

_SECRET_NAME = "SCOPED_TOKEN"  # pragma: allowlist secret


class _HostStoppedBeforeFinalizing(RuntimeError):
    """Stand for the Host stopping after the owner committed the binding."""


def _ledger(store_root: Path) -> SecretOperationBackend:
    return SecretOperationBackend(
        instance_secrets_operations_path(store_root),
        build_secret_backend(
            SecretBackendKind.LOCAL,
            instance_secrets_dir(store_root),
        ),
    )


def _bound_secret_names_in(document: dict[str, object]) -> frozenset[str]:
    fields = document["fields"]
    if not isinstance(fields, list):
        raise TypeError(
            "test_interrupted_secret_write_recovers_at_startup: settings "
            f"document has no field list; actual_type={type(fields).__name__!r}"
        )
    for field in fields:
        if not isinstance(field, dict) or field.get("key") != "secrets.locators":
            continue
        local_value = field["local_value"]
        if not isinstance(local_value, list):
            raise TypeError(
                "test_interrupted_secret_write_recovers_at_startup: "
                "local_value is not a list; "
                f"actual_type={type(local_value).__name__!r}"
            )
        return frozenset(
            str(entry["key"])
            for entry in local_value
            if isinstance(entry, dict) and entry.get("local_decision") == "bind"
        )
    raise KeyError(
        "test_interrupted_secret_write_recovers_at_startup: the secret "
        "locator field is absent"
    )


async def _bound_secret_names(
    host: LaneHost, context_id: ContextId, request_id: str
) -> frozenset[str]:
    response = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/settings",
        headers=headers(request_id),
    )
    assert response.status_code == 200, response.text
    return _bound_secret_names_in(response.json())


@contextmanager
def _observe_context_secret_recovery(
    monkeypatch: pytest.MonkeyPatch, context_ids: frozenset[ContextId]
) -> Iterator[anyio.Event]:
    """Set the event once startup recovery has run for every one of these Contexts."""
    completed = anyio.Event()
    recovered: set[ContextId] = set()
    recover_context = SecretOperationRecovery.recover_context

    async def observe_recovery(self: SecretOperationRecovery, owner: ContextId) -> None:
        await recover_context(self, owner)
        if owner in context_ids:
            recovered.add(owner)
        if recovered == context_ids:
            completed.set()

    with monkeypatch.context() as observation:
        observation.setattr(
            SecretOperationRecovery, "recover_context", observe_recovery
        )
        yield completed


async def _create_context(host: LaneHost, name: str) -> ContextId:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": name},
        headers=headers(f"create-{name}", f"create-{name}"),
    )
    assert created.status_code == 200, created.text
    return ContextId(created.json()["context_id"])


async def _two_interrupted_writes(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"

    def stop_before_finalizing(
        self: SecretOperationBackend,
        command_id: CommandId,
    ) -> None:
        del self
        raise _HostStoppedBeforeFinalizing(str(command_id))

    async def leave_pending_until_restart(
        self: SecretOperationRecovery,
        context_id: ContextId,
    ) -> None:
        del self, context_id

    with monkeypatch.context() as interrupted:
        interrupted.setattr(
            SecretOperationBackend,
            "mark_committed",
            stop_before_finalizing,
        )
        # Keep Context residency from closing the simulated crash window
        # while the first Host shuts down.
        interrupted.setattr(
            SecretOperationRecovery,
            "recover_context",
            leave_pending_until_restart,
        )
        async with open_served_lane_host(store_root) as host:
            aborted_context = await _create_context(host, "secret-recovery-abort")
            finalized_context = await _create_context(host, "secret-recovery-finalize")
            settings = await host.http.get(
                f"/ui-api/v1/contexts/{finalized_context}/settings",
                headers=headers("secret-recovery-finalize-settings-before"),
            )
            assert settings.status_code == 200, settings.text
            write = await host.http.patch(
                f"/ui-api/v1/contexts/{finalized_context}/secrets/{_SECRET_NAME}",
                json={
                    "expected_revision": settings.json()["revision"],
                    "decision": "bind",
                    "value": "committed-value",
                },
                headers=headers(
                    "secret-recovery-finalize-bind",
                    "secret-recovery-finalize-bind-key",
                ),
            )

    (committed,) = _ledger(store_root).pending_receipts()
    prepared = _ledger(store_root).set(
        CommandId("secret-recovery-abort-command"),
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=str(aborted_context),
            name=_SECRET_NAME,
        ),
        "never-committed-value",
    )
    pending_before = _ledger(store_root).pending_receipts()

    with _observe_context_secret_recovery(
        monkeypatch, frozenset({aborted_context, finalized_context})
    ) as recovery_completed:
        async with open_lane_host(store_root) as restarted:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await recovery_completed.wait()
            aborted_names = await _bound_secret_names(
                restarted, aborted_context, "secret-recovery-abort-settings"
            )
            finalized_names = await _bound_secret_names(
                restarted, finalized_context, "secret-recovery-finalize-settings-after"
            )
            pending_after = _ledger(store_root).pending_receipts()
            resolved = (
                None
                if committed.revision is None
                else _ledger(store_root).resolve(committed.binding, committed.revision)
            )
    return json_object(
        {
            "pending_after": len(pending_after),
            "abort": {
                "prepared_was_pending": prepared in pending_before,
                "recovered_names": sorted(aborted_names),
            },
            "finalize": {
                "write_status": write.status_code,
                "write_text": write.text,
                "committed_was_pending": committed in pending_before,
                "committed_revision_recorded": committed.revision is not None,
                "resolved": resolved,
                "recovered_names": sorted(finalized_names),
            },
        },
        context="secret recovery observations",
    )


async def _recovered(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _two_interrupted_writes(attempt_root, monkeypatch),
    )
    # The one restart left no write of either Context pending.
    assert observation["pending_after"] == 0
    read = observation[case]
    assert isinstance(read, dict), case
    return read


@pytest.mark.anyio
async def test_a_context_secret_prepared_but_never_committed_is_aborted_at_startup(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aborted = await _recovered(module_temp_root, monkeypatch, "abort")

    assert aborted["prepared_was_pending"] is True
    assert aborted["recovered_names"] == []


@pytest.mark.anyio
async def test_a_context_secret_committed_but_not_finalized_is_finalized_at_startup(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finalized = await _recovered(module_temp_root, monkeypatch, "finalize")

    assert finalized["write_status"] == 500, finalized["write_text"]
    assert finalized["committed_was_pending"] is True
    assert finalized["committed_revision_recorded"] is True
    assert finalized["resolved"] == "committed-value"
    assert finalized["recovered_names"] == [_SECRET_NAME]
