from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote
from zipfile import ZipFile

import anyio
import httpx
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_history import MessageHistoryPage
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.instance_lock import InstanceLock, instance_lock_path
from perdura.kernel.instance.run_manifest import (
    RECORD_RUN_MANIFEST,
    RUN_MANIFEST_RECORDED_NAME,
    RunManifestRecorded,
)
from perdura.kernel.messaging.command import is_command_fingerprint
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter
from python_release import REPO_ROOT, verify_artifact_bundle

_OBJECT = TypeAdapter(dict[str, JsonValue])
_ARRAY = TypeAdapter(list[JsonValue])
_RETIRED_DIAGNOSTICS_PLUGIN = "observability"
_PROOF_CAPTURE_POLICY: dict[str, JsonValue] = {
    "trace_enabled": False,
    "retention_max_diagnostics": 800,
    "evaluation_preset": False,
}
_ACTIVITY_INDEX = "idx_message_log_name_time_seq"
_ACTIVITY_INDEX_SQL = (
    "CREATE INDEX idx_message_log_name_time_seq "
    "ON message_log (name, occurred_at DESC, seq DESC)"
)
# Each canonical table with the statements that read and copy it: the log and
# the objects of every store, and the state tables of a released Context that
# this build has not upgraded yet.
_CANONICAL_TABLES = {
    "message_log": (
        "SELECT * FROM message_log",
        "INSERT INTO message_log VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
    ),
    "object": (
        "SELECT * FROM object",
        "INSERT INTO object VALUES (?, ?, ?, ?, ?)",
    ),
    "object_lookup": (
        "SELECT * FROM object_lookup",
        "INSERT INTO object_lookup VALUES (?, ?, ?, ?)",
    ),
    "actor_state_root": (
        "SELECT * FROM actor_state_root",
        "INSERT INTO actor_state_root VALUES (?, ?, ?, ?, ?)",
    ),
    "actor_state_partition": (
        "SELECT * FROM actor_state_partition",
        "INSERT INTO actor_state_partition VALUES (?, ?, ?)",
    ),
    "actor_state_record": (
        "SELECT * FROM actor_state_record",
        "INSERT INTO actor_state_record VALUES (?, ?, ?, ?, ?, ?)",
    ),
}


def _held_tables(connection: sqlite3.Connection) -> tuple[str, ...]:
    held = {
        name
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table'"
        )
    }
    return tuple(name for name in _CANONICAL_TABLES if name in held)


def _table_contents(
    connection: sqlite3.Connection,
) -> dict[str, tuple[tuple[object, ...], ...]]:
    return {
        name: tuple(sorted(connection.execute(_CANONICAL_TABLES[name][0]), key=repr))
        for name in _held_tables(connection)
    }


class _ActivityFixture(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = Field(ge=1, le=1)
    context_id: str = Field(min_length=1)
    foreign_context_id: str = Field(min_length=1)
    submission_ids: tuple[str, ...] = Field(min_length=2)
    creation_message_id: str = Field(min_length=1)


def _canonical_databases(instance_root: Path) -> tuple[Path, ...]:
    instance = instance_root / "_instance" / "db" / "domain.db"
    return tuple(
        sorted(
            (
                *((instance,) if instance.is_file() else ()),
                *(instance_root / "contexts").glob("*/domain.db"),
            )
        )
    )


def _canonical_root_snapshot(instance_root: Path) -> dict[str, str]:
    snapshots: dict[str, str] = {}
    for path in _canonical_databases(instance_root):
        with closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        ) as connection:
            content = (
                tuple(connection.execute("PRAGMA application_id")),
                tuple(connection.execute("PRAGMA user_version")),
                tuple(
                    connection.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
                    )
                ),
                tuple(
                    connection.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='index' AND name <> ? ORDER BY name",
                        (_ACTIVITY_INDEX,),
                    )
                ),
                _table_contents(connection),
            )
        snapshots[str(path.relative_to(instance_root))] = sha256(
            repr(content).encode()
        ).hexdigest()
    if not snapshots:
        raise ValueError("Activity fixture has no canonical Context databases")
    return snapshots


@dataclass(frozen=True)
class _StartupDatabaseEvidence:
    metadata: tuple[tuple[tuple[object, ...], ...], ...]
    tables: dict[str, tuple[tuple[object, ...], ...]]


def _message_position(row: tuple[object, ...]) -> int:
    position = row[0]
    if type(position) is not int:
        raise ValueError("installed canonical Message position is invalid")
    return position


def _capture_startup_evidence(
    instance_root: Path,
) -> dict[str, _StartupDatabaseEvidence]:
    evidence: dict[str, _StartupDatabaseEvidence] = {}
    for path in _canonical_databases(instance_root):
        with closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        ) as connection:
            metadata = (
                tuple(connection.execute("PRAGMA application_id")),
                tuple(connection.execute("PRAGMA user_version")),
                tuple(
                    connection.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
                    )
                ),
                tuple(
                    connection.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='index' AND name <> ? ORDER BY name",
                        (_ACTIVITY_INDEX,),
                    )
                ),
            )
            tables = _table_contents(connection)
        evidence[str(path.relative_to(instance_root))] = _StartupDatabaseEvidence(
            metadata, tables
        )
    return evidence


def _verify_manifest_only_startup(
    instance_root: Path,
    baseline: dict[str, _StartupDatabaseEvidence],
    history: object,
) -> None:
    page = MessageHistoryPage.model_validate(history)
    if len(page.records) != 1 or page.next_after_position is not None:
        raise ValueError(
            "installed Host startup must commit exactly one observed manifest"
        )
    observed = page.records[0]
    payload = RunManifestRecorded.model_validate(observed.data)
    after = _capture_startup_evidence(instance_root)
    if after.keys() != baseline.keys():
        raise ValueError("installed Host startup changed canonical database ownership")
    instance_path = "_instance/db/domain.db"
    for relative, before in baseline.items():
        resulting = after[relative]
        if relative != instance_path:
            if resulting != before:
                raise ValueError(
                    "installed Host startup changed canonical Context data"
                )
            continue
        if resulting.metadata != before.metadata or any(
            resulting.tables[name] != rows
            for name, rows in before.tables.items()
            if name != "message_log"
        ):
            raise ValueError(
                "installed Host startup changed Instance business records or format"
            )
        old_messages = before.tables["message_log"]
        high_water = max((_message_position(row) for row in old_messages), default=0)
        prefix = tuple(
            row
            for row in resulting.tables["message_log"]
            if _message_position(row) <= high_water
        )
        appended = tuple(
            row
            for row in resulting.tables["message_log"]
            if _message_position(row) > high_water
        )
        if prefix != old_messages or len(appended) != 1:
            raise ValueError(
                "installed Host startup changed immutable history or added extra facts"
            )
        manifests = tuple(
            row for row in old_messages if row[7] == RUN_MANIFEST_RECORDED_NAME
        )
        if not manifests:
            raise ValueError("installed fixture has no prior canonical Host manifest")
        prior = max(manifests, key=_message_position)
        if not isinstance(prior[13], str) or not isinstance(prior[8], str):
            raise ValueError("installed fixture manifest is not typed JSON")
        prior_payload = _OBJECT.validate_json(prior[13])
        if payload.model_dump(mode="json") != {
            field: prior_payload.get(field)
            for field in RunManifestRecorded.model_fields
        }:
            raise ValueError("installed Host manifest changed its context bounds")
        if observed.source.model_dump(mode="json") != _OBJECT.validate_json(prior[8]):
            raise ValueError("installed Host manifest has another recorded producer")
        if (
            observed.scope is not MessageScope.INSTANCE
            or observed.position != high_water + 1
            or observed.command_name != RECORD_RUN_MANIFEST
            or observed.message_name != RUN_MANIFEST_RECORDED_NAME
            or observed.batch_index != 0
            or observed.batch_size != 1
            or observed.schema_version != 1
            or observed.reply_to is not None
            or observed.caused_by is not None
            or not is_command_fingerprint(observed.command_fingerprint)
            or any(
                row[1] == observed.command_id or row[6] == observed.message_id
                for row in old_messages
            )
        ):
            raise ValueError(
                "installed Host manifest has invalid identity or receipt framing"
            )
        row = appended[0]
        expected = (
            observed.position,
            observed.command_id,
            observed.command_name,
            observed.command_fingerprint,
            observed.batch_index,
            observed.batch_size,
            observed.message_id,
            observed.message_name,
        )
        if row[:8] != expected or row[9:13] != (
            observed.occurred_at,
            observed.reply_to,
            observed.caused_by,
            observed.schema_version,
        ):
            raise ValueError("installed Host persisted another manifest receipt")
        if not isinstance(row[8], str) or not isinstance(row[13], str):
            raise ValueError("installed Host persisted an invalid manifest payload")
        if (
            _OBJECT.validate_json(row[8]) != observed.source.model_dump(mode="json")
            or RunManifestRecorded.model_validate_json(row[13]) != payload
        ):
            raise ValueError("installed Host persisted another observed manifest")
    if instance_path not in baseline:
        raise ValueError("installed fixture has no canonical Instance database")


def _canonical_high_waters(instance_root: Path) -> dict[str, int]:
    high_waters: dict[str, int] = {}
    for path in _canonical_databases(instance_root):
        with closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        ) as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM message_log"
            ).fetchone()
        if row is None or type(row[0]) is not int:
            raise ValueError(f"{path}: canonical Message high-water is invalid")
        high_waters[str(path.relative_to(instance_root))] = row[0]
    return high_waters


def _canonical_change_diagnostics(
    instance_root: Path,
    before: dict[str, str],
    after: dict[str, str],
    high_waters_before: dict[str, int],
) -> list[dict[str, JsonValue]]:
    high_waters_after = _canonical_high_waters(instance_root)
    changes: list[dict[str, JsonValue]] = []
    for relative in sorted(before.keys() | after.keys()):
        if before.get(relative) == after.get(relative):
            continue
        high_water_before = high_waters_before.get(relative)
        high_water_after = high_waters_after.get(relative)
        appended: list[JsonValue] = []
        if high_water_after is not None:
            path = instance_root / relative
            with closing(
                sqlite3.connect(
                    f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True
                )
            ) as connection:
                for sequence, name in connection.execute(
                    "SELECT seq, name FROM message_log WHERE seq > ? ORDER BY seq LIMIT 16",
                    (0 if high_water_before is None else high_water_before,),
                ):
                    if type(sequence) is not int or not isinstance(name, str):
                        raise ValueError(
                            f"{path}: appended Message metadata is invalid"
                        )
                    appended.append({"seq": sequence, "name": name})
        changes.append(
            {
                "path": relative,
                "before_high_water": high_water_before,
                "after_high_water": high_water_after,
                "appended_messages": appended,
            }
        )
    return changes


def _fixture_files(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _normalized_sql(sql: str) -> str:
    return " ".join(sql.rstrip(";").split()).casefold()


def _copy_activity_fixture(source: Path, destination: Path) -> _ActivityFixture:
    evidence = _ActivityFixture.model_validate_json(
        (source / "activity-proof.json").read_text()
    )
    source_instance = source / "instance"
    source_files = _fixture_files(source)
    canonical = _canonical_root_snapshot(source_instance)
    databases = _canonical_databases(source_instance)
    statements_by_path: dict[Path, tuple[str, ...]] = {}
    for path in databases:
        with closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
        ) as connection:
            declared = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
                (_ACTIVITY_INDEX,),
            ).fetchone()
            if declared is not None and _normalized_sql(
                str(declared[0])
            ) != _normalized_sql(_ACTIVITY_INDEX_SQL):
                raise ValueError(
                    "Activity fixture has an incorrect declared Activity index"
                )
            statements_by_path[path] = tuple(
                statement
                for (statement,) in connection.execute(
                    "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL "
                    "ORDER BY CASE type WHEN 'table' THEN 0 ELSE 1 END, name"
                )
                if _normalized_sql(statement) != _normalized_sql(_ACTIVITY_INDEX_SQL)
            )
    canonical_directories = {path.parent for path in databases}

    def omit_canonical_databases(directory: str, names: list[str]) -> set[str]:
        if Path(directory) not in canonical_directories:
            return set()
        return set(names).intersection({"domain.db", "domain.db-wal", "domain.db-shm"})

    shutil.copytree(
        source_instance,
        destination,
        ignore=omit_canonical_databases,
    )
    for path, statements in statements_by_path.items():
        target = destination / path.relative_to(source_instance)
        with closing(sqlite3.connect(target)) as connection:
            for statement in statements:
                connection.execute(statement)
            with closing(
                sqlite3.connect(
                    f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True
                )
            ) as original:
                for name in _held_tables(original):
                    read, insert = _CANONICAL_TABLES[name]
                    connection.executemany(insert, original.execute(read))
                for pragma in ("application_id", "user_version"):
                    value = original.execute(f"PRAGMA {pragma}").fetchone()
                    if value is None or type(value[0]) is not int:
                        raise ValueError(f"Activity fixture has no {pragma}")
                    connection.execute(f"PRAGMA {pragma} = {value[0]}")
            connection.commit()
    if _canonical_root_snapshot(destination) != canonical:
        raise ValueError(
            "Activity fixture authorship changed canonical records or format"
        )
    if _fixture_files(source) != source_files:
        raise ValueError("Activity fixture source changed during read-only copying")
    return evidence


def _require_declared_activity_index(path: Path) -> None:
    with closing(
        sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    ) as connection:
        declared = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (_ACTIVITY_INDEX,),
        ).fetchone()
    if declared is None or _normalized_sql(str(declared[0])) != _normalized_sql(
        _ACTIVITY_INDEX_SQL
    ):
        raise ValueError(
            f"{path}: installed owner did not initialize the declared Activity index"
        )


def _require_initialized_activity_indexes(instance_root: Path) -> None:
    for path in _canonical_databases(instance_root):
        _require_declared_activity_index(path)


async def _verify_native_activity(
    client: httpx.AsyncClient,
    request_headers: dict[str, str],
    evidence: _ActivityFixture,
) -> None:
    path = f"/ui-api/v1/contexts/{quote(evidence.context_id, safe='')}/activity"
    cursor: str | None = None
    high_water: JsonValue = None
    for expected in evidence.submission_ids:
        params = {"filter": "results", "limit": "1"}
        if cursor is not None:
            params["cursor"] = cursor
        response = await client.get(path, params=params, headers=request_headers)
        response.raise_for_status()
        page = _OBJECT.validate_json(response.content)
        if (
            page.get("context_id") != evidence.context_id
            or page.get("filter") != "results"
        ):
            raise ValueError(
                "installed Activity page returned a foreign owner or filter"
            )
        rows = page.get("items")
        if (
            not isinstance(rows, list)
            or len(rows) != 1
            or not isinstance(rows[0], dict)
            or rows[0].get("kind") != "result_submission"
            or rows[0].get("message_id") != expected
        ):
            raise ValueError(
                "installed Activity pagination lost an immutable submission version"
            )
        if high_water is None:
            high_water = page.get("source_high_water")
        if type(high_water) is not int or page.get("source_high_water") != high_water:
            raise ValueError(
                "installed Activity pagination changed its frozen high-water"
            )
        continuation = page.get("next_cursor")
        if continuation is not None and not isinstance(continuation, str):
            raise ValueError("installed Activity cursor is invalid")
        if expected != evidence.submission_ids[-1]:
            if not continuation:
                raise ValueError("installed Activity omitted its continuation cursor")
            for refused_path, refused_params in (
                (path, {"filter": "decisions", "cursor": continuation}),
                (
                    f"/ui-api/v1/contexts/{quote(evidence.foreign_context_id, safe='')}/activity",
                    {"filter": "results", "cursor": continuation},
                ),
            ):
                refused = await client.get(
                    refused_path, params=refused_params, headers=request_headers
                )
                problem = _OBJECT.validate_json(refused.content)
                detail = problem.get("detail")
                if (
                    refused.status_code != 400
                    or not isinstance(detail, dict)
                    or detail.get("code") != "validation"
                ):
                    raise ValueError(
                        "installed Activity accepted a foreign or changed-filter cursor"
                    )
        cursor = continuation
    if cursor is not None:
        raise ValueError(
            "installed Activity returned unexpected additional submission history"
        )
    creation: list[str] = []
    cursor = None
    seen: set[str] = set()
    while True:
        params = {"filter": "all", "limit": "1"}
        if cursor is not None:
            params["cursor"] = cursor
        response = await client.get(path, params=params, headers=request_headers)
        response.raise_for_status()
        page = _OBJECT.validate_json(response.content)
        rows = page.get("items")
        if page.get("creation_evidence") != "available" or not isinstance(rows, list):
            raise ValueError("installed Activity lost its known creation evidence")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("installed Activity returned an invalid fact")
            if row.get("kind") == "creation":
                identity = row.get("message_id")
                if not isinstance(identity, str):
                    raise ValueError("installed Activity creation has no identity")
                creation.append(identity)
        continuation = page.get("next_cursor")
        if continuation is None:
            break
        if (
            not isinstance(continuation, str)
            or not continuation
            or continuation in seen
        ):
            raise ValueError("installed Activity did not advance its continuation")
        seen.add(continuation)
        cursor = continuation
    if creation != [evidence.creation_message_id]:
        raise ValueError("installed Activity did not retain its exact creation anchor")


def _verify_native_package_contents(wheels: tuple[Path, ...]) -> None:
    retired_package_prefix = "perdura/plugins/builtin/observability/"
    retired_adapter_modules = {
        "perdura/contracts/observability_plugin.py",
        "perdura/abi/plugin/tracing_capture.py",
    }
    for wheel in wheels:
        with ZipFile(wheel) as archive:
            retired_members = tuple(
                name
                for name in archive.namelist()
                if name.startswith(retired_package_prefix)
                or name in retired_adapter_modules
            )
        if retired_members:
            raise ValueError(
                f"{wheel}: retired diagnostic Plugin members remain: {retired_members}"
            )


def _require_capture_policy(values: dict[str, JsonValue], location: str) -> None:
    for name, expected in _PROOF_CAPTURE_POLICY.items():
        actual = values.get(name)
        if type(actual) is not type(expected) or actual != expected:
            raise ValueError(
                f"{location}: capture setting {name!r} differs from the pre-start policy"
            )


def _observation_snapshot(proof_root: Path) -> dict[str, str]:
    return {
        path.name: sha256(path.read_bytes()).hexdigest()
        for pattern in (
            "runtime-diagnostics.db*",
            "traces.db*",
            "_instance/logs/diagnostics*.jsonl",
        )
        for path in (proof_root / "instance").glob(pattern)
    }


async def _verify_existing_instance_index_initialization(
    executable: Path, proof_root: Path, environment: dict[str, str]
) -> None:
    instance_root = proof_root / "instance"
    canonical_before = _canonical_root_snapshot(instance_root)
    observation_before = _observation_snapshot(proof_root)
    with anyio.fail_after(60):
        read = await anyio.run_process(
            [str(executable), "settings", "get"],
            cwd=proof_root,
            env=environment,
            check=True,
        )
    _require_capture_policy(
        _OBJECT.validate_json(read.stdout), "installed existing settings CLI"
    )
    if _observation_snapshot(proof_root) != observation_before:
        raise ValueError(
            "installed settings-only CLI changed observation storage before resident startup"
        )
    if _canonical_root_snapshot(instance_root) != canonical_before:
        raise ValueError(
            "installed Instance index initialization changed canonical records, state or format"
        )
    _require_declared_activity_index(instance_root / "_instance" / "db" / "domain.db")


async def _prepare_native_capture_policy(
    executable: Path, proof_root: Path, environment: dict[str, str]
) -> None:
    observation_before = _observation_snapshot(proof_root)
    with anyio.fail_after(60):
        await anyio.run_process(
            [
                str(executable),
                "settings",
                "set",
                "--no-trace-enabled",
                "--retention-max-diagnostics",
                "800",
                "--no-evaluation-preset",
            ],
            cwd=proof_root,
            env=environment,
            check=True,
        )
        read = await anyio.run_process(
            [str(executable), "settings", "get"],
            cwd=proof_root,
            env=environment,
            check=True,
        )
    _require_capture_policy(
        _OBJECT.validate_json(read.stdout), "installed settings CLI"
    )
    if _observation_snapshot(proof_root) != observation_before:
        raise ValueError(
            "installed settings-only CLI changed observation storage before resident startup"
        )


async def _verify_native_diagnostics(
    client: httpx.AsyncClient, request_headers: dict[str, str]
) -> None:
    settings = await client.get("/ui-api/v1/settings/instance", headers=request_headers)
    settings.raise_for_status()
    fields = _OBJECT.validate_json(settings.content).get("fields")
    if not isinstance(fields, list):
        raise ValueError("installed native settings document has no field list")
    capture_values: dict[str, JsonValue] = {}
    for field in fields:
        if not isinstance(field, dict):
            raise ValueError("installed native settings contains an invalid field")
        key = field.get("key")
        if isinstance(key, str) and key.startswith("diagnostics."):
            capture_values[key.removeprefix("diagnostics.")] = field.get(
                "effective_value"
            )
            metadata = field.get("metadata")
            if (
                not isinstance(metadata, dict)
                or metadata.get("restart_required") is not True
            ):
                raise ValueError(
                    f"installed native setting {key!r} does not state restart application"
                )
    _require_capture_policy(capture_values, "installed Host settings")
    for route in ("system", "usage", "attention", "traces"):
        response = await client.get(
            f"/ui-api/v1/diagnostics/{route}", headers=request_headers
        )
        response.raise_for_status()
        if route == "traces" and _ARRAY.validate_json(response.content):
            raise ValueError(
                "installed Host captures local traces despite the pre-start disabled policy"
            )

    response = await client.get("/ui-api/v1/plugins/catalog", headers=request_headers)
    response.raise_for_status()
    catalog = _OBJECT.validate_json(response.content)
    packages = catalog.get("packages")
    bindings = catalog.get("bindings")
    if not isinstance(packages, list) or not isinstance(bindings, dict):
        raise ValueError(
            "installed Plugin Catalog has an invalid package/binding projection"
        )
    instance_bindings = bindings.get("instance")
    if not isinstance(instance_bindings, list):
        raise ValueError("installed Plugin Catalog has no Instance binding list")
    for item in (*packages, *instance_bindings):
        if not isinstance(item, dict):
            raise ValueError(
                "installed Plugin Catalog contains an invalid package/binding"
            )
        if item.get("name") == _RETIRED_DIAGNOSTICS_PLUGIN:
            raise ValueError(
                "installed Host still exposes the retired diagnostic Plugin"
            )
    for path in (
        "/ui-api/v1/plugins/observability/ports",
        "/ui-api/v1/plugins/observability/1.0.0/package",
    ):
        retired = await client.get(path, headers=request_headers)
        if retired.status_code != 404:
            raise ValueError(
                f"installed retired diagnostic entry {path!r}: expected 404, got {retired.status_code}"
            )


def _verify_installed_provenance(
    tool_root: Path, expected_wheels: tuple[Path, ...]
) -> None:
    expected_urls = {path.as_uri() for path in expected_wheels}
    direct_url_files = tuple(
        tool_root.glob("*/lib/python*/site-packages/*.dist-info/direct_url.json")
    )
    observed_urls: set[str] = set()
    for direct_url_file in direct_url_files:
        payload = json.loads(direct_url_file.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"{direct_url_file}: direct_url.json must be an object")
        url = payload.get("url")
        if isinstance(url, str):
            observed_urls.add(url)
            if url in expected_urls:
                license_path = direct_url_file.parent / "licenses/LICENSE"
                if (
                    not license_path.is_file()
                    or license_path.is_symlink()
                    or not license_path.resolve().is_relative_to(tool_root.resolve())
                    or license_path.read_bytes() != (REPO_ROOT / "LICENSE").read_bytes()
                ):
                    raise ValueError(
                        f"{license_path}: installed canonical LICENSE is missing or changed"
                    )
    if not expected_urls.issubset(observed_urls):
        raise ValueError(
            f"{tool_root}: installed first-party provenance mismatch; "
            f"missing={sorted(expected_urls - observed_urls)}"
        )


def isolated_install_command(
    cli_wheel: Path, dependency_wheels: tuple[Path, ...]
) -> tuple[str, ...]:
    if not cli_wheel.is_absolute() or not all(
        path.is_absolute() for path in dependency_wheels
    ):
        raise ValueError("wheel inputs must be absolute paths")
    command = ["uv", "tool", "install", str(cli_wheel)]
    for wheel in dependency_wheels:
        command.extend(("--with", str(wheel)))
    return tuple(command)


async def _prove_runtime(
    executable: Path,
    proof_root: Path,
    environment: dict[str, str],
    activity_fixture: _ActivityFixture | None = None,
) -> None:
    if activity_fixture is not None:
        await _verify_existing_instance_index_initialization(
            executable, proof_root, environment
        )
    await _prepare_native_capture_policy(executable, proof_root, environment)
    canonical_before = (
        None
        if activity_fixture is None
        else _canonical_root_snapshot(proof_root / "instance")
    )
    high_waters_before = (
        {}
        if activity_fixture is None
        else _canonical_high_waters(proof_root / "instance")
    )
    startup_baseline = (
        None
        if activity_fixture is None
        else _capture_startup_evidence(proof_root / "instance")
    )
    observed_manifest: MessageHistoryPage | None = None
    instance = proof_root / "instance"
    process = await anyio.open_process(
        [str(executable), "start", "--port", "0", "--no-open"],
        cwd=proof_root,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    captured = bytearray()
    try:
        if process.stdout is None:
            raise ValueError(f"{executable}: resident process stdout is unavailable")
        with anyio.fail_after(60):
            while b"resident ApplicationServices ready" not in captured:
                try:
                    chunk = await process.stdout.receive()
                except anyio.EndOfStream as error:
                    return_code = await process.wait()
                    raise ValueError(
                        f"{executable}: resident process exited before readiness; "
                        f"return_code={return_code}; "
                        f"output={captured.decode(errors='replace')!r}"
                    ) from error
                captured.extend(chunk)
                if process.returncode is not None:
                    raise ValueError(
                        f"{executable}: resident process exited before readiness; "
                        f"output={captured.decode(errors='replace')!r}"
                    )
        holder = InstanceLock.read_live_holder(instance_lock_path(instance))
        if holder is None or holder.listen_origin is None:
            raise ValueError("Installed Host did not report its loopback listener")
        origin = httpx.URL(holder.listen_origin)
        if holder.listen_origin != f"http://127.0.0.1:{origin.port}":
            raise ValueError("Installed Host did not bind an ephemeral loopback port")
        request_headers = {
            "X-Request-ID": "installed-release-proof",
            "Authorization": f"Bearer {InstanceApiToken(instance).read()}",
        }
        async with httpx.AsyncClient(
            base_url=holder.listen_origin, timeout=15, follow_redirects=True
        ) as client:
            health = await client.get("/health", headers=request_headers)
            health.raise_for_status()
            dashboard = await client.get("/")
            dashboard.raise_for_status()
            setup = await client.get("/ui-api/v1/setup/status", headers=request_headers)
            setup.raise_for_status()
            quick = await client.post(
                "/ui-api/v1/health/check",
                headers=request_headers,
                json={"profile": "quick"},
            )
            quick.raise_for_status()
            await _verify_native_diagnostics(client, request_headers)
            if activity_fixture is not None:
                with anyio.fail_after(60):
                    await _verify_native_activity(
                        client, request_headers, activity_fixture
                    )
                history = await client.get(
                    "/ui-api/v1/instance/history/messages",
                    params={
                        "after_position": high_waters_before["_instance/db/domain.db"],
                        "limit": 2,
                    },
                    headers=request_headers,
                )
                history.raise_for_status()
                observed_manifest = MessageHistoryPage.model_validate_json(
                    history.content
                )
        await anyio.run_process(
            [
                str(executable),
                "export",
                "diagnose",
                "--output",
                str(proof_root / "diagnosis.zip"),
            ],
            cwd=proof_root,
            env=environment,
            check=True,
        )
        if not (proof_root / "diagnosis.zip").is_file():
            raise ValueError(
                f"{executable}: diagnostic export did not create diagnosis.zip"
            )
    finally:
        if process.returncode is None:
            process.terminate()
            with anyio.fail_after(20):
                await process.wait()
    if canonical_before is not None and startup_baseline is not None:
        canonical_after = _canonical_root_snapshot(proof_root / "instance")
        try:
            if observed_manifest is None:
                raise ValueError(
                    "installed Host did not expose its canonical startup manifest"
                )
            _verify_manifest_only_startup(
                proof_root / "instance", startup_baseline, observed_manifest
            )
        except ValueError as error:
            changes = _canonical_change_diagnostics(
                proof_root / "instance",
                canonical_before,
                canonical_after,
                high_waters_before,
            )
            raise ValueError(
                f"installed Host startup violated its exact manifest transition: {error}; "
                f"changes={json.dumps(changes, sort_keys=True)}"
            ) from error
        _require_initialized_activity_indexes(proof_root / "instance")


async def _verify_install_async(
    artifact_dir: Path,
    manifest_path: Path,
    source_sha: str,
    activity_fixture: Path | None = None,
) -> None:
    manifest = verify_artifact_bundle(artifact_dir, manifest_path, source_sha)
    wheels = tuple(
        (artifact_dir / item.filename).resolve()
        for item in manifest.artifacts
        if item.kind == "wheel"
    )
    cli_matches = tuple(
        path
        for path in wheels
        if path.name.lower().replace("-", "_").startswith("perdura_cli_")
    )
    if len(cli_matches) != 1:
        raise ValueError(
            f"{artifact_dir}: expected one perdura-cli wheel, got {cli_matches}"
        )
    cli_wheel = cli_matches[0]
    dependencies = tuple(path for path in wheels if path != cli_wheel)
    _verify_native_package_contents(wheels)
    with tempfile.TemporaryDirectory(prefix="perdura-release-proof-") as temp:
        proof_root = Path(temp)
        environment = os.environ | {
            "UV_TOOL_DIR": str(proof_root / "tools"),
            "UV_TOOL_BIN_DIR": str(proof_root / "bin"),
            "PERDURA_INSTANCE_DIR": str(proof_root / "instance"),
            "PYTHONPATH": "",
        }
        # The Dashboard contract is generated with the locked FastAPI and
        # Pydantic versions. The desktop build uses the same production graph.
        constraints = proof_root / "constraints.txt"
        subprocess.run(
            [
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--no-hashes",
                "--no-emit-workspace",
                "--package",
                "perdura-cli",
                "--format",
                "requirements-txt",
                "--output-file",
                str(constraints),
            ],
            cwd=REPO_ROOT,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                *isolated_install_command(cli_wheel, dependencies),
                "--constraints",
                str(constraints),
            ],
            cwd=proof_root,
            env=environment,
            check=True,
        )
        executable = (
            proof_root / "bin" / ("perdura.exe" if os.name == "nt" else "perdura")
        )
        subprocess.run(
            [str(executable), "--help"],
            cwd=proof_root,
            env=environment,
            check=True,
            timeout=30,
        )
        _verify_installed_provenance(proof_root / "tools", wheels)
        source_files = (
            None if activity_fixture is None else _fixture_files(activity_fixture)
        )
        activity_evidence = (
            None
            if activity_fixture is None
            else _copy_activity_fixture(activity_fixture, proof_root / "instance")
        )
        await _prove_runtime(executable, proof_root, environment, activity_evidence)
        if (
            activity_fixture is not None
            and _fixture_files(activity_fixture) != source_files
        ):
            raise ValueError("installed Activity proof modified its source fixture")


def verify_install(
    artifact_dir: Path,
    manifest_path: Path,
    source_sha: str,
    activity_fixture: Path | None = None,
) -> None:
    anyio.run(
        _verify_install_async, artifact_dir, manifest_path, source_sha, activity_fixture
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--activity-fixture", type=Path)
    args = parser.parse_args()
    verify_install(
        args.artifact_dir, args.manifest, args.expected_sha, args.activity_fixture
    )


if __name__ == "__main__":
    main()
