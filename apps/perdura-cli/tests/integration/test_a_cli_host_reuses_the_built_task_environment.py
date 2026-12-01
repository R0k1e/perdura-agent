"""A `perdura` child Host a test starts reuses the run's built Task environment.

Every in-process Host in a test run shares one Task environment cache
(`shared_task_environment_cache_root`), which explicit preparation publishes
before validation starts. A child `perdura` process sees that cache only if its
environment carries it; one that does not derives a cache under its own fresh
instance root and seeds a Task environment from nothing -- `uv sync`, a wheel
build and its native compilation, for every test.

Whether the child built is observed rather than inferred: a PATH-shadowing
`uv` logs every command the child runs, and a seed is the `uv sync` and
`uv build` that populate a new sealed runtime. Creating the Context's own
empty venv is not one.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from helpers.subprocess_environment import host_subprocess_environment
from helpers.task_environment_workspace import build_uv_wrapper
from perdura.infra.config.host_environment import (
    PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_task_environments_root,
)
from perdura.infra.runtime.execution.task_environment import (
    require_shared_task_environment,
)
from run_uv_cache import link_developer_uv_cache

# The child runs a real Step on the prepared runtime; the explicit instance
# case separately preserves hosted proof of constructing that runtime.
pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

# The uv subcommands that build and populate a sealed runtime.
_SEED_SUBCOMMANDS = frozenset({"sync", "build"})

_RETURN_CODE = execute_python_turn(
    "Returning a fixed answer.",
    '''return "reused"''',
)


def _seed_commands(command_log: Path) -> tuple[str, ...]:
    if not command_log.is_file():
        return ()
    return tuple(
        line
        for line in command_log.read_text(encoding="utf-8").splitlines()
        if (line.split() or [""])[0] in _SEED_SUBCOMMANDS
    )


@pytest.mark.anyio
async def test_a_cli_host_started_through_the_helper_seeds_no_task_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shared_task_environment_cache_root: Path,
) -> None:
    await require_shared_task_environment(shared_task_environment_cache_root)

    wrapper_directory = tmp_path / "bin"
    wrapper_directory.mkdir()
    command_log = tmp_path / "uv-commands.log"
    build_uv_wrapper(wrapper_directory, command_log)
    monkeypatch.setenv(
        "PATH", f"{wrapper_directory}{os.pathsep}{os.environ.get('PATH', '')}"
    )

    store_root = tmp_path / "instance"
    with QueuedInferenceServer((_RETURN_CODE,)) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        completed = await anyio.run_process(
            [
                sys.executable,
                "-m",
                "perdura",
                "run",
                "return the word reused",
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
            ],
            env=host_subprocess_environment(
                PERDURA_INSTANCE_DIR=str(store_root),
                OPENAI_API_KEY="local-test-key",  # pragma: allowlist secret
            ),
            check=False,
        )

    stderr = completed.stderr.decode("utf-8")
    assert completed.returncode == 0, stderr[-4000:]
    result = json.loads(completed.stdout)
    assert result["status"] == "returned", completed.stdout
    assert result["output"] == "reused", completed.stdout
    # The Step ran Python in a Task environment the child obtained without
    # seeding one: the only seed the run needed was explicitly prepared before validation.
    assert _seed_commands(command_log) == ()


@pytest.mark.anyio
@pytest.mark.environment_install
async def test_a_host_on_an_explicit_instance_builds_inside_that_instance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no override the build belongs to the selected instance, whatever HOME holds."""

    home = tmp_path / "home"
    home.mkdir()
    store_root = tmp_path / "instance"
    cache_root = instance_task_environments_root(store_root)
    # The real build fetches nothing it has already fetched for this run.
    link_developer_uv_cache(cache_root)

    environment = host_subprocess_environment(
        HOME=str(home),
        OPENAI_API_KEY="local-test-key",  # pragma: allowlist secret
    )
    environment.pop(PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV, None)
    with QueuedInferenceServer((_RETURN_CODE,)) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        completed = await anyio.run_process(
            [
                sys.executable,
                "-m",
                "perdura",
                "--instance",
                str(store_root),
                "run",
                "return the word reused",
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
            ],
            env=environment,
            check=False,
        )

    stderr = completed.stderr.decode("utf-8")
    assert completed.returncode == 0, stderr[-4000:]
    assert json.loads(completed.stdout)["status"] == "returned", completed.stdout
    assert [path.name for path in cache_root.glob("*/environment")] == ["environment"]
    default_instance = home / ".perdura"
    assert sorted(default_instance.rglob("*")) == []
