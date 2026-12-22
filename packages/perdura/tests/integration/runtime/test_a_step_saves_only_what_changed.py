"""A CodeRun's namespace generation writes only what changed, and a restart reads it.

A real Host runs three CodeRuns of one Context. The first binds a large value
that no later CodeRun changes, a list a later CodeRun mutates in place through
another name, a rebound text and an open file. The second CodeRun's generation
must reuse the large value's stored bytes and store the mutated list anew; a
restarted Host's third CodeRun must read every saved value as the second CodeRun
left it, with the shared list still one object and only the open file lost.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationDiskManifest,
)
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.namespace")]

_BIG_BYTES = 2 * 1024 * 1024

_BIND = code_tool_turn(
    "Binding the values the later CodeRuns keep, change and lose.",
    f"""big = bytes(range(256)) * {_BIG_BYTES // 256}
rows = [[index] for index in range(4000)]
holder = {{"rows": rows}}
note = "first"
stream = open("held.txt", "w")""",
)
_CHANGE = code_tool_turn(
    "Mutating the list through another name and rebinding the text.",
    """holder["rows"][0].append(-1)
note = "second"
""",
)
_CHECK = code_tool_turn(
    "Checking what the restarted Host restored.",
    f"""names = set(globals())
checks = {{
    "big": big == bytes(range(256)) * {_BIG_BYTES // 256},
    "rows": rows[0] == [0, -1] and rows[1] == [1] and len(rows) == 4000,
    "shared": holder["rows"] is rows,
    "note": note == "second",
    "stream": "stream" not in names,
}}
failed = sorted(name for name, passed in checks.items() if not passed)
assert not failed, failed
True""",
)


def _stored_buffers(store_root: Path) -> dict[Path, dict[str, Path]]:
    """Each stored generation directory's buffer files, by digest.

    The Context that runs the goal is not the one the create call names, so
    every Context's head and retained generations are read.
    """

    stored: dict[Path, dict[str, Path]] = {}
    for manifest_path in sorted(store_root.rglob("manifest.json")):
        if manifest_path.parent.parent.name not in {
            "namespace",
            "namespace-generations",
        }:
            continue
        manifest = NamespaceGenerationDiskManifest.model_validate_json(
            manifest_path.read_bytes()
        )
        stored[manifest_path.parent] = {
            buffer.sha256: manifest_path.parent / "buffers" / f"{buffer.ordinal}.bin"
            for buffer in manifest.value_graph_buffers
        }
    return stored


def _settled_after(code_runs: int):
    def predicate(snapshot: ContextState) -> bool:
        failed = [
            item
            for item in inference_read_facts(snapshot)
            if item.phase is RunPhase.FAILED
        ]
        if failed:
            raise AssertionError(f"a Run failed: {failed!r}")
        return (
            len(snapshot.code_runs.settled) == code_runs
            and len(snapshot.code_runs.notes) == code_runs
            and not snapshot.code_runs.pending
            and inference_read_facts(snapshot)[-1].phase is RunPhase.SUCCEEDED
        )

    return predicate


async def _wake(host: LaneHost, context_id: str, channel_id: str, text: str) -> None:
    sent = await host.sdk.channels.send_message(
        ContextId(context_id),
        ChannelId(channel_id),
        MessageRequest(message=text),
        idempotency_key=IdempotencyKey(f"saves-what-changed:{text}"),
    )
    assert isinstance(sent, Success), sent


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The Agent programs interpolate only value sizes into bytes and list operations and open one file in the Agent directory.",
)
async def test_a_step_saves_only_what_changed_and_a_restart_reads_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_BIND, "Bound.", _CHANGE, "Changed.", _CHECK, "Checked."),
    ) as inference:
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Keep, change and lose namespace values across a restart",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("saves-what-changed"),
            )
            assert isinstance(created, Success), created
            started = created.unwrap()
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=started.context_id,
                predicate=_settled_after(1),
                what="the binding code and inference to conclude",
            )
            first = _stored_buffers(store_root)
            assert len(first) == 1, first
            (first_buffers,) = first.values()
            big_digests = [
                digest
                for digest, path in first_buffers.items()
                if path.stat().st_size >= _BIG_BYTES
            ]
            assert len(big_digests) == 1, first_buffers
            (big_digest,) = big_digests
            big_inode = first_buffers[big_digest].stat().st_ino

            await _wake(host, started.context_id, started.channel_id, "change")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=started.context_id,
                predicate=_settled_after(2),
                what="the changing code and inference to conclude",
            )
            second = {
                directory: buffers
                for directory, buffers in _stored_buffers(store_root).items()
                if directory.name not in {path.name for path in first}
            }
            assert len(second) == 1, second
            (second_buffers,) = second.values()
            # Only the unchanged value's bytes are shared, and they are the
            # very file the first generation wrote, not a copy of it.
            assert set(second_buffers) & set(first_buffers) == {big_digest}
            assert second_buffers[big_digest].stat().st_ino == big_inode

        async with open_lane_host(store_root) as reopened:
            await _wake(reopened, started.context_id, started.channel_id, "check")
            finished = await wait_for_context_state(
                host_server_state(reopened.app),
                context_id=started.context_id,
                predicate=lambda snapshot: len(snapshot.code_runs.notes) == 3
                or inference_read_facts(snapshot)[-1].phase is RunPhase.FAILED,
                what="the checking inference to finish",
            )
            assert inference_read_facts(finished)[-1].phase is RunPhase.SUCCEEDED
            assert finished.code_runs.settled[-1].value_excerpt == "True"
        assert inference.request_count == 6
