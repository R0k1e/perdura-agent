from __future__ import annotations

from pathlib import Path

from perdura.infra.runtime.instance_lock import InstanceLock, InstanceLockHolder
from perdura.infra.runtime.running_host import AttachKind, decide_attach


def _holder(**overrides: object) -> InstanceLockHolder:
    payload: dict[str, object] = {
        "pid": 101,
        "started_at": 1.5,
        "runtime_id": "runtime-101",
        "listen_origin": "http://127.0.0.1:8765",
        "product_version": "0.1.0",
    }
    payload.update(overrides)
    return InstanceLockHolder.model_validate(payload)


def test_decide_attach_is_absent_when_no_lock_exists(tmp_path: Path) -> None:
    decision = decide_attach(
        instance_root=tmp_path / "instance", product_version="0.1.0"
    )

    assert decision.kind is AttachKind.ABSENT
    assert decision.origin is None


def test_decide_attach_reports_a_version_mismatch(tmp_path: Path) -> None:
    instance_root = tmp_path / "instance"
    instance_root.mkdir()
    holder = _holder(product_version="0.2.0")
    with InstanceLock(path=tmp_path / "instance.lock", holder=holder):
        decision = decide_attach(instance_root=instance_root, product_version="0.1.0")

    assert decision.kind is AttachKind.MISMATCH
    assert decision.origin == "http://127.0.0.1:8765"
    assert decision.holder == holder
