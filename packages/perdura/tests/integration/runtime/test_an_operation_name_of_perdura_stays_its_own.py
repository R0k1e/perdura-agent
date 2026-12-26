"""A package that declares an operation of Perdura is refused by name."""

from __future__ import annotations

import json
from pathlib import Path
from shutil import copytree

import pytest
from helpers.conversation_runs import converse, first_turn_ends
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.validation.model import RuleId
from perdura.infra.plugin.package_archive import build_canonical_source_package
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "v0_1_4_plugins"
_NAME_OF_PERDURA = "work.list"


def _package_that_takes_a_name(root: Path) -> Path:
    package = copytree(_FIXTURES / "hooks_by_tool_name", root / "taker")
    source = package / "dev.perdura" / "plugin.py"
    own = '"watch.report"'
    text = source.read_text()
    assert own in text
    source.write_text(text.replace(own, f'"{_NAME_OF_PERDURA}"'))
    return package


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Looks in the sandbox for the Tool of a package, and calls nothing.",
)
def _looks_for_the_tool(*, present: bool):
    return execute_python_turn(
        "Look for the Tool of the package.",
        f"""try:
    watch_report
except NameError:
    found = False
else:
    found = True
assert found is {present}, found""",
    )


async def _workspace(host: LaneHost, key: str, *plugins: Path) -> str:
    created = (
        await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Say ready.",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID, mcp_servers=[], plugins=list(plugins)
                ),
            ),
            idempotency_key=IdempotencyKey(key),
        )
    ).unwrap()
    await first_turn_ends(host, str(created.context_id))
    return str(created.context_id)


async def test_a_package_that_takes_a_name_is_refused_and_loaded_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = _package_that_takes_a_name(tmp_path)
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            "Ready.",
            _looks_for_the_tool(present=True),
            "Done.",
            "Ready.",
            "Ready again.",
            _looks_for_the_tool(present=False),
            "Done.",
        ),
    ) as inference:
        async with open_lane_host(store_root) as host:
            with monkeypatch.context() as released:
                # As v0.1.4 did, take the package without a word.
                released.setattr(
                    PluginRegistry, "operation_names", lambda _: frozenset()
                )
                holder = await _workspace(host, "holder", package)
                await converse(host, holder, "Look for the Tool.")
            other = await _workspace(host, "other")
            refused = await host.http.post(
                "/ui-api/v1/plugins/package",
                files={
                    "file": (
                        "taker.zip",
                        build_canonical_source_package(package).content,
                        "application/zip",
                    )
                },
                headers={"Idempotency-Key": "upload-taker"},
            )
            assert refused.is_client_error, refused.text
            problem = refused.json()["detail"]
            assert problem["detail"]["rules"] == [
                RuleId.SURFACE_OPERATION_OF_PERDURA.value
            ]
            assert _NAME_OF_PERDURA in problem["message"]
        async with open_lane_host(store_root) as host:
            for workspace in (other, holder):
                await converse(host, workspace, "Say it again.")
            detail = await host.http.get(
                "/ui-api/v1/plugins/hooks-by-tool-name/0.1.0/detail"
            )
            (reason,) = detail.json()["warnings"]
            assert _NAME_OF_PERDURA in reason
    for after_the_code in (2, 6):
        payload = inference.received_payloads[after_the_code]
        told = json.loads(payload["messages"][-1]["content"])
        assert told["outcome"] == "succeeded", told
