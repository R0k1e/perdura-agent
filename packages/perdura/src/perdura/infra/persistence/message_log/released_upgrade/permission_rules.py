"""What the stored permission rules of a released Context become.

Released Hosts turned each grant of a file, a network endpoint, a Plugin or a
command outside the sandbox into an always-allow entry of the Instance at
their next start. Rules of these kinds decide nothing and are no longer
stored, so the conversion makes those entries once and drops the rules. So it
does with a prohibition of a workspace or of the Agent's own running work,
which never refused anything. Every other rule stays as it is: also a block on
a conversation or an MCP server, which a released Host deleted along with a
grant it turned.

The shapes and the protected paths are those the releases wrote and used.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import PurePath

from perdura.abi.plugin.permission import PERSON_ANSWERED_RESOURCES
from pydantic import JsonValue

from .stored_records import released_records

RELEASED_PERMISSION_RULES = "context.permission_rule"

_DECIDES_NOTHING = frozenset(
    {"filesystem", "network_endpoint", "plugin_binding", "execution_environment"}
)
_KINDS = (
    "write-outside",
    "read-protected",
    "shell-external",
    "plugin-change",
    "network",
)
_PROTECTED_IN_HOME = (
    ".ssh",
    ".aws",
    ".gnupg",
    "Library/Keychains",
    ".local/share/keyrings",
    ".local/share/kwalletd",
)
_SYSTEM_KEYCHAIN = PurePath("/Library/Keychains")

type _Record = Mapping[str, JsonValue]


def released_permission_rules(
    connection: sqlite3.Connection,
) -> tuple[dict[str, JsonValue], ...]:
    """The rules of a released Context store, in their stored order."""

    return tuple(
        json.loads(record.body)
        for record in released_records(connection, RELEASED_PERMISSION_RULES)
    )


def always_allow_entries(
    rules: Iterable[_Record],
    *,
    home: PurePath,
    instance_private_root: PurePath | None,
) -> tuple[dict[str, JsonValue], ...]:
    """The always-allow entries a released Host made of these rules, once each."""

    protected = (
        _SYSTEM_KEYCHAIN,
        *(home / name for name in _PROTECTED_IN_HOME),
        *(() if instance_private_root is None else (instance_private_root,)),
    )
    entries: list[dict[str, JsonValue]] = []
    for rule in rules:
        for entry in _entries(_object(rule), str(rule["level"]), protected):
            if entry not in entries:
                entries.append(entry)
    return tuple(entries)


def rule_stays(rule: _Record) -> bool:
    """Whether this rule decides something, and so remains with its Context."""

    target = _object(rule)
    kind = target["kind"]
    forbids = rule["level"] == "none"
    if kind == "all":
        return forbids
    if forbids and kind == "runtime_resource":
        return target["resource_kind"] in PERSON_ANSWERED_RESOURCES
    if forbids and kind == "context":
        return False
    return kind not in _DECIDES_NOTHING


def _object(rule: _Record) -> _Record:
    target = rule["object"]
    if not isinstance(target, dict):
        raise ValueError(f"A stored permission rule names no object: {rule.get('id')}")
    return target


def _entry(
    kind: str,
    target: JsonValue,
    *,
    extent: str = "exact",
    command: dict[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    return {
        "kind": kind,
        "target": str(target).strip(),
        "extent": extent,
        "command": command,
    }


def _entries(
    target: _Record, level: str, protected: tuple[PurePath, ...]
) -> tuple[dict[str, JsonValue], ...]:
    if level == "none":
        return ()
    match target["kind"]:
        case "all":
            return tuple(_entry(kind, "*") for kind in _KINDS)
        case "filesystem":
            path = str(target["path"])
            extent = "containing" if target.get("extent") == "directory" else "exact"
            kinds = (
                *(("write-outside",) if level == "read_write" else ()),
                *(
                    ("read-protected",)
                    if any(PurePath(path).is_relative_to(root) for root in protected)
                    else ()
                ),
            )
            return tuple(_entry(kind, path, extent=extent) for kind in kinds)
        case "network_endpoint":
            return (_entry("network", f"{target['host']}:{target['port']}"),)
        case "plugin_binding" if level == "read_write":
            return (_entry("plugin-change", target["package_name"]),)
        case "execution_environment" if target["boundary"] != "sandbox":
            return (_command_entry(target),)
        case _:
            return ()


def _command_entry(target: _Record) -> dict[str, JsonValue]:
    argv = target.get("argv")
    if not isinstance(argv, list) or not argv:
        return _entry("shell-external", target["boundary"])
    words = shlex.join(str(word) for word in argv)
    # v0.1.0 stored no input of a command.
    read = target.get("input_digest")
    if isinstance(read, str):
        kind, _, value = read.partition(":")
        words = f"{words} < stdin {kind}:{value[:12] if kind == 'sha256' else value}"
    return _entry(
        "shell-external",
        words,
        command={
            "argv": argv,
            "cwd": target["cwd"],
            "elevated": target["boundary"] == "elevated",
            "input_digest": read,
        },
    )


__all__ = [
    "RELEASED_PERMISSION_RULES",
    "always_allow_entries",
    "released_permission_rules",
    "rule_stays",
]
