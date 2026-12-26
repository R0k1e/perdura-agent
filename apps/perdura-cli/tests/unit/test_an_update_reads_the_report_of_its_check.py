"""An update names the Contexts its check found unreadable, or that it cannot."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from perdura.cli.version_switch import SourceCheckout, confirm_installed_host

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
