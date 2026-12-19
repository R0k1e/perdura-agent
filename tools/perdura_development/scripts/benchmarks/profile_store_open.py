"""Measure opening thirty aged Context stores after a restart.

Each figure comes from a fresh process that opens every workspace owner of a
generated instance once, as the first read after a Host restart does. From the
repository root, run:
PYTHONPATH=.:packages/perdura/tests mise exec -- uv run --no-sync python \
    tools/perdura_development/scripts/benchmarks/profile_store_open.py
Pass `--profile` to print the hottest functions of one open at each scale.
"""

import argparse
import asyncio
import cProfile
import json
import os
import pstats
import resource
import subprocess
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from helpers.context_definitions import fixture_delivery_policy, no_effective_skills
from helpers.dated_receipt_history import PERSONAL, WORKSPACES, InstanceReads, seed
from helpers.long_context_history import long_context
from helpers.long_context_reads import call_context
from perdura.abi.tool.availability import AgentRole
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.definitions import (
    context_command_definitions,
    context_message_definitions,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    CurrentMessageDefinitionArtifacts,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import OccurredAt

SCALES = (3, 60)
SAMPLES = 5


class _Publications:
    async def load(self, message, state):
        raise ValueError("The generated instance publishes no Plugin definitions")

    async def load_current(self, state) -> CurrentMessageDefinitionArtifacts:
        return CurrentMessageDefinitionArtifacts(definitions=(), presentations=())


class _Artifacts:
    async def build(self) -> ContextActorArtifacts:
        registry = MessageDefinitionRegistry()
        for definition in context_message_definitions():
            registry.register(definition)
        registry.close()
        definitions, installer = compose_effective_message_definition_registry(registry)
        commands = CommandDefinitionRegistry()
        for definition in context_command_definitions(
            StepExecutionConfig(runtime_operation_timeout_seconds=5),
            message_definitions=definitions,
            skill_is_effective=no_effective_skills,
            delivery_policies=fixture_delivery_policy,
        ):
            commands.register(definition)
        commands.close()
        return ContextActorArtifacts(
            guides=MessageGuideContributionRegistry(),
            commands=commands,
            message_definitions=definitions,
            publication_loader=_Publications(),
            publication_installer=installer,
        )


async def _seed(root: Path, steps_per_run: int) -> None:
    async with AsyncExitStack() as stack:
        await seed(root, stack, steps_per_run, decision_requests=True)


async def _open(root: Path, profile: bool) -> dict[str, float]:
    reads = InstanceReads(long_context(runs=1, steps_per_run=1, messages_per_run=1))
    for owner in WORKSPACES:
        reads.states[owner] = ContextState(
            record=ContextRecord(
                context_id=owner,
                parent_context_id=PERSONAL,
                layer=AgentRole.WORKSPACE,
                instructions=str(owner),
            )
        )
    directory = await reads.directory(call_context())
    entries = {entry.intent.context_id: entry for entry in directory.entries}
    supervisor = ContextSupervisor(
        diagnostics=BindableRuntimeDiagnosticSink(),
        activity=LogAdvanceHub(location="Store open benchmark"),
        instance_root=root,
        directory=lambda: directory,
        artifacts=_Artifacts(),
        clock=lambda: OccurredAt(0),
        mailbox_capacity=4,
        command_timeout_seconds=30,
        shutdown_timeout_seconds=30,
    )
    rss_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    async with supervisor.running() as contexts:
        profiler = cProfile.Profile() if profile else None
        start = perf_counter()
        if profiler is not None:
            profiler.enable()
        for owner in WORKSPACES:
            await contexts.current(entries[owner].intent.context_id)
        if profiler is not None:
            profiler.disable()
        elapsed = perf_counter() - start
    if profiler is not None:
        stats = pstats.Stats(profiler, stream=sys.stderr)
        stats.sort_stats("cumulative").print_stats("perdura/(kernel|infra|app)", 60)
    return {
        "open_seconds": round(elapsed, 3),
        "max_rss_growth_mb": round(
            (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - rss_before)
            / (1 << 20 if sys.platform == "darwin" else 1 << 10),
            1,
        ),
    }


def _child(*arguments: str) -> dict[str, float]:
    completed = subprocess.run(  # noqa: S603 - reruns this script for a cold process
        (sys.executable, __file__, *arguments),
        check=True,
        capture_output=True,
        text=True,
        env=os.environ,
    )
    if completed.stderr:
        print(completed.stderr, file=sys.stderr)
    return (
        json.loads(completed.stdout.strip().splitlines()[-1])
        if completed.stdout
        else {}
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=Path)
    parser.add_argument("--open", type=Path)
    parser.add_argument("--steps-per-run", type=int)
    parser.add_argument("--profile", action="store_true")
    arguments = parser.parse_args()
    if arguments.seed is not None:
        asyncio.run(_seed(arguments.seed, arguments.steps_per_run))
        return
    if arguments.open is not None:
        print(json.dumps(asyncio.run(_open(arguments.open, arguments.profile))))
        return
    with TemporaryDirectory(prefix="perdura-store-open-") as scratch:
        for steps_per_run in SCALES:
            root = Path(scratch) / str(steps_per_run)
            _child("--seed", str(root), "--steps-per-run", str(steps_per_run))
            samples = [_child("--open", str(root)) for _ in range(SAMPLES)]
            if arguments.profile:
                _child("--open", str(root), "--profile")
            print(
                json.dumps(
                    {
                        "steps_per_workspace": steps_per_run * 4,
                        "workspaces": len(WORKSPACES),
                        "open_seconds": median(s["open_seconds"] for s in samples),
                        "max_rss_growth_mb": median(
                            s["max_rss_growth_mb"] for s in samples
                        ),
                        "load_1m": round(os.getloadavg()[0], 2),
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    main()
