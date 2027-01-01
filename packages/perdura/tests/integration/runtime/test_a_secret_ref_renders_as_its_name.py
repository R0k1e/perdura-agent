"""A bound OpaqueSecretRef renders as ${perdura.secret:name} on the Agent path.

One CodeRun stores a distinctive token, binds the returned reference, prints
it, and lists the names in force; the next request of the inference reads
that printed output, and the Dashboard records the store call's reference.
Neither surface, nor the list rows, nor the final value carries the stored
plaintext.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.http_app import read_test_context_step_context, read_test_context_steps
from helpers.json_narrowing import as_dict, as_list
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    scripted_agent_host,
)
from perdura.abi.plugin.security import secret_placeholder
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_SECRET_NAME = "svc"  # pragma: allowlist secret
_STORED_TOKEN = "s3cret-token"  # pragma: allowlist secret
_PLACEHOLDER = secret_placeholder(_SECRET_NAME)

_STORE_AND_LIST = execute_python_turn(
    "Storing a secret and listing the names in force.",
    f"""ref = await workspace.secrets.store({_SECRET_NAME!r}, {_STORED_TOKEN!r})
nested = {{"k": ref}}
print(ref, nested)
names = await workspace.secrets.list()""",
)

_READ_THE_REF = execute_python_turn(
    "Reading the bound reference and listed names.",
    f"""report = {{
    "ref_type": type(ref).__name__,
    "ref_str": str(ref),
    "listed": [
        {{"name": row["name"], "reference": row["reference"], "context_id": row["origin"]["context_id"]}}
        for row in names
        if row["name"] == {_SECRET_NAME!r}
    ],
}}""",
)

_RETURN_REPORT = execute_python_turn(
    "Returning what the previous CodeRun recorded.",
    return_expression("report"),
)


def _surface_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


@pytest.mark.anyio
async def test_a_bound_secret_ref_renders_as_its_placeholder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_STORE_AND_LIST, _READ_THE_REF, _RETURN_REPORT),
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(
                client,
                "a secret ref renders as its name",
                permissions=owned_context_permissions(),
            )
        # The final value's reply ends the inference without a scripted turn.
        assert inference.request_count == 4

        context_id = ContextId(run.context_id)
        steps = await read_test_context_steps(store_root, context_id)
        assert [step.status for step in steps] == [
            "succeeded",
            "succeeded",
            "succeeded",
        ]

        report = as_dict(run.output, description="the final value")
        assert report["ref_type"] == "OpaqueSecretRef"
        assert report["ref_str"] == _PLACEHOLDER
        listed = as_list(report["listed"], description="listed rows")
        assert listed == [
            {
                "name": _SECRET_NAME,
                "context_id": str(run.context_id),
                "reference": {"kind": "opaque_secret_ref", "name": _SECRET_NAME},
            }
        ]

        try:
            context = await read_test_context_step_context(
                store_root, context_id, steps[1].step_id
            )
        except httpx.HTTPStatusError as error:
            raise AssertionError(error.response.text) from error
        (printed,) = (
            message.content
            for message in context.full_context
            if message.role.value == "tool"
            and isinstance(message.content, str)
            and str(steps[0].step_id) in message.content
        )
        assert _PLACEHOLDER in printed, printed

        store_calls = [
            call
            for step in steps
            for call in step.tool_calls
            if call.name == "workspace.secrets.store"
        ]
        assert store_calls
        # The operation returns the typed reference. Its call shows the
        # placeholder that the Agent can use in code.
        call, operation = sorted(store_calls, key=lambda item: not item.tool_call)
        assert call.tool_call and not operation.tool_call
        assert operation.parent_operation_id == call.operation_id
        assert json.loads(call.result_excerpt) == _PLACEHOLDER
        assert json.loads(operation.result_excerpt) == {
            "kind": "opaque_secret_ref",
            "name": _SECRET_NAME,
        }

        list_calls = [
            call
            for step in steps
            for call in step.tool_calls
            if call.name == "workspace.secrets.list"
        ]
        assert list_calls
        surfaces = (
            report,
            printed,
            [call.result_excerpt for call in (*store_calls, *list_calls)],
            listed,
        )
        stored_plaintext = _STORED_TOKEN
        assert stored_plaintext not in _surface_text(surfaces)
