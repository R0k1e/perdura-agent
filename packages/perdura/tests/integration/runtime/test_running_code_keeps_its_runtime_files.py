"""Another process that opens the Instance cache leaves a live code process alone.

Every open of the cache deletes the entries nobody holds, and a command such as
the trajectory export opens it while a Host runs. The process that runs an
Agent's code holds its Context's entry until it closes.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.infra.persistence.context.layout import context_runtime_root
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]


async def test_another_cache_opener_leaves_the_files_of_a_live_code_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    cache_root = instance_cache_root(root)
    script = (
        code_tool_turn("Bind.", "kept = 41\nkept"),
        "Bound.",
        code_tool_turn("Use it.", "kept + 1"),
        "Used.",
    )
    async with scripted_inference(root, monkeypatch, script):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "Bind a name")
            files = context_runtime_root(root, ContextId(context_id))
            held = files.stat()
            with InstanceCache.open(cache_root):
                assert files.is_dir()
                assert (files.stat().st_dev, files.stat().st_ino) == (
                    held.st_dev,
                    held.st_ino,
                )
            await converse(host, context_id, "Use the name")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda current: len(current.code_runs.settled) == 2,
                what="both CodeRuns to end",
            )
            assert [item.value_excerpt for item in state.code_runs.settled] == [
                "41",
                "42",
            ]
        # The closed process released its hold with the Host.
        with InstanceCache.open(cache_root):
            assert not files.exists()
