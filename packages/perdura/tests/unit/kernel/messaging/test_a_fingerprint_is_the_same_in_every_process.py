"""A command fingerprint is the same in every process.

A fingerprint is stored with its CommandId and compared when the command is
submitted again, possibly by another process after a restart, and the suite's
cross-check compares it with the projection validated afresh. Both hold only
if the hashed projection dumps identically whatever the interpreter's hash
seed, so a fingerprint projection holds no unordered collection.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.plugin.gateway import IMIngressMechanism
from perdura.kernel.instance.webhook_delivery_commands import WebhookEndpointConfig
from perdura.kernel.messaging.command import (
    FingerprintProjector,
    IdentityProjection,
    default_fingerprint_projector,
)
from perdura.primitive.identities import MessageId, OccurredAt
from perdura.primitive.identity_span import CROSS_CHECK_INCREMENTAL_STATE_ENV
from pydantic import BaseModel, ConfigDict, ValidationError

_TESTS_ROOT = Path(__file__).resolve().parents[3]

# Seeds under which a Python set of these names iterates in different orders.
_HASH_SEEDS = (0, 1, 5, 7, 14)

_STEP_EXIT_FINGERPRINT = """
import sys

sys.path.insert(0, sys.argv[1])

from helpers.context_definitions import historical_context_commands as context_commands
from perdura.abi.notice.message import MessageAuthority, MessageSourceKind, RuntimeMessageSource
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.execution.models import AttemptOrdinal, StepOutput, StepTerminal, StepTerminalKind
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.run.commands import RecordStepExit, RunContinue
from helpers.historical_step_commands import RECORD_STEP_EXIT
from perdura.primitive.identities import CommandId, ContextId, MessageId, OccurredAt, RunId, RuntimeComponentId, StepId

registry = CommandDefinitionRegistry()
for definition in context_commands(ExecutionConfig(runtime_operation_timeout_seconds=5)):
    registry.register(definition)
registry.close()
step_exit = RecordStepExit(
    context_id=ContextId("context-fingerprint"),
    run_id=RunId("run-fingerprint"),
    step_id=StepId("step-fingerprint"),
    attempt=AttemptOrdinal(1),
    terminal=StepTerminal(kind=StepTerminalKind.COMPLETED, output=StepOutput(value=None), error=None),
    transition=RunContinue(),
    namespace_handle_types=sys.argv[2:],
    message_id=MessageId("step-terminal"),
    occurred_at=OccurredAt(5),
    source=RuntimeMessageSource(kind=MessageSourceKind.RUNTIME, component_id=RuntimeComponentId("test:fingerprint"), content_authority=MessageAuthority.RUNTIME),
)
command = Command(
    command_id=CommandId("step-exit"), name=RECORD_STEP_EXIT, data=step_exit
)
print(registry.fingerprint(command))
"""

_HANDLE_TYPES = (
    "AgentHandle",
    "WorkItemHandle",
    "CommunicationMessageHandle",
    "BrowserSession",
    "PageHandle",
    "EmailHandle",
)


def _step_exit_fingerprints(handle_types: tuple[str, ...]) -> set[str]:
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                _STEP_EXIT_FINGERPRINT,
                str(_TESTS_ROOT),
                *handle_types,
            ],
            env=subprocess_environment(
                PYTHONHASHSEED=str(seed),
                **{CROSS_CHECK_INCREMENTAL_STATE_ENV: "1"},
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for seed in _HASH_SEEDS
    ]
    fingerprints: set[str] = set()
    for seed, process in zip(_HASH_SEEDS, processes, strict=True):
        stdout, stderr = process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert process.returncode == 0, f"PYTHONHASHSEED={seed}: {stderr}"
        fingerprints.add(stdout.strip())
    return fingerprints


def test_a_step_exit_naming_several_handle_types_fingerprints_alike_in_every_process() -> (
    None
):
    forward = _step_exit_fingerprints(_HANDLE_TYPES)
    reversed_and_repeated = _step_exit_fingerprints(
        (*reversed(_HANDLE_TYPES), _HANDLE_TYPES[0])
    )

    assert len(forward) == 1
    assert forward == reversed_and_repeated


class _Flags(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    flags: frozenset[str]


class _NestedFlags(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    config: _Flags
    message_id: MessageId
    occurred_at: OccurredAt


def test_a_command_input_holding_an_unordered_collection_has_no_fingerprint_projection() -> (
    None
):
    with pytest.raises(ValidationError, match="unordered collection"):
        default_fingerprint_projector(_NestedFlags)
    with pytest.raises(ValidationError, match="unordered collection"):
        FingerprintProjector(
            projection_model=_Flags,
            covered_input_fields=("flags",),
            project=IdentityProjection(_Flags),
        )


def test_a_stored_endpoint_config_written_in_any_order_decodes_sorted() -> None:
    stored = (
        '{"endpoint_id": "endpoint-1", "provider": "github", '
        '"enabled_mechanisms": ["webhook", "polling", "webhook"]}'
    )

    config = WebhookEndpointConfig.model_validate_json(stored)

    assert config.enabled_mechanisms == (
        IMIngressMechanism.POLLING,
        IMIngressMechanism.WEBHOOK,
    )
