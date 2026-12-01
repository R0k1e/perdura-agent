"""A trajectory archive names the ablation configuration its Context ran under.

A real Context runs to its return on a Host configured at minus_n with a
narrowed observation window. The Host is then reopened at minus_l, which
records a second run manifest after the Context's last Step. The exported
manifest names only the configuration the Context ran under, with every
resolved switch and the context bounds in effect.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from zipfile import ZipFile

import anyio
import pytest
import yaml
from helpers.context_completion import wait_for_context_result
from helpers.http_app import open_test_http_client
from helpers.instance_settings import set_instance_settings
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.cli.composition import trajectory
from perdura.infra.config.paths import build_instance_paths, instance_config_path
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("cli.public")


def _configure(store_root: Path, level: AblationLevel) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump({"runtime": {"ablation": {"level": level.value}}}),
        encoding="utf-8",
    )


@pytest.mark.anyio
async def test_the_archive_names_the_configuration_its_context_ran_under(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    _configure(store_root, AblationLevel.MINUS_N)
    turns = (execute_python_turn("Returning the answer.", 'return {"answer": 42}'),)
    async with scripted_inference(store_root, monkeypatch, turns):
        await set_instance_settings(
            store_root,
            ("--observation-window", "3", "--observation-window-ceiling", "7"),
        )
        async with open_test_http_client(store_root) as client:
            created = await client.contexts.create(
                ContextCreateRequest(
                    goal="return the answer",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("context:names-its-configuration"),
            )
            assert isinstance(created, Success), created
            context = created.unwrap()
            result = await wait_for_context_result(
                client, ContextId(context.context_id)
            )
        assert isinstance(result, Success), result
        assert result.unwrap().status is ContextGoalStatus.RETURNED

        _configure(store_root, AblationLevel.MINUS_L)
        async with open_test_http_client(store_root):
            pass

    output = tmp_path / "trajectory.zip"
    exit_code = await anyio.to_thread.run_sync(
        functools.partial(
            trajectory.run_trajectory_export,
            paths=build_instance_paths(
                repo_root=store_root.parent,
                instance_dir=store_root,
            ),
            context_id=str(context.context_id),
            output=output,
        )
    )
    assert exit_code == 0
    with ZipFile(output) as archive:
        manifest = json.loads(archive.read("manifest.json"))

    (recorded,) = manifest["run_manifests"]
    recorded_at = recorded.pop("recorded_at")
    assert isinstance(recorded_at, float)
    assert recorded["level"] == AblationLevel.MINUS_N.value
    switches = AblationPolicy(level=AblationLevel.MINUS_N).switch_states()
    assert {name: recorded[name] for name in switches} == switches
    assert recorded["observation_window"] == 3
    assert recorded["observation_window_ceiling"] == 7
    assert isinstance(recorded["context_window"], int)
