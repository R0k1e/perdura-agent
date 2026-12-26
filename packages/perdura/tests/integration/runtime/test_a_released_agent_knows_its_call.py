"""An Agent of a released store still knows what it was called with.

v0.1.4 showed a called Agent its arguments and the type of the result its
creator asked for. An unfinished one still reads both after the upgrade.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_state import host_server_state
from helpers.lived_instance import LivedInstance
from helpers.queued_inference import (
    configure_local_provider,
)

pytestmark = pytest.mark.anyio


async def test_an_agent_still_reads_what_it_was_called_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lived = LivedInstance(tmp_path, monkeypatch)
    with DelegatedWorkInference(*["Seen."] * 20, tasks={}) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:
            server = host_server_state(host.app)
            await converse(host, lived.ids["asleep_id"], "Which city?")
            asked = json.dumps(inference.received_payloads)
            helpers = [
                view
                for context_id in server.services.runtime.context_ids()
                if (
                    view := await view_context(server.services.runtime, context_id)
                ).record.instructions
                == "Count the pages."
            ]
    assert "You were called with these arguments: {'city': 'Kyoto'}" in asked
    (helper,) = helpers
    (told,) = helper.sections.standing
    # v0.1.4 cut the text it kept of them long before the last file.
    assert "'chapter-00.md'" in told.text and "'chapter-39.md'" in told.text
    assert "a result of this type: int" in told.text
