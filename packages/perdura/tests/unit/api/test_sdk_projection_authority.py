from __future__ import annotations

import sys

import anyio
import pytest
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.context import ExecutionContextSettingsPatch
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.sdk import ContextCreateRequest
from perdura.sdk import UsageMetrics as PublicUsageMetrics
from pydantic import ValidationError


@pytest.mark.parametrize("count", [None, 0, 12])
def test_generated_usage_round_trip_preserves_unknown_counts(count: int | None) -> None:
    usage = PublicUsageMetrics(
        input_tokens=count,
        cached_input_tokens=count,
        cache_write_input_tokens=count,
        output_tokens=count,
        total_tokens=count,
        reasoning_tokens=count,
    )
    observed = PublicUsageMetrics.model_validate_json(usage.model_dump_json())
    assert observed == usage
    payload = observed.model_dump(mode="json")
    assert (
        payload["input_tokens"],
        payload["cached_input_tokens"],
        payload["cache_write_input_tokens"],
        payload["output_tokens"],
        payload["total_tokens"],
        payload["reasoning_tokens"],
    ) == (count,) * 6
    assert observed.total_cost == 0.0


@pytest.mark.parametrize("field", ["permissions", "network", "always_allow"])
def test_context_create_rejects_caller_stamped_authority(field: str) -> None:
    extra: object = False if field != "permissions" else {"rules": []}
    with pytest.raises(ValidationError) as refused:
        ContextCreateRequest.model_validate(
            {
                "goal": "permission input boundary",
                "spec": {
                    "model_id": "fixture",
                    "mcp_servers": [],
                    field: extra,
                },
            }
        )
    assert any(
        issue["type"] == "extra_forbidden" and field in issue["loc"]
        for issue in refused.value.errors()
    )


def test_context_create_accepts_sandbox_and_approval() -> None:
    created = ContextCreateRequest.model_validate(
        {
            "goal": "permission input boundary",
            "spec": {
                "model_id": "fixture",
                "mcp_servers": [],
                "sandbox": SandboxMode.WORKSPACE_WRITE.value,
                "approval": ApprovalPolicy.ON_REQUEST.value,
            },
        }
    )
    assert created.spec.sandbox is not None
    assert created.spec.sandbox.value == SandboxMode.WORKSPACE_WRITE.value
    assert created.spec.approval is not None
    assert created.spec.approval.value == ApprovalPolicy.ON_REQUEST.value


@pytest.mark.parametrize(
    "field", ["sandbox", "approval", "network", "always_allow", "permissions"]
)
def test_an_agent_settings_patch_cannot_write_sandbox_authority(field: str) -> None:
    with pytest.raises(ValidationError) as refused:
        ExecutionContextSettingsPatch.model_validate({field: "workspace-write"})
    assert any(
        issue["type"] == "extra_forbidden" and field in issue["loc"]
        for issue in refused.value.errors()
    )


def test_usage_properties_distinguish_unknown_counts_from_zero() -> None:
    assert UsageMetrics().uncached_input_tokens is None
    assert UsageMetrics().cache_hit_rate is None
    usage = UsageMetrics(input_tokens=12, cached_input_tokens=3)
    assert usage.uncached_input_tokens == 9
    assert usage.cache_hit_rate == 0.25
    assert UsageMetrics(input_tokens=12).uncached_input_tokens == 12


@pytest.mark.anyio
async def test_generated_models_build_at_their_public_use_boundary() -> None:
    completed = await anyio.run_process(
        [
            sys.executable,
            "-c",
            """
import concurrent.futures
from pydantic import ValidationError
from perdura.sdk import ContextCreateRequest
payload = {'goal': 'hello', 'spec': {'model_id': 'fixture', 'mcp_servers': []}}
def round_trip(_):
    value = ContextCreateRequest.model_validate(payload)
    assert ContextCreateRequest.model_validate_json(value.model_dump_json()) == value
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as workers:
    list(workers.map(round_trip, range(8)))
try:
    ContextCreateRequest.model_validate({'goal': 123, 'spec': payload['spec']})
except ValidationError:
    pass
else:
    raise AssertionError('invalid goal accepted')
""",
        ],
        check=False,
        env=subprocess_environment(),
    )
    assert completed.returncode == 0, completed.stderr
