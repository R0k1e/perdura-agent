"""Personal Context provisioning stores identity and exact builtin bindings."""

from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from helpers.published_model import published_model
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import SANDBOX_TEMPORARY_DIRECTORY
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, EscalationKind
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.context_initialization import (
    default_file_refusals,
    personal_context_intent,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
)
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.instance.setup import InstanceSetupState
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from perdura.primitive.setup_phase import SetupPhase


def configured_state() -> InstanceState:
    model = published_model(model_id="chosen", model_name="model", provider="openai")
    return InstanceState(
        settings=model.settings.model_copy(update={"default_model_id": "chosen"}),
        setup=InstanceSetupState(phase=SetupPhase.COMPLETE),
    )


def test_seed_keeps_instance_defaults_out_of_context_and_reuses_existing_intent() -> (
    None
):
    state = configured_state()
    intent = personal_context_intent(
        state=state,
        context_id=ContextId("root"),
        operation_id=OperationId("create"),
        file_refusals=(),
        builtin_packages=frozenset(),
    )
    assert intent.initial_responsible.driver.model_id is None
    assert intent.initial_declarations.settings.model_dump(exclude_none=True) == {}
    changed = state.model_copy(
        update={
            "contexts": ContextDirectory(
                personal_context_id=intent.context_id,
                entries=(
                    ContextDirectoryEntry(
                        intent=intent, provisioning_message_id=MessageId("provision")
                    ),
                ),
            ),
            "setup": InstanceSetupState(),
        }
    )
    recovered = personal_context_intent(
        state=changed,
        context_id=ContextId("other"),
        operation_id=OperationId("other"),
        file_refusals=(),
        builtin_packages=frozenset(),
    )
    assert recovered is intent


def test_unfinished_setup_provisions_without_declaring_a_model_or_completing_setup() -> (
    None
):
    state = configured_state().model_copy(update={"setup": InstanceSetupState()})
    intent = personal_context_intent(
        state=state,
        context_id=ContextId("root"),
        operation_id=OperationId("create"),
        file_refusals=(),
        builtin_packages=frozenset(),
    )
    assert intent.initial_responsible.driver.model_id is None
    assert intent.initial_declarations.settings.default_model_id is None
    assert state.setup.phase is SetupPhase.NOT_STARTED


def test_seed_refuses_builtin_identity_without_exact_reconciled_binding() -> None:
    with pytest.raises(ValueError):
        personal_context_intent(
            state=configured_state(),
            context_id=ContextId("root"),
            operation_id=OperationId("create"),
            file_refusals=(),
            builtin_packages=frozenset(
                {
                    (
                        PluginName("tool-context"),
                        PluginVersion("1.0.0"),
                        PluginContentDigest("0" * 64),
                    )
                }
            ),
        )


@pytest.mark.parametrize("mismatch", [None, "version", "digest"])
def test_seed_uses_exact_builtin_binding_without_external_catalog_admission(
    mismatch: str | None,
) -> None:
    name = PluginName("tool-context")
    version = PluginVersion("1.0.0")
    digest = PluginContentDigest("0" * 64)
    binding = PluginBinding(
        name=name,
        version=PluginVersion("2.0.0") if mismatch == "version" else version,
        content_digest=PluginContentDigest("1" * 64)
        if mismatch == "digest"
        else digest,
        binding_message_id=MessageId("bound-builtin"),
    )
    state = configured_state().model_copy(
        update={"plugins": InstancePluginState(bindings=(binding,))}
    )
    assert state.plugins.packages == ()
    arguments = dict(
        state=state,
        context_id=ContextId("root"),
        operation_id=OperationId("create"),
        file_refusals=(),
        builtin_packages=frozenset({(name, version, digest)}),
    )
    if mismatch is not None:
        with pytest.raises(ValueError):
            personal_context_intent(**arguments)
        return
    intent = personal_context_intent(**arguments)
    (pin,) = intent.initial_declarations.plugin_bindings
    assert (pin.name, pin.version, pin.content_digest) == (name, version, digest)
    assert pin.binding_message_id != binding.binding_message_id


@pytest.fixture
def sandbox_writable_directory() -> Iterator[Path]:
    """A directory inside the sandbox temporary root, which a Task may write."""

    with TemporaryDirectory(
        prefix="perdura-seeded-home-", dir=SANDBOX_TEMPORARY_DIRECTORY
    ) as directory:
        yield Path(directory)


def test_seed_denies_credentials_without_claiming_instance_storage_authority(
    sandbox_writable_directory: Path,
) -> None:
    # The home lies where the sandbox may write, so a protected write asks only
    # for the protected read; a write outside the sandbox is checked below.
    real_home = sandbox_writable_directory / "real-home"
    real_home.mkdir()
    linked_home = sandbox_writable_directory / "linked-home"
    linked_home.symlink_to(real_home)
    instance = sandbox_writable_directory / "elsewhere" / "instance"

    refusals = default_file_refusals(host_home=linked_home)
    intent = personal_context_intent(
        state=configured_state(),
        context_id=ContextId("root"),
        operation_id=OperationId("create"),
        file_refusals=refusals,
        builtin_packages=frozenset(),
    )

    lineage = ContextLineage(
        nodes=(
            ContextRecord(
                context_id=intent.context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title=intent.title,
                instructions=intent.instructions,
                declarations=intent.initial_declarations,
            ),
            ContextRecord(
                context_id=ContextId("child"),
                parent_context_id=intent.context_id,
                layer=AgentRole.WORKSPACE,
                title="Child",
                instructions="",
            ),
        )
    )
    home = linked_home.resolve()
    protected_paths = (
        home / ".ssh" / "id_ed25519",
        home / ".gnupg" / "private-keys-v1.d" / "key",
        home / ".aws" / "credentials",
    )
    ordinary_paths = (
        home / ".netrc",
        home / ".git-credentials",
        home / ".docker" / "config.json",
        home / ".codex" / "auth.json",
        home / ".claude" / ".credentials.json",
        home / "Documents" / "notes.txt",
        home / ".ssh-backup" / "notes.txt",
        home / ".codex" / "config.toml",
        instance.with_name("instance-backup") / "notes.txt",
        instance / "_instance" / "db" / "domain.db",
    )
    seeded_paths = (
        home / ".ssh",
        home / ".gnupg",
        home / ".aws",
        home / ".netrc",
        home / ".git-credentials",
        home / ".docker" / "config.json",
        home / ".codex" / "auth.json",
        home / ".claude" / ".credentials.json",
    )
    assert {
        rule.object.path for rule in intent.initial_declarations.permissions.rules
    } == {str(path) for path in seeded_paths}

    def requirement(
        path: Path,
        level: PermissionLevel,
        *,
        namespace: FilesystemNamespace = FilesystemNamespace.HOST,
        owner_context_id: ContextId | None = None,
    ) -> PermissionRequirement:
        return PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=namespace,
                owner_context_id=owner_context_id,
                path=str(path),
            ),
            level=level,
        )

    protected_reads = tuple(
        requirement(path, PermissionLevel.READ) for path in protected_paths
    )
    ordinary_reads = tuple(
        requirement(path, PermissionLevel.READ) for path in ordinary_paths
    )
    protected_writes = tuple(
        requirement(path, PermissionLevel.READ_WRITE) for path in protected_paths
    )

    def without_rules(source: ContextLineage) -> ContextLineage:
        return source.model_copy(
            update={
                "nodes": tuple(
                    node.model_copy(
                        update={
                            "declarations": node.declarations.model_copy(
                                update={"permissions": PermissionConfiguration()}
                            )
                        }
                    )
                    for node in source.nodes
                )
            }
        )

    def decide(source: ContextLineage, items):
        return resolve_context_permissions(source, items, goal_epoch=7, home=home)

    reads = (*protected_reads, *ordinary_reads)
    assert decide(lineage, reads) == decide(without_rules(lineage), reads)
    seeded = decide(lineage, reads)
    assert seeded.allowed == ordinary_reads
    assert seeded.missing == protected_reads
    assert {item.kind for item in seeded.asks} == {EscalationKind.READ_PROTECTED}
    writes = decide(lineage, protected_writes)
    assert writes == decide(without_rules(lineage), protected_writes)
    assert writes.missing == protected_writes
    assert {item.kind for item in writes.asks} == {EscalationKind.READ_PROTECTED}
    outside_write = requirement(
        Path("/srv/perdura-outside/notes.txt"), PermissionLevel.READ_WRITE
    )
    outside = decide(lineage, (outside_write,))
    assert outside == decide(without_rules(lineage), (outside_write,))
    assert outside.missing == (outside_write,)
    assert outside.asks[0].kind is EscalationKind.WRITE_OUTSIDE
    never = lineage.model_copy(update={"approval": ApprovalPolicy.NEVER})
    refused = decide(never, reads)
    assert refused.allowed == ordinary_reads
    assert refused.denied == protected_reads
    assert refused.asks == ()
    private_root = instance / "_instance"
    private_read = requirement(private_root / "db" / "domain.db", PermissionLevel.READ)
    assert decide(lineage, (private_read,)).allowed == (private_read,)
    private = lineage.model_copy(
        update={
            "instance_private_root": str(private_root),
            "approval": ApprovalPolicy.NEVER,
        }
    )
    assert decide(private, (private_read,)).denied == (private_read,)
    task_read = requirement(
        protected_paths[0],
        PermissionLevel.READ,
        namespace=FilesystemNamespace.TASK,
        owner_context_id=ContextId("child"),
    )
    task_decision = decide(lineage, (task_read,))
    assert task_decision.missing == (task_read,)
    assert task_decision.asks[0].kind is EscalationKind.READ_PROTECTED
    opened = lineage.model_copy(
        update={
            "sandbox": SandboxMode.FULL_ACCESS,
            "approval": ApprovalPolicy.NEVER,
        }
    )
    assert decide(opened, protected_reads).allowed == protected_reads
