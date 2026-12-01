"""Capture current native SQLite bytes with honest source and artifact provenance."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from anyio.to_thread import run_sync
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.endpoint import EndpointKind, context_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FileEventSource,
    FilesystemWatchSource,
    MsgActionSpec,
    SubscriptionId,
    TimerAtSource,
)
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.persistence.contract_catalog import (
    PersistedFixtureArtifact,
    PersistedFixtureProvenance,
)
from perdura.infra.persistence.message_log.schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    validate_existing_store,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    FilesystemBindIntent,
    HeldDirectoryAnchor,
    HostFilesystemResources,
    walk_anchored,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import opening_communication_facts
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.events.models import EventState
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from pydantic import BaseModel, ConfigDict

from tools.perdura_development.scripts.validation.git_command import git_output_bytes
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)
from tools.perdura_development.scripts.validation.repository_inventory import (
    repository_inventory,
)

CONTEXT_ID = ContextId("fixture-object-permissions")
FILE_SUBSCRIPTION = SubscriptionId("fixture-file-watch")
TIMER_SUBSCRIPTION = SubscriptionId("fixture-timer")


class CaptureSource(BaseModel):
    """A preview describes current bytes; only a clean exact commit is a producer."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    head: str
    clean: bool
    worktree_digest: str


@dataclass(frozen=True)
class CapturedCurrentFixture:
    state: ContextState
    context_path: Path
    instance_path: Path
    generation: int


def current_definitions():
    registry = MessageDefinitionRegistry()
    registry.close()
    effective, _installer = compose_effective_message_definition_registry(registry)
    return effective


def _constructed_state(workspace: Path) -> ContextState:
    workspace.mkdir()
    watched = workspace / "watched"
    watched.mkdir()
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        root_anchor = HeldDirectoryAnchor(descriptor, host_root=True)
    finally:
        os.close(descriptor)
    with ExitStack() as resources:
        resources.callback(root_anchor.close)
        route = walk_anchored(root_anchor, str(workspace))
        try:
            descriptor = os.open(
                workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
            try:
                anchor = HeldDirectoryAnchor(descriptor, route=route)
            finally:
                os.close(descriptor)
        except BaseException:
            route.close()
            raise
        resources.callback(anchor.close)
        origin = FilesystemBindIntent(
            PurePosixPath(workspace.as_posix()),
            FilesystemIdentity(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=FilesystemNamespace.TASK,
                owner_context_id=CONTEXT_ID,
                path="/workspace",
            ),
            anchor,
        )
        host = HostFilesystemResources(
            None, instance_id=LOCAL_INSTANCE_ID, origin_intents=(origin,)
        )
        resources.callback(host.close)
        target = host.prepare_host_target(
            str(watched), extent=FilesystemObjectExtent.DIRECTORY
        )
        resources.callback(target.close)
        observation = target.observe_route()
        source = FilesystemWatchSource(
            identity=target.identity,
            requested_identity=observation.requested_identity,
            aliases=observation.alias_identities,
        )
        if any(
            identity.namespace is not FilesystemNamespace.TASK
            or identity.owner_context_id != CONTEXT_ID
            or not PurePosixPath(identity.path).is_relative_to("/workspace")
            for identity in (
                source.identity,
                source.requested_identity,
                *source.aliases,
            )
        ):
            raise ValueError(
                "Constructed workspace did not retain its actual Task source origin"
            )
        file = EventSubscription(
            subscription_id=FILE_SUBSCRIPTION,
            owner_context_id=CONTEXT_ID,
            registered_by_run_id=RunId("fixture-registering-run"),
            source=FileEventSource(paths=("watched/*.txt",)),
            filesystem_source=source,
            action=MsgActionSpec(text="The watched file changed"),
            origin=EventSubscriptionOrigin.AGENT,
        )
        timer = EventSubscription(
            subscription_id=TIMER_SUBSCRIPTION,
            owner_context_id=CONTEXT_ID,
            source=TimerAtSource(fire_at=1893456000.0),
            filesystem_source=None,
            action=MsgActionSpec(text="The timer fired"),
            origin=EventSubscriptionOrigin.AGENT,
        )
        permission = ObjectPermissionRule(
            id="fixture-file-read",
            object=FilesystemPermissionObject(
                **source.identity.model_dump(), extent=FilesystemObjectExtent.DIRECTORY
            ),
            level=PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=CONTEXT_ID,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        state = ContextState(
            record=ContextRecord(
                context_id=CONTEXT_ID,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Current object permission fixture",
                goal="Retain canonical File and Timer sources",
                declarations=ContextDeclarations(
                    permissions=PermissionConfiguration(rules=(permission,))
                ),
            ),
        )
        responsible = ContextEndpointDescriptor(
            kind=EndpointKind.CONTEXT,
            context_id=CONTEXT_ID,
            display_name="Fixture owner",
            role="Fixture capture",
            driver=LlmDriverSpec(description="Persisted fixture registrar"),
        )
        communication = CommunicationState()
        for fact in opening_communication_facts(
            responsible=responsible,
            parent_endpoint=None,
            opening_message_id=MessageId("fixture-context-opened"),
            occurred_at=OccurredAt(1),
            communication=communication,
        ):
            communication = reduce_communication(communication, fact)
        state = ContextState.model_validate(
            {
                **state.model_dump(mode="python"),
                "record": state.record.model_copy(
                    update={"responsible_endpoint_id": context_endpoint_id(CONTEXT_ID)}
                ),
                "communication": communication,
            }
        )
        lineage = ContextLineage(nodes=(state.record,))
        state = admit_run(
            state,
            RunInvocation(
                context_id=CONTEXT_ID,
                run_id=RunId("fixture-registering-run"),
                operation_id=OperationId("fixture-registering-operation"),
            ),
            lineage,
            configuration=resolve_context(lineage),
            responsible=responsible,
            system_recovery_ceiling=3,
        )
        state = ContextState.model_validate(
            {
                **state.model_dump(mode="python"),
                "events": EventState()
                .register(file, MessageId("fixture-file-registered"))
                .register(timer, MessageId("fixture-timer-registered")),
            }
        )
        if str(workspace) in state.model_dump_json():
            raise ValueError(
                "Captured current state contains a physical workspace path"
            )
        return state


async def write_current_fixture(output: Path) -> CapturedCurrentFixture:
    """Produce stores only through the current typed SQLite writer, then reopen."""
    output.mkdir(parents=True, exist_ok=False)
    definitions = current_definitions()
    instance_path = output / "instance" / "_instance" / "db" / "domain.db"
    instance = await SQLiteMessageLog.create_exclusive(
        instance_path,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(LOCAL_INSTANCE_ID),
    )
    await instance.close()
    with TemporaryDirectory(prefix="perdura-current-fixture-") as temporary:
        state = _constructed_state(Path(temporary).resolve() / "workspace")
        context_path = context_store_root(output / "instance", CONTEXT_ID) / "domain.db"
        context = await SQLiteMessageLog.create_exclusive(
            context_path,
            definitions=definitions,
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId(CONTEXT_ID),
            initial_plan=plan_initial_context_state(state),
        )
        try:
            if assemble_context_state(await context.read_complete_state()) != state:
                raise ValueError(
                    "Current SQLite capture changed its initial typed state"
                )
        finally:
            await context.close()
    reopened = await SQLiteMessageLog.open(
        context_path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(CONTEXT_ID),
        existing_only=True,
    )
    try:
        if assemble_context_state(await reopened.read_complete_state()) != state:
            raise ValueError("Current SQLite reopen changed the captured typed state")
    finally:
        await reopened.close()
    generation = await run_sync(validate_existing_store, context_path)
    instance_generation = await run_sync(validate_existing_store, instance_path)
    if (
        generation != CURRENT_MESSAGE_LOG_GENERATION
        or instance_generation != generation
    ):
        raise ValueError("Captured stores do not have the current native generation")
    # Read-only SQLite validation may create WAL sidecars. Finish through the
    # native writer so the immutable fixture retains only closed store bytes.
    for path, scope, owner in (
        (context_path, MessageScope.CONTEXT, CONTEXT_ID),
        (instance_path, MessageScope.INSTANCE, LOCAL_INSTANCE_ID),
    ):
        finalized = await SQLiteMessageLog.open(
            path,
            definitions=definitions,
            scope=scope,
            owner_id=ActorStateOwnerId(owner),
            existing_only=True,
        )
        await finalized.close()
    return CapturedCurrentFixture(state, context_path, instance_path, generation)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Read Git source identity and tracked/nonignored bytes only; capture uses the current native SQLite writer and never prepares dependencies or launches product code.",
)
def source_evidence(repository: Path, output: Path) -> CaptureSource:
    repository = repository.resolve()
    output = output.resolve()
    excluded = (
        output.relative_to(repository).as_posix()
        if output.is_relative_to(repository)
        else None
    )
    pathspec = ("--", ".", f":(exclude){excluded}/**") if excluded is not None else ()
    status = git_output_bytes(
        repository, "status", "--porcelain=v1", "--untracked-files=all", *pathspec
    )
    head = git_output_bytes(repository, "rev-parse", "HEAD").decode().strip()
    digest = sha256()
    for relative in repository_inventory(repository):
        if excluded is not None and (
            relative == excluded or relative.startswith(excluded + "/")
        ):
            continue
        path = repository / relative
        if path.is_symlink():
            content = os.readlink(path).encode()
        elif path.is_file():
            content = path.read_bytes()
        else:
            continue
        digest.update(relative.encode() + b"\0" + sha256(content).digest())
    return CaptureSource(
        head=head, clean=not status, worktree_digest=digest.hexdigest()
    )


async def capture_fixture(
    output: Path,
    *,
    repository: Path,
    producer_commit: str | None = None,
    preview: bool = False,
) -> CapturedCurrentFixture:
    before = await run_sync(source_evidence, repository, output)
    if not preview and (not before.clean or producer_commit != before.head):
        raise ValueError(
            "Formal fixture capture requires the exact clean source checkpoint commit"
        )
    if preview and producer_commit is not None:
        raise ValueError("A preview has no producer commit authority")
    result = await write_current_fixture(output)
    after = await run_sync(source_evidence, repository, output)
    if before != after:
        raise ValueError("Source changed during current fixture capture")
    artifacts = tuple(
        PersistedFixtureArtifact(
            path=path.relative_to(output).as_posix(),
            sha256=sha256(path.read_bytes()).hexdigest(),
        )
        for path in sorted(output.rglob("*"))
        if path.is_file()
    )
    if preview:
        metadata = {
            "schema_version": 1,
            "status": "preview",
            "generation": result.generation,
            "source": before.model_dump(mode="json"),
            "artifacts": [artifact.model_dump(mode="json") for artifact in artifacts],
        }
        (output / "preview.json").write_text(
            json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    else:
        provenance = PersistedFixtureProvenance(
            contract_owner="message_log_generation",
            fixture_version=result.generation,
            producer_commit=before.head,
            artifacts=artifacts,
        )
        (output / "provenance.json").write_text(
            provenance.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--repository", type=Path, default=Path(__file__).resolve().parents[4]
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preview", action="store_true")
    mode.add_argument("--producer-commit")
    options = parser.parse_args()
    try:
        captured = asyncio.run(
            capture_fixture(
                options.output,
                repository=options.repository,
                producer_commit=options.producer_commit,
                preview=options.preview,
            )
        )
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "status": "refused",
                    "cause": type(error).__name__,
                },
                sort_keys=True,
            )
        )
        return 1
    print(
        json.dumps(
            {
                "schema_version": 1,
                "status": "preview" if options.preview else "captured",
                "generation": captured.generation,
                "context_id": str(captured.state.record.context_id),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
