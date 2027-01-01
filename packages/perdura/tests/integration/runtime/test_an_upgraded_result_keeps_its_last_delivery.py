"""Results of a v0.1.4 workspace that delivered its report twice."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.lived_instance import LivedInstance
from helpers.queued_inference import QueuedInferenceServer, configure_local_provider
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_records,
    rewrite_record,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio


def _deliver_again(store: Path, *, changed: bool) -> str:
    with closing(sqlite3.connect(store)) as connection, connection:
        (record,) = released_records(connection, "context.result_store")
        results = json.loads(record.body)
        (first,) = results["versions"]
        (second,) = (
            item.key
            for item in released_records(connection, "context.work_item")
            if item.fields["goal"] == "Second wording"
        )
        ref = first["ref"]
        if changed:
            (other,) = (
                item.key
                for item in released_records(connection, "context.resource")
                if item.key != first["file"]["resource"]["resource_id"]
            )
            ref = {**ref, "version": 2, "version_id": "revised-report"}
            file = first["file"]
            results["versions"].append(
                {
                    **first,
                    "ref": ref,
                    "file": {
                        **file,
                        "resource": {**file["resource"], "resource_id": other},
                    },
                    "title": "Revision",
                    "work_item_id": second,
                }
            )
        results["completions"].append(
            {"refs": [ref], "title": "Revision", "work_item_id": second}
        )
        rewrite_record(connection, "context.result_store", record.key, results)
    return second


@pytest.mark.parametrize("changed", [True, False], ids=["revised", "same-bytes"])
async def test_only_the_last_delivery_is_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, changed: bool
) -> None:
    lived = LivedInstance(tmp_path, monkeypatch)
    context = ContextId(lived.ids["watch_id"])
    owner = _deliver_again(context_store_path(lived.root, context), changed=changed)
    with QueuedInferenceServer(["Noted."] * 12) as inference:
        await configure_local_provider(lived.root, inference.port, monkeypatch)
        async with lived.opened() as host:
            page = await host.http.get(
                "/ui-api/v1/results", params={"context_id": context}
            )
            assert page.status_code == 200, page.text
            assert page.json()["total_count"] == 1
            (head,) = page.json()["items"]
            assert (head["title"], head["work_item_id"]) == ("Revision", owner)
            detail = await host.http.get(
                f"/ui-api/v1/contexts/{context}/results/{head['result_id']}"
            )
            assert detail.status_code == 200, detail.text
            assert [item["version"] for item in detail.json()["versions"]] == (
                [1, 2] if changed else [1]
            )
