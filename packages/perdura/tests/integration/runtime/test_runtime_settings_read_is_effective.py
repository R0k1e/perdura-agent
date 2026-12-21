"""`workspace.settings.read()` reports the settings an admitted Run uses.

Each test reads the native Context settings surface from a real Step. The Host
is composed from an Instance `config.yml` overlay whose compute budget differs
from the shipped default, and an earlier Host lifetime stated an Instance
sandbox other than the default, so both values can only come from what the Host
enforces.

One Host serves two Runs. The first reads the started values before anything
else is patched. Then the personal Context's timezone is patched. Sandbox is
instance-only: a context statement is not a control, so the second Run still
reads the instance sandbox. That Run states its own timezone, reads, releases
it, and reads again.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.host"),
    pytest.mark.xdist_group("runtime-settings-read-is-effective"),
]

_OBSERVATION_KEY = "runtime-settings-read-is-effective"
_COMPUTE_BUDGET_SECONDS = 47.0
_BOOTSTRAP_SANDBOX = SandboxMode.FULL_ACCESS
_INSTANCE_OVERLAY = f"""runtime:
  step_execution:
    runtime_operation_timeout_seconds: {_COMPUTE_BUDGET_SECONDS}
"""

_CONTEXT_TIMEZONE = "Europe/Paris"
_RUN_TIMEZONE = "Asia/Tokyo"

_STATE_RUN_SCOPE_CODE = execute_python_turn(
    "Stating this Run Context's own timezone.",
    f"""from perdura.abi.execution.context import ExecutionContextSettingsPatch

await workspace.settings.configure(
    ExecutionContextSettingsPatch(user_timezone="{_RUN_TIMEZONE}"),
    reason="state a Run Context setting",
)""",
)

_RELEASE_RUN_SCOPE_CODE = execute_python_turn(
    "Releasing this Run Context's own timezone.",
    """from perdura.abi.execution.context import (
    ExecutionContextSettingsPatch,
    ExecutionSettingField,
)

await workspace.settings.configure(
    ExecutionContextSettingsPatch(
        reset_fields=[ExecutionSettingField.USER_TIMEZONE]
    ),
    reason="release the Run Context setting",
)""",
)

_READ_SETTINGS = """schema = await workspace.settings.schema()
readings = await workspace.settings.read()
values = readings
reading = {
    "schema_fields": sorted(row["name"] for row in schema["fields"]),
    "model_choices": next(
        row["choices"]
        for row in schema["fields"]
        if row["name"] == "default_model_id"
    ),
    "agent_writable": sorted(
        row["name"] for row in schema["fields"] if row["agent_write"]
    ),
    "values": values,
}
"""


def _turns():
    """Build result writers after the Host execution path has been selected."""
    read_and_report = execute_python_turn(
        "Reading the Context settings surface.",
        _READ_SETTINGS + 'report = {"read": reading}\n' + written_report_return(),
    )
    read_stated = execute_python_turn(
        "Reading the Context settings surface with this Run's timezone stated.",
        _READ_SETTINGS + "stated_reading = reading\n",
    )
    read_released = execute_python_turn(
        "Reading the Context settings surface after the release.",
        _READ_SETTINGS
        + 'report = {"stated": stated_reading, "released": reading}\n'
        + written_report_return(),
    )
    return (
        read_and_report,
        _STATE_RUN_SCOPE_CODE,
        read_stated,
        _RELEASE_RUN_SCOPE_CODE,
        read_released,
    )


def _headers(key: str) -> dict[str, str]:
    return {"X-Request-ID": key, "Idempotency-Key": key}


async def _patch_personal_context(
    dashboard: httpx.AsyncClient,
    *,
    key: str,
    patch: dict[str, object],
) -> None:
    personal_response = await dashboard.get("/ui-api/v1/personal-context")
    assert personal_response.status_code == 200, personal_response.text
    context_id = personal_response.json()["context_id"]
    settings_response = await dashboard.get(
        f"/ui-api/v1/contexts/{context_id}/settings"
    )
    assert settings_response.status_code == 200, settings_response.text
    settings = settings_response.json()
    response = await dashboard.patch(
        f"/ui-api/v1/contexts/{context_id}/settings",
        json={"expected_revision": settings["revision"], "patch": patch},
        headers=_headers(key),
    )
    assert response.status_code == 200, response.text


async def _run_and_read_report(
    store_root: Path,
    app: object,
    client: Client,
    *,
    key: str,
) -> JsonObject:
    started_result = await client.contexts.create(
        ContextCreateRequest(
            instructions="read the effective runtime settings",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{key}"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    execution_state = await wait_for_context_state(
        host_server_state(app),
        context_id=str(started.context_id),
        predicate=lambda snapshot: bool(snapshot.runs)
        and (
            snapshot.runs[-1].phase is RunPhase.SUCCEEDED
            or snapshot.runs[-1].phase in {RunPhase.FAILED, RunPhase.CANCELLED}
        ),
        what="Context execution to reach SUCCEEDED",
    )
    assert execution_state.runs[-1].phase is RunPhase.SUCCEEDED, execution_state.runs[
        -1
    ]
    result = await wait_for_context_completion(client, ContextId(started.context_id))
    assert isinstance(result, Success), result
    run = result.unwrap()
    assert run.status is RunOutcomeStatus.RETURNED, run.error
    return await read_written_json_object(
        store_root, run.context_id, context="runtime settings report"
    )


async def _state_instance_sandbox(store_root: Path) -> None:
    """Commit the Instance sandbox in a Host lifetime that ends before the read."""

    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as dashboard:
            response = await dashboard.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"sandbox": _BOOTSTRAP_SANDBOX.value}},
                headers=_headers("settings-instance-sandbox"),
            )
            assert response.status_code == 200, response.text


async def _two_runs(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    store_root.mkdir()
    (store_root / "config.yml").write_text(_INSTANCE_OVERLAY, encoding="utf-8")
    await _state_instance_sandbox(store_root)
    async with scripted_inference(store_root, monkeypatch, _turns()):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with (
                httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as dashboard,
                Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=http_app_token(app),
                ) as client,
            ):
                bootstrap = await _run_and_read_report(
                    store_root, app, client, key="settings-bootstrap"
                )
                await _patch_personal_context(
                    dashboard,
                    key="settings-scopes-context",
                    patch={
                        "profile": {"user_timezone": _CONTEXT_TIMEZONE},
                    },
                )
                scoped = await _run_and_read_report(
                    store_root, app, client, key="settings-scopes"
                )
    return {
        "bootstrap": bootstrap["read"],
        "stated": scoped["stated"],
        "released": scoped["released"],
    }


async def _reading(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> tuple[dict[str, object], dict[str, object]]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _two_runs(attempt_root, monkeypatch),
    )
    report = observation[name]
    assert isinstance(report, dict), name
    values = report["values"]
    assert isinstance(values, dict), name
    return dict(report), dict(values)


@pytest.mark.anyio
async def test_read_returns_bootstrap_and_run_context_values(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, values = await _reading(module_temp_root, monkeypatch, "bootstrap")

    assert sorted(values) == report["schema_fields"]
    assert values["code_program_timeout_seconds"] == _COMPUTE_BUDGET_SECONDS
    assert values["sandbox"] == _BOOTSTRAP_SANDBOX.value
    assert values["default_model_id"] == SCRIPTED_MODEL_ID
    models = values["models"]
    assert isinstance(models, list)
    model_choices = report["model_choices"]
    assert isinstance(model_choices, list)
    assert models == model_choices
    assert SCRIPTED_MODEL_ID in model_choices
    assert all(isinstance(model_id, str) for model_id in model_choices)
    assert "locale" not in values
    assert report["agent_writable"] == [
        "default_model_id",
        "operation_timeout",
        "progress_reminder",
        "user_timezone",
    ]


@pytest.mark.anyio
async def test_read_returns_instance_context_and_run_context_values(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, values = await _reading(module_temp_root, monkeypatch, "stated")

    # Sandbox is instance-only. A context statement is not a control, so the
    # stated run still reads the instance sandbox.
    assert values["sandbox"] == _BOOTSTRAP_SANDBOX.value
    assert values["user_timezone"] == _RUN_TIMEZONE
    assert values["default_model_id"] == SCRIPTED_MODEL_ID
    assert values["code_program_timeout_seconds"] == _COMPUTE_BUDGET_SECONDS
    assert sorted(values) == report["schema_fields"]


@pytest.mark.anyio
async def test_releasing_a_run_context_field_reads_the_parent_context_value(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _report, values = await _reading(module_temp_root, monkeypatch, "released")

    assert values["user_timezone"] == _CONTEXT_TIMEZONE
