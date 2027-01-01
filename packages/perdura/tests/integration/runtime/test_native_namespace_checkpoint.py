"""A native namespace keeps the values its checkpoint can restore."""

import json
from pathlib import Path

import pytest
import yaml
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneBufferOverLimitOmission,
)
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import context_namespace_root
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationDiskManifest,
)
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The scripted program creates data within a test instance and reads its restored namespace.",
)
@pytest.mark.anyio
async def test_native_checkpoint_omits_only_the_oversized_value_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit_bytes = 4 * 1024 * 1024
    instance_config_path(tmp_path).write_text(
        yaml.safe_dump({"runtime": {"security": {"rlimit_fsize_mb": 4.0}}}),
        encoding="utf-8",
    )
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Bind values.", f'blob = bytearray({2 * limit_bytes})\nsmall = "kept"'
            ),
            "Bound.",
            code_tool_turn("Check restored values.", '(small, "blob" in globals())'),
            "Checked.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Bind the values")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: snapshot.namespace_view is not None,
                what="the native namespace checkpoint",
            )
            view = state.namespace_view
            assert view is not None
            rows = {item.public_path: item for item in view.observed().variables}
            omission = rows["blob"].checkpoint_omission
            assert isinstance(omission, AgentDataPlaneBufferOverLimitOmission)
            assert omission.buffer_bytes >= 2 * limit_bytes
            assert omission.limit_bytes == limit_bytes
            assert rows["small"].checkpoint_omission is None

        async with open_lane_host(tmp_path) as host:
            await converse(host, context, "Check the restored values")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda snapshot: len(snapshot.code_run_ends) >= 2,
                what="the restored namespace check",
            )
            result = state.code_run_ends[-1]
            assert result.outcome is CodeRunOutcome.SUCCEEDED
            assert result.value_excerpt == "('kept', False)"


@pytest.mark.anyio
async def test_first_request_reads_omissions_without_opening_the_value_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn("Bind values.", "pending = (n for n in range(3))\nkept = 42"),
        "Bound.",
        "Read.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Bind the values")
        root = context_namespace_root(tmp_path, ContextId(context))
        (path,) = root.glob("*/manifest.json")
        manifest = NamespaceGenerationDiskManifest.model_validate_json(
            path.read_bytes()
        )
        assert manifest.value_graph is not None
        lane = path.parent / manifest.value_graph.filename
        lane.unlink()
        lane.symlink_to(lane.name)
        before = inference.request_count
        async with open_lane_host(tmp_path) as host:
            await converse(host, context, "What is available?")
        request = json.dumps(inference.received_payloads[before])
        recovery = request.partition("[Namespace Recovery]")[2].partition(r"\n[")[0]
        assert "pending" in recovery
        assert "kept" not in recovery
