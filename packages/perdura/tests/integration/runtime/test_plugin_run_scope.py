"""A third-party driver observes its Run through the Host's operation and release ports."""

import shutil
from pathlib import Path

import pytest
from helpers.conversation_runs import first_turn_ends
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from helpers.resident_contexts import returned, until
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD, MESSAGE
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicContextControlRequest,
)
from perdura.sdk import ContextId as SdkContextId

pytestmark = pytest.mark.anyio


def _probe(root: Path, log: Path) -> Path:
    source = Path(__file__).parents[2] / "fixtures/v0_1_4_plugins/timer_command"
    package = root / "probe"
    shutil.copytree(source, package)
    module = package / "dev.perdura/plugin.py"
    text = module.read_text()
    text = (
        text[: text.index("async def _ask")]
        + f"""
from pathlib import Path

def record(line):
    with Path({str(log)!r}).open("a") as stream:
        stream.write(line + "\\n")

async def _ask(request, context):
    record("use " + str(context.run_id))
    return True

class Provider:
    async def release_run(self, context_id, run_id):
        record("release " + str(run_id))

"""
        + text[text.index("    @classmethod") :]
    )
    module.write_text(text)
    return package


def _finished(rows: ContextRows) -> bool:
    return any(
        run.fired_message_id is not None and run.settled_at is not None
        for run in rows.all(CODE_RUN_RECORD)
    )


async def _start(host: LaneHost, tmp_path: Path, log: Path) -> ContextId:
    made = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Use the driver.",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=[],
                plugins=[_probe(tmp_path, log)],
            ),
        ),
        idempotency_key=IdempotencyKey("scope"),
    )
    owner = ContextId(str(made.unwrap().context_id))
    await first_turn_ends(host, str(owner))
    return owner


@pytest.mark.parametrize("cancel", [True, False])
async def test_background_code_keeps_its_run_until_cancel_or_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    log = tmp_path / "calls"
    root = tmp_path / "instance"
    turn = code_tool_turn(
        "Hold the driver.",
        """
import asyncio
await by_a_timer("hold")
await me.dashboard.send("held")
await asyncio.Event().wait()
""",
        background=True,
        notify="never",
    )
    async with scripted_inference(root, monkeypatch, (turn, "Done.")):
        async with open_lane_host(root) as host:
            owner = await _start(host, tmp_path, log)
            await until(
                host,
                owner,
                lambda rows: any(
                    getattr(message.content, "text", None) == "held"
                    for message in rows.all(MESSAGE)
                ),
                "the held code",
            )
            (use,) = log.read_text().splitlines()
            if cancel:
                context = (
                    await host.sdk.contexts.state(SdkContextId(str(owner)))
                ).unwrap()
                (
                    await host.sdk.contexts.cancel(
                        SdkContextId(str(owner)),
                        PublicContextControlRequest(
                            expected_revision=context.control_revision
                        ),
                        idempotency_key=IdempotencyKey("cancel"),
                    )
                ).unwrap()
                await until(host, owner, returned, "the cancelled code")
        async with open_lane_host(root):
            pass
    assert log.read_text().splitlines() == [use, use.replace("use ", "release ")]


async def test_a_driver_releases_the_inference_and_the_timer_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "calls"
    root = tmp_path / "instance"
    program = """
async def fired(event):
    await by_a_timer("firing")
    raise ValueError("failed")

await by_a_timer("first")
await by_a_timer("second")
await events.subscribe(source=events.source.timer.after(1), action=fired, notify="never")
"""
    async with scripted_inference(
        root, monkeypatch, (code_tool_turn("Use the driver.", program), "Done.")
    ):
        async with open_lane_host(root) as host:
            owner = await _start(host, tmp_path, log)
            await until(host, owner, _finished, "the end of the timer's code")
        async with open_lane_host(root):
            pass
    calls = log.read_text().splitlines()
    used = [line.removeprefix("use ") for line in calls if line.startswith("use ")]
    released = [
        line.removeprefix("release ") for line in calls if line.startswith("release ")
    ]
    assert len(used) == 3 and used[0] == used[1] != used[2]
    assert sorted(released) == sorted(set(used))
    for identity in released:
        assert calls.index("release " + identity) > len(calls) - 1 - calls[::-1].index(
            "use " + identity
        )
