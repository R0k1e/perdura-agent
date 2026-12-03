"""Observed peak memory of each pytest worker's whole process tree.

A shard's `worker_memory_mb` in
`tools/perdura_development/config/test-gates.toml` is the allocator's
per-worker reserve. This watch measures what the workers actually used while one shard
job ran: it samples every worker's process tree (the worker and every process
it started, such as a test's Host or Task processes) and keeps each worker's
peak physical or proportional memory alongside its resident set. The result
is evidence beside the declaration. It never
narrows the allocator, sizes a later run, or changes a shard's verdict.

A worker is the root of one subtree below pytest's controller: the job's
processes whose command line names pytest launch workers, and each child of
one that does not is a worker. A run in which no worker ever appeared (a
serial run) reports its whole job tree as the one worker.
"""

from __future__ import annotations

import ctypes
import sys
import threading
from dataclasses import dataclass
from typing import ClassVar

import psutil
import typer

# A worker whose tree reaches this fraction of its shard's declared worker
# memory is named once on stderr: the reserve no longer has a margin.
WORKER_MEMORY_WARNING_RATIO = 0.8
_SAMPLE_INTERVAL_S = 1.0
_MEBIBYTE = 1024 * 1024


@dataclass(frozen=True)
class WorkerMemoryPeak:
    """One shard job's observation: the highest worker peak and how many workers."""

    shard: str
    declared_mb: int
    peak_mb: int
    workers_observed: int
    rss_peak_mb: int
    metric: str
    unavailable_process_samples: int

    @property
    def ratio(self) -> float:
        return self.peak_mb / self.declared_mb


def _names_pytest(process: psutil.Process) -> bool:
    try:
        return any("pytest" in part for part in process.cmdline())
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False


class _RusageInfoV0(ctypes.Structure):
    """Darwin sys/resource.h RUSAGE_INFO_V0, in its native field order."""

    _fields_: ClassVar = [
        ("uuid", ctypes.c_uint8 * 16),
        ("user_time", ctypes.c_uint64),
        ("system_time", ctypes.c_uint64),
        ("pkg_idle_wakeups", ctypes.c_uint64),
        ("interrupt_wakeups", ctypes.c_uint64),
        ("pageins", ctypes.c_uint64),
        ("wired_size", ctypes.c_uint64),
        ("resident_size", ctypes.c_uint64),
        ("phys_footprint", ctypes.c_uint64),
        ("start_time", ctypes.c_uint64),
        ("exit_time", ctypes.c_uint64),
    ]


_LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib") if sys.platform == "darwin" else None
if _LIBPROC is not None:
    _LIBPROC.proc_pid_rusage.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(_RusageInfoV0),
    ]
    _LIBPROC.proc_pid_rusage.restype = ctypes.c_int


def _physical_bytes(member: psutil.Process) -> int | None:
    if _LIBPROC is not None:
        usage = _RusageInfoV0()
        if _LIBPROC.proc_pid_rusage(member.pid, 0, ctypes.byref(usage)) == 0:
            return usage.phys_footprint
        return None
    memory = member.memory_full_info()
    return (
        getattr(memory, "pss", None)
        if sys.platform.startswith("linux")
        else getattr(memory, "uss", None)
    )


@dataclass(frozen=True)
class _TreeMemory:
    physical: int = 0
    rss: int = 0
    unavailable: int = 0


def _tree_memory(root: psutil.Process) -> _TreeMemory:
    physical = rss = unavailable = 0
    try:
        members = [root, *root.children(recursive=True)]
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return _TreeMemory()
    for member in members:
        try:
            rss += member.memory_info().rss
            measured = _physical_bytes(member)
            if measured is None:
                unavailable += 1
            else:
                physical += measured
        except psutil.AccessDenied:
            unavailable += 1
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
    return _TreeMemory(physical, rss, unavailable)


def _worker_roots(leader: psutil.Process) -> list[psutil.Process]:
    roots: list[psutil.Process] = []
    launchers = [leader] if _names_pytest(leader) else []
    while launchers:
        launcher = launchers.pop()
        try:
            children = launcher.children()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        for child in children:
            (launchers if _names_pytest(child) else roots).append(child)
    return roots


class WorkerMemoryWatch:
    """Sample one running job's worker trees on a daemon thread until stopped."""

    def __init__(self, *, shard: str, declared_mb: int, job_pid: int) -> None:
        if declared_mb <= 0:
            raise ValueError(
                "[worker_memory.WorkerMemoryWatch] a watch needs a declared "
                f"worker memory; shard={shard!r} declared_mb={declared_mb}"
            )
        self._shard = shard
        self._declared_mb = declared_mb
        self._job_pid = job_pid
        self._peaks: dict[int, int] = {}
        self._job_peak = 0
        self._rss_peaks: dict[int, int] = {}
        self._job_rss_peak = 0
        self._unavailable = 0
        self._stopped = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"worker-memory-{shard}", daemon=True
        )

    def __enter__(self) -> WorkerMemoryWatch:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stopped.set()
        self._thread.join()

    def sample(self) -> None:
        try:
            leader = psutil.Process(self._job_pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            return
        job = _tree_memory(leader)
        self._job_peak = max(self._job_peak, job.physical)
        self._job_rss_peak = max(self._job_rss_peak, job.rss)
        self._unavailable += job.unavailable
        for root in _worker_roots(leader):
            observed = _tree_memory(root)
            self._peaks[root.pid] = max(self._peaks.get(root.pid, 0), observed.physical)
            self._rss_peaks[root.pid] = max(
                self._rss_peaks.get(root.pid, 0), observed.rss
            )
            self._unavailable += observed.unavailable

    def _run(self) -> None:
        while True:
            self.sample()
            if self._stopped.wait(_SAMPLE_INTERVAL_S):
                return

    def result(self) -> WorkerMemoryPeak:
        peak = max(self._peaks.values()) if self._peaks else self._job_peak
        rss_peak = (
            max(self._rss_peaks.values()) if self._rss_peaks else self._job_rss_peak
        )
        return WorkerMemoryPeak(
            shard=self._shard,
            declared_mb=self._declared_mb,
            peak_mb=-(-peak // _MEBIBYTE),
            workers_observed=len(self._peaks) or 1,
            rss_peak_mb=-(-rss_peak // _MEBIBYTE),
            metric="phys_footprint"
            if _LIBPROC is not None
            else "pss"
            if sys.platform.startswith("linux")
            else "uss",
            unavailable_process_samples=self._unavailable,
        )


def report_worker_memory(peak: WorkerMemoryPeak) -> None:
    """Print the observation, and warn once when a worker neared its reserve."""
    typer.echo(
        f"mode=final shard={peak.shard} worker_memory_peak_mb={peak.peak_mb} "
        f"worker_memory_rss_peak_mb={peak.rss_peak_mb} "
        f"worker_memory_metric={peak.metric} "
        f"unavailable_process_samples={peak.unavailable_process_samples} "
        f"worker_memory_mb={peak.declared_mb} "
        f"workers_observed={peak.workers_observed}"
    )
    if peak.ratio >= WORKER_MEMORY_WARNING_RATIO:
        typer.echo(
            f"[test_gate] location=shard {peak.shard}; cause=a pytest worker's "
            "process tree neared its declared worker memory; "
            f"context=observed_peak_mb={peak.peak_mb}, "
            f"worker_memory_mb={peak.declared_mb}, "
            f"threshold_ratio={WORKER_MEMORY_WARNING_RATIO}",
            err=True,
        )
