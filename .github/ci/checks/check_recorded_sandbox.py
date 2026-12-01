"""Require the install-time record of an Instance to hold an available sandbox.

The prepared Linux CI job proves its sandbox from what the installer recorded,
not from a running Host: `perdura status --json` names the selected Instance,
and that Instance's runtime status record carries the `sandbox` check the
install-time runtime checks wrote.

Usage:
    ``uv run --no-sync python .github/ci/checks/check_recorded_sandbox.py <status.json>``

``<status.json>`` is the output of `perdura status --json`. The check exits 0
when the recorded `sandbox` check is ``ok`` and 1, naming the recorded check,
otherwise. It refuses to run as root, since the capability must be proved as
the ordinary user.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from perdura.infra.config.paths import instance_runtime_status_path


class RecordedSandboxUnavailable(Exception):
    """The record is missing, unreadable, or holds no available sandbox."""


def recorded_sandbox_check(status_output: Path) -> dict[str, object]:
    """The `sandbox` check recorded for the Instance `perdura status` names."""

    status = json.loads(status_output.read_text(encoding="utf-8"))
    instance_dir = status.get("instance_dir") if isinstance(status, dict) else None
    if not isinstance(instance_dir, str) or not instance_dir:
        raise RecordedSandboxUnavailable(
            f"{status_output} names no instance_dir; expected `perdura status --json` output"
        )
    record_path = instance_runtime_status_path(Path(instance_dir))
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RecordedSandboxUnavailable(
            f"{record_path} does not exist; the install-time runtime checks recorded nothing"
        ) from None
    checks = record.get("checks") if isinstance(record, dict) else None
    sandbox = next(
        (
            check
            for check in checks or ()
            if isinstance(check, dict) and check.get("name") == "sandbox"
        ),
        None,
    )
    if sandbox is None:
        raise RecordedSandboxUnavailable(f"{record_path} records no sandbox check")
    if sandbox.get("status") != "ok":
        raise RecordedSandboxUnavailable(
            f"Prepared sandbox is unavailable: {json.dumps(sandbox, sort_keys=True)}"
        )
    return sandbox


def main(arguments: list[str]) -> int:
    if len(arguments) != 1:
        print("usage: check_recorded_sandbox.py <perdura-status.json>", file=sys.stderr)
        return 2
    if os.geteuid() == 0:
        print(
            "Prepared capability must be proved as the ordinary user", file=sys.stderr
        )
        return 1
    try:
        sandbox = recorded_sandbox_check(Path(arguments[0]))
    except RecordedSandboxUnavailable as refusal:
        print(str(refusal), file=sys.stderr)
        return 1
    print(f"recorded sandbox: {json.dumps(sandbox, sort_keys=True)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
