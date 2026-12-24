"""Real SQLite current-state and typed publication recovery through CLI export."""

from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZipFile

import anyio
import pytest
from helpers.context_execution import responsible_descriptor
from loguru import logger
from perdura import __main__ as cli_entrypoint
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.file_shown import FILE_SHOWN, FileShowDetection, FileShownFact
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.cli.composition.trajectory import run_trajectory_export
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.context.layout import (
    context_resources_root,
    context_store_path,
    context_workspace_root,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_cache_root,
    instance_message_log_path,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.plugin.declaration_store import PLUGIN_DECLARATIONS_AREA
from perdura.infra.plugin.external_catalog.manifest_cache import (
    EXTERNAL_CATALOG_AREA,
    MANIFEST_CACHE_KEY,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_artifacts import build_context_message_definitions
from perdura.kernel.communication.context_opening import opening_communication_facts
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.context.current_state import (
    plan_context_state_commit,
    plan_initial_context_state,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.definitions import build_instance_message_definitions
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.resource.commands import RegisterResource, decide_register_resource
from perdura.kernel.resource.messages import reduce_resource_message
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.primitive.text import page_text

pytestmark = pytest.mark.contract_family("cli.public")
CTX = ContextId("opaque-context")


def _message(name, payload, identity, at):
    return Message(
        meta=MessageMeta(
            id=MessageId(identity),
            name=name,
            at=OccurredAt(at),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("trajectory-fixture"),
            ),
        ),
        data=payload,
    )


async def _persist_context_with_file_shown(
    instance_dir: Path,
) -> None:
    instance_definitions = EffectiveMessageDefinitionRegistry(
        build_instance_message_definitions()
    )
    instance_log = await SQLiteMessageLog.open(
        instance_message_log_path(instance_dir),
        definitions=instance_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )
    await instance_log.close()
    descriptor = responsible_descriptor(CTX)
    communication = CommunicationState()
    for fact in opening_communication_facts(
        responsible=descriptor,
        parent_endpoint=None,
        opening_message_id=MessageId("opened"),
        occurred_at=OccurredAt(1),
        communication=communication,
    ):
        communication = reduce_communication(communication, fact)
    record = ContextRecord(
        context_id=CTX,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Evidence",
        instructions="Export evidence",
        opened_message_id=MessageId("opened"),
        responsible_endpoint_id=context_endpoint_id(CTX),
        declarations=ContextDeclarations(
            settings=ExecutionSettings(default_model_id="test-model")
        ),
    )
    initial = ContextState(record=record, communication=communication)
    shown = page_text("evidence")
    content = b"evidence"
    source_path = context_workspace_root(instance_dir, CTX) / "evidence.txt"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(content)
    content_store = ContentAddressedResourceStore(
        context_resources_root(instance_dir, CTX)
    )
    stored = content_store.put(content)
    resource = ResourceRecord(
        resource_id=derive_resource_id(IdempotencyKey("trajectory-file-shown")),
        digest=stored.digest,
        size=stored.size,
        media_type=MediaType("text/plain"),
        locator=stored.locator,
    )
    (registered,) = decide_register_resource(
        RegisterResource(
            record=resource,
            message_id=MessageId("file-resource-registered"),
            occurred_at=OccurredAt(2.25),
        ),
        initial.resources,
        integrity_verified=content_store.verify(resource),
    )
    resources = reduce_resource_message(initial.resources, registered)
    detection = FileShowDetection(
        path=str(source_path),
        filename=source_path.name,
        media_type=str(resource.media_type),
        sha256=str(resource.digest),
        page=1,
        page_count=1,
        text=shown.text,
        offset=shown.offset,
        limit=shown.limit,
        total=shown.total,
        truncated=shown.truncated,
        next_offset=shown.next_offset,
    )
    facts = [
        registered,
        _message(
            FILE_SHOWN,
            FileShownFact(
                **detection.model_dump(),
                source_path=str(source_path),
                resource_id=resource.resource_id,
                resource_path=str(content_store.resolve_content_path(resource.locator)),
            ),
            "file-shown",
            2.5,
        ),
    ]
    resulting = initial.model_copy(update={"resources": resources})
    owner = ActorStateOwnerId(str(CTX))
    log = await SQLiteMessageLog.create_exclusive(
        context_store_path(instance_dir, CTX),
        definitions=build_context_message_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=owner,
        initial_plan=plan_initial_context_state(initial),
    )
    try:
        await log.commit_batch(
            command_id=CommandId("publish-evidence"),
            command_name=CommandName("trajectory_fixture.publish"),
            command_fingerprint=CommandFingerprint("c" * 64),
            messages=tuple(facts),
            state_plan=plan_context_state_commit(
                initial,
                resulting,
                resulting_position=LogPosition(len(facts)),
                owner_id=owner,
            ),
        )
    finally:
        await log.close()


def _export(instance_dir: Path, output: Path) -> int:
    return run_trajectory_export(
        paths=build_instance_paths(
            repo_root=instance_dir.parent, instance_dir=instance_dir
        ),
        context_id=CTX,
        output=output,
    )


def test_trajectory_export_decodes_runtime_readable_plugin_messages(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    anyio.run(_persist_context_with_file_shown, instance)
    output = tmp_path / "trajectory.zip"
    assert _export(instance, output) == 0
    with ZipFile(output) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["complete"] is True
    assert manifest["schema_version"] == 3
    assert manifest["context_id"] == CTX


def test_export_refuses_existing_output_without_changing_archive_or_store(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance = tmp_path / "instance"
    anyio.run(_persist_context_with_file_shown, instance)
    source = context_store_path(instance, CTX)
    before = source.read_bytes()
    output = tmp_path / "retained.zip"
    output.write_bytes(b"retained archive")
    assert _export(instance, output) == 1
    assert output.read_bytes() == b"retained archive"
    assert source.read_bytes() == before
    error = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert error["error_code"] == "output_already_exists"
    assert error["context_id"] == CTX


def test_export_refuses_unknown_context_without_publishing_an_archive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance = tmp_path / "instance"
    anyio.run(_persist_context_with_file_shown, instance)
    source = context_store_path(instance, CTX)
    before = source.read_bytes()
    output = tmp_path / "unknown.zip"
    result = run_trajectory_export(
        paths=build_instance_paths(repo_root=tmp_path, instance_dir=instance),
        context_id="another-context",
        output=output,
    )
    assert result == 1
    assert output.exists() is False
    assert source.read_bytes() == before
    error = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert error["error_code"] == "context_root_missing"
    assert error["context_id"] == "another-context"


def test_public_cli_exports_context_and_refuses_execution_selector(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    instance = tmp_path / "instance"
    anyio.run(_persist_context_with_file_shown, instance)
    output = tmp_path / "context.zip"
    command = [
        "--instance",
        str(instance),
        "export",
        "trajectory",
        "--context-id",
        str(CTX),
        "--output",
        str(output),
    ]
    try:
        assert cli_entrypoint.main(command) == 0
        assert json.loads(capsys.readouterr().out) == {"output": str(output)}
        assert cli_entrypoint.main([*command, "--run-id", "opaque-run"]) == 2
    finally:
        logger.remove()
    with ZipFile(output) as archive:
        assert json.loads(archive.read("manifest.json"))["context_id"] == str(CTX)


def _declaration_entries(instance_dir: Path) -> dict[str, int]:
    area = instance_cache_root(instance_dir) / PLUGIN_DECLARATIONS_AREA
    return {
        entry.name: entry.stat().st_ino for entry in area.iterdir() if entry.is_dir()
    }


def test_exports_without_a_host_keep_the_declaration_documents(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    anyio.run(_persist_context_with_file_shown, instance)
    earlier = instance_cache_root(instance) / PLUGIN_DECLARATIONS_AREA / ("e" * 64)
    earlier.mkdir(parents=True)
    (earlier / "declarations.json").write_bytes(b"{}")
    manifest_entry = (
        instance_cache_root(instance) / EXTERNAL_CATALOG_AREA / MANIFEST_CACHE_KEY
    )
    manifest_entry.mkdir(parents=True)
    manifest_body = manifest_entry / "manifest.json"
    manifest_body.write_bytes(b'{"plugins": []}')
    manifest_inode = manifest_body.stat().st_ino
    assert _export(instance, tmp_path / "first.zip") == 0
    after_first = _declaration_entries(instance)
    assert _export(instance, tmp_path / "second.zip") == 0
    after_second = _declaration_entries(instance)
    assert after_first == {earlier.name: earlier.stat().st_ino}
    assert after_second == after_first
    assert manifest_body.read_bytes() == b'{"plugins": []}'
    assert manifest_body.stat().st_ino == manifest_inode
