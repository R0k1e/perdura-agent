"""Reviewed persisted shapes of the Context code run rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "code_run": PersistedStructure(
        digest="0ecd19cdc078b263d69d0e3aca5d44faf1ce54d7d967ff58971c552bcbac7020"  # pragma: allowlist secret
    ),
    "code_run_claim": PersistedStructure(
        digest="e34675e53b680b9e5cd89d578ae2c1b90f34c8a04dd3009dcfd5106e4738d4ff"  # pragma: allowlist secret
    ),
    "code_run_settlement": PersistedStructure(
        digest="f5b15c8f84223b7325c4461a3d6dd0b7bc99058ec40d11e180e9e29c7f4baedc"  # pragma: allowlist secret
    ),
    "code_run_record": PersistedStructure(
        digest="40f754433a0cfcf73d0c12fabd8ebd7330986bcc9dd2e7cc025b0ea5fc8fb7cc"  # pragma: allowlist secret
    ),
    "code_run_archive": PersistedStructure(
        digest="da6576c0f50ca85fe87df331992477bf0fafc93cd6f1c00fdaf09c850c6ea240"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("code_run.submitted"): PersistedStructure(
        digest="8a0795ad687e82ae7ccaf2d6c36d9ec929fc9fdc95b1332734dec7c49286349e"  # pragma: allowlist secret
    ),
    MessageName("code_run.claimed"): PersistedStructure(
        digest="e34675e53b680b9e5cd89d578ae2c1b90f34c8a04dd3009dcfd5106e4738d4ff"  # pragma: allowlist secret
    ),
    MessageName("code_run.cancel_requested"): PersistedStructure(
        digest="eba68fceb40c13c56c770aacfd7c1f1ccdbba43e09f4c04ab56562c6e4a9e3b7"  # pragma: allowlist secret
    ),
    MessageName("code_run.still_running"): PersistedStructure(
        digest="d08bba06c4bc36bb51e86d4c6d02caab5f2a7ca585434ffcf9f4cc7ef3722ebf"  # pragma: allowlist secret
    ),
    MessageName("code_run.settled"): PersistedStructure(
        digest="01fece2a3371c0e406d32b64d6d992e92867e5b8621bd31bd4570c31bc1e1d48"  # pragma: allowlist secret
    ),
}
