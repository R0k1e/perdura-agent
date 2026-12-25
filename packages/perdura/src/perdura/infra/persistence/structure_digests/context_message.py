"""Reviewed persisted shapes of the Context message rows and Messages."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName
from perdura.infra.persistence.structure_digests.structure import PersistedStructure

ROWS: dict[str, PersistedStructure] = {
    "message": PersistedStructure(
        digest="838ccb4488af0b592d5a05ac0213752cc58bfc6e72efaa2acb06a886f8497afb"  # pragma: allowlist secret
    ),
}

STRUCTURES: dict[MessageName, PersistedStructure] = {
    MessageName("communication.message_posted"): PersistedStructure(
        digest="bbb1f0356d4da840204d46a465f61da0e978f93bf776bb2c90b50035f39caa21"  # pragma: allowlist secret
    ),
}
