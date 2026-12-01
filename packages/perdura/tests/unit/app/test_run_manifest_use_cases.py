"""One run commits one manifest, under an identity derived from what it is."""

from __future__ import annotations

from perdura.app.run_manifest_use_cases import record_run_manifest
from perdura.kernel.ablation import AblationLevel, AblationPolicy, ResearchSubAblation
from perdura.kernel.instance.run_manifest import (
    RECORD_RUN_MANIFEST,
    RecordRunManifest,
    RunContextBounds,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import LogPosition, OccurredAt

_BOUNDS = RunContextBounds(observation_window=10, observation_window_ceiling=30)


class _RecordingRuntime:
    """The composition-root capability, recorded rather than exercised."""

    def __init__(self, *, at: float) -> None:
        self._at = at
        self.submitted: list[Command] = []

    def command_time(self) -> OccurredAt:
        return OccurredAt(self._at)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.submitted.append(command)
        position = LogPosition(len(self.submitted))
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(derive_message_id(command.command_id, 0),),
        )


async def test_a_run_commits_exactly_one_manifest_carrying_its_policy() -> None:
    runtime = _RecordingRuntime(at=17.0)

    await record_run_manifest(runtime, policy=AblationPolicy(), bounds=_BOUNDS)

    (command,) = runtime.submitted
    assert command.name == RECORD_RUN_MANIFEST
    assert isinstance(command.data, RecordRunManifest)
    assert command.data.policy == AblationPolicy()
    assert command.data.occurred_at == OccurredAt(17.0)


async def test_two_runs_commit_two_manifests() -> None:
    first = _RecordingRuntime(at=17.0)
    second = _RecordingRuntime(at=18.0)

    await record_run_manifest(first, policy=AblationPolicy(), bounds=_BOUNDS)
    await record_run_manifest(second, policy=AblationPolicy(), bounds=_BOUNDS)

    (first_command,) = first.submitted
    (second_command,) = second.submitted
    assert first_command.command_id != second_command.command_id


async def test_one_run_resubmitting_the_same_manifest_reuses_its_identity() -> None:
    runtime = _RecordingRuntime(at=17.0)

    await record_run_manifest(runtime, policy=AblationPolicy(), bounds=_BOUNDS)
    await record_run_manifest(runtime, policy=AblationPolicy(), bounds=_BOUNDS)

    first_command, second_command = runtime.submitted
    assert first_command.command_id == second_command.command_id


async def test_the_committed_identity_separates_two_configurations() -> None:
    """Three runs at one instant, three configurations, three command ids.

    A shared id would make the second and third runs an idempotent replay of
    the first, and the log would carry one manifest for three configurations.
    """

    policies = (
        AblationPolicy(),
        AblationPolicy(level=AblationLevel.MINUS_L),
        AblationPolicy(research=ResearchSubAblation(guide=False, reason="A.3")),
    )
    runtimes = [_RecordingRuntime(at=17.0) for _ in policies]

    for runtime, policy in zip(runtimes, policies, strict=True):
        await record_run_manifest(runtime, policy=policy, bounds=_BOUNDS)

    command_ids = {runtime.submitted[0].command_id for runtime in runtimes}
    assert len(command_ids) == len(policies)


async def test_the_committed_identity_separates_two_window_bounds() -> None:
    runtimes = [_RecordingRuntime(at=17.0) for _ in range(2)]

    await record_run_manifest(runtimes[0], policy=AblationPolicy(), bounds=_BOUNDS)
    await record_run_manifest(
        runtimes[1],
        policy=AblationPolicy(),
        bounds=RunContextBounds(observation_window=3, observation_window_ceiling=30),
    )

    assert runtimes[0].submitted[0].command_id != runtimes[1].submitted[0].command_id
