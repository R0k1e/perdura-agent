"""Run integration test files as a slow machine would, and keep a table.

A test with scripted answers can pass only because the machine is fast: its
code ends inside the window of its call, or the test ends before the Host asks
the Agent once more. This command brings either delay about and runs the given
files through `just targeted`, a few at a time.

Each file adds one line to the table, with the delays that took effect in it and
the log of its run. A stopped run goes on where it was: files the table already
names under the same delays are not run again. Give a new table after a repair.

    uv run --no-sync python tools/perdura_development/scripts/validation/run_under_delays.py \\
        --table /tmp/delays.jsonl --late-code --held-host <test files>
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[4]
# Read by `packages/perdura/tests/helpers/slow_machine.py`.
LATE_CODE_VARIABLE = "PERDURA_TEST_LATE_CODE_SECONDS"
HELD_HOST_VARIABLE = "PERDURA_TEST_HELD_HOST_SECONDS"
REACHED_VARIABLE = "PERDURA_TEST_DELAYS_REACHED"
# Long enough for the inference to end and for the Agent to be asked again.
DELAY_SECONDS = "3"

_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+?\.py)(::.*?)?(?: - .*)?$", re.MULTILINE)
_SUMMARY = re.compile(
    r"^=+ .*\b(?:passed|failed|errors?|skipped)\b.* =+$", re.MULTILINE
)


def _run(files: Sequence[str], delays: Sequence[str], reached: Path) -> str:
    environment = {
        **{
            name: value
            for name, value in os.environ.items()
            if name not in (LATE_CODE_VARIABLE, HELD_HOST_VARIABLE)
        },
        **dict.fromkeys(delays, DELAY_SECONDS),
        REACHED_VARIABLE: str(reached),
    }
    run = subprocess.run(  # noqa: S603 -- the repository's own test command
        [  # noqa: S607 -- Mise is the toolchain entry
            "mise",
            "exec",
            "--",
            "just",
            "targeted",
            *files,
        ],
        cwd=REPOSITORY,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    return run.stdout + run.stderr


def _results(
    files: Sequence[str], delays: Sequence[str], logs: Path
) -> Iterator[dict[str, object]]:
    """What each file did. A portion that broke off is run file by file."""

    with tempfile.TemporaryDirectory() as directory:
        taken = Path(directory) / "reached.jsonl"
        output = _run(files, delays, taken)
        reached = (
            {tuple(json.loads(line)) for line in taken.read_text().splitlines()}
            if taken.exists()
            else set()
        )
    descriptor, log = tempfile.mkstemp(prefix="run-", suffix=".log", dir=logs)
    with os.fdopen(descriptor, "w", encoding="utf-8") as written:
        written.write(output)
    if _SUMMARY.search(output) is None:
        if len(files) > 1:
            for file in files:
                yield from _results([file], delays, logs)
            return
        yield {
            "file": files[0],
            "result": "no result",
            "tests": [],
            "reached": [name for name in delays if (files[0], name) in reached],
            "log": log,
        }
        return
    failed: dict[str, list[str]] = {}
    for match in _FAILED.finditer(output):
        failed.setdefault(match[1], []).append((match[2] or "").removeprefix("::"))
    for file in files:
        nodes = failed.get(file, [])
        result = "failed" if nodes else "passed"
        yield {
            "file": file,
            "result": result,
            "tests": nodes,
            "reached": [name for name in delays if (file, name) in reached],
            "log": log,
        }


def _finished(table: Path, delays: Sequence[str]) -> set[str]:
    if not table.exists():
        return set()
    rows = map(json.loads, table.read_text(encoding="utf-8").splitlines())
    return {row["file"] for row in rows if row["delays"] == list(delays)}


def main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+")
    parser.add_argument("--table", type=Path, required=True)
    parser.add_argument("--late-code", action="store_true")
    parser.add_argument("--held-host", action="store_true")
    parser.add_argument("--processes", type=int, default=1)
    parser.add_argument("--files-per-run", type=int, default=8)
    options = parser.parse_args(arguments)
    delays = [
        name
        for name, wanted in (
            (LATE_CODE_VARIABLE, options.late_code),
            (HELD_HOST_VARIABLE, options.held_host),
        )
        if wanted
    ]
    done = _finished(options.table, delays)
    files = [file for file in dict.fromkeys(options.files) if file not in done]
    size = options.files_per_run
    portions = [files[start : start + size] for start in range(0, len(files), size)]
    logs = options.table.resolve().with_suffix(".logs")
    logs.mkdir(exist_ok=True)
    writing = threading.Lock()

    def run_portion(portion: Sequence[str]) -> int:
        failures = 0
        for row in _results(portion, delays, logs):
            failures += row["result"] != "passed"
            with writing, options.table.open("a", encoding="utf-8") as table:
                table.write(json.dumps({**row, "delays": delays}) + "\n")
        return failures

    with ThreadPoolExecutor(options.processes) as pool:
        failures = sum(pool.map(run_portion, portions))
    print(f"files={len(files)} not_passed={failures} table={options.table}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
