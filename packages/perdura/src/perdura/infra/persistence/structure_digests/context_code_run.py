"""Reviewed persisted shapes of the Context code run rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "code_run": PersistedStructure(
        digest="29bf2f2a895249ba6c3b05195ebb5b9ded9ddb9dbfb62460c51a10db8633da2e"  # pragma: allowlist secret
    ),
    "code_run_claim": PersistedStructure(
        digest="e34675e53b680b9e5cd89d578ae2c1b90f34c8a04dd3009dcfd5106e4738d4ff"  # pragma: allowlist secret
    ),
    "code_run_settlement": PersistedStructure(
        digest="5b02327d154beac6ebe60901f6de0e8792823fc3f67e8d9045f45f61fd007351"  # pragma: allowlist secret
    ),
    "code_run_record": PersistedStructure(
        digest="aa774e42af1f6a625190346efb699595fcc1c304b0e1c31a4fbbb8431241f29b"  # pragma: allowlist secret
    ),
    "code_run_archive": PersistedStructure(
        digest="da6576c0f50ca85fe87df331992477bf0fafc93cd6f1c00fdaf09c850c6ea240"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("code_run.submitted"): PersistedStructure(
        digest="88908117c8ef9b60fdbf74e3cd89c2a9c7d6ff9782ff617ed8dab3f5da0c63cd"  # pragma: allowlist secret
    ),
    MessageName("code_run.claimed"): PersistedStructure(
        digest="e34675e53b680b9e5cd89d578ae2c1b90f34c8a04dd3009dcfd5106e4738d4ff"  # pragma: allowlist secret
    ),
    MessageName("code_run.released"): PersistedStructure(
        digest="e9a82a528463df5e48c2abd2039ca2d434380b633172fbcb6b60325c6bb9cf76"  # pragma: allowlist secret
    ),
    MessageName("code_run.cancel_requested"): PersistedStructure(
        digest="eba68fceb40c13c56c770aacfd7c1f1ccdbba43e09f4c04ab56562c6e4a9e3b7"  # pragma: allowlist secret
    ),
    MessageName("code_run.still_running"): PersistedStructure(
        digest="d08bba06c4bc36bb51e86d4c6d02caab5f2a7ca585434ffcf9f4cc7ef3722ebf"  # pragma: allowlist secret
    ),
    MessageName("code_run.settled"): PersistedStructure(
        digest="5b02327d154beac6ebe60901f6de0e8792823fc3f67e8d9045f45f61fd007351"  # pragma: allowlist secret
    ),
}
