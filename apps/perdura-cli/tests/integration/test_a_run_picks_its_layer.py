"""`perdura run` places its Task in the Agent layer it names.

`--worker` isolates the Task in an empty workspace of its own: the workspace
runs no Agent and the Task runs as a worker beneath it, both under the run's
one idempotency key. `--in personal` hands the Task to the existing Personal.
`perdura context list` shows which layer each Context is in.

Every command is a real `perdura` process against one temporary Host, so the
flags, the Public creation contract, the generated SDK and the list route are
crossed exactly as an operator crosses them.
"""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.served_http_app import serve_http_app
from helpers.subprocess_environment import host_subprocess_environment
from perdura.sdk import (
    AgentRole,
    Client,
    ContextCompletionReport,
    ContextId,
    PublicContextListItem,
    PublicContextListView,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("cli.public")]

_WORKER_ANSWER = execute_python_turn("Returning the arithmetic answer.", "return 4")
_PERSONAL_REPLY = execute_python_turn(
    "Ending the reply to the operator.", "return None"
)


class _Cli:
    def __init__(self, store_root: Path, base_url: str, token_file: Path) -> None:
        self._store_root = store_root
        self._base_url = base_url
        self._token_file = token_file

    @local_launch_effect(
        LaunchEffect.PREPARED_RUNTIME,
        reason="Run the prepared perdura CLI against the scratch test Host with a synthetic credential; it issues Public API operations and installs nothing.",
    )
    async def __call__(self, *arguments: str, exit_status: int = 0) -> bytes:
        completed = await anyio.run_process(
            [
                sys.executable,
                "-m",
                "perdura",
                *arguments,
                "--connect",
                self._base_url,
                "--api-token-file",
                str(self._token_file),
            ],
            env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(self._store_root)),
            check=False,
        )
        assert completed.returncode == exit_status, completed.stderr.decode("utf-8")[
            -4000:
        ]
        return completed.stdout

    async def run(
        self, task: str, *options: str, exit_status: int = 0
    ) -> ContextCompletionReport:
        return ContextCompletionReport.model_validate_json(
            await self(
                "run",
                task,
                "--model",
                SCRIPTED_MODEL_ID,
                "--mcp-servers",
                "[]",
                *options,
                exit_status=exit_status,
            )
        )

    async def contexts(self) -> dict[str, PublicContextListItem]:
        listed = PublicContextListView.model_validate_json(
            await self("context", "list")
        )
        return {item.context_id: item for item in listed.items}


def _parent(item: PublicContextListItem) -> str:
    assert item.parent_context_id is not None, item
    return item.parent_context_id.root


async def test_a_run_places_its_task_in_the_layer_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_WORKER_ANSWER, _PERSONAL_REPLY)
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            token = http_app_token(app)
            token_file = tmp_path / "api-token"
            token_file.write_text(token)
            token_file.chmod(0o600)
            async with (
                serve_http_app(app) as base_url,
                Client.connect(base_url, token=token) as sdk,
            ):
                cli = _Cli(store_root, base_url, token_file)
                worker_options = ("--worker", "--idempotency-key", "layer-worker")

                worker_run = await cli.run("2+2", *worker_options)
                assert worker_run.output == 4

                contexts = await cli.contexts()
                worker = contexts[worker_run.context_id]
                assert worker.layer is AgentRole.CHILD
                container = contexts[_parent(worker)]
                assert container.layer is AgentRole.WORKSPACE
                assert container.goal == ""
                personal = contexts[_parent(container)]
                assert personal.layer is AgentRole.PERSONAL
                assert personal.parent_context_id is None

                container_report = await sdk.contexts.completion(
                    ContextId(container.context_id)
                )
                assert isinstance(container_report, Success), container_report
                assert container_report.unwrap().own_step_count == 0

                repeated = await cli.run("2+2", *worker_options)
                assert repeated.context_id == worker_run.context_id
                assert (await cli.contexts()).keys() == contexts.keys()

                # Personal's goal never settles, so its ended turn stops pending (3).
                personal_run = await cli.run(
                    "Say hello", "--in", "personal", exit_status=3
                )
                assert personal_run.context_id == personal.context_id
                assert personal_run.own_step_count >= 1

                after = await cli.contexts()
                assert after.keys() == contexts.keys()
                assert {item.layer for item in after.values()} == set(AgentRole)
