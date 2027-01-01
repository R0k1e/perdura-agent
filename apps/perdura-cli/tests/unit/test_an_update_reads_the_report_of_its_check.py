"""An update names the Contexts its check found unreadable, or that it cannot."""

from __future__ import annotations

import json
from pathlib import Path
from time import monotonic, sleep

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.cli.version_switch import (
    HostPatience,
    SourceCheckout,
    StepFailed,
    confirm_installed_host,
)
from perdura.infra.telemetry.resource_sampler import SAMPLE_INTERVAL_SECONDS

_REPORT = json.dumps(
    {
        "opened": ["context-one"],
        "already_unreadable": [{"context_id": "context-two", "reason": "damaged"}],
    }
)


@pytest.mark.parametrize(
    ("printed", "told"),
    [
        (f"echo '{_REPORT}'", "Context context-two was already unreadable"),
        ("", "did not report which Contexts it could open"),
    ],
    ids=["reported", "no-report"],
)
def test_the_report_counts_however_much_the_host_logs_after_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], printed: str, told: str
) -> None:
    checkout = SourceCheckout(root=tmp_path, git="git", bash="bash")
    checkout.launcher.parent.mkdir(parents=True)
    checkout.launcher.write_text(
        f"#!/bin/sh\n{printed}\nfor line in $(seq 100); do echo stopping $line; done\n"
    )
    checkout.launcher.chmod(0o755)

    confirm_installed_host(checkout, tmp_path / "instance")

    assert told in capsys.readouterr().err


def _checkout(root: Path, script: str) -> SourceCheckout:
    checkout = SourceCheckout(root=root, git="git", bash="bash")
    checkout.launcher.parent.mkdir(parents=True)
    checkout.launcher.write_text(f"#!/bin/sh\n{script}\n")
    checkout.launcher.chmod(0o755)
    return checkout


def test_a_host_that_says_how_far_it_is_is_waited_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """400 s pass before each line, and each line starts the wait anew."""

    script = "\n".join(
        f"echo 'log head - [upgrade progress] converting this Instance: store {step} of 4'\n"
        f"while [ ! -e {tmp_path}/heard-{step} ]; do sleep 0.02; done"
        for step in range(1, 5)
    )
    told: list[str] = []

    def rest(_pid: int) -> float:
        told.extend(capsys.readouterr().out.splitlines())
        for step in range(1, len(told) + 1):
            (tmp_path / f"heard-{step}").touch()
        return 0.0

    confirm_installed_host(
        _checkout(tmp_path, f"{script}\necho '{_REPORT}'"),
        tmp_path / "instance",
        patience=HostPatience(
            look_seconds=0.02, now=lambda: 400.0 * len(told), processor_seconds=rest
        ),
    )

    assert told == [
        f"converting this Instance: store {step} of 4" for step in range(1, 5)
    ]


def test_a_host_that_works_without_a_word_is_waited_for(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """400 s pass between two looks, and the Host has worked in each of them."""

    looks = 0

    def work(_pid: int) -> float:
        nonlocal looks
        looks += 1
        if looks == 4:
            (tmp_path / "done").touch()
        return 20.0 * looks

    confirm_installed_host(
        _checkout(
            tmp_path,
            f"while [ ! -e {tmp_path}/done ]; do sleep 0.02; done; echo '{_REPORT}'",
        ),
        tmp_path / "instance",
        patience=HostPatience(
            look_seconds=0.02, now=lambda: 400.0 * looks, processor_seconds=work
        ),
    )

    assert looks >= 4
    assert "Context context-two was already unreadable" in capsys.readouterr().err


def test_periodic_logging_does_not_keep_a_stalled_update_alive(tmp_path: Path) -> None:
    patience = HostPatience()
    samples = int(patience.still_seconds / SAMPLE_INTERVAL_SECONDS)
    script = "\n".join(
        f"echo 'A resource sample was not written: unavailable'\n"
        f"touch {tmp_path}/sample-{step}\n"
        f"while [ ! -e {tmp_path}/heard-{step} ]; do sleep 0.02; done"
        for step in range(1, samples + 1)
    )
    looks = 0

    def now() -> float:
        if looks < samples:
            deadline = monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
            while not (tmp_path / f"sample-{looks + 1}").exists():
                assert monotonic() < deadline
                sleep(0.01)
        return looks * SAMPLE_INTERVAL_SECONDS

    def idle(_pid: int) -> float:
        nonlocal looks
        looks += 1
        (tmp_path / f"heard-{looks}").touch()
        return 0.0

    with pytest.raises(StepFailed, match="stood still"):
        confirm_installed_host(
            _checkout(tmp_path, f"{script}\nread nothing; exit 1"),
            tmp_path / "instance",
            patience=HostPatience(look_seconds=0.02, now=now, processor_seconds=idle),
        )
    assert looks == samples


def test_a_host_that_stands_still_is_stopped_and_named(tmp_path: Path) -> None:
    with pytest.raises(StepFailed, match="stood still for 0 s and was stopped"):
        confirm_installed_host(
            _checkout(tmp_path, "read nothing; exit 1"),
            tmp_path / "instance",
            patience=HostPatience(still_seconds=0.0),
        )
