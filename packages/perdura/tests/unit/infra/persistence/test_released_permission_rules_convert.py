"""The stored permission rules of a released Context, converted once.

Each rule is stored as v0.1.4 wrote it. The expected entries are the ones a
v0.1.4 Host stored for these rules at its next start.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from hashlib import sha256
from pathlib import Path, PurePath

import pytest
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.plugin.permission import ObjectPermissionRule
from perdura.infra.persistence.message_log.released_upgrade.permission_rules import (
    RELEASED_PERMISSION_RULES,
    always_allow_entries,
    released_permission_rules,
    rule_stays,
)

pytestmark = pytest.mark.contract_family("runtime.storage")

_RELEASED = (
    Path(__file__).parents[3]
    / "fixtures/persisted/released_step_work_1/retired_subscriptions/instance"
)
_HOME = PurePath("/Users/someone")
_PRIVATE = PurePath("/Users/someone/.perdura/_instance")
_DIGEST = "sha256:0123456789abcdef"
_ACCOUNT = {
    "instance_id": "local",
    "kind": "messaging_account",
    "owner": {"scope": "instance", "owner_id": "instance"},
    "platform": "example",
    "profile_name": "main",
    "account_identity": "account-one",
    "service_identity": "https://example.test/send",
}


def _file(path: str, extent: str = "exact") -> dict:
    return {
        "instance_id": "local",
        "namespace": "host",
        "owner_context_id": None,
        "path": path,
        "kind": "filesystem",
        "extent": extent,
    }


def _run(boundary: str, *argv: str, digest: str | None = None) -> dict:
    return {
        "instance_id": "local",
        "kind": "execution_environment",
        "context_id": "agent",
        "boundary": boundary,
        "principal_identity": "501",
        "argv": list(argv),
        "cwd": "/srv" if argv else None,
        "input_digest": digest,
    }


def _rule(target: dict, level: str = "read_write", **stated: object) -> dict:
    return {
        "id": sha256(json.dumps([target, level]).encode()).hexdigest(),
        "object": target,
        "level": level,
        "lifetime": "continuing",
        "owner_context_id": "agent",
        "goal_epoch": None,
        "provenance": "operator_edit",
        "approval_message_id": None,
        **stated,
    }


def _entry(kind: str, target: str, **stated: object) -> dict:
    return {"kind": kind, "target": target, "extent": "exact", "command": None} | stated


_ENDPOINT = {
    "instance_id": "local",
    "kind": "network_endpoint",
    "namespace": "task",
    "host": "api.example.test",
    "port": 443,
}
_PLUGIN = {
    "instance_id": "local",
    "kind": "plugin_binding",
    "context_id": "agent",
    "package_name": "mail-tools",
}
_ALL = {"instance_id": "local", "kind": "all"}
_KEY = "/Users/someone/.ssh/id_ed25519"
_WHOLE_COMMAND = {
    "argv": ["deploy", "the site"],
    "cwd": "/srv",
    "elevated": False,
    "input_digest": None,
}

_GRANTS = {
    "write-a-file": (_file("/srv/a.txt"), [_entry("write-outside", "/srv/a.txt")]),
    "write-a-folder": (
        _file("/srv/a", "directory"),
        [_entry("write-outside", "/srv/a", extent="containing")],
    ),
    "write-a-key": (
        _file(_KEY),
        [_entry("write-outside", _KEY), _entry("read-protected", _KEY)],
    ),
    "write-private-state": (
        _file(f"{_PRIVATE}/db"),
        [
            _entry("write-outside", f"{_PRIVATE}/db"),
            _entry("read-protected", f"{_PRIVATE}/db"),
        ],
    ),
    "reach-a-host": (_ENDPOINT, [_entry("network", "api.example.test:443")]),
    "change-a-plugin": (_PLUGIN, [_entry("plugin-change", "mail-tools")]),
    "run-in-the-sandbox": (_run("sandbox"), []),
    "run-anything-outside": (_run("host"), [_entry("shell-external", "host")]),
    "run-a-command": (
        _run("host", "deploy", "the site"),
        [_entry("shell-external", "deploy 'the site'", command=_WHOLE_COMMAND)],
    ),
    "run-a-script-as-root": (
        _run("elevated", "bash", digest=_DIGEST),
        [
            _entry(
                "shell-external",
                "bash < stdin sha256:0123456789ab",
                command={
                    "argv": ["bash"],
                    "cwd": "/srv",
                    "elevated": True,
                    "input_digest": _DIGEST,
                },
            )
        ],
    ),
    "everything": (
        _ALL,
        [
            _entry(kind, "*")
            for kind in (
                "write-outside",
                "read-protected",
                "shell-external",
                "plugin-change",
                "network",
            )
        ],
    ),
    "a-conversation": (_ACCOUNT, []),
}


def _converted(*rules: dict) -> list[dict]:
    return list(always_allow_entries(rules, home=_HOME, instance_private_root=_PRIVATE))


@pytest.mark.parametrize(("target", "entries"), _GRANTS.values(), ids=_GRANTS)
def test_a_grant_becomes_the_entries_a_released_host_made_of_it(
    target: dict, entries: list[dict]
) -> None:
    rule = _rule(target)
    ObjectPermissionRule.model_validate_json(json.dumps(rule))
    assert _converted(rule) == entries
    assert [
        AlwaysAllowEntry.model_validate_json(json.dumps(entry)).model_dump(mode="json")
        for entry in entries
    ] == entries
    # The lifetime and goal of a grant were never looked at.
    assert _converted(rule, _rule(target, lifetime="task", goal_epoch=3)) == entries
    assert _converted(_rule(target, "none")) == []


@pytest.mark.parametrize(
    ("target", "entries"),
    [
        (_file("/srv/a.txt"), []),
        (_file(_KEY), [_entry("read-protected", _KEY)]),
        (_PLUGIN, []),
        (_ENDPOINT, [_entry("network", "api.example.test:443")]),
    ],
    ids=["a-file", "a-key", "a-plugin", "a-host"],
)
def test_a_read_grant_becomes_no_more_than_a_read(
    target: dict, entries: list[dict]
) -> None:
    assert _converted(_rule(target, "read")) == entries


def test_a_blocked_conversation_or_mcp_server_stays_blocked_beside_a_grant(
    tmp_path: Path,
) -> None:
    """A released Host unblocked them when it converted a grant of their Context."""

    blocks = [
        _rule(target, "none")
        for target in (
            {
                "instance_id": "local",
                "kind": "mcp_server",
                "owner": {"scope": "context", "owner_id": "agent"},
                "name": "tools",
                "endpoint_identity": "https://tools.example.test/mcp",
            },
            {
                "instance_id": "local",
                "kind": "channel",
                "context_id": "agent",
                "channel_id": "conversation",
            },
            _ACCOUNT,
            _ALL,
        )
    ]
    grant = _rule(_file("/srv/a.txt"))
    dropped = [grant, _rule(_file(_KEY), "none"), _rule(_ALL)]
    source = next((_RELEASED / "contexts").glob("*/domain.db"))
    store = tmp_path / "domain.db"
    shutil.copyfile(source, store)
    with sqlite3.connect(store) as connection:
        connection.execute(
            "DELETE FROM actor_state_record WHERE partition = ?",
            (RELEASED_PERMISSION_RULES,),
        )
        for ordinal, rule in enumerate([*dropped, *blocks]):
            ObjectPermissionRule.model_validate_json(json.dumps(rule))
            body = json.dumps(rule)
            connection.execute(
                "INSERT INTO actor_state_record (partition, record_key, ordinal, "
                "payload_json, payload_sha256, last_changed_position) "
                "VALUES (?, ?, ?, ?, ?, 1)",
                (
                    RELEASED_PERMISSION_RULES,
                    rule["id"],
                    ordinal,
                    body,
                    sha256(body.encode()).hexdigest(),
                ),
            )
        rules = released_permission_rules(connection)

    assert [rule for rule in rules if rule_stays(rule)] == blocks
    assert _converted(grant) == [_entry("write-outside", "/srv/a.txt")]
