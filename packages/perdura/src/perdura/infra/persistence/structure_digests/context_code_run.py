"""Reviewed persisted shapes of the Context code run rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "code_run": PersistedStructure(
        digest="5f5fadc019c7703f91c66a981df18d41d4ccbf0cb2e363d91801a2b868586a13"  # pragma: allowlist secret
    ),
    "code_run_claim": PersistedStructure(
        digest="b4cab446e4c3c8d82751e78aa96b2d34197ea6713db103a92ce84ba498e2b38f"  # pragma: allowlist secret
    ),
    "code_run_settlement": PersistedStructure(
        digest="5b3d2ca1bc7d8f736c30f0646ed7445f9d11197b9c45e1b1fff8bfb9393a18f2"  # pragma: allowlist secret
    ),
    "code_run_record": PersistedStructure(
        digest="31be055a6559364374be84516dbef653796fb4fd4474884f428694ad612849dd"  # pragma: allowlist secret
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
        digest="b4cab446e4c3c8d82751e78aa96b2d34197ea6713db103a92ce84ba498e2b38f"  # pragma: allowlist secret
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
