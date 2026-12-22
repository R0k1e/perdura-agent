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
import signal
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    reserve_local_port,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_run_phases import wait_for_served_run_success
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
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from run_uv_cache import link_developer_uv_cache

# The child runs a real Step on the prepared runtime; the explicit instance
# case separately preserves hosted proof of constructing that runtime.
pytestmark = [
    pytest.mark.usefixtures("dashboard_release_input"),
    pytest.mark.contract_family("cli.public"),
]

# The uv subcommands that build and populate a sealed runtime.
_SEED_SUBCOMMANDS = frozenset({"sync", "build"})


def _return_code():
    return execute_python_turn(
        "Returning a fixed answer.", return_expression('"reused"')
    )


_READY_LINE = b"[api] resident ApplicationServices ready"


async def _pump(stream: anyio.abc.ByteReceiveStream, received: bytearray) -> None:
    async for chunk in stream:
        received.extend(chunk)


async def _run_through_a_started_host(
    store_root: Path, environment: dict[str, str], *instance: str
) -> None:
    """Start a `perdura` Host, run one task on it, and stop it once the Run succeeded.

    The task is created through `perdura run --connect`, which finds the
    Instance token through `PERDURA_INSTANCE_DIR`; `instance` selects the
    Instance of the started Host explicitly.
    """

    port = reserve_local_port()
    origin = f"http://127.0.0.1:{port}"
    host = await anyio.open_process(
        [
            sys.executable,
            "-m",
            "perdura",
            *instance,
            "start",
            "--no-open",
            "--port",
            str(port),
        ],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    received = bytearray()
    try:
        assert host.stdout is not None
        async with anyio.create_task_group() as pumps:
            pumps.start_soon(_pump, host.stdout, received)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while _READY_LINE not in received:
                    if host.returncode is not None:
                        raise AssertionError(bytes(received[-4000:]))
                    await anyio.sleep(0.2)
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
                    "--connect",
                    origin,
                ],
                env={**environment, "PERDURA_INSTANCE_DIR": str(store_root)},
                check=False,
            )
            assert completed.returncode == 0, completed.stderr.decode()[-4000:]
            context_id = json.loads(completed.stdout)["context_id"]
            await wait_for_served_run_success(origin, store_root, context_id)
            os.kill(host.pid, signal.SIGTERM)
            with anyio.fail_after(HOST_STOP_DEADLINE_SECONDS):
                await host.wait()
            pumps.cancel_scope.cancel()
        assert host.returncode == 0, bytes(received[-4000:])
    finally:
        if host.returncode is None:
            try:
                os.killpg(host.pid, signal.SIGKILL)
            except ProcessLookupError:
                host.kill()
            with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await host.wait()
        await host.aclose()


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
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    await require_shared_task_environment(shared_task_environment_cache_root)

    wrapper_directory = tmp_path / "bin"
    wrapper_directory.mkdir()
    command_log = tmp_path / "uv-commands.log"
    build_uv_wrapper(wrapper_directory, command_log)
    monkeypatch.setenv(
        "PATH", f"{wrapper_directory}{os.pathsep}{os.environ.get('PATH', '')}"
    )

    store_root = tmp_path / "instance"
    with QueuedInferenceServer((_return_code(),)) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        await _run_through_a_started_host(
            store_root,
            host_subprocess_environment(
                PERDURA_INSTANCE_DIR=str(store_root),
                OPENAI_API_KEY="local-test-key",  # pragma: allowlist secret
                PERDURA_EXPERIMENTAL_ASYNC_RUNTIME="1",
            ),
        )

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

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    home = tmp_path / "home"
    home.mkdir()
    store_root = tmp_path / "instance"
    cache_root = instance_task_environments_root(store_root)
    # The real build fetches nothing it has already fetched for this run.
    link_developer_uv_cache(cache_root)

    environment = host_subprocess_environment(
        HOME=str(home),
        PERDURA_EXPERIMENTAL_ASYNC_RUNTIME="1",
        OPENAI_API_KEY="local-test-key",  # pragma: allowlist secret
    )
    environment.pop(PERDURA_TASK_ENVIRONMENT_CACHE_DIR_ENV, None)
    with QueuedInferenceServer((_return_code(),)) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        await _run_through_a_started_host(
            store_root, environment, "--instance", str(store_root)
        )

    assert [path.name for path in cache_root.glob("*/environment")] == ["environment"]
    default_instance = home / ".perdura"
    assert sorted(default_instance.rglob("*")) == []
