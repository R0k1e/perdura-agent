"""The revision 6 step indexes every Message of a store.

Upgrading a store keeps each Context's Messages and each Channel's open
interaction requests as the stored records stated them before the upgrade.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from perdura.infra.persistence.message_log.generation_materialization import (
    plan_message_log_generation,
    publish_message_log_upgrade,
)
from perdura.infra.persistence.message_log.held_messages import (
    MESSAGE_PARTITION,
    StoredMessageQueries,
    read_stored_messages,
)
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.primitive.identities import ChannelId

pytestmark = [pytest.mark.no_dashboard_release_input]

_PERSISTED = Path(__file__).parents[3] / "fixtures" / "persisted"
_STORES = (
    "message_log_generation_1/instance/contexts/"
    "2ef6a535e8b5145059a8c07894d0d25059f83ea25aa5fe0fdc39b522bcc75268/domain.db",
    "native_inference_pre_authority_1/instance/contexts/"
    "7ed3dd4154ab83bfd0c6379967a4986fa3fcd1d28fd4a327f4a7e44cce2179aa/domain.db",
    "step_era_work_1/awaiting_approval/instance/contexts/"
    "195243bb1da5f103af463782bf1d7fd39ef55fa0acf2759c607a04d9071191f1/domain.db",
    "step_era_work_1/native_then_steps/instance/contexts/"
    "49d0a6f3f9e206dcabf8728060c02d7008c89baed9c7956d8e3b634e384d0c45/domain.db",
)


def _stored_messages(database: Path) -> list[dict[str, object]]:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            "SELECT payload_json FROM actor_state_record WHERE partition = ? "
            "ORDER BY ordinal",
            (MESSAGE_PARTITION.value,),
        ).fetchall()
    return [json.loads(unpack_record_payload(payload)) for (payload,) in rows]


def _open_requests(messages: list[dict[str, object]]) -> dict[str, list[str]]:
    """Each Channel's unanswered requests that wait for a person, from records."""

    answered = {
        message["reply_to"]
        for message in messages
        if isinstance(content := message["content"], dict)
        and content["kind"] == "interaction_response"
    }
    found: dict[str, list[str]] = {
        str(message["channel_id"]): [] for message in messages
    }
    for message in messages:
        content = message["content"]
        if not isinstance(content, dict) or content["kind"] != "interaction_request":
            continue
        request = content["request"]
        if (
            isinstance(request, dict)
            and request["intent"] == "approval"
            and request.get("waits_for_decision", True) is False
        ):
            continue
        if message["message_id"] not in answered:
            found[str(message["channel_id"])].append(str(message["message_id"]))
    return found


def _owner(database: Path) -> str:
    with sqlite3.connect(database) as connection:
        return str(
            connection.execute(
                "SELECT owner_id FROM actor_state_root WHERE singleton = 1"
            ).fetchone()[0]
        )


@pytest.mark.parametrize("store", _STORES)
def test_the_upgrade_keeps_every_message_and_open_request(
    tmp_path: Path, store: str
) -> None:
    database = tmp_path / "domain.db"
    shutil.copyfile(_PERSISTED / store, database)
    before = _stored_messages(database)
    expected = _open_requests(before)

    publish_message_log_upgrade(database, plan=plan_message_log_generation(database))

    after = _stored_messages(database)
    assert [message["message_id"] for message in after] == [
        message["message_id"] for message in before
    ]

    def read(queries: StoredMessageQueries) -> tuple[list[str], dict[str, list[str]]]:
        listed = [
            str(stored.message.message_id)
            for stored in queries.page(
                after=-1, limit=len(after) + 1, channel_ids=None, with_attachments=False
            )
        ]
        return listed, {
            channel: [
                str(stored.message.message_id)
                for stored in queries.open_requests(ChannelId(channel))
            ]
            for channel in expected
        }

    listed, open_requests = read_stored_messages(
        database, owner_id=_owner(database), through=len(after), read=read
    )
    assert listed == [str(message["message_id"]) for message in after]
    assert open_requests == expected
