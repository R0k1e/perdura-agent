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
        digest="6b2ce54e740d550922b7be92fd59133bb67aa2fb8858f7e9e3295f92b38d76e7"  # pragma: allowlist secret
    ),
    "code_run_record": PersistedStructure(
        digest="20d3a09fb4b315c865529afca46c325f824d0ffb7b7c7400766263c37be70617"  # pragma: allowlist secret
    ),
    "code_run_archive": PersistedStructure(
        digest="aedbad6722a95796a88037958c13fa7c91be54240adb3cb480c5add7e4d5c671"  # pragma: allowlist secret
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
        digest="a833febae247564491fc16b109434fffb00a5d002e99f834fc5fb5de6dc5d9fc"  # pragma: allowlist secret
    ),
    MessageName("code_run.settled"): PersistedStructure(
        digest="01fece2a3371c0e406d32b64d6d992e92867e5b8621bd31bd4570c31bc1e1d48"  # pragma: allowlist secret
    ),
}
