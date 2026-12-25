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

_REGISTRATION_FINGERPRINT = """
import sys

sys.path.insert(0, sys.argv[1])

from perdura.kernel.instance.definitions import INSTANCE_COMMANDS
from perdura.kernel.instance.webhook_delivery_commands import WebhookEndpointConfig
from perdura.kernel.instance.webhooks import REGISTER_WEBHOOK_ENDPOINT, RegisterWebhookEndpoint
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import CommandId, MessageId, OccurredAt

command = Command(
    command_id=CommandId("register"),
    name=REGISTER_WEBHOOK_ENDPOINT,
    data=RegisterWebhookEndpoint(
        config=WebhookEndpointConfig(
            endpoint_id="endpoint-1",
            provider="github",
            enabled_mechanisms=sys.argv[2:],
        ),
        message_id=MessageId("registered"),
        occurred_at=OccurredAt(5),
    ),
)
print(INSTANCE_COMMANDS[command.name].fingerprint(command))
"""

_MECHANISMS = tuple(mechanism.value for mechanism in IMIngressMechanism)


def _registration_fingerprints(mechanisms: tuple[str, ...]) -> set[str]:
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                _REGISTRATION_FINGERPRINT,
                str(_TESTS_ROOT),
                *mechanisms,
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


def test_a_registration_naming_several_mechanisms_fingerprints_alike_in_every_process() -> (
    None
):
    forward = _registration_fingerprints(_MECHANISMS)
    reversed_and_repeated = _registration_fingerprints(
        (*reversed(_MECHANISMS), _MECHANISMS[0])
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
