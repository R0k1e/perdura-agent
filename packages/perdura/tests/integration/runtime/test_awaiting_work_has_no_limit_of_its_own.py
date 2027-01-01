"""Code that awaits work waits until the work ends, however long that takes.

Reading a result that exists has a limit; waiting for one still being made has
none. The limit is lowered here through the setting an Agent has for it, and the
work is held until every wait is well past that limit.
"""

from collections import Counter
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_view import ContextView
from helpers.conversation_runs import post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    configure_local_provider,
    execute_python_turn,
)
from helpers.search_configuration import configure_search
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = pytest.mark.anyio

_LIMIT = 1.0
_SHORT_LIMIT = f"""
from perdura.abi.execution.context import ExecutionContextSettingsPatch
await workspace.settings.configure(
    ExecutionContextSettingsPatch(operation_timeout={_LIMIT}),
    reason='Bound each call',
)"""
_KEY = "fixture-tavily-key"  # pragma: allowlist secret
_WAITS = {"operation.result.read": 4, "work.await_completion": 1}


def _open_waits(state: ContextView) -> Counter[str]:
    names = (item.request.name for item in state.open_operations)
    return Counter(name for name in names if name in _WAITS)


async def _results_of_held_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, limit: float | None, held: float
) -> str:
    """Await five kinds of work at once, end them after `held` seconds."""

    root, go = tmp_path / "instance", tmp_path / "go"
    until = f"while [ ! -e {go} ]; do sleep 0.05; done; echo built"
    code = f"""
import asyncio
LIMITED
helper = await agents.create('Keep numbers')
item = await helper.delegate('keep-' + 'number')
from pathlib import Path

async def told(call, read):
    try:
        return read(await call)
    except Exception as error:
        return f"{{type(error).__name__}}: {{error}}"

await asyncio.gather(
    told(shell.spawn(['sh', '-c', {until!r}], timeout=600), lambda run: run['stdout'].strip()),
    told(web.request('GET', ORIGIN), lambda page: page['status_code']),
    told(web.download(ORIGIN, filename='sheet.bin'), lambda path: Path(path).stat().st_size),
    told(web.search('held'), lambda found: len(found['results'])),
    told(item, lambda number: number),
)
"""
    released = anyio.Event()

    async def search(request: httpx.Request) -> httpx.Response:
        await released.wait()
        row = {"title": "One", "url": "https://one.example", "content": "One"}
        return httpx.Response(200, request=request, json={"results": [row]})

    monkeypatch.setattr(
        builtin_plugin_module("tool-web", "driver").WebClients,
        "get_search",
        lambda self, egress, endpoint: httpx.AsyncClient(
            transport=httpx.MockTransport(search)
        ),
    )
    child = (
        "import asyncio\nfrom pathlib import Path\n"
        f"while not Path({str(go)!r}).exists():\n    await asyncio.sleep(0.05)\n"
        "await item.complete(result=20)"
    )
    with (
        StreamingOrigin() as origin,
        DelegatedWorkInference(
            *["Noted."] * 12, tasks={"keep-number": child}
        ) as inference,
    ):
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            await configure_search(
                host.app, provider=WebSearchProvider.TAVILY, api_key=_KEY
            )
            created = await host.http.post(
                "/api/v1/contexts",
                headers=headers("held-work", "held-work"),
                json={
                    "instructions": "Keep numbers.",
                    "spec": {"model_id": SCRIPTED_MODEL_ID, "mcp_servers": []},
                },
            )
            assert created.status_code == 200, created.text
            context_id = str(created.json()["context_id"])
            server = host_server_state(host.app)
            url = origin.url("/gated?count=2&size=1024")
            inference.answer_when(
                "await-it-all",
                execute_python_turn(
                    "Wait.",
                    code.replace("ORIGIN", repr(url)).replace(
                        "LIMITED",
                        "" if limit is None else _SHORT_LIMIT,
                    ),
                ),
            )
            await post_directed_message(host, context_id, "await-it-all")
            waiting = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: _open_waits(state) == _WAITS
                or bool(state.code_run_ends and state.code_run_ends[-1].traceback),
                what="the code to await all five",
            )
            assert not any(end.traceback for end in waiting.code_run_ends), [
                end.traceback for end in waiting.code_run_ends
            ]
            # Nothing marks that a limit passed, so only time can.
            await anyio.sleep(held)
            origin.release.set()
            released.set()
            await anyio.to_thread.run_sync(go.touch)
            ended = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: any(
                    end.value_excerpt or end.traceback for end in state.code_run_ends
                )
                and not state.open_code_runs,
                what="the code to end",
            )
    end = ended.code_run_ends[-1]
    assert end.outcome is CodeRunOutcome.SUCCEEDED, end.traceback
    assert end.value_excerpt is not None
    return end.value_excerpt


async def test_awaiting_any_work_outlasts_the_limit_of_reading_a_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = await _results_of_held_work(
        tmp_path, monkeypatch, limit=_LIMIT, held=3 * _LIMIT
    )
    assert results == repr(["built", 200, 2048, 1, 20])
