"""The grants of a released Context reach Settings once; its blocks stay.

The store is one a v0.1.4 Host left after a person set the rules of its
personal Agent. A plain restart of v0.1.4 stored the four entries below for
it and then deleted every rule, blocks included.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_RELEASED = (
    Path(__file__).parents[2] / "fixtures/persisted/released_grants_1/grants_and_blocks"
)
# What v0.1.4 stored at its next start, in its order.
_ENTRIES = [
    {
        "kind": "write-outside",
        "target": "/srv/ledger",
        "extent": "containing",
        "command": None,
    },
    {
        "kind": "network",
        "target": "api.example.test:443",
        "extent": "exact",
        "command": None,
    },
    {
        "kind": "plugin-change",
        "target": "mail-tools",
        "extent": "exact",
        "command": None,
    },
    {
        "kind": "shell-external",
        "target": "deploy 'the site'",
        "extent": "exact",
        "command": {
            "argv": ["deploy", "the site"],
            "cwd": "/srv",
            "elevated": False,
            "input_digest": None,
        },
    },
]
# What the rules of the Context still decide.
_BLOCKS = [("mcp_server", "tracker"), ("context", "blocked-conversation")]


def _released(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    identities = json.loads((_RELEASED / "identities.json").read_text())
    return root, str(identities["context_id"])


async def _read(
    host: LaneHost, context_id: str
) -> tuple[object, list[tuple[str, str]]]:
    settings = await host.http.get("/ui-api/v1/settings/instance")
    assert settings.status_code == 200, settings.text
    (allowed,) = (
        field["effective_value"]
        for field in settings.json()["fields"]
        if field["key"] == "execution.always_allow"
    )
    rules = await host.http.get(f"/ui-api/v1/contexts/{context_id}/permissions")
    assert rules.status_code == 200, rules.text
    kept = [
        (
            rule["object"]["kind"],
            rule["object"].get("name") or rule["object"].get("context_id"),
        )
        for rule in rules.json()["local_permissions"]["rules"]
    ]
    return allowed, kept


async def test_each_grant_becomes_the_entry_a_restart_made_and_blocks_stay(
    tmp_path: Path,
) -> None:
    root, context_id = _released(tmp_path)
    async with open_lane_host(root) as host:
        allowed, kept = await _read(host, context_id)
    assert allowed == _ENTRIES
    assert kept == _BLOCKS
    # A second start adds nothing.
    async with open_lane_host(root) as host:
        assert await _read(host, context_id) == (allowed, kept)


async def test_the_instance_takes_the_entries_whatever_order_stores_are_given(
    tmp_path: Path,
) -> None:
    root, context_id = _released(tmp_path)
    instance = root / "_instance/db/domain.db"
    context = context_store_path(root, ContextId(context_id))
    # Given the Context store first, the runner still publishes the Instance first.
    await run_message_log_generation_upgrades(root, (context, instance))
    async with open_lane_host(root) as host:
        assert await _read(host, context_id) == (_ENTRIES, _BLOCKS)


async def test_an_entry_the_person_removed_stays_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # v0.1.4 stored the entries of an archived Agent's and Personal's grants at
    # a start; the person then removed two of them in Settings. The archived
    # Agent still holds its rules, and a later v0.1.4 start put nothing back.
    root = tmp_path / "instance"
    released = _RELEASED.parent / "removed_grant"
    shutil.copytree(released / "instance", root)
    identities = json.loads((released / "identities.json").read_text())
    async with scripted_inference(root, monkeypatch, ()):
        for _ in range(2):
            async with open_lane_host(root) as host:
                allowed, _kept = await _read(host, str(identities["archived_id"]))
            assert isinstance(allowed, list)
            assert [entry["target"] for entry in allowed] == ["mail-tools"]
