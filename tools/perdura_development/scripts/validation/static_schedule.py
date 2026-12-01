"""Run one quality-gate invocation's checks without overlapping writers.

The shell remains the list of checks. This scheduler only starts the commands
it is given, after the checks they name have finished, and it keeps every
status. Width comes from the existing allocator.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path

from local_launch_contract import LaunchEffect, local_launch_effect

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))


@dataclass(frozen=True)
class Job:
    name: str
    needs: tuple[str, ...]
    argv: tuple[str, ...]


@dataclass(frozen=True)
class JobResult:
    status: int


def load_jobs(path: Path) -> tuple[Job, ...]:
    """Read the shell's job file. A truncated or repeated record is refused."""

    lines = path.read_text(encoding="utf-8").splitlines()
    jobs: list[Job] = []
    index = 0
    while index < len(lines):
        if index + 2 >= len(lines):
            raise ValueError("truncated check record")
        name = lines[index]
        needs_line = lines[index + 1]
        argc_text = lines[index + 2]
        index += 3
        if not name or any(character.isspace() for character in name):
            raise ValueError(f"invalid check name: {name!r}")
        if not argc_text.isdecimal():
            raise ValueError(f"invalid argument count for {name}")
        argc = int(argc_text)
        if index + argc > len(lines):
            raise ValueError(f"truncated arguments for {name}")
        argv = tuple(lines[index : index + argc])
        index += argc
        if not argv:
            raise ValueError(f"check {name} has no command")
        needs = tuple(part for part in needs_line.split(",") if part)
        jobs.append(Job(name, needs, argv))
    names = [job.name for job in jobs]
    if len(names) != len(set(names)):
        raise ValueError("duplicate check name")
    return tuple(jobs)


def _fail_closed(job: Job, reason: str, print_lock: threading.Lock) -> None:
    with print_lock:
        print(f"Running check {job.name}", flush=True)
        print(
            f"check={job.name} elapsed_seconds=0.000 result=failed exit_code=2",
            flush=True,
        )
        print(f"static_schedule: {job.name}: {reason}", file=sys.stderr, flush=True)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Runs one already-audited quality-gate command and records its status; it does not install tools or choose a different command.",
)
def _run_job(job: Job, print_lock: threading.Lock) -> JobResult:
    with print_lock:
        print(f"Running check {job.name}", flush=True)
    started = time.perf_counter()
    try:
        completed = subprocess.Popen(
            job.argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, stderr = completed.communicate()
        status = 1 if completed.returncode is None else completed.returncode
    except OSError:
        stdout, stderr, status = b"", b"", 127
    except Exception:
        stdout, stderr, status = b"", b"", 1
    elapsed = time.perf_counter() - started
    text_out = stdout.decode("utf-8", errors="replace")
    text_err = stderr.decode("utf-8", errors="replace")
    if status == 0:
        result = f"check={job.name} elapsed_seconds={elapsed:.3f} result=passed"
    else:
        result = (
            f"check={job.name} elapsed_seconds={elapsed:.3f} "
            f"result=failed exit_code={status}"
        )
    with print_lock:
        if text_out:
            sys.stdout.write(text_out)
            if not text_out.endswith("\n"):
                sys.stdout.write("\n")
        if text_err:
            sys.stderr.write(text_err)
            if not text_err.endswith("\n"):
                sys.stderr.write("\n")
        sys.stdout.flush()
        sys.stderr.flush()
        print(result, flush=True)
    return JobResult(status)


def run_all(jobs: tuple[Job, ...], width: int) -> list[str]:
    """Start ready jobs in file order. A failure stays in the returned list."""

    pending = list(jobs)
    names = {job.name for job in jobs}
    running: dict[Future[JobResult], Job] = {}
    completed: set[str] = set()
    failed: list[str] = []
    print_lock = threading.Lock()
    width = max(1, width)
    with ThreadPoolExecutor(max_workers=width) as pool:
        while pending or running:
            ready: list[Job] = []
            waiting: list[Job] = []
            for job in pending:
                missing = [need for need in job.needs if need not in names]
                if missing:
                    _fail_closed(
                        job,
                        "missing dependency: " + ", ".join(missing),
                        print_lock,
                    )
                    failed.append(job.name)
                    completed.add(job.name)
                    continue
                if all(need in completed for need in job.needs):
                    ready.append(job)
                else:
                    waiting.append(job)
            while ready and len(running) < width:
                job = ready.pop(0)
                running[pool.submit(_run_job, job, print_lock)] = job
            # A free slot starts one check. The others stay queued.
            pending = [*waiting, *ready]
            if not running:
                for job in pending:
                    _fail_closed(job, "dependency cycle", print_lock)
                    failed.append(job.name)
                break
            done, _pending_futures = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                job = running.pop(future)
                try:
                    result = future.result()
                except Exception as error:
                    _fail_closed(
                        job,
                        f"scheduler lost the check: {type(error).__name__}",
                        print_lock,
                    )
                    result = JobResult(status=1)
                completed.add(job.name)
                if result.status != 0:
                    failed.append(job.name)
    return failed


def _write_status(path: Path, failed: list[str]) -> None:
    from validation_cache import atomic_publish

    atomic_publish(path, "".join(f"{name}\n" for name in failed).encode())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=Path, required=True)
    parser.add_argument("--status", type=Path, required=True)
    arguments = parser.parse_args()
    try:
        jobs = load_jobs(arguments.jobs)
        from test_gate import bounded_width

        allocation = bounded_width(len(jobs), "static_checks")
        print(
            f"static_checks width={allocation.count} jobs={len(jobs)} "
            f"rationale={allocation.rationale}",
            flush=True,
        )
        failed = run_all(jobs, allocation.count)
    except Exception as error:
        print(
            f"static_schedule: {type(error).__name__}: {error}",
            file=sys.stderr,
        )
        return 1
    try:
        _write_status(arguments.status, failed)
    except Exception as error:
        print(
            f"static_schedule: {type(error).__name__}: {error}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
