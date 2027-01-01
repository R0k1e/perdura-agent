"""A package that reads a secret in a task of its own works as it was released.

No call of the Host is under way then, so nothing was read for it beforehand.
While the store never answers, the read fails after a short time and the Host
goes on.
"""

import shutil
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import first_turn_ends, post_directed_message
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.waiting_secret_store import WaitingReads
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_EXAMPLES = Path(__file__).resolve().parents[5] / "examples/plugins"
_VALUE = "fake-package-value"
_CALL = "        del request, context\n"
_TASK = """        del request, context
        import asyncio
        import contextvars
        from pathlib import Path

        folder = Path({folder!r})

        async def watch():
            for name in ("open", "locked"):
                while not (folder / name).exists():
                    await asyncio.sleep(0.05)
                try:
                    told = self._secrets.read("EXAMPLE_API_KEY")
                except Exception as error:
                    told = f"{{type(error).__name__}}: {{error}}"
                (folder / f"{{name}}.part").write_text(told)
                (folder / f"{{name}}.part").rename(folder / f"{{name}}.told")

        # As a task that began before any call: it has nothing of this one.
        self._watch = asyncio.create_task(watch(), context=contextvars.Context())
        (folder / "started").touch()
"""


async def _appears(path: Path) -> str:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not path.exists():
            await anyio.sleep(0.05)
    return path.read_text()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Calls the example Plugin, whose code reads its configuration and starts nothing.",
)
def _start_the_task():
    return execute_python_turn("Start the task.", "await config_state()")


async def test_a_package_reads_its_secret_in_its_own_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "told"
    folder.mkdir()
    package = tmp_path / "example_config"
    shutil.copytree(_EXAMPLES / "example_config", package)
    code = package / "dev.perdura" / "plugin.py"
    source = code.read_text(encoding="utf-8")
    assert source.count(_CALL) == 1
    code.write_text(
        source.replace(_CALL, _TASK.format(folder=str(folder))), encoding="utf-8"
    )
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ["Noted."] * 4) as inference:
        inference.answer_when("start-the-task", _start_the_task())
        async with open_lane_host(root) as host:
            bound = await host.http.patch(
                "/ui-api/v1/settings/instance/secrets/EXAMPLE_API_KEY",
                json={
                    "decision": "bind",
                    "value": _VALUE,
                },
                headers=headers("bind", "bind"),
            )
            assert bound.status_code == 200, bound.text
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Try the example.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID, mcp_servers=[], plugins=[package]
                    ),
                ),
                idempotency_key=IdempotencyKey("example"),
            )
            context_id = str(created.unwrap().context_id)
            await first_turn_ends(host, context_id)
            await post_directed_message(host, context_id, "start-the-task")
            await _appears(folder / "started")

            (folder / "open").touch()
            assert await _appears(folder / "open.told") == _VALUE

            store = WaitingReads(monkeypatch, _VALUE)
            try:
                (folder / "locked").touch()
                told = await _appears(folder / "locked.told")
                assert told.startswith("SecretStoreDidNotAnswer: ")
                assert "worker thread" in told
                page = await host.http.get("/ui-api/v1/settings/instance")
                assert page.status_code == 200, page.text
                assert not store.given.is_set()
                assert store.on_loop == 0
            finally:
                store.released.set()
