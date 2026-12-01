from __future__ import annotations

import pytest
from perdura.abi.execution.sandbox import SandboxStartProfile
from pydantic import ValidationError


def test_sandbox_start_profile_exposes_complete_zero_default_snapshot() -> None:
    profile = SandboxStartProfile()

    assert profile.model_dump() == {
        "bootstrap_entry_ms": 0.0,
        "pre_main_ms": 0.0,
        "module_import_ms": 0.0,
        "zmq_init_ms": 0.0,
        "dealer_connect_ms": 0.0,
        "connected_send_ms": 0.0,
        "spawn_ms": 0.0,
        "connected_wait_ms": 0.0,
        "ready_send_ms": 0.0,
        "ready_wait_ms": 0.0,
    }


def test_sandbox_start_profile_preserves_observed_timings() -> None:
    profile = SandboxStartProfile(
        bootstrap_entry_ms=1.0,
        pre_main_ms=2.0,
        module_import_ms=3.0,
        zmq_init_ms=4.0,
        dealer_connect_ms=5.0,
        connected_send_ms=6.0,
        spawn_ms=7.0,
        connected_wait_ms=8.0,
        ready_send_ms=9.0,
        ready_wait_ms=10.0,
    )

    assert tuple(profile.model_dump().values()) == (
        1.0,
        2.0,
        3.0,
        4.0,
        5.0,
        6.0,
        7.0,
        8.0,
        9.0,
        10.0,
    )


def test_sandbox_start_profile_is_immutable() -> None:
    profile = SandboxStartProfile()
    field_name = "spawn_ms"

    with pytest.raises(ValidationError, match="Instance is frozen"):
        setattr(profile, field_name, 1.0)
