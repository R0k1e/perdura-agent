from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.http_app import (
    open_test_http_client,
    read_test_context_step_detail,
    read_test_context_steps,
)
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_turn,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

_PRIMITIVE_CODE = execute_python_turn(
    "Executing the requested step.",
    """import datetime
import os
import secrets
import time
import uuid
from perdura.abi.execution.context import ExecutionContextSettingsPatch

schema = await workspace.settings.schema()
settings_before = await workspace.settings.read()
updated = await workspace.settings.configure(
    ExecutionContextSettingsPatch(user_timezone="Asia/Shanghai"),
    reason="exercise the public settings Message path")
# sandbox is operator-owned and is not a field of the context settings patch.
try:
    await workspace.settings.configure(
        ExecutionContextSettingsPatch(sandbox="full"),
        reason="attempt to widen this Context's own reach")
    sandbox_refusal = "accepted"
except Exception as error:
    sandbox_refusal = type(error).__name__
settings_after = await workspace.settings.read()
secret_names = await workspace.secrets.list()
try:
    await workspace.secrets.store("scenario-secret")
    required_value = "accepted"
except TypeError:
    required_value = "refused before any call"
try:
    await workspace.secrets.store("scenario-secret", "scenario-value", "context")
    positional_store = "accepted"
except TypeError:
    positional_store = "refused before any call"
try:
    await workspace.secrets.store("scenario-secret", "scenario-value", scope="context")
    unsupported_scope = "accepted"
except TypeError:
    unsupported_scope = "refused before any call"
lineage = (await me.capabilities())["lineage"]
from perdura.abi.execution.syscall import OperationFailed
try:
    foreign = me.get(lineage[-2]["context_id"])
    await foreign.store_secret("foreign-secret", "foreign-value")
    foreign_owner = {"code": "accepted"}
except (AttributeError, OperationFailed):
    foreign_owner = {"code": "unavailable"}
stored = await workspace.secrets.store("scenario-secret", "scenario-value")
settings_docs = await man(me.get(me.context_id))
unknown_docs = await man("public-lifecycle-unknown-concept")

epoch = time.time()
monotonic_first = time.monotonic()
monotonic_second = time.monotonic()
perf_counter = time.perf_counter()
now = datetime.datetime.now(datetime.timezone.utc)
utc_now = datetime.datetime.utcnow()
random_bytes = os.urandom(7)
getrandom_bytes = os.getrandom(5) if hasattr(os, "getrandom") else b""
secret_bytes = secrets.token_bytes(9)
identifier = uuid.uuid4()
print("primitive-output-visible")

report = {
    "schema_reads_back": sorted(row["name"] for row in schema["fields"])
    == sorted(settings_before),
    "updated_reading": {"value": updated["user_timezone"]["value"], "scope": updated["user_timezone"]["scope"]},
    "required_value": required_value,
    "unsupported_scope": unsupported_scope,
    "foreign_owner": foreign_owner,
    "positional_store": positional_store,
    "stored_reference": type(stored).__name__,
    "updated_timezone": updated["user_timezone"]["value"],
    "sandbox_refusal": sandbox_refusal,
    "sandbox_unchanged": (
        settings_before["sandbox"] == settings_after["sandbox"]
    ),
    "secret_names": secret_names,
    "settings_docs_available": bool(settings_docs),
    "unknown_docs_visible": "public-lifecycle-unknown-concept" in unknown_docs,
    "epoch_positive": epoch > 0,
    "monotonic_increases": monotonic_second > monotonic_first,
    "perf_counter_positive": perf_counter > 0,
    "aware_now": now.tzinfo is not None,
    "utc_now_is_naive": utc_now.tzinfo is None,
    "random_lengths": [len(random_bytes), len(secret_bytes)],
    # Whether CPython exposes `os.getrandom` is decided when the interpreter is
    # built, not by this sandbox: `uv`'s managed CPython omits it where a system
    # build has it. So the behaviour to assert is that the call works when the
    # attribute is there, never that the attribute is there.
    "getrandom_matches_capability": len(getrandom_bytes)
    == (5 if hasattr(os, "getrandom") else 0),
    "uuid_version": identifier.version,
}
""",
)


async def _run(client: Client, task: str):
    created_result = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(created_result, Success), created_result
    result = await wait_for_context_completion(
        client, SDKContextId(created_result.unwrap().context_id)
    )
    assert isinstance(result, Success)
    return result.unwrap()


@pytest.mark.anyio
async def test_public_primitive_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        # The work Step reads `man` pages and prints, so its report is written
        # and returned by a Step of its own.
        store_root,
        monkeypatch,
        (_PRIMITIVE_CODE, written_report_turn()),
    ) as inference:
        async with open_test_http_client(store_root) as client:
            primitives = await _run(client, "exercise public primitive tools")

            primitive_steps = await read_test_context_steps(
                store_root, primitives.context_id
            )
            assert primitives.status is RunOutcomeStatus.RETURNED, (
                primitives.error,
                primitive_steps,
                [
                    await read_test_context_step_detail(
                        store_root, primitives.context_id, step.step_id
                    )
                    for step in primitive_steps
                ],
            )
            assert await read_written_json_object(
                store_root, primitives.context_id, context="primitive boundaries output"
            ) == {
                "schema_reads_back": True,
                "updated_reading": {"value": "Asia/Shanghai", "scope": "context"},
                # A write that exists at more than one scope names its scope by
                # keyword: neither refused call reached the kernel.
                "required_value": "refused before any call",
                "unsupported_scope": "refused before any call",
                "foreign_owner": {"code": "unavailable"},
                "positional_store": "refused before any call",
                "stored_reference": "OpaqueSecretRef",
                "updated_timezone": "Asia/Shanghai",
                # sandbox is operator-owned and is not a field of the context
                # settings patch. The value read back is the one the operator set.
                "sandbox_refusal": "ValidationError",
                "sandbox_unchanged": True,
                "secret_names": [],
                "settings_docs_available": True,
                "unknown_docs_visible": True,
                "epoch_positive": True,
                "monotonic_increases": True,
                "perf_counter_positive": True,
                "aware_now": True,
                "utc_now_is_naive": True,
                "random_lengths": [7, 9],
                "getrandom_matches_capability": True,
                "uuid_version": 4,
            }
            recorded_request_count = inference.request_count
            primitive_steps = await read_test_context_steps(
                store_root, primitives.context_id
            )
            primitive_step_detail = await read_test_context_step_detail(
                store_root, primitives.context_id, primitive_steps[0].step_id
            )
            primitive_operations = {
                (tool.name, tool.outcome)
                for step in primitive_steps
                for tool in step.tool_calls
            }
            assert ("workspace.settings.schema", "succeeded") in primitive_operations
            assert ("workspace.settings.read", "succeeded") in primitive_operations
            assert ("workspace.settings.configure", "succeeded") in primitive_operations
            assert ("workspace.secrets.list", "succeeded") in primitive_operations
            assert ("workspace.secrets.store", "succeeded") in primitive_operations
            assert primitive_step_detail.finish_reason == "tool_calls"
            assert inference.request_count == recorded_request_count


pytestmark = pytest.mark.contract_family("runtime.host")
