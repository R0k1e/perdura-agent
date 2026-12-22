"""Single authority for current persisted-artifact contract inventory."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from fnmatch import fnmatchcase
from hashlib import sha256
from pathlib import Path

from perdura.abi.notice.message_definition import MessageDefinition
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.declaration_document import (
    PLUGIN_DECLARATION_FORMAT_ID,
    PLUGIN_DECLARATION_FORMAT_REVISION,
)
from perdura.infra.persistence.context.deletion_backup import (
    DAMAGED_WORKSPACE_BACKUP_FORMAT_ID,
    DAMAGED_WORKSPACE_BACKUP_FORMAT_REVISION,
    DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_ID,
    DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_REVISION,
)
from perdura.infra.persistence.message_log.codec import persisted_message_payload
from perdura.infra.persistence.message_log.format_identity import (
    PERSISTENCE_FORMAT_ID,
    PERSISTENCE_FORMAT_REVISION,
)
from perdura.infra.persistence.security.secrets.operation_backend import (
    OPERATION_DOCUMENT_FORMAT_ID,
    OPERATION_DOCUMENT_FORMAT_REVISION,
)
from perdura.infra.persistence.structure_digests import (
    PERSISTED_STRUCTURES,
    PersistedStructure,
)
from perdura.kernel.actor.instance_state_contracts import (
    INSTANCE_PARTITION_CONTRACTS,
)
from perdura.kernel.context.current_state_contracts import CONTEXT_PARTITION_CONTRACTS
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.execution.namespace_generation import (
    NAMESPACE_GENERATION_FORMAT_ID,
    NAMESPACE_GENERATION_FORMAT_REVISION,
)
from perdura.kernel.execution.python_value import (
    PYTHON_VALUE_FORMAT_ID,
    PYTHON_VALUE_FORMAT_REVISION,
)
from perdura.kernel.instance.definitions import instance_message_definitions
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.payload_digest import structure_digest
from perdura.kernel.run.exit_receipts import EXIT_RECEIPT_FIELDS
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

_REPOSITORY_ROOT = Path(__file__).resolve().parents[6]
_CORE_SOURCE_ROOT = "packages/perdura/src/perdura"


class PersistedSchemaContract(BaseModel):
    """One independently admitted artifact format inside a durable owner."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    format_id: str | int
    format_revision: int
    authority: str

    @model_validator(mode="after")
    def _require_complete_metadata(self) -> PersistedSchemaContract:
        if (
            not self.name.strip()
            or not isinstance(self.format_id, (str, int))
            or (isinstance(self.format_id, str) and not self.format_id.strip())
            or (isinstance(self.format_id, int) and self.format_id < 1)
            or not self.authority.strip()
        ):
            raise ValueError(
                "PersistedSchemaContract: name, format identity, and authority are "
                f"required; name={self.name!r}"
            )
        if self.format_revision < 1:
            raise ValueError(
                "PersistedSchemaContract: format revision must be positive; "
                f"name={self.name!r} revision={self.format_revision!r}"
            )
        return self


class PersistedContractOwner(BaseModel):
    """One durable writer owner and its compatibility evidence."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    writer_patterns: tuple[str, ...]
    contract_patterns: tuple[str, ...]
    fixture_patterns: tuple[str, ...]
    fixture_versions: tuple[int, ...]
    schemas: tuple[PersistedSchemaContract, ...]
    compatibility_test_patterns: tuple[str, ...]
    embedded_owner_names: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _require_complete_metadata(self) -> PersistedContractOwner:
        if not self.name.strip():
            raise ValueError("PersistedContractOwner.name: expected non-empty text")
        if not self.writer_patterns or not self.contract_patterns or not self.schemas:
            raise ValueError(
                "PersistedContractOwner: writer, contract, and schema evidence "
                "are required; "
                f"name={self.name!r}"
            )
        if self.fixture_patterns and not self.fixture_versions:
            raise ValueError(
                "PersistedContractOwner: fixture patterns require fixture versions; "
                f"name={self.name!r}"
            )
        if self.fixture_versions and (
            self.fixture_versions != tuple(sorted(frozenset(self.fixture_versions)))
            or self.fixture_versions[0] < 1
        ):
            raise ValueError(
                "PersistedContractOwner: fixture versions must be positive, unique, "
                f"and sorted; name={self.name!r} "
                f"versions={self.fixture_versions!r}"
            )
        schema_names = tuple(schema.name for schema in self.schemas)
        if len(schema_names) != len(frozenset(schema_names)):
            raise ValueError(
                "PersistedContractOwner: schema names must be unique within the "
                f"owner; name={self.name!r} schemas={schema_names!r}"
            )
        if len(self.contract_patterns) != len(frozenset(self.contract_patterns)):
            raise ValueError(
                "PersistedContractOwner: contract patterns must be unique; "
                f"name={self.name!r} patterns={self.contract_patterns!r}"
            )
        if len(self.embedded_owner_names) != len(frozenset(self.embedded_owner_names)):
            raise ValueError(
                "PersistedContractOwner: embedded owner names must be unique; "
                f"name={self.name!r} embedded={self.embedded_owner_names!r}"
            )
        missing_writer_contracts = tuple(
            pattern
            for pattern in self.writer_patterns
            if pattern not in self.contract_patterns
        )
        if missing_writer_contracts:
            raise ValueError(
                "PersistedContractOwner: every writer must also be a governed "
                f"contract; name={self.name!r} patterns={missing_writer_contracts!r}"
            )
        return self

    def owns_writer(self, path: str) -> bool:
        return any(fnmatchcase(path, pattern) for pattern in self.writer_patterns)


class PersistedFixtureArtifact(BaseModel):
    """One immutable byte artifact named by fixture provenance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class PersistedFixtureProvenance(BaseModel):
    """Repository evidence for one retained durable-format baseline."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    contract_owner: str = Field(min_length=1)
    fixture_version: int = Field(ge=1)
    producer_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    artifacts: tuple[PersistedFixtureArtifact, ...] = Field(min_length=1)


class PersistedWriteClassification(BaseModel):
    """One explicit non-upgrade persistence boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    path_patterns: tuple[str, ...]

    @model_validator(mode="after")
    def _require_complete_metadata(self) -> PersistedWriteClassification:
        if not self.name.strip() or not self.path_patterns:
            raise ValueError(
                "PersistedWriteClassification: name and path patterns are required; "
                f"name={self.name!r}"
            )
        return self

    def owns_path(self, path: str) -> bool:
        return any(fnmatchcase(path, pattern) for pattern in self.path_patterns)


class PersistedWriteSite(BaseModel):
    """One statically discovered filesystem or SQLite write site."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str
    line: int
    operation: str


class PersistedContractCatalog(BaseModel):
    """Closed metadata catalog for all core durable writers."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    governed_contract_patterns: tuple[str, ...]
    owners: tuple[PersistedContractOwner, ...]
    non_upgrade_classifications: tuple[PersistedWriteClassification, ...]

    @model_validator(mode="after")
    def _require_unique_owners(self) -> PersistedContractCatalog:
        names = tuple(owner.name for owner in self.owners)
        if len(names) != len(set(names)):
            raise ValueError(
                f"PersistedContractCatalog: owner names must be unique; names={names!r}"
            )
        known_names = frozenset(names)
        invalid_edges = tuple(
            (owner.name, embedded)
            for owner in self.owners
            for embedded in owner.embedded_owner_names
            if embedded not in known_names or embedded == owner.name
        )
        if invalid_edges:
            raise ValueError(
                "PersistedContractCatalog: embedded owner edges must reference "
                f"another catalog owner; invalid={invalid_edges!r}"
            )
        classification_names = tuple(
            item.name for item in self.non_upgrade_classifications
        )
        if len(classification_names) != len(set(classification_names)):
            raise ValueError(
                "PersistedContractCatalog: write classification names must be "
                f"unique; names={classification_names!r}"
            )
        expected_contract_patterns = tuple(
            dict.fromkeys(
                pattern for owner in self.owners for pattern in owner.contract_patterns
            )
        )
        if self.governed_contract_patterns != expected_contract_patterns:
            raise ValueError(
                "PersistedContractCatalog: governed contract patterns must equal "
                "the ordered owner union; "
                f"expected={expected_contract_patterns!r} "
                f"actual={self.governed_contract_patterns!r}"
            )
        return self

    def writer_owners(self, path: str) -> tuple[PersistedContractOwner, ...]:
        return tuple(owner for owner in self.owners if owner.owns_writer(path))

    def write_classifications(self, path: str) -> tuple[str, ...]:
        upgrade_owners = tuple(
            f"upgrade:{owner.name}" for owner in self.writer_owners(path)
        )
        non_upgrade_owners = tuple(
            f"non_upgrade:{classification.name}"
            for classification in self.non_upgrade_classifications
            if classification.owns_path(path)
        )
        return (*upgrade_owners, *non_upgrade_owners)


_MESSAGE_LOG_WRITER_PATTERNS = (
    "packages/perdura/src/perdura/infra/persistence/message_log/**",
    "packages/perdura/src/perdura/infra/persistence/instance/generation_upgrade_runner.py",
)
_MESSAGE_LOG_CONTRACT_PATTERNS = (
    *_MESSAGE_LOG_WRITER_PATTERNS,
    "packages/perdura-abi/src/perdura/abi/context.py",
    "packages/perdura-abi/src/perdura/abi/context_reference.py",
    "packages/perdura-abi/src/perdura/abi/context_resources.py",
    "packages/perdura-abi/src/perdura/abi/execution/canonical_code.py",
    "packages/perdura-abi/src/perdura/abi/execution/context.py",
    "packages/perdura-abi/src/perdura/abi/execution/done_when.py",
    "packages/perdura-abi/src/perdura/abi/execution/driver_spec.py",
    "packages/perdura-abi/src/perdura/abi/execution/file_write_capture.py",
    "packages/perdura-abi/src/perdura/abi/execution/network.py",
    "packages/perdura-abi/src/perdura/abi/execution/python_value.py",
    "packages/perdura-abi/src/perdura/abi/execution/reference_input.py",
    "packages/perdura-abi/src/perdura/abi/execution/run_idle_reason.py",
    "packages/perdura-abi/src/perdura/abi/execution/run_phase.py",
    "packages/perdura-abi/src/perdura/abi/execution/run_wait_reason.py",
    "packages/perdura-abi/src/perdura/abi/execution/syscall.py",
    "packages/perdura-abi/src/perdura/abi/notice/agent_context.py",
    "packages/perdura-abi/src/perdura/abi/notice/message.py",
    "packages/perdura-abi/src/perdura/abi/notice/message_transform.py",
    "packages/perdura-abi/src/perdura/abi/notice/retained_turn_window.py",
    "packages/perdura-abi/src/perdura/abi/plugin/activation_diagnostics.py",
    "packages/perdura-abi/src/perdura/abi/plugin/channel.py",
    "packages/perdura-abi/src/perdura/abi/plugin/configuration.py",
    "packages/perdura-abi/src/perdura/abi/plugin/email.py",
    "packages/perdura-abi/src/perdura/abi/plugin/events.py",
    "packages/perdura-abi/src/perdura/abi/plugin/filesystem.py",
    "packages/perdura-abi/src/perdura/abi/plugin/gateway.py",
    "packages/perdura-abi/src/perdura/abi/plugin/gateway_profile_generation.py",
    "packages/perdura-abi/src/perdura/abi/plugin/interaction_protocol.py",
    "packages/perdura-abi/src/perdura/abi/plugin/manifest.py",
    "packages/perdura-abi/src/perdura/abi/plugin/observation_shown.py",
    "packages/perdura-abi/src/perdura/abi/plugin/ownership.py",
    "packages/perdura-abi/src/perdura/abi/plugin/permission.py",
    "packages/perdura-abi/src/perdura/abi/plugin/provider.py",
    "packages/perdura-abi/src/perdura/abi/plugin/provider_usage.py",
    "packages/perdura-abi/src/perdura/abi/plugin/runtime_settings.py",
    "packages/perdura-abi/src/perdura/abi/plugin/ui.py",
    "packages/perdura-abi/src/perdura/abi/plugin/webhook.py",
    "packages/perdura-abi/src/perdura/abi/resource_attachment.py",
    "packages/perdura-abi/src/perdura/abi/tool/async_result.py",
    "packages/perdura-abi/src/perdura/abi/tool/handle_ready.py",
    "packages/perdura-abi/src/perdura/abi/tool/results.py",
    "packages/perdura/src/perdura/kernel/actor/instance_current_state.py",
    "packages/perdura/src/perdura/kernel/actor/instance_state_contracts.py",
    "packages/perdura/src/perdura/kernel/actor/state.py",
    "packages/perdura/src/perdura/kernel/communication/interaction_commands.py",
    "packages/perdura/src/perdura/kernel/communication/messages.py",
    "packages/perdura/src/perdura/kernel/communication/models.py",
    "packages/perdura/src/perdura/kernel/communication/reducer.py",
    "packages/perdura/src/perdura/kernel/context/change.py",
    "packages/perdura/src/perdura/kernel/context/commands.py",
    "packages/perdura/src/perdura/kernel/context/conversation.py",
    "packages/perdura/src/perdura/kernel/context/current_state.py",
    "packages/perdura/src/perdura/kernel/context/current_state_contracts.py",
    "packages/perdura/src/perdura/kernel/context/current_state_records.py",
    "packages/perdura/src/perdura/kernel/context/definitions.py",
    "packages/perdura/src/perdura/kernel/context/events/messages.py",
    "packages/perdura/src/perdura/kernel/context/events/models.py",
    "packages/perdura/src/perdura/kernel/context/events/pending_firings.py",
    "packages/perdura/src/perdura/kernel/context/events/source_failure.py",
    "packages/perdura/src/perdura/kernel/context/export_commands.py",
    "packages/perdura/src/perdura/kernel/context/lifecycle_commands.py",
    "packages/perdura/src/perdura/kernel/context/messages.py",
    "packages/perdura/src/perdura/kernel/context/metadata_commands.py",
    "packages/perdura/src/perdura/kernel/context/models.py",
    "packages/perdura/src/perdura/kernel/context/goal.py",
    "packages/perdura/src/perdura/kernel/context/plugin_commands.py",
    "packages/perdura/src/perdura/kernel/context/references.py",
    "packages/perdura/src/perdura/kernel/context/resolution.py",
    "packages/perdura/src/perdura/kernel/context/scheduling/models.py",
    "packages/perdura/src/perdura/kernel/context/security_commands.py",
    "packages/perdura/src/perdura/kernel/context/settings_commands.py",
    "packages/perdura/src/perdura/kernel/context/skill/commands.py",
    "packages/perdura/src/perdura/kernel/context/state.py",
    "packages/perdura/src/perdura/kernel/context/work/models.py",
    "packages/perdura/src/perdura/kernel/context/work/records.py",
    "packages/perdura/src/perdura/kernel/context/work/terminal.py",
    "packages/perdura/src/perdura/kernel/delivery/messages.py",
    "packages/perdura/src/perdura/kernel/delivery/models.py",
    "packages/perdura/src/perdura/kernel/execution/agent_prompt_cache.py",
    "packages/perdura/src/perdura/kernel/execution/agent_prompt_media.py",
    "packages/perdura/src/perdura/kernel/execution/code_history.py",
    "packages/perdura/src/perdura/kernel/execution/code_history_compaction.py",
    "packages/perdura/src/perdura/kernel/execution/models.py",
    "packages/perdura/src/perdura/kernel/execution/namespace_generation.py",
    "packages/perdura/src/perdura/kernel/execution/captured_file_operations.py",
    "packages/perdura/src/perdura/kernel/execution/namespace_observation.py",
    "packages/perdura/src/perdura/kernel/execution/opening_brief.py",
    "packages/perdura/src/perdura/kernel/execution/opening_statement.py",
    "packages/perdura/src/perdura/kernel/execution/prompt_definition_state.py",
    "packages/perdura/src/perdura/kernel/execution/public_value_projection.py",
    "packages/perdura/src/perdura/kernel/execution/runtime_context.py",
    "packages/perdura/src/perdura/kernel/execution/skill.py",
    "packages/perdura/src/perdura/kernel/execution/step_check_receipt.py",
    "packages/perdura/src/perdura/kernel/execution/step_interruption.py",
    "packages/perdura/src/perdura/kernel/execution/step_observation_delta.py",
    "packages/perdura/src/perdura/kernel/execution/step_prompt_record.py",
    "packages/perdura/src/perdura/kernel/execution/step_report.py",
    "packages/perdura/src/perdura/kernel/execution/step_write_receipt.py",
    "packages/perdura/src/perdura/kernel/instance/context_provisioning.py",
    "packages/perdura/src/perdura/kernel/instance/context_provisioning_definitions.py",
    "packages/perdura/src/perdura/kernel/instance/dashboard_seen.py",
    "packages/perdura/src/perdura/kernel/instance/gateway_profile_generations.py",
    "packages/perdura/src/perdura/kernel/instance/gateways.py",
    "packages/perdura/src/perdura/kernel/instance/plugin_catalog.py",
    "packages/perdura/src/perdura/kernel/instance/plugin_messages.py",
    "packages/perdura/src/perdura/kernel/instance/plugins.py",
    "packages/perdura/src/perdura/kernel/instance/run_manifest.py",
    "packages/perdura/src/perdura/kernel/instance/settings_models.py",
    "packages/perdura/src/perdura/kernel/instance/setup.py",
    "packages/perdura/src/perdura/kernel/instance/webhook_delivery_commands.py",
    "packages/perdura/src/perdura/kernel/instance/webhook_delivery_state.py",
    "packages/perdura/src/perdura/kernel/instance/webhooks.py",
    "packages/perdura/src/perdura/kernel/messaging/actor_current_state.py",
    "packages/perdura/src/perdura/kernel/messaging/actor_state_contracts.py",
    "packages/perdura/src/perdura/kernel/messaging/actor_state_partitions.py",
    "packages/perdura/src/perdura/kernel/messaging/actor_state_planning.py",
    "packages/perdura/src/perdura/kernel/messaging/payload_digest.py",
    "packages/perdura/src/perdura/kernel/plugin_activation.py",
    "packages/perdura/src/perdura/kernel/plugin_configuration.py",
    "packages/perdura/src/perdura/kernel/operation/records.py",
    "packages/perdura/src/perdura/kernel/operation/result_storage.py",
    "packages/perdura/src/perdura/kernel/resource/messages.py",
    "packages/perdura/src/perdura/kernel/resource/models.py",
    "packages/perdura/src/perdura/kernel/run/boundary_refusal.py",
    "packages/perdura/src/perdura/kernel/run/budget_crossing.py",
    "packages/perdura/src/perdura/kernel/run/commands.py",
    "packages/perdura/src/perdura/kernel/run/configuration_parts.py",
    "packages/perdura/src/perdura/kernel/run/configuration_storage.py",
    "packages/perdura/src/perdura/kernel/run/context_budget_unrelievable.py",
    "packages/perdura/src/perdura/kernel/run/failure.py",
    "packages/perdura/src/perdura/kernel/run/inbox_models.py",
    "packages/perdura/src/perdura/kernel/run/messages.py",
    "packages/perdura/src/perdura/kernel/run/models.py",
    "packages/perdura/src/perdura/kernel/run/projections.py",
    "packages/perdura/src/perdura/kernel/run/special_requests.py",
    "packages/perdura/src/perdura/kernel/run/step_storage.py",
    "packages/perdura/src/perdura/kernel/syscall/messages.py",
)
_NAMESPACE_WRITER_PATTERNS = (
    "packages/perdura/src/perdura/infra/runtime/sandbox/namespace_generation_store.py",
)
_NAMESPACE_CONTRACT_PATTERNS = (
    *_NAMESPACE_WRITER_PATTERNS,
    "packages/perdura/src/perdura/kernel/execution/namespace_generation.py",
)
_PYTHON_VALUE_WRITER_PATTERNS = (
    "packages/perdura/src/perdura/infra/runtime/python_value_repository.py",
    # Host-owned Context preparation uses this repository's UTF-8 text encoding
    # under CONTEXT_CREATION_INPUT; the manifest and admission stay unchanged.
    "packages/perdura/src/perdura/infra/runtime/context_external_creation.py",
    # A Step's text output above the inline display is stored as a body in the
    # same repository, through the same write, under its own slot. It carries
    # that store's class rather than declaring a second durable meaning for
    # the same bytes: what differs is which slot names them, not how they are
    # written or read back.
    "packages/perdura/src/perdura/infra/runtime/execution/step_text_output.py",
    # A long string leaf in a syscall or tool result is stored as a body in
    # the same repository, through the same write, under LONG_TEXT. Same
    # class as step text: what differs is which slot names the bytes.
    "packages/perdura/src/perdura/infra/runtime/execution/long_text_spill.py",
)
_PYTHON_VALUE_CONTRACT_PATTERNS = (
    *_PYTHON_VALUE_WRITER_PATTERNS,
    "packages/perdura/src/perdura/kernel/execution/python_value.py",
    "packages/perdura-abi/src/perdura/abi/execution/python_value.py",
)
_SECRET_OPERATION_WRITER_PATTERNS = (
    "packages/perdura/src/perdura/infra/persistence/security/secrets/operation_backend.py",
)
_SECRET_OPERATION_CONTRACT_PATTERNS = (*_SECRET_OPERATION_WRITER_PATTERNS,)
_PLUGIN_DECLARATION_WRITER_PATTERNS = (
    "packages/perdura/src/perdura/infra/plugin/declaration_store.py",
    # The user-level copy of the same documents, shared by the Instances of one
    # user: the same bytes under the same key, so the same class.
    "packages/perdura/src/perdura/infra/plugin/user_declaration_cache.py",
    "packages/perdura/src/perdura/infra/plugin/builtin_declaration_documents.py",
)
_PLUGIN_DECLARATION_CONTRACT_PATTERNS = (
    *_PLUGIN_DECLARATION_WRITER_PATTERNS,
    "packages/perdura-abi/src/perdura/abi/plugin/declaration_document.py",
    "packages/perdura-abi/src/perdura/abi/plugin/declarations.py",
    "packages/perdura-abi/src/perdura/abi/plugin/module_reference.py",
    "packages/perdura-abi/src/perdura/abi/notice/message_declaration.py",
)
_DAMAGED_WORKSPACE_BACKUP_WRITER_PATTERNS = (
    "packages/perdura/src/perdura/infra/persistence/context/deletion_backup.py",
)
_DAMAGED_WORKSPACE_BACKUP_CONTRACT_PATTERNS = (
    *_DAMAGED_WORKSPACE_BACKUP_WRITER_PATTERNS,
    "packages/perdura/src/perdura/infra/runtime/context_deletion.py",
)


PERSISTED_CONTRACT_CATALOG = PersistedContractCatalog(
    governed_contract_patterns=tuple(
        dict.fromkeys(
            (
                *_DAMAGED_WORKSPACE_BACKUP_CONTRACT_PATTERNS,
                *_MESSAGE_LOG_CONTRACT_PATTERNS,
                *_NAMESPACE_CONTRACT_PATTERNS,
                *_PYTHON_VALUE_CONTRACT_PATTERNS,
                *_SECRET_OPERATION_CONTRACT_PATTERNS,
                *_PLUGIN_DECLARATION_CONTRACT_PATTERNS,
            )
        )
    ),
    owners=(
        PersistedContractOwner(
            name="damaged_workspace_backup",
            writer_patterns=_DAMAGED_WORKSPACE_BACKUP_WRITER_PATTERNS,
            contract_patterns=_DAMAGED_WORKSPACE_BACKUP_CONTRACT_PATTERNS,
            fixture_patterns=(
                "packages/perdura/tests/fixtures/persisted/damaged_workspace_backup_1/**",
            ),
            fixture_versions=(1,),
            schemas=(
                PersistedSchemaContract(
                    name="damaged_workspace_backup.manifest",
                    format_id=DAMAGED_WORKSPACE_BACKUP_FORMAT_ID,
                    format_revision=DAMAGED_WORKSPACE_BACKUP_FORMAT_REVISION,
                    authority="packages/perdura/src/perdura/infra/persistence/context/deletion_backup.py",
                ),
                PersistedSchemaContract(
                    name="damaged_workspace_backup.selection",
                    format_id=DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_ID,
                    format_revision=DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_REVISION,
                    authority="packages/perdura/src/perdura/infra/persistence/context/deletion_backup.py",
                ),
            ),
            compatibility_test_patterns=(
                "packages/perdura/tests/unit/host/persistence/test_damaged_workspace_backup.py",
                "packages/perdura/tests/integration/runtime/test_damaged_workspace_deletion.py",
            ),
        ),
        PersistedContractOwner(
            name="message_log_generation",
            writer_patterns=_MESSAGE_LOG_WRITER_PATTERNS,
            contract_patterns=_MESSAGE_LOG_CONTRACT_PATTERNS,
            fixture_patterns=(
                "packages/perdura/tests/fixtures/persisted/message_log_generation_1/**",
                "packages/perdura/tests/fixtures/persisted/context_messages_1/**",
                "packages/perdura/tests/fixtures/persisted/delegated_workspace_step_history_1/**",
                "packages/perdura/tests/fixtures/persisted/native_inference_pre_authority_1/**",
                "packages/perdura/tests/fixtures/persisted/context_step_history_1/**",
                "packages/perdura/tests/fixtures/persisted/step_era_work_1/**",
            ),
            fixture_versions=(1,),
            schemas=(
                PersistedSchemaContract(
                    name="message_log_generation",
                    format_id=PERSISTENCE_FORMAT_ID,
                    format_revision=PERSISTENCE_FORMAT_REVISION,
                    authority=(
                        "packages/perdura/src/perdura/infra/persistence/instance/"
                        "generation_upgrade_runner.py"
                    ),
                ),
            ),
            compatibility_test_patterns=(
                "packages/perdura/tests/integration/api/test_dashboard_observability_analysis.py",
                "packages/perdura/tests/integration/runtime/"
                "test_a_retained_native_inference_recovers_its_authority.py",
                "packages/perdura/tests/integration/runtime/"
                "test_current_store_admission.py",
                "packages/perdura/tests/integration/runtime/"
                "test_a_killed_store_writer_restarts.py",
                "packages/perdura/tests/integration/runtime/"
                "test_a_delegated_result_reaches_its_request_once.py",
                "packages/perdura/tests/integration/runtime/"
                "test_a_killed_timer_transaction_restarts.py",
                "packages/perdura/tests/integration/runtime/"
                "test_context_receipt_recovery.py",
                "packages/perdura/tests/integration/runtime/"
                "test_old_work_reaches_a_native_inference.py",
                "packages/perdura/tests/integration/runtime/"
                "test_large_syscall_results_share_resource_bytes.py",
                "packages/perdura/tests/integration/runtime/"
                "test_object_permission_store_baseline.py",
                "packages/perdura/tests/integration/runtime/"
                "test_run_configuration_storage.py",
                "packages/perdura/tests/integration/runtime/"
                "test_step_observation_storage.py",
                "packages/perdura/tests/unit/kernel/communication/"
                "test_communication_definitions.py",
                "packages/perdura/tests/unit/infra/persistence/test_packed_history_upgrade.py",
                "packages/perdura/tests/unit/infra/persistence/test_settled_input_upgrade.py",
            ),
        ),
        PersistedContractOwner(
            name="namespace_generation",
            writer_patterns=_NAMESPACE_WRITER_PATTERNS,
            contract_patterns=_NAMESPACE_CONTRACT_PATTERNS,
            fixture_patterns=(
                "packages/perdura/tests/fixtures/persisted/namespace_generation_1/**",
            ),
            fixture_versions=(1,),
            schemas=(
                PersistedSchemaContract(
                    name="namespace_generation",
                    format_id=NAMESPACE_GENERATION_FORMAT_ID,
                    format_revision=NAMESPACE_GENERATION_FORMAT_REVISION,
                    authority=(
                        "packages/perdura/src/perdura/infra/runtime/sandbox/"
                        "namespace_generation_store.py"
                    ),
                ),
            ),
            compatibility_test_patterns=(
                "packages/perdura/tests/unit/host/sandbox/"
                "test_namespace_generation_store.py",
                "packages/perdura/tests/unit/host/sandbox/"
                "test_namespace_generation_payload.py",
            ),
        ),
        PersistedContractOwner(
            name="python_value_repository",
            writer_patterns=_PYTHON_VALUE_WRITER_PATTERNS,
            contract_patterns=_PYTHON_VALUE_CONTRACT_PATTERNS,
            fixture_patterns=(
                "packages/perdura/tests/fixtures/persisted/python_value_repository_1/**",
                "packages/perdura/tests/fixtures/persisted/python_value_repository_context_conversation_1/**",
            ),
            fixture_versions=(1,),
            schemas=(
                PersistedSchemaContract(
                    name="python_value_repository.manifest",
                    format_id=PYTHON_VALUE_FORMAT_ID,
                    format_revision=PYTHON_VALUE_FORMAT_REVISION,
                    authority=(
                        "packages/perdura/src/perdura/infra/runtime/"
                        "python_value_repository.py"
                    ),
                ),
            ),
            compatibility_test_patterns=(
                "packages/perdura/tests/unit/infra/runtime/"
                "test_python_value_repository.py",
            ),
        ),
        PersistedContractOwner(
            name="secret_operation_backend",
            writer_patterns=_SECRET_OPERATION_WRITER_PATTERNS,
            contract_patterns=_SECRET_OPERATION_CONTRACT_PATTERNS,
            fixture_patterns=(
                "packages/perdura/tests/fixtures/persisted/secret_operation_1/**",
            ),
            fixture_versions=(1,),
            schemas=(
                PersistedSchemaContract(
                    name="secret_operation.document",
                    format_id=OPERATION_DOCUMENT_FORMAT_ID,
                    format_revision=OPERATION_DOCUMENT_FORMAT_REVISION,
                    authority=(
                        "packages/perdura/src/perdura/infra/persistence/security/secrets/"
                        "operation_backend.py"
                    ),
                ),
            ),
            compatibility_test_patterns=(
                "packages/perdura/tests/unit/host/security/secrets/"
                "test_secret_operation_backend.py",
            ),
        ),
        PersistedContractOwner(
            name="plugin_declarations",
            writer_patterns=_PLUGIN_DECLARATION_WRITER_PATTERNS,
            contract_patterns=_PLUGIN_DECLARATION_CONTRACT_PATTERNS,
            fixture_patterns=(
                "packages/perdura/tests/fixtures/persisted/plugin_declarations_1/**",
            ),
            fixture_versions=(1,),
            schemas=(
                PersistedSchemaContract(
                    name="plugin_declarations.document",
                    format_id=PLUGIN_DECLARATION_FORMAT_ID,
                    format_revision=PLUGIN_DECLARATION_FORMAT_REVISION,
                    authority="packages/perdura-abi/src/perdura/abi/plugin/declaration_document.py",
                ),
            ),
            compatibility_test_patterns=(
                "packages/perdura/tests/unit/infra/plugin/test_declaration_document_compatibility.py",
            ),
        ),
    ),
    non_upgrade_classifications=(
        PersistedWriteClassification(
            name="instance_storage_admission_directories",
            path_patterns=(
                # Creates only the empty Instance root and its fixed directories,
                # at Instance creation and under the Instance lock before
                # generation inspection; no payload or format is written.
                "packages/perdura/src/perdura/infra/persistence/instance/store_layout.py",
            ),
        ),
        PersistedWriteClassification(
            name="instance_upgrade_snapshot",
            path_patterns=(
                # Copies canonical stores byte for byte into the reserved
                # superseded subtree and back, beside a manifest that lives only
                # for one version switch; it writes no store format of its own.
                "packages/perdura/src/perdura/infra/persistence/instance/upgrade_snapshot.py",
            ),
        ),
        PersistedWriteClassification(
            name="protected_directory_materialization",
            path_patterns=(
                # Creates empty declared directories before sandbox launch;
                # no payload, file, sidecar or storage format is written here.
                "packages/perdura/src/perdura/infra/runtime/sandbox/access_profile.py",
            ),
        ),
        PersistedWriteClassification(
            name="context_app_data_directories",
            path_patterns=(
                # Creates empty Context-owned App directories through held descriptors.
                "packages/perdura/src/perdura/infra/runtime/execution/app_shell_executor.py",
            ),
        ),
        PersistedWriteClassification(
            name="reference_command_dispatch",
            path_patterns=(
                # unlink dispatches the canonical reference command; this
                # HTTP handler never removes filesystem bytes.
                "packages/perdura/src/perdura/api/http/dashboard/context_exports.py",
            ),
        ),
        PersistedWriteClassification(
            name="credentials",
            path_patterns=(
                "packages/perdura/src/perdura/infra/persistence/security/api_token.py",
                "packages/perdura/src/perdura/infra/persistence/security/secrets/backend.py",
                "packages/perdura/src/perdura/infra/persistence/security/secrets/factory.py",
                "packages/perdura/src/perdura/infra/persistence/security/secrets/keyring_backend.py",
                "packages/perdura/src/perdura/infra/persistence/security/secrets/secret_io.py",
            ),
        ),
        # Not `credentials`: the document deliberately holds no secret material,
        # only the `OpaqueSecretRef` names whose values live in the secret
        # backend. Not an upgrade owner either: discarding it costs one operator
        # re-authorization and destroys nothing the operator cannot restate,
        # which is the same reason the credential stores above are classified
        # rather than owned. An attempt expires in ten minutes; a grant names an
        # issuer, a client and scopes the authorization server can reissue.
        PersistedWriteClassification(
            name="operator_authorization_state",
            path_patterns=(
                "packages/perdura/src/perdura/infra/persistence/security/mcp_oauth_state.py",
            ),
        ),
        PersistedWriteClassification(
            name="configuration_and_setup",
            path_patterns=(
                "packages/perdura/src/perdura/infra/config/**",
                "packages/perdura/src/perdura/infra/setup/**",
            ),
        ),
        PersistedWriteClassification(
            name="persistence_audit_reads",
            path_patterns=(
                "packages/perdura/src/perdura/infra/persistence/contract_catalog.py",
                "packages/perdura/src/perdura/infra/persistence/instance/damage_before_switch.py",
                "packages/perdura/src/perdura/infra/persistence/instance/generation_gate.py",
            ),
        ),
        PersistedWriteClassification(
            name="filesystem_projection_reads",
            path_patterns=(
                # Descriptor traversal opens directories and regular files
                # read-only; no payload or persistent format is written.
                "packages/perdura/src/perdura/infra/persistence/fs/backend_files.py",
                # Retains one O_RDONLY | O_DIRECTORY descriptor to compare the
                # validated root's identity; creates no file or persisted bytes.
                "packages/perdura/src/perdura/infra/runtime/instance_root_lease.py",
                # Opens a compared directory for kqueue notifications only
                # (O_EVTONLY or O_RDONLY); creates no file or persisted bytes.
                "packages/perdura/src/perdura/infra/runtime/event_source_binding.py",
                # Context file watches open O_RDONLY | O_DIRECTORY descriptors
                # for notification and listing. No file or payload is created.
                "packages/perdura/src/perdura/infra/runtime/file_watch_authority.py",
                # One launch observes a direct name and anchors the Host root
                # with O_PATH or O_RDONLY. Missing names stay unopened.
                "packages/perdura/src/perdura/infra/runtime/sandbox/"
                "filesystem_launch_lease.py",
            ),
        ),
        # Spawn entry before Task code is importable. Namespace and root
        # opens are read-only descriptor exports. The write-mode open is
        # /dev/null, dup'd onto the private stdout socket. No store, cache,
        # or document byte is created.
        PersistedWriteClassification(
            name="bootstrap_view_descriptors",
            path_patterns=(
                "packages/perdura/src/perdura/infra/runtime/sandbox/"
                "isolated_bootstrap.py",
            ),
        ),
        # Proves one route and borrows kernel descriptors. Observation opens
        # use O_PATH, O_RDONLY, or O_EVTONLY, including the Host root anchor
        # and a Linux /proc read upgrade. Mutation is an exclusive create or
        # a reopen of an already verified object. Callers supply the bytes:
        # Context files, plugin drafts, downloads, and package-cache staging.
        # This module selects no schema and no single durability class.
        PersistedWriteClassification(
            name="held_filesystem_effects",
            path_patterns=(
                "packages/perdura/src/perdura/infra/runtime/sandbox/"
                "held_filesystem_view.py",
            ),
        ),
        PersistedWriteClassification(
            name="telemetry_and_diagnostics",
            path_patterns=(
                "packages/perdura/src/perdura/infra/diagnostics/**",
                "packages/perdura/src/perdura/infra/telemetry/**",
                # The external daemon receives only a private diagnostic log.
                "packages/perdura/src/perdura/infra/transport/remote_access/access.py",
            ),
        ),
        PersistedWriteClassification(
            name="runtime_ephemeral_state",
            path_patterns=(
                "packages/perdura/src/perdura/infra/runtime/execution/task_environment.py",
                # The same bytes as the line above -- Python environments --
                # differing only in lifetime: this module owns the sealed
                # runtime shared across Contexts, where task_environment.py
                # owns one Context's own venv. Its flagged sites remove an entry an earlier
                # read already rejected, under the entry's own lock, so the
                # publishing rename stays a rename.
                "packages/perdura/src/perdura/infra/runtime/execution/"
                "task_environment_cache.py",
                # The Instance cache: every byte under it is re-derivable from
                # canonical state plus an immutable identity, and its flagged
                # sites create an area, an entry's staging directory or a
                # holder's lock file, so it declares no durable meaning.
                "packages/perdura/src/perdura/infra/runtime/instance_cache.py",
                # Marketplace manifest records inside one Instance cache entry:
                # a body refetched from its URL, whose record is a miss on any
                # shape or digest mismatch, so it declares no durable meaning.
                "packages/perdura/src/perdura/infra/plugin/external_catalog/"
                "manifest_cache.py",
                # The Instance directory `perdura plugin-deps install` fills with
                # a Plugin's optional Python dependencies: every byte is
                # re-derivable by running the install again, so it declares no
                # durable meaning.
                "packages/perdura/src/perdura/infra/plugin/python_dependencies.py",
                # Creates the Task runtime package-cache directory, under the
                # Context runtime cache, and one source-staging directory that
                # the command removes. The open only adopts the new directory.
                "packages/perdura/src/perdura/infra/runtime/execution/"
                "package_preparation.py",
                "packages/perdura/src/perdura/infra/runtime/instance_lock.py",
                # The running Host's resolved sandbox mode, beside the Instance
                # lock and stamped with its holder's runtime identity; a reader
                # trusts it only while that holder is live, so it declares no
                # durable meaning.
                "packages/perdura/src/perdura/infra/runtime/sandbox_mode.py",
                # Why the last Host stopped to be started again, beside the
                # Instance lock and stamped with the started Host's process
                # identity; a reader trusts it only while that exact process
                # holds the Instance, so it declares no durable meaning.
                "packages/perdura/src/perdura/infra/runtime/host_restart.py",
                # Reconciles transient process, socket and home ownership after
                # Host loss; extracted from the process-home resource owner.
                "packages/perdura/src/perdura/infra/runtime/shutdown_debt.py",
                # Where each running CodeRun last was, and the stacks faulthandler
                # dumps before a kill. A Host reads them only to say where an
                # interrupted CodeRun stopped; a missing or torn record just
                # leaves that point unknown, so they declare no durable meaning.
                "packages/perdura/src/perdura/infra/runtime/sandbox/code_run_flow.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/blob_store.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/exec_output.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/isolation.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/network_gateway.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/"
                "network_egress_transport.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/process.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/"
                "process_boundary_resolver.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/process_env.py",
                # Opens the fork gate of a macOS shell session: a named pipe whose
                # name is removed before the session starts.
                "packages/perdura/src/perdura/infra/runtime/sandbox/shell.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/temp_root.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/process_home.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/task_namespace_entry.py",
                "packages/perdura/src/perdura/infra/runtime/sandbox/zmq_hub.py",
            ),
        ),
        # Deletes only; it never writes a new persisted format byte, so it
        # carries no schema of its own. Shared by the `namespace_generation`
        # and `python_value_repository` owners above to reconcile their
        # retained-children sets, which is why it cannot join either owner's
        # single `writer_patterns` without breaking the "exactly one
        # classification" invariant `audit_source_texts` enforces.
        PersistedWriteClassification(
            name="retained_directory_reconciliation",
            path_patterns=(
                "packages/perdura/src/perdura/infra/runtime/retained_directory.py",
            ),
        ),
        # Deletes only: the explicit delete of a closed Context subtree removes
        # each member's whole Context root after the Instance directory durably
        # marks the subtree deleting. The log is removed before its Resource
        # bytes so a surviving log stays readable. Deletion writes no persisted
        # bytes and carries no schema of its own.
        PersistedWriteClassification(
            name="context_store_deletion",
            path_patterns=(
                "packages/perdura/src/perdura/infra/runtime/context_deletion.py",
            ),
        ),
        # Retained memory-store directories and caller-supplied UTF-8
        # documents. Workspace, folder, and instance-home stores all sit
        # outside the Instance cache. Read sites duplicate a directory
        # descriptor or anchor `/`. Mutations create a directory, publish
        # text by an exclusive temporary and replace, or unlink a document.
        # The memory plugin supplies OKF markdown; this module writes no
        # format identity, revision, or sidecar.
        PersistedWriteClassification(
            name="memory_store_documents",
            path_patterns=(
                "packages/perdura/src/perdura/infra/runtime/execution/"
                "memory_filesystem.py",
            ),
        ),
        PersistedWriteClassification(
            name="opaque_resources_and_context_files",
            path_patterns=(
                "packages/perdura/src/perdura/infra/runtime/context_execution.py",
                "packages/perdura/src/perdura/infra/runtime/context_supervisor.py",
                "packages/perdura/src/perdura/infra/runtime/context_workspace.py",
                "packages/perdura/src/perdura/infra/runtime/execution/sandbox_launch.py",
                # The Context shell creates empty launch roots before any Run exists.
                "packages/perdura/src/perdura/infra/runtime/execution/subscription_shell_launch.py",
                "packages/perdura/src/perdura/infra/resource/**",
                "packages/perdura/src/perdura/infra/runtime/execution/"
                "production_factories.py",
                "packages/perdura/src/perdura/infra/runtime/execution/"
                "python_runtime_factory.py",
            ),
        ),
        PersistedWriteClassification(
            name="plugin_and_provider_owned_data",
            path_patterns=(
                "packages/perdura/src/perdura/infra/plugin/artifact_materializer.py",
                "packages/perdura/src/perdura/infra/plugin/draft.py",
                "packages/perdura/src/perdura/infra/plugin/external_catalog/github_marketplace_source.py",
                "packages/perdura/src/perdura/infra/plugin/package_archive.py",
                "packages/perdura/src/perdura/plugins/**",
            ),
        ),
    ),
)


def _qualified_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if not isinstance(node, ast.Attribute):
        return None
    owner = _qualified_name(node.value)
    if owner is None:
        return node.attr
    return f"{owner}.{node.attr}"


def _string_argument(call: ast.Call, position: int, keyword: str) -> str | None:
    candidate: ast.expr | None = None
    if len(call.args) > position:
        candidate = call.args[position]
    for item in call.keywords:
        if item.arg == keyword:
            candidate = item.value
    if not isinstance(candidate, ast.Constant) or not isinstance(
        candidate.value,
        str,
    ):
        return None
    return candidate.value


def _write_operation(call: ast.Call) -> str | None:
    qualified = _qualified_name(call.func)
    if qualified is None:
        return None
    terminal = qualified.rsplit(".", maxsplit=1)[-1]
    if terminal in {"write_text", "write_bytes"}:
        return terminal
    if terminal in {
        "mkdir",
        "touch",
        "unlink",
        "ensure_directory",
        "publish_staged",
        "staged_file",
        "write_new_file",
    }:
        return terminal
    if qualified in {"sqlite3.connect", "aiosqlite.connect"}:
        return qualified
    if qualified in {
        "os.makedirs",
        "os.mkdir",
        "os.open",
        "os.remove",
        "os.replace",
        "os.unlink",
    }:
        return qualified
    if terminal == "open":
        mode = _string_argument(call, 1, "mode")
        if mode is None and isinstance(call.func, ast.Attribute):
            mode = _string_argument(call, 0, "mode")
        if mode is not None and any(flag in mode for flag in ("w", "a", "x", "+")):
            return f"open:{mode}"
        return None
    if terminal == "ZipFile":
        mode = _string_argument(call, 1, "mode")
        if mode is not None and any(flag in mode for flag in ("w", "a", "x")):
            return f"ZipFile:{mode}"
        return None
    if qualified in {
        "shutil.copy",
        "shutil.copy2",
        "shutil.copyfile",
        "shutil.copytree",
        "shutil.move",
        "shutil.rmtree",
    }:
        return qualified
    return None


def discover_persisted_write_sites(
    path: str, source: str
) -> tuple[PersistedWriteSite, ...]:
    """Discover durable-write primitives without interpreting runtime code."""

    tree = ast.parse(source, filename=path)
    sites = [
        PersistedWriteSite(
            path=path,
            line=node.lineno,
            operation=operation,
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        if (operation := _write_operation(node)) is not None
    ]
    return tuple(sorted(sites, key=lambda item: (item.line, item.operation)))


def audit_source_texts(sources: tuple[tuple[str, str], ...]) -> tuple[str, ...]:
    """Reject discovered write sites without exactly one catalog classification."""

    errors: list[str] = []
    for path, source in sources:
        for site in discover_persisted_write_sites(path, source):
            classifications = PERSISTED_CONTRACT_CATALOG.write_classifications(path)
            if len(classifications) == 1:
                continue
            if not classifications:
                errors.append(
                    "persisted write site requires an explicit catalog "
                    f"classification; path={site.path!r} line={site.line} "
                    f"operation={site.operation!r}"
                )
                continue
            errors.append(
                "persisted write site must have exactly one catalog classification; "
                f"path={site.path!r} line={site.line} operation={site.operation!r} "
                f"classifications={classifications!r}"
            )
    return tuple(errors)


def validate_persisted_write_boundaries(
    repository_root: Path = _REPOSITORY_ROOT,
) -> tuple[str, ...]:
    """Audit every current core source write site against closed metadata."""

    source_root = repository_root / _CORE_SOURCE_ROOT
    sources = tuple(
        (
            path.relative_to(repository_root).as_posix(),
            path.read_text(encoding="utf-8"),
        )
        for path in sorted(source_root.rglob("*.py"))
    )
    return audit_source_texts(sources)


def validate_retained_fixtures(
    repository_root: Path = _REPOSITORY_ROOT,
) -> tuple[str, ...]:
    """Validate fixture provenance, byte digests, and retained version coverage."""

    errors: list[str] = []
    for owner in PERSISTED_CONTRACT_CATALOG.owners:
        fixture_versions: list[int] = []
        for fixture_pattern in owner.fixture_patterns:
            if not fixture_pattern.endswith("/**"):
                errors.append(
                    "persisted fixture pattern must name one exact directory; "
                    f"owner={owner.name!r} pattern={fixture_pattern!r}"
                )
                continue
            relative_root = fixture_pattern.removesuffix("/**")
            if "*" in relative_root:
                errors.append(
                    "persisted fixture pattern cannot contain a wildcard directory; "
                    f"owner={owner.name!r} pattern={fixture_pattern!r}"
                )
                continue
            fixture_root = repository_root / relative_root
            provenance_path = fixture_root / "provenance.json"
            if not fixture_root.is_dir() or not provenance_path.is_file():
                errors.append(
                    "persisted fixture provenance is missing; "
                    f"owner={owner.name!r} path={str(provenance_path)!r}"
                )
                continue
            try:
                provenance = PersistedFixtureProvenance.model_validate_json(
                    provenance_path.read_bytes()
                )
            except (OSError, ValueError, ValidationError) as error:
                errors.append(
                    "persisted fixture provenance is invalid; "
                    f"owner={owner.name!r} path={str(provenance_path)!r} "
                    f"reason={type(error).__name__}: {error}"
                )
                continue
            if provenance.contract_owner != owner.name:
                errors.append(
                    "persisted fixture provenance owner mismatch; "
                    f"catalog={owner.name!r} fixture={provenance.contract_owner!r}"
                )
            fixture_versions.append(provenance.fixture_version)
            artifact_paths = tuple(artifact.path for artifact in provenance.artifacts)
            if artifact_paths != tuple(sorted(artifact_paths)) or len(
                artifact_paths
            ) != len(frozenset(artifact_paths)):
                errors.append(
                    "persisted fixture artifacts must be unique and sorted; "
                    f"owner={owner.name!r} paths={artifact_paths!r}"
                )
                continue
            unsafe_paths = tuple(
                path
                for path in artifact_paths
                if Path(path).is_absolute()
                or path in {"", "."}
                or ".." in Path(path).parts
            )
            if unsafe_paths:
                errors.append(
                    "persisted fixture artifact paths must remain confined; "
                    f"owner={owner.name!r} paths={unsafe_paths!r}"
                )
                continue
            actual_files = tuple(
                path
                for path in sorted(fixture_root.rglob("*"))
                if path.is_file() and path != provenance_path
            )
            actual_paths = tuple(
                path.relative_to(fixture_root).as_posix() for path in actual_files
            )
            if actual_paths != artifact_paths:
                errors.append(
                    "persisted fixture provenance must cover every retained file; "
                    f"owner={owner.name!r} declared={artifact_paths!r} "
                    f"actual={actual_paths!r}"
                )
                continue
            for artifact, artifact_path in zip(
                provenance.artifacts,
                actual_files,
                strict=True,
            ):
                if artifact_path.is_symlink():
                    errors.append(
                        "persisted fixture artifacts must be regular files; "
                        f"owner={owner.name!r} path={str(artifact_path)!r}"
                    )
                    continue
                actual_digest = sha256(artifact_path.read_bytes()).hexdigest()
                if actual_digest != artifact.sha256:
                    errors.append(
                        "persisted fixture artifact digest mismatch; "
                        f"owner={owner.name!r} path={artifact.path!r} "
                        f"expected={artifact.sha256!r} actual={actual_digest!r}"
                    )
        expected_versions = owner.fixture_versions
        # A revision may retain several immutable snapshots with distinct shapes.
        if tuple(sorted(set(fixture_versions))) != expected_versions:
            errors.append(
                "persisted fixture versions must cover every retained version; "
                f"owner={owner.name!r} expected={expected_versions!r} "
                f"actual={tuple(sorted(fixture_versions))!r}"
            )
        evidence_paths = tuple(
            dict.fromkeys(
                (
                    *(schema.authority for schema in owner.schemas),
                    *owner.compatibility_test_patterns,
                )
            )
        )
        missing_evidence = tuple(
            path for path in evidence_paths if not (repository_root / path).is_file()
        )
        if missing_evidence:
            errors.append(
                "persisted owner evidence path is missing; "
                f"owner={owner.name!r} paths={missing_evidence!r}"
            )
    return tuple(errors)


def _require_owner(name: str) -> PersistedContractOwner:
    matches = tuple(
        owner for owner in PERSISTED_CONTRACT_CATALOG.owners if owner.name == name
    )
    if len(matches) != 1:
        raise ValueError(
            "PersistedContractCatalog requires exactly one named owner; "
            f"name={name!r} matches={len(matches)!r}"
        )
    return matches[0]


def validate_current_formats() -> None:
    """Validate that the catalog names each artifact's sole current format."""

    expected = {
        "message_log_generation": (
            (PERSISTENCE_FORMAT_ID, PERSISTENCE_FORMAT_REVISION),
        ),
        "namespace_generation": (
            (NAMESPACE_GENERATION_FORMAT_ID, NAMESPACE_GENERATION_FORMAT_REVISION),
        ),
        "python_value_repository": (
            (PYTHON_VALUE_FORMAT_ID, PYTHON_VALUE_FORMAT_REVISION),
        ),
        "secret_operation_backend": (
            (OPERATION_DOCUMENT_FORMAT_ID, OPERATION_DOCUMENT_FORMAT_REVISION),
        ),
        "plugin_declarations": (
            (PLUGIN_DECLARATION_FORMAT_ID, PLUGIN_DECLARATION_FORMAT_REVISION),
        ),
        "damaged_workspace_backup": (
            (
                DAMAGED_WORKSPACE_BACKUP_FORMAT_ID,
                DAMAGED_WORKSPACE_BACKUP_FORMAT_REVISION,
            ),
            (
                DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_ID,
                DAMAGED_WORKSPACE_BACKUP_SELECTION_FORMAT_REVISION,
            ),
        ),
    }
    for owner_name, expected_formats in expected.items():
        owner = _require_owner(owner_name)
        catalog_formats = tuple(
            (schema.format_id, schema.format_revision) for schema in owner.schemas
        )
        if catalog_formats != expected_formats:
            raise ValueError(
                "validate_current_formats: catalog format does not match its "
                f"authority; owner={owner_name!r} "
                f"catalog={catalog_formats!r} actual={expected_formats!r}"
            )


def validate_persisted_structures(
    structures: Mapping[ActorStatePartition | MessageName, PersistedStructure] = (
        PERSISTED_STRUCTURES
    ),
) -> tuple[str, ...]:
    """Require every partition's and core Message's declared shape to match the tree.

    A payload model that changes shape without a reviewed declaration keeps
    being written (or, for a Message, decoded) under a name whose meaning
    silently moved. No fixture can detect that: no older build ever wrote the
    new shape, so nothing on disk disagrees with the reader until a record
    written before the change is read back. Comparing the declaration against
    the live models catches it on the branch that makes the change.

    Message-side coverage walks `instance_message_definitions()`/
    `context_message_definitions()` (the sole core Message catalog enumeration,
    message-log-payload-migration-authority) rather than a hand-maintained
    second list, so a name reachable from either with no declared entry is
    itself a validation error -- not merely a digest mismatch.
    """

    errors: list[str] = []
    for contract in (
        *INSTANCE_PARTITION_CONTRACTS,
        *CONTEXT_PARTITION_CONTRACTS,
    ):
        declared = structures.get(contract.partition)
        if declared is None:
            errors.append(
                "a persisted partition has no declared structure; "
                f"partition={contract.partition.value!r}"
            )
            continue
        actual_digest = contract.current_structure_digest()
        if declared.digest != actual_digest:
            errors.append(
                "a persisted payload model changed shape without a reviewed "
                "declaration; "
                f"partition={contract.partition.value!r} "
                f"declared={declared.digest} actual={actual_digest}"
            )
    for definition in (
        *instance_message_definitions(),
        *context_message_definitions(),
    ):
        if definition.name in EXIT_RECEIPT_FIELDS:
            continue
        declared_message = structures.get(definition.name)
        if declared_message is None:
            errors.append(
                "a core Message payload has no declared structure; "
                f"name={definition.name!r}"
            )
            continue
        actual_message_digest = structure_digest(
            persisted_message_payload(definition.name, definition.payload_model())
        )
        if declared_message.digest != actual_message_digest:
            errors.append(
                "a persisted Message payload changed shape without a reviewed "
                "declaration; "
                f"name={definition.name!r} declared={declared_message.digest} "
                f"actual={actual_message_digest}"
            )
    return tuple(errors)


MESSAGE_MIGRATION_FIXTURE_VERSIONS: dict[MessageName, tuple[SchemaVersion, ...]] = {
    parse_message_name("instance.run_manifest_recorded"): (
        SchemaVersion(1),
        SchemaVersion(2),
    ),
    # One payload of each, in fixtures/persisted/context_messages_1.
    **{
        parse_message_name(name): (SchemaVersion(1),)
        for name in (
            "context.changed",
            "event.fired",
            "event.subscription_registered",
            "event.subscription_updated",
            "run.admitted",
            "run.cancel_requested",
            "run.failed",
            "run.pause_requested",
            "step.exit_recorded",
            "step.report",
            "step.started",
            "syscall.cancelled",
            "syscall.failed",
            "syscall.outcome_unknown",
            "syscall.succeeded",
            "syscall.timed_out",
            "work.completed",
            "work.created",
            "work.started",
        )
    },
}


def validate_message_migration_fixture_coverage(
    definitions: tuple[MessageDefinition, ...] | None = None,
    coverage: Mapping[MessageName, tuple[SchemaVersion, ...]] = (
        MESSAGE_MIGRATION_FIXTURE_VERSIONS
    ),
) -> tuple[str, ...]:
    """Require retained source-version fixture coverage for every historical step
    a core MessageDefinition's `migration_chain` claims to read.

    The fixture-coverage rule is scoped to Messages: a persisted Actor-state
    partition carries no migration chain (`ActorStatePartitionContract`
    shapes advance with their containing artifact's root revision), so
    `MessageDefinition` is the one persisted-artifact kind that carries a
    chain, and a core immutable Message's exact (name, schema_version)
    stays authoritative in MessageDefinition history.

    """

    resolved_definitions = (
        (*instance_message_definitions(), *context_message_definitions())
        if definitions is None
        else definitions
    )
    errors: list[str] = []
    for definition in resolved_definitions:
        chain = definition.migration_chain
        if chain is None:
            continue
        required_versions = tuple(
            SchemaVersion(version)
            for version in range(int(chain.baseline), int(chain.current))
        )
        retained_versions = coverage.get(definition.name, ())
        missing_versions = tuple(
            version for version in required_versions if version not in retained_versions
        )
        if missing_versions:
            errors.append(
                "a Message migration_chain step has no retained source-version "
                f"fixture coverage; name={definition.name!r} "
                f"missing_versions={tuple(int(version) for version in missing_versions)!r}"
            )
    return tuple(errors)


__all__ = [
    "MESSAGE_MIGRATION_FIXTURE_VERSIONS",
    "PERSISTED_CONTRACT_CATALOG",
    "PersistedContractCatalog",
    "PersistedContractOwner",
    "PersistedFixtureArtifact",
    "PersistedFixtureProvenance",
    "PersistedSchemaContract",
    "PersistedWriteClassification",
    "PersistedWriteSite",
    "audit_source_texts",
    "discover_persisted_write_sites",
    "validate_current_formats",
    "validate_message_migration_fixture_coverage",
    "validate_persisted_structures",
    "validate_persisted_write_boundaries",
    "validate_retained_fixtures",
]
