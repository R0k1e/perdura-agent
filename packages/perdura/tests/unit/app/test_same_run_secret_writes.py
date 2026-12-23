"""New references require complete same-Run canonical write and backend proof."""

from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.conversation_state import validated_conversation_state
from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.permission import (
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.security import OpaqueSecretRef, SecretNotBoundError
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_agent_secrets import context_secret_write_command_id
from perdura.app.plugin_host.context_secrets import (
    ConfiguredContextSecretResolvers,
    SameRunSecretWrites,
)
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationReceipt,
    SecretOperationState,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SecretName,
    SecretRevision,
    StepId,
    StepSeq,
)

_OWNER = ContextId("owner")
_RUN = RunId("writer")
_NAME = SecretName("new-credential")
_VALUE = "same-run-test-bytes"


@dataclass
class Evidence:
    state: ContextState
    configuration: ResolvedContext
    backend: SecretOperationBackend
    command_id: CommandId
    operation: NativeOperationRecord

    def resolver(self, *, run_id: RunId | None = _RUN) -> SecretResolver:
        return ConfiguredContextSecretResolvers(
            self.configuration,
            self.backend,
            SameRunSecretWrites(lambda owner: self.state, self.backend),
        )(context_id=_OWNER, run_id=run_id)


def _evidence(
    tmp_path: Path, *, finalized: bool = True, record: ContextRecord | None = None
) -> Evidence:
    backend = SecretOperationBackend(
        tmp_path / "receipts.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    initial = bind_responsible(
        ContextState(
            record=record
            or ContextRecord(
                context_id=_OWNER,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Owner",
                instructions="",
            ),
        )
    )
    configuration = resolve_context(ContextLineage(nodes=(initial.record,)))
    admitted = admit_run(
        initial,
        RunInvocation(
            context_id=_OWNER,
            run_id=_RUN,
            operation_id=OperationId("invoke"),
        ),
        ContextLineage(nodes=(initial.record,)),
        configuration=configuration,
        responsible=read_responsible(initial),
        system_recovery_ceiling=3,
    )
    step_id = StepId("step")
    operation = NativeOperationRecord(
        host_handle_source_operation_id=None,
        context_id=_OWNER,
        run_id=_RUN,
        operation_id=OperationId("store"),
        origin=StepOperationOrigin(step_id=step_id),
        request=SyscallRequest(
            name=SyscallName(ContextHostOperation.STORE_SECRET.value),
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "context_id": _OWNER,
                "name": _NAME,
                "secret_value": "<redacted>",
            },
        ),
        request_message_id=MessageId("requested"),
        requested_at=OccurredAt(1),
        deadline_at=OccurredAt(10),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId("succeeded"),
        terminal_at=OccurredAt(2),
        result=SyscallResult(value=OpaqueSecretRef(name=_NAME).model_dump(mode="json")),
    )
    command_id = context_secret_write_command_id(
        ContextCaller(
            context_id=_OWNER, run_id=_RUN, operation_id=operation.operation_id
        ),
        _OWNER,
    )
    receipt = backend.set(
        command_id,
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=_OWNER,
            name=_NAME,
        ),
        _VALUE,
    )
    assert receipt.revision is not None
    if finalized:
        backend.mark_committed(command_id)
    state = validated_conversation_state(
        admitted,
        {
            "record": admitted.record.model_copy(
                update={
                    "declarations": ContextDeclarations(
                        secret_bindings=(
                            InstanceSecretBinding(
                                binding_identity=derive_secret_binding_id(
                                    command_id,
                                    SecretName(_NAME),
                                ),
                                name=_NAME,
                                revision=receipt.revision,
                            ),
                        )
                    )
                }
            ),
            "runs": (
                admitted.runs[0].model_copy(
                    update={
                        "step_ids": (step_id,),
                        "phase": RunPhase.RUNNING,
                        "attempt": AttemptOrdinal(1),
                    }
                ),
            ),
            "steps": (
                StepProjection(
                    context_id=_OWNER,
                    run_id=_RUN,
                    step_id=step_id,
                    seq=StepSeq(0),
                    attempt=AttemptOrdinal(1),
                    started_message_id=MessageId("step-started"),
                    started_at=OccurredAt(0),
                    inbox_message_ids=(),
                ),
            ),
            "operations": NativeOperationState(operations=(operation,)),
        },
    )
    return Evidence(state, configuration, backend, command_id, operation)


def test_a_retained_factory_uses_the_successor_execution_admitted_configuration(
    tmp_path: Path,
) -> None:
    before = ContextRecord(
        context_id=_OWNER,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Owner",
        instructions="",
    )
    granted = before.model_copy(
        update={
            "revision": 1,
            "declarations": ContextDeclarations(
                permissions=PermissionConfiguration(
                    rules=(
                        ObjectPermissionRule(
                            id="successor-network-rule",
                            object=NetworkEndpointPermissionObject(
                                instance_id=LOCAL_INSTANCE_ID,
                                namespace=NetworkNamespace.TASK,
                                host="example.test",
                                port=443,
                            ),
                            level=PermissionLevel.READ,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                            owner_context_id=_OWNER,
                            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                        ),
                    )
                )
            ),
        }
    )
    evidence = _evidence(tmp_path, record=granted)
    retained = ConfiguredContextSecretResolvers(
        resolve_context(ContextLineage(nodes=(before,))),
        evidence.backend,
        SameRunSecretWrites(lambda context_id: evidence.state, evidence.backend),
    )
    assert retained(context_id=_OWNER, run_id=_RUN).resolve(_NAME) == _VALUE


def test_new_secret_proof_survives_canonical_and_backend_reopen(tmp_path: Path) -> None:
    evidence = _evidence(tmp_path)
    assert evidence.resolver().resolve(_NAME) == _VALUE
    evidence.state = ContextState.model_validate_json(evidence.state.model_dump_json())
    evidence.backend = SecretOperationBackend(
        tmp_path / "receipts.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    assert evidence.resolver().resolve(_NAME) == _VALUE
    evidence.state = evidence.state.model_copy(
        update={"operations": NativeOperationState()}
    )
    with pytest.raises(ValueError, match="no committed"):
        evidence.resolver().resolve(_NAME)


@pytest.mark.parametrize(
    "case",
    (
        "other-run",
        "no-run",
        "other-context",
        "unknown-name",
        "missing-operation",
        "wrong-request-context",
        "wrong-request-name",
        "wrong-request-operation",
        "wrong-result",
        "wrong-command",
        "prepared",
        "aborted",
        "removed",
        "disabled",
        "replaced",
        "failed",
        "cancelled",
        "unknown",
        "pending",
        "denied",
    ),
)
def test_incomplete_or_foreign_proof_never_authorizes_a_reference(
    tmp_path: Path, case: str
) -> None:
    evidence = _evidence(tmp_path, finalized=case not in {"prepared", "aborted"})
    operation = evidence.operation
    name = str(_NAME)
    run_id: RunId | None = _RUN
    if case == "other-run":
        run_id = RunId("not-the-writer")
    elif case == "no-run":
        run_id = None
    elif case == "other-context":
        evidence.state = evidence.state.model_copy(
            update={
                "record": evidence.state.record.model_copy(
                    update={"context_id": ContextId("foreign")}
                )
            }
        )
    elif case == "unknown-name":
        name = "never-written"
    elif case == "missing-operation":
        evidence.state = evidence.state.model_copy(
            update={"operations": NativeOperationState()}
        )
    elif case.startswith("wrong-request-"):
        arguments = {"context_id": _OWNER, "name": _NAME}
        request_name = ContextHostOperation.STORE_SECRET.value
        if case == "wrong-request-context":
            arguments["context_id"] = "foreign"
        elif case == "wrong-request-name":
            arguments["name"] = "foreign"
        else:
            request_name = "context.read"
        operation = operation.model_copy(
            update={
                "request": SyscallRequest(
                    name=SyscallName(request_name),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments=arguments,
                )
            }
        )
    elif case == "wrong-result":
        operation = operation.model_copy(
            update={
                "result": SyscallResult(
                    value=OpaqueSecretRef(name="foreign").model_dump(mode="json")
                )
            }
        )
    elif case == "wrong-command":
        operation = operation.model_copy(
            update={"operation_id": OperationId("not-the-committed-command")}
        )
    elif case == "aborted":
        evidence.backend.recover(
            committed=frozenset(), uncommitted=frozenset({evidence.command_id})
        )
    elif case in {"removed", "disabled", "replaced"}:
        declarations = ContextDeclarations()
        if case == "disabled":
            declarations = ContextDeclarations(disabled_secrets=(_NAME,))
        elif case == "replaced":
            declarations = ContextDeclarations(
                secret_bindings=(
                    InstanceSecretBinding(
                        binding_identity=derive_secret_binding_id(
                            CommandId(
                                "snapshot-fixture:test_same_run_secret_writes.py"
                            ),
                            SecretName(_NAME),
                        ),
                        name=_NAME,
                        revision=SecretRevision("another-revision"),
                    ),
                )
            )
        evidence.state = evidence.state.model_copy(
            update={
                "record": evidence.state.record.model_copy(
                    update={"declarations": declarations}
                )
            }
        )
    elif case in {"failed", "cancelled", "unknown", "denied"}:
        outcome = {
            "failed": OperationOutcome.FAILED,
            "cancelled": OperationOutcome.CANCELLED,
            "unknown": OperationOutcome.OUTCOME_UNKNOWN,
            "denied": OperationOutcome.FAILED,
        }[case]
        operation = operation.model_copy(
            update={
                "outcome": outcome,
                "result": None,
                "error": SyscallError(
                    category=SyscallErrorCategory.POLICY,
                    code=SyscallErrorCode("DENIED"),
                    developer=DeveloperDiagnostic(summary="Write did not succeed"),
                    agent_sentence="Write did not succeed",
                    details=None,
                ),
            }
        )
    elif case == "pending":
        operation = operation.model_copy(
            update={
                "phase": OperationPhase.EXECUTING,
                "outcome": None,
                "result": None,
                "terminal_message_id": None,
                "terminal_at": None,
            }
        )
    if operation is not evidence.operation:
        evidence.state = evidence.state.model_copy(
            update={"operations": NativeOperationState(operations=(operation,))}
        )
    with pytest.raises(ValueError, match="no committed"):
        evidence.resolver(run_id=run_id).resolve(name)


class ReceiptSubstitution(SecretOperationBackend):
    substituted: SecretOperationReceipt | None = None

    def receipt(self, command_id: CommandId) -> SecretOperationReceipt | None:
        return self.substituted


@pytest.mark.parametrize(
    "field,value",
    (
        ("command_id", CommandId("forged")),
        ("owner_id", "foreign"),
        ("name", "foreign"),
        ("owner_kind", SecretBindingOwnerKind.INSTANCE),
        ("revision", SecretRevision("forged")),
        ("state", SecretOperationState.DOMAIN_COMMITTED),
    ),
)
def test_a_mismatching_backend_receipt_is_not_write_proof(
    tmp_path: Path, field: str, value: object
) -> None:
    evidence = _evidence(tmp_path)
    receipt = evidence.backend.receipt(evidence.command_id)
    assert receipt is not None
    backend = ReceiptSubstitution(
        tmp_path / "receipts.json", LocalSecretBackend(tmp_path / "secrets.json")
    )
    if field in {"owner_id", "name", "owner_kind"}:
        receipt = receipt.model_copy(
            update={"binding": receipt.binding.model_copy(update={field: value})}
        )
    else:
        receipt = receipt.model_copy(update={field: value})
    backend.substituted = receipt
    evidence.backend = backend
    with pytest.raises(ValueError, match="no committed"):
        evidence.resolver().resolve(_NAME)


def test_latest_successful_write_cannot_fall_back_to_an_older_receipt(
    tmp_path: Path,
) -> None:
    evidence = _evidence(tmp_path)
    newer = evidence.operation.model_copy(
        update={"operation_id": OperationId("later-write")}
    )
    evidence.state = evidence.state.model_copy(
        update={
            "operations": NativeOperationState(operations=(evidence.operation, newer))
        }
    )
    with pytest.raises(ValueError, match="no committed"):
        evidence.resolver().resolve(_NAME)


def test_latest_successful_write_resolves_only_its_current_exact_revision(
    tmp_path: Path,
) -> None:
    evidence = _evidence(tmp_path)
    newer = evidence.operation.model_copy(
        update={"operation_id": OperationId("second-write")}
    )
    command_id = context_secret_write_command_id(
        ContextCaller(context_id=_OWNER, run_id=_RUN, operation_id=newer.operation_id),
        _OWNER,
    )
    receipt = evidence.backend.set(
        command_id,
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=_OWNER,
            name=_NAME,
        ),
        "second-test-value",
    )
    assert receipt.revision is not None
    evidence.backend.mark_committed(command_id)
    evidence.state = evidence.state.model_copy(
        update={
            "record": evidence.state.record.model_copy(
                update={
                    "declarations": ContextDeclarations(
                        secret_bindings=(
                            InstanceSecretBinding(
                                binding_identity=derive_secret_binding_id(
                                    evidence.command_id,
                                    SecretName(_NAME),
                                ),
                                name=_NAME,
                                revision=receipt.revision,
                            ),
                        )
                    )
                }
            ),
            "operations": NativeOperationState(operations=(evidence.operation, newer)),
        }
    )
    assert evidence.resolver().resolve(_NAME) == "second-test-value"


def test_admitted_name_never_substitutes_a_recreated_binding_lifetime(
    tmp_path: Path,
) -> None:
    evidence = _evidence(tmp_path)
    evidence.configuration = resolve_context(
        ContextLineage(nodes=(evidence.state.record,))
    )
    evidence.state = evidence.state.model_copy(
        update={
            "runs": (
                run_by_id(evidence.state, _RUN).model_copy(
                    update={"configuration": evidence.configuration}
                ),
            )
        }
    )
    assert evidence.resolver().resolve(_NAME) == _VALUE
    # A different writer recreated the name; this admitted Run has no store
    # operation proving that new lifetime. A same-lifetime rotation is covered
    # by test_latest_successful_write_resolves_only_its_current_exact_revision.
    command_id = CommandId("operator-recreated-binding")
    receipt = evidence.backend.set(
        command_id,
        SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=_OWNER,
            name=_NAME,
        ),
        "replacement-must-not-be-substituted",
    )
    assert receipt.revision is not None
    evidence.backend.mark_committed(command_id)
    evidence.state = evidence.state.model_copy(
        update={
            "record": evidence.state.record.model_copy(
                update={
                    "declarations": ContextDeclarations(
                        secret_bindings=(
                            InstanceSecretBinding(
                                binding_identity=derive_secret_binding_id(
                                    command_id,
                                    SecretName(_NAME),
                                ),
                                name=_NAME,
                                revision=receipt.revision,
                            ),
                        )
                    )
                }
            ),
        }
    )
    with pytest.raises(SecretNotBoundError):
        evidence.resolver().resolve(_NAME)
