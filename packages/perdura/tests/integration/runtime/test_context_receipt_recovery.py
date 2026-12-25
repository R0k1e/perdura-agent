"""A Host killed while a WorkItem ends leaves no receipt that says it ended."""

import asyncio
import shutil
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import httpx
import pytest
from helpers.context_definitions import context_message_registry
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import code_tool_turn
from helpers.recorded_run import run_and_record
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.primitive.identities import ContextId, MessageId
from pydantic import BaseModel, ConfigDict

pytestmark = pytest.mark.anyio

_RETAINED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"


class _ReceiptCut(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    completion: MessageId


async def _written_end(database: aiosqlite.Connection) -> _ReceiptCut | None:
    """The completion this open transaction wrote, as row and as fact."""

    tables = await database.execute_fetchall(
        "SELECT 1 FROM sqlite_master WHERE name = 'object'"
    )
    if not tuple(tables):
        return None
    found = await database.execute_fetchall(
        "SELECT owner.key, fact.message_id FROM object AS end "
        "JOIN message_log AS fact ON fact.message_id = end.key "
        "JOIN object AS owner ON owner.kind = 'context' "
        "WHERE end.kind = 'work_terminal'"
    )
    return next(
        (
            _ReceiptCut(context_id=ContextId(owner), completion=MessageId(fact))
            for owner, fact in found
        ),
        None,
    )


def _crash_between_fact_and_receipt(
    root: Path, connection: Connection, cut: str
) -> None:
    if cut != "native-before-receipt":
        raise ValueError("Unexpected receipt cut")
    commit = aiosqlite.Connection.commit

    async def commit_at_cut(database: aiosqlite.Connection) -> None:
        written = await _written_end(database)
        if written is not None:
            hold_host_at_cut(connection, written.model_dump_json().encode())
        await commit(database)

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            program = (
                'item = await work.create("Atomic receipt", done_when="The item is completed.")\n'
                "await item.complete()\n"
            )
            turn = code_tool_turn("Complete the receipt exercise.", program + "True")
            await run_and_record(
                root,
                monkeypatch,
                (turn,),
                task="Keep the Work completion with its receipt",
            )
        raise AssertionError("Work completion missed the transaction cut")

    asyncio.run(run())


async def _committed(instance: Path, proposed: _ReceiptCut) -> bool:
    """Whether the completion the Host proposed is in its Context's log."""

    store = await SQLiteMessageLog.open_read_only(
        context_store_path(instance, proposed.context_id),
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(proposed.context_id),
        validate_history=False,
    )
    try:
        return await store.get(proposed.completion) is not None
    finally:
        await store.close()


async def _killed_before_receipt(instance: Path, cut: str) -> _ReceiptCut:
    """A store whose Host was killed after a completion, before its receipt."""

    if cut == "native-before-receipt":
        return _ReceiptCut.model_validate_json(
            await kill_host_at_cut(_crash_between_fact_and_receipt, instance, cut)
        )
    # A Step completed the item in a store the released v0.1.4 wrote.
    retained = _RETAINED / "work_fact_before_receipt"
    shutil.copytree(retained / "instance", instance)
    for context in (instance / "contexts").iterdir():
        # The fixture's empty owned directories have no tracked files.
        for name in ("workspace", "shared", "resources"):
            (context / name).mkdir(exist_ok=True)
    return _ReceiptCut.model_validate_json((retained / "identities.json").read_text())


@pytest.mark.parametrize("cut", ["before-receipt", "native-before-receipt"])
async def test_crash_cannot_publish_a_work_fact_without_its_receipt(
    tmp_path: Path, cut: str
) -> None:
    instance = tmp_path / "instance"
    proposed = await _killed_before_receipt(instance, cut)
    # A retained Step-era store is read once a Host has opened and upgraded it.
    if cut == "native-before-receipt":
        assert not await _committed(instance, proposed)
    reopened = create_test_http_app(instance)
    async with reopened.router.lifespan_context(reopened):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(reopened)}"},
            transport=httpx.ASGITransport(app=reopened),
            base_url="http://perdura.test",
        ) as http:
            directory = await http.get(
                f"/ui-api/v1/contexts/{proposed.context_id}/receipts"
            )
            assert directory.status_code == 200, directory.text
            (item,) = directory.json()["items"]
            assert item["goal"] == "Atomic receipt"
            assert item["outcome"] != "delivered"
            assert item["summary"]["outcome_at"] is None
    assert not await _committed(instance, proposed)
