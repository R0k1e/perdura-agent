"""A long text value inside a tool result is stored once and read whole."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus
from helpers.http_app import create_test_http_app
from helpers.queued_inference import (
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
    read_written_json_object,
    scripted_agent_host,
)
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
)
from perdura.infra.persistence.instance.store_layout import (
    SQLITE_JOURNAL_SIDECAR_SUFFIXES,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.mailbox")

_LONG_TEXT_CHARACTERS = 33_001
_INLINE_BODY = ("x" * _LONG_TEXT_CHARACTERS).encode("utf-8")

_RUN_LONG_STDOUT = execute_python_turn(
    "Run a command whose stdout is longer than the observation bound.",
    """session = await shell.new_session()
spawned = session.spawn(
    ["python", "-c", "import sys; sys.stdout.write('x' * 33001)"]
)
completed = await spawned
stdout = completed["stdout"]
await session.close()
report = {
    "stdout_len": len(stdout),
    "stdout_is_str": isinstance(stdout, str),
    "stdout_matches": stdout == "x" * 33001,
}
"""
    + written_report_return(),
)


def _long_text_bodies(store_root: Path, context_id: ContextId) -> tuple[str, ...]:
    """The stored bodies that hold the long stdout, one per stored copy."""

    root = context_resources_root(store_root, context_id) / "sha256"
    return tuple(
        path.read_text(encoding="utf-8")
        for path in sorted(root.glob("*/*"))
        if path.read_bytes() == _INLINE_BODY
    )


def _context_db_holds_inline_body(store_root: Path, context_id: ContextId) -> bool:
    database = context_store_path(store_root, context_id)
    database_files = (
        database,
        *(Path(f"{database}{suffix}") for suffix in SQLITE_JOURNAL_SIDECAR_SUFFIXES),
    )
    return any(
        path.is_file() and _INLINE_BODY in path.read_bytes() for path in database_files
    )


@pytest.mark.anyio
async def test_a_long_text_value_is_stored_once_and_survives_context_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir()
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_RUN_LONG_STDOUT,),
    ) as (client, inference):
        run = await execute_agent_program(
            client,
            "store a long stdout once",
            permissions=owned_context_permissions(),
        )
        # The scripted server answers the report's CodeRun itself.
        assert inference.request_count == 2
        assert run.status is RunOutcomeStatus.RETURNED, run.error
        context_id = ContextId(run.context_id)
        report = await read_written_json_object(
            store_root,
            context_id,
            context="long text run output",
        )
        assert report["stdout_len"] == _LONG_TEXT_CHARACTERS
        assert report["stdout_is_str"] is True
        assert report["stdout_matches"] is True
        bodies = _long_text_bodies(store_root, context_id)
        assert bodies == ("x" * _LONG_TEXT_CHARACTERS,)
        assert _context_db_holds_inline_body(store_root, context_id) is False

    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        remaining = _long_text_bodies(store_root, context_id)
        assert remaining == ("x" * _LONG_TEXT_CHARACTERS,)
