"""A secret.store that outlives SETTLE raises in-Step and the Step continues.

The one test double is the LLM provider endpoint and a secret backend that
is held until the run returns. Everything else is the public path: the HTTP
SDK, a real sandbox, and context.store_secret.
"""

from __future__ import annotations

from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.queued_inference import execute_python_turn, written_report_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
    tool_call_outcomes,
)
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretOperationReceipt,
)
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.primitive.identities import CommandId

pytestmark = pytest.mark.contract_family("runtime.secrets")

_STALLING_NAME = "stalling-store"

_STORE_PROGRAM = execute_python_turn(
    "Storing a secret whose backend does not answer in time.",
    f"""from threading import Event
started = time.monotonic()
try:
    await workspace.secrets.store({_STALLING_NAME!r}, "value")
    observation = {{"raised": None, "code": None, "category": None, "summary": None}}
except OperationOutcomeUnknown as error:
    observation = {{
        "raised": type(error).__name__,
        "code": str(error.error.code),
        "category": str(error.error.category.value),
        "summary": error.error.developer.summary,
    }}
except Exception as error:
    failure = getattr(error, "error", None)
    observation = {{
        "raised": type(error).__name__,
        "code": str(getattr(failure, "code", "")),
        "category": str(getattr(getattr(failure, "category", None), "value", "")),
        "summary": str(
            getattr(getattr(failure, "developer", None), "summary", error)
        ),
    }}
listed = await workspace.secrets.list()
report = {{
    **observation,
    "later_ran": True,
    "listed_names": [row["name"] for row in listed],
}}
""",
)


def _stall_the_named_store(
    monkeypatch: pytest.MonkeyPatch,
    release: Event,
    entered: Event,
) -> None:
    original_set_batch = SecretOperationBackend.set_batch

    def set_or_stall(
        self: SecretOperationBackend,
        command_id: CommandId,
        fields: tuple[tuple[SecretBindingKey, str], ...],
    ) -> tuple[SecretOperationReceipt, ...]:
        if any(binding.name == _STALLING_NAME for binding, _value in fields):
            entered.set()
            release.wait()
        return original_set_batch(self, command_id, fields)

    monkeypatch.setattr(SecretOperationBackend, "set_batch", set_or_stall)


@pytest.mark.anyio
async def test_a_slow_secret_store_raises_inside_its_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir(parents=True, exist_ok=True)
    entered = Event()
    release = Event()
    _stall_the_named_store(monkeypatch, release, entered)
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_STORE_PROGRAM, written_report_turn()),
    ) as (client, _inference):
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                run = await execute_agent_program(
                    client,
                    "store against a held backend",
                    permissions=owned_context_permissions(),
                )
            assert entered.is_set()
        finally:
            release.set()

        report = await read_written_json_object(
            store_root,
            run.context_id,
            context="slow secret.store run output",
        )

        outcomes = await tool_call_outcomes(store_root, run)

        assert report["raised"] == "OperationOutcomeUnknown", report

        assert report["code"] == "syscall_ceiling_expired", report

        assert report["category"] == "timeout", report

        assert report["later_ran"] is True, report

        assert any((name == "workspace.secrets.store" for name, _status in outcomes)), (
            outcomes
        )

        assert ("workspace.secrets.list", "succeeded") in outcomes
