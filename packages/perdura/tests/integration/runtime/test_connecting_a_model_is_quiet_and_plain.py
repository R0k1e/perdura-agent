"""A model test reaches the provider library without its console output.

The connection test is the Setup and Settings path: the ordinary LiteLLM
provider, a local endpoint and an ``org/model`` name the library's own model
table does not know. Whatever the library reports reaches the standard logging
tree; nothing of it is written to the process's terminal.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.config_service import build_test_runtime_config
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    UNSTREAMED_ROUTE,
    QueuedInferenceServer,
    execute_python_turn,
    is_setup_provider_test_request,
    reserve_local_port,
)
from perdura.abi.plugin.provider import ProviderErrorCategory, ProviderErrorCode
from perdura.app.config.experiment import ExperimentConfig
from perdura.contracts.config.models import ModelEntryPatch
from perdura.contracts.dashboard.setup import ProviderTestRequest
from perdura.infra.config.sdk_environment import configure_host_sdk_environment
from perdura.infra.setup.provider_testing import ProviderSmokeTester
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.primitive.identities import ModelId

pytestmark = pytest.mark.contract_family("runtime.provider")

_ORG_MODEL_NAME = "stub/Stub-Model.v1"


def _tester() -> ProviderSmokeTester:
    return ProviderSmokeTester(
        plugin_registry=builtin_registry(),
        inference_config_reader=lambda: ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="configured-model",
            models={
                "configured-model": ModelConfig(
                    model_name="configured-model", provider="openai"
                )
            },
        ),
        read_secret_values=lambda: {},
    )


def _request(api_base: str) -> ProviderTestRequest:
    return ProviderTestRequest(
        model_entry=ModelEntryPatch(
            model_id=ModelId("stub-model-v1"),
            model_name=_ORG_MODEL_NAME,
            protocol="openai",
            api_base=api_base,
            api_key="local-test-key",  # pragma: allowlist secret
        )
    )


@pytest.mark.anyio
async def test_a_model_test_with_an_org_model_name_writes_nothing_to_the_terminal(
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The Host fixes the SDK's import settings at startup, before any request.
    configure_host_sdk_environment()
    tester = _tester()
    capfd.readouterr()
    with caplog.at_level(logging.DEBUG):
        with QueuedInferenceServer(
            (execute_python_turn("Answer the test.", 'return "ok"'),)
        ) as peer:
            answered = await tester.test_provider(
                _request(f"http://127.0.0.1:{peer.port}/v1")
            )
        refused = await tester.test_provider(
            _request(f"http://127.0.0.1:{reserve_local_port()}/v1")
        )
    written = capfd.readouterr()

    assert answered.ok, answered.message
    assert refused.ok is False
    assert written.out == ""
    assert written.err == ""
    assert any(record.name.startswith("LiteLLM") for record in caplog.records)


@pytest.mark.anyio
async def test_a_refused_connection_reads_as_unreachable_without_an_http_status() -> (
    None
):
    # A port reserved and released again: nothing listens, so a connect is refused.
    port = reserve_local_port()
    response = await _tester().test_provider(_request(f"http://127.0.0.1:{port}/v1"))

    assert response.ok is False
    assert response.error_code is ProviderErrorCode.TRANSPORT_FAILED
    failure = response.model_failure
    assert failure is not None
    assert failure.code is ProviderErrorCode.TRANSPORT_FAILED
    assert failure.category is ProviderErrorCategory.TRANSPORT
    assert failure.status is None
    assert failure.upstream is None
    assert failure.cause_type == ConnectionRefusedError.__name__
    assert failure.request_url == f"http://127.0.0.1:{port}/v1/chat/completions"


@pytest.mark.anyio
@pytest.mark.parametrize("native", [False, True], ids=["step", "native"])
async def test_connection_probes_offer_the_captured_host_runtime_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1" if native else "0")
    with QueuedInferenceServer(("provider ready", "saved default ready")) as peer:
        async with open_lane_host(tmp_path / "instance") as host:
            # The running Host owns one selection. Changes in its caller's
            # environment after startup must not change the probe's contract.
            monkeypatch.setenv(
                "PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "0" if native else "1"
            )
            entry = {
                "model_id": "probe-model",
                "model_name": _ORG_MODEL_NAME,
                "protocol": "openai",
                "api_base": f"http://127.0.0.1:{peer.port}{UNSTREAMED_ROUTE}/v1",
                "api_key": "local-test-key",  # pragma: allowlist secret
                "stream": False,
            }
            tested = await host.http.post(
                "/ui-api/v1/setup/provider/test",
                json={"model_entry": entry},
                headers=headers("probe-unsaved", "probe-unsaved"),
            )
            assert tested.status_code == 200, tested.text
            assert tested.json()["ok"] is True, tested.text
            assert tested.json()["output"] == "provider ready"

            saved = await host.http.post(
                "/ui-api/v1/setup/config",
                json={"models": {"default_model_id": "probe-model", "models": [entry]}},
                headers=headers("probe-save", "probe-save"),
            )
            assert saved.status_code == 200, saved.text
            completed = await host.http.post(
                "/ui-api/v1/setup/complete",
                headers=headers("probe-complete", "probe-complete"),
            )
            assert completed.status_code == 200, completed.text
            assert completed.json()["completed"] is True, completed.text

        assert peer.request_count == 2
        for payload in peer.received_payloads:
            assert is_setup_provider_test_request(payload)
            assert isinstance(payload, dict)
            (tool,) = payload["tools"]
            function = tool["function"]
            assert function["name"] == ("code" if native else "execute_python")
            assert function["parameters"]["required"] == ["code"]
            if native:
                assert "title" in function["parameters"]["properties"]
                assert payload.get("tool_choice") in (None, "auto")
            else:
                assert payload["tool_choice"] == "required"
                assert payload["parallel_tool_calls"] is False
