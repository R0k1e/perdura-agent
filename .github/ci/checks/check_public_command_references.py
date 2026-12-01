"""Reject retired CLI commands in the public entry documents.

README.md and QUICKSTART.md are the first instructions a new user follows. A
command they name that the CLI no longer has fails on the reader's first try,
and nothing else in the gate reads these files as instructions.

Run with uv:  ``uv run python .github/ci/checks/check_public_command_references.py``
Pass ``--files`` to judge only the changed paths; paths other than the public
entry documents are ignored.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
PUBLIC_DOCUMENTS = ("README.md", "QUICKSTART.md")
# Commands the CLI no longer has.
RETIRED_COMMANDS = ("perdura setup",)


def _findings(repo_root: Path, documents: tuple[str, ...]) -> list[str]:
    findings: list[str] = []
    for document in documents:
        path = repo_root / document
        if not path.is_file():
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, start=1):
            for retired in RETIRED_COMMANDS:
                if retired in line:
                    findings.append(
                        f"location={document}:{number} "
                        "cause=public document names a retired command "
                        f"context={retired!r} expected=a command the CLI provides"
                    )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--files",
        nargs="*",
        default=None,
        help="Changed repository paths; only the public entry documents among them are read.",
    )
    arguments = parser.parse_args()
    documents = (
        PUBLIC_DOCUMENTS
        if arguments.files is None
        else tuple(
            document for document in PUBLIC_DOCUMENTS if document in arguments.files
        )
    )
    findings = _findings(REPO_ROOT, documents)
    for finding in findings:
        print(finding, file=sys.stderr)
    if findings:
        return 1
    print("Public command references passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
