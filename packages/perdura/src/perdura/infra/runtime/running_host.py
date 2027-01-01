"""Decide whether a second starter should attach to the running Host."""

from __future__ import annotations

import argparse
from enum import StrEnum
from pathlib import Path

from perdura.infra.config.paths import resolve_instance_selection
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockHolder,
    instance_lock_path,
)
from pydantic import BaseModel, ConfigDict


class AttachKind(StrEnum):
    ATTACH = "attach"
    MISMATCH = "mismatch"
    ABSENT = "absent"


class AttachDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: AttachKind
    origin: str | None = None
    holder: InstanceLockHolder | None = None


def decide_attach(*, instance_root: Path, product_version: str) -> AttachDecision:
    """Decide from the kernel-held Instance lock alone.

    A live holder that names where it listens owns the Instance, so a second
    starter can never become its Host: the decision is never a timed probe.
    A holder that says it is stopping is not attached to; a new start waits
    for its lock.
    """
    holder = InstanceLock.read_live_holder(instance_lock_path(instance_root))
    if holder is None or holder.listen_origin is None or holder.stopping:
        return AttachDecision(kind=AttachKind.ABSENT)
    if holder.product_version is not None and holder.product_version != product_version:
        return AttachDecision(
            kind=AttachKind.MISMATCH, origin=holder.listen_origin, holder=holder
        )
    return AttachDecision(
        kind=AttachKind.ATTACH, origin=holder.listen_origin, holder=holder
    )


__all__ = ["AttachDecision", "AttachKind", "decide_attach"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", type=Path)
    parser.add_argument("--product-version", required=True)
    arguments = parser.parse_args()
    selection = resolve_instance_selection(explicit_instance=arguments.instance)
    decision = decide_attach(
        instance_root=selection.paths.instance_dir,
        product_version=arguments.product_version,
    )
    print(decision.model_dump_json())


if __name__ == "__main__":
    main()
